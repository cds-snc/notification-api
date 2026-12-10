import pytest
from flask import Flask

from app.v2.api_spec.get_api_spec import v2_api_spec_blueprint


@pytest.fixture
def client():
    app = Flask(__name__)
    app.register_blueprint(v2_api_spec_blueprint)
    app.config.update(
        TESTING=True,
        FF_ENABLE_INLINE_IMAGES=False,
        FF_DATA_RATES_NOTICE=False,
    )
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
def test_get_api_spec_reflects_data_rates_notice_config(client, path):
    client.application.config["FF_DATA_RATES_NOTICE"] = True
    response = client.get(path)

    assert response.status_code == 200
    assert b"skip_data_rates_notice" in response.data
    assert b"DataRatesNoticeRequiredError" in response.data

    client.application.config["FF_DATA_RATES_NOTICE"] = False
    response = client.get(path)

    assert response.status_code == 200
    assert b"skip_data_rates_notice" not in response.data
    assert b"DataRatesNoticeRequiredError" not in response.data
