#!/usr/bin/env python3
"""Read the A2P 10DLC campaign status using CoCli's op-hello credential path.

This script makes GET requests only. It never prints, logs, or persists API
credentials or campaign message contents.
"""

from __future__ import annotations

import argparse
import logging
import re
from typing import Any
from urllib.parse import urljoin

import requests

from cocli.utils.calling_provider import (
    TwilioBridgeCallingProvider,
    get_calling_provider,
    twilio_config,
)

LOGGER = logging.getLogger("check_twilio_a2p_status")
MESSAGING_API = "https://messaging.twilio.com/v1"


class TwilioApiError(RuntimeError):
    """An API error with no credential or response-body disclosure."""


def _get_json(
    session: requests.Session,
    url: str,
    *,
    params: dict[str, Any] | None = None,
) -> dict[str, Any]:
    try:
        response = session.get(url, params=params, timeout=20)
    except requests.RequestException as exc:
        raise TwilioApiError(f"Twilio API request failed ({type(exc).__name__}).") from None
    if not response.ok:
        raise TwilioApiError(f"Twilio API returned HTTP {response.status_code}.")
    try:
        payload = response.json()
    except ValueError:
        raise TwilioApiError("Twilio API returned invalid JSON.") from None
    if not isinstance(payload, dict):
        raise TwilioApiError("Twilio API returned an unexpected response.")
    return payload


def _list_items(
    session: requests.Session,
    url: str,
    item_key: str,
) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    params: dict[str, Any] | None = {"PageSize": 1000}
    while url:
        payload = _get_json(session, url, params=params)
        params = None
        page_items = payload.get(item_key, [])
        if isinstance(page_items, list):
            items.extend(item for item in page_items if isinstance(item, dict))
        meta = payload.get("meta") or {}
        next_url = meta.get("next_page_url") or meta.get("next_page_uri")
        url = urljoin(MESSAGING_API + "/", str(next_url)) if next_url else ""
    return items


def _digits(value: Any) -> str:
    return re.sub(r"\D", "", str(value or ""))


def _credentials(campaign: str) -> tuple[str, str, str]:
    provider = get_calling_provider(campaign)
    if not isinstance(provider, TwilioBridgeCallingProvider):
        raise TwilioApiError("The selected campaign is not configured for Twilio.")
    # _resolve_credentials delegates all op:// references to cocli.utils.op_utils,
    # which uses op-hello (including the Windows Hello integration under WSL).
    account_sid, auth_user, auth_pass = provider._resolve_credentials()
    if not account_sid or not auth_user or not auth_pass:
        raise TwilioApiError("Twilio API credentials could not be resolved via op-hello.")
    return account_sid, auth_user, auth_pass


def _campaigns_for_service(
    session: requests.Session,
    service_sid: str,
) -> list[dict[str, Any]]:
    url = f"{MESSAGING_API}/Services/{service_sid}/Compliance/Usa2p"
    return _list_items(session, url, "compliance")


def _numbers_for_service(
    session: requests.Session,
    service: dict[str, Any],
) -> list[dict[str, Any]]:
    service_sid = str(service.get("sid") or "")
    url = str(service.get("phone_numbers") or "")
    if not url:
        url = f"{MESSAGING_API}/Services/{service_sid}/PhoneNumbers"
    return _list_items(session, url, "phone_numbers")


def _report(service: dict[str, Any], campaign: dict[str, Any], *, matched: bool) -> None:
    status = str(campaign.get("campaign_status") or "UNKNOWN")
    state = {
        "VERIFIED": "approved",
        "IN_PROGRESS": "still in review",
        "PENDING": "awaiting review",
        "FAILED": "not approved",
        "SUSPENDED": "suspended",
    }.get(status, "unrecognized status")
    LOGGER.info(
        "Campaign %s (%s): %s — %s; use case=%s; service=%s (%s); sender_match=%s",
        campaign.get("campaign_id") or campaign.get("sid") or "unknown",
        status,
        state,
        campaign.get("date_updated") or campaign.get("date_created") or "date unavailable",
        campaign.get("us_app_to_person_usecase") or "unknown",
        service.get("friendly_name") or "unnamed",
        service.get("sid") or "unknown SID",
        "yes" if matched else "not confirmed",
    )
    if status == "FAILED":
        for error in campaign.get("errors") or []:
            if not isinstance(error, dict):
                continue
            code = error.get("error_code") or error.get("code") or "unknown code"
            message = error.get("description") or error.get("message") or "No reason supplied"
            LOGGER.info("  Review reason %s: %s", code, message)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--campaign", default="handex", help="CoCli campaign (default: handex)")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(message)s")

    config = twilio_config(args.campaign)
    sender_digits = _digits(config.get("caller_id") or config.get("business_number"))
    _, auth_user, auth_pass = _credentials(args.campaign)

    session = requests.Session()
    session.auth = (auth_user, auth_pass)
    services = _list_items(session, f"{MESSAGING_API}/Services", "services")
    if not services:
        LOGGER.info("No Twilio Messaging Services were found for the configured account.")
        return 1

    matched_services: list[dict[str, Any]] = []
    if sender_digits:
        for service in services:
            phone_numbers = _numbers_for_service(session, service)
            if any(
                _digits(number.get("phone_number")) == sender_digits
                for number in phone_numbers
            ):
                matched_services.append(service)

    if matched_services:
        results = [
            (service, campaign, True)
            for service in matched_services
            for campaign in _campaigns_for_service(session, str(service.get("sid") or ""))
        ]
    else:
        # If the sender number is not in a Messaging Service's Sender Pool,
        # report Customer Care campaigns as candidates without claiming a match.
        results = []
        for service in services:
            for campaign in _campaigns_for_service(session, str(service.get("sid") or "")):
                if campaign.get("us_app_to_person_usecase") == "CUSTOMER_CARE":
                    results.append((service, campaign, False))

    if not results:
        LOGGER.info("No A2P 10DLC Campaign was found for the configured Twilio sender.")
        return 1

    LOGGER.info("Read-only Twilio A2P status check for CoCli campaign %s:", args.campaign)
    for service, campaign, matched in results:
        _report(service, campaign, matched=matched)
    if not matched_services:
        LOGGER.info("No service-number match was found; listed Customer Care campaigns are candidates only.")
    LOGGER.info("No Twilio resources were changed.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
