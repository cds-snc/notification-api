import uuid
from collections import namedtuple
from copy import deepcopy
from datetime import datetime
from unittest import TestCase
from unittest.mock import ANY, MagicMock, Mock, call

import pytest
from flask import current_app
from notifications_utils.recipients import validate_and_format_phone_number
from sqlalchemy import event

import app
from app import aws_sns_client, db
from app.config import Config
from app.dao import notifications_dao, provider_details_dao
from app.dao.provider_details_dao import (
    dao_switch_sms_provider_to_provider_with_identifier,
)
from app.dao.templates_dao import dao_get_template_by_id, dao_update_template
from app.delivery import send_to_providers
from app.exceptions import (
    DocumentDownloadException,
    InvalidUrlException,
    MalwareDetectedException,
    MalwareScanInProgressException,
    NotificationTechnicalFailureException,
)
from app.models import (
    BRANDING_BOTH_EN,
    BRANDING_BOTH_FR,
    BRANDING_FIP,
    BRANDING_ORG_BANNER_NEW,
    BRANDING_ORG_NEW,
    KEY_TYPE_NORMAL,
    KEY_TYPE_TEAM,
    KEY_TYPE_TEST,
    UPLOAD_DOCUMENT,
    EmailBranding,
    Notification,
    Service,
)
from tests.app.conftest import create_sample_email_template, document_download_response
from tests.app.db import (
    create_email_branding,
    create_notification,
    create_reply_to_email,
    create_service,
    create_service_sms_sender,
    create_service_with_defined_sms_sender,
    create_template,
    save_notification,
)
from tests.conftest import set_config_values

ATTACHMENT_DOCUMENT_ID = "11111111-2222-3333-4444-555555555555"
DOCUMENT_DOWNLOAD_API_HOST = "http://document-download.invalid"


@pytest.fixture
def document_download_api_host(notify_api):
    with set_config_values(notify_api, {"DOCUMENT_DOWNLOAD_API_HOST": DOCUMENT_DOWNLOAD_API_HOST}):
        yield DOCUMENT_DOWNLOAD_API_HOST


class TestProviderToUse:
    def test_should_use_pinpoint_for_sms_by_default_if_configured(self, restore_provider_details, notify_api):
        with set_config_values(
            notify_api,
            {
                "AWS_PINPOINT_SC_POOL_ID": "sc_pool_id",
                "AWS_PINPOINT_DEFAULT_POOL_ID": "default_pool_id",
            },
        ):
            provider = send_to_providers.provider_to_use("sms", "1234", "+16135551234")
        assert provider.name == "pinpoint"

    def test_should_use_sns_for_sms_by_default_if_partially_configured(self, restore_provider_details, notify_api):
        with set_config_values(
            notify_api,
            {
                "AWS_PINPOINT_SC_POOL_ID": "sc_pool_id",
                "AWS_PINPOINT_DEFAULT_POOL_ID": "",
                "AWS_PINPOINT_SC_TEMPLATE_IDS": [],
            },
        ):
            provider = send_to_providers.provider_to_use("sms", "1234", "+16135551234", template_id=uuid.uuid4())
        assert provider.name == "sns"

    def test_should_use_pinpoint_for_sms_for_sc_template_if_sc_pool_configured(self, restore_provider_details, notify_api):
        sc_template = uuid.uuid4()
        with set_config_values(
            notify_api,
            {
                "AWS_PINPOINT_SC_POOL_ID": "sc_pool_id",
                "AWS_PINPOINT_DEFAULT_POOL_ID": "",
                "AWS_PINPOINT_SC_TEMPLATE_IDS": [str(sc_template)],
            },
        ):
            provider = send_to_providers.provider_to_use("sms", "1234", "+16135551234", template_id=sc_template)
        assert provider.name == "pinpoint"

    def test_should_use_pinpoint_for_sms_if_dedicated_number(self, restore_provider_details, notify_api):
        with set_config_values(
            notify_api,
            {
                "AWS_PINPOINT_SC_POOL_ID": "sc_pool_id",
                "AWS_PINPOINT_DEFAULT_POOL_ID": "default_pool_id",
            },
        ):
            provider = send_to_providers.provider_to_use("sms", "1234", "+16135551234", False, "+12345678901")
        assert provider.name == "pinpoint"

    def test_should_use_pinpoint_for_sms_if_sending_to_the_US(self, restore_provider_details, notify_api):
        with set_config_values(
            notify_api,
            {
                "AWS_PINPOINT_SC_POOL_ID": "sc_pool_id",
                "AWS_PINPOINT_DEFAULT_POOL_ID": "default_pool_id",
            },
        ):
            provider = send_to_providers.provider_to_use("sms", "1234", "+17065551234")
        assert provider.name == "pinpoint"

    @pytest.mark.serial
    def test_should_use_pinpoint_for_sms_if_sending_outside_zone_1(self, restore_provider_details, notify_api):
        with set_config_values(
            notify_api,
            {
                "AWS_PINPOINT_SC_POOL_ID": "sc_pool_id",
                "AWS_PINPOINT_DEFAULT_POOL_ID": "default_pool_id",
            },
        ):
            provider = send_to_providers.provider_to_use("sms", "1234", "+447512501324", international=True)
        assert provider.name == "pinpoint"

    def test_should_use_sns_for_sms_if_sending_to_non_CA_zone_1(self, restore_provider_details, notify_api):
        with set_config_values(
            notify_api,
            {
                "AWS_PINPOINT_SC_POOL_ID": "sc_pool_id",
                "AWS_PINPOINT_DEFAULT_POOL_ID": "default_pool_id",
            },
        ):
            provider = send_to_providers.provider_to_use("sms", "1234", "+16715550123")
        assert provider.name == "sns"

    def test_should_use_sns_for_sms_if_match_fails(self, restore_provider_details, notify_api):
        with set_config_values(
            notify_api,
            {
                "AWS_PINPOINT_SC_POOL_ID": "sc_pool_id",
                "AWS_PINPOINT_DEFAULT_POOL_ID": "default_pool_id",
            },
        ):
            provider = send_to_providers.provider_to_use("sms", "1234", "8695550123")  # This number fails our matching code
        assert provider.name == "sns"

    @pytest.mark.parametrize("sc_pool_id, default_pool_id", [("", "default_pool_id"), ("sc_pool_id", "")])
    def test_should_use_sns_if_pinpoint_not_configured(self, restore_provider_details, notify_api, sc_pool_id, default_pool_id):
        with set_config_values(
            notify_api,
            {
                "AWS_PINPOINT_SC_POOL_ID": sc_pool_id,
                "AWS_PINPOINT_DEFAULT_POOL_ID": default_pool_id,
            },
        ):
            provider = send_to_providers.provider_to_use("sms", "1234", "+16135551234")
        assert provider.name == "sns"


@pytest.mark.skip(reason="Currently using only 1 SMS provider")
def test_should_return_highest_priority_active_provider(restore_provider_details):
    providers = provider_details_dao.get_provider_details_by_notification_type("sms")
    providers = [provider for provider in providers if provider.active]

    first = providers[0]
    second = providers[1]

    assert send_to_providers.provider_to_use("sms", "1234").name == first.identifier

    first.priority = 12
    second.priority = 10

    provider_details_dao.dao_update_provider_details(first)
    provider_details_dao.dao_update_provider_details(second)

    assert send_to_providers.provider_to_use("sms", "1234").name == second.identifier

    first.priority = 10
    first.active = False
    second.priority = 12

    provider_details_dao.dao_update_provider_details(first)
    provider_details_dao.dao_update_provider_details(second)

    assert send_to_providers.provider_to_use("sms", "1234").name == second.identifier

    first.active = True
    provider_details_dao.dao_update_provider_details(first)

    assert send_to_providers.provider_to_use("sms", "1234").name == first.identifier


def test_should_handle_opted_out_phone_numbers_if_using_pinpoint(notify_api, sample_template, mocker):
    mocker.patch("app.aws_pinpoint_client.send_sms", return_value="opted_out")
    db_notification = save_notification(
        create_notification(
            template=sample_template,
            to_field="+16135551234",
            status="created",
            reply_to_text=sample_template.service.get_default_sms_sender(),
        )
    )

    with set_config_values(
        notify_api,
        {
            "AWS_PINPOINT_SC_POOL_ID": "sc_pool_id",
            "AWS_PINPOINT_DEFAULT_POOL_ID": "default_pool_id",
        },
    ):
        send_to_providers.send_sms_to_provider(db_notification)

        notification = Notification.query.filter_by(id=db_notification.id).one()
        assert notification.status == "technical-failure"
        assert notification.provider_response == "Phone number is opted out"


def test_should_not_emit_international_signal_for_key_type_test_sms(sample_template, mocker):
    notification = save_notification(
        create_notification(
            template=sample_template,
            to_field="+447512501324",
            international=True,
            key_type=KEY_TYPE_TEST,
            status="created",
            reply_to_text=sample_template.service.get_default_sms_sender(),
        )
    )

    info_log_mock = mocker.patch("app.delivery.send_to_providers.current_app.logger.info")
    metric_mock = mocker.patch("app.delivery.send_to_providers.put_international_sms_metric")
    send_mock = mocker.patch("app.aws_sns_client.send_sms")
    mocker.patch("app.delivery.send_to_providers.send_sms_response", return_value="not-used")

    send_to_providers.send_sms_to_provider(notification)

    send_mock.assert_not_called()
    assert not any(call.args and call.args[0].startswith("International text sent") for call in info_log_mock.call_args_list)
    metric_mock.assert_not_called()


