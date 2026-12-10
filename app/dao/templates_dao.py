import json
import uuid
from datetime import datetime
from typing import Union

from flask import current_app
from notifications_utils.clients.redis import template_version_cache_key
from redis.exceptions import RedisError
from sqlalchemy import asc, desc, update
from sqlalchemy.orm import attributes, joinedload

from app import db, redis_store
from app.annotations import log_execution_time
from app.cache.cache_dml import cache_invalidating_dml
from app.caching import cache_on_arguments
from app.dao.dao_utils import VersionOptions, transactional, version_class
from app.dao.users_dao import get_user_by_id
from app.models import (
    LETTER_TYPE,
    SECOND_CLASS,
    Template,
    TemplateCategory,
    TemplateHistory,
    TemplateRedacted,
)
from app.schemas import template_history_schema, template_schema


def _create_template_history_row(template):
    return TemplateHistory(
        **{
            "id": template.id,
            "name": template.name,
            "template_type": template.template_type,
            "created_at": template.created_at,
            "updated_at": template.updated_at,
            "content": template.content,
            "service_id": template.service_id,
            "subject": template.subject,
            "postage": template.postage,
            "created_by_id": template.created_by_id,
            "version": template.version,
            "archived": template.archived,
            # Keep history aligned with the DB column: only explicit overrides are stored here.
            "process_type": template.process_type_column,
            "template_category_id": template.template_category_id,
            "service_letter_contact_id": template.service_letter_contact_id,
            "hidden": template.hidden,
            "text_direction_rtl": template.text_direction_rtl,
            "use_custom_unsubscribe_url": template.use_custom_unsubscribe_url,
            "header_type": template.header_type,
            "header_email_branding_id": template.header_email_branding_id,
            "footer_type": template.footer_type,
        }
    )


def _sync_template_category_state(template):
    state_dict = attributes.instance_state(template).dict
    category_relationship_loaded = "template_category" in state_dict
    loaded_category = state_dict.get("template_category") if category_relationship_loaded else None

    category_id_loaded = "template_category_id" in state_dict
    loaded_category_id = state_dict.get("template_category_id") if category_id_loaded else None

    if category_id_loaded:
        if loaded_category_id is None:
            if category_relationship_loaded and loaded_category is not None:
                template.template_category_id = loaded_category.id
            return

        if category_relationship_loaded and (loaded_category is None or loaded_category.id != loaded_category_id):
            with db.session.no_autoflush:
                category = TemplateCategory.query.get(loaded_category_id)
            if category is not None:
                template.template_category = category
        return

    if category_relationship_loaded and loaded_category is not None:
        template.template_category_id = loaded_category.id


@transactional
@version_class(VersionOptions(Template, history_class=TemplateHistory))
def dao_create_template(template, redact_personalisation=False, folder=None):
    # must be set now so version history model can use same id
    template.id = uuid.uuid4()

    # Set folder AFTER id is assigned. Setting it before (e.g. in from_json) causes
    # the folder backref to add the template to the session prematurely; any subsequent
    # lazy-load query then triggers autoflush, persisting the template before this
    # function can assign the id — leading to a PK-changing UPDATE that violates FKs.
    if folder:
        template.folder = folder

    _sync_template_category_state(template)

    redacted_dict = {
        "template": template,
        "redact_personalisation": redact_personalisation,
    }
    if template.created_by:
        redacted_dict.update({"updated_by": template.created_by})
    else:
        redacted_dict.update({"updated_by_id": template.created_by_id})

    template.template_redacted = TemplateRedacted(**redacted_dict)

    db.session.add(template)


@transactional
@version_class(VersionOptions(Template, history_class=TemplateHistory))
def dao_update_template(template):
    _sync_template_category_state(template)
    db.session.add(template)


@log_execution_time
@transactional
def dao_update_template_reply_to(template_id, reply_to):
    statement = (
        update(Template)
        .where(Template.id == template_id)
        .values(
            {
                "service_letter_contact_id": reply_to,
                "updated_at": datetime.utcnow(),
                "version": Template.version + 1,
            }
        )
    )
    db.session.execute(cache_invalidating_dml(statement, id=template_id))
    template = Template.query.filter_by(id=template_id).one()

    db.session.add(_create_template_history_row(template))
    return template


@log_execution_time
@transactional
def dao_update_template_process_type(template_id, process_type):
    statement = (
        update(Template)
        .where(Template.id == template_id)
        .values(
            {
                Template.process_type_column: process_type,
                Template.updated_at: datetime.utcnow(),
                Template.version: Template.version + 1,
            }
        )
    )
    db.session.execute(cache_invalidating_dml(statement, id=template_id))
    template = Template.query.filter_by(id=template_id).one()

    db.session.add(_create_template_history_row(template))
    return template


