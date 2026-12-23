import json
from datetime import datetime
from uuid import UUID

import pytest
from freezegun import freeze_time
from sqlalchemy import event
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm.exc import NoResultFound

from app import db, redis_store
from app.dao.templates_dao import (
    dao_create_template,
    dao_get_all_templates_for_service,
    dao_get_template_by_id,
    dao_get_template_by_id_and_service_id,
    dao_get_template_versions,
    dao_redact_template,
    dao_update_template,
    dao_update_template_category,
    dao_update_template_process_type,
    dao_update_template_reply_to,
)
from app.models import Template, TemplateHistory, TemplateRedacted
from app.schemas import reduced_template_schema, template_schema
from tests.app.db import create_letter_contact, create_template


@pytest.mark.parametrize(
    "template_type, subject, redact_personalisation",
    [
        ("sms", None, False),
        ("email", "subject", False),
        ("sms", None, True),
        ("email", "subject", True),
    ],
)
def test_create_template(sample_service, sample_user, template_type, subject, redact_personalisation, sample_template_category):
    data = {
        "name": "Sample Template",
        "template_type": template_type,
        "content": "Template content",
        "service": sample_service,
        "created_by": sample_user,
        "template_category_id": sample_template_category.id,
    }
    if template_type == "letter":
        data["postage"] = "second"
    if subject:
        data.update({"subject": subject})
    template = Template(**data)
    dao_create_template(template, redact_personalisation=redact_personalisation)

    assert Template.query.count() == 1
    assert len(dao_get_all_templates_for_service(sample_service.id)) == 1
    assert dao_get_all_templates_for_service(sample_service.id)[0].name == "Sample Template"
    assert dao_get_all_templates_for_service(sample_service.id)[0].process_type == "normal"
    assert (
        dao_get_all_templates_for_service(sample_service.id)[0].template_redacted.redact_personalisation == redact_personalisation
    )


def test_create_template_creates_redact_entry(sample_service):
    assert TemplateRedacted.query.count() == 0

    template = create_template(sample_service)

    redacted = TemplateRedacted.query.one()
    assert redacted.template_id == template.id
    assert redacted.redact_personalisation is False
    assert redacted.updated_by_id == sample_service.created_by_id


def test_create_template_with_reply_to(sample_service, sample_user):
    letter_contact = create_letter_contact(sample_service, "Edinburgh, ED1 1AA")

    data = {
        "name": "Sample Template",
        "template_type": "letter",
        "content": "Template content",
        "service": sample_service,
        "created_by": sample_user,
        "reply_to": letter_contact.id,
        "postage": "second",
    }
    template = Template(**data)
    dao_create_template(template)

    assert dao_get_all_templates_for_service(sample_service.id)[0].reply_to == letter_contact.id


def test_update_template(sample_service, sample_user):
    data = {
        "name": "Sample Template",
        "template_type": "sms",
        "content": "Template content",
        "service": sample_service,
        "created_by": sample_user,
    }
    template = Template(**data)
    dao_create_template(template)
    created = dao_get_all_templates_for_service(sample_service.id)[0]
    assert created.name == "Sample Template"

    created.name = "new name"
    dao_update_template(created)
    assert dao_get_all_templates_for_service(sample_service.id)[0].name == "new name"


def test_dao_update_template_reply_to_none_to_some(sample_service, sample_user):
    letter_contact = create_letter_contact(sample_service, "Edinburgh, ED1 1AA")

    data = {
        "name": "Sample Template",
        "template_type": "letter",
        "content": "Template content",
        "service": sample_service,
        "created_by": sample_user,
        "postage": "second",
    }
    template = Template(**data)
    dao_create_template(template)
    created = Template.query.get(template.id)
    assert created.reply_to is None
    assert created.service_letter_contact_id is None

    dao_update_template_reply_to(template_id=template.id, reply_to=letter_contact.id)

    updated = Template.query.get(template.id)
    assert updated.reply_to == letter_contact.id
    assert updated.version == 2
    assert updated.updated_at

    template_history = TemplateHistory.query.filter_by(id=created.id, version=2).one()
    assert template_history.service_letter_contact_id == letter_contact.id
    assert template_history.updated_at == updated.updated_at


