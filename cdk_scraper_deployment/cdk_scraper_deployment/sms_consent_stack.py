"""Private S3-backed SMS consent intake for a public static form.

Each accepted opt-in is stored as an immutable JSON event. The per-campaign
``consent/index.usv`` is a concurrency-safe materialized view used by CoCli to
check current consent before sending a customer-care SMS. Neither phone numbers
nor request bodies are written to CloudWatch logs or S3 object keys.
"""

from __future__ import annotations

from typing import Any

import aws_cdk as cdk
from aws_cdk import aws_iam as iam
from aws_cdk import aws_lambda as lambda_
from aws_cdk import aws_logs as logs
from aws_cdk import aws_s3 as s3
from constructs import Construct


_HANDLER_CODE = r'''
import csv
import datetime as dt
import io
import json
import logging
import os
import re
import time
import uuid

import boto3
from botocore.exceptions import ClientError

logger = logging.getLogger()
logger.setLevel(logging.INFO)

s3 = boto3.client("s3")
BUCKET = os.environ["BUCKET_NAME"]
PREFIX = os.environ["CONSENT_PREFIX"]
ORIGIN = os.environ["ALLOWED_ORIGIN"]
FORM_URL = os.environ["FORM_URL"]
PURPOSE = "customer-care-replies"
CONSENT_VERSION = "bizkite-sms-consent-v1"
CONSENT_TEXT = (
    "I agree to receive SMS replies from BizKite LLC about my customer-care "
    "inquiry. Message frequency varies. Message and data rates may apply. "
    "Reply STOP to opt out or HELP for help. Consent is not a condition of purchase."
)
HEADER = ["phone_e164", "status", "purpose", "updated_at_utc", "event_id"]
US = "\x1f"


def _response(status, body):
    return {
        "statusCode": status,
        "headers": {"Content-Type": "application/json", "Cache-Control": "no-store"},
        "body": json.dumps(body),
    }


def _phone_e164(value):
    raw = str(value or "").strip()
    if not raw or len(raw) > 40:
        return None
    digits = re.sub(r"[\s().-]", "", raw)
    if digits.startswith("+"):
        digits = digits[1:]
    if not digits.isdigit():
        return None
    if len(digits) == 10:
        digits = "1" + digits
    if len(digits) != 11 or not digits.startswith("1"):
        return None
    return "+" + digits


def _request_body(event):
    body = event.get("body") or ""
    if event.get("isBase64Encoded"):
        import base64
        body = base64.b64decode(body).decode("utf-8")
    if len(body) > 8192:
        raise ValueError("Request is too large")
    parsed = json.loads(body)
    if not isinstance(parsed, dict):
        raise ValueError("Expected a JSON object")
    return parsed


def _read_index():
    key = PREFIX + "index.usv"
    try:
        response = s3.get_object(Bucket=BUCKET, Key=key)
    except ClientError as exc:
        code = exc.response.get("Error", {}).get("Code")
        if code in ("NoSuchKey", "404", "NotFound"):
            return {}, None
        raise
    text = response["Body"].read().decode("utf-8")
    rows = list(csv.reader(io.StringIO(text), delimiter=US))
    if not rows:
        return {}, response.get("ETag")
    header = rows[0]
    if header != HEADER:
        raise RuntimeError("SMS consent index has an unsupported schema")
    records = {}
    for row in rows[1:]:
        if len(row) == len(HEADER):
            records[row[0]] = dict(zip(HEADER, row))
    return records, response.get("ETag")


def _write_index(records, etag):
    key = PREFIX + "index.usv"
    out = io.StringIO(newline="")
    writer = csv.writer(out, delimiter=US, lineterminator="\n")
    writer.writerow(HEADER)
    for phone in sorted(records):
        writer.writerow([records[phone][col] for col in HEADER])
    args = {
        "Bucket": BUCKET,
        "Key": key,
        "Body": out.getvalue().encode("utf-8"),
        "ContentType": "text/plain; charset=utf-8",
    }
    if etag is None:
        args["IfNoneMatch"] = "*"
    else:
        args["IfMatch"] = etag
    s3.put_object(**args)


def _update_index(phone, event_id, timestamp):
    # Conditional S3 writes prevent concurrent form submissions from silently
    # overwriting each other's current-state rows. The JSON event has already
    # been durably stored and remains the audit source if this retries.
    for attempt in range(8):
        records, etag = _read_index()
        current = records.get(phone)
        if current and current["updated_at_utc"] > timestamp:
            return
        records[phone] = {
            "phone_e164": phone,
            "status": "opted_in",
            "purpose": PURPOSE,
            "updated_at_utc": timestamp,
            "event_id": event_id,
        }
        try:
            _write_index(records, etag)
            return
        except ClientError as exc:
            code = exc.response.get("Error", {}).get("Code")
            if code not in ("PreconditionFailed", "ConditionalRequestConflict", "412"):
                raise
            time.sleep(min(0.025 * (2 ** attempt), 0.5))
    raise RuntimeError("Consent index remained busy; retry the submission")


def handler(event, context):
    headers = {str(k).lower(): str(v) for k, v in (event.get("headers") or {}).items()}
    origin = headers.get("origin")
    if origin != ORIGIN:
        return _response(403, {"success": False, "error": "Origin not allowed"})
    try:
        body = _request_body(event)
    except Exception:
        return _response(400, {"success": False, "error": "Invalid submission"})
    if body.get("website"):
        return _response(400, {"success": False, "error": "Invalid submission"})
    if body.get("consent") is not True or body.get("consent_version") != CONSENT_VERSION:
        return _response(400, {"success": False, "error": "Please check the SMS consent box"})
    phone = _phone_e164(body.get("phone"))
    if not phone:
        return _response(400, {"success": False, "error": "Enter a valid US mobile number"})

    event_id = str(uuid.uuid4())
    timestamp = dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")
    record = {
        "schema_version": 1,
        "event_id": event_id,
        "event_type": "opt_in",
        "status": "opted_in",
        "phone_e164": phone,
        "purpose": PURPOSE,
        "campaign": os.environ["CAMPAIGN_NAME"],
        "occurred_at_utc": timestamp,
        "received_at_utc": timestamp,
        "source": "web_form",
        "form_url": FORM_URL,
        "consent_version": CONSENT_VERSION,
        "consent_text": CONSENT_TEXT,
        "submission_id": str(body.get("submission_id") or event_id)[:80],
    }
    event_key = PREFIX + "events/" + event_id + ".json"
    try:
        s3.put_object(
            Bucket=BUCKET,
            Key=event_key,
            Body=json.dumps(record, ensure_ascii=False, separators=(",", ":")).encode("utf-8"),
            ContentType="application/json",
            IfNoneMatch="*",
        )
        _update_index(phone, event_id, timestamp)
    except Exception as exc:
        # Do not include the request, phone number, or exception payload in
        # logs or the response. S3's event object is retained if index update
        # needs a retry/recovery.
        logger.error("sms_consent_storage_failed event_id=%s error_type=%s", event_id, type(exc).__name__)
        return _response(503, {"success": False, "error": "We could not record consent. Please try again."})

    logger.info("sms_consent_recorded event_id=%s", event_id)
    return _response(200, {"success": True, "message": "Your SMS consent has been recorded."})
'''


