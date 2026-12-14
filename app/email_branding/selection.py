"""Resolve and validate service and template email-branding selections.

Nullable template fields preserve legacy rendering until rows are backfilled.
The delivery feature flag lives in the send path; selection defaults and
validation here are used regardless of whether new rendering is enabled.
"""

from uuid import UUID

from sqlalchemy.orm.exc import NoResultFound

from app.dao.email_branding_dao import dao_get_email_branding_by_id
from app.exceptions import InvalidRequest
from app.models import (
    BRANDING_NO_BRANDING,
    EMAIL_FOOTER_TYPES,
    EMAIL_TYPE,
    SERVICE_HEADER_TYPES,
    TEMPLATE_HEADER_TYPES,
    Service,
)

TEMPLATE_BRANDING_FIELDS = ("header_type", "header_email_branding_id", "footer_type")
SERVICE_BRANDING_FIELDS = ("default_header_type", "default_header_email_branding_id")


def get_legacy_service_header(service: Service) -> tuple[str, UUID | None]:
    """Translate the legacy service branding fields to the new header shape."""
    if service.email_branding is not None:
        return "custom", service.email_branding.id
    return ("gc_fr" if service.default_branding_is_french else "gc_en"), None


def get_service_default_header(service: Service) -> tuple[str, UUID | None]:
    """Prefer the new service default, falling back while old rows are unbackfilled."""
    if service.default_header_type is not None:
        return service.default_header_type, service.default_header_email_branding_id
    return get_legacy_service_header(service)


def _service_default_is_no_branding(header_type: str, branding_id: UUID | None) -> bool:
    if header_type != "custom" or branding_id is None:
        return False
    try:
        branding = dao_get_email_branding_by_id(branding_id)
    except NoResultFound:
        return False
    return branding.brand_type == BRANDING_NO_BRANDING and branding.name != "canada.ca-fr"


def _invalid(field, message):
    raise InvalidRequest({field: [message]}, status_code=400)


def _validate_header(header_type, branding_id, service, *, service_default=False, unchanged=False):
    type_field, id_field = SERVICE_BRANDING_FIELDS if service_default else TEMPLATE_BRANDING_FIELDS[:2]
    allowed = SERVICE_HEADER_TYPES if service_default else TEMPLATE_HEADER_TYPES
    if header_type not in allowed:
        _invalid(type_field, "Invalid header type")
    if header_type != "custom":
        if branding_id is not None:
            _invalid(id_field, "Branding ID is only allowed for a custom header")
        return
    if branding_id is None:
        _invalid(id_field, "Branding ID is required for a custom header")
    try:
        branding_id = UUID(str(branding_id))
    except (ValueError, TypeError, AttributeError):
        _invalid(id_field, "Invalid branding ID")
    # An existing assignment may use a legacy logo no longer offered in the picker, so
    # editors can change other fields without reselecting it.
    if not unchanged:
        _validate_branding_available(branding_id, service, id_field)


def _validate_branding_available(branding_id, service, id_field):
    try:
        branding = dao_get_email_branding_by_id(branding_id)
    except NoResultFound:
        _invalid(id_field, "Branding not found")
    # Retain assigned legacy logos even when they are outside the organisation's pool.
    assigned = get_service_default_header(service)[1]
    in_organisation = service.organisation_id is not None and branding.organisation_id == service.organisation_id
    if branding_id != assigned and not in_organisation:
        _invalid(id_field, "Branding is not available to this service")


def prepare_template_branding(data, service, template=None):
    """Apply create defaults or validate changed branding fields in an API payload.

    On update, merge omitted branding fields from the stored template so older clients
    and unrelated edits don't clear existing selections.
    """
    supplied = {key: data[key] for key in TEMPLATE_BRANDING_FIELDS if key in data}
    template_type = template.template_type if template is not None else data["template_type"]
    if template_type != EMAIL_TYPE:
        if any(value is not None for value in supplied.values()):
            _invalid("header_type", "Header and footer selections are only allowed for email templates")
        return

    if template is None:
        header_type, branding_id = get_service_default_header(service)
        no_branding_default = ("header_type" not in data or "footer_type" not in data) and _service_default_is_no_branding(
            header_type, branding_id
        )
        if "header_type" not in data:
            data["header_type"] = "none" if no_branding_default else header_type
            data.setdefault("header_email_branding_id", None if no_branding_default else branding_id)
        data.setdefault("footer_type", "none" if no_branding_default else "wordmark")
        selections = {key: data.get(key) for key in TEMPLATE_BRANDING_FIELDS}
        unchanged = False
    else:
        selections = {key: getattr(template, key) for key in TEMPLATE_BRANDING_FIELDS}
        selections.update(supplied)
        if "header_type" in supplied and supplied["header_type"] != "custom" and "header_email_branding_id" not in supplied:
            data["header_email_branding_id"] = selections["header_email_branding_id"] = None
        unchanged = all(str(selections[key]) == str(getattr(template, key)) for key in TEMPLATE_BRANDING_FIELDS[:2])

    if not unchanged:
        _validate_header(selections["header_type"], selections["header_email_branding_id"], service)
    if selections["footer_type"] not in EMAIL_FOOTER_TYPES:
        if template is None or selections["footer_type"] != template.footer_type:
            _invalid("footer_type", "Invalid footer type")


def prepare_service_branding(data, service):
    """Normalize branding fields in a service API payload during the Admin rollout.

    Existing Admin versions submit ``email_branding`` and
    ``default_branding_is_french``. New versions submit
    ``default_header_type`` and ``default_header_email_branding_id``. Accept either
    shape; when the new shape is submitted, also populate the old fields so the
    currently deployed Admin and legacy delivery path continue to see the same default.
    Legacy branding IDs must exist, but retain the Admin's unrestricted assignment
    behaviour rather than applying the new organisation-pool restriction.

    The dual-write and legacy-payload branch are temporary: remove them after Admin
    uses only the new fields and the old service columns are retired. The selection
    and validation helpers remain useful after the rendering feature flag is removed.
    """
    if any(key in data for key in SERVICE_BRANDING_FIELDS):
        header_type = data.get("default_header_type", service.default_header_type)
        branding_id = data.get("default_header_email_branding_id", service.default_header_email_branding_id)
        if header_type != "custom" and "default_header_email_branding_id" not in data:
            branding_id = None
        unchanged = header_type == service.default_header_type and str(branding_id) == str(
            service.default_header_email_branding_id
        )
        _validate_header(header_type, branding_id, service, service_default=True, unchanged=unchanged)
        data["default_header_type"] = header_type
        data["default_header_email_branding_id"] = branding_id
        data["email_branding"] = branding_id
        data["default_branding_is_french"] = header_type == "gc_fr"
    elif "email_branding" in data or "default_branding_is_french" in data:
        # Convert a request from an older Admin version into the new persisted fields.
        branding_id = data.get("email_branding", service.email_branding.id if service.email_branding else None)
        french = data.get("default_branding_is_french", service.default_branding_is_french)
        if branding_id:
            try:
                dao_get_email_branding_by_id(UUID(str(branding_id)))
            except (ValueError, TypeError, AttributeError):
                _invalid("email_branding", "Invalid branding ID")
            except NoResultFound:
                _invalid("email_branding", "Branding not found")
        data["default_header_type"] = "custom" if branding_id else ("gc_fr" if french else "gc_en")
        data["default_header_email_branding_id"] = branding_id or None