def test_dao_update_template_reply_to_some_to_some(sample_service, sample_user):
    letter_contact = create_letter_contact(sample_service, "Edinburgh, ED1 1AA")
    letter_contact_2 = create_letter_contact(sample_service, "London, N1 1DE")

    data = {
        "name": "Sample Template",
        "template_type": "letter",
        "content": "Template content",
        "service": sample_service,
        "created_by": sample_user,
        "service_letter_contact_id": letter_contact.id,
        "postage": "second",
    }
    template = Template(**data)
    dao_create_template(template)
    created = Template.query.get(template.id)
    dao_update_template_reply_to(template_id=created.id, reply_to=letter_contact_2.id)
    updated = Template.query.get(template.id)
    assert updated.reply_to == letter_contact_2.id
    assert updated.version == 2
    assert updated.updated_at

    updated_history = TemplateHistory.query.filter_by(id=created.id, version=2).one()
    assert updated_history.service_letter_contact_id == letter_contact_2.id
    assert updated_history.updated_at == updated_history.updated_at


def test_dao_update_template_reply_to_some_to_none(sample_service, sample_user):
    letter_contact = create_letter_contact(sample_service, "Edinburgh, ED1 1AA")
    data = {
        "name": "Sample Template",
        "template_type": "letter",
        "content": "Template content",
        "service": sample_service,
        "created_by": sample_user,
        "service_letter_contact_id": letter_contact.id,
        "postage": "second",
    }
    template = Template(**data)
    dao_create_template(template)
    created = Template.query.get(template.id)
    dao_update_template_reply_to(template_id=created.id, reply_to=None)
    updated = Template.query.get(template.id)
    assert updated.reply_to is None
    assert updated.version == 2
    assert updated.updated_at

    history = TemplateHistory.query.filter_by(id=created.id, version=2).one()
    assert history.service_letter_contact_id is None
    assert history.updated_at == updated.updated_at


def test_redact_template(sample_template):
    redacted = TemplateRedacted.query.one()
    assert redacted.template_id == sample_template.id
    assert redacted.redact_personalisation is False

    time = datetime.now()
    with freeze_time(time):
        dao_redact_template(sample_template, sample_template.created_by_id)

    assert redacted.redact_personalisation is True
    assert redacted.updated_at == time
    assert redacted.updated_by_id == sample_template.created_by_id


def test_get_all_templates_for_service(service_factory):
    service_1 = service_factory.get("service 1", email_from="service.1")
    service_2 = service_factory.get("service 2", email_from="service.2")

    assert Template.query.count() == 2
    assert len(dao_get_all_templates_for_service(service_1.id)) == 1
    assert len(dao_get_all_templates_for_service(service_2.id)) == 1

    create_template(
        service=service_1,
        template_name="Sample Template 1",
        template_type="sms",
        content="Template content",
    )
    create_template(
        service=service_1,
        template_name="Sample Template 2",
        template_type="sms",
        content="Template content",
    )
    create_template(
        service=service_2,
        template_name="Sample Template 3",
        template_type="sms",
        content="Template content",
    )

    assert Template.query.count() == 5
    assert len(dao_get_all_templates_for_service(service_1.id)) == 3
    assert len(dao_get_all_templates_for_service(service_2.id)) == 2


def test_get_all_templates_for_service_eager_loads_redaction_for_serialization(sample_service):
    service_id = sample_service.id

    for i in range(5):
        create_template(
            service=sample_service,
            template_name=f"Sample Template {i}",
            template_type="sms",
            content=f"Template content {i}",
        )

    db.session.remove()

    matching_statements = []

    # Make sure that individual lazy queries are not called after serializing the templates.
    def before_cursor_execute(_conn, _cursor, statement, _parameters, _context, _executemany):
        normalized_statement = " ".join(statement.split())
        if "FROM template_redacted" in normalized_statement and "WHERE template_redacted.template_id =" in normalized_statement:
            matching_statements.append(normalized_statement)

    writer_engine = db.get_engine(bind="writer")
    event.listen(writer_engine, "before_cursor_execute", before_cursor_execute)
    try:
        templates = dao_get_all_templates_for_service(service_id)
        # Trigger serialization and potential lazy loading if there are any remaining
        reduced_template_schema.dump(templates, many=True)
    finally:
        event.remove(writer_engine, "before_cursor_execute", before_cursor_execute)

    assert matching_statements == []


