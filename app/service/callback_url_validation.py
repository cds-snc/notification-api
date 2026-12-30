from urllib.parse import urlsplit

from notifications_utils.safe_https import (
    DNS_NO_ADDRESSES,
    DNS_RESOLUTION_FAILED,
    HTTPSPolicyError,
    HTTPSTransportError,
)
from notifications_utils.safe_https import (
    validate as validate_safe_https_url,
)

from app.callbacks import get_callback_resolver
from app.errors import InvalidRequest

CALLBACK_URL_POLICY_MESSAGE = (
    "Callback URL must use HTTPS and point to a public destination; localhost, private, and internal addresses are not allowed."
)


class CallbackURLError(InvalidRequest):
    def __init__(self, code: str, message: str, status_code: int) -> None:
        super().__init__({"url": [message], "code": code}, status_code=status_code)


def validate_callback_url(url: str) -> None:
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
