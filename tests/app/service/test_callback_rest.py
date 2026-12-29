import uuid

import pytest
from notifications_utils.safe_https import (
    DNS_RESOLUTION_FAILED,
    DNSAddressResolver,
    HTTPSPolicyError,
    HTTPSTransportError,
    ResolvedAddress,
    SystemAddressResolver,
)
from notifications_utils.safe_https import validate as real_validate

from app.models import ServiceCallbackApi, ServiceInboundApi
from tests.app.db import create_service_callback_api, create_service_inbound_api
from tests.conftest import set_config


@pytest.fixture(autouse=True)
def mock_callback_url_validation(mocker):
    return mocker.patch("app.service.callback_url_validation.validate_safe_https_url")


def test_create_service_inbound_api(admin_request, sample_service):
    data = {
        "url": "https://some_service/inbound-sms",
        "bearer_token": "some-unique-string",
        "updated_by_id": str(sample_service.users[0].id),
    }
    resp_json = admin_request.post(
        "service_callback.create_service_inbound_api",
        service_id=sample_service.id,
        _data=data,
        _expected_status=201,
    )

    resp_json = resp_json["data"]
    assert resp_json["id"]
    assert resp_json["service_id"] == str(sample_service.id)
    assert resp_json["url"] == "https://some_service/inbound-sms"
    assert resp_json["updated_by_id"] == str(sample_service.users[0].id)
    assert resp_json["created_at"]
    assert not resp_json["updated_at"]


def test_set_service_inbound_api_raises_404_when_service_does_not_exist(admin_request):
    data = {
        "url": "https://some_service/inbound-sms",
        "bearer_token": "some-unique-string",
        "updated_by_id": str(uuid.uuid4()),
    }
    response = admin_request.post(
        "service_callback.create_service_inbound_api",
        service_id=uuid.uuid4(),
        _data=data,
        _expected_status=404,
    )
    assert response["message"] == "No result found"


def test_update_service_inbound_api_updates_url(admin_request, sample_service):
    service_inbound_api = create_service_inbound_api(service=sample_service, url="https://original_url.com")

    data = {
        "url": "https://another_url.com",
        "updated_by_id": str(sample_service.users[0].id),
    }

    response = admin_request.post(
        "service_callback.update_service_inbound_api",
        service_id=sample_service.id,
        inbound_api_id=service_inbound_api.id,
        _data=data,
    )

    assert response["data"]["url"] == "https://another_url.com"
    assert service_inbound_api.url == "https://another_url.com"


def test_update_service_inbound_api_updates_bearer_token(admin_request, sample_service):
    service_inbound_api = create_service_inbound_api(service=sample_service, bearer_token="some_super_secret")
    data = {
        "bearer_token": "different_token",
        "updated_by_id": str(sample_service.users[0].id),
    }

    admin_request.post(
        "service_callback.update_service_inbound_api",
        service_id=sample_service.id,
        inbound_api_id=service_inbound_api.id,
        _data=data,
    )
    assert service_inbound_api.bearer_token == "different_token"


def test_fetch_service_inbound_api(admin_request, sample_service):
    service_inbound_api = create_service_inbound_api(service=sample_service)

    response = admin_request.get(
        "service_callback.fetch_service_inbound_api",
        service_id=sample_service.id,
        inbound_api_id=service_inbound_api.id,
    )
    assert response["data"] == service_inbound_api.serialize()


def test_delete_service_inbound_api(admin_request, sample_service):
    service_inbound_api = create_service_inbound_api(sample_service)

    response = admin_request.delete(
        "service_callback.remove_service_inbound_api",
        service_id=sample_service.id,
        inbound_api_id=service_inbound_api.id,
    )

    assert response is None
    assert ServiceInboundApi.query.count() == 0


def test_create_service_callback_api(admin_request, sample_service):
    data = {
        "url": "https://some_service/delivery-receipt-endpoint",
        "bearer_token": "some-unique-string",
        "updated_by_id": str(sample_service.users[0].id),
    }

    resp_json = admin_request.post(
        "service_callback.create_service_callback_api",
        service_id=sample_service.id,
        _data=data,
        _expected_status=201,
    )

    resp_json = resp_json["data"]
    assert resp_json["id"]
    assert resp_json["service_id"] == str(sample_service.id)
    assert resp_json["url"] == "https://some_service/delivery-receipt-endpoint"
    assert resp_json["updated_by_id"] == str(sample_service.users[0].id)
    assert resp_json["created_at"]
    assert not resp_json["updated_at"]