def test_should_not_emit_international_signal_for_opted_out_sms(sample_template, mocker):
    notification = save_notification(
        create_notification(
            template=sample_template,
            to_field="+447512501324",
            international=True,
            status="created",
            reply_to_text=sample_template.service.get_default_sms_sender(),
        )
    )

    info_log_mock = mocker.patch("app.delivery.send_to_providers.current_app.logger.info")
    metric_mock = mocker.patch("app.delivery.send_to_providers.put_international_sms_metric")
    mocker.patch("app.aws_sns_client.send_sms", return_value="opted_out")

    send_to_providers.send_sms_to_provider(notification)

    persisted_notification = Notification.query.filter_by(id=notification.id).one()
    assert persisted_notification.status == "technical-failure"
    assert not any(call.args and call.args[0].startswith("International text sent") for call in info_log_mock.call_args_list)
    metric_mock.assert_not_called()


def test_should_emit_international_signal_for_successfully_sent_sms(sample_template, mocker):
    notification = save_notification(
        create_notification(
            template=sample_template,
            to_field="+447512501324",
            international=True,
            status="created",
            reply_to_text=sample_template.service.get_default_sms_sender(),
        )
    )

    info_log_mock = mocker.patch("app.delivery.send_to_providers.current_app.logger.info")
    metric_mock = mocker.patch("app.delivery.send_to_providers.put_international_sms_metric")
    mocker.patch("app.aws_sns_client.send_sms", return_value="message_id_from_sns")

    send_to_providers.send_sms_to_provider(notification)

    assert any(call.args and call.args[0].startswith("International text sent") for call in info_log_mock.call_args_list)
    metric_mock.assert_called_once_with(send_to_providers.metrics_logger, notification.service_id)


def test_should_send_personalised_template_to_correct_sms_provider_and_persist(sample_sms_template_with_html, mocker):
    db_notification = save_notification(
        create_notification(
            template=sample_sms_template_with_html,
            to_field="+16502532222",
            personalisation={"name": "Jo"},
            status="created",
            reply_to_text=sample_sms_template_with_html.service.get_default_sms_sender(),
        )
    )

    statsd_mock = mocker.patch("app.delivery.send_to_providers.statsd_client")
    mocker.patch("app.aws_sns_client.send_sms", return_value="message_id_from_sns")

    send_to_providers.send_sms_to_provider(db_notification)

    aws_sns_client.send_sms.assert_called_once_with(
        to=validate_and_format_phone_number("+16502532222"),
        content="Sample service: Hello Jo\nHere is <em>some HTML</em> & entities",
        reference=str(db_notification.id),
        sender=current_app.config["FROM_NUMBER"],
        template_id=sample_sms_template_with_html.id,
        service_id=sample_sms_template_with_html.service_id,
        sending_vehicle=None,
    )

    notification = Notification.query.filter_by(id=db_notification.id).one()

    assert notification.status == "sent"
    assert notification.sent_at <= datetime.utcnow()
    assert notification.sent_by == "sns"
    assert notification.billable_units == 1
    assert notification.personalisation == {"name": "Jo"}
    assert notification.reference == "message_id_from_sns"

    statsd_timing_calls = statsd_mock.timing_with_dates.call_args_list

    assert call("sms.total-time", notification.sent_at, notification.created_at) in statsd_timing_calls
    assert call("sms.process_type-normal", notification.sent_at, notification.created_at) in statsd_timing_calls
    assert call("sms.process_type-normal") in statsd_mock.incr.call_args_list


def test_should_send_personalised_template_to_correct_email_provider_and_persist(sample_email_template_with_html, mocker):
    db_notification = save_notification(
        create_notification(
            template=sample_email_template_with_html,
            to_field="jo.smith@example.com",
            personalisation={"name": "Jo"},
        )
    )

    mocker.patch("app.aws_ses_client.send_email", return_value="reference")
    statsd_mock = mocker.patch("app.delivery.send_to_providers.statsd_client")
    mocker.patch("app.delivery.send_to_providers.bounce_rate_client")

    send_to_providers.send_email_to_provider(db_notification)

    app.aws_ses_client.send_email.assert_called_once_with(
        '"=?utf-8?B?U2FtcGxlIHNlcnZpY2U=?=" <sample.service@notification.canada.ca>',
        "jo.smith@example.com",
        "Jo <em>some HTML</em>",
        body="Hello Jo\nThis is an email from GOV.\u200bUK with <em>some HTML</em>\n",
        html_body=ANY,
        reply_to_address=None,
        attachments=[],
        extra_headers={},
    )

    assert "<!DOCTYPE html" in app.aws_ses_client.send_email.call_args[1]["html_body"]
    assert "&lt;em&gt;some HTML&lt;/em&gt;" in app.aws_ses_client.send_email.call_args[1]["html_body"]

    notification = Notification.query.filter_by(id=db_notification.id).one()
    assert notification.status == "sending"
    assert notification.sent_at <= datetime.utcnow()
    assert notification.sent_by == "ses"
    assert notification.personalisation == {"name": "Jo"}

    statsd_timing_calls = statsd_mock.timing_with_dates.call_args_list
    statsd_key = "email.no-attachments.process_type-normal"
    assert call("email.total-time", notification.sent_at, notification.created_at) in statsd_timing_calls
    assert call(statsd_key, notification.sent_at, notification.created_at) in statsd_timing_calls
    assert call(statsd_key) in statsd_mock.incr.call_args_list


@pytest.mark.parametrize(
    "personalisation_key, unsubscribe_url",
    [
        ("unsubscribe_url", "https://example.com/unsubscribe/abc123"),
        ("unsub_url", "https://example.com/unsub/abc123"),
        ("unsub_link", "https://example.com/unsub-link/abc123"),
    ],
)
def test_send_email_adds_one_click_unsubscribe_headers_when_use_custom_unsubscribe_url_enabled(
    sample_service, mocker, personalisation_key, unsubscribe_url
):
    template = create_template(
        sample_service,
        template_type="email",
        subject="Hello",
        content=f"Body with (({personalisation_key}))",
    )
    template.use_custom_unsubscribe_url = True
    dao_update_template(template)

    db_notification = save_notification(
        create_notification(
            template=template,
            to_field="user@example.com",
            personalisation={personalisation_key: unsubscribe_url},
        )
    )

    send_mock = mocker.patch("app.aws_ses_client.send_email", return_value="reference")
    mocker.patch("app.delivery.send_to_providers.statsd_client")
    mocker.patch("app.delivery.send_to_providers.bounce_rate_client")

    send_to_providers.send_email_to_provider(db_notification)

    send_mock.assert_called_once()
    call_kwargs = send_mock.call_args[1]
    assert call_kwargs["extra_headers"] == {
        "List-Unsubscribe": f"<{unsubscribe_url}>",
        "List-Unsubscribe-Post": "List-Unsubscribe=One-Click",
    }


def test_send_email_does_not_add_unsubscribe_headers_when_use_custom_unsubscribe_url_disabled(sample_service, mocker):
    template = create_template(
        sample_service,
        template_type="email",
        subject="Hello",
        content="Body with ((unsubscribe_url))",
    )
    # use_custom_unsubscribe_url defaults to False — no DB update needed

    db_notification = save_notification(
        create_notification(
            template=template,
            to_field="user@example.com",
            personalisation={"unsubscribe_url": "https://example.com/unsub"},
        )
    )

    send_mock = mocker.patch("app.aws_ses_client.send_email", return_value="reference")
    mocker.patch("app.delivery.send_to_providers.statsd_client")
    mocker.patch("app.delivery.send_to_providers.bounce_rate_client")

    send_to_providers.send_email_to_provider(db_notification)

    send_mock.assert_called_once()
    assert send_mock.call_args[1]["extra_headers"] == {}


@pytest.mark.parametrize(
    "bad_url",
    [
        "ftp://example.com/unsub",
        "file:///etc/passwd",
        "javascript:alert(1)",
        "//example.com/unsub",
        "example.com/unsub",
        "http://example.com/unsub",  # http is not allowed, only https
        "https://hi",  # no dot in hostname
        "https://example.com/unsub\r\nX-Injected: evil",  # CRLF header injection attempt
        "https://example.com/unsub\nX-Injected: evil",  # LF header injection attempt
        "",
    ],
)
def test_send_email_does_not_add_unsubscribe_headers_for_invalid_url_scheme(sample_service, mocker, bad_url):
    template = create_template(
        sample_service,
        template_type="email",
        subject="Hello",
        content="Body with ((unsubscribe_url))",
    )
    template.use_custom_unsubscribe_url = True
    dao_update_template(template)

    db_notification = save_notification(
        create_notification(
            template=template,
            to_field="user@example.com",
            personalisation={"unsubscribe_url": bad_url},
        )
    )

    send_mock = mocker.patch("app.aws_ses_client.send_email", return_value="reference")
    mocker.patch("app.delivery.send_to_providers.statsd_client")
    mocker.patch("app.delivery.send_to_providers.bounce_rate_client")
    logger_mock = mocker.patch("app.delivery.send_to_providers.current_app.logger.warning")

    send_to_providers.send_email_to_provider(db_notification)

    send_mock.assert_called_once()
    assert send_mock.call_args[1]["extra_headers"] == {}
    if bad_url:
        logger_mock.assert_called_once()
        assert "invalid unsubscribe_url" in logger_mock.call_args[0][0]


