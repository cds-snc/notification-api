import json

import pytest
from notifications_utils.safe_https import (
    DNSAddressResolver,
    HTTPSPolicyError,
    HTTPSResponse,
    HTTPSTransportError,
    ResolvedAddress,
    SafeHTTPSClient,
    SystemAddressResolver,
)
from requests.exceptions import ConnectionError, SSLError, Timeout

from app.callbacks import CallbackHTTPError, callback_origin, get_callback_resolver, post_callback
from tests.conftest import set_config


class Resolver:
    def __init__(self, addresses):
        self.addresses = addresses

    def resolve(self, hostname, port):
        return self.addresses


class Connector:
    def __init__(self, error=None):
        self.error = error
        self.calls = []

    def connect(self, address, timeout):
        self.calls.append((address, timeout))
        if self.error:
            raise self.error
        raise AssertionError("connector should not be called")


@pytest.mark.usefixtures("notify_api")
def test_post_callback_preserves_payload_and_bearer_auth(mocker):
    response = HTTPSResponse(status_code=204, reason="", headers=(), body=b"")
    mocked_post = mocker.patch("app.callbacks.safe_https_client.post", return_value=response)
    unprotected_request = mocker.patch("app.callbacks.request")
    payload = {"notification_id": "notification-id"}

    result = post_callback("https://callback.example/hook", payload, "secret-token", timeout=5)

    assert result is response
    mocked_post.assert_called_once_with(
        "https://callback.example/hook",
        body=json.dumps(payload),
        headers={
            "Content-Type": "application/json",
            "Authorization": "Bearer secret-token",
        },
        timeout=5,
    )
    unprotected_request.assert_not_called()


@pytest.mark.parametrize("status_code", [200, 204, 304])
def test_post_callback_without_ssrf_protection_uses_requests(notify_api, mocker, status_code):
    response = mocker.Mock(status_code=status_code)
    mocked_request = mocker.patch("app.callbacks.request", return_value=response)
    safe_post = mocker.patch("app.callbacks.safe_https_client.post")
    payload = {"notification_id": "notification-id"}

    with set_config(notify_api, "FF_CALLBACK_SSRF_PROTECTION", False):
        result = post_callback("https://10.0.0.1/hook", payload, "secret-token", timeout=5)

    assert result is response
    mocked_request.assert_called_once_with(
        method="POST",
        url="https://10.0.0.1/hook",
        data=json.dumps(payload),
        headers={
            "Content-Type": "application/json",
            "Authorization": "Bearer secret-token",
        },
        timeout=5,
    )
    safe_post.assert_not_called()


@pytest.mark.parametrize("status_code", [400, 429, 500])
def test_post_callback_without_ssrf_protection_raises_for_error_status(notify_api, mocker, status_code):
    mocker.patch("app.callbacks.request", return_value=mocker.Mock(status_code=status_code))

    with set_config(notify_api, "FF_CALLBACK_SSRF_PROTECTION", False), pytest.raises(CallbackHTTPError) as error:
        post_callback("https://callback.example/hook", {}, "secret-token", timeout=5)

    assert error.value.status_code == status_code


@pytest.mark.parametrize("exception", [ConnectionError, SSLError, Timeout])
def test_post_callback_without_ssrf_protection_raises_retryable_transport_error(notify_api, mocker, exception):
    mocker.patch("app.callbacks.request", side_effect=exception("https://callback.example/hook?token=secret"))

    with set_config(notify_api, "FF_CALLBACK_SSRF_PROTECTION", False), pytest.raises(HTTPSTransportError) as error:
        post_callback("https://callback.example/hook?token=secret", {}, "secret-token", timeout=5)

    assert error.value.retryable
    assert error.value.code == exception.__name__
    assert "secret" not in str(error.value)


@pytest.mark.parametrize("status_code", [301, 302, 307, 400, 429, 500])
@pytest.mark.usefixtures("notify_api")
def test_post_callback_raises_for_error_status_without_exposing_response_body(mocker, status_code):
    mocked_post = mocker.patch(
        "app.callbacks.safe_https_client.post",
        return_value=HTTPSResponse(status_code=status_code, reason="", headers=(), body=b"secret response"),
    )

    with pytest.raises(CallbackHTTPError) as error:
        post_callback("https://callback.example/hook", {"id": "notification-id"}, "secret-token", timeout=5)

    assert error.value.status_code == status_code
    assert "secret response" not in str(error.value)
    mocked_post.assert_called_once()


@pytest.mark.parametrize(
    "url,origin",
    [
        ("https://user:secret@example.com:8443/path?token=secret#fragment", "https://example.com:8443"),
        ("https://[::1]:443/path?token=secret", "https://[::1]:443"),
        ("https://example.com:invalid/?token=secret", "[invalid origin]"),
        ("https://example.com%0asecret/path", "[invalid origin]"),
    ],
)
def test_callback_origin_excludes_secrets(url, origin):
    assert callback_origin(url) == origin


@pytest.mark.parametrize(
    "addresses",
    [
        [ResolvedAddress.from_ip("127.0.0.1")],
        [ResolvedAddress.from_ip("169.254.169.254")],
        [
            ResolvedAddress.from_ip("93.184.216.34"),
            ResolvedAddress.from_ip("10.0.0.1"),
        ],
    ],
)
@pytest.mark.usefixtures("notify_api")
def test_post_callback_rejects_unsafe_resolver_answers_before_connector(mocker, addresses):
    connector = Connector()
    client = SafeHTTPSClient(resolver=Resolver(addresses), connector=connector)
    mocker.patch("app.callbacks.safe_https_client", client)

    with pytest.raises(HTTPSPolicyError):
        post_callback("https://callback.example/hook", {"id": "notification-id"}, "secret-token", timeout=5)

    assert connector.calls == []
    client.close()


@pytest.mark.usefixtures("notify_api")
def test_post_callback_propagates_real_safe_transport_failure(mocker):
    connector = Connector(error=TimeoutError())
    client = SafeHTTPSClient(
        resolver=Resolver([ResolvedAddress.from_ip("93.184.216.34")]),
        connector=connector,
    )
    mocker.patch("app.callbacks.safe_https_client", client)

    with pytest.raises(HTTPSTransportError) as error:
        post_callback("https://callback.example/hook", {"id": "notification-id"}, "secret-token", timeout=5)

    assert error.value.category == "transport"
    assert connector.calls
    client.close()


def test_get_callback_resolver_defaults_to_bounded_dns_resolver(notify_api):
    with notify_api.app_context():
        resolver = get_callback_resolver()

    assert isinstance(resolver, DNSAddressResolver)
    assert resolver.timeout == 2.0
    assert resolver.lifetime == 5.0


def test_get_callback_resolver_applies_configured_timeouts_and_system_fallback(notify_api, mocker):
    with notify_api.app_context():
        mocker.patch.dict(
            notify_api.config,
            {
                "CALLBACK_DNS_TIMEOUT_SECONDS": 1.25,
                "CALLBACK_DNS_LIFETIME_SECONDS": 3.5,
            },
        )
        bounded_resolver = get_callback_resolver()
        assert isinstance(bounded_resolver, DNSAddressResolver)
        assert bounded_resolver.timeout == 1.25
        assert bounded_resolver.lifetime == 3.5

        mocker.patch.dict(notify_api.config, {"CALLBACK_DNS_USE_SYSTEM_RESOLVER": True})
        fallback_resolver = get_callback_resolver()
        assert isinstance(fallback_resolver, SystemAddressResolver)
