import json
import re
from urllib.parse import urlsplit

from flask import current_app, has_app_context
from notifications_utils.safe_https import (
    AddressResolver,
    DNSAddressResolver,
    SafeHTTPSClient,
    SystemAddressResolver,
)

from app.config import Config


def get_callback_resolver() -> AddressResolver:
    config = current_app.config if has_app_context() else None
    use_system_resolver = bool(
        config.get("CALLBACK_DNS_USE_SYSTEM_RESOLVER", Config.CALLBACK_DNS_USE_SYSTEM_RESOLVER)
        if config is not None
        else Config.CALLBACK_DNS_USE_SYSTEM_RESOLVER
    )
    if use_system_resolver:
        return SystemAddressResolver()

    timeout = float(
        config.get("CALLBACK_DNS_TIMEOUT_SECONDS", Config.CALLBACK_DNS_TIMEOUT_SECONDS)
        if config is not None
        else Config.CALLBACK_DNS_TIMEOUT_SECONDS
    )
    lifetime = float(
        config.get("CALLBACK_DNS_LIFETIME_SECONDS", Config.CALLBACK_DNS_LIFETIME_SECONDS)
        if config is not None
        else Config.CALLBACK_DNS_LIFETIME_SECONDS
    )
    return DNSAddressResolver(timeout=timeout, lifetime=lifetime)


safe_https_client = SafeHTTPSClient(resolver=get_callback_resolver())


def callback_origin(url: str) -> str:
    try:
        parsed = urlsplit(url)
        hostname = parsed.hostname
        port = parsed.port
    except ValueError:
        return "[invalid origin]"
    if parsed.scheme not in {"http", "https"} or not hostname or not re.fullmatch(r"[a-zA-Z0-9.:-]+", hostname):
        return "[invalid origin]"
    host = f"[{hostname}]" if ":" in hostname else hostname
    return f"{parsed.scheme}://{host}{f':{port}' if port is not None else ''}"


class CallbackHTTPError(Exception):
    def __init__(self, status_code):
        self.status_code = status_code
        super().__init__(f"callback_http_status_{status_code}")


def post_callback(url, payload, bearer_token, timeout):
    response = safe_https_client.post(
        url,
        body=json.dumps(payload),
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {bearer_token}",
        },
        timeout=timeout,
    )
    if response.status_code >= 300:
        raise CallbackHTTPError(response.status_code)
    return response
