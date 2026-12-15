import uuid

from flask import json
from notifications_utils.clients.redis import template_version_cache_key
from notifications_utils.data_rates_notice import add_data_rates_notice
from sqlalchemy.orm.exc import NoResultFound
from tests import create_authorization_header
from tests.app.db import create_template
from tests.conftest import set_config_values

from app.models import EMAIL_TYPE, SMS_TYPE, TemplateHistory


class TestPatchTemplateV2ManageTemplate:
    def test_patch_template_updates_branding_and_versions_history_when_feature_enabled(
        self, client, notify_api, sample_service, create_api_key_with_manage_api_perm
    ):
        template = create_template(sample_service, template_type=EMAIL_TYPE)
        auth_header = create_authorization_header(api_key=create_api_key_with_manage_api_perm)

        with set_config_values(notify_api, {"FF_TEMPLATE_EMAIL_BRANDING": True}):
            response = client.patch(
                f"/v2/manage-template/{template.id}",
                data=json.dumps({"header_type": "gc_fr", "footer_type": "none"}),
                headers=[("Content-Type", "application/json"), auth_header],
            )
            get_response = client.get(
                f"/v2/manage-template/{template.id}",
                headers=[("Content-Type", "application/json"), auth_header],
            )

        assert response.status_code == 200
        data = json.loads(response.get_data(as_text=True))
        assert (data["header_type"], data["header_email_branding_id"], data["footer_type"]) == ("gc_fr", None, "none")
        assert data["version"] == 2
        history = TemplateHistory.query.filter_by(id=template.id, version=2).one()
        assert (history.header_type, history.footer_type) == ("gc_fr", "none")
        assert json.loads(get_response.get_data(as_text=True))["header_type"] == "gc_fr"

    def test_patch_rejects_branding_fields_when_feature_disabled(
        self, client, notify_api, sample_service, create_api_key_with_manage_api_perm
    ):
        template = create_template(sample_service, template_type=EMAIL_TYPE)
        auth_header = create_authorization_header(api_key=create_api_key_with_manage_api_perm)

        with set_config_values(notify_api, {"FF_TEMPLATE_EMAIL_BRANDING": False}):
            response = client.patch(
                f"/v2/manage-template/{template.id}",
                data=json.dumps({"header_type": "none"}),
                headers=[("Content-Type", "application/json"), auth_header],
            )

        assert response.status_code == 400

    def test_patch_rejects_branding_fields_for_sms_template(
        self, client, notify_api, sample_service, create_api_key_with_manage_api_perm
    ):
        template = create_template(sample_service, template_type=SMS_TYPE)
        auth_header = create_authorization_header(api_key=create_api_key_with_manage_api_perm)

        with set_config_values(notify_api, {"FF_TEMPLATE_EMAIL_BRANDING": True}):
            response = client.patch(
                f"/v2/manage-template/{template.id}",
                data=json.dumps({"header_type": "none"}),
                headers=[("Content-Type", "application/json"), auth_header],
            )

        assert response.status_code == 400

    def test_patch_template_updates_name(self, client, sample_service, create_api_key_with_manage_api_perm):
        template = create_template(sample_service, template_type=SMS_TYPE)
        auth_header = create_authorization_header(api_key=create_api_key_with_manage_api_perm)

        response = client.patch(
            f"/v2/manage-template/{template.id}",
            data=json.dumps({"name": "Updated Name"}),
            headers=[("Content-Type", "application/json"), auth_header],
        )

        assert response.status_code == 200
        data = json.loads(response.get_data(as_text=True))
        assert data["name"] == "Updated Name"

    def test_patch_template_updates_content(self, client, sample_service, create_api_key_with_manage_api_perm):
        template = create_template(sample_service, template_type=SMS_TYPE)
        auth_header = create_authorization_header(api_key=create_api_key_with_manage_api_perm)

        response = client.patch(
            f"/v2/manage-template/{template.id}",
            data=json.dumps({"content": "New content body"}),
            headers=[("Content-Type", "application/json"), auth_header],
        )

        assert response.status_code == 200
        data = json.loads(response.get_data(as_text=True))
        assert data["body"] == "New content body"

    def test_patch_template_updates_subject_for_email(self, client, sample_service, create_api_key_with_manage_api_perm):
        template = create_template(sample_service, template_type=EMAIL_TYPE, subject="Old subject")
        auth_header = create_authorization_header(api_key=create_api_key_with_manage_api_perm)

        response = client.patch(
            f"/v2/manage-template/{template.id}",
            data=json.dumps({"subject": "New subject"}),
            headers=[("Content-Type", "application/json"), auth_header],
        )

        assert response.status_code == 200
        data = json.loads(response.get_data(as_text=True))
        assert data["subject"] == "New subject"

    def test_patch_template_updates_template_category(
        self, client, sample_service, sample_template_category, create_api_key_with_manage_api_perm
    ):
        template = create_template(sample_service, template_type=SMS_TYPE)
        auth_header = create_authorization_header(api_key=create_api_key_with_manage_api_perm)

        response = client.patch(
            f"/v2/manage-template/{template.id}",
            data=json.dumps({"template_category_id": str(sample_template_category.id)}),
            headers=[("Content-Type", "application/json"), auth_header],
        )

        assert response.status_code == 200
        data = json.loads(response.get_data(as_text=True))
        assert data["template_category_id"] == str(sample_template_category.id)

    def test_patch_template_returns_400_for_invalid_template_category_id(
        self, client, sample_service, create_api_key_with_manage_api_perm, mocker
    ):
        mocker.patch(
            "app.v2.manage_template.patch_template.dao_get_template_category_by_id",
            side_effect=NoResultFound,
        )
        template = create_template(sample_service, template_type=SMS_TYPE)
        auth_header = create_authorization_header(api_key=create_api_key_with_manage_api_perm)

        response = client.patch(
            f"/v2/manage-template/{template.id}",
            data=json.dumps({"template_category_id": "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"}),
            headers=[("Content-Type", "application/json"), auth_header],
        )

        assert response.status_code == 400
        data = json.loads(response.get_data(as_text=True))
        assert data["errors"][0]["message"] == "template_category_id not found"

    def test_patch_template_returns_400_for_invalid_parent_folder_id(
        self, client, sample_service, create_api_key_with_manage_api_perm
    ):
        template = create_template(sample_service, template_type=SMS_TYPE)
        auth_header = create_authorization_header(api_key=create_api_key_with_manage_api_perm)

        response = client.patch(
            f"/v2/manage-template/{template.id}",
            data=json.dumps({"parent_folder_id": "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"}),
            headers=[("Content-Type", "application/json"), auth_header],
        )

        assert response.status_code == 400
        data = json.loads(response.get_data(as_text=True))
        assert "parent_folder_id not found" in data["errors"][0]["message"]

    def test_patch_template_returns_403_without_manage_templates_permission(self, client, sample_service, create_api_key_no_perm):
        template = create_template(sample_service, template_type=SMS_TYPE)
        auth_header = create_authorization_header(api_key=create_api_key_no_perm)

        response = client.patch(
            f"/v2/manage-template/{template.id}",
            data=json.dumps({"name": "Should fail"}),
            headers=[("Content-Type", "application/json"), auth_header],
        )

        assert response.status_code == 403
        data = json.loads(response.get_data(as_text=True))
        assert "manage templates" in data["errors"][0]["message"].lower()

    def test_patch_template_returns_404_for_nonexistent_template(
        self, client, sample_service, create_api_key_with_manage_api_perm
    ):
        nonexistent_id = uuid.uuid4()
        auth_header = create_authorization_header(api_key=create_api_key_with_manage_api_perm)

        response = client.patch(
            f"/v2/manage-template/{nonexistent_id}",
            data=json.dumps({"name": "Should not exist"}),
            headers=[("Content-Type", "application/json"), auth_header],
        )

        assert response.status_code == 404

    def test_patch_template_returns_400_for_additional_properties(
        self, client, sample_service, create_api_key_with_manage_api_perm
    ):
        template = create_template(sample_service, template_type=SMS_TYPE)
        auth_header = create_authorization_header(api_key=create_api_key_with_manage_api_perm)

        response = client.patch(
            f"/v2/manage-template/{template.id}",
            data=json.dumps({"template_type": SMS_TYPE}),
            headers=[("Content-Type", "application/json"), auth_header],
        )

        assert response.status_code == 400

    def test_patch_template_returns_serialized_template(self, client, sample_service, create_api_key_with_manage_api_perm):
        template = create_template(sample_service, template_type=SMS_TYPE)
        auth_header = create_authorization_header(api_key=create_api_key_with_manage_api_perm)

        response = client.patch(
            f"/v2/manage-template/{template.id}",
            data=json.dumps({"name": "Patched Template"}),
            headers=[("Content-Type", "application/json"), auth_header],
        )

        assert response.status_code == 200
        data = json.loads(response.get_data(as_text=True))
        assert "id" in data
        assert "service_id" in data
        assert "service_name" in data
        assert "name" in data
        assert "type" in data
        assert "body" in data
        assert "created_at" in data
        assert "updated_at" in data
        assert "archived" in data

    def test_patch_template_clears_admin_cache(self, client, sample_service, create_api_key_with_manage_api_perm, mocker):
        template = create_template(sample_service, template_type=SMS_TYPE)
        mock_redis_delete = mocker.patch("app.v2.manage_template.patch_template.redis_store.delete")
        auth_header = create_authorization_header(api_key=create_api_key_with_manage_api_perm)

        response = client.patch(
            f"/v2/manage-template/{template.id}",
            data=json.dumps({"name": "Cache Bust"}),
            headers=[("Content-Type", "application/json"), auth_header],
        )

        assert response.status_code == 200
        deleted_keys = [call.args[0] for call in mock_redis_delete.call_args_list]
        assert f"service-{sample_service.id}-templates" in deleted_keys
        assert template_version_cache_key(template.id) in deleted_keys
        assert f"template-{template.id}-versions" in deleted_keys

    def test_patch_template_clears_category_cache_when_category_updated(
        self,
        client,
        sample_service,
        sample_template_category,
        sample_template_category_bulk,
        create_api_key_with_manage_api_perm,
        mocker,
    ):
        template = create_template(sample_service, template_type=SMS_TYPE, template_category=sample_template_category_bulk)
        mock_redis_delete = mocker.patch("app.v2.manage_template.patch_template.redis_store.delete")
        auth_header = create_authorization_header(api_key=create_api_key_with_manage_api_perm)

        response = client.patch(
            f"/v2/manage-template/{template.id}",
            data=json.dumps({"template_category_id": str(sample_template_category.id)}),
            headers=[("Content-Type", "application/json"), auth_header],
        )

        assert response.status_code == 200
        deleted_keys = [call.args[0] for call in mock_redis_delete.call_args_list]
        assert f"template_category-{sample_template_category_bulk.id}" in deleted_keys
        assert f"template_category-{sample_template_category.id}" in deleted_keys
        assert "template_categories" in deleted_keys

    def test_patch_sms_template_content_with_link_requires_data_rates_notice(
        self, client, sample_service, create_api_key_with_manage_api_perm
    ):
        template = create_template(sample_service, template_type=SMS_TYPE)
        auth_header = create_authorization_header(api_key=create_api_key_with_manage_api_perm)

        response = client.patch(
            f"/v2/manage-template/{template.id}",
            data=json.dumps({"content": "Use https://example.com to reset"}),
            headers=[("Content-Type", "application/json"), auth_header],
        )

        assert response.status_code == 400
        data = json.loads(response.get_data(as_text=True))
        assert data["errors"][0]["error"] == "DataRatesNoticeRequiredError"
        assert data["suggested_content"] == add_data_rates_notice("Use https://example.com to reset", "en_fr")

    def test_patch_sms_template_content_with_notice_is_accepted(
        self, client, sample_service, create_api_key_with_manage_api_perm
    ):
        template = create_template(sample_service, template_type=SMS_TYPE)
        content = add_data_rates_notice("Use https://example.com to reset", "en_fr")
        auth_header = create_authorization_header(api_key=create_api_key_with_manage_api_perm)

        response = client.patch(
            f"/v2/manage-template/{template.id}",
            data=json.dumps({"content": content}),
            headers=[("Content-Type", "application/json"), auth_header],
        )

        assert response.status_code == 200
        assert json.loads(response.get_data(as_text=True))["body"] == content

    def test_patch_name_only_does_not_require_notice_for_existing_sms_link(
        self, client, sample_service, create_api_key_with_manage_api_perm
    ):
        template = create_template(
            sample_service,
            template_type=SMS_TYPE,
            content="Use https://example.com to reset",
        )
        auth_header = create_authorization_header(api_key=create_api_key_with_manage_api_perm)

        response = client.patch(
            f"/v2/manage-template/{template.id}",
            data=json.dumps({"name": "Updated name"}),
            headers=[("Content-Type", "application/json"), auth_header],
        )

        assert response.status_code == 200
        assert json.loads(response.get_data(as_text=True))["name"] == "Updated name"

    def test_patch_sms_template_with_link_can_skip_data_rates_notice(
        self, client, sample_service, create_api_key_with_manage_api_perm
    ):
        template = create_template(sample_service, template_type=SMS_TYPE)
        content = "Use https://example.com to reset"
        auth_header = create_authorization_header(api_key=create_api_key_with_manage_api_perm)

        response = client.patch(
            f"/v2/manage-template/{template.id}",
            data=json.dumps({"content": content, "skip_data_rates_notice": True}),
            headers=[("Content-Type", "application/json"), auth_header],
        )

        assert response.status_code == 200
        assert json.loads(response.get_data(as_text=True))["body"] == content

    def test_patch_template_content_with_link_is_accepted_when_feature_flag_is_off(
        self, client, notify_api, sample_service, create_api_key_with_manage_api_perm
    ):
        template = create_template(sample_service, template_type=SMS_TYPE)
        auth_header = create_authorization_header(api_key=create_api_key_with_manage_api_perm)

        with set_config_values(notify_api, {"FF_DATA_RATES_NOTICE": False}):
            response = client.patch(
                f"/v2/manage-template/{template.id}",
                data=json.dumps({"content": "Use https://example.com to reset"}),
                headers=[("Content-Type", "application/json"), auth_header],
            )

        assert response.status_code == 200