def test_set_service_callback_api_raises_404_when_service_does_not_exist(admin_request, notify_db_session):
    data = {
        "url": "https://some_service/delivery-receipt-endpoint",
        "bearer_token": "some-unique-string",
        "updated_by_id": str(uuid.uuid4()),
    }

    resp_json = admin_request.post(
        "service_callback.create_service_callback_api",
        service_id=uuid.uuid4(),
        _data=data,
        _expected_status=404,
    )
    assert resp_json["message"] == "No result found"


def test_update_service_callback_api_updates_url(admin_request, sample_service):
    service_callback_api = create_service_callback_api(service=sample_service, url="https://original_url.com")

    data = {
        "url": "https://another_url.com",
        "updated_by_id": str(sample_service.users[0].id),
    }

    resp_json = admin_request.post(
        "service_callback.update_service_callback_api",
        service_id=sample_service.id,
        callback_api_id=service_callback_api.id,
        _data=data,
    )
    assert resp_json["data"]["url"] == "https://another_url.com"
    assert service_callback_api.url == "https://another_url.com"


def test_update_service_callback_api_updates_bearer_token(admin_request, sample_service):
    service_callback_api = create_service_callback_api(service=sample_service, bearer_token="some_super_secret")
    data = {
        "bearer_token": "different_token",
        "updated_by_id": str(sample_service.users[0].id),
    }

    admin_request.post(
        "service_callback.update_service_callback_api",
        service_id=sample_service.id,
        callback_api_id=service_callback_api.id,
        _data=data,
    )
    assert service_callback_api.bearer_token == "different_token"


def test_fetch_service_callback_api(admin_request, sample_service):
    service_callback_api = create_service_callback_api(service=sample_service)

    response = admin_request.get(
        "service_callback.fetch_service_callback_api",
        service_id=sample_service.id,
        callback_api_id=service_callback_api.id,
    )

    assert response["data"] == service_callback_api.serialize()


def test_delete_service_callback_api(admin_request, sample_service):
    service_callback_api = create_service_callback_api(sample_service)

    response = admin_request.delete(
        "service_callback.remove_service_callback_api",
        service_id=sample_service.id,
        callback_api_id=service_callback_api.id,
    )

    assert response is None
    assert ServiceCallbackApi.query.count() == 0


class TestSuspendCallbackApi:
    @pytest.mark.parametrize("suspend_unsuspend", [True, False])
    def test_suspend_callback_api(self, admin_request, sample_service, suspend_unsuspend):
        service_callback_api = create_service_callback_api(sample_service)

        data = {
            "suspend_unsuspend": suspend_unsuspend,
            "updated_by_id": str(sample_service.users[0].id),
        }
        admin_request.post(
            "service_callback.suspend_callback_api",
            service_id=sample_service.id,
            _data=data,
        )
        callback = ServiceCallbackApi.query.get(service_callback_api.id)
        assert callback.is_suspended is suspend_unsuspend
        assert callback.updated_by_id == sample_service.users[0].id


@pytest.mark.parametrize(
    "url",
    [
        "https://localhost/callback",
        "https://localhost./callback",
        "https://localhost:8080/callback",
        "https://127.0.0.1/callback",
        "https://127.0.0.2/callback",
        "https://127.255.255.255/callback",
        "https://127.0.0.1:443/callback",
        "https://[::1]/callback",
        "https://[0:0:0:0:0:0:0:1]/callback",
        "https://sub.localhost/callback",
    ],
)
@pytest.mark.usefixtures("notify_api")
def test_validate_callback_url_rejects_localhost_urls(url, mocker, mock_callback_url_validation):
    from app.errors import InvalidRequest
    from app.service.callback_url_validation import validate_callback_url

    mock_callback_url_validation.side_effect = real_validate
    mocker.patch(
        "app.service.callback_url_validation.get_callback_resolver",
        return_value=mocker.Mock(resolve=mocker.Mock(return_value=(ResolvedAddress.from_ip("127.0.0.1"),))),
    )

    with pytest.raises(InvalidRequest):
        validate_callback_url(url)


