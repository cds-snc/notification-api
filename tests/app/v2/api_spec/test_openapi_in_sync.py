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
    committed = (ROOT / "openapi" / f"v2-notifications-api-{lang}.yaml").read_text(encoding="utf-8")

    assert (
        generate_openapi.render(lang) == committed
    ), f"openapi/v2-notifications-api-{lang}.yaml is out of date. Run 'make generate-openapi' and commit the changes."


@pytest.mark.parametrize("lang", ["en", "fr"])
@pytest.mark.parametrize("flag", [None, "false", "true"])
def test_inline_image_documentation_requires_feature_flag(lang, flag, monkeypatch):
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


def test_invalid_inline_image_feature_flag_is_rejected(monkeypatch):
    monkeypatch.setenv("FF_ENABLE_INLINE_IMAGES", "invalid")

    with pytest.raises(EnvValidationError):
        generate_openapi.render("en")
