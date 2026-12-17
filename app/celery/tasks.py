import json
from collections import namedtuple
from datetime import datetime, timedelta
from itertools import islice
from typing import Any, Dict, List, Optional
from uuid import UUID, uuid4

from flask import current_app
from itsdangerous import BadSignature
from more_itertools import chunked
from notifications_utils.recipients import (
    RecipientCSV,
    try_validate_and_format_phone_number,
)
from notifications_utils.statsd_decorators import statsd
from notifications_utils.template import SMSMessageTemplate, WithSubjectTemplate
from notifications_utils.timezones import convert_utc_to_local_timezone
from requests import HTTPError, RequestException, request
from sqlalchemy.exc import SQLAlchemyError

from app import (
    DATETIME_FORMAT,
    bounce_rate_client,
    create_uuid,
    db,
    email_bulk,
    email_normal,
    email_priority,
    metrics_logger,
    notify_celery,
    redis_store,
    signer_notification,
    sms_bulk,
    sms_normal,
    sms_priority,
    statsd_client,
)
from app.aws import s3
from app.aws.metrics import (
    put_batch_saving_bulk_created,
    put_batch_saving_bulk_processed,
)
from app.celery.error_registry import CeleryErrorCategory
from app.config import Config, Priorities, QueueNames
from app.dao.api_key_dao import update_last_used_api_key
from app.dao.fact_notification_status_dao import (
    fetch_notification_status_totals_for_service_by_fiscal_year,
)
from app.dao.files_dao import dao_get_ready_files_by_template_id
from app.dao.inbound_sms_dao import dao_get_inbound_sms_by_id
from app.dao.jobs_dao import dao_get_in_progress_jobs, dao_get_job_by_id, dao_update_job
from app.dao.notifications_dao import (
    dao_create_notification,
    dao_get_notification_history_by_reference,
    get_existing_notification_ids,
    get_job_row_progress,
    get_latest_sent_notification_for_job,
    get_notification_by_id,
    total_hard_bounces_grouped_by_hour,
    total_notifications_grouped_by_hour,
)
from app.dao.reports_dao import get_report_by_id, update_report
from app.dao.service_email_reply_to_dao import dao_get_reply_to_by_id
from app.dao.service_inbound_api_dao import get_service_inbound_api_for_service
from app.dao.service_sms_sender_dao import dao_get_service_sms_senders_by_id
from app.dao.services_dao import dao_fetch_service_by_id
from app.dao.templates_dao import dao_get_template_by_id
from app.email_limit_utils import fetch_todays_email_count
from app.encryption import SignedNotification
from app.exceptions import DVLAException
from app.models import (
    BULK,
    EMAIL_TYPE,
    JOB_STATUS_CANCELLED,
    JOB_STATUS_FINISHED,
    JOB_STATUS_IN_PROGRESS,
    JOB_STATUS_PENDING,
    JOB_STATUS_SENDING_LIMITS_EXCEEDED,
    KEY_TYPE_NORMAL,
    LETTER_TYPE,
    NORMAL,
    NOTIFICATION_TECHNICAL_FAILURE,
    PRIORITY,
    SMS_TYPE,
    Job,
    Notification,
    ReportStatus,
    Service,
    Template,
)
from app.notifications.process_notifications import (
    persist_notifications,
    send_notification_to_queue,
)
from app.report.utils import generate_csv_from_notifications, send_requested_report_ready
from app.sms_fragment_utils import fetch_todays_requested_sms_count
from app.types import VerifiedNotification
from app.utils import get_csv_max_rows, get_fiscal_year
from app.v2.errors import (
    LiveServiceTooManyRequestsError,
    LiveServiceTooManySMSRequestsError,
    TrialServiceTooManyRequestsError,
    TrialServiceTooManySMSRequestsError,
)

DAYS_BEFORE_REPORTS_EXPIRE = 3
LIMIT_DAYS = 7
PAGE_SIZE = 5000


class BatchHandoffsExhaustedError(RuntimeError):
    pass


def update_in_progress_jobs():
    jobs = dao_get_in_progress_jobs()
    for job in jobs:
        notification = get_latest_sent_notification_for_job(job.id)
        if notification is not None:
            job.updated_at = notification.updated_at
            dao_update_job(job)


def _cache_template_files_for_job(job_id: UUID, template_id: UUID) -> None:
    """
    Pre-cache template file attachments in Redis for a bulk job.
    This ensures files are downloaded once per job, not once per notification.
    Even if empty, caching prevents repeated DB queries for templates without files.
    """
    try:
        cache_key = f"template_files:{job_id}"

        # Fetch ready files from database
        ready_files = dao_get_ready_files_by_template_id(template_id)

        # Build file metadata (empty list if no files)
        file_metadata = []
        for file in ready_files:
            file_metadata.append(
                {
                    "name": file.name,
                    "document_id": str(file.document_id),
                    "mime_type": file.mime_type,
                    "service_id": str(file.service_id),
                    "file_id": str(file.id),
                }
            )

        # Cache in Redis for 24 hours (even if empty - prevents repeated DB queries)
        redis_store.set(cache_key, json.dumps(file_metadata), ex=86400)
        current_app.logger.info(f"Cached {len(file_metadata)} template files for job {job_id}")

    except Exception as e:
        current_app.logger.warning(f"Failed to pre-cache template files for job {job_id}: {e}")
        # Don't fail the job - caching is optional, files will be fetched on demand


@notify_celery.task(name="process-job")
@statsd(namespace="tasks")
def process_job(job_id):
    start = datetime.utcnow()
    job = dao_get_job_by_id(job_id)

    if job.job_status != JOB_STATUS_PENDING:
        return

    service = job.service

    if not service.active:
        job.job_status = JOB_STATUS_CANCELLED
        dao_update_job(job)
        current_app.logger.warning("Job {} has been cancelled, service {} is inactive".format(job_id, service.id))
        return

    job.job_status = JOB_STATUS_IN_PROGRESS
    job.processing_started = start
    dao_update_job(job)

    # Record StatsD stats to compute SLOs
    job_start = job.scheduled_for or job.created_at
    statsd_client.timing_with_dates("job.processing-start-delay", job.processing_started, job_start)

    db_template = dao_get_template_by_id(job.template_id, job.template_version)

    TemplateClass = get_template_class(db_template.template_type)
    template = TemplateClass(db_template.__dict__)
    template.process_type = db_template.process_type

    current_app.logger.info("Starting job {} processing {} notifications".format(job_id, job.notification_count))

    # Pre-cache template file attachments for email jobs
    if db_template.template_type == EMAIL_TYPE:
        _cache_template_files_for_job(job_id, job.template_id)

    csv = get_recipient_csv(job, template)

    rows = csv.get_rows()

    # Update the api_key last_used, we will only update this once per job
    api_key_id = job.api_key_id
    if api_key_id:
        api_key_last_used = datetime.utcnow()
        update_last_used_api_key(api_key_id, api_key_last_used)

    for result in chunked(rows, Config.BATCH_INSERTION_CHUNK_SIZE):
        process_rows(result, template, job, service)
        put_batch_saving_bulk_created(
            metrics_logger, 1, notification_type=db_template.template_type, priority=db_template.process_type
        )


