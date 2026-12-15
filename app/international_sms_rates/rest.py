from flask import Blueprint, jsonify

from app.dao.international_sms_rates_dao import dao_get_current_international_sms_rates
from app.errors import register_errors

international_sms_rates_blueprint = Blueprint("international_sms_rates", __name__, url_prefix="/international-sms-rates")
register_errors(international_sms_rates_blueprint)


@international_sms_rates_blueprint.route("", methods=["GET"])
def get_current_international_sms_rates():
    rates = dao_get_current_international_sms_rates()
    return jsonify(
        data=[{"prefix": rate.prefix, "multiplier": rate.multiplier, "valid_from": rate.valid_from.isoformat()} for rate in rates]
    )
