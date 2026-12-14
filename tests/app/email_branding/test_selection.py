import pytest

from app.email_branding.selection import (
    get_legacy_service_header,
    get_service_default_header,
    prepare_service_branding,
    prepare_template_branding,
)
from app.errors import InvalidRequest
from app.models import BRANDING_BOTH_EN, BRANDING_NO_BRANDING, EMAIL_TYPE, SMS_TYPE
from tests.app.db import create_email_branding, create_organisation, create_service, create_template


class TestServiceDefaultHeader:
    def test_legacy_gc_en(self, sample_service):
        sample_service.email_branding = None
        sample_service.default_branding_is_french = False
        assert get_legacy_service_header(sample_service) == ("gc_en", None)

    def test_legacy_gc_fr(self, sample_service):
        sample_service.email_branding = None
        sample_service.default_branding_is_french = True
        assert get_legacy_service_header(sample_service) == ("gc_fr", None)

    def test_legacy_custom(self, sample_service):
        branding = create_email_branding()
        sample_service.email_branding = branding
        assert get_legacy_service_header(sample_service) == ("custom", branding.id)

    def test_new_fields_take_precedence_over_legacy(self, sample_service):
        sample_service.email_branding = create_email_branding()
        sample_service.default_header_type = "gc_fr"
        sample_service.default_header_email_branding_id = None
        assert get_service_default_header(sample_service) == ("gc_fr", None)


class TestPrepareTemplateBranding:
    def test_create_defaults_to_service_default_header_and_wordmark(self, sample_service):
        sample_service.default_header_type = "gc_fr"
        data = {"template_type": EMAIL_TYPE}

        prepare_template_branding(data, sample_service)

        assert data["header_type"] == "gc_fr"
        assert data["header_email_branding_id"] is None
        assert data["footer_type"] == "wordmark"

    def test_create_defaults_fall_back_to_legacy_service_branding(self, sample_service):
        branding = create_email_branding()
        branding_id = branding.id
        sample_service.email_branding = branding
        sample_service.default_header_type = None
        data = {"template_type": EMAIL_TYPE}

        prepare_template_branding(data, sample_service)

        assert data["header_type"] == "custom"
        assert data["header_email_branding_id"] == branding_id

    def test_create_defaults_to_no_header_and_footer_for_no_branding_service(self, sample_service):
        branding = create_email_branding(name="no branding", logo=None, text=None)
        branding.brand_type = BRANDING_NO_BRANDING
        sample_service.default_header_type = "custom"
        sample_service.default_header_email_branding_id = branding.id
        data = {"template_type": EMAIL_TYPE}

        prepare_template_branding(data, sample_service)

        assert data["header_type"] == "none"
        assert data["header_email_branding_id"] is None
        assert data["footer_type"] == "none"

    def test_create_defaults_to_no_header_and_footer_for_legacy_no_branding_service(self, sample_service):
        branding = create_email_branding(name="legacy no branding", logo=None, text=None)
        branding.brand_type = BRANDING_NO_BRANDING
        sample_service.email_branding = branding
        sample_service.default_header_type = None
        data = {"template_type": EMAIL_TYPE}

        prepare_template_branding(data, sample_service)

        assert data["header_type"] == "none"
        assert data["header_email_branding_id"] is None
        assert data["footer_type"] == "none"

    def test_create_preserves_explicit_footer_for_no_branding_service(self, sample_service):
        branding = create_email_branding(name="no branding", logo=None, text=None)
        branding.brand_type = BRANDING_NO_BRANDING
        sample_service.default_header_type = "custom"
        sample_service.default_header_email_branding_id = branding.id
        data = {
            "template_type": EMAIL_TYPE,
            "header_type": "gc_en",
            "header_email_branding_id": None,
            "footer_type": "wordmark",
        }

        prepare_template_branding(data, sample_service)

        assert data["header_type"] == "gc_en"
        assert data["header_email_branding_id"] is None
        assert data["footer_type"] == "wordmark"

    def test_canada_fr_no_branding_record_keeps_legacy_defaults(self, sample_service):
        branding = create_email_branding(name="canada.ca-fr", logo=None, text=None)
        branding.brand_type = BRANDING_NO_BRANDING
        sample_service.default_header_type = "custom"
        sample_service.default_header_email_branding_id = branding.id
        data = {"template_type": EMAIL_TYPE}

        prepare_template_branding(data, sample_service)

        assert data["header_type"] == "custom"
        assert data["header_email_branding_id"] == branding.id
        assert data["footer_type"] == "wordmark"

    def test_create_does_not_override_supplied_values(self, sample_service):
        data = {"template_type": EMAIL_TYPE, "header_type": "none", "footer_type": "none"}

        prepare_template_branding(data, sample_service)

        assert data["header_type"] == "none"
        assert data["footer_type"] == "none"

    @pytest.mark.parametrize("header_type", ["gc_en", "gc_fr", "none"])
    def test_non_custom_headers_are_accepted(self, sample_service, header_type):
        data = {"template_type": EMAIL_TYPE, "header_type": header_type, "header_email_branding_id": None}
        prepare_template_branding(data, sample_service)

    def test_sms_templates_are_left_alone(self, sample_service):
        data = {"template_type": SMS_TYPE}
        prepare_template_branding(data, sample_service)
        assert "header_type" not in data

    def test_sms_templates_reject_branding_fields(self, sample_service):
        with pytest.raises(InvalidRequest):
            prepare_template_branding({"template_type": SMS_TYPE, "header_type": "gc_en"}, sample_service)

    def test_rejects_unknown_header_type(self, sample_service):
        with pytest.raises(InvalidRequest):
            prepare_template_branding({"template_type": EMAIL_TYPE, "header_type": "rainbow"}, sample_service)

    def test_rejects_unknown_footer_type(self, sample_service):
        with pytest.raises(InvalidRequest):
            prepare_template_branding({"template_type": EMAIL_TYPE, "footer_type": "huge"}, sample_service)

    def test_rejects_branding_id_for_non_custom_header(self, sample_service):
        branding = create_email_branding()
        data = {"template_type": EMAIL_TYPE, "header_type": "gc_en", "header_email_branding_id": str(branding.id)}
        with pytest.raises(InvalidRequest):
            prepare_template_branding(data, sample_service)

    def test_rejects_custom_header_without_branding_id(self, sample_service):
        with pytest.raises(InvalidRequest):
            prepare_template_branding({"template_type": EMAIL_TYPE, "header_type": "custom"}, sample_service)

    def test_rejects_nonexistent_branding(self, sample_service):
        data = {
            "template_type": EMAIL_TYPE,
            "header_type": "custom",
            "header_email_branding_id": "11111111-1111-1111-1111-111111111111",
        }
        with pytest.raises(InvalidRequest):
            prepare_template_branding(data, sample_service)

    def test_rejects_branding_outside_service_pool(self, sample_service):
        other_org = create_organisation(name="other")
        branding = create_email_branding(organisation_id=other_org.id)
        data = {"template_type": EMAIL_TYPE, "header_type": "custom", "header_email_branding_id": str(branding.id)}
        with pytest.raises(InvalidRequest):
            prepare_template_branding(data, sample_service)

    def test_accepts_branding_in_service_organisation_pool(self):
        org = create_organisation()
        service = create_service()
        service.organisation_id = org.id
        branding = create_email_branding(organisation_id=org.id)
        data = {"template_type": EMAIL_TYPE, "header_type": "custom", "header_email_branding_id": str(branding.id)}

        prepare_template_branding(data, service)

    def test_update_preserves_unchanged_legacy_branding(self, sample_service):
        # A logo outside the pool (e.g. a migrated legacy logo) must survive unrelated edits.
        branding_id = create_email_branding(name="legacy logo").id
        template = create_template(sample_service, template_type=EMAIL_TYPE)
        template.header_type = "custom"
        template.header_email_branding_id = branding_id
        template.footer_type = "none"
        data = {"name": "renamed"}

        prepare_template_branding(data, sample_service, template)

        assert not any(key in data for key in ("header_type", "header_email_branding_id", "footer_type"))

    def test_update_to_non_custom_clears_branding_id(self, sample_service):
        branding_id = create_email_branding().id
        template = create_template(sample_service, template_type=EMAIL_TYPE)
        template.header_type = "custom"
        template.header_email_branding_id = branding_id
        template.footer_type = "wordmark"
        data = {"header_type": "none"}

        prepare_template_branding(data, sample_service, template)

        assert data["header_email_branding_id"] is None

    def test_update_rejects_unavailable_new_branding(self, sample_service):
        other_org = create_organisation(name="other")
        branding = create_email_branding(organisation_id=other_org.id)
        template = create_template(sample_service, template_type=EMAIL_TYPE)
        template.header_type = "gc_en"
        template.footer_type = "wordmark"
        data = {"header_type": "custom", "header_email_branding_id": str(branding.id)}

        with pytest.raises(InvalidRequest):
            prepare_template_branding(data, sample_service, template)


