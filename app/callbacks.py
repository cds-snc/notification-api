import json
import re
from urllib.parse import urlsplit

from flask import current_app, has_app_context
from notifications_utils.safe_https import (
    AddressResolver,
    DNSAddressResolver,
    HTTPSTransportError,
    SafeHTTPSClient,
    SystemAddressResolver,
)
from requests import RequestException, request

from app.config import Config


def is_callback_ssrf_protection_enabled() -> bool:
    return current_app.config["FF_CALLBACK_SSRF_PROTECTION"]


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
    send = _post_with_safe_https if is_callback_ssrf_protection_enabled() else _post_with_requests
    return send(
        url,
        body=json.dumps(payload),
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {bearer_token}",
        },
        timeout=timeout,
    )


def _post_with_safe_https(url, body, headers, timeout):
    response = safe_https_client.post(url, body=body, headers=headers, timeout=timeout)
    if response.status_code >= 300:
        raise CallbackHTTPError(response.status_code)
    return response


def _post_with_requests(url, body, headers, timeout):
    """Previous transport, without SSRF protection. Raises the same exceptions as the safe one."""
    try:
        response = request(method="POST", url=url, data=body, headers=headers, timeout=timeout)
    except RequestException as e:
        # Retryable, as before. Drop the cause: its message can contain the full callback URL.
        raise HTTPSTransportError(type(e).__name__) from None
    if response.status_code >= 400:
        raise CallbackHTTPError(response.status_code)
    return response