def test_get_all_templates_for_service_is_alphabetised(sample_service):
    create_template(
        template_name="Sample Template 1",
        template_type="sms",
        content="Template content",
        service=sample_service,
    )
    template_2 = create_template(
        template_name="Sample Template 2",
        template_type="sms",
        content="Template content",
        service=sample_service,
    )
    create_template(
        template_name="Sample Template 3",
        template_type="sms",
        content="Template content",
        service=sample_service,
    )

    assert Template.query.count() == 3
    assert dao_get_all_templates_for_service(sample_service.id)[0].name == "Sample Template 1"
    assert dao_get_all_templates_for_service(sample_service.id)[1].name == "Sample Template 2"
    assert dao_get_all_templates_for_service(sample_service.id)[2].name == "Sample Template 3"

    template_2.name = "AAAAA Sample Template 2"
    dao_update_template(template_2)
    assert dao_get_all_templates_for_service(sample_service.id)[0].name == "AAAAA Sample Template 2"
    assert dao_get_all_templates_for_service(sample_service.id)[1].name == "Sample Template 1"


def test_get_all_returns_empty_list_if_no_templates(sample_service):
    assert Template.query.count() == 0
    assert len(dao_get_all_templates_for_service(sample_service.id)) == 0


def test_get_all_templates_ignores_archived_templates(sample_service):
    normal_template = create_template(template_name="Normal Template", service=sample_service, archived=False)
    archived_template = create_template(template_name="Archived Template", service=sample_service)
    # sample_template fixture uses dao, which forces archived = False at creation.
    archived_template.archived = True
    dao_update_template(archived_template)

    templates = dao_get_all_templates_for_service(sample_service.id)

    assert len(templates) == 1
    assert templates[0] == normal_template


def test_get_all_templates_ignores_hidden_templates(sample_service):
    normal_template = create_template(template_name="Normal Template", service=sample_service, archived=False)

    create_template(template_name="Hidden Template", hidden=True, service=sample_service)

    templates = dao_get_all_templates_for_service(sample_service.id)

    assert len(templates) == 1
    assert templates[0] == normal_template


def test_get_template_id_from_redis_when_cached(sample_service, mocker):
    sample_template = create_template(template_name="Test Template", service=sample_service)

    json_data = {"data": template_schema.dump(sample_template)}
    mocked_redis_get = mocker.patch.object(
        redis_store,
        "get",
        return_value=bytes(json.dumps(json_data, default=lambda o: o.hex if isinstance(o, UUID) else None), encoding="utf-8"),
    )

    template = dao_get_template_by_id(sample_template.id, use_cache=True)

    assert mocked_redis_get.called
    assert str(sample_template.id) == template.id


def test_get_template_id_with_specific_version_from_redis(sample_service, mocker, notify_db_session):
    sample_template = create_template(template_name="Test Template", service=sample_service)
    json_data = {"data": template_schema.dump(sample_template)}
    mocked_redis_get = mocker.patch.object(
        redis_store,
        "get",
        return_value=bytes(json.dumps(json_data, default=lambda o: o.hex if isinstance(o, UUID) else None), encoding="utf-8"),
    )

    template = dao_get_template_by_id(sample_template.id, version=1, use_cache=True)

    assert mocked_redis_get.called
    assert str(sample_template.id) == template.id
    assert isinstance(template, TemplateHistory)


@pytest.mark.parametrize("version, expected_model", [(None, Template), (1, TemplateHistory)])
def test_get_template_by_id_ignores_unknown_fields_in_cached_data(sample_service, mocker, version, expected_model):
    sample_template = create_template(template_name="Test Template", service=sample_service)
    data = template_schema.dump(sample_template)
    data["field_from_another_release"] = "some value"
    mocker.patch.object(redis_store, "get", return_value=json.dumps({"data": data}, default=str).encode("utf-8"))

    template = dao_get_template_by_id(sample_template.id, version=version, use_cache=True)

    assert isinstance(template, expected_model)
    assert template.id == str(sample_template.id)
    assert template.name == "Test Template"
    assert not hasattr(template, "field_from_another_release")


def test_get_template_by_id_and_service(sample_service):
    sample_template = create_template(template_name="Test Template", service=sample_service)
    template = dao_get_template_by_id_and_service_id(template_id=sample_template.id, service_id=sample_service.id)
    assert template.id == sample_template.id
    assert template.name == "Test Template"
    assert template.version == sample_template.version
    assert not template.redact_personalisation


