from typing import Any

from flask import current_app

from app.models import EMAIL_FOOTER_TYPES, EMAIL_TYPE, SMS_TYPE, TEMPLATE_HEADER_TYPES
from app.schema_validation.definitions import nullable_uuid, uuid

patch_manage_template_request: dict[str, Any] = {
    "$schema": "http://json-schema.org/draft-04/schema#",
    "description": "PATCH schema for updating a manage template",
    "type": "object",
    "properties": {
        "name": {"type": "string"},
        "content": {"type": "string"},
        "subject": {"type": "string"},
        "skip_data_rates_notice": {"type": "boolean"},
        "template_category_id": uuid,
        "parent_folder_id": nullable_uuid,
    },
    "additionalProperties": False,
}

template_branding_properties: dict[str, Any] = {
    "header_type": {"enum": TEMPLATE_HEADER_TYPES},
    "header_email_branding_id": {"anyOf": [uuid, {"type": "null"}]},
    "footer_type": {"enum": EMAIL_FOOTER_TYPES},
}

post_manage_template_request: dict[str, Any] = {
    "$schema": "http://json-schema.org/draft-04/schema#",
    "description": "POST schema for creating a manage template",
    "type": "object",
    "properties": {
        "name": {"type": "string"},
        "template_type": {"enum": [SMS_TYPE, EMAIL_TYPE]},
        "content": {"type": "string"},
        "subject": {"type": "string"},
        "skip_data_rates_notice": {"type": "boolean"},
        "template_category_id": uuid,
        "parent_folder_id": uuid,
    },
    "required": ["name", "template_type", "content", "template_category_id"],
    "if": {"properties": {"template_type": {"enum": [EMAIL_TYPE]}}},
    "then": {"required": ["subject"]},
    "additionalProperties": False,
}

post_manage_template_request_with_branding = {
    **post_manage_template_request,
    "properties": {**post_manage_template_request["properties"], **template_branding_properties},
}

patch_manage_template_request_with_branding = {
    **patch_manage_template_request,
    "properties": {**patch_manage_template_request["properties"], **template_branding_properties},
}


def get_post_request_schema() -> dict[str, Any]:
    enabled = current_app.config["FF_TEMPLATE_EMAIL_BRANDING"]
    return post_manage_template_request_with_branding if enabled else post_manage_template_request


def get_patch_request_schema() -> dict[str, Any]:
    enabled = current_app.config["FF_TEMPLATE_EMAIL_BRANDING"]
    return patch_manage_template_request_with_branding if enabled else patch_manage_template_request


template_categories_response = {
    "$schema": "http://json-schema.org/draft-04/schema#",
    "description": "GET schema for listing manage template categories",
    "type": "object",
    "properties": {
        "template_categories": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "template_category_id": uuid,
                    "name": {"type": "string"},
                },
                "required": ["template_category_id", "name"],
                "additionalProperties": False,
            },
        }
    },
    "required": ["template_categories"],
    "additionalProperties": False,
}