@pytest.mark.skip(reason="the validator can throw a 500 causing us to fail all tests")
def test_should_send_personalised_template_with_html_enabled(sample_email_template_with_advanced_html, mocker, notify_api):
    db_notification = save_notification(
        create_notification(
            template=sample_email_template_with_advanced_html,
            to_field="jo.smith@example.com",
            personalisation={"name": "Jo"},
        )
    )

    mocker.patch("app.aws_ses_client.send_email", return_value="reference")

    with set_config_values(
        notify_api,
        {
            "ALLOW_HTML_SERVICE_IDS": str(db_notification.service.id),
        },
    ):
        send_to_providers.send_email_to_provider(db_notification)

    app.aws_ses_client.send_email.assert_called_once_with(
        '"Sample service" <sample.service@notification.canada.ca>',
        "jo.smith@example.com",
        "Jo <em>some HTML</em>",
        body="<div style='color: pink' dir='rtl'>Jo <em>some HTML</em> that should be right aligned</div>\n",
        html_body=ANY,
        reply_to_address=None,
        attachments=[],
        extra_headers={},
    )

    assert "<!DOCTYPE html" in app.aws_ses_client.send_email.call_args[1]["html_body"]
    assert (
        "<div style='color: pink' dir='rtl'>Jo <em>some HTML</em> that should be right aligned</div>"
        in app.aws_ses_client.send_email.call_args[1]["html_body"]
    )


def test_send_email_uses_the_environments_asset_domain_for_default_branding(sample_email_template, mocker, notify_api):
    db_notification = save_notification(create_notification(template=sample_email_template))
    mocker.patch("app.aws_ses_client.send_email", return_value="reference")

    with set_config_values(notify_api, {"ASSET_DOMAIN": "assets.staging.example.com"}):
        send_to_providers.send_email_to_provider(db_notification)

    html_body = app.aws_ses_client.send_email.call_args[1]["html_body"]
    assert "https://assets.staging.example.com/email-assets/gc-logo-en-" in html_body
    assert "https://assets.staging.example.com/email-assets/canada-logo-" in html_body
    assert "assets.notification.canada.ca" not in html_body


def test_should_not_send_email_message_when_service_is_inactive_notifcation_is_in_tech_failure(
    sample_service, sample_notification, mocker
):
    sample_service.active = False
    send_mock = mocker.patch("app.aws_ses_client.send_email", return_value="reference")

    with pytest.raises(NotificationTechnicalFailureException) as e:
        send_to_providers.send_email_to_provider(sample_notification)
    assert str(sample_notification.id) in str(e.value)
    send_mock.assert_not_called()
    assert Notification.query.get(sample_notification.id).status == "technical-failure"


def test_should_respect_custom_sending_domains(sample_service, mocker, sample_email_template_with_html):
    db_notification = save_notification(
        create_notification(
            template=sample_email_template_with_html,
            to_field="jo.smith@example.com",
            personalisation={"name": "Jo"},
        )
    )

    sample_service.sending_domain = "foo.bar"
    mocker.patch("app.aws_ses_client.send_email", return_value="reference")
    mocker.patch("app.delivery.send_to_providers.bounce_rate_client")

    send_to_providers.send_email_to_provider(db_notification)

    app.aws_ses_client.send_email.assert_called_once_with(
        '"=?utf-8?B?U2FtcGxlIHNlcnZpY2U=?=" <sample.service@foo.bar>',
        "jo.smith@example.com",
        "Jo <em>some HTML</em>",
        body="Hello Jo\nThis is an email from GOV.\u200bUK with <em>some HTML</em>\n",
        html_body=ANY,
        reply_to_address=None,
        attachments=[],
        extra_headers={},
    )


@pytest.mark.parametrize("client_send", ["app.aws_sns_client.send_sms"])
def test_should_not_send_sms_message_when_service_is_inactive_notifcation_is_in_tech_failure(
    sample_service, sample_notification, mocker, client_send
):
    sample_service.active = False
    send_mock = mocker.patch(client_send, return_value="reference")

    with pytest.raises(NotificationTechnicalFailureException) as e:
        send_to_providers.send_sms_to_provider(sample_notification)
    assert str(sample_notification.id) in str(e.value)
    send_mock.assert_not_called()
    assert Notification.query.get(sample_notification.id).status == "technical-failure"


@pytest.mark.parametrize("var", ["", " "])
def test_should_not_send_sms_message_when_message_is_empty_or_whitespace(sample_service, mocker, var):
    sample_service.prefix_sms = False
    template = create_template(sample_service, content="((var))")
    notification = save_notification(
        create_notification(
            template=template,
            personalisation={"var": var},
            to_field="+16502532222",
            status="created",
            reply_to_text=sample_service.get_default_sms_sender(),
        )
    )

    send_mock = mocker.patch("app.aws_sns_client.send_sms", return_value="reference")

    send_to_providers.send_sms_to_provider(notification)

    send_mock.assert_not_called()
    assert Notification.query.get(notification.id).status == "technical-failure"


def test_should_not_send_sms_message_to_internal_test_number(sample_service, mocker):
    template = create_template(sample_service)
    notification = save_notification(
        create_notification(
            template=template,
            to_field=Config.INTERNAL_TEST_NUMBER,
            status="created",
            reply_to_text=sample_service.get_default_sms_sender(),
        )
    )
    mocker.patch("app.delivery.send_to_providers.send_sms_response", return_value="reference")
    send_mock = mocker.patch("app.aws_sns_client.send_sms")
    send_to_providers.send_sms_to_provider(notification)

    send_mock.assert_not_called()
    assert Notification.query.get(notification.id).status == "sent"


def test_send_sms_should_use_template_version_from_notification_not_latest(sample_template, mocker):
    db_notification = save_notification(
        create_notification(
            template=sample_template,
            to_field="+16502532222",
            status="created",
            reply_to_text=sample_template.service.get_default_sms_sender(),
        )
    )

    mocker.patch("app.aws_sns_client.send_sms", return_value="message_id_from_sns")

    version_on_notification = sample_template.version

    # Change the template
    from app.dao.templates_dao import dao_get_template_by_id, dao_update_template

    sample_template.content = sample_template.content + " another version of the template"
    dao_update_template(sample_template)
    t = dao_get_template_by_id(sample_template.id)
    assert t.version > version_on_notification

    send_to_providers.send_sms_to_provider(db_notification)

    aws_sns_client.send_sms.assert_called_once_with(
        to=validate_and_format_phone_number("+16502532222"),
        content="Sample service: This is a template:\nwith a newline",
        reference=str(db_notification.id),
        sender=current_app.config["FROM_NUMBER"],
        template_id=sample_template.id,
        service_id=sample_template.service_id,
        sending_vehicle=ANY,
    )

    persisted_notification = notifications_dao.get_notification_by_id(db_notification.id)
    assert persisted_notification.to == db_notification.to
    assert persisted_notification.template_id == sample_template.id
    assert persisted_notification.template_version == version_on_notification
    assert persisted_notification.template_version != sample_template.version
    assert persisted_notification.status == "sent"
    assert persisted_notification.reference == "message_id_from_sns"
    assert not persisted_notification.personalisation


@pytest.mark.parametrize("research_mode, key_type", [(True, KEY_TYPE_NORMAL), (False, KEY_TYPE_TEST)])
def test_should_call_send_sms_response_task_if_research_mode(
    notify_db, sample_service, sample_notification, mocker, research_mode, key_type
):
    mocker.patch("app.aws_sns_client.send_sms")
    mocker.patch("app.delivery.send_to_providers.send_sms_response", return_value="not-used")

    if research_mode:
        sample_service.research_mode = True
        notify_db.session.add(sample_service)
        notify_db.session.commit()

    sample_notification.key_type = key_type

    send_to_providers.send_sms_to_provider(sample_notification)
    assert not aws_sns_client.send_sms.called

    app.delivery.send_to_providers.send_sms_response.assert_called_once_with(
        "sns", sample_notification.to, sample_notification.reference
    )

    persisted_notification = notifications_dao.get_notification_by_id(sample_notification.id)
    assert persisted_notification.to == sample_notification.to
    assert persisted_notification.template_id == sample_notification.template_id
    assert persisted_notification.status == "sent"
    assert persisted_notification.sent_at <= datetime.utcnow()
    assert persisted_notification.sent_by == "sns"
    assert not persisted_notification.personalisation


def test_should_not_send_to_provider_when_status_is_not_created(sample_template, mocker):
    notification = save_notification(create_notification(template=sample_template, status="sending"))
    mocker.patch("app.aws_sns_client.send_sms")
    response_mock = mocker.patch("app.delivery.send_to_providers.send_sms_response")

    send_to_providers.send_sms_to_provider(notification)

    app.aws_sns_client.send_sms.assert_not_called()
    response_mock.assert_not_called()


def test_should_send_sms_with_downgraded_content(notify_db_session, mocker):
    # é, o, and u are in GSM.
    # grapes, tabs, zero width space and ellipsis are not
    msg = "é o u 🍇 foo\tbar\u200bbaz((misc))…"
    placeholder = "∆∆∆abc"
    gsm_message = "?odz Housing Service: é o u ? foo barbaz???abc..."
    service = create_service(service_name="Łódź Housing Service")
    template = create_template(service, content=msg)
    db_notification = save_notification(create_notification(template=template, personalisation={"misc": placeholder}))

    mocker.patch("app.aws_sns_client.send_sms", return_value="message_id_from_sns")

    send_to_providers.send_sms_to_provider(db_notification)

    aws_sns_client.send_sms.assert_called_once_with(
        to=ANY, content=gsm_message, reference=ANY, sender=ANY, template_id=ANY, service_id=ANY, sending_vehicle=ANY
    )