def test_get_template_by_id_and_service_returns_none_for_hidden_templates(
    sample_service,
):
    sample_template = create_template(template_name="Test Template", hidden=True, service=sample_service)

    with pytest.raises(NoResultFound):
        dao_get_template_by_id_and_service_id(template_id=sample_template.id, service_id=sample_service.id)


def test_get_template_version_returns_none_for_hidden_templates(sample_service):
    sample_template = create_template(template_name="Test Template", hidden=True, service=sample_service)

    with pytest.raises(NoResultFound):
        dao_get_template_by_id_and_service_id(sample_template.id, sample_service.id, "1")


def test_get_template_by_id_and_service_returns_none_if_no_template(sample_service, fake_uuid):
    with pytest.raises(NoResultFound) as e:
        dao_get_template_by_id_and_service_id(template_id=fake_uuid, service_id=sample_service.id)
    assert "No row was found when one was required" in str(e.value)


def test_create_template_creates_a_history_record_with_current_data(sample_service, sample_user):
    assert Template.query.count() == 0
    assert TemplateHistory.query.count() == 0
    data = {
        "name": "Sample Template",
        "template_type": "email",
        "subject": "subject",
        "content": "Template content",
        "service": sample_service,
        "created_by": sample_user,
    }
    template = Template(**data)
    dao_create_template(template)

    assert Template.query.count() == 1

    template_from_db = Template.query.first()
    template_history = TemplateHistory.query.first()

    assert template_from_db.id == template_history.id
    assert template_from_db.name == template_history.name
    assert template_from_db.version == 1
    assert template_from_db.version == template_history.version
    assert sample_user.id == template_history.created_by_id
    assert template_from_db.created_by.id == template_history.created_by_id


def test_update_template_creates_a_history_record_with_current_data(sample_service, sample_user, sample_template_category):
    assert Template.query.count() == 0
    assert TemplateHistory.query.count() == 0
    data = {
        "name": "Sample Template",
        "template_type": "email",
        "subject": "subject",
        "content": "Template content",
        "service": sample_service,
        "created_by": sample_user,
    }
    template = Template(**data)
    dao_create_template(template)

    created = dao_get_all_templates_for_service(sample_service.id)[0]
    assert created.name == "Sample Template"
    assert Template.query.count() == 1
    assert Template.query.first().version == 1
    assert TemplateHistory.query.count() == 1

    created.name = "new name"
    dao_update_template(created)

    assert Template.query.count() == 1
    assert TemplateHistory.query.count() == 2

    template_from_db = Template.query.first()

    assert template_from_db.version == 2

    assert TemplateHistory.query.filter_by(name="Sample Template").one().version == 1
    assert TemplateHistory.query.filter_by(name="new name").one().version == 2

    created.template_category_id = sample_template_category.id
    dao_update_template(created)

    history = TemplateHistory.query.filter_by(id=created.id, version=3).one()
    assert history.template_category_id == sample_template_category.id


def test_get_template_history_version(sample_user, sample_service, sample_template):
    old_content = sample_template.content
    sample_template.content = "New content"
    dao_update_template(sample_template)
    old_template = dao_get_template_by_id_and_service_id(sample_template.id, sample_service.id, "1")
    assert old_template.content == old_content


def test_can_get_template_then_redacted_returns_right_values(sample_template):
    template = dao_get_template_by_id_and_service_id(template_id=sample_template.id, service_id=sample_template.service_id)
    assert not template.redact_personalisation
    dao_redact_template(template=template, user_id=sample_template.created_by_id)
    assert template.redact_personalisation


def test_get_template_versions(sample_template):
    original_content = sample_template.content
    sample_template.content = "new version"
    dao_update_template(sample_template)
    versions = dao_get_template_versions(service_id=sample_template.service_id, template_id=sample_template.id)
    assert len(versions) == 2
    versions = sorted(versions, key=lambda x: x.version)
    assert versions[0].content == original_content
    assert versions[1].content == "new version"

    assert versions[0].created_at == versions[1].created_at

    assert versions[0].updated_at is None
    assert versions[1].updated_at is not None

    from app.schemas import template_history_schema

    v = template_history_schema.dump(versions, many=True)
    assert len(v) == 2
    assert {template_history["version"] for template_history in v} == {1, 2}


def test_get_template_versions_is_empty_for_hidden_templates(sample_service):
    sample_template = create_template(template_name="Test Template", hidden=True, service=sample_service)
    versions = dao_get_template_versions(service_id=sample_template.service_id, template_id=sample_template.id)
    assert len(versions) == 0


