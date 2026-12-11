import json
import os
import subprocess
import sys
from email import message_from_string
from types import SimpleNamespace
from uuid import uuid4

import pytest
from notifications_utils.email_assets import (
    EMAIL_ASSETS_DIR,
    email_asset_urls,
    embedded_asset_content_id,
)

from app import aws_ses_client
from app.delivery import send_to_providers
from app.inline_images import should_embed_branding_images

BRANDING_IMAGES = ["canada-logo.png", "gc-logo-en.png"]


def test_flag_defaults_to_disabled():
    from app.config import Config

    assert Config.FF_EMBED_BRANDING_IMAGES is False
    assert Config.EMBED_BRANDING_IMAGES_DOMAINS == ["gc.ca", "canada.ca"]


@pytest.mark.parametrize(
    "csv_value,expected",
    [
        ("", []),
        (" servicecanada.gc.ca , .CRA-ARC.GC.CA,, ", ["servicecanada.gc.ca", "cra-arc.gc.ca"]),
    ],
)
def test_embed_domains_parse_csv(csv_value, expected):
    output = subprocess.check_output(
        [
            sys.executable,
            "-c",
            "import json; from app.config import Config; print(json.dumps(Config.EMBED_BRANDING_IMAGES_DOMAINS))",
        ],
        env={**os.environ, "EMBED_BRANDING_IMAGES_DOMAINS": csv_value},
        text=True,
    )
    assert json.loads(output) == expected


@pytest.mark.parametrize(
    "email_address,expected",
    [
        ("someone@servicecanada.gc.ca", True),
        ("someone@hrsdc-rhdcc.gc.ca", True),
        ("Someone@ServiceCanada.GC.CA", True),
        ("someone@gc.ca", True),
        ("someone@canada.ca", True),
        ("someone@tbs-sct.canada.ca", True),
        ("someone@servicecanada.gc.ca.", True),
        ("someone@notgc.ca", False),
        ("someone@gc.ca.example.com", False),
        ("someone@example.ca", False),
        ("not-an-email-address", False),
    ],
)
def test_should_embed_branding_images_for_matching_domains(notify_api, monkeypatch, email_address, expected):
    monkeypatch.setitem(notify_api.config, "FF_EMBED_BRANDING_IMAGES", True)
    monkeypatch.setitem(notify_api.config, "EMBED_BRANDING_IMAGES_DOMAINS", ["gc.ca", "canada.ca"])
    assert should_embed_branding_images(email_address) is expected


def test_should_not_embed_branding_images_when_flag_disabled(notify_api, monkeypatch):
    monkeypatch.setitem(notify_api.config, "FF_EMBED_BRANDING_IMAGES", False)
    monkeypatch.setitem(notify_api.config, "EMBED_BRANDING_IMAGES_DOMAINS", ["gc.ca"])
    assert should_embed_branding_images("someone@servicecanada.gc.ca") is False


def test_enabled_flag_requires_matching_renderer(monkeypatch):
    from flask import Flask
    from notifications_utils.template import HTMLEmailTemplate

    from app import create_app

    monkeypatch.setattr(HTMLEmailTemplate, "supports_embedded_email_assets", False, raising=False)
    with pytest.raises(RuntimeError, match="notification-utils release"):
        create_app(
            Flask("embed-branding-test"),
            config=SimpleNamespace(FF_ENABLE_INLINE_IMAGES=False, FF_EMBED_BRANDING_IMAGES=True),
        )


