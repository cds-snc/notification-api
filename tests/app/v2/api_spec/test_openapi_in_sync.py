import sys
from pathlib import Path

import pytest
import yaml  # type: ignore
from environs import EnvValidationError

ROOT = Path(__file__).resolve().parents[4]
sys.path.insert(0, str(ROOT / "scripts"))

import generate_openapi  # noqa: E402  (import after sys.path edit)


@pytest.mark.parametrize("lang", ["en", "fr"])
def test_generated_openapi_matches_committed_file(lang, monkeypatch):
    monkeypatch.setenv("FF_ENABLE_INLINE_IMAGES", "false")
    monkeypatch.setenv("FF_DATA_RATES_NOTICE", "false")
    committed = (ROOT / "openapi" / f"v2-notifications-api-{lang}.yaml").read_text(encoding="utf-8")

    assert (
        generate_openapi.render(lang) == committed
    ), f"openapi/v2-notifications-api-{lang}.yaml is out of date. Run 'make generate-openapi' and commit the changes."


@pytest.mark.parametrize("lang", ["en", "fr"])
@pytest.mark.parametrize("flag", [None, "false", "true"])
def test_inline_image_documentation_requires_feature_flag(lang, flag, monkeypatch):
    monkeypatch.setenv("FF_DATA_RATES_NOTICE", "false")
    if flag is None:
        monkeypatch.delenv("FF_ENABLE_INLINE_IMAGES", raising=False)
    else:
        monkeypatch.setenv("FF_ENABLE_INLINE_IMAGES", flag)

    rendered = generate_openapi.render(lang)
    spec = yaml.safe_load(rendered)
    schemas = spec["components"]["schemas"]
    examples = spec["paths"]["/v2/notifications/email"]["post"]["requestBody"]["content"]["application/json"]["examples"]
    personalisation = schemas["CreateEmailNotificationRequest"]["properties"]["personalisation"]["additionalProperties"]["oneOf"]

    enabled = flag == "true"
    assert ("InlineImage" in schemas) is enabled
    assert ("with_inline_image" in examples) is enabled
    assert ({"$ref": "#/components/schemas/InlineImage"} in personalisation) is enabled
    assert "FileAttachment" in schemas
    assert "with_file_attachment" in examples
    if not enabled:
        assert "inline" not in rendered.lower()


@pytest.mark.parametrize("lang", ["en", "fr"])
@pytest.mark.parametrize("flag", [None, "false", "true"])
def test_data_rates_notice_documentation_requires_feature_flag(lang, flag, monkeypatch):
    monkeypatch.setenv("FF_ENABLE_INLINE_IMAGES", "false")
    if flag is None:
        monkeypatch.delenv("FF_DATA_RATES_NOTICE", raising=False)
    else:
        monkeypatch.setenv("FF_DATA_RATES_NOTICE", flag)

    rendered = generate_openapi.render(lang)
    spec = yaml.safe_load(rendered)
    schemas = spec["components"]["schemas"]
    enabled = flag == "true"

    assert ("skip_data_rates_notice" in schemas["ManageTemplatePostRequest"]["properties"]) is enabled
    assert ("skip_data_rates_notice" in schemas["ManageTemplatePatchRequest"]["properties"]) is enabled
    assert ("DataRatesNoticeRequiredErrorResponse" in schemas) is enabled

    for path, method in [
        ("/v2/manage-template", "post"),
        ("/v2/manage-template/{template-id}", "patch"),
    ]:
        response = spec["paths"][path][method]["responses"]["400"]
        response_schema = response["content"]["application/json"]["schema"]
        error_refs = [schema.get("$ref") for schema in response_schema["oneOf"]]
        examples = response["content"]["application/json"]["examples"]
        assert ("#/components/schemas/DataRatesNoticeRequiredErrorResponse" in error_refs) is enabled
        assert ("data_rates_notice_required" in examples) is enabled
        if enabled:
            assert not examples["data_rates_notice_required"]["value"]["suggested_content"].endswith("\n")

    if not enabled:
        assert "DataRatesNoticeRequiredError" not in rendered
        assert "skip_data_rates_notice" not in rendered


def test_invalid_inline_image_feature_flag_is_rejected(monkeypatch):
    monkeypatch.setenv("FF_ENABLE_INLINE_IMAGES", "invalid")

    with pytest.raises(EnvValidationError):
        generate_openapi.render("en")


def test_invalid_data_rates_notice_feature_flag_is_rejected(monkeypatch):
    monkeypatch.setenv("FF_ENABLE_INLINE_IMAGES", "false")
    monkeypatch.setenv("FF_DATA_RATES_NOTICE", "invalid")

    with pytest.raises(EnvValidationError):
        generate_openapi.render("en")