@pytest.mark.parametrize(
    "url",
    [
        "https://8.8.8.8/callback",
        "https://[2606:4700:4700::1111]/callback",
    ],
)
@pytest.mark.usefixtures("notify_api")
def test_validate_callback_url_allows_public_addresses(url, mock_callback_url_validation):
    from app.service.callback_url_validation import validate_callback_url

    mock_callback_url_validation.side_effect = real_validate
    validate_callback_url(url)


@pytest.mark.usefixtures("notify_api")
def test_localhost_is_rejected_without_dns_lookup(mock_callback_url_validation):
    from app.errors import InvalidRequest
    from app.service.callback_url_validation import validate_callback_url

    with pytest.raises(InvalidRequest):
        validate_callback_url("https://sub.localhost/callback")
    mock_callback_url_validation.assert_not_called()


@pytest.mark.parametrize(
    "url",
    [
        "https://localhost/callback",
        "https://127.0.0.1/callback",
        "https://127.0.0.2/callback",
        "https://[::1]/callback",
    ],
)
def test_create_inbound_api_rejects_localhost(admin_request, sample_service, url, mocker, mock_callback_url_validation):
    mock_callback_url_validation.side_effect = real_validate
    mocker.patch(
        "app.service.callback_url_validation.get_callback_resolver",
        return_value=mocker.Mock(resolve=mocker.Mock(return_value=(ResolvedAddress.from_ip("127.0.0.1"),))),
    )
    data = {
        "url": url,
        "bearer_token": "some-unique-string",
        "updated_by_id": str(sample_service.users[0].id),
    }
    resp_json = admin_request.post(
        "service_callback.create_service_inbound_api",
        service_id=sample_service.id,
        _data=data,
        _expected_status=400,
    )
    assert "localhost" in resp_json["message"]["url"][0].lower()
    assert resp_json["message"]["code"] == "callback_url_not_allowed"


@pytest.mark.parametrize(
    "url",
    [
        "https://localhost/callback",
        "https://127.0.0.1/callback",
        "https://127.0.0.2/callback",
        "https://[::1]/callback",
    ],
)
def test_create_callback_api_rejects_localhost(admin_request, sample_service, url, mocker, mock_callback_url_validation):
    mock_callback_url_validation.side_effect = real_validate
    mocker.patch(
        "app.service.callback_url_validation.get_callback_resolver",
        return_value=mocker.Mock(resolve=mocker.Mock(return_value=(ResolvedAddress.from_ip("127.0.0.1"),))),
    )
    data = {
        "url": url,
        "bearer_token": "some-unique-string",
        "updated_by_id": str(sample_service.users[0].id),
    }
    resp_json = admin_request.post(
        "service_callback.create_service_callback_api",
        service_id=sample_service.id,
        _data=data,
        _expected_status=400,
    )
    assert "localhost" in resp_json["message"]["url"][0].lower()
    assert resp_json["message"]["code"] == "callback_url_not_allowed"


@pytest.mark.parametrize(
    "endpoint,model",
    [
        ("service_callback.create_service_inbound_api", ServiceInboundApi),
        ("service_callback.create_service_callback_api", ServiceCallbackApi),
    ],
)
def test_callback_url_policy_rejection_is_field_level_and_does_not_persist(
    admin_request,
    sample_service,
    mock_callback_url_validation,
    endpoint,
    model,
):
    mock_callback_url_validation.side_effect = HTTPSPolicyError("unsafe_address")
    data = {
        "url": "https://callback.example/hook",
        "bearer_token": "some-unique-string",
        "updated_by_id": str(sample_service.users[0].id),
    }

    response = admin_request.post(
        endpoint,
        service_id=sample_service.id,
        _data=data,
        _expected_status=400,
    )

    assert response["message"]["code"] == "callback_url_not_allowed"
    assert response["message"]["url"]
    assert model.query.filter_by(service_id=sample_service.id).count() == 0


