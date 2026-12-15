import pytest
from flask import Flask

from app.v2.api_spec import get_api_spec


def _create_app(enable_data_rates_notice=False):
    app = Flask(__name__)
    app.config.update(
        TESTING=True,
        FF_ENABLE_INLINE_IMAGES=False,
        FF_DATA_RATES_NOTICE=enable_data_rates_notice,
    )
    get_api_spec.initialize_openapi_specs(app)
    app.register_blueprint(get_api_spec.v2_api_spec_blueprint)
    return app


@pytest.fixture
def client():
    app = _create_app()
    with app.test_client() as client:
        yield client


def test_get_api_spec_en(client):
    response = client.get("/v2/openapi-en")
    assert response.status_code == 200
    assert response.mimetype == "application/yaml"
    assert b"openapi:" in response.data


def test_get_api_spec_fr(client):
    response = client.get("/v2/openapi-fr")
    assert response.status_code == 200
    assert response.mimetype == "application/yaml"
    assert b"openapi:" in response.data
    assert b"API de Notifications" in response.data


def test_get_api_spec_en_not_found(client):
    response = client.get("/v2/openapi-es")
    assert response.status_code == 404


@pytest.mark.parametrize("path", ["/v2/openapi-en", "/v2/openapi-fr"])
@pytest.mark.parametrize("enable_data_rates_notice", [True, False])
def test_get_api_spec_reflects_data_rates_notice_config(path, enable_data_rates_notice):
    app = _create_app(enable_data_rates_notice)
    with app.test_client() as client:
        response = client.get(path)

    assert response.status_code == 200
    assert (b"skip_data_rates_notice" in response.data) is enable_data_rates_notice
    assert (b"DataRatesNoticeRequiredError" in response.data) is enable_data_rates_notice
    assert ("Frais de données s'appliquent.".encode("utf-8") in response.data) is enable_data_rates_notice


def test_openapi_specs_are_rendered_at_startup_only(monkeypatch):
    render = get_api_spec.render_openapi_spec
    render_calls = []

    def track_render_call(*args, **kwargs):
        render_calls.append((args, kwargs))
        return render(*args, **kwargs)

    monkeypatch.setattr(get_api_spec, "render_openapi_spec", track_render_call)
    app = _create_app()
    assert len(render_calls) == 2

    with app.test_client() as client:
        for path in ("/v2/openapi-en", "/v2/openapi-fr"):
            assert client.get(path).status_code == 200
            assert client.get(path).status_code == 200

    assert len(render_calls) == 2


def test_api_startup_initializes_openapi_specs(notify_api):
    specs = notify_api.extensions["v2_openapi_specs"]
    assert "skip_data_rates_notice" in specs["en"]
    assert "skip_data_rates_notice" in specs["fr"]
