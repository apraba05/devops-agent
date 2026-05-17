"""Webhook signature verification helpers."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import re
from typing import Any
from urllib.parse import urlparse
from urllib.request import urlopen

import structlog

logger = structlog.get_logger(__name__)

_SNS_HOST_PATTERN = re.compile(
    r"^sns\.[a-zA-Z0-9\-]{1,63}\.amazonaws\.com(\.cn)?$",
)


def verify_github_signature(body: bytes, signature_header: str | None) -> bool:
    """Validate GitHub X-Hub-Signature-256 header."""
    secret = os.environ.get("GITHUB_WEBHOOK_SECRET", "").strip()
    if not secret:
        logger.warning("github_webhook_secret_unset")
        return False
    if not signature_header or not signature_header.startswith("sha256="):
        return False

    expected = signature_header.removeprefix("sha256=")
    digest = hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(digest, expected)


def _sns_string_to_sign(message: dict[str, Any]) -> str:
    msg_type = message.get("Type", "")
    if msg_type == "Notification":
        keys = ["Message", "MessageId", "Subject", "Timestamp", "TopicArn", "Type"]
    elif msg_type in ("SubscriptionConfirmation", "UnsubscribeConfirmation"):
        keys = ["Message", "MessageId", "SubscribeURL", "Timestamp", "Token", "TopicArn", "Type"]
    else:
        raise ValueError(f"Unsupported SNS message type: {msg_type}")

    parts: list[str] = []
    for key in keys:
        if key in message and message[key] is not None:
            parts.append(key)
            parts.append(str(message[key]))
    return "\n".join(parts) + "\n"


def verify_sns_signature(message: dict[str, Any]) -> bool:
    """Validate an AWS SNS message signature (RSA-SHA1)."""
    signing_cert_url = message.get("SigningCertURL", "")
    signature_b64 = message.get("Signature", "")
    if not signing_cert_url or not signature_b64:
        return False

    parsed = urlparse(signing_cert_url)
    if parsed.scheme != "https" or not _SNS_HOST_PATTERN.match(parsed.netloc):
        logger.warning("sns_invalid_cert_host", host=parsed.netloc)
        return False

    try:
        with urlopen(signing_cert_url, timeout=5) as response:  # noqa: S310
            cert_pem = response.read()
    except OSError as exc:
        logger.warning("sns_cert_fetch_failed", error=str(exc))
        return False

    try:
        from cryptography.hazmat.primitives import hashes, serialization
        from cryptography.hazmat.primitives.asymmetric import padding
    except ImportError:
        logger.warning("sns_verify_missing_cryptography")
        return False

    cert = serialization.load_pem_x509_certificate(cert_pem)
    public_key = cert.public_key()
    string_to_sign = _sns_string_to_sign(message).encode()
    signature = base64.b64decode(signature_b64)

    try:
        public_key.verify(signature, string_to_sign, padding.PKCS1v15(), hashes.SHA1())
        return True
    except Exception:
        logger.warning("sns_signature_invalid")
        return False


def parse_sns_body(raw: bytes) -> dict[str, Any]:
    """Parse SNS POST body (JSON or form-encoded)."""
    text = raw.decode("utf-8")
    try:
        payload = json.loads(text)
        if isinstance(payload, dict):
            return payload
    except json.JSONDecodeError:
        pass

    from urllib.parse import parse_qs

    parsed = parse_qs(text)
    return {k: v[0] if len(v) == 1 else v for k, v in parsed.items()}