def job_complete(job: Job, resumed=False, start=None):
    job.job_status = JOB_STATUS_FINISHED

    finished = datetime.utcnow()
    job.processing_finished = finished
    dao_update_job(job)

    if resumed:
        current_app.logger.info("Resumed Job {} completed at {}".format(job.id, job.created_at))
    else:
        current_app.logger.info(
            "Job {} created at {} started at {} finished at {}".format(job.id, job.created_at, start, finished)
        )


def process_rows(rows: List, template: Template, job: Job, service: Service):
    template_type = template.template_type
    sender_id = str(job.sender_id) if job.sender_id else None
    encrypted_smss: List[SignedNotification] = []
    encrypted_emails: List[SignedNotification] = []
    for row in rows:
        client_reference = row.get("reference", None)
        signed_row = SignedNotification(
            signer_notification.sign(
                {
                    "id": create_uuid(),
                    "api_key": job.api_key_id and str(job.api_key_id),  # type: ignore
                    "key_type": job.api_key.key_type if job.api_key else KEY_TYPE_NORMAL,
                    "template": str(template.id),
                    "template_version": job.template_version,
                    "job": str(job.id),
                    "to": row.recipient,
                    "row_number": row.index,
                    "personalisation": dict(row.personalisation),
                    "queue": choose_sending_queue(str(template.process_type), template_type, job.notification_count),
                    "sender_id": sender_id,
                    "client_reference": client_reference.data,  # will return None if missing
                }
            )
        )
        if template_type == SMS_TYPE:
            encrypted_smss.append(signed_row)
        if template_type == EMAIL_TYPE:
            encrypted_emails.append(signed_row)

    # the same_sms and save_email task are going to be using template and service objects from cache
    # these objects are transient and will not have relationships loaded
    if encrypted_smss:
        save_smss.apply_async(
            (str(service.id), encrypted_smss, None),
            queue=choose_database_queue(str(template.process_type), service.research_mode, job.notification_count),
        )
    if encrypted_emails:
        save_emails.apply_async(
            (str(service.id), encrypted_emails, None),
            queue=choose_database_queue(str(template.process_type), service.research_mode, job.notification_count),
        )


def __sending_limits_for_job_exceeded(service, job: Job, job_id):
    error_message = None

    if job.template.template_type == SMS_TYPE:
        total_post_send = fetch_todays_requested_sms_count(service.id) + job.notification_count
        total_sent_this_fiscal = fetch_notification_status_totals_for_service_by_fiscal_year(
            service.id, get_fiscal_year(datetime.utcnow()), notification_type=SMS_TYPE
        )
        send_exceeds_annual_limit = (total_post_send + total_sent_this_fiscal) > service.sms_annual_limit
        send_exceeds_daily_limit = total_post_send > service.sms_daily_limit

        if send_exceeds_annual_limit:
            error_message = f"SMS annual limit of {service.sms_annual_limit} would be exceeded if job {job_id} is sent. Job size: {job.notification_count} Total SMS sent this fiscal + job size: {total_post_send + total_sent_this_fiscal} Over by: {total_post_send + total_sent_this_fiscal - service.sms_annual_limit}"
        elif send_exceeds_daily_limit:
            error_message = f"SMS daily limit of {service.sms_daily_limit} would be exceeded if job {job_id} is sent. Job size: {job.notification_count} Total SMS sent today + job size: {total_post_send} Over by: {total_post_send - service.sms_daily_limit}"
    else:
        total_post_send = fetch_todays_email_count(service.id) + job.notification_count
        total_sent_this_fiscal = fetch_notification_status_totals_for_service_by_fiscal_year(
            service.id, get_fiscal_year(datetime.utcnow()), notification_type=EMAIL_TYPE
        )
        send_exceeds_annual_limit = (total_post_send + total_sent_this_fiscal) > service.email_annual_limit
        send_exceeds_daily_limit = total_post_send > service.message_limit

        if send_exceeds_annual_limit:
            error_message = f"Email annual limit of {service.email_annual_limit} would be exceeded if job {job_id} is sent. Job size: {job.notification_count} Total email sent this fiscal + job size: {total_post_send + total_sent_this_fiscal} Over limit by: {total_post_send + total_sent_this_fiscal - service.email_annual_limit}"
        elif send_exceeds_daily_limit:
            error_message = f"Email daily limit of {service.email_annual_limit} would be exceeded if job {job_id} is sent. Job size: {job.notification_count} Total email sent today + job size: {total_post_send + total_sent_this_fiscal} Over limit by: {total_post_send + total_sent_this_fiscal - service.email_annual_limit}"

    if error_message:
        job.job_status = JOB_STATUS_SENDING_LIMITS_EXCEEDED
        job.processing_finished = datetime.utcnow()
        dao_update_job(job)
        current_app.logger.info(error_message)
        return True
    return False


def _handoff_failed_notifications(
    failures: list[tuple[SignedNotification, Optional[str]]],
    notification_type: str,
    receipt: Optional[UUID],
) -> list[tuple[SignedNotification, Optional[str]]]:
    """Attempt every one-item retry handoff and return inputs that were not submitted."""
    unsubmitted = []
    for signed_notification, service_id in failures:
        try:
            retry_failed_batch_notification.apply_async(
                (signed_notification, service_id, notification_type), queue=QueueNames.RETRY
            )
        except Exception:
            payload = signer_notification.verify(signed_notification)
            current_app.logger.exception(
                f"Batch saving: failed to hand off {notification_type} notification {payload.get('id')} "
                f"for retry (job={payload.get('job')}, row={payload.get('row_number')}, receipt={receipt})"
            )
            unsubmitted.append((signed_notification, service_id))
    return unsubmitted


