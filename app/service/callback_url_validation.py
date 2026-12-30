import ipaddress
from urllib.parse import urlparse, urlsplit

from notifications_utils.safe_https import (
    DNS_NO_ADDRESSES,
    DNS_RESOLUTION_FAILED,
    HTTPSPolicyError,
    HTTPSTransportError,
)
from notifications_utils.safe_https import (
    validate as validate_safe_https_url,
)

from app.callbacks import get_callback_resolver, is_callback_ssrf_protection_enabled
from app.errors import InvalidRequest
from app.schema_validation import validate
from app.schema_validation.definitions import https_url

CALLBACK_URL_POLICY_MESSAGE = (
    "Callback URL must use HTTPS and point to a public destination; localhost, private, and internal addresses are not allowed."
)


class CallbackURLError(InvalidRequest):
    def __init__(self, code: str, message: str, status_code: int) -> None:
        super().__init__({"url": [message], "code": code}, status_code=status_code)


def validate_callback_url(url: str) -> None:
    if not is_callback_ssrf_protection_enabled():
        _validate_callback_url_without_ssrf_protection(url)
        return

    try:
        hostname = urlsplit(url).hostname
    except ValueError:
        # Let safe_https report malformed URLs through its normal policy error.
        hostname = None
    if hostname and (hostname.rstrip(".") == "localhost" or hostname.rstrip(".").endswith(".localhost")):
        raise CallbackURLError("callback_url_not_allowed", CALLBACK_URL_POLICY_MESSAGE, 400)

    try:
        validate_safe_https_url(url, resolver=get_callback_resolver())
    except HTTPSPolicyError:
        raise CallbackURLError(
            "callback_url_not_allowed",
            CALLBACK_URL_POLICY_MESSAGE,
            400,
        ) from None
    except HTTPSTransportError as error:
        if error.code not in {DNS_RESOLUTION_FAILED, DNS_NO_ADDRESSES}:
            raise
        raise CallbackURLError(
            "callback_url_unresolvable",
            "Unable to resolve the callback URL. Please try again later.",
            503,
        ) from None


def _validate_callback_url_without_ssrf_protection(url: str) -> None:
    """Previous checks: an HTTPS URL that does not reference localhost or a loopback address."""
    validate({"url": url}, {"type": "object", "properties": {"url": https_url}})
    try:
        hostname = (urlparse(url).hostname or "").rstrip(".")
        is_loopback = hostname == "localhost" or hostname.endswith(".localhost")
        if not is_loopback:
            try:
                is_loopback = ipaddress.ip_address(hostname).is_loopback
            except ValueError:
                # Not an IP literal, for example a normal DNS name.
                pass
    except Exception as e:
        raise InvalidRequest("Invalid callback URL", status_code=400) from e
    if is_loopback:
        raise InvalidRequest("Callback URL must not point to localhost", status_code=400)