class SmsConsentStack(cdk.Stack):
    """Deploy a public, origin-restricted intake endpoint for the SMS form."""

    def __init__(
        self,
        scope: Construct,
        construct_id: str,
        *,
        campaign_name: str,
        data_bucket_name: str,
        allowed_origin: str,
        **kwargs: Any,
    ) -> None:
        super().__init__(scope, construct_id, **kwargs)

        prefix = f"twilio/{campaign_name}/consent/"
        bucket = s3.Bucket.from_bucket_name(self, "DataBucket", data_bucket_name)
        log_group = logs.LogGroup(self, "ConsentFunctionLogGroup")

        self.fn = lambda_.Function(
            self,
            "ConsentFunction",
            runtime=lambda_.Runtime.PYTHON_3_12,
            handler="index.handler",
            code=lambda_.Code.from_inline(_HANDLER_CODE),
            environment={
                "BUCKET_NAME": data_bucket_name,
                "CONSENT_PREFIX": prefix,
                "CAMPAIGN_NAME": campaign_name,
                "ALLOWED_ORIGIN": allowed_origin,
                "FORM_URL": allowed_origin + "/sms-consent/",
            },
            timeout=cdk.Duration.seconds(15),
            log_group=log_group,
        )
        self.fn.add_to_role_policy(
            iam.PolicyStatement(
                actions=["s3:GetObject"],
                resources=[bucket.arn_for_objects(prefix + "index.usv")],
            )
        )
        self.fn.add_to_role_policy(
            iam.PolicyStatement(
                actions=["s3:PutObject"],
                resources=[
                    bucket.arn_for_objects(prefix + "index.usv"),
                    bucket.arn_for_objects(prefix + "events/*"),
                ],
            )
        )
        self.fn_url = self.fn.add_function_url(
            auth_type=lambda_.FunctionUrlAuthType.NONE,
            cors=lambda_.FunctionUrlCorsOptions(
                allowed_origins=[allowed_origin],
                allowed_methods=[lambda_.HttpMethod.POST],
                allowed_headers=["content-type"],
            ),
        )
        cdk.CfnOutput(self, "ConsentPrefix", value=f"s3://{data_bucket_name}/{prefix}")
        cdk.CfnOutput(self, "ConsentFunctionUrl", value=self.fn_url.url)