@pytest.mark.parametrize(
    "endpoint,create_callback,id_key",
    [
        ("service_callback.update_service_inbound_api", create_service_inbound_api, "inbound_api_id"),
        ("service_callback.update_service_callback_api", create_service_callback_api, "callback_api_id"),
    ],
)
def test_callback_update_rejects_policy_violation_without_changing_record(
    admin_request,
    sample_service,
    mock_callback_url_validation,
    endpoint,
    create_callback,
    id_key,
):
    callback = create_callback(service=sample_service, url="https://callback.example/original")
    mock_callback_url_validation.side_effect = HTTPSPolicyError("unsafe_address")
    data = {
        "url": "https://callback.example/unsafe",
        "updated_by_id": str(sample_service.users[0].id),
    }

    response = admin_request.post(
        endpoint,
        _data=data,
        _expected_status=400,
        service_id=sample_service.id,
        **{id_key: callback.id},
    )

    assert response["message"]["code"] == "callback_url_not_allowed"
    assert callback.url == "https://callback.example/original"


@pytest.mark.parametrize("url", ["not a url", "https not a url", "http://valid.com"])
@pytest.mark.parametrize(
    "endpoint,model",
    [
        ("service_callback.create_service_inbound_api", ServiceInboundApi),
        ("service_callback.create_service_callback_api", ServiceCallbackApi),
    ],
)
def test_invalid_callback_url_uses_policy_error_contract(
    admin_request, sample_service, mock_callback_url_validation, url, endpoint, model
):
    mock_callback_url_validation.side_effect = real_validate
    response = admin_request.post(
        endpoint,
        service_id=sample_service.id,
        _data={
            "url": url,
            "bearer_token": "some-unique-string",
            "updated_by_id": str(sample_service.users[0].id),
        },
        _expected_status=400,
    )

    assert response["message"]["code"] == "callback_url_not_allowed"
    assert response["message"]["url"]
    assert model.query.filter_by(service_id=sample_service.id).count() == 0


@pytest.mark.parametrize("error_code", ["dns_resolution_failed", "dns_no_addresses"])
@pytest.mark.parametrize(
    "endpoint,model",
    [
        ("service_callback.create_service_inbound_api", ServiceInboundApi),
        ("service_callback.create_service_callback_api", ServiceCallbackApi),
    ],
)
def test_callback_create_dns_failure_is_retryable_server_error(
    admin_request, sample_service, mock_callback_url_validation, endpoint, model, error_code
):
    mock_callback_url_validation.side_effect = HTTPSTransportError(error_code, details={"hostname": "secret.example"})
    response = admin_request.post(
        endpoint,
        service_id=sample_service.id,
        _data={
            "url": "https://callback.example/hook",
            "bearer_token": "some-unique-string",
            "updated_by_id": str(sample_service.users[0].id),
        },
        _expected_status=503,
    )
    assert response["message"]["code"] == "callback_url_unresolvable"
    assert response["message"]["url"]
    assert "secret.example" not in str(response)
    assert model.query.filter_by(service_id=sample_service.id).count() == 0


@pytest.mark.parametrize("error_code", ["dns_resolution_failed", "dns_no_addresses"])
@pytest.mark.parametrize(
    "endpoint,create_callback,id_key",
    [
        ("service_callback.update_service_inbound_api", create_service_inbound_api, "inbound_api_id"),
        ("service_callback.update_service_callback_api", create_service_callback_api, "callback_api_id"),
    ],
)
def test_callback_update_dns_failure_preserves_record(
    admin_request, sample_service, mock_callback_url_validation, endpoint, create_callback, id_key, error_code
):
    callback = create_callback(service=sample_service, url="https://callback.example/original")
    mock_callback_url_validation.side_effect = HTTPSTransportError(error_code)
    response = admin_request.post(
        endpoint,
        service_id=sample_service.id,
        _data={"url": "https://callback.example/new", "updated_by_id": str(sample_service.users[0].id)},
        _expected_status=503,
        **{id_key: callback.id},
    )
    assert response["message"]["code"] == "callback_url_unresolvable"
    assert callback.url == "https://callback.example/original"


@pytest.mark.parametrize(
    "endpoint,create_callback,id_key",
    [
        ("service_callback.update_service_inbound_api", create_service_inbound_api, "inbound_api_id"),
        ("service_callback.update_service_callback_api", create_service_callback_api, "callback_api_id"),
    ],
)
def test_callback_token_update_does_not_resolve_existing_url(
    admin_request, sample_service, mock_callback_url_validation, endpoint, create_callback, id_key
):
    callback = create_callback(service=sample_service, bearer_token="old-secret-token")
    admin_request.post(
        endpoint,
        service_id=sample_service.id,
        _data={"bearer_token": "new-secret-token", "updated_by_id": str(sample_service.users[0].id)},
        **{id_key: callback.id},
    )
    mock_callback_url_validation.assert_not_called()
    assert callback.bearer_token == "new-secret-token"


