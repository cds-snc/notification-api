import json
import re
from urllib.parse import urlsplit

from notifications_utils.safe_https import SafeHTTPSClient

safe_https_client = SafeHTTPSClient()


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