class TestPrepareServiceBranding:
    def test_new_fields_dual_write_legacy_fields(self, sample_service):
        org = create_organisation()
        sample_service.organisation_id = org.id
        branding = create_email_branding(organisation_id=org.id)
        data = {"default_header_type": "custom", "default_header_email_branding_id": str(branding.id)}

        prepare_service_branding(data, sample_service)

        assert data["email_branding"] == str(branding.id)
        assert data["default_branding_is_french"] is False

    def test_gc_fr_dual_writes_french_flag_and_clears_legacy_branding(self, sample_service):
        data = {"default_header_type": "gc_fr"}

        prepare_service_branding(data, sample_service)

        assert data["default_branding_is_french"] is True
        assert data["email_branding"] is None
        assert data["default_header_email_branding_id"] is None

    def test_legacy_payload_populates_new_fields(self, sample_service):
        branding = create_email_branding(name="legacy")
        branding.brand_type = BRANDING_BOTH_EN
        data = {"email_branding": str(branding.id)}

        prepare_service_branding(data, sample_service)

        assert data["default_header_type"] == "custom"
        assert data["default_header_email_branding_id"] == str(branding.id)

    def test_legacy_french_payload_populates_gc_fr(self, sample_service):
        sample_service.email_branding = None
        data = {"default_branding_is_french": True}

        prepare_service_branding(data, sample_service)

        assert data["default_header_type"] == "gc_fr"

    def test_rejects_none_header_as_service_default(self, sample_service):
        with pytest.raises(InvalidRequest):
            prepare_service_branding({"default_header_type": "none"}, sample_service)

    def test_rejects_unavailable_branding(self, sample_service):
        other_org = create_organisation(name="other")
        branding = create_email_branding(organisation_id=other_org.id)
        data = {"default_header_type": "custom", "default_header_email_branding_id": str(branding.id)}
        with pytest.raises(InvalidRequest):
            prepare_service_branding(data, sample_service)

    def test_unrelated_payload_is_untouched(self, sample_service):
        data = {"name": "new name"}
        prepare_service_branding(data, sample_service)
        assert data == {"name": "new name"}