def test_send_sms_should_use_service_sms_sender(sample_service, sample_template, mocker):
    mocker.patch("app.aws_sns_client.send_sms", return_value="message_id_from_sns")

    sms_sender = create_service_sms_sender(service=sample_service, sms_sender="123456", is_default=False)
    db_notification = save_notification(create_notification(template=sample_template, reply_to_text=sms_sender.sms_sender))

    send_to_providers.send_sms_to_provider(
        db_notification,
    )

    app.aws_sns_client.send_sms.assert_called_once_with(
        to=ANY,
        content=ANY,
        reference=ANY,
        sender=sms_sender.sms_sender,
        template_id=ANY,
        service_id=ANY,
        sending_vehicle=ANY,
    )


@pytest.mark.parametrize("research_mode,key_type", [(True, KEY_TYPE_NORMAL), (False, KEY_TYPE_TEST)])
def test_send_email_to_provider_should_call_research_mode_task_response_task_if_research_mode(
    sample_service, sample_email_template, mocker, research_mode, key_type
):
    notification = save_notification(
        create_notification(
            template=sample_email_template,
            to_field="john@smith.com",
            key_type=key_type,
            billable_units=0,
        )
    )
    sample_service.research_mode = research_mode

    reference = str(uuid.uuid4())
    mocker.patch("app.aws_ses_client.send_email")
    mocker.patch("app.delivery.send_to_providers.send_email_response", return_value=reference)

    send_to_providers.send_email_to_provider(notification)

    assert not app.aws_ses_client.send_email.called
    app.delivery.send_to_providers.send_email_response.assert_called_once_with("john@smith.com")
    persisted_notification = Notification.query.filter_by(id=notification.id).one()
    assert persisted_notification.to == "john@smith.com"
    assert persisted_notification.template_id == sample_email_template.id
    assert persisted_notification.status == "sending"
    assert persisted_notification.sent_at <= datetime.utcnow()
    assert persisted_notification.created_at <= datetime.utcnow()
    assert persisted_notification.sent_by == "ses"
    assert persisted_notification.reference == str(reference)
    assert persisted_notification.billable_units == 0


def test_send_email_to_provider_should_not_send_to_provider_when_status_is_not_created(sample_email_template, mocker):
    notification = save_notification(create_notification(template=sample_email_template, status="sending"))
    mocker.patch("app.aws_ses_client.send_email")
    mocker.patch("app.delivery.send_to_providers.send_email_response")

    send_to_providers.send_email_to_provider(notification)
    app.aws_ses_client.send_email.assert_not_called()
    app.delivery.send_to_providers.send_email_response.assert_not_called()


def test_send_email_should_use_service_reply_to_email(sample_service, sample_email_template, mocker):
    mocker.patch("app.aws_ses_client.send_email", return_value="reference")
    mocker.patch("app.delivery.send_to_providers.bounce_rate_client")

    db_notification = save_notification(create_notification(template=sample_email_template, reply_to_text="foo@bar.com"))
    create_reply_to_email(service=sample_service, email_address="foo@bar.com")

    send_to_providers.send_email_to_provider(
        db_notification,
    )

    app.aws_ses_client.send_email.assert_called_once_with(
        ANY,
        ANY,
        ANY,
        body=ANY,
        html_body=ANY,
        reply_to_address="foo@bar.com",
        attachments=[],
        extra_headers={},
    )


def test_send_email_should_use_default_service_reply_to_email_when_two_are_set(sample_service, sample_email_template, mocker):
    mocker.patch("app.aws_ses_client.send_email", return_value="reference")
    mocker.patch("app.delivery.send_to_providers.bounce_rate_client")

    create_reply_to_email(service=sample_service, email_address="foo@bar.com")
    create_reply_to_email(service=sample_service, email_address="foo_two@bar.com", is_default=False)

    db_notification = save_notification(create_notification(template=sample_email_template, reply_to_text="foo@bar.com"))

    send_to_providers.send_email_to_provider(
        db_notification,
    )

    app.aws_ses_client.send_email.assert_called_once_with(
        ANY,
        ANY,
        ANY,
        body=ANY,
        html_body=ANY,
        reply_to_address="foo@bar.com",
        attachments=[],
        extra_headers={},
    )


def test_send_email_should_use_non_default_service_reply_to_email_when_it_is_set(sample_service, sample_email_template, mocker):
    mocker.patch("app.aws_ses_client.send_email", return_value="reference")
    mocker.patch("app.delivery.send_to_providers.bounce_rate_client")

    create_reply_to_email(service=sample_service, email_address="foo@bar.com")
    create_reply_to_email(service=sample_service, email_address="foo_two@bar.com", is_default=False)

    db_notification = save_notification(create_notification(template=sample_email_template, reply_to_text="foo_two@bar.com"))

    send_to_providers.send_email_to_provider(
        db_notification,
    )

    app.aws_ses_client.send_email.assert_called_once_with(
        ANY,
        ANY,
        ANY,
        body=ANY,
        html_body=ANY,
        reply_to_address="foo_two@bar.com",
        attachments=[],
        extra_headers={},
    )


def test_get_html_email_renderer_should_return_for_normal_service(sample_service):
    options = send_to_providers.get_html_email_options(sample_service)
    assert options["fip_banner_english"] is True
    assert options["fip_banner_french"] is False
    assert "brand_colour" not in options.keys()
    assert "brand_logo" not in options.keys()
    assert "brand_text" not in options.keys()
    assert "brand_name" not in options.keys()


@pytest.mark.parametrize(
    "branding_type, fip_banner_english, fip_banner_french",
    [
        (BRANDING_ORG_NEW, False, False),
        (BRANDING_BOTH_EN, True, False),
        (BRANDING_BOTH_FR, False, True),
        (BRANDING_ORG_BANNER_NEW, False, False),
        (BRANDING_FIP, False, False),
    ],
)
def test_get_html_email_renderer_with_branding_details(
    branding_type, fip_banner_english, fip_banner_french, notify_db, sample_service
):
    email_branding = EmailBranding(
        brand_type=branding_type,
        colour="#000000",
        logo="justice-league.png",
        name="Justice League",
        text="League of Justice",
        created_by_id=sample_service.created_by.id,
    )
    sample_service.email_branding = email_branding
    notify_db.session.add_all([sample_service, email_branding])
    notify_db.session.commit()

    options = send_to_providers.get_html_email_options(sample_service)

    assert options["fip_banner_english"] == fip_banner_english
    assert options["fip_banner_french"] == fip_banner_french
    assert options["branding_type"] == branding_type
    assert options["brand_colour"] == "#000000"
    assert options["brand_text"] == "League of Justice"
    assert options["brand_name"] == "Justice League"

    if branding_type == BRANDING_ORG_BANNER_NEW:
        assert options["logo_with_background_colour"] is True
    else:
        assert options["logo_with_background_colour"] is False


def test_get_html_email_renderer_with_branding_details_and_render_fip_banner_english_only(notify_db, sample_service):
    sample_service.email_branding = None
    notify_db.session.add_all([sample_service])
    notify_db.session.commit()
    options = send_to_providers.get_html_email_options(sample_service)

    assert options == {
        "fip_banner_english": True,
        "fip_banner_french": False,
        "logo_with_background_colour": False,
        "alt_text_en": None,
        "alt_text_fr": None,
    }


@pytest.fixture
def branded_email_template(sample_service):
    sample_service.email_branding = None
    sample_service.default_branding_is_french = False
    sample_service.default_header_type = "gc_fr"
    return create_template(sample_service, template_type="email", subject="subject")


def test_get_html_email_options_ignores_template_when_flag_off(notify_api, sample_service, branded_email_template):
    branded_email_template.header_type = "none"
    branded_email_template.footer_type = "none"

    with set_config_values(notify_api, {"FF_TEMPLATE_EMAIL_BRANDING": False}):
        options = send_to_providers.get_html_email_options(sample_service, branded_email_template)

    assert options == send_to_providers.get_html_email_options(sample_service)
    assert "show_footer" not in options


def test_get_html_email_options_uses_legacy_output_for_null_template_fields(notify_api, sample_service, branded_email_template):
    with set_config_values(notify_api, {"FF_TEMPLATE_EMAIL_BRANDING": True}):
        options = send_to_providers.get_html_email_options(sample_service, branded_email_template)

    assert options == send_to_providers.get_html_email_options(sample_service)


@pytest.mark.parametrize(
    "header_type, footer_type, expected",
    [
        ("gc_en", "wordmark", {"fip_banner_english": True, "fip_banner_french": False, "show_header": True, "show_footer": True}),
        ("gc_fr", "none", {"fip_banner_english": False, "fip_banner_french": True, "show_header": True, "show_footer": False}),
        (
            "none",
            "wordmark",
            {"fip_banner_english": False, "fip_banner_french": False, "show_header": False, "show_footer": True},
        ),
        ("none", "none", {"fip_banner_english": False, "fip_banner_french": False, "show_header": False, "show_footer": False}),
    ],
)
def test_get_html_email_options_renders_template_selections(
    notify_api, sample_service, branded_email_template, header_type, footer_type, expected
):
    branded_email_template.header_type = header_type
    branded_email_template.footer_type = footer_type

    with set_config_values(notify_api, {"FF_TEMPLATE_EMAIL_BRANDING": True}):
        options = send_to_providers.get_html_email_options(sample_service, branded_email_template)

    assert {key: options[key] for key in expected} == expected


def test_get_html_email_options_renders_custom_template_header(notify_api, sample_service, branded_email_template):
    branding_id = create_email_branding(name="template logo", text="Template Logo").id
    branded_email_template.header_type = "custom"
    branded_email_template.header_email_branding_id = branding_id
    branded_email_template.footer_type = "none"

    with set_config_values(notify_api, {"FF_TEMPLATE_EMAIL_BRANDING": True}):
        options = send_to_providers.get_html_email_options(sample_service, branded_email_template)

    assert options["brand_name"] == "template logo"
    assert options["brand_text"] == "Template Logo"
    assert options["show_footer"] is False