@log_execution_time
@transactional
def dao_update_template_category(template_id, category_id):
    statement = (
        update(Template)
        .where(Template.id == template_id)
        .values(
            {
                "template_category_id": category_id,
                "updated_at": datetime.utcnow(),
                "version": Template.version + 1,
            }
        )
    )
    db.session.execute(cache_invalidating_dml(statement, id=template_id))

    template = Template.query.filter_by(id=template_id).one()

    db.session.add(_create_template_history_row(template))
    return template


@cache_on_arguments(namespace="template", group_by="template_id")
def dao_get_template_by_id_cached(template_id, service_id) -> dict:
    """Return a JSON-safe cached representation of a service's template."""
    template = dao_get_template_by_id_and_service_id(template_id=template_id, service_id=service_id)
    return template_schema.dump(template)


@transactional
def dao_redact_template(template, user_id):
    template.template_redacted.redact_personalisation = True
    template.template_redacted.updated_at = datetime.utcnow()
    template.template_redacted.updated_by_id = user_id
    db.session.add(template.template_redacted)


@log_execution_time
def dao_get_template_by_id_and_service_id(template_id, service_id, version=None, *, use_dogpile=False):
    """Return an ORM template, or dictionary data when use_dogpile is requested.

    Only current templates use the existing cache. Explicit historical versions
    stay database-backed and are serialized when dictionary data is requested.
    """
    if use_dogpile and version is None and current_app.config.get("FF_USE_DOGPILE_CACHING", False) is True:
        try:
            return dao_get_template_by_id_cached(template_id, service_id)
        except RedisError:
            current_app.logger.warning("Template cache unavailable; falling back to database")
    if version is not None:
        template = TemplateHistory.query.filter_by(id=template_id, hidden=False, service_id=service_id, version=version).one()
        return template_history_schema.dump(template) if use_dogpile else template
    else:
        template = db.on_reader().query(Template).filter_by(id=template_id, hidden=False, service_id=service_id).one()
    return template_schema.dump(template) if use_dogpile else template


def dao_get_template_by_id(
    template_id, version=None, use_cache=False, *, load_email_branding=False
) -> Union[Template, TemplateHistory]:
    """Optionally load branding in the template query; cached transient models cannot load relationships."""
    if use_cache and not load_email_branding:
        # When loading a SQLAlchemy object from cache it is in the transient state.
        # We do not add it to the session. This would defeat the purpose of using the cache.
        # The reasoning being that if the object is added to the session it would be queried
        # to retrieve the latest data for that row. Since we do not want to add the object
        # to the session it means some fields such as reply_to_text would be missing
        # so we also return the cached data.
        template_cache = redis_store.get(template_version_cache_key(template_id, version))
        if template_cache:
            template_cache_decoded = json.loads(template_cache.decode("utf-8"))["data"]
            if version:
                return TemplateHistory.from_json(template_cache_decoded)
            else:
                return Template.from_json(template_cache_decoded)
    if version is not None:
        query = TemplateHistory.query.filter_by(id=template_id, version=version)
        model = TemplateHistory
    else:
        query = Template.query.filter_by(id=template_id)
        model = Template
    if load_email_branding:
        query = query.options(joinedload(model.header_email_branding))
    return query.one()


def dao_get_all_templates_for_service(service_id, template_type=None):
    # Eager load fields required for serialization; otherwise lazy loading these will trigger thousands of individual queries.
    query = Template.query.options(
        joinedload(Template.template_redacted),
        joinedload(Template.template_category),
        joinedload(Template.created_by),
        joinedload(Template.service_letter_contact),
    )

    if template_type is not None:
        return (
            query.filter_by(
                service_id=service_id,
                template_type=template_type,
                hidden=False,
                archived=False,
            )
            .order_by(
                asc(Template.name),
                asc(Template.template_type),
            )
            .all()
        )

    return (
        query.filter_by(service_id=service_id, hidden=False, archived=False)
        .order_by(
            asc(Template.name),
            asc(Template.template_type),
        )
        .all()
    )


def dao_get_template_versions(service_id, template_id):
    return (
        TemplateHistory.query.filter_by(
            service_id=service_id,
            id=template_id,
            hidden=False,
        )
        .order_by(desc(TemplateHistory.version))
        .all()
    )


def get_precompiled_letter_template(service_id):
    template = Template.query.filter_by(service_id=service_id, template_type=LETTER_TYPE, hidden=True).first()
    if template is not None:
        return template

    template = Template(
        name="Pre-compiled PDF",
        created_by=get_user_by_id(current_app.config["NOTIFY_USER_ID"]),
        service_id=service_id,
        template_type=LETTER_TYPE,
        hidden=True,
        subject="Pre-compiled PDF",
        content="",
        postage=SECOND_CLASS,
    )

    dao_create_template(template)

    return template