def _record_terminal_batch_failure(
    signed_notification: SignedNotification, service_id: Optional[str], notification_type: str, reason: str
) -> None:
    """Record an exhausted item as technical-failure when safe; otherwise log for investigation."""
    notification_id = None
    context = f"service={service_id}, type={notification_type}"
    failure_check = "signature verification"
    failure_detail = ""
    try:
        payload = signer_notification.verify(signed_notification)
        notification_id = payload.get("id")
        context += (
            f", payload_service={payload.get('service_id')}, template={payload.get('template')}, "
            f"job={payload.get('job')}, row={payload.get('row_number')}"
        )
        failure_check = "notification ID"
        if not notification_id:
            raise ValueError("Missing notification ID for a technical-failure row")
        failure_check = "recipient presence"
        if not payload.get("to"):
            raise ValueError("Missing recipient for a technical-failure row")
        failure_check = "template lookup"
        template = dao_get_template_by_id(payload.get("template"), payload.get("template_version"))
        failure_check = "service lookup"
        service = dao_fetch_service_by_id(payload.get("service_id", service_id))
        failure_check = "template/service match"
        if template.service_id != service.id:
            raise ValueError("Template and service do not match for a technical-failure row")
        failure_check = "existing notification lookup"
        if not Notification.query.filter_by(id=notification_id).first():
            failure_check = "technical-failure insert"
            dao_create_notification(
                Notification(
                    id=UUID(notification_id),
                    to=payload["to"],
                    service_id=service.id,
                    template_id=template.id,
                    template_version=template.version,
                    notification_type=notification_type,
                    key_type=payload.get("key_type", KEY_TYPE_NORMAL),
                    api_key_id=payload.get("api_key"),
                    client_reference=payload.get("client_reference"),
                    job_id=payload.get("job"),
                    job_row_number=payload.get("row_number"),
                    created_at=datetime.utcnow(),
                    status=NOTIFICATION_TECHNICAL_FAILURE,
                )
            )
    except Exception as exc:
        failure_detail = f"; terminal row failed at {failure_check}"
        current_app.logger.exception(
            f"Batch saving: could not record technical-failure for notification {notification_id} "
            f"({context}); failed at {failure_check} ({type(exc).__name__}); "
            "manual investigation required"
        )
    current_app.logger.error(
        f"{CeleryErrorCategory.UNKNOWN.value} Batch saving: notification {notification_id} "
        f"exhausted {reason} retries ({context}){failure_detail}"
    )


def _finish_failed_handoffs(
    task: Any,
    unsubmitted: list[tuple[SignedNotification, Optional[str]]],
    service_id: Optional[str],
    notification_type: str,
    receipt: Optional[UUID],
) -> None:
    """Keep Redis receipts for replay, or retry only missing CSV inputs before terminal handling."""
    if not unsubmitted:
        return
    if receipt:
        current_app.logger.warning(
            f"Batch saving: {len(unsubmitted)} {notification_type} retry handoffs failed; "
            f"keeping receipt {receipt} for replay"
        )
        return
    if task.request.retries < task.max_retries:
        raise task.retry(
            args=(service_id, [signed for signed, _ in unsubmitted], None),
            queue=QueueNames.RETRY,
            exc=RuntimeError(f"{len(unsubmitted)} {notification_type} retry handoffs failed"),
        )

    for signed_notification, item_service_id in unsubmitted:
        _record_terminal_batch_failure(signed_notification, item_service_id, notification_type, "retry handoff")
    raise BatchHandoffsExhaustedError(f"{len(unsubmitted)} {notification_type} retry handoffs exhausted parent retries")


def _verified_batch_inputs(
    signed_notifications: List[SignedNotification], check_existing: bool
) -> tuple[list[tuple[SignedNotification, dict[str, Any]]], set[str]]:
    verified = []
    for signed_notification in signed_notifications:
        try:
            verified.append((signed_notification, signer_notification.verify(signed_notification)))
        except BadSignature:
            current_app.logger.exception(f"Invalid signature for signed_notification {signed_notification}")
            raise

    existing_ids: set[str] = set()
    if check_existing:
        notification_ids = [payload["id"] for _, payload in verified if payload.get("id")]
        for ids_chunk in chunked(notification_ids, 500):
            existing_ids.update(get_existing_notification_ids(ids_chunk))
    return verified, existing_ids