@pytest.mark.parametrize("historical", [False, True])
@pytest.mark.parametrize("branding_enabled", [False, True])
def test_custom_template_branding_is_loaded_in_template_query(
    notify_api, sample_service, branded_email_template, historical, branding_enabled
):
    original_branding = create_email_branding(name="original logo")
    current_branding = create_email_branding(name="current logo")
    original_branding_id = original_branding.id
    current_branding_id = current_branding.id
    branded_email_template.header_type = "custom"
    branded_email_template.header_email_branding_id = original_branding_id
    branded_email_template.footer_type = "none"
    dao_update_template(branded_email_template)
    original_version = branded_email_template.version
    branded_email_template.header_email_branding_id = current_branding_id
    dao_update_template(branded_email_template)
    template_id = branded_email_template.id
    service_id = sample_service.id
    db.session.remove()
    service = db.session.get(Service, service_id)
    legacy_options = send_to_providers.get_html_email_options(service)
    statements = []

    def record_statement(_connection, _cursor, statement, _parameters, _context, _executemany):
        if statement.lstrip().upper().startswith("SELECT"):
            statements.append(statement)

    engines = {db.get_engine(bind="writer"), db.get_engine(bind="reader")}
    for engine in engines:
        event.listen(engine, "before_cursor_execute", record_statement)
    try:
        with set_config_values(notify_api, {"FF_TEMPLATE_EMAIL_BRANDING": branding_enabled}):
            template = dao_get_template_by_id(
                template_id, original_version if historical else None, load_email_branding=branding_enabled
            )
            options = send_to_providers.get_html_email_options(service, template)
        if branding_enabled:
            assert options["brand_name"] == ("original logo" if historical else "current logo")
            assert options["show_footer"] is False
        else:
            assert options == legacy_options
        assert len(statements) == 1
        assert ("JOIN email_branding" in statements[0]) is branding_enabled
    finally:
        for engine in engines:
            event.remove(engine, "before_cursor_execute", record_statement)


def test_template_header_is_unchanged_when_service_default_changes(notify_api, sample_service, branded_email_template):
    branded_email_template.header_type = "gc_fr"
    branded_email_template.footer_type = "wordmark"

    with set_config_values(notify_api, {"FF_TEMPLATE_EMAIL_BRANDING": True}):
        before = send_to_providers.get_html_email_options(sample_service, branded_email_template)
        sample_service.default_header_type = "gc_en"
        after = send_to_providers.get_html_email_options(sample_service, branded_email_template)

    assert before["fip_banner_french"] is True
    assert after["fip_banner_french"] is True


def test_get_html_email_renderer_prepends_logo_path(notify_api):
    Service = namedtuple("Service", ["email_branding"])
    EmailBranding = namedtuple("EmailBranding", ["brand_type", "colour", "name", "logo", "text", "alt_text_en", "alt_text_fr"])

    email_branding = EmailBranding(
        brand_type=BRANDING_ORG_NEW,
        colour="#000000",
        logo="justice-league.png",
        name="Justice League",
        text="League of Justice",
        alt_text_en="alt_text_en",
        alt_text_fr="alt_text_fr",
    )
    service = Service(
        email_branding=email_branding,
    )

    renderer = send_to_providers.get_html_email_options(service)
    domain = "https://assets.notification.canada.ca"
    assert renderer["brand_logo"] == "{}{}".format(domain, "/justice-league.png")


def test_get_html_email_renderer_handles_email_branding_without_logo(notify_api):
    Service = namedtuple("Service", ["email_branding"])
    EmailBranding = namedtuple("EmailBranding", ["brand_type", "colour", "name", "logo", "text", "alt_text_en", "alt_text_fr"])

    email_branding = EmailBranding(
        brand_type=BRANDING_ORG_BANNER_NEW,
        colour="#000000",
        logo=None,
        name="Justice League",
        text="League of Justice",
        alt_text_en="alt_text_en",
        alt_text_fr="alt_text_fr",
    )
    service = Service(
        email_branding=email_branding,
    )

    renderer = send_to_providers.get_html_email_options(service)

    assert renderer["fip_banner_english"] is False
    assert renderer["logo_with_background_colour"] is True
    assert renderer["brand_logo"] is None
    assert renderer["brand_text"] == "League of Justice"
    assert renderer["brand_colour"] == "#000000"
    assert renderer["brand_name"] == "Justice League"
    assert renderer["alt_text_en"] == "alt_text_en"
    assert renderer["alt_text_fr"] == "alt_text_fr"


def test_should_not_update_notification_if_research_mode_on_exception(sample_service, sample_notification, mocker):
    mock_send_sms = mocker.patch("app.delivery.send_to_providers.send_sms_response", side_effect=Exception())
    sample_service.research_mode = True
    sample_notification.billable_units = 0

    with pytest.raises(Exception):
        send_to_providers.send_sms_to_provider(sample_notification)

    persisted_notification = notifications_dao.get_notification_by_id(sample_notification.id)
    assert persisted_notification.billable_units == 0
    assert mock_send_sms.called


def __update_notification(notification_to_update, research_mode, expected_status):
    if research_mode or notification_to_update.key_type == KEY_TYPE_TEST:
        notification_to_update.status = expected_status


@pytest.mark.parametrize(
    "research_mode,key_type, billable_units, expected_status",
    [
        (True, KEY_TYPE_NORMAL, 0, "delivered"),
        (False, KEY_TYPE_NORMAL, 1, "sent"),
        (False, KEY_TYPE_TEST, 0, "sent"),
        (True, KEY_TYPE_TEST, 0, "sent"),
        (True, KEY_TYPE_TEAM, 0, "delivered"),
        (False, KEY_TYPE_TEAM, 1, "sent"),
    ],
)
def test_should_update_billable_units_and_status_according_to_research_mode_and_key_type(
    sample_template, mocker, research_mode, key_type, billable_units, expected_status
):
    notification = save_notification(
        create_notification(template=sample_template, billable_units=0, status="created", key_type=key_type)
    )
    mocker.patch("app.aws_sns_client.send_sms", return_value="message_id_from_sns")
    mocker.patch(
        "app.delivery.send_to_providers.send_sms_response",
        side_effect=__update_notification(notification, research_mode, expected_status),
    )

    if research_mode:
        sample_template.service.research_mode = True

    send_to_providers.send_sms_to_provider(notification)
    assert notification.billable_units == billable_units
    assert notification.status == expected_status


def test_should_set_notification_billable_units_if_sending_to_provider_fails(
    sample_notification,
    mocker,
):
    mocker.patch("app.aws_sns_client.send_sms", side_effect=Exception())
    mock_toggle_provider = mocker.patch("app.delivery.send_to_providers.dao_toggle_sms_provider")

    sample_notification.billable_units = 0
    assert sample_notification.sent_by is None

    with pytest.raises(Exception):
        send_to_providers.send_sms_to_provider(sample_notification)

    assert sample_notification.billable_units == 1
    assert mock_toggle_provider.called


@pytest.mark.skip(reason="Currently not supporting international providers")
def test_should_send_sms_to_international_providers(restore_provider_details, sample_sms_template_with_html, sample_user, mocker):
    mocker.patch("app.provider_details.switch_providers.get_user_by_id", return_value=sample_user)

    dao_switch_sms_provider_to_provider_with_identifier("firetext")

    db_notification_uk = save_notification(
        create_notification(
            template=sample_sms_template_with_html,
            to_field="+16135555555",
            personalisation={"name": "Jo"},
            status="created",
            international=False,
            reply_to_text=sample_sms_template_with_html.service.get_default_sms_sender(),
        )
    )

    db_notification_international = save_notification(
        create_notification(
            template=sample_sms_template_with_html,
            to_field="+1613555555",
            personalisation={"name": "Jo"},
            status="created",
            international=False,
            reply_to_text=sample_sms_template_with_html.service.get_default_sms_sender(),
        )
    )

    mocker.patch("app.aws_sns_client.send_sms")

    send_to_providers.send_sms_to_provider(db_notification_uk)

    send_to_providers.send_sms_to_provider(db_notification_international)

    aws_sns_client.send_sms.assert_called_once_with(
        to="601117224412",
        content=ANY,
        reference=str(db_notification_international.id),
        sender=current_app.config["FROM_NUMBER"],
    )

    notification_uk = Notification.query.filter_by(id=db_notification_uk.id).one()
    notification_int = Notification.query.filter_by(id=db_notification_international.id).one()

    assert notification_uk.status == "sending"
    assert notification_uk.sent_by == "firetext"
    assert notification_int.status == "sent"


@pytest.mark.parametrize(
    "sms_sender, expected_sender, prefix_sms, expected_content",
    [
        ("foo", "foo", False, "bar"),
        ("foo", "foo", True, "Sample service: bar"),
        # if 40604 is actually in DB then treat that as if entered manually
        ("40604", "40604", False, "bar"),
        # 'testing' is the FROM_NUMBER during unit tests
        ("testing", "testing", True, "Sample service: bar"),
        ("testing", "testing", False, "bar"),
    ],
)
def test_should_handle_sms_sender_and_prefix_message(
    mocker, sms_sender, prefix_sms, expected_sender, expected_content, notify_db_session
):
    mocker.patch("app.aws_sns_client.send_sms", return_value="message_id_from_sns")
    service = create_service_with_defined_sms_sender(sms_sender_value=sms_sender, prefix_sms=prefix_sms)
    template = create_template(service, content="bar")
    notification = save_notification(create_notification(template, reply_to_text=sms_sender))

    send_to_providers.send_sms_to_provider(notification)

    aws_sns_client.send_sms.assert_called_once_with(
        content=expected_content,
        sender=expected_sender,
        to=ANY,
        reference=ANY,
        template_id=ANY,
        service_id=ANY,
        sending_vehicle=ANY,
    )


