"""Read the current SMS consent index for a campaign.

The S3 ``consent/index.usv`` is the send-time authority. The local file is a
convenience mirror only; reads go to S3 so a recent web-form opt-in or opt-out
cannot be hidden by a stale local sync.
"""

from __future__ import annotations

import csv
import io
import json
import logging
import re
import time
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Optional

from botocore.exceptions import ClientError

from cocli.core.config import get_campaign, load_campaign_config
from cocli.core.paths import paths
from cocli.core.reporting import get_data_bucket_name, get_s3_client

logger = logging.getLogger(__name__)

INDEX_COLUMNS = ("phone_e164", "status", "purpose", "updated_at_utc", "event_id")
UNIT_SEPARATOR = "\x1f"


@dataclass(frozen=True)
class SmsConsentLookup:
    phone_e164: str
    status: str
    purpose: str
    updated_at_utc: Optional[str] = None
    event_id: Optional[str] = None

    @property
    def opted_in(self) -> bool:
        return self.status == "opted_in"


def lookup_sms_consent(
    phone: str,
    *,
    campaign_name: Optional[str] = None,
    purpose: str = "customer-care-replies",
) -> SmsConsentLookup:
    """Look up exact normalized phone and purpose in the current S3 index.

    Missing index/phone records fail closed as ``unknown``. S3/auth/schema
    errors raise so callers cannot mistake an unavailable index for consent.
    """
    campaign = campaign_name or get_campaign()
    if not campaign:
        raise ValueError("A campaign is required to check SMS consent")

    digits = re.sub(r"\D", "", str(phone or ""))
    if len(digits) == 10:
        digits = "1" + digits
    if len(digits) != 11 or not digits.startswith("1"):
        raise ValueError("Phone number must be a valid E.164 number")
    normalized = "+" + digits

    config = load_campaign_config(campaign)
    bucket = get_data_bucket_name(config, campaign)
    s3 = get_s3_client(session_config=config)
    key = paths.s3.twilio_campaign(campaign).consent_index
    try:
        obj = s3.get_object(Bucket=bucket, Key=key)
    except ClientError as exc:
        code = str(exc.response.get("Error", {}).get("Code", ""))
        if code in {"NoSuchKey", "404", "NotFound"}:
            return SmsConsentLookup(normalized, "unknown", purpose)
        raise

    content = obj["Body"].read().decode("utf-8")
    rows = csv.reader(io.StringIO(content), delimiter=UNIT_SEPARATOR)
    header = next(rows, None)
    if tuple(header or ()) != INDEX_COLUMNS:
        raise ValueError(f"Unsupported SMS consent index schema at s3://{bucket}/{key}")

    for row in rows:
        if len(row) != len(INDEX_COLUMNS) or row[0] != normalized:
            continue
        record = dict(zip(INDEX_COLUMNS, row))
        return SmsConsentLookup(
            phone_e164=normalized,
            status=record["status"],
            purpose=record["purpose"],
            updated_at_utc=record["updated_at_utc"] or None,
            event_id=record["event_id"] or None,
        )
    return SmsConsentLookup(normalized, "unknown", purpose)


def require_sms_consent(
    phone: str,
    *,
    campaign_name: Optional[str] = None,
    purpose: str = "customer-care-replies",
) -> SmsConsentLookup:
    """Return the consent row or raise when customer-directed SMS is blocked."""
    result = lookup_sms_consent(
        phone, campaign_name=campaign_name, purpose=purpose
    )
    if not result.opted_in or result.purpose != purpose:
        raise PermissionError("No current SMS consent for this number and purpose")
    return result


def record_sms_opt_out(
    phone: str,
    *,
    campaign_name: Optional[str] = None,
    message_sid: Optional[str] = None,
    occurred_at: Optional[datetime] = None,
) -> str:
    """Append an opt-out witness and immediately mark the S3 index opted out."""
    campaign = campaign_name or get_campaign()
    if not campaign:
        raise ValueError("A campaign is required to record SMS opt-out")
    digits = re.sub(r"\D", "", str(phone or ""))
    if len(digits) == 10:
        digits = "1" + digits
    if len(digits) != 11 or not digits.startswith("1"):
        raise ValueError("Phone number must be a valid U.S. number")
    normalized = "+" + digits
    moment = occurred_at or datetime.now(UTC)
    timestamp = moment.astimezone(UTC).isoformat(timespec="seconds").replace("+00:00", "Z")
    event_id = str(uuid.uuid4())

    config = load_campaign_config(campaign)
    bucket = get_data_bucket_name(config, campaign)
    s3 = get_s3_client(session_config=config)
    campaign_paths = paths.s3.twilio_campaign(campaign)
    event = {
        "schema_version": 1,
        "event_id": event_id,
        "event_type": "opt_out",
        "status": "opted_out",
        "phone_e164": normalized,
        "purpose": "customer-care-replies",
        "campaign": campaign,
        "occurred_at_utc": timestamp,
        "received_at_utc": datetime.now(UTC).isoformat(timespec="seconds").replace("+00:00", "Z"),
        "source": "inbound_sms",
        "message_sid": message_sid,
    }
    s3.put_object(
        Bucket=bucket,
        Key=campaign_paths.consent_event(event_id),
        Body=json.dumps(event, separators=(",", ":")).encode("utf-8"),
        ContentType="application/json",
        IfNoneMatch="*",
    )

    key = campaign_paths.consent_index
    for attempt in range(8):
        try:
            obj = s3.get_object(Bucket=bucket, Key=key)
            existing = obj["Body"].read().decode("utf-8")
            etag = obj.get("ETag")
        except ClientError as exc:
            code = str(exc.response.get("Error", {}).get("Code", ""))
            if code not in {"NoSuchKey", "404", "NotFound"}:
                raise
            existing = ""
            etag = None

        rows = list(csv.reader(io.StringIO(existing), delimiter=UNIT_SEPARATOR))
        if rows and tuple(rows[0]) != INDEX_COLUMNS:
            raise ValueError(f"Unsupported SMS consent index schema at s3://{bucket}/{key}")
        records = {
            row[0]: dict(zip(INDEX_COLUMNS, row))
            for row in rows[1:]
            if len(row) == len(INDEX_COLUMNS)
        } if rows else {}
        current = records.get(normalized)
        if current and current["updated_at_utc"] > timestamp:
            return event_id
        records[normalized] = {
            "phone_e164": normalized,
            "status": "opted_out",
            "purpose": "customer-care-replies",
            "updated_at_utc": timestamp,
            "event_id": event_id,
        }
        output = io.StringIO(newline="")
        writer = csv.writer(output, delimiter=UNIT_SEPARATOR, lineterminator="\n")
        writer.writerow(INDEX_COLUMNS)
        for number in sorted(records):
            writer.writerow([records[number][col] for col in INDEX_COLUMNS])
        args = {
            "Bucket": bucket,
            "Key": key,
            "Body": output.getvalue().encode("utf-8"),
            "ContentType": "text/plain; charset=utf-8",
        }
        args["IfNoneMatch" if etag is None else "IfMatch"] = "*" if etag is None else etag
        try:
            s3.put_object(**args)
            return event_id
        except ClientError as exc:
            code = str(exc.response.get("Error", {}).get("Code", ""))
            if code not in {"PreconditionFailed", "ConditionalRequestConflict", "412"}:
                raise
            time.sleep(min(0.025 * (2 ** attempt), 0.5))
    raise RuntimeError("SMS consent index remained busy while recording opt-out")