@pytest.fixture
def delivery(notify_api, monkeypatch, mocker):
    monkeypatch.setitem(notify_api.config, "FF_EMBED_BRANDING_IMAGES", True)
    monkeypatch.setitem(notify_api.config, "EMBED_BRANDING_IMAGES_DOMAINS", ["gc.ca", "canada.ca"])
    # Embedding the GC branding images must not depend on the user-supplied inline images feature
    monkeypatch.setitem(notify_api.config, "FF_ENABLE_INLINE_IMAGES", False)
    monkeypatch.setitem(notify_api.config, "SCAN_FOR_PII", False)
    service = SimpleNamespace(
        id=uuid4(),
        active=True,
        has_permission=lambda permission: False,
        research_mode=False,
        sending_domain="example.ca",
        name="Service",
        email_from="service",
    )
    notification = SimpleNamespace(
        id=uuid4(),
        service=service,
        service_id=service.id,
        status="created",
        personalisation={},
        template_id=uuid4(),
        template_version=1,
        key_type="normal",
        to="someone@servicecanada.gc.ca",
        reply_to_text=None,
        notification_type="email",
        sent_at=None,
        created_at=None,
    )
    template = SimpleNamespace(content="Hello", subject="Hello", template_type="email", process_type="normal")
    mocker.patch.object(send_to_providers, "provider_to_use", return_value=aws_ses_client)
    mocker.patch.object(send_to_providers, "dao_get_template_by_id", return_value=template)
    mocker.patch.object(send_to_providers, "_get_template_attachments", return_value=[])
    mocker.patch.object(
        send_to_providers, "get_html_email_options", return_value={"fip_banner_english": True, "fip_banner_french": False}
    )
    mocker.patch.object(send_to_providers, "is_service_allowed_html", return_value=False)
    mocker.patch.object(send_to_providers, "update_notification_to_sending")
    mocker.patch.object(send_to_providers, "dao_update_notification")
    mocker.patch.object(send_to_providers, "check_service_over_bounce_rate")
    mocker.patch.object(send_to_providers, "check_service_over_bounce_rate_old")
    mocker.patch.object(send_to_providers, "bounce_rate_client")
    statsd = mocker.patch.object(send_to_providers, "statsd_client")
    client = mocker.patch.object(aws_ses_client, "_client", create=True)
    client.send_raw_email.return_value = {"MessageId": "ses-message-id"}
    mocker.patch.object(aws_ses_client, "statsd_client", create=True)
    return SimpleNamespace(notification=notification, ses=client, statsd=statsd)


def sent_message(delivery):
    return message_from_string(delivery.ses.send_raw_email.call_args.kwargs["RawMessage"]["Data"])


def assert_branding_images_linked(message, asset_domain):
    assert message.get_content_type() == "multipart/alternative"
    html_part = message.get_payload(1)
    assert html_part.get_content_type() == "text/html"
    html = html_part.get_payload(decode=True).decode()
    assert "cid:" not in html
    for name in BRANDING_IMAGES:
        assert f'src="{email_asset_urls(asset_domain)[name]}"' in html


def test_delivery_embeds_branding_images_for_matching_recipient(delivery):
    send_to_providers.send_email_to_provider(delivery.notification)

    message = sent_message(delivery)
    assert message.get_content_type() == "multipart/alternative"
    related = message.get_payload(1)
    assert related.get_content_type() == "multipart/related"
    html = related.get_payload(0).get_payload(decode=True).decode()
    images = {part.get_filename(): part for part in related.get_payload()[1:]}
    assert sorted(images) == BRANDING_IMAGES
    for name, part in images.items():
        content_id = embedded_asset_content_id(name)
        assert f'src="cid:{content_id}"' in html
        assert part["Content-ID"] == f"<{content_id}>"
        assert part.get_content_type() == "image/png"
        assert part.get_content_disposition() == "inline"
        assert part.get_payload(decode=True) == (EMAIL_ASSETS_DIR / name).read_bytes()
    assert delivery.notification.reference == "ses-message-id"
    # Branding images are not user attachments, so the email is still counted as having none
    delivery.statsd.incr.assert_called_once_with("email.no-attachments.process_type-normal")


def test_delivery_links_branding_images_for_other_recipients(delivery, notify_api):
    delivery.notification.to = "someone@example.ca"

    send_to_providers.send_email_to_provider(delivery.notification)

    assert_branding_images_linked(sent_message(delivery), notify_api.config["ASSET_DOMAIN"])


def test_delivery_links_branding_images_when_flag_disabled(delivery, notify_api, monkeypatch):
    monkeypatch.setitem(notify_api.config, "FF_EMBED_BRANDING_IMAGES", False)

    send_to_providers.send_email_to_provider(delivery.notification)

    assert_branding_images_linked(sent_message(delivery), notify_api.config["ASSET_DOMAIN"])


def test_delivery_without_gc_branding_sends_no_inline_images(delivery, mocker):
    mocker.patch.object(
        send_to_providers, "get_html_email_options", return_value={"fip_banner_english": False, "fip_banner_french": False}
    )

    send_to_providers.send_email_to_provider(delivery.notification)

    message = sent_message(delivery)
    assert message.get_content_type() == "multipart/alternative"
    assert message.get_payload(1).get_content_type() == "text/html"