def test_send_email_to_provider_uses_reply_to_from_notification(sample_email_template, mocker):
    mocker.patch("app.aws_ses_client.send_email", return_value="reference")
    mocker.patch("app.delivery.send_to_providers.bounce_rate_client")

    db_notification = save_notification(create_notification(template=sample_email_template, reply_to_text="test@test.com"))

    send_to_providers.send_email_to_provider(
        db_notification,
    )

    app.aws_ses_client.send_email.assert_called_once_with(
        ANY,
        ANY,
        ANY,
        body=ANY,
        html_body=ANY,
        reply_to_address="test@test.com",
        attachments=[],
        extra_headers={},
    )


def test_should_not_send_email_message_to_internal_test_address(sample_service, sample_email_template, mocker):
    notification = save_notification(
        create_notification(
            template=sample_email_template,
            to_field=Config.INTERNAL_TEST_EMAIL_ADDRESS,
            status="created",
            reply_to_text=sample_service.get_default_reply_to_email_address(),
        )
    )
    mocker.patch("app.delivery.send_to_providers.send_email_response", return_value="reference")
    send_mock = mocker.patch("app.aws_ses_client.send_email")
    send_to_providers.send_email_to_provider(notification)

    send_mock.assert_not_called()
    assert Notification.query.get(notification.id).status == "sending"


def test_send_email_to_provider_should_format_reply_to_email_address(sample_email_template, mocker):
    mocker.patch("app.aws_ses_client.send_email", return_value="reference")
    mocker.patch("app.delivery.send_to_providers.bounce_rate_client")

    db_notification = save_notification(create_notification(template=sample_email_template, reply_to_text="test@test.com\t"))

    send_to_providers.send_email_to_provider(
        db_notification,
    )

    app.aws_ses_client.send_email.assert_called_once_with(
        ANY,
        ANY,
        ANY,
        body=ANY,
        html_body=ANY,
        reply_to_address="test@test.com",
        attachments=[],
        extra_headers={},
    )


def test_send_sms_to_provider_should_format_phone_number(sample_notification, mocker):
    sample_notification.to = "+1 650 253 2222"
    send_mock = mocker.patch("app.aws_sns_client.send_sms", return_value="message_id_from_sns")

    send_to_providers.send_sms_to_provider(sample_notification)

    assert send_mock.call_args[1]["to"] == "+16502532222"


def test_send_email_to_provider_should_format_email_address(sample_email_notification, mocker):
    sample_email_notification.to = "test@example.com\t"
    send_mock = mocker.patch("app.aws_ses_client.send_email", return_value="reference")
    mocker.patch("app.delivery.send_to_providers.bounce_rate_client")

    send_to_providers.send_email_to_provider(sample_email_notification)

    # to_addresses
    send_mock.assert_called_once_with(
        ANY,
        # to_addresses
        "test@example.com",
        ANY,
        body=ANY,
        html_body=ANY,
        reply_to_address=ANY,
        attachments=[],
        extra_headers={},
    )


def test_file_attachment_retry(mocker, notify_db, notify_db_session, document_download_api_host):
    template = create_sample_email_template(notify_db, notify_db_session, content="Here is your ((file))")

    class mock_response:
        status_code = 200

        def json():
            return {"GuardDutyMalwareScanStatus": "NO_THREATS_FOUND"}

    mocker.patch("app.delivery.send_to_providers.document_download_client.check_scan_verdict", return_value=mock_response)

    personalisation = {
        "file": document_download_response(
            {
                "id": ATTACHMENT_DOCUMENT_ID,
                "direct_file_url": "http://foo.bar/direct_file_url?key=abc-123_XYZ&sending_method=attach",
                "url": "http://foo.bar/url",
                "mime_type": "application/pdf",
            }
        )
    }
    personalisation["file"]["document"]["sending_method"] = "attach"
    personalisation["file"]["document"]["filename"] = "file.txt"

    db_notification = save_notification(create_notification(template=template, personalisation=personalisation))

    mocker.patch("app.delivery.send_to_providers.statsd_client")
    mocker.patch("app.aws_ses_client.send_email", return_value="reference")

    # When a urllib3 request attempts retries and fails it will wrap the offending exception in a MaxRetryError
    # thus we'll capture the logged exception and assert it's a MaxRetryError to verify that retries were attempted
    mock_logger = mocker.patch("app.delivery.send_to_providers.current_app.logger.error")
    logger_args = []

    def mock_error(*args):
        logger_args.append(args)

    mock_logger.side_effect = mock_error

    class MockHTTPResponse:
        def __init__(self, status):
            self.status = status
            self.data = b"file content" if status == 200 else b""

    mock_http = mocker.patch("urllib3.PoolManager")
    mock_http.return_value.request.side_effect = [
        MockHTTPResponse(500),
        MockHTTPResponse(500),
        MockHTTPResponse(500),
        MockHTTPResponse(500),
        MockHTTPResponse(500),
    ]

    send_to_providers.send_email_to_provider(db_notification)
    exception = logger_args[0][0].split("Exception: ")[1]
    assert mock_logger.call_count == 1
    assert "Max retries exceeded" in exception


def test_file_attachment_max_retries(mocker, notify_db, notify_db_session, document_download_api_host):
    template = create_sample_email_template(notify_db, notify_db_session, content="Here is your ((file))")

    class mock_response:
        status_code = 200

        def json():
            return {"GuardDutyMalwareScanStatus": "NO_THREATS_FOUND"}

    mocker.patch("app.delivery.send_to_providers.document_download_client.check_scan_verdict", return_value=mock_response)

    personalisation = {
        "file": document_download_response(
            {
                "id": ATTACHMENT_DOCUMENT_ID,
                "direct_file_url": "http://foo.bar/direct_file_url?key=abc-123_XYZ&sending_method=attach",
                "url": "http://foo.bar/url",
                "mime_type": "application/pdf",
            }
        )
    }
    personalisation["file"]["document"]["sending_method"] = "attach"
    personalisation["file"]["document"]["filename"] = "file.txt"

    db_notification = save_notification(create_notification(template=template, personalisation=personalisation))

    mocker.patch("app.delivery.send_to_providers.statsd_client")
    mocker.patch("app.aws_ses_client.send_email", return_value="reference")

    mock_logger = mocker.patch("app.delivery.send_to_providers.current_app.logger.error")
    send_to_providers.send_email_to_provider(db_notification)
    assert mock_logger.call_count == 1
    assert "Max retries exceeded" in mock_logger.call_args[0][0]


@pytest.fixture
def inline_image_notification(notify_api, notify_db_session, monkeypatch):
    service = create_service(service_permissions=["email", UPLOAD_DOCUMENT])
    template = create_template(service=service, template_type="email", content="Your chart:\n\n((chart))")
    monkeypatch.setitem(notify_api.config, "FF_ENABLE_INLINE_IMAGES", True)
    monkeypatch.setitem(notify_api.config, "INLINE_IMAGE_SERVICE_IDS", [str(service.id)])
    return save_notification(
        create_notification(
            template=template,
            personalisation={
                "chart": document_download_response(
                    {
                        "id": ATTACHMENT_DOCUMENT_ID,
                        "direct_file_url": "https://untrusted.invalid/image?key=abc-123_XYZ",
                        "sending_method": "attach",
                        "filename": "chart.png",
                        "mime_type": "image/png",
                        "inline_image": {"content_id": "chart-123", "alt_text": "Usage chart"},
                    }
                )
            },
        )
    )


@pytest.mark.parametrize(
    "sizing,with_attachment",
    [({}, False), ({"display_size": "original"}, True), ({"max_width": 1200}, True)],
)
def test_send_inline_image_to_provider_and_persist(
    mocker, notify_db_session, inline_image_notification, inline_image_data, document_download_api_host, sizing, with_attachment
):
    notification = inline_image_notification
    personalisation = deepcopy(notification.personalisation)
    personalisation["chart"]["document"]["inline_image"].update(sizing)
    if with_attachment:
        personalisation["attachment"] = document_download_response(
            {
                "id": str(uuid.uuid4()),
                "direct_file_url": "https://untrusted.invalid/file?key=abc-123_XYZ",
                "sending_method": "attach",
                "filename": "file.pdf",
                "mime_type": "application/pdf",
            }
        )
    notification.personalisation = personalisation
    original = deepcopy(personalisation)
    mocker.patch("app.delivery.send_to_providers.bounce_rate_client")
    statsd = mocker.patch("app.delivery.send_to_providers.statsd_client")
    scan = mocker.patch(
        "app.delivery.send_to_providers.document_download_client.check_scan_verdict", return_value=Mock(status_code=200)
    )
    download = mocker.patch(
        "app.delivery.send_to_providers.PoolManager.request",
        side_effect=[Mock(status=200, data=inline_image_data), Mock(status=200, data=b"pdf content")],
    )
    send = mocker.patch("app.aws_ses_client.send_email", return_value="inline-reference")

    send_to_providers.send_email_to_provider(notification)

    scan.assert_any_call(notification.service_id, ATTACHMENT_DOCUMENT_ID, "attach")
    assert download.call_args_list[0] == call(
        "GET",
        url=(
            f"{DOCUMENT_DOWNLOAD_API_HOST}/services/{notification.service_id}"
            f"/documents/{ATTACHMENT_DOCUMENT_ID}?key=abc-123_XYZ&sending_method=attach"
        ),
        redirect=False,
    )
    assert download.call_count == (2 if with_attachment else 1)
    send.assert_called_once()
    sent = send.call_args.kwargs
    assert sent["inline_images"] == [
        {"name": "chart.png", "data": inline_image_data, "mime_type": "image/png", "content_id": "chart-123"}
    ]
    assert sent["attachments"] == (
        [{"name": "file.pdf", "data": b"pdf content", "mime_type": "application/pdf"}] if with_attachment else []
    )
    assert '<img src="cid:chart-123"' in sent["html_body"]
    assert "Usage chart" in sent["body"]
    assert "inline_image" not in sent["body"]
    if "max_width" in sizing:
        assert "max-width: 1200px; width: auto;" in sent["html_body"]
    elif sizing.get("display_size") == "original":
        assert "max-width: none; width: auto;" in sent["html_body"]
    notify_db_session.session.expire_all()
    persisted = Notification.query.get(notification.id)
    assert persisted.status == "sending"
    assert persisted.reference == "inline-reference"
    assert persisted.sent_by == "ses"
    assert persisted.personalisation == original
    statsd.incr.assert_any_call("email.with-attachments.process_type-normal")