@pytest.mark.parametrize("template_type,postage", [("letter", "third"), ("sms", "second")])
def test_template_postage_constraint_on_create(sample_service, sample_user, template_type, postage):
    data = {
        "name": "Sample Template",
        "template_type": template_type,
        "content": "Template content",
        "service": sample_service,
        "created_by": sample_user,
        "postage": postage,
    }
    template = Template(**data)
    with pytest.raises(expected_exception=SQLAlchemyError):
        dao_create_template(template)


def test_template_postage_constraint_on_update(sample_service, sample_user):
    data = {
        "name": "Sample Template",
        "template_type": "letter",
        "content": "Template content",
        "service": sample_service,
        "created_by": sample_user,
        "postage": "second",
    }
    template = Template(**data)
    dao_create_template(template)
    created = dao_get_all_templates_for_service(sample_service.id)[0]
    assert created.name == "Sample Template"

    created.postage = "third"
    with pytest.raises(expected_exception=SQLAlchemyError):
        dao_update_template(created)


def test_dao_update_template_category(sample_template, sample_template_category):
    dao_update_template_category(sample_template.id, sample_template_category.id)

    updated_template = Template.query.get(sample_template.id)
    assert updated_template.template_category_id == sample_template_category.id
    assert updated_template.updated_at is not None
    assert updated_template.version == 2

    history = TemplateHistory.query.filter_by(id=sample_template.id, version=updated_template.version).one()
    assert history.template_category_id == sample_template_category.id
    assert history.updated_at == updated_template.updated_at


class TestProcessType:
    def test_process_type_set_correctly(self, sample_service, sample_user, sample_template_category):
        data = {
            "name": "Sample Template",
            "template_type": "sms",
            "content": "Template content",
            "service": sample_service,
            "created_by": sample_user,
        }
        # We are not setting the template process_type, hence process_type defaults to "normal", but the value in the DB is empty
        template = Template(**data)

        template.process_type = "priority"
        dao_update_template(template)
        assert template.process_type == "priority"
        assert template.process_type_column == "priority"

        template.process_type = "bulk"
        dao_update_template(template)
        assert template.process_type == "bulk"
        assert template.process_type_column == "bulk"

        template.process_type = None
        template.template_category_id = sample_template_category.id
        dao_update_template(template)
        assert template.template_category_id == sample_template_category.id
        assert template.process_type == sample_template_category.email_process_type
        assert template.process_type_column is None