@notify_celery.task(bind=True, name="save-smss", max_retries=5, default_retry_delay=300)
@statsd(namespace="tasks")
def save_smss(
    self,
    service_id: Optional[str],
    signed_notifications: List[SignedNotification],
    receipt: Optional[UUID],
    retry_mode: bool = False,
):
    """Prepare and save an SMS batch, then queue saved notifications for delivery.

    Items that fail preparation are handed off for individual retry while good
    items continue. On the normal Redis path, acknowledge the receipt only after
    retry handoffs and delivery-queue publication succeed; a failed handoff keeps
    the receipt available for replay. CSV handoff failures retry only unsubmitted
    items. In retry_mode, errors propagate to the one-item retry task.
    """
    verified_notifications: List[VerifiedNotification] = []
    notification_id_queue: Dict[str, Optional[str]] = {}
    saved_notifications: List[Notification] = []
    persisted = False
    signed_and_verified: list[tuple[SignedNotification, VerifiedNotification]] = []
    failed_notifications: list[tuple[SignedNotification, Optional[str]]] = []
    verified_inputs, existing_ids = _verified_batch_inputs(
        signed_notifications, bool(receipt or retry_mode or self.request.retries)
    )
    for signed_notification, _notification in verified_inputs:
        service_id = _notification.get("service_id", service_id)  # take it it out of the notification if it's there
        notification_id = _notification.get("id", create_uuid())
        if notification_id in existing_ids:
            continue

        # This prep work (lookups, reply-to resolution) previously ran unguarded: any exception here
        # escaped save_smss with zero logging, silently dropping the whole batch. Log before re-raising.
        try:
            service = dao_fetch_service_by_id(service_id, use_cache=True)

            template = dao_get_template_by_id(
                _notification.get("template"), version=_notification.get("template_version"), use_cache=True
            )
            # todo: _notification may not have "sender_id" key
            sender_id = _notification.get("sender_id")  # type: ignore

            if "reply_to_text" in _notification and _notification["reply_to_text"]:
                reply_to_text = _notification["reply_to_text"]
            else:
                reply_to_text = ""  # type: ignore
                if sender_id:
                    reply_to_text = try_validate_and_format_phone_number(
                        dao_get_service_sms_senders_by_id(service_id, sender_id).sms_sender
                    )
                elif template.service:
                    reply_to_text = template.get_reply_to_text()
                else:
                    reply_to_text = service.get_default_sms_sender()  # type: ignore

            notification: VerifiedNotification = {
                **_notification,  # type: ignore
                "notification_id": notification_id,
                "reply_to_text": reply_to_text,
                "service": service,
                "key_type": _notification.get("key_type", KEY_TYPE_NORMAL),
                "template_id": template.id,
                "template_version": template.version,
                "recipient": _notification.get("to"),
                "personalisation": _notification.get("personalisation"),
                "notification_type": SMS_TYPE,  # type: ignore
                "simulated": _notification.get("simulated", None),
                "api_key_id": _notification.get("api_key", None),
                "created_at": datetime.utcnow(),
                "job_id": _notification.get("job", None),
                "job_row_number": _notification.get("row_number", None),
            }
        except Exception:
            current_app.logger.exception(
                f"Batch saving: failed to prepare sms notification {notification_id} "
                f"(service={service_id}, template={_notification.get('template')}, "
                f"job={_notification.get('job')}, row={_notification.get('row_number')}, receipt={receipt}) for persistence"
            )
            if retry_mode:
                raise
            failed_notifications.append((signed_notification, service_id))
            continue

        verified_notifications.append(notification)
        signed_and_verified.append((signed_notification, notification))
        notification_id_queue[notification_id] = notification.get("queue")  # type: ignore
        process_type = template.process_type  # type: ignore

    unsubmitted = _handoff_failed_notifications(failed_notifications, SMS_TYPE, receipt)

    if not verified_notifications:
        _finish_failed_handoffs(self, unsubmitted, service_id, SMS_TYPE, receipt)
        if receipt and not unsubmitted:
            acknowledge_receipt(SMS_TYPE, None, receipt)
        return

    try:
        # If the data is not present in the encrypted data then fallback on whats needed for process_job.
        saved_notifications = persist_notifications(verified_notifications)
        persisted = True
    except SQLAlchemyError as e:
        if retry_mode:
            raise
        handle_batch_error_and_forward(self, signed_and_verified, SMS_TYPE, e, None if unsubmitted else receipt)
    except Exception as e:
        if retry_mode:
            raise
        current_app.logger.exception(
            f"Batch saving: unexpected error persisting notifications {list(notification_id_queue.keys())} "
            f"associated with receipt {receipt}: {e}"
        )
        if not receipt:
            if self.request.retries < self.max_retries:
                retry_signed = [signed for signed, _ in signed_and_verified] + [signed for signed, _ in unsubmitted]
                raise self.retry(args=(service_id, retry_signed, None), queue=QueueNames.RETRY, exc=e)
            current_app.logger.error(
                f"{CeleryErrorCategory.UNKNOWN.value} Batch saving: sms persistence retries exhausted "
                f"for notifications {list(notification_id_queue.keys())} (service={service_id})"
            )
        raise

    if persisted:
        current_app.logger.info(
            f"Saved following notifications into db: {notification_id_queue.keys()} associated with receipt {receipt}"
        )
        if not receipt:
            put_batch_saving_bulk_processed(
                metrics_logger,
                1,
                notification_type=SMS_TYPE,
                priority=process_type,  # type: ignore
            )

    try:
        if saved_notifications:
            try_to_send_notifications_to_queue(notification_id_queue, saved_notifications)
    except Exception:
        if not receipt:
            current_app.logger.exception("Batch saving: delivery publish failed for CSV batch")
            missing_good = [
                (signed, service_id)
                for signed, notification in signed_and_verified
                if not Notification.query.filter_by(id=notification["notification_id"]).first()
            ]
            _finish_failed_handoffs(self, unsubmitted + missing_good, service_id, SMS_TYPE, receipt)
        raise
    _finish_failed_handoffs(self, unsubmitted, service_id, SMS_TYPE, receipt)
    if persisted and receipt and not unsubmitted:
        acknowledge_receipt(SMS_TYPE, process_type, receipt)