@pytest.mark.parametrize("scan_status", [408, 422])
def test_inline_image_scan_failure_does_not_send_or_advance_notification(mocker, inline_image_notification, scan_status):
    notification = inline_image_notification
    mocker.patch(
        "app.delivery.send_to_providers.document_download_client.check_scan_verdict", return_value=Mock(status_code=scan_status)
    )
    download = mocker.patch("app.delivery.send_to_providers.PoolManager.request")
    send = mocker.patch("app.aws_ses_client.send_email")

    with pytest.raises(DocumentDownloadException, match="Inline image scan did not succeed"):
        send_to_providers.send_email_to_provider(notification)

    download.assert_not_called()
    send.assert_not_called()
    assert Notification.query.get(notification.id).status == "created"


@pytest.mark.parametrize(
    "failure,message",
    [
        ("oversized", "Inline image exceeds the attachment size limit"),
        ("mime_mismatch", "Inline image content does not match its MIME type"),
        ("download_failure", "Inline image download failed"),
    ],
)
def test_invalid_inline_image_download_does_not_send_or_advance_notification(
    notify_api, monkeypatch, mocker, inline_image_notification, inline_image_data, failure, message
):
    notification = inline_image_notification
    image = inline_image_data
    status = 200
    if failure == "oversized":
        monkeypatch.setitem(notify_api.config, "ATTACHMENT_SIZE_LIMIT", len(image) - 1)
    elif failure == "mime_mismatch":
        personalisation = deepcopy(notification.personalisation)
        personalisation["chart"]["document"]["mime_type"] = "image/jpeg"
        notification.personalisation = personalisation
    else:
        status = 302
    mocker.patch("app.delivery.send_to_providers.document_download_client.check_scan_verdict", return_value=Mock(status_code=200))
    download = mocker.patch("app.delivery.send_to_providers.PoolManager.request", return_value=Mock(status=status, data=image))
    send = mocker.patch("app.aws_ses_client.send_email")

    with pytest.raises(DocumentDownloadException, match=message):
        send_to_providers.send_email_to_provider(notification)

    download.assert_called_once()
    send.assert_not_called()
    assert Notification.query.get(notification.id).status == "created"


@pytest.mark.parametrize(
    "filename_attribute_present, filename, expected_filename",
    [
        (False, "whatever", None),
        (True, None, None),
        (True, "custom_filename.pdf", "custom_filename.pdf"),
    ],
)
def test_notification_document_with_pdf_attachment(
    mocker,
    notify_db,
    notify_db_session,
    document_download_api_host,
    filename_attribute_present,
    filename,
    expected_filename,
):
    template = create_sample_email_template(notify_db, notify_db_session, content="Here is your ((file))")
    mocker.patch("app.delivery.send_to_providers.bounce_rate_client")

    class mock_response:
        status_code = 200

        def json():
            return {"GuardDutyMalwareScanStatus": "NO_THREATS_FOUND"}

    mocker.patch("app.delivery.send_to_providers.document_download_client.check_scan_verdict", return_value=mock_response)

    personalisation = {
        "file": document_download_response(
            {
                "id": ATTACHMENT_DOCUMENT_ID,
                "direct_file_url": "http://foo.bar/direct_file_url?key=abc-123_XYZ&sending_method=attach",
                "url": "http://foo.bar/url",
                "mime_type": "application/pdf",
            }
        )
    }
    if filename_attribute_present:
        personalisation["file"]["document"]["filename"] = filename
        personalisation["file"]["document"]["sending_method"] = "attach"
    else:
        personalisation["file"]["document"]["sending_method"] = "link"

    db_notification = save_notification(create_notification(template=template, personalisation=personalisation))

    statsd_mock = mocker.patch("app.delivery.send_to_providers.statsd_client")
    send_mock = mocker.patch("app.aws_ses_client.send_email", return_value="reference")
    mocker.patch("app.delivery.send_to_providers.Retry")

    response_return_mock = MagicMock()
    response_return_mock.status = 200
    response_return_mock.data = "Hello there!"

    response_mock = mocker.patch(
        "app.delivery.send_to_providers.PoolManager.request",
        return_value=response_return_mock,
    )

    send_to_providers.send_email_to_provider(db_notification)

    attachments = []
    if filename_attribute_present:
        response_mock.assert_called_with(
            "GET",
            url=(
                f"{DOCUMENT_DOWNLOAD_API_HOST}/services/{db_notification.service_id}"
                f"/documents/{ATTACHMENT_DOCUMENT_ID}?key=abc-123_XYZ&sending_method=attach"
            ),
        )
        attachments = [
            {
                "name": expected_filename,
                "data": "Hello there!",
                "mime_type": "application/pdf",
            }
        ]
    send_mock.assert_called_once_with(
        ANY,
        ANY,
        ANY,
        body=ANY,
        html_body=ANY,
        reply_to_address=ANY,
        attachments=attachments,
        extra_headers=ANY,
    )
    if not filename_attribute_present:
        assert "http://foo.bar/url" in send_mock.call_args[1]["html_body"]

    notification = Notification.query.get(db_notification.id)
    assert notification.status == "sending"

    if attachments:
        statsd_calls = statsd_mock.timing_with_dates.call_args_list
        statsd_key = "email.with-attachments.process_type-normal"
        assert call(statsd_key, notification.sent_at, notification.created_at) in statsd_calls
        assert call(statsd_key) in statsd_mock.incr.call_args_list


@pytest.mark.parametrize(
    "sending_method",
    [
        ("attach"),
        ("link"),
    ],
)
def test_notification_with_bad_file_attachment_url(mocker, notify_db, notify_db_session, sending_method):
    template = create_sample_email_template(notify_db, notify_db_session, content="Here is your ((file))")
    personalisation = {
        "file": document_download_response(
            {
                "direct_file_url": "file://foo.bar/file.txt" if sending_method == "attach" else "http://foo.bar/file.txt",
                "url": "file://foo.bar/file.txt" if sending_method == "link" else "http://foo.bar/file.txt",
                "mime_type": "application/pdf",
            }
        )
    }
    personalisation["file"]["document"]["sending_method"] = sending_method
    if sending_method == "attach":
        personalisation["file"]["document"]["filename"] = "file.txt"

    db_notification = save_notification(create_notification(template=template, personalisation=personalisation))

    mocker.patch("app.delivery.send_to_providers.Retry")

    with pytest.raises(InvalidUrlException):
        send_to_providers.send_email_to_provider(db_notification)


def test_attachment_is_never_fetched_from_personalisation_direct_file_url(
    mocker, notify_db, notify_db_session, document_download_api_host
):
    # SSRF regression: a crafted direct_file_url must not be used as the fetch target
    template = create_sample_email_template(notify_db, notify_db_session, content="Here is your ((file))")
    mocker.patch("app.delivery.send_to_providers.bounce_rate_client")
    scan_verdict = MagicMock(status_code=200)
    scan_verdict.json.return_value = {}
    check_scan_mock = mocker.patch(
        "app.delivery.send_to_providers.document_download_client.check_scan_verdict", return_value=scan_verdict
    )
    personalisation = {
        "file": document_download_response(
            {
                "id": ATTACHMENT_DOCUMENT_ID,
                "direct_file_url": "http://169.254.169.254/latest/meta-data/iam/security-credentials/role?key=abc",
                "sending_method": "attach",
                "filename": "x.txt",
                "mime_type": "text/plain",
            }
        )
    }
    db_notification = save_notification(create_notification(template=template, personalisation=personalisation))
    mocker.patch("app.delivery.send_to_providers.statsd_client")
    mocker.patch("app.aws_ses_client.send_email", return_value="reference")
    request_mock = mocker.patch(
        "app.delivery.send_to_providers.PoolManager.request", return_value=MagicMock(status=200, data=b"doc")
    )

    send_to_providers.send_email_to_provider(db_notification)

    check_scan_mock.assert_called_once_with(db_notification.service_id, ATTACHMENT_DOCUMENT_ID, "attach")
    fetched_url = request_mock.call_args[1]["url"]
    assert fetched_url == (
        f"{DOCUMENT_DOWNLOAD_API_HOST}/services/{db_notification.service_id}"
        f"/documents/{ATTACHMENT_DOCUMENT_ID}?key=abc&sending_method=attach"
    )
    assert "169.254.169.254" not in fetched_url