class TestTemplateHistoryManualUpdatePaths:
    def test_reply_to_update_preserves_template_category_id_in_history(
        self,
        sample_service,
        sample_user,
        sample_template_category,
    ):
        letter_contact = create_letter_contact(sample_service, "Edinburgh, ED1 1AA")
        template = Template(
            **{
                "name": "Sample Template",
                "template_type": "letter",
                "content": "Template content",
                "service": sample_service,
                "created_by": sample_user,
                "postage": "second",
                "template_category_id": sample_template_category.id,
            }
        )
        dao_create_template(template)

        dao_update_template_reply_to(template_id=template.id, reply_to=letter_contact.id)

        updated = Template.query.get(template.id)
        history = TemplateHistory.query.filter_by(id=template.id, version=updated.version).one()
        assert history.template_category_id == sample_template_category.id

    def test_reply_to_update_preserves_template_flags_in_history(
        self,
        sample_service,
        sample_user,
        sample_template_category,
    ):
        letter_contact = create_letter_contact(sample_service, "Edinburgh, ED1 1AA")
        template = Template(
            **{
                "name": "Sample Template",
                "template_type": "letter",
                "content": "Template content",
                "service": sample_service,
                "created_by": sample_user,
                "postage": "second",
                "template_category_id": sample_template_category.id,
                "hidden": True,
                "text_direction_rtl": True,
                "use_custom_unsubscribe_url": True,
            }
        )
        dao_create_template(template)

        dao_update_template_reply_to(template_id=template.id, reply_to=letter_contact.id)

        updated = Template.query.get(template.id)
        history = TemplateHistory.query.filter_by(id=template.id, version=updated.version).one()
        assert history.hidden is True
        assert history.text_direction_rtl is True
        assert history.use_custom_unsubscribe_url is True

    def test_process_type_update_increments_version_and_creates_matching_history(
        self,
        sample_service,
        sample_template_category,
    ):
        template = create_template(
            service=sample_service,
            template_type="sms",
            template_category=sample_template_category,
            process_type="normal",
        )

        original_version = template.version
        dao_update_template_process_type(template.id, "priority")

        updated = Template.query.get(template.id)
        assert updated.version == original_version + 1
        assert updated.updated_at is not None
        assert updated.process_type_column == "priority"

        history = TemplateHistory.query.filter_by(id=template.id, version=updated.version).one()
        assert history.process_type_column == "priority"
        assert history.process_type == "priority"
        assert history.template_category_id == sample_template_category.id
        assert history.updated_at == updated.updated_at

    def test_process_type_update_preserves_template_flags_in_history(
        self,
        sample_service,
        sample_template_category,
    ):
        template = create_template(
            service=sample_service,
            template_type="sms",
            template_category=sample_template_category,
            process_type="normal",
            text_direction_rtl=True,
        )
        template.hidden = True
        template.use_custom_unsubscribe_url = True
        dao_update_template(template)

        dao_update_template_process_type(template.id, "priority")

        updated = Template.query.get(template.id)
        history = TemplateHistory.query.filter_by(id=template.id, version=updated.version).one()
        assert history.hidden is True
        assert history.text_direction_rtl is True
        assert history.use_custom_unsubscribe_url is True

    def test_process_type_update_to_none_stores_null_override_and_keeps_category(
        self,
        sample_service,
        sample_template_category,
    ):
        template = create_template(
            service=sample_service,
            template_type="sms",
            template_category=sample_template_category,
            process_type="bulk",
        )

        dao_update_template_process_type(template.id, None)

        updated = Template.query.get(template.id)
        assert updated.version == 2
        assert updated.updated_at is not None
        assert updated.process_type_column is None
        assert updated.process_type == sample_template_category.sms_process_type

        history = TemplateHistory.query.filter_by(id=template.id, version=updated.version).one()
        assert history.process_type_column is None
        assert history.process_type == sample_template_category.sms_process_type
        assert history.template_category_id == sample_template_category.id
        assert history.updated_at == updated.updated_at

    def test_category_update_preserves_template_flags_in_history(
        self,
        sample_service,
        sample_template_category,
        sample_template_category_bulk,
    ):
        template = create_template(
            service=sample_service,
            template_type="email",
            template_category=sample_template_category,
            process_type=None,
            text_direction_rtl=True,
        )
        template.hidden = True
        template.use_custom_unsubscribe_url = True
        dao_update_template(template)

        dao_update_template_category(template.id, sample_template_category_bulk.id)

        updated = Template.query.get(template.id)
        history = TemplateHistory.query.filter_by(id=template.id, version=updated.version).one()
        assert history.hidden is True
        assert history.text_direction_rtl is True
        assert history.use_custom_unsubscribe_url is True


class TestTemplateHistoryRegressionCoverage:
    def test_update_template_category_id_wins_over_loaded_stale_relationship(
        self,
        sample_service,
        sample_template_category,
        sample_template_category_bulk,
    ):
        create_template(
            service=sample_service,
            template_type="email",
            template_category=sample_template_category,
            process_type=None,
        )

        # dao_get_all_templates_for_service eager-loads template_category, which reproduces
        # the stale-relationship scenario if only template_category_id is changed.
        loaded_template = dao_get_all_templates_for_service(sample_service.id)[0]
        assert loaded_template.template_category_id == sample_template_category.id
        assert loaded_template.template_category.id == sample_template_category.id

        loaded_template.template_category_id = sample_template_category_bulk.id
        dao_update_template(loaded_template)

        history = TemplateHistory.query.filter_by(id=loaded_template.id, version=2).one()
        assert history.template_category_id == sample_template_category_bulk.id

    def test_create_template_history_records_category_id_when_set_via_relationship(
        self,
        sample_service,
        sample_user,
        sample_template_category,
    ):
        template = Template(
            **{
                "name": "Sample Template",
                "template_type": "email",
                "subject": "subject",
                "content": "Template content",
                "service": sample_service,
                "created_by": sample_user,
                "template_category": sample_template_category,
            }
        )

        dao_create_template(template)

        history = TemplateHistory.query.filter_by(id=template.id, version=1).one()
        assert history.template_category_id == sample_template_category.id