@notify_celery.task(bind=True, name="save-emails", max_retries=5, default_retry_delay=300)
@statsd(namespace="tasks")
def save_emails(
    self,
    _service_id: Optional[str],
    signed_notifications: List[SignedNotification],
    receipt: Optional[UUID],
    retry_mode: bool = False,
):
    """Prepare and save an Email batch, then queue saved notifications for delivery.

    Items that fail preparation are handed off for individual retry while good
    items continue. On the normal Redis path, acknowledge the receipt only after
    retry handoffs and delivery-queue publication succeed; a failed handoff keeps
    the receipt available for replay. CSV handoff failures retry only unsubmitted
    items. In retry_mode, errors propagate to the one-item retry task.
    """
    verified_notifications: List[VerifiedNotification] = []
    notification_id_queue: Dict[str, Optional[str]] = {}
    saved_notifications: List[Notification] = []
    persisted = False
    signed_and_verified: list[tuple[SignedNotification, VerifiedNotification]] = []
    failed_notifications: list[tuple[SignedNotification, Optional[str]]] = []

    # temporarily cache services so we don't get them more than once each batch
    service_id_map = {}

    verified_inputs, existing_ids = _verified_batch_inputs(
        signed_notifications, bool(receipt or retry_mode or self.request.retries)
    )
    for signed_notification, _notification in verified_inputs:
        service_id = _notification.get("service_id", _service_id)  # take it it out of the notification if it's there
        notification_id = _notification.get("id", create_uuid())
        if notification_id in existing_ids:
            continue

        # This prep work (lookups, reply-to resolution) previously ran unguarded: any exception here
        # escaped save_emails with zero logging, silently dropping the whole batch. Log before re-raising.
        try:
            # get service from local cache if possible
            if service_id not in service_id_map:
                service = dao_fetch_service_by_id(service_id)
                service_id_map[service_id] = service
            else:
                service = service_id_map[service_id]

            template = dao_get_template_by_id(
                _notification.get("template"), version=_notification.get("template_version"), use_cache=True
            )
            # todo: _notification does not have key "sender_id"
            sender_id = _notification.get("sender_id")  # type: ignore
            reply_to_text = ""  # type: ignore
            if (
                "reply_to_text" in _notification and _notification["reply_to_text"]
            ):  # first just see if we already have a value of this and use it, otherwise continue with the logic below
                reply_to_text = _notification["reply_to_text"]  # type: ignore
            else:
                if sender_id:
                    reply_to_text = dao_get_reply_to_by_id(service_id, sender_id).email_address
                elif template.service:
                    reply_to_text = template.get_reply_to_text()  # type: ignore
                else:
                    reply_to_text = service.get_default_reply_to_email_address()

            notification: VerifiedNotification = {
                **_notification,  # type: ignore
                "notification_id": notification_id,
                "reply_to_text": reply_to_text,
                "service": service,
                "key_type": _notification.get("key_type", KEY_TYPE_NORMAL),
                "template_id": template.id,
                "template_version": template.version,
                "recipient": _notification.get("to"),
                "personalisation": _notification.get("personalisation"),
                "notification_type": EMAIL_TYPE,  # type: ignore
                "simulated": _notification.get("simulated", None),
                "api_key_id": _notification.get("api_key", None),
                "created_at": datetime.utcnow(),
                "job_id": _notification.get("job", None),
                "job_row_number": _notification.get("row_number", None),
            }
        except Exception:
            current_app.logger.exception(
                f"Batch saving: failed to prepare email notification {notification_id} "
                f"(service={service_id}, template={_notification.get('template')}, "
                f"job={_notification.get('job')}, row={_notification.get('row_number')}, receipt={receipt}) for persistence"
            )
            if retry_mode:
                raise
            failed_notifications.append((signed_notification, service_id))
            continue

        verified_notifications.append(notification)
        signed_and_verified.append((signed_notification, notification))
        notification_id_queue[notification_id] = notification.get("queue")  # type: ignore
        process_type = template.process_type

    unsubmitted = _handoff_failed_notifications(failed_notifications, EMAIL_TYPE, receipt)

    if not verified_notifications:
        _finish_failed_handoffs(self, unsubmitted, _service_id, EMAIL_TYPE, receipt)
        if receipt and not unsubmitted:
            acknowledge_receipt(EMAIL_TYPE, None, receipt)
        return

    try:
        # If the data is not present in the encrypted data then fallback on whats needed for process_job
        saved_notifications = persist_notifications(verified_notifications)
        persisted = True
    except SQLAlchemyError as e:
        if retry_mode:
            raise
        handle_batch_error_and_forward(self, signed_and_verified, EMAIL_TYPE, e, None if unsubmitted else receipt)
    except Exception as e:
        if retry_mode:
            raise
        current_app.logger.exception(
            f"Batch saving: unexpected error persisting notifications {list(notification_id_queue.keys())} "
            f"associated with receipt {receipt}: {e}"
        )
        if not receipt:
            if self.request.retries < self.max_retries:
                retry_signed = [signed for signed, _ in signed_and_verified] + [signed for signed, _ in unsubmitted]
                raise self.retry(args=(_service_id, retry_signed, None), queue=QueueNames.RETRY, exc=e)
            current_app.logger.error(
                f"{CeleryErrorCategory.UNKNOWN.value} Batch saving: email persistence retries exhausted "
                f"for notifications {list(notification_id_queue.keys())} (service={_service_id})"
            )
        raise

    if persisted:
        current_app.logger.info(
            f"Saved following notifications into db: {notification_id_queue.keys()} associated with receipt {receipt}"
        )
        if not receipt:
            put_batch_saving_bulk_processed(
                metrics_logger,
                1,
                notification_type=EMAIL_TYPE,
                priority=process_type,  # type: ignore
            )

    try:
        if saved_notifications:
            try_to_send_notifications_to_queue(notification_id_queue, saved_notifications)
    except Exception:
        if not receipt:
            current_app.logger.exception("Batch saving: delivery publish failed for CSV batch")
            missing_good = [
                (signed, _service_id)
                for signed, notification in signed_and_verified
                if not Notification.query.filter_by(id=notification["notification_id"]).first()
            ]
            _finish_failed_handoffs(self, unsubmitted + missing_good, _service_id, EMAIL_TYPE, receipt)
        raise
    _finish_failed_handoffs(self, unsubmitted, _service_id, EMAIL_TYPE, receipt)
    if persisted and receipt and not unsubmitted:
        acknowledge_receipt(EMAIL_TYPE, process_type, receipt)


@notify_celery.task(bind=True, name="retry-failed-batch-notification", max_retries=5, default_retry_delay=300)
@statsd(namespace="tasks")
def retry_failed_batch_notification(
    self, signed_notification: SignedNotification, service_id: Optional[str], notification_type: str
):
    """Retry preparation and persistence of one original signed item without blocking its batch."""
    try:
        if notification_type == SMS_TYPE:
            save_smss(service_id, [signed_notification], None, retry_mode=True)
        elif notification_type == EMAIL_TYPE:
            save_emails(service_id, [signed_notification], None, retry_mode=True)
        else:
            raise ValueError(f"Unexpected notification type {notification_type}")
    except Exception as exc:
        if self.request.retries < self.max_retries and not isinstance(exc, BadSignature):
            raise self.retry(exc=exc, queue=QueueNames.RETRY)

        _record_terminal_batch_failure(signed_notification, service_id, notification_type, "preparation/persistence")
        raise


def try_to_send_notifications_to_queue(notification_id_queue, saved_notifications):
    """Route each saved notification to its delivery queue. Works for both SMS and email batches."""
    current_app.logger.debug(f"Sending following notifications to provider queue: {notification_id_queue.keys()}")
    for notification_obj in saved_notifications:
        try:
            # TODO: remove notification_id_queue once persist_notifications knows about the CSV bulk-redirect
            # rule (choose_sending_queue). Until then, the map carries the only signal for that override.
            # Map keys are strings; notification_obj.id is a string in-session (persist_notifications does
            # not refresh the SQLAlchemy object) but could be a uuid.UUID after a DB refresh — the str()
            # cast makes the lookup robust either way.
            queue = (
                # CSV bulk-redirect override (only useful for CSV jobs)
                notification_id_queue.get(str(notification_obj.id))
                # per-notification correct value from persist_notifications
                or notification_obj.queue_name
            )
            # research_mode is derived per-notification: queue_name is already set correctly by
            # persist_notifications → choose_queue.
            research_mode = notification_obj.queue_name == QueueNames.RESEARCH_MODE
            send_notification_to_queue(
                notification_obj,
                research_mode,
                queue,
            )

            current_app.logger.debug(
                "{} {} created at {} for job {}".format(
                    notification_obj.notification_type,
                    notification_obj.id,
                    notification_obj.created_at,
                    notification_obj.job,
                )
            )
        except (
            LiveServiceTooManyRequestsError,
            TrialServiceTooManyRequestsError,
            LiveServiceTooManySMSRequestsError,
            TrialServiceTooManySMSRequestsError,
        ) as e:
            current_app.logger.info(f"{e.message}: {notification_obj.notification_type} {notification_obj.id} not created")