def test_validate_callback_url_uses_configured_resolver_and_maps_dns_timeout(notify_api, mocker, mock_callback_url_validation):
    from app.service.callback_url_validation import CallbackURLError, validate_callback_url

    mock_callback_url_validation.side_effect = real_validate
    failing_resolve = mocker.patch.object(
        DNSAddressResolver,
        "resolve",
        side_effect=HTTPSTransportError(
            DNS_RESOLUTION_FAILED,
            details={"exception_type": "LifetimeTimeout", "hostname": "callback.example", "port": 443},
        ),
    )

    with notify_api.app_context():
        mocker.patch.dict(
            notify_api.config,
            {"CALLBACK_DNS_TIMEOUT_SECONDS": 1.5, "CALLBACK_DNS_LIFETIME_SECONDS": 3.0},
        )
        with pytest.raises(CallbackURLError) as exc_info:
            validate_callback_url("https://callback.example/hook")

    assert exc_info.value.status_code == 503
    assert exc_info.value.message["code"] == "callback_url_unresolvable"
    failing_resolve.assert_called_once_with("callback.example", 443)
    _, kwargs = mock_callback_url_validation.call_args
    assert isinstance(kwargs["resolver"], DNSAddressResolver)
    assert kwargs["resolver"].timeout == 1.5
    assert kwargs["resolver"].lifetime == 3.0


def test_validate_callback_url_supports_system_resolver_fallback(notify_api, mocker, mock_callback_url_validation):
    from app.service.callback_url_validation import validate_callback_url

    mock_callback_url_validation.side_effect = real_validate
    system_resolve = mocker.patch.object(
        SystemAddressResolver,
        "resolve",
        return_value=(ResolvedAddress.from_ip("93.184.216.34"),),
    )

    with notify_api.app_context():
        mocker.patch.dict(notify_api.config, {"CALLBACK_DNS_USE_SYSTEM_RESOLVER": True})
        validate_callback_url("https://callback.example/hook")

    system_resolve.assert_called_once_with("callback.example", 443)
    _, kwargs = mock_callback_url_validation.call_args
    assert isinstance(kwargs["resolver"], SystemAddressResolver)


@pytest.mark.parametrize(
    "endpoint",
    ["service_callback.create_service_inbound_api", "service_callback.create_service_callback_api"],
)
def test_create_api_without_ssrf_protection_accepts_private_address(
    notify_api, admin_request, sample_service, mock_callback_url_validation, endpoint
):
    data = {
        "url": "https://10.0.0.1/callback",
        "bearer_token": "some-unique-string",
        "updated_by_id": str(sample_service.users[0].id),
    }

    with set_config(notify_api, "FF_CALLBACK_SSRF_PROTECTION", False):
        admin_request.post(endpoint, service_id=sample_service.id, _data=data, _expected_status=201)

    mock_callback_url_validation.assert_not_called()


@pytest.mark.parametrize(
    "url, expected_error",
    [
        (
            "http://example.com/callback",
            {"errors": [{"error": "ValidationError", "message": "url is not a valid https url"}], "status_code": 400},
        ),
        ("https://localhost./callback", {"result": "error", "message": "Callback URL must not point to localhost"}),
        ("https://sub.localhost/callback", {"result": "error", "message": "Callback URL must not point to localhost"}),
        ("https://[::1]/callback", {"result": "error", "message": "Callback URL must not point to localhost"}),
    ],
)
def test_create_callback_api_without_ssrf_protection_returns_previous_errors(
    notify_api, admin_request, sample_service, url, expected_error
):
    data = {
        "url": url,
        "bearer_token": "some-unique-string",
        "updated_by_id": str(sample_service.users[0].id),
    }

    with set_config(notify_api, "FF_CALLBACK_SSRF_PROTECTION", False):
        response = admin_request.post(
            "service_callback.create_service_callback_api",
            service_id=sample_service.id,
            _data=data,
            _expected_status=400,
        )

    assert response == expected_error
