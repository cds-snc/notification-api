import yaml  # type: ignore
from flask import Blueprint, Flask, Response, current_app
from openapi.renderer import render as render_openapi_spec

v2_api_spec_blueprint = Blueprint("v2_api_spec", __name__, url_prefix="/v2")
_OPENAPI_SPECS_EXTENSION_KEY = "v2_openapi_specs"


def initialize_openapi_specs(app: Flask) -> None:
    render_options = {
        "enable_inline_images": app.config["FF_ENABLE_INLINE_IMAGES"],
        "enable_data_rates_notice": app.config["FF_DATA_RATES_NOTICE"],
    }
    english_spec = render_openapi_spec("en", **render_options)
    french_spec = render_openapi_spec("fr", **render_options)
    app.extensions[_OPENAPI_SPECS_EXTENSION_KEY] = {
        "en": yaml.dump(yaml.safe_load(english_spec), default_flow_style=False),
        "fr": french_spec,
    }


@v2_api_spec_blueprint.route("/openapi-en", methods=["GET"])
def get_v2_api_spec_en():
    """
    Returns the English OpenAPI specification for the v2 Notifications API.
    """
    response = Response(
        current_app.extensions[_OPENAPI_SPECS_EXTENSION_KEY]["en"],
        mimetype="application/yaml",
    )
    return response


@v2_api_spec_blueprint.route("/openapi-fr", methods=["GET"])
def get_v2_api_spec_fr():
    """
    Returns the French OpenAPI specification for the v2 Notifications API.
    """
    response = Response(
        current_app.extensions[_OPENAPI_SPECS_EXTENSION_KEY]["fr"],
        mimetype="application/yaml",
    )
    return response
