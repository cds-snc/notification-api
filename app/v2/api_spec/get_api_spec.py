import yaml  # type: ignore
from flask import Blueprint, Response, current_app
from openapi.renderer import render as render_openapi_spec

v2_api_spec_blueprint = Blueprint("v2_api_spec", __name__, url_prefix="/v2")


def _render_openapi_spec(lang):
    return render_openapi_spec(
        lang,
        enable_inline_images=current_app.config["FF_ENABLE_INLINE_IMAGES"],
        enable_data_rates_notice=current_app.config["FF_DATA_RATES_NOTICE"],
    )


@v2_api_spec_blueprint.route("/openapi-en", methods=["GET"])
def get_v2_api_spec_en():
    """
    Returns the English OpenAPI specification for the v2 Notifications API.
    """
    yaml_data = yaml.safe_load(_render_openapi_spec("en"))
    yaml_string = yaml.dump(yaml_data, default_flow_style=False)
    response = Response(yaml_string, mimetype="application/yaml")
    return response


@v2_api_spec_blueprint.route("/openapi-fr", methods=["GET"])
def get_v2_api_spec_fr():
    """
    Returns the French OpenAPI specification for the v2 Notifications API.
    """
    yaml_data = _render_openapi_spec("fr")
    response = Response(yaml_data, mimetype="application/yaml")
    return response