@pytest.mark.parametrize(
    "document_id, direct_file_url",
    [
        ("../../internal", "http://foo.bar/x?key=abc"),
        ("not-a-uuid", "http://foo.bar/x?key=abc"),
        (ATTACHMENT_DOCUMENT_ID, "http://foo.bar/x"),
        (ATTACHMENT_DOCUMENT_ID, "http://foo.bar/x?key=abc%26host%3Devil"),
        (ATTACHMENT_DOCUMENT_ID, "http://foo.bar/x?key=abc/../../"),
    ],
)
def test_attachment_with_invalid_document_reference_is_rejected(
    mocker, notify_db, notify_db_session, document_id, direct_file_url
):
    template = create_sample_email_template(notify_db, notify_db_session, content="Here is your ((file))")
    personalisation = {
        "file": document_download_response(
            {"id": document_id, "direct_file_url": direct_file_url, "sending_method": "attach", "filename": "x.txt"}
        )
    }
    db_notification = save_notification(create_notification(template=template, personalisation=personalisation))
    check_scan_mock = mocker.patch("app.delivery.send_to_providers.document_download_client.check_scan_verdict")
    request_mock = mocker.patch("app.delivery.send_to_providers.PoolManager.request")

    with pytest.raises(InvalidUrlException):
        send_to_providers.send_email_to_provider(db_notification)

    check_scan_mock.assert_not_called()
    request_mock.assert_not_called()


def test_notification_raises_error_if_message_contains_sin_pii_that_passes_luhn(
    sample_email_template_with_html, mocker, notify_api
):
    send_mock = mocker.patch("app.aws_ses_client.send_email", return_value="reference")

    db_notification = save_notification(
        create_notification(
            template=sample_email_template_with_html,
            to_field="jo.smith@example.com",
            personalisation={"name": "046-454-286"},
        )
    )

    with set_config_values(
        notify_api,
        {
            "SCAN_FOR_PII": "True",
        },
    ):
        with pytest.raises(NotificationTechnicalFailureException) as e:
            send_to_providers.send_email_to_provider(db_notification)
            assert db_notification.id in e.value

    send_mock.assert_not_called()

    assert Notification.query.get(db_notification.id).status == "pii-check-failed"


def test_notification_passes_if_message_contains_sin_pii_that_fails_luhn(sample_email_template_with_html, mocker, notify_api):
    send_mock = mocker.patch("app.aws_ses_client.send_email", return_value="reference")
    mocker.patch("app.delivery.send_to_providers.bounce_rate_client")

    db_notification = save_notification(
        create_notification(
            template=sample_email_template_with_html,
            to_field="jo.smith@example.com",
            personalisation={"name": "123-456-789"},
        )
    )

    send_to_providers.send_email_to_provider(db_notification)

    send_mock.assert_called()

    assert Notification.query.get(db_notification.id).status == "sending"


def test_notification_passes_if_message_contains_phone_number(sample_email_template_with_html, mocker):
    send_mock = mocker.patch("app.aws_ses_client.send_email", return_value="reference")
    mocker.patch("app.delivery.send_to_providers.bounce_rate_client")

    db_notification = save_notification(
        create_notification(
            template=sample_email_template_with_html,
            to_field="jo.smith@example.com",
            personalisation={"name": "123-456-7890"},
        )
    )

    send_to_providers.send_email_to_provider(db_notification)

    send_mock.assert_called()

    assert Notification.query.get(db_notification.id).status == "sending"


def test_is_service_allowed_html(sample_service: Service, notify_api):
    assert not send_to_providers.is_service_allowed_html(sample_service)
    with set_config_values(
        notify_api,
        {
            "ALLOW_HTML_SERVICE_IDS": str(sample_service.id),
        },
    ):
        assert send_to_providers.is_service_allowed_html(sample_service)


class TestMalware:
    def test_send_to_providers_fails_if_malware_detected(self, sample_email_template, mocker):
        send_mock = mocker.patch("app.aws_ses_client.send_email", return_value="reference")

        class mock_response:
            status_code = 423

            def json():
                return {"GuardDutyMalwareScanStatus": "THREATS_FOUND"}

        mocker.patch("app.delivery.send_to_providers.document_download_client.check_scan_verdict", return_value=mock_response)
        personalisation = {"file": document_download_response()}

        db_notification = save_notification(create_notification(template=sample_email_template, personalisation=personalisation))

        with pytest.raises(MalwareDetectedException) as e:
            send_to_providers.send_email_to_provider(db_notification)
            assert db_notification.id in e.value
        send_mock.assert_not_called()

        assert Notification.query.get(db_notification.id).status == "virus-scan-failed"

    def test_send_to_providers_fails_if_malware_scan_in_progress(self, sample_email_template, mocker):
        send_mock = mocker.patch("app.aws_ses_client.send_email", return_value="reference")

        class mock_response:
            status_code = 428

            def json():
                return {}

        mocker.patch("app.delivery.send_to_providers.document_download_client.check_scan_verdict", return_value=mock_response)
        personalisation = {"file": document_download_response()}

        db_notification = save_notification(create_notification(template=sample_email_template, personalisation=personalisation))

        with pytest.raises(MalwareScanInProgressException) as e:
            send_to_providers.send_email_to_provider(db_notification)
        assert isinstance(e.value, MalwareScanInProgressException)
        send_mock.assert_not_called()

        assert Notification.query.get(db_notification.id).status == "created"

    @pytest.mark.parametrize(
        "status_code_returned, scan_verdict",
        [
            (200, "clean"),
            (408, "scan_timed_out"),
            (422, "scan_unsupported"),
            (422, "scan_failed"),
        ],
    )
    def test_send_to_providers_succeeds_if_malware_verdict_clean(
        self, sample_email_template, mocker, status_code_returned, scan_verdict
    ):
        send_mock = mocker.patch("app.aws_ses_client.send_email", return_value="reference")
        mocker.patch("app.delivery.send_to_providers.bounce_rate_client")

        class mock_response:
            status_code = status_code_returned

            def json():
                return {"GuardDutyMalwareScanStatus": scan_verdict}

        mocker.patch("app.delivery.send_to_providers.document_download_client.check_scan_verdict", return_value=mock_response)
        personalisation = {"file": document_download_response()}

        db_notification = save_notification(create_notification(template=sample_email_template, personalisation=personalisation))

        send_to_providers.send_email_to_provider(db_notification)
        send_mock.assert_called_once()

        assert Notification.query.get(db_notification.id).status == "sending"

    def test_send_to_providers_fails_if_document_download_internal_error(self, sample_email_template, mocker):
        send_mock = mocker.patch("app.aws_ses_client.send_email", return_value="reference")

        class mock_response:
            status_code = 404

            def json():
                return {"GuardDutyMalwareScanStatus": "None"}

        mocker.patch("app.delivery.send_to_providers.document_download_client.check_scan_verdict", return_value=mock_response)
        personalisation = {"file": document_download_response()}

        db_notification = save_notification(create_notification(template=sample_email_template, personalisation=personalisation))

        with pytest.raises(DocumentDownloadException) as e:
            send_to_providers.send_email_to_provider(db_notification)
            assert db_notification.id in e.value
        send_mock.assert_not_called()

        assert Notification.query.get(db_notification.id).status == "technical-failure"


class TestBounceRate:
    def test_send_email_should_use_service_reply_to_email(self, sample_service, sample_email_template, mocker, notify_api):
        mocker.patch("app.aws_ses_client.send_email", return_value="reference")
        mocker.patch("app.bounce_rate_client.set_sliding_notifications")
        db_notification = save_notification(create_notification(template=sample_email_template, reply_to_text="foo@bar.com"))
        create_reply_to_email(service=sample_service, email_address="foo@bar.com")

        send_to_providers.send_email_to_provider(
            db_notification,
        )
        app.bounce_rate_client.set_sliding_notifications.assert_called_once_with(sample_service.id, str(db_notification.id))


@pytest.mark.parametrize(
    "encoded_text, charset, encoding, expected",
    [
        ("hello_world", "utf-8", "B", "=?utf-8?B?hello_world?="),
        ("hello_world", "utf-8", "Q", "=?utf-8?Q?hello_world?="),
        ("hello_world2", "utf-8", "B", "=?utf-8?B?hello_world2?="),
    ],
)
def test_mime_encoded_word_syntax_encoding(encoded_text, charset, encoding, expected):
    result = send_to_providers.mime_encoded_word_syntax(encoded_text=encoded_text, charset=charset, encoding=encoding)
    assert result == expected


class TestGetFromAddress(TestCase):
    def test_get_from_address_ascii(self):
        # Arrange
        friendly_from = "John Doe"
        email_from = "johndoe"
        sending_domain = "example.com"

        # Act
        result = send_to_providers.get_from_address(friendly_from, email_from, sending_domain)

        # Assert
        expected_result = '"=?utf-8?B?Sm9obiBEb2U=?=" <johndoe@example.com>'
        self.assertEqual(result, expected_result)

    def test_get_from_address_non_ascii(self):
        # Arrange
        friendly_from = "Jöhn Döe"
        email_from = "johndoe"
        sending_domain = "example.com"

        # Act
        result = send_to_providers.get_from_address(friendly_from, email_from, sending_domain)

        # Assert
        expected_result = '"=?utf-8?B?SsO2aG4gRMO2ZQ==?=" <johndoe@example.com>'
        self.assertEqual(result, expected_result)

    def test_get_from_address_empty_friendly_from(self):
        # Arrange
        friendly_from = ""
        email_from = "johndoe"
        sending_domain = "example.com"

        # Act
        result = send_to_providers.get_from_address(friendly_from, email_from, sending_domain)

        # Assert
        expected_result = '"=?utf-8?B??=" <johndoe@example.com>'
        self.assertEqual(result, expected_result)
