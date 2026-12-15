import uuid
from types import SimpleNamespace

import pytest
from flask import json
from notifications_utils import SMS_CHAR_COUNT_LIMIT
from notifications_utils.data_rates_notice import DATA_RATES_NOTICES, add_data_rates_notice
from tests import create_authorization_header
from tests.app.db import create_email_branding, create_organisation, create_template_folder
from tests.conftest import set_config_values

from app import db
from app.models import EMAIL_TYPE, SMS_TYPE, Template, template_folder_map


class TestPostTemplateV2ManageTemplate:
    @staticmethod
    def _mock_template_categories(mocker):
        return mocker.patch(
            "app.v2.manage_template.post_template.dao_get_all_template_categories",
            return_value=[SimpleNamespace(id=uuid.uuid4(), name_en="General")],
        )

    def test_post_template_returns_201_with_manage_templates_permission(
        self, client, sample_service, sample_template_category, create_api_key_with_manage_api_perm
    ):
        auth_header = create_authorization_header(api_key=create_api_key_with_manage_api_perm)
        payload = {
            "name": "New API Template",
            "template_type": SMS_TYPE,
            "content": "Hello from API",
            "template_category_id": str(sample_template_category.id),
        }

        response = client.post(
            "/v2/manage-template",
            data=json.dumps(payload),
            headers=[("Content-Type", "application/json"), auth_header],
        )

        assert response.status_code == 201
        data = json.loads(response.get_data(as_text=True))
        assert data["service_id"] == str(sample_service.id)
        assert data["service_name"] == sample_service.name
        assert data["name"] == payload["name"]
        assert data["type"] == payload["template_type"]
        assert data["body"] == payload["content"]
        assert data["subject"] is None

    def test_post_email_template_applies_service_header_and_wordmark_defaults(
        self, client, notify_api, sample_service, sample_template_category, create_api_key_with_manage_api_perm
    ):
        sample_service.default_header_type = "gc_fr"
        auth_header = create_authorization_header(api_key=create_api_key_with_manage_api_perm)
        payload = {
            "name": "Branded API Template",
            "template_type": EMAIL_TYPE,
            "subject": "Subject",
            "content": "Hello from API",
            "template_category_id": str(sample_template_category.id),
        }

        with set_config_values(notify_api, {"FF_TEMPLATE_EMAIL_BRANDING": True}):
            response = client.post(
                "/v2/manage-template",
                data=json.dumps(payload),
                headers=[("Content-Type", "application/json"), auth_header],
            )

        assert response.status_code == 201
        data = json.loads(response.get_data(as_text=True))
        assert data["header_type"] == "gc_fr"
        assert data["header_email_branding_id"] is None
        assert data["footer_type"] == "wordmark"
        template = Template.query.filter_by(name="Branded API Template").one()
        assert (template.header_type, template.header_email_branding_id, template.footer_type) == ("gc_fr", None, "wordmark")

    def test_post_email_template_accepts_explicit_branding_when_feature_enabled(
        self, client, notify_api, sample_template_category, create_api_key_with_manage_api_perm
    ):
        auth_header = create_authorization_header(api_key=create_api_key_with_manage_api_perm)
        payload = {
            "name": "Explicit Branding API Template",
            "template_type": EMAIL_TYPE,
            "subject": "Subject",
            "content": "Hello from API",
            "template_category_id": str(sample_template_category.id),
            "header_type": "none",
            "footer_type": "none",
        }

        with set_config_values(notify_api, {"FF_TEMPLATE_EMAIL_BRANDING": True}):
            response = client.post(
                "/v2/manage-template",
                data=json.dumps(payload),
                headers=[("Content-Type", "application/json"), auth_header],
            )

        assert response.status_code == 201
        data = json.loads(response.get_data(as_text=True))
        assert (data["header_type"], data["header_email_branding_id"], data["footer_type"]) == ("none", None, "none")

    def test_post_rejects_branding_fields_when_feature_disabled(
        self, client, notify_api, sample_template_category, create_api_key_with_manage_api_perm
    ):
        auth_header = create_authorization_header(api_key=create_api_key_with_manage_api_perm)
        payload = {
            "name": "Flagged Branding API Template",
            "template_type": EMAIL_TYPE,
            "subject": "Subject",
            "content": "Hello from API",
            "template_category_id": str(sample_template_category.id),
            "header_type": "none",
        }

        with set_config_values(notify_api, {"FF_TEMPLATE_EMAIL_BRANDING": False}):
            response = client.post(
                "/v2/manage-template",
                data=json.dumps(payload),
                headers=[("Content-Type", "application/json"), auth_header],
            )

        assert response.status_code == 400

    def test_post_email_template_accepts_available_custom_branding_when_feature_enabled(
        self, client, notify_api, sample_service, sample_template_category, create_api_key_with_manage_api_perm
    ):
        organisation = create_organisation(name="v2 branding organisation")
        sample_service.organisation_id = organisation.id
        branding_id = create_email_branding(name="v2 custom branding", organisation_id=organisation.id).id
        auth_header = create_authorization_header(api_key=create_api_key_with_manage_api_perm)
        payload = {
            "name": "Custom Branding API Template",
            "template_type": EMAIL_TYPE,
            "subject": "Subject",
            "content": "Hello from API",
            "template_category_id": str(sample_template_category.id),
            "header_type": "custom",
            "header_email_branding_id": str(branding_id),
            "footer_type": "none",
        }

        with set_config_values(notify_api, {"FF_TEMPLATE_EMAIL_BRANDING": True}):
            response = client.post(
                "/v2/manage-template",
                data=json.dumps(payload),
                headers=[("Content-Type", "application/json"), auth_header],
            )

        assert response.status_code == 201
        data = json.loads(response.get_data(as_text=True))
        assert data["header_type"] == "custom"
        assert data["header_email_branding_id"] == str(branding_id)
        assert data["footer_type"] == "none"

    def test_post_email_template_hides_branding_response_when_feature_disabled(
        self, client, notify_api, sample_service, sample_template_category, create_api_key_with_manage_api_perm
    ):
        sample_service.default_header_type = "gc_fr"
        auth_header = create_authorization_header(api_key=create_api_key_with_manage_api_perm)
        payload = {
            "name": "Hidden Branding API Template",
            "template_type": EMAIL_TYPE,
            "subject": "Subject",
            "content": "Hello from API",
            "template_category_id": str(sample_template_category.id),
        }

        with set_config_values(notify_api, {"FF_TEMPLATE_EMAIL_BRANDING": False}):
            response = client.post(
                "/v2/manage-template",
                data=json.dumps(payload),
                headers=[("Content-Type", "application/json"), auth_header],
            )

        assert response.status_code == 201
        data = json.loads(response.get_data(as_text=True))
        assert "header_type" not in data
        assert "header_email_branding_id" not in data
        assert "footer_type" not in data
        template = Template.query.filter_by(name="Hidden Branding API Template").one()
        assert (template.header_type, template.footer_type) == ("gc_fr", "wordmark")

    def test_post_template_returns_403_without_manage_templates_permission(
        self, client, sample_template_category, create_api_key_no_perm
    ):
        auth_header = create_authorization_header(api_key=create_api_key_no_perm)
        payload = {
            "name": "No Permission Template",
            "template_type": SMS_TYPE,
            "content": "Hello",
            "template_category_id": str(sample_template_category.id),
        }

        response = client.post(
            "/v2/manage-template",
            data=json.dumps(payload),
            headers=[("Content-Type", "application/json"), auth_header],
        )

        assert response.status_code == 403
        data = json.loads(response.get_data(as_text=True))
        assert "manage templates" in data["errors"][0]["message"].lower()

    def test_post_email_requires_subject(self, client, sample_template_category, create_api_key_with_manage_api_perm):
        auth_header = create_authorization_header(api_key=create_api_key_with_manage_api_perm)

        response = client.post(
            "/v2/manage-template",
            data=json.dumps(
                {
                    "name": "Missing Subject",
                    "template_type": EMAIL_TYPE,
                    "content": "Body",
                    "template_category_id": str(sample_template_category.id),
                }
            ),
            headers=[("Content-Type", "application/json"), auth_header],
        )

        assert response.status_code == 400

    def test_post_email_template_with_subject_returns_201(
        self, client, sample_template_category, create_api_key_with_manage_api_perm
    ):
        auth_header = create_authorization_header(api_key=create_api_key_with_manage_api_perm)
        payload = {
            "name": "Email Template",
            "template_type": EMAIL_TYPE,
            "subject": "Email subject",
            "content": "Email body",
            "template_category_id": str(sample_template_category.id),
        }

        response = client.post(
            "/v2/manage-template",
            data=json.dumps(payload),
            headers=[("Content-Type", "application/json"), auth_header],
        )

        assert response.status_code == 201
        data = json.loads(response.get_data(as_text=True))
        assert "service_id" in data
        assert "service_name" in data
        assert data["subject"] == payload["subject"]

    def test_post_template_requires_template_category_id(self, client, create_api_key_with_manage_api_perm, mocker):
        self._mock_template_categories(mocker)

        auth_header = create_authorization_header(api_key=create_api_key_with_manage_api_perm)
        payload = {
            "name": "Missing Category",
            "template_type": SMS_TYPE,
            "content": "Hello",
        }

        response = client.post(
            "/v2/manage-template",
            data=json.dumps(payload),
            headers=[("Content-Type", "application/json"), auth_header],
        )

        assert response.status_code == 400
        data = json.loads(response.get_data(as_text=True))
        assert data["errors"][0]["error"] == "TemplateCategoryValidationError"
        assert data["errors"][0]["message"] == "template_category_id is a required property"
        assert "template_categories" in data
        assert len(data["template_categories"]) > 0
        assert "template_category_id" in data["template_categories"][0]
        assert "name" in data["template_categories"][0]

    def test_post_template_returns_400_for_invalid_template_category_id(
        self, client, create_api_key_with_manage_api_perm, mocker
    ):
        self._mock_template_categories(mocker)

        auth_header = create_authorization_header(api_key=create_api_key_with_manage_api_perm)
        payload = {
            "name": "Invalid Category",
            "template_type": SMS_TYPE,
            "content": "Hello",
            "template_category_id": "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa",
        }

        response = client.post(
            "/v2/manage-template",
            data=json.dumps(payload),
            headers=[("Content-Type", "application/json"), auth_header],
        )

        assert response.status_code == 400
        data = json.loads(response.get_data(as_text=True))
        assert data["errors"][0]["message"] == "template_category_id not found"
        assert "template_categories" in data
        assert len(data["template_categories"]) > 0
        assert "template_category_id" in data["template_categories"][0]
        assert "name" in data["template_categories"][0]

    def test_post_template_returns_400_with_categories_for_invalid_template_category_uuid(
        self, client, create_api_key_with_manage_api_perm, mocker
    ):
        self._mock_template_categories(mocker)

        auth_header = create_authorization_header(api_key=create_api_key_with_manage_api_perm)
        payload = {
            "name": "Invalid UUID Category",
            "template_type": SMS_TYPE,
            "content": "Hello",
            "template_category_id": "not-a-valid-uuid",
        }

        response = client.post(
            "/v2/manage-template",
            data=json.dumps(payload),
            headers=[("Content-Type", "application/json"), auth_header],
        )

        assert response.status_code == 400
        data = json.loads(response.get_data(as_text=True))
        assert data["errors"][0]["error"] == "TemplateCategoryValidationError"
        assert "template_category_id" in data["errors"][0]["message"]
        assert "template_categories" in data
        assert len(data["template_categories"]) > 0

    def test_post_template_deletes_service_templates_cache(
        self, client, sample_service, sample_template_category, create_api_key_with_manage_api_perm, mocker
    ):
        mock_redis_delete = mocker.patch("app.v2.manage_template.post_template.redis_store.delete")
        auth_header = create_authorization_header(api_key=create_api_key_with_manage_api_perm)
        payload = {
            "name": "Cache Bust Template",
            "template_type": SMS_TYPE,
            "content": "Hello",
            "template_category_id": str(sample_template_category.id),
        }

        response = client.post(
            "/v2/manage-template",
            data=json.dumps(payload),
            headers=[("Content-Type", "application/json"), auth_header],
        )

        assert response.status_code == 201
        mock_redis_delete.assert_called_once_with(f"service-{sample_service.id}-templates")

    def test_post_template_with_parent_folder_id_returns_201(
        self, client, notify_db_session, sample_service, sample_template_category, create_api_key_with_manage_api_perm
    ):
        folder = create_template_folder(sample_service, name="My Folder")
        auth_header = create_authorization_header(api_key=create_api_key_with_manage_api_perm)
        payload = {
            "name": "Template In Folder",
            "template_type": SMS_TYPE,
            "content": "Hello from folder",
            "template_category_id": str(sample_template_category.id),
            "parent_folder_id": str(folder.id),
        }

        response = client.post(
            "/v2/manage-template",
            data=json.dumps(payload),
            headers=[("Content-Type", "application/json"), auth_header],
        )

        assert response.status_code == 201
        data = json.loads(response.get_data(as_text=True))
        assert data["name"] == payload["name"]
        assert data["body"] == payload["content"]

        # Verify the template is associated with the folder in the DB
        template_id = uuid.UUID(data["id"])
        mapping = db.session.query(template_folder_map).filter_by(template_id=template_id).one()
        assert mapping.template_folder_id == folder.id

    def test_post_template_with_invalid_parent_folder_id_returns_400(
        self, client, sample_template_category, create_api_key_with_manage_api_perm
    ):
        auth_header = create_authorization_header(api_key=create_api_key_with_manage_api_perm)
        payload = {
            "name": "Bad Folder Template",
            "template_type": SMS_TYPE,
            "content": "Hello",
            "template_category_id": str(sample_template_category.id),
            "parent_folder_id": str(uuid.uuid4()),
        }

        response = client.post(
            "/v2/manage-template",
            data=json.dumps(payload),
            headers=[("Content-Type", "application/json"), auth_header],
        )

        assert response.status_code == 400
        data = json.loads(response.get_data(as_text=True))
        assert "parent_folder_id not found" in data["errors"][0]["message"]

    def test_post_template_without_parent_folder_id_has_no_folder(
        self, client, sample_service, sample_template_category, create_api_key_with_manage_api_perm
    ):
        auth_header = create_authorization_header(api_key=create_api_key_with_manage_api_perm)
        payload = {
            "name": "No Folder Template",
            "template_type": SMS_TYPE,
            "content": "Hello no folder",
            "template_category_id": str(sample_template_category.id),
        }

        response = client.post(
            "/v2/manage-template",
            data=json.dumps(payload),
            headers=[("Content-Type", "application/json"), auth_header],
        )

        assert response.status_code == 201
        data = json.loads(response.get_data(as_text=True))

        # Verify no folder mapping exists
        template_id = uuid.UUID(data["id"])
        mapping = db.session.query(template_folder_map).filter_by(template_id=template_id).first()
        assert mapping is None

    def test_post_sms_template_with_link_requires_data_rates_notice(
        self, client, sample_template_category, create_api_key_with_manage_api_perm
    ):
        content = "Use https://example.com to reset your password"
        auth_header = create_authorization_header(api_key=create_api_key_with_manage_api_perm)
        payload = {
            "name": "SMS link without notice",
            "template_type": SMS_TYPE,
            "content": content,
            "template_category_id": str(sample_template_category.id),
        }

        response = client.post(
            "/v2/manage-template",
            data=json.dumps(payload),
            headers=[("Content-Type", "application/json"), auth_header],
        )

        assert response.status_code == 400
        data = json.loads(response.get_data(as_text=True))
        assert data["status_code"] == 400
        assert data["errors"][0]["error"] == "DataRatesNoticeRequiredError"
        assert data["suggested_content"] == add_data_rates_notice(content, "en_fr")
        assert data["allowed_data_rates_notices"] == list(DATA_RATES_NOTICES.values())

    def test_post_sms_template_with_link_variable_requires_data_rates_notice(
        self, client, sample_template_category, create_api_key_with_manage_api_perm
    ):
        auth_header = create_authorization_header(api_key=create_api_key_with_manage_api_perm)
        payload = {
            "name": "SMS link variable without notice",
            "template_type": SMS_TYPE,
            "content": "Reset your password: ((reset_link))",
            "template_category_id": str(sample_template_category.id),
        }

        response = client.post(
            "/v2/manage-template",
            data=json.dumps(payload),
            headers=[("Content-Type", "application/json"), auth_header],
        )

        assert response.status_code == 400
        data = json.loads(response.get_data(as_text=True))
        assert data["errors"][0]["error"] == "DataRatesNoticeRequiredError"

    @pytest.mark.parametrize("notice_key", DATA_RATES_NOTICES)
    def test_post_sms_template_with_existing_data_rates_notice_is_accepted(
        self,
        client,
        sample_template_category,
        create_api_key_with_manage_api_perm,
        notice_key,
    ):
        content = add_data_rates_notice("Reset your password: https://example.com", notice_key)
        auth_header = create_authorization_header(api_key=create_api_key_with_manage_api_perm)
        payload = {
            "name": f"SMS template with {notice_key} notice",
            "template_type": SMS_TYPE,
            "content": content,
            "template_category_id": str(sample_template_category.id),
        }

        response = client.post(
            "/v2/manage-template",
            data=json.dumps(payload),
            headers=[("Content-Type", "application/json"), auth_header],
        )

        assert response.status_code == 201
        assert json.loads(response.get_data(as_text=True))["body"] == content

    @pytest.mark.parametrize(
        "content",
        [
            "Hi ((login)) , welcome! Frais de données s'appliquent.",
            "Hi ((login)), welcome!\nData rates apply.",
            "Hi ((login)), welcome!\n\nData rates apply.",
        ],
    )
    def test_post_sms_template_accepts_notice_with_any_whitespace_separator(
        self,
        client,
        sample_template_category,
        create_api_key_with_manage_api_perm,
        content,
    ):
        auth_header = create_authorization_header(api_key=create_api_key_with_manage_api_perm)
        payload = {
            "name": "SMS template with inline or newline notice",
            "template_type": SMS_TYPE,
            "content": content,
            "template_category_id": str(sample_template_category.id),
        }

        response = client.post(
            "/v2/manage-template",
            data=json.dumps(payload),
            headers=[("Content-Type", "application/json"), auth_header],
        )

        assert response.status_code == 201
        assert json.loads(response.get_data(as_text=True))["body"] == content

    def test_post_sms_template_rejects_notice_without_preceding_whitespace(
        self, client, sample_template_category, create_api_key_with_manage_api_perm
    ):
        auth_header = create_authorization_header(api_key=create_api_key_with_manage_api_perm)
        payload = {
            "name": "SMS template with unseparated notice",
            "template_type": SMS_TYPE,
            "content": "Hi ((login)), welcome!Data rates apply.",
            "template_category_id": str(sample_template_category.id),
        }

        response = client.post(
            "/v2/manage-template",
            data=json.dumps(payload),
            headers=[("Content-Type", "application/json"), auth_header],
        )

        assert response.status_code == 400
        assert json.loads(response.get_data(as_text=True))["errors"][0]["error"] == "DataRatesNoticeRequiredError"

    def test_post_sms_template_can_skip_data_rates_notice(
        self, client, sample_template_category, create_api_key_with_manage_api_perm
    ):
        content = "Use https://example.com to reset your password"
        auth_header = create_authorization_header(api_key=create_api_key_with_manage_api_perm)
        payload = {
            "name": "SMS link with notice skipped",
            "template_type": SMS_TYPE,
            "content": content,
            "skip_data_rates_notice": True,
            "template_category_id": str(sample_template_category.id),
        }

        response = client.post(
            "/v2/manage-template",
            data=json.dumps(payload),
            headers=[("Content-Type", "application/json"), auth_header],
        )

        assert response.status_code == 201
        data = json.loads(response.get_data(as_text=True))
        assert data["body"] == content
        assert "skip_data_rates_notice" not in data

    def test_post_email_template_with_link_does_not_require_data_rates_notice(
        self, client, sample_template_category, create_api_key_with_manage_api_perm
    ):
        auth_header = create_authorization_header(api_key=create_api_key_with_manage_api_perm)
        payload = {
            "name": "Email with link",
            "template_type": EMAIL_TYPE,
            "subject": "Reset your password",
            "content": "Use https://example.com to reset your password",
            "template_category_id": str(sample_template_category.id),
        }

        response = client.post(
            "/v2/manage-template",
            data=json.dumps(payload),
            headers=[("Content-Type", "application/json"), auth_header],
        )

        assert response.status_code == 201

    def test_post_sms_template_with_link_is_accepted_when_feature_flag_is_off(
        self, client, notify_api, sample_template_category, create_api_key_with_manage_api_perm
    ):
        auth_header = create_authorization_header(api_key=create_api_key_with_manage_api_perm)
        payload = {
            "name": "SMS link with flag off",
            "template_type": SMS_TYPE,
            "content": "Use https://example.com to reset your password",
            "template_category_id": str(sample_template_category.id),
        }

        with set_config_values(notify_api, {"FF_DATA_RATES_NOTICE": False}):
            response = client.post(
                "/v2/manage-template",
                data=json.dumps(payload),
                headers=[("Content-Type", "application/json"), auth_header],
            )

        assert response.status_code == 201

    def test_post_sms_template_suggested_notice_over_four_parts_mentions_limit(
        self, client, sample_template_category, create_api_key_with_manage_api_perm
    ):
        content = "https://example.com " + "a" * 550
        assert len(content) <= SMS_CHAR_COUNT_LIMIT
        auth_header = create_authorization_header(api_key=create_api_key_with_manage_api_perm)
        payload = {
            "name": "SMS whose notice exceeds four parts",
            "template_type": SMS_TYPE,
            "content": content,
            "template_category_id": str(sample_template_category.id),
        }

        response = client.post(
            "/v2/manage-template",
            data=json.dumps(payload),
            headers=[("Content-Type", "application/json"), auth_header],
        )

        assert response.status_code == 400
        response_data = json.loads(response.get_data(as_text=True))
        assert response_data["errors"][0]["error"] == "DataRatesNoticeRequiredError"

        suggested_content = response_data["suggested_content"]
        assert suggested_content == add_data_rates_notice(content, "en_fr")
        assert suggested_content.endswith("Data rates apply. Frais de données s'appliquent.")
        assert len(suggested_content) > SMS_CHAR_COUNT_LIMIT

        payload["content"] = suggested_content
        response = client.post(
            "/v2/manage-template",
            data=json.dumps(payload),
            headers=[("Content-Type", "application/json"), auth_header],
        )

        assert response.status_code == 400
        message = json.loads(response.get_data(as_text=True))["errors"][0]["message"]
        assert f"greater than the limit of {SMS_CHAR_COUNT_LIMIT}" in message
        assert "over 4 parts with the data rates notice included" in message