def handle_batch_error_and_forward(
    task: Any,
    signed_and_verified: list[tuple[Any, Any]],
    notification_type: Optional[str],
    exception,
    receipt: Optional[UUID] = None,
):
    if receipt:
        current_app.logger.warning(f"Batch saving: could not persist notifications with receipt {receipt}: {str(exception)}")
    else:
        current_app.logger.warning(f"Batch saving: could not persist notifications: {str(exception)}")
    # process_type is resolved per-notification below; initialising to None avoids a stale outer value.
    process_type = None

    notifications_in_job: List[str] = []
    for signed, notification in signed_and_verified:
        notification_id = notification["notification_id"]
        notifications_in_job.append(notification_id)
        service = notification["service"]
        # Fetch per-notification (cached) so process_type is always set before acknowledge_receipt.
        template = dao_get_template_by_id(notification.get("template_id"), notification.get("template_version"), use_cache=True)
        process_type = template.process_type
        # Sometimes, SQS plays the same message twice. We should be able to catch an IntegrityError, but it seems
        # SQLAlchemy is throwing a FlushError. So we check if the notification id already exists then do not
        # send to the retry queue.
        found = get_notification_by_id(notification_id)
        if not found and service:
            forward_msg = "Batch saving: forwarding notification {notif} to individual save from receipt {receipt}.".format(
                notif=notification_id,
                receipt=receipt,
            )
            current_app.logger.info(forward_msg)
            save_fn = save_emails if notification_type == EMAIL_TYPE else save_smss

            retry_msg = "{task} notification for job {job} row number {row} and notification id {notif} and max_retries are {max_retry}".format(
                task=task.__name__,
                job=notification.get("job", None),
                row=notification.get("row_number", None),
                notif=notification_id,
                max_retry=task.max_retries,
            )
            current_app.logger.warning("Retry " + retry_msg)
            try:
                # If >1 notification has failed, we want to make individual
                # tasks to retry those notifications.
                if len(signed_and_verified) > 1:
                    save_fn.apply_async(
                        (service.id, [signed], None),
                        queue=choose_database_queue(str(template.process_type), service.research_mode, notifications_count=1),
                    )
                    current_app.logger.warning("Made a new task to retry")
                else:
                    current_app.logger.warning("Retrying the current task")
                    task.retry(queue=QueueNames.RETRY, exc=exception)
            except task.MaxRetriesExceededError:
                current_app.logger.error("Max retry failed" + retry_msg)

    # end of the loop, purge the notifications from the buffer queue:
    if receipt:
        acknowledge_receipt(notification_type, process_type, receipt)
        current_app.logger.info(f"Acknowledged notification ids: {str(notifications_in_job)} for receipt: {str(receipt)}")


def get_template_class(template_type):
    if template_type == SMS_TYPE:
        return SMSMessageTemplate
    elif template_type in (EMAIL_TYPE, LETTER_TYPE):
        # since we don't need rendering capabilities (we only need to extract placeholders) both email and letter can
        # use the same base template
        return WithSubjectTemplate


def parse_dvla_file(filename):
    bucket_location = "{}-ftp".format(current_app.config["NOTIFY_EMAIL_DOMAIN"])
    response_file_content = s3.get_s3_file(bucket_location, filename)

    try:
        return process_updates_from_file(response_file_content)
    except TypeError:
        raise DVLAException("DVLA response file: {} has an invalid format".format(filename))


def get_billing_date_in_est_from_filename(filename):
    # exclude seconds from the date since we don't need it. We got a date ending in 60 second - which is not valid.
    datetime_string = filename.split("-")[1][:-2]
    datetime_obj = datetime.strptime(datetime_string, "%Y%m%d%H%M")
    return convert_utc_to_local_timezone(datetime_obj).date()


def process_updates_from_file(response_file):
    NotificationUpdate = namedtuple("NotificationUpdate", ["reference", "status", "page_count", "cost_threshold"])
    notification_updates = [NotificationUpdate(*line.split("|")) for line in response_file.splitlines()]
    return notification_updates


def check_billable_units(notification_update):
    notification = dao_get_notification_history_by_reference(notification_update.reference)

    if int(notification_update.page_count) != notification.billable_units:
        msg = "Notification with id {} has {} billable_units but DVLA says page count is {}".format(
            notification.id, notification.billable_units, notification_update.page_count
        )
        try:
            raise DVLAException(msg)
        except DVLAException:
            current_app.logger.exception(msg)


@notify_celery.task(bind=True, name="send-inbound-sms", max_retries=5, default_retry_delay=300)
@statsd(namespace="tasks")
def send_inbound_sms_to_service(self, inbound_sms_id, service_id):
    inbound_api = get_service_inbound_api_for_service(service_id=service_id)
    if not inbound_api:
        # No API data has been set for this service
        return

    inbound_sms = dao_get_inbound_sms_by_id(service_id=service_id, inbound_id=inbound_sms_id)
    data = {
        "id": str(inbound_sms.id),
        # TODO: should we be validating and formatting the phone number here?
        "source_number": inbound_sms.user_number,
        "destination_number": inbound_sms.notify_number,
        "message": inbound_sms.content,
        "date_received": inbound_sms.provider_date.strftime(DATETIME_FORMAT),
    }

    try:
        response = request(
            method="POST",
            url=inbound_api.url,
            data=json.dumps(data),
            headers={
                "Content-Type": "application/json",
                "Authorization": "Bearer {}".format(inbound_api.bearer_token),
            },
            timeout=60,
        )
        current_app.logger.debug(
            "send_inbound_sms_to_service sending {} to {}, response {}".format(
                inbound_sms_id, inbound_api.url, response.status_code
            )
        )
        response.raise_for_status()
    except RequestException as e:
        current_app.logger.warning(
            "send_inbound_sms_to_service failed for service_id: {} for inbound_sms_id: {} and url: {}. exc: {}".format(
                service_id, inbound_sms_id, inbound_api.url, e
            )
        )
        if not isinstance(e, HTTPError) or e.response.status_code >= 500:
            try:
                self.retry(queue=QueueNames.RETRY)
            except self.MaxRetriesExceededError:
                current_app.logger.error(
                    """Retry: send_inbound_sms_to_service has retried the max number of
                     times for service: {} and  inbound_sms {}""".format(service_id, inbound_sms_id)
                )


@notify_celery.task(name="process-incomplete-jobs")
@statsd(namespace="tasks")
def process_incomplete_jobs(job_ids):
    current_app.logger.info("Resuming Job(s) {}".format(job_ids))
    failed_job_ids = []
    for job_id in job_ids:
        try:
            job = dao_get_job_by_id(job_id)
            job.processing_started = datetime.utcnow()
            dao_update_job(job)
            process_incomplete_job(job_id)
        except Exception:
            db.session.rollback()
            current_app.logger.exception(f"Failed to resume job {job_id}")
            failed_job_ids.append(job_id)

    if failed_job_ids:
        raise RuntimeError(f"Failed to resume jobs: {failed_job_ids}")


def process_incomplete_job(job_id):
    job = dao_get_job_by_id(job_id)

    last_row, saved_row_count = get_job_row_progress(job.service_id, job.id)
    resume_from_row = last_row + 1 if last_row is not None else 0
    missing_count = resume_from_row - saved_row_count
    if missing_count > 0:
        # Earlier rows may still be retrying; replaying them with new IDs risks duplicate sends.
        current_app.logger.error(
            f"CSV gap in job {job_id} (service={job.service_id}, expected={job.notification_count}, "
            f"saved={saved_row_count}, missing={missing_count}, resume_from_row={resume_from_row}); "
            "resuming the tail only, manual investigation required"
        )
        statsd_client.incr("job.recovery.missing-rows", count=missing_count)

    current_app.logger.info("Resuming job {} from row {}".format(job_id, resume_from_row))

    db_template = dao_get_template_by_id(job.template_id, job.template_version)

    TemplateClass = get_template_class(db_template.template_type)
    template = TemplateClass(db_template.__dict__)
    template.process_type = db_template.process_type

    csv = get_recipient_csv(job, template)
    rows = csv.get_rows()  # This returns an iterator
    for result in chunked(islice(rows, resume_from_row, None), Config.BATCH_INSERTION_CHUNK_SIZE):
        process_rows(result, template, job, job.service)
        put_batch_saving_bulk_created(
            metrics_logger, 1, notification_type=db_template.template_type, priority=db_template.process_type
        )


def choose_database_queue(process_type: str, research_mode: bool, notifications_count: int) -> str:
    # Research mode is a special case, it always goes to the research mode queue.
    if research_mode:
        return QueueNames.RESEARCH_MODE

    # We redirect first to a queue depending on its notification' size.
    large_csv_threshold = current_app.config["CSV_BULK_REDIRECT_THRESHOLD"]
    if notifications_count >= large_csv_threshold:
        return QueueNames.BULK_DATABASE
    # Don't switch to normal queue if it's already set to priority queue.
    elif process_type == BULK:
        return QueueNames.NORMAL_DATABASE
    else:
        # If the size isn't a concern, fall back to the template's process type.
        if process_type == PRIORITY:
            return QueueNames.PRIORITY_DATABASE
        elif process_type == BULK:
            return QueueNames.BULK_DATABASE
        else:
            return QueueNames.NORMAL_DATABASE


def choose_sending_queue(process_type: str, notif_type: str, notifications_count: int) -> Optional[str]:
    """Determine which queue to use depending on given parameters.

    We only check one rule at the moment: if the CSV file is big enough,
    the notifications will be sent to the bulk queue so they don't slow down
    notifications that are transactional in nature.
    """
    large_csv_threshold = current_app.config["CSV_BULK_REDIRECT_THRESHOLD"]
    # Default to the pre-configured template's process type.
    queue: Optional[str] = process_type

    if notifications_count >= large_csv_threshold:
        queue = QueueNames.DELIVERY_QUEUES[notif_type][Priorities.LOW]
    # If priority is slow/bulk, but lower than threshold, let's make it
    # faster by switching to normal queue.
    elif process_type == BULK:
        queue = QueueNames.DELIVERY_QUEUES[notif_type][Priorities.MEDIUM]
    else:
        # If the size isn't a concern, fall back to the template's process type.
        queue = QueueNames.DELIVERY_QUEUES[notif_type][Priorities.to_lmh(process_type)]
    return queue


@notify_celery.task(bind=True, name="send-notify-no-reply", max_retries=5)
@statsd(namespace="tasks")
def send_notify_no_reply(self, data):
    """Sends no-reply emails to people replying back to GCNotify.

    This task will be fed by the AWS lambda code ses_receiving_emails.
    https://github.com/cds-snc/notification-lambdas/blob/fd508d9718cef715f9297fedd8d780bc4bae0051/sesreceivingemails/ses_receiving_emails.py
    """
    payload = json.loads(data)

    service = dao_fetch_service_by_id(current_app.config["NOTIFY_SERVICE_ID"])
    template = dao_get_template_by_id(current_app.config["NO_REPLY_TEMPLATE_ID"])

    try:
        data_to_send = [
            dict(
                template_id=template.id,
                template_version=template.version,
                recipient=payload["sender"],
                service=service,
                personalisation={"sending_email_address": payload["recipients"][0]},
                notification_type=template.template_type,
                api_key_id=None,
                key_type=KEY_TYPE_NORMAL,
                # Ensure that the reply to is not set, if people reply
                # to these emails, they will go to the GC Notify service
                # email address, and we handle those on the SES inbound
                # Lambda
                reply_to_text=None,
            )
        ]
        saved_notifications = persist_notifications(data_to_send)
        send_notification_to_queue(saved_notifications[0], False, queue=QueueNames.NOTIFY)
    except Exception as e:
        try:
            current_app.logger.warning(f"The exception is {repr(e)}")
            self.retry(queue=QueueNames.RETRY)
        except self.MaxRetriesExceededError:
            current_app.logger.error(
                f"""
                Retry: send_notify_no_reply has retried the max number of
                 times for sender {payload["sender"]}"""
            )


def get_recipient_csv(job: Job, template: Template) -> RecipientCSV:
    return RecipientCSV(
        s3.get_job_from_s3(str(job.service_id), str(job.id)),
        template_type=template.template_type,
        placeholders=template.placeholders,
        max_rows=get_csv_max_rows(job.service_id),
    )


def acknowledge_receipt(notification_type: Any, process_type: Any, receipt: UUID):  # noqa
    """
    Acknowledge the notification has been saved to the DB and sent to the service.

    Args:
    notification_type: str
        Type of notification being sent; either SMS_TYPE or EMAIL_TYPE
    template: model.Template
        Template used to send notification

    Returns: None
    """
    queue_for = {
        (SMS_TYPE, PRIORITY): sms_priority,
        (SMS_TYPE, NORMAL): sms_normal,
        (SMS_TYPE, BULK): sms_bulk,
        (EMAIL_TYPE, PRIORITY): email_priority,
        (EMAIL_TYPE, NORMAL): email_normal,
        (EMAIL_TYPE, BULK): email_bulk,
    }
    queue = queue_for.get((notification_type, process_type))
    if notification_type not in (SMS_TYPE, EMAIL_TYPE) or (queue is None and process_type is not None):
        raise ValueError(
            f"acknowledge_receipt: No queue found for receipt {receipt} notification type {notification_type} and process type {process_type}"
        )
    if queue is not None and queue.acknowledge(receipt):
        return

    current_app.logger.warning(f"acknowledge_receipt: trying to acknowledge inflight everywhere for receipt {receipt}")
    if (
        sms_priority.acknowledge(receipt)
        or sms_normal.acknowledge(receipt)
        or sms_bulk.acknowledge(receipt)
        or email_priority.acknowledge(receipt)
        or email_normal.acknowledge(receipt)
        or email_bulk.acknowledge(receipt)
    ):
        return
    else:
        current_app.logger.warning(f"acknowledge_receipt: receipt {receipt} not found in any queue")


@notify_celery.task(name="seed-bounce-rate-in-redis")
@statsd(namespace="tasks")
def seed_bounce_rate_in_redis(service_id: str, interval: int = 24):
    """
    Function to seed both the total_notifications and total_hard_bounces in Redis for a given service
    over a given interval (default 24 hours)

    Args:
        service_id (str): The service id to seed bounce rate for
        interval: The number of hours to seed bounce rate for
    """
    if bounce_rate_client.get_seeding_started(service_id) is False:
        current_app.logger.info("Clear all data for current service {}".format(service_id))
        bounce_rate_client.clear_bounce_rate_data(service_id)
        current_app.logger.info("Set seeding flag to True for service {}".format(service_id))
        bounce_rate_client.set_seeding_started(service_id)
    else:
        current_app.logger.info("Bounce rate already seeded for service_id {}".format(service_id))
        return

    current_app.logger.info("Seeding bounce rate for service_id {}".format(service_id))
    total_seeded_notifications = total_notifications_grouped_by_hour(service_id, interval=interval)
    total_seeded_hard_bounces = total_hard_bounces_grouped_by_hour(service_id, interval=interval)

    for hour, total_notifications in total_seeded_notifications:
        # set the timestamp to the start of the hour + 1 second to ensure the notification
        # will be counted in the correct hour
        hour_timestamp_s = int(hour.timestamp()) + 1
        # generate a list of tuples of (UUID, timestamp) that will be used to seed Redis
        email_data = [(str(uuid4()), hour_timestamp_s) for _ in range(total_notifications)]
        email_data_dict = dict(email_data)
        bounce_rate_client.set_notifications_seeded(service_id, email_data_dict)
    current_app.logger.info(f"Seeded total notification data for service {service_id} in Redis")

    for hour, total_hard_bounces in total_seeded_hard_bounces:
        # set the timestamp to the start of the hour + 1 second to ensure the notification
        # will be counted in the correct hour
        hour_timestamp_s = int(hour.timestamp()) + 1
        # generate a list of tuples of (UUID, timestamp) that will be used to seed Redis
        bounce_data = [(str(uuid4()), hour_timestamp_s) for _ in range(total_hard_bounces)]
        bounce_data_dict = dict(bounce_data)
        bounce_rate_client.set_hard_bounce_seeded(service_id, bounce_data_dict)

    current_app.logger.info(f"Seeded hard bounce data for service {service_id} in Redis")


@notify_celery.task(name="generate-report")
@statsd(namespace="tasks")
def generate_report(report_id: str, notification_statuses=None):
    current_app.logger.info(f"Generating report for Report ID {report_id}")
    try:
        report = get_report_by_id(report_id)

        # mark the report as generating
        report.status = ReportStatus.GENERATING.value
        update_report(report)

        # generate the report using PostgreSQL COPY TO for streaming

        # Generate the S3 key for the report
        s3_key = f"reports/{report.service_id}/{report.id}.csv"

        # Stream the report directly to S3
        generate_csv_from_notifications(
            service_id=report.service_id,
            notification_type=report.report_type,
            language=report.language,
            notification_statuses=list(notification_statuses) if notification_statuses is not None else None,
            job_id=report.job_id,
            days_limit=LIMIT_DAYS,
            s3_bucket=current_app.config["REPORTS_BUCKET_NAME"],
            s3_key=s3_key,
        )

        # Generate a presigned URL for the report
        url = s3.generate_presigned_url(
            bucket_name=current_app.config["REPORTS_BUCKET_NAME"],
            object_key=s3_key,
            expiration=DAYS_BEFORE_REPORTS_EXPIRE * 24 * 60 * 60,
        )

        # update report metadata
        report.url = url
        report.generated_at = datetime.utcnow()
        report.expires_at = datetime.utcnow() + timedelta(days=DAYS_BEFORE_REPORTS_EXPIRE)

        # mark the report as ready
        report.status = ReportStatus.READY.value
        update_report(report)
        # send an email to the requesting user
        try:
            if not report.api_key_id:
                send_requested_report_ready(report)
        except Exception:
            current_app.logger.exception("Failed to send email to user for Report ID {}".format(report.id))
        current_app.logger.info(f"Report ID {str(report.id)} has been generated")
    except Exception as e:
        current_app.logger.exception(f"Failed to generate report for Report ID {report.id}: {str(e)}")
        report.status = ReportStatus.ERROR.value
        update_report(report)
        raise
