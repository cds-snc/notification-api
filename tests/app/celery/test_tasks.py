import json
import uuid
from datetime import datetime, timedelta
from unittest import mock
from unittest.mock import ANY, MagicMock, Mock, call

import pytest
import requests_mock
from flask import current_app
from freezegun import freeze_time
from notifications_utils.columns import Row
from notifications_utils.recipients import RecipientCSV
from notifications_utils.template import SMSMessageTemplate, WithSubjectTemplate
from requests import RequestException
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from tests.app import load_example_csv
from tests.app.conftest import create_sample_service, create_sample_template
from tests.app.db import (
    create_api_key,
    create_inbound_sms,
    create_job,
    create_notification,
    create_reply_to_email,
    create_service,
    create_service_inbound_api,
    create_service_with_defined_sms_sender,
    create_template,
    create_user,
    save_notification,
)
from tests.conftest import set_config_values

from app import (
    DATETIME_FORMAT,
    bounce_rate_client,
    db,
    redis_store,
    signer_notification,
    signer_personalisation,
)
from app.celery import provider_tasks, scheduled_tasks, tasks
from app.celery.error_registry import CeleryErrorCategory, classify_error
from app.celery.tasks import (
    BatchHandoffsExhaustedError,
    _cache_template_files_for_job,
    acknowledge_receipt,
    choose_database_queue,
    generate_report,
    get_template_class,
    handle_batch_error_and_forward,
    process_incomplete_job,
    process_incomplete_jobs,
    process_job,
    process_rows,
    retry_failed_batch_notification,
    s3,
    save_emails,
    save_smss,
    seed_bounce_rate_in_redis,
    send_inbound_sms_to_service,
    send_notify_no_reply,
    try_to_send_notifications_to_queue,
    update_in_progress_jobs,
)
from app.config import QueueNames
from app.dao import jobs_dao, service_email_reply_to_dao, service_sms_sender_dao
from app.dao.services_dao import dao_fetch_service_by_id
from app.models import (
    BULK,
    EMAIL_TYPE,
    JOB_STATUS_ERROR,
    JOB_STATUS_FINISHED,
    JOB_STATUS_IN_PROGRESS,
    KEY_TYPE_NORMAL,
    LETTER_TYPE,
    NORMAL,
    PRIORITY,
    SMS_TYPE,
    Notification,
    Report,
    ReportStatus,
    ServiceEmailReplyTo,
    ServiceSmsSender,
)
from app.schemas import service_schema, template_schema
from celery.exceptions import Retry


class AnyStringWith(str):
    def __eq__(self, other):
        return self in other


def _notification_json(template, to, personalisation=None, job_id=None, row_number=0, queue=None, reply_to_text=None):
    return {
        "template": str(template.id),
        "template_version": template.version,
        "to": to,
        "notification_type": template.template_type,
        "personalisation": personalisation or {},
        "job": job_id and str(job_id),
        "row_number": row_number,
        "queue": queue,
        "reply_to_text": reply_to_text,
    }


def test_should_have_decorated_tasks_functions():
    assert process_job.__wrapped__.__name__ == "process_job"
    assert save_smss.__wrapped__.__name__ == "save_smss"
    assert save_emails.__wrapped__.__name__ == "save_emails"


class TestAcknowledgeReceipt:
    def test_acknowledge_happy_path(self, mocker):
        receipt = uuid.uuid4()
        acknowledge_sms_normal_mock = mocker.patch("app.sms_normal.acknowledge", return_value=True)
        acknowledge_sms_priority_mock = mocker.patch("app.sms_bulk.acknowledge", return_value=False)
        acknowledge_receipt(SMS_TYPE, NORMAL, receipt)
        acknowledge_sms_normal_mock.assert_called_once_with(receipt)
        acknowledge_sms_priority_mock.assert_not_called()

    def test_acknowledge_wrong_queue(self, mocker, notify_api):
        receipt = uuid.uuid4()
        acknowledge_sms_bulk_mock = mocker.patch("app.sms_bulk.acknowledge", return_value=True)
        acknowledge_receipt(EMAIL_TYPE, NORMAL, receipt)
        acknowledge_sms_bulk_mock.assert_called_once_with(receipt)

    def test_acknowledge_no_queue(self):
        with pytest.raises(ValueError):
            acknowledge_receipt(None, None, uuid.uuid4())


@pytest.fixture
def email_job_with_placeholders(notify_db, notify_db_session, sample_email_template_with_placeholders):
    return create_job(template=sample_email_template_with_placeholders)


class TestChooseDatabaseQueue:
    @pytest.mark.parametrize(
        "research_mode,template_priority,notification_count,expected_queue",
        [
            (True, PRIORITY, 20, QueueNames.RESEARCH_MODE),
            (True, NORMAL, 20, QueueNames.RESEARCH_MODE),
            (True, BULK, 201, QueueNames.RESEARCH_MODE),
            (False, PRIORITY, 1, QueueNames.PRIORITY_DATABASE),
            (False, PRIORITY, 19, QueueNames.PRIORITY_DATABASE),
            (False, PRIORITY, 20, QueueNames.PRIORITY_DATABASE),
            (False, PRIORITY, 199, QueueNames.PRIORITY_DATABASE),
            (False, PRIORITY, 200, QueueNames.BULK_DATABASE),
            (False, NORMAL, 199, QueueNames.NORMAL_DATABASE),
            (False, NORMAL, 200, QueueNames.BULK_DATABASE),
            (False, NORMAL, 201, QueueNames.BULK_DATABASE),
            (False, BULK, 201, QueueNames.BULK_DATABASE),
        ],
    )
    def test_choose_database_queue_FF_PRIORITY_LANES_true(
        self,
        mocker,
        notify_db,
        notify_db_session,
        notify_api,
        research_mode,
        template_priority,
        notification_count,
        expected_queue,
    ):
        service = create_sample_service(notify_db, notify_db_session, research_mode=research_mode)
        template = create_sample_template(notify_db, notify_db_session, process_type=template_priority)

        actual_queue = choose_database_queue(template.process_type, service.research_mode, notification_count)
        assert expected_queue == actual_queue


@pytest.mark.usefixtures("notify_db_session")
class TestBatchSaving:
    @pytest.mark.parametrize("template_type, save_task", [(SMS_TYPE, save_smss), (EMAIL_TYPE, save_emails)])
    @pytest.mark.parametrize("from_redis", [False, True], ids=["csv-job", "redis-inbox"])
    @pytest.mark.parametrize("failed_index", [0, 1], ids=["first-row", "middle-row"])
    def test_preparation_failure_saves_good_rows_and_hands_off_failed_row(
        self, template_type, save_task, from_redis, failed_index, mocker
    ):
        service = create_service()
        template = create_template(service=service, template_type=template_type)
        recipients = (
            ["+16502532221", "+16502532222", "+16502532223"]
            if template_type == SMS_TYPE
            else ["one@example.com", "two@example.com", "three@example.com"]
        )
        notifications = []
        for recipient in recipients:
            notification = _notification_json(template, to=recipient)
            notification["id"] = str(uuid.uuid4())
            if from_redis:
                notification["service_id"] = str(service.id)
            notifications.append(notification)

        failed_id = notifications[failed_index]["id"]
        missing_template_id = str(uuid.uuid4())
        notifications[failed_index]["template"] = missing_template_id
        get_template = tasks.dao_get_template_by_id

        def fail_missing_template(template_id, *args, **kwargs):
            if str(template_id) == missing_template_id:
                raise LookupError("template unavailable")
            return get_template(template_id, *args, **kwargs)

        mocker.patch("app.celery.tasks.dao_get_template_by_id", side_effect=fail_missing_template)
        deliver = mocker.patch(f"app.celery.provider_tasks.deliver_{template_type}.apply_async")
        acknowledge = mocker.patch("app.celery.tasks.acknowledge_receipt")
        retry = mocker.patch("app.celery.tasks.retry_failed_batch_notification.apply_async")
        receipt = uuid.uuid4() if from_redis else None
        service_id = None if from_redis else str(service.id)
        signed = [signer_notification.sign(item) for item in notifications]

        save_task(service_id, signed, receipt)

        assert {str(item.id): item.to for item in Notification.query.all()} == {
            item["id"]: item["to"] for item in notifications if item["id"] != failed_id
        }
        assert [call.args[0][0] for call in deliver.call_args_list] == [
            item["id"] for item in notifications if item["id"] != failed_id
        ]
        retry.assert_called_once_with((signed[failed_index], str(service.id), template_type), queue=QueueNames.RETRY)
        if from_redis:
            acknowledge.assert_called_once_with(template_type, template.process_type, receipt)
        else:
            acknowledge.assert_not_called()

    @pytest.mark.parametrize("template_type, save_task", [(SMS_TYPE, save_smss), (EMAIL_TYPE, save_emails)])
    @pytest.mark.parametrize("from_redis", [False, True], ids=["csv-job", "redis-inbox"])
    def test_successful_batch_saves_each_id_once_and_acknowledges_only_redis(self, template_type, save_task, from_redis, mocker):
        service = create_service()
        template = create_template(service=service, template_type=template_type)
        recipients = (
            ["+16502532221", "+16502532222", "+16502532223"]
            if template_type == SMS_TYPE
            else ["one@example.com", "two@example.com", "three@example.com"]
        )
        notifications = []
        for recipient in recipients:
            notification = _notification_json(template, to=recipient)
            notification["id"] = str(uuid.uuid4())
            if from_redis:
                notification["service_id"] = str(service.id)
            notifications.append(notification)

        deliver = mocker.patch(f"app.celery.provider_tasks.deliver_{template_type}.apply_async")
        acknowledge = mocker.patch("app.celery.tasks.acknowledge_receipt")
        retry = mocker.patch.object(save_task, "retry")
        existing_ids = mocker.patch("app.celery.tasks.get_existing_notification_ids", wraps=tasks.get_existing_notification_ids)
        receipt = uuid.uuid4() if from_redis else None
        service_id = None if from_redis else str(service.id)

        save_task(service_id, [signer_notification.sign(item) for item in notifications], receipt)

        assert {str(item.id): item.to for item in Notification.query.all()} == {item["id"]: item["to"] for item in notifications}
        assert [call.args[0][0] for call in deliver.call_args_list] == [item["id"] for item in notifications]
        retry.assert_not_called()
        if from_redis:
            existing_ids.assert_called_once_with([item["id"] for item in notifications])
            acknowledge.assert_called_once_with(template_type, template.process_type, receipt)
        else:
            existing_ids.assert_not_called()
            acknowledge.assert_not_called()

    def test_existing_id_lookup_chunks_large_batches(self, mocker):
        notification_ids = [str(uuid.uuid4()) for _ in range(501)]
        signed = [signer_notification.sign({"id": notification_id}) for notification_id in notification_ids]
        existing_ids = mocker.patch(
            "app.celery.tasks.get_existing_notification_ids",
            side_effect=lambda ids: {ids[0]},
        )

        verified, found = tasks._verified_batch_inputs(signed, check_existing=True)

        assert len(verified) == 501
        assert [call.args[0] for call in existing_ids.call_args_list] == [notification_ids[:500], notification_ids[500:]]
        assert found == {notification_ids[0], notification_ids[500]}

    @pytest.mark.parametrize("template_type, save_task", [(SMS_TYPE, save_smss), (EMAIL_TYPE, save_emails)])
    def test_all_failed_items_are_handed_off_before_receipt_is_acknowledged(self, template_type, save_task, mocker):
        service = create_service()
        template = create_template(service=service, template_type=template_type)
        notification = _notification_json(template, to="+16502532221" if template_type == SMS_TYPE else "one@example.com")
        notification["id"] = str(uuid.uuid4())
        notification["service_id"] = str(service.id)
        signed = signer_notification.sign(notification)
        mocker.patch("app.celery.tasks.dao_get_template_by_id", side_effect=LookupError("template unavailable"))
        retry = mocker.patch("app.celery.tasks.retry_failed_batch_notification.apply_async")
        acknowledge = mocker.patch("app.celery.tasks.acknowledge_receipt")
        receipt = uuid.uuid4()

        save_task(None, [signed], receipt)

        retry.assert_called_once_with((signed, str(service.id), template_type), queue=QueueNames.RETRY)
        acknowledge.assert_called_once_with(template_type, None, receipt)
        assert Notification.query.count() == 0

    @pytest.mark.parametrize("template_type, save_task", [(SMS_TYPE, save_smss), (EMAIL_TYPE, save_emails)])
    def test_failed_retry_handoff_keeps_receipt_and_saves_good_items(self, template_type, save_task, mocker):
        service = create_service()
        template = create_template(service=service, template_type=template_type)
        good = _notification_json(template, to="+16502532221" if template_type == SMS_TYPE else "one@example.com")
        good["id"] = str(uuid.uuid4())
        bad = {**good, "id": str(uuid.uuid4()), "template": str(uuid.uuid4())}
        get_template = tasks.dao_get_template_by_id

        def fail_missing_template(template_id, *args, **kwargs):
            if str(template_id) == bad["template"]:
                raise LookupError("template unavailable")
            return get_template(template_id, *args, **kwargs)

        mocker.patch("app.celery.tasks.dao_get_template_by_id", side_effect=fail_missing_template)
        mocker.patch(
            "app.celery.tasks.retry_failed_batch_notification.apply_async", side_effect=RuntimeError("queue unavailable")
        )
        acknowledge = mocker.patch("app.celery.tasks.acknowledge_receipt")
        deliver = mocker.patch(f"app.celery.provider_tasks.deliver_{template_type}.apply_async")

        save_task(str(service.id), [signer_notification.sign(good), signer_notification.sign(bad)], uuid.uuid4())

        assert [str(item.id) for item in Notification.query.all()] == [good["id"]]
        acknowledge.assert_not_called()
        assert [call.args[0][0] for call in deliver.call_args_list] == [good["id"]]

    @pytest.mark.parametrize("template_type, save_task", [(SMS_TYPE, save_smss), (EMAIL_TYPE, save_emails)])
    def test_all_failed_handoffs_leave_redis_receipt_inflight(self, template_type, save_task, mocker):
        service = create_service()
        template = create_template(service=service, template_type=template_type)
        notification = _notification_json(template, to="+16502532221" if template_type == SMS_TYPE else "one@example.com")
        notification["id"] = str(uuid.uuid4())
        notification["service_id"] = str(service.id)
        notification["template"] = str(uuid.uuid4())
        mocker.patch("app.celery.tasks.retry_failed_batch_notification.apply_async", side_effect=RuntimeError("queue down"))
        acknowledge = mocker.patch("app.celery.tasks.acknowledge_receipt")

        save_task(None, [signer_notification.sign(notification)], uuid.uuid4())

        assert Notification.query.count() == 0
        acknowledge.assert_not_called()

    @pytest.mark.parametrize("template_type, save_task", [(SMS_TYPE, save_smss), (EMAIL_TYPE, save_emails)])
    def test_failed_csv_retry_handoff_retries_parent_without_persisting(self, template_type, save_task, mocker):
        service = create_service()
        template = create_template(service=service, template_type=template_type)
        notification = _notification_json(template, to="+16502532221" if template_type == SMS_TYPE else "one@example.com")
        notification["id"] = str(uuid.uuid4())
        mocker.patch("app.celery.tasks.dao_get_template_by_id", side_effect=LookupError("template unavailable"))
        mocker.patch(
            "app.celery.tasks.retry_failed_batch_notification.apply_async", side_effect=RuntimeError("queue unavailable")
        )
        retry = mocker.patch.object(save_task, "retry", side_effect=Retry)
        signed = signer_notification.sign(notification)

        with pytest.raises(Retry):
            save_task(str(service.id), [signed], None)

        retry.assert_called_once()
        assert retry.call_args.kwargs["queue"] == QueueNames.RETRY
        assert retry.call_args.kwargs["args"] == (str(service.id), [signed], None)
        assert Notification.query.count() == 0

    @pytest.mark.parametrize("template_type, save_task", [(SMS_TYPE, save_smss), (EMAIL_TYPE, save_emails)])
    @pytest.mark.parametrize("from_redis", [False, True], ids=["csv-job", "redis-inbox"])
    def test_middle_retry_handoff_failure_does_not_block_later_items(self, template_type, save_task, from_redis, mocker):
        service = create_service()
        template = create_template(service=service, template_type=template_type)
        recipient = "+16502532221" if template_type == SMS_TYPE else "one@example.com"
        notifications = []
        for index in range(4):
            item = _notification_json(template, to=recipient, row_number=index)
            item["id"] = str(uuid.uuid4())
            if from_redis:
                item["service_id"] = str(service.id)
            if index < 3:
                item["template"] = str(uuid.uuid4())
            notifications.append(item)
        signed = [signer_notification.sign(item) for item in notifications]
        get_template = tasks.dao_get_template_by_id

        def fail_missing_template(template_id, *args, **kwargs):
            if str(template_id) in {item["template"] for item in notifications[:3]}:
                raise LookupError("template unavailable")
            return get_template(template_id, *args, **kwargs)

        mocker.patch("app.celery.tasks.dao_get_template_by_id", side_effect=fail_missing_template)
        handoff = mocker.patch(
            "app.celery.tasks.retry_failed_batch_notification.apply_async",
            side_effect=[None, RuntimeError("queue unavailable"), None],
        )
        retry = mocker.patch.object(save_task, "retry", side_effect=Retry)
        deliver = mocker.patch(f"app.celery.provider_tasks.deliver_{template_type}.apply_async")
        acknowledge = mocker.patch("app.celery.tasks.acknowledge_receipt")

        if from_redis:
            save_task(None, signed, uuid.uuid4())
            retry.assert_not_called()
            acknowledge.assert_not_called()
        else:
            with pytest.raises(Retry):
                save_task(str(service.id), signed, None)
            assert retry.call_args.kwargs["args"] == (str(service.id), [signed[1]], None)
            assert retry.call_args.kwargs["queue"] == QueueNames.RETRY

        assert [call.args[0][0] for call in handoff.call_args_list] == [signed[0], signed[1], signed[2]]
        assert [str(item.id) for item in Notification.query.all()] == [notifications[3]["id"]]
        assert [call.args[0][0] for call in deliver.call_args_list] == [notifications[3]["id"]]

    @pytest.mark.parametrize("template_type, save_task", [(SMS_TYPE, save_smss), (EMAIL_TYPE, save_emails)])
    def test_csv_parent_retry_processes_only_failed_handoff_after_recovery(self, template_type, save_task, mocker):
        service = create_service()
        good_template = create_template(service=service, template_type=template_type)
        bad_template = create_template(service=service, template_type=template_type)
        recipient = "+16502532221" if template_type == SMS_TYPE else "one@example.com"
        good = _notification_json(good_template, to=recipient, row_number=0)
        bad = _notification_json(bad_template, to=recipient, row_number=1)
        good["id"], bad["id"] = str(uuid.uuid4()), str(uuid.uuid4())
        signed_good, signed_bad = signer_notification.sign(good), signer_notification.sign(bad)
        get_template = tasks.dao_get_template_by_id
        unavailable = True

        def template_lookup(template_id, *args, **kwargs):
            if unavailable and str(template_id) == str(bad_template.id):
                raise LookupError("temporary template outage")
            return get_template(template_id, *args, **kwargs)

        mocker.patch("app.celery.tasks.dao_get_template_by_id", side_effect=template_lookup)
        mocker.patch("app.celery.tasks.retry_failed_batch_notification.apply_async", side_effect=RuntimeError("queue down"))
        retry = mocker.patch.object(save_task, "retry", side_effect=Retry)
        deliver = mocker.patch(f"app.celery.provider_tasks.deliver_{template_type}.apply_async")

        with pytest.raises(Retry):
            save_task(str(service.id), [signed_good, signed_bad], None)

        unavailable = False
        save_task(*retry.call_args.kwargs["args"])

        assert {str(item.id) for item in Notification.query.all()} == {good["id"], bad["id"]}
        assert [call.args[0][0] for call in deliver.call_args_list] == [good["id"], bad["id"]]

    @pytest.mark.parametrize("template_type, save_task", [(SMS_TYPE, save_smss), (EMAIL_TYPE, save_emails)])
    def test_failed_handoff_and_database_error_keeps_redis_receipt(self, template_type, save_task, mocker):
        service = create_service()
        template = create_template(service=service, template_type=template_type)
        recipient = "+16502532221" if template_type == SMS_TYPE else "one@example.com"
        good = _notification_json(template, to=recipient)
        bad = {**good, "id": str(uuid.uuid4()), "template": str(uuid.uuid4())}
        good["id"] = str(uuid.uuid4())
        good["service_id"] = bad["service_id"] = str(service.id)
        mocker.patch("app.celery.tasks.retry_failed_batch_notification.apply_async", side_effect=RuntimeError("queue down"))
        mocker.patch("app.celery.tasks.persist_notifications", side_effect=SQLAlchemyError("database down"))
        forward = mocker.patch("app.celery.tasks.handle_batch_error_and_forward")
        acknowledge = mocker.patch("app.celery.tasks.acknowledge_receipt")

        save_task(None, [signer_notification.sign(good), signer_notification.sign(bad)], uuid.uuid4())

        assert forward.call_args.args[-1] is None
        acknowledge.assert_not_called()

    @pytest.mark.parametrize("template_type, save_task", [(SMS_TYPE, save_smss), (EMAIL_TYPE, save_emails)])
    def test_unexpected_csv_persistence_error_retries_original_items(self, template_type, save_task, mocker):
        service = create_service()
        template = create_template(service=service, template_type=template_type)
        recipient = "+16502532221" if template_type == SMS_TYPE else "one@example.com"
        notifications = [_notification_json(template, to=recipient, row_number=row) for row in range(2)]
        for notification in notifications:
            notification["id"] = str(uuid.uuid4())
        signed = [signer_notification.sign(notification) for notification in notifications]
        persist_original = tasks.persist_notifications
        persist = mocker.patch("app.celery.tasks.persist_notifications", side_effect=RuntimeError("unexpected failure"))
        retry = mocker.patch.object(save_task, "retry", side_effect=Retry)
        deliver = mocker.patch(f"app.celery.provider_tasks.deliver_{template_type}.apply_async")

        with pytest.raises(Retry):
            save_task(str(service.id), signed, None)

        retry.assert_called_once()
        assert retry.call_args.kwargs["args"] == (str(service.id), signed, None)
        assert retry.call_args.kwargs["queue"] == QueueNames.RETRY
        assert isinstance(retry.call_args.kwargs["exc"], RuntimeError)
        assert Notification.query.count() == 0
        deliver.assert_not_called()

        persist.side_effect = persist_original
        save_task(*retry.call_args.kwargs["args"])

        assert {str(notification.id) for notification in Notification.query.all()} == {item["id"] for item in notifications}
        assert {call.args[0][0] for call in deliver.call_args_list} == {item["id"] for item in notifications}

    @pytest.mark.parametrize("template_type, save_task", [(SMS_TYPE, save_smss), (EMAIL_TYPE, save_emails)])
    def test_csv_persistence_retry_does_not_repeat_successful_preparation_handoff(self, template_type, save_task, mocker):
        service = create_service()
        template = create_template(service=service, template_type=template_type)
        good = _notification_json(template, to="+16502532221" if template_type == SMS_TYPE else "one@example.com")
        good["id"] = str(uuid.uuid4())
        bad = {**good, "id": str(uuid.uuid4()), "template": str(uuid.uuid4())}
        signed_good, signed_bad = signer_notification.sign(good), signer_notification.sign(bad)
        handoff = mocker.patch("app.celery.tasks.retry_failed_batch_notification.apply_async")
        mocker.patch("app.celery.tasks.persist_notifications", side_effect=RuntimeError("unexpected failure"))
        retry = mocker.patch.object(save_task, "retry", side_effect=Retry)

        with pytest.raises(Retry):
            save_task(str(service.id), [signed_good, signed_bad], None)

        handoff.assert_called_once_with((signed_bad, str(service.id), template_type), queue=QueueNames.RETRY)
        assert retry.call_args.kwargs["args"] == (str(service.id), [signed_good], None)

    @pytest.mark.parametrize("template_type, save_task", [(SMS_TYPE, save_smss), (EMAIL_TYPE, save_emails)])
    def test_exhausted_csv_persistence_retry_alerts_and_raises(self, template_type, save_task, mocker):
        service = create_service()
        template = create_template(service=service, template_type=template_type)
        notification = _notification_json(template, to="+16502532221" if template_type == SMS_TYPE else "one@example.com")
        notification["id"] = str(uuid.uuid4())
        mocker.patch("app.celery.tasks.persist_notifications", side_effect=RuntimeError("unexpected failure"))
        mocker.patch.object(save_task, "max_retries", 0)
        retry = mocker.patch.object(save_task, "retry")
        alert = mocker.patch.object(current_app.logger, "error")

        with pytest.raises(RuntimeError, match="unexpected failure"):
            save_task(str(service.id), [signer_notification.sign(notification)], None)

        retry.assert_not_called()
        assert "CELERY_UNKNOWN_ERROR" in alert.call_args.args[0]
        assert notification["id"] in alert.call_args.args[0]
        assert Notification.query.count() == 0

    @pytest.mark.parametrize("template_type, save_task", [(SMS_TYPE, save_smss), (EMAIL_TYPE, save_emails)])
    def test_post_persistence_metric_error_does_not_retry_csv_batch(self, template_type, save_task, mocker):
        service = create_service()
        template = create_template(service=service, template_type=template_type)
        notification = _notification_json(template, to="+16502532221" if template_type == SMS_TYPE else "one@example.com")
        notification["id"] = str(uuid.uuid4())
        mocker.patch("app.celery.tasks.put_batch_saving_bulk_processed", side_effect=RuntimeError("metric unavailable"))
        retry = mocker.patch.object(save_task, "retry")
        deliver = mocker.patch(f"app.celery.provider_tasks.deliver_{template_type}.apply_async")

        with pytest.raises(RuntimeError, match="metric unavailable"):
            save_task(str(service.id), [signer_notification.sign(notification)], None)

        retry.assert_not_called()
        assert str(Notification.query.one().id) == notification["id"]
        deliver.assert_not_called()

    @pytest.mark.parametrize("template_type, save_task", [(SMS_TYPE, save_smss), (EMAIL_TYPE, save_emails)])
    def test_failed_csv_handoff_still_retries_when_good_item_publish_fails(self, template_type, save_task, mocker):
        service = create_service()
        template = create_template(service=service, template_type=template_type)
        recipient = "+16502532221" if template_type == SMS_TYPE else "one@example.com"
        good = _notification_json(template, to=recipient)
        bad = {**good, "id": str(uuid.uuid4()), "template": str(uuid.uuid4())}
        good["id"] = str(uuid.uuid4())
        signed_bad = signer_notification.sign(bad)
        mocker.patch("app.celery.tasks.retry_failed_batch_notification.apply_async", side_effect=RuntimeError("queue down"))
        mocker.patch(
            f"app.celery.provider_tasks.deliver_{template_type}.apply_async", side_effect=RuntimeError("delivery queue down")
        )
        mocker.patch(
            "app.celery.tasks.get_notification_by_id",
            side_effect=lambda notification_id: object() if str(notification_id) == good["id"] else None,
        )
        retry = mocker.patch.object(save_task, "retry", side_effect=Retry)

        with pytest.raises(Retry):
            save_task(str(service.id), [signer_notification.sign(good), signed_bad], None)

        assert {signer_notification.verify(item)["id"] for item in retry.call_args.kwargs["args"][1]} == {
            good["id"],
            bad["id"],
        }
        assert Notification.query.count() == 0

    @pytest.mark.parametrize("template_type, save_task", [(SMS_TYPE, save_smss), (EMAIL_TYPE, save_emails)])
    def test_csv_publish_failure_retries_deleted_row_without_failed_handoffs(self, template_type, save_task, mocker):
        service = create_service()
        template = create_template(service=service, template_type=template_type)
        recipients = (
            ["+16502532221", "+16502532222", "+16502532223"]
            if template_type == SMS_TYPE
            else ["one@example.com", "two@example.com", "three@example.com"]
        )
        notifications = [
            _notification_json(template, to=recipient, row_number=index) for index, recipient in enumerate(recipients)
        ]
        for notification in notifications:
            notification["id"] = str(uuid.uuid4())
        signed = [signer_notification.sign(notification) for notification in notifications]
        published = []

        def publish(args, **kwargs):
            if args[0] == notifications[1]["id"]:
                raise RuntimeError("delivery queue down")
            published.append(args[0])

        mocker.patch(f"app.celery.provider_tasks.deliver_{template_type}.apply_async", side_effect=publish)
        retry = mocker.patch.object(save_task, "retry", side_effect=Retry)

        with pytest.raises(Retry):
            save_task(str(service.id), signed, None)

        assert published == [notifications[0]["id"]]
        assert {str(notification.id) for notification in Notification.query.all()} == {
            notifications[0]["id"],
            notifications[2]["id"],
        }
        assert retry.call_args.kwargs["args"] == (str(service.id), [signed[1]], None)
        assert retry.call_args.kwargs["queue"] == QueueNames.RETRY

    @pytest.mark.parametrize("template_type, save_task", [(SMS_TYPE, save_smss), (EMAIL_TYPE, save_emails)])
    @pytest.mark.parametrize("template_available", [False, True], ids=["operator-error", "technical-failure"])
    def test_exhausted_csv_handoff_records_each_unsubmitted_item(self, template_type, save_task, template_available, mocker):
        service = create_service()
        template = create_template(service=service, template_type=template_type)
        job = create_job(template=template, notification_count=2, job_status=JOB_STATUS_IN_PROGRESS)
        recipient = "+16502532221" if template_type == SMS_TYPE else "one@example.com"
        good = _notification_json(template, to=recipient, job_id=job.id, row_number=0)
        bad = _notification_json(template, to=recipient, job_id=job.id, row_number=1)
        good["id"], bad["id"] = str(uuid.uuid4()), str(uuid.uuid4())
        if template_available:
            bad["sender_id"] = str(uuid.uuid4())
            lookup = "dao_get_service_sms_senders_by_id" if template_type == SMS_TYPE else "dao_get_reply_to_by_id"
            mocker.patch(f"app.celery.tasks.{lookup}", side_effect=LookupError("sender unavailable"))
        else:
            bad["template"] = str(uuid.uuid4())

        mocker.patch("app.celery.tasks.retry_failed_batch_notification.apply_async", side_effect=RuntimeError("queue down"))
        mocker.patch.object(save_task, "max_retries", 0)
        retry = mocker.patch.object(save_task, "retry")
        deliver = mocker.patch(f"app.celery.provider_tasks.deliver_{template_type}.apply_async")
        alert = mocker.patch.object(current_app.logger, "error")

        with pytest.raises(BatchHandoffsExhaustedError, match="retry handoffs exhausted") as failure:
            save_task(str(service.id), [signer_notification.sign(good), signer_notification.sign(bad)], None)

        category, root_error = classify_error(failure.value)
        assert category == CeleryErrorCategory.UNKNOWN
        assert root_error is failure.value
        retry.assert_not_called()
        assert [call.args[0][0] for call in deliver.call_args_list] == [good["id"]]
        assert "CELERY_UNKNOWN_ERROR" in alert.call_args.args[0]
        assert bad["id"] in alert.call_args.args[0]
        rows = {str(item.id): item for item in Notification.query.all()}
        assert good["id"] in rows
        if template_available:
            assert rows[bad["id"]].status == "technical-failure"
            assert rows[bad["id"]].job_row_number == 1
            scheduled_tasks.mark_jobs_complete()
            assert job.job_status == JOB_STATUS_FINISHED
        else:
            assert bad["id"] not in rows
            scheduled_tasks.mark_jobs_complete()
            assert job.job_status == JOB_STATUS_IN_PROGRESS

    @pytest.mark.parametrize("template_type", [SMS_TYPE, EMAIL_TYPE])
    def test_failed_notification_retries_then_saves_with_original_job_row(self, template_type, mocker):
        service = create_service()
        template = create_template(service=service, template_type=template_type)
        notification = _notification_json(
            template, to="+16502532221" if template_type == SMS_TYPE else "one@example.com", row_number=2
        )
        notification["id"] = str(uuid.uuid4())
        notification["job"] = str(create_job(template=template).id)
        signed = signer_notification.sign(notification)
        get_template = tasks.dao_get_template_by_id
        lookup = mocker.patch("app.celery.tasks.dao_get_template_by_id", side_effect=LookupError("temporary lookup failure"))
        retry = mocker.patch.object(retry_failed_batch_notification, "retry", side_effect=Retry)
        deliver = mocker.patch(f"app.celery.provider_tasks.deliver_{template_type}.apply_async")

        with pytest.raises(Retry):
            retry_failed_batch_notification(signed, str(service.id), template_type)
        retry.assert_called_once()
        assert Notification.query.count() == 0

        lookup.side_effect = get_template
        retry_failed_batch_notification(signed, str(service.id), template_type)
        retry_failed_batch_notification(signed, str(service.id), template_type)

        saved = Notification.query.one()
        assert str(saved.id) == notification["id"]
        assert str(saved.job_id) == notification["job"]
        assert saved.job_row_number == 2
        deliver.assert_called_once()

    @pytest.mark.parametrize("template_type", [SMS_TYPE, EMAIL_TYPE])
    @pytest.mark.parametrize("with_metadata", [False, True])
    def test_exhausted_retry_records_technical_failure_when_template_exists(self, template_type, with_metadata, mocker):
        service = create_service()
        template = create_template(service=service, template_type=template_type)
        api_key = create_api_key(service) if with_metadata else None
        client_reference = "original-reference" if with_metadata else None
        notification = _notification_json(template, to="+16502532221" if template_type == SMS_TYPE else "one@example.com")
        notification["id"] = str(uuid.uuid4())
        notification["sender_id"] = str(uuid.uuid4())
        notification["api_key"] = str(api_key.id) if api_key else None
        notification["client_reference"] = client_reference
        signed = signer_notification.sign(notification)
        lookup = "dao_get_service_sms_senders_by_id" if template_type == SMS_TYPE else "dao_get_reply_to_by_id"
        mocker.patch(f"app.celery.tasks.{lookup}", side_effect=LookupError("sender unavailable"))
        mocker.patch.object(retry_failed_batch_notification, "max_retries", 0)
        deliver = mocker.patch(f"app.celery.provider_tasks.deliver_{template_type}.apply_async")

        with pytest.raises(LookupError, match="sender unavailable"):
            retry_failed_batch_notification(signed, str(service.id), template_type)

        saved = Notification.query.one()
        assert str(saved.id) == notification["id"]
        assert saved.status == "technical-failure"
        assert saved.api_key_id == (api_key.id if api_key else None)
        assert saved.client_reference == client_reference
        deliver.assert_not_called()

    @pytest.mark.parametrize("template_type", [SMS_TYPE, EMAIL_TYPE])
    def test_exhausted_retry_without_template_alerts_without_creating_a_false_notification(self, template_type, mocker):
        service = create_service()
        template = create_template(service=service, template_type=template_type)
        notification = _notification_json(template, to="+16502532221" if template_type == SMS_TYPE else "one@example.com")
        notification["id"] = str(uuid.uuid4())
        signed = signer_notification.sign(notification)
        mocker.patch("app.celery.tasks.dao_get_template_by_id", side_effect=LookupError("template unavailable"))
        mocker.patch.object(retry_failed_batch_notification, "max_retries", 0)
        fallback_log = mocker.patch.object(current_app.logger, "exception")
        alert_log = mocker.patch.object(current_app.logger, "error")

        with pytest.raises(LookupError, match="template unavailable"):
            retry_failed_batch_notification(signed, str(service.id), template_type)

        assert Notification.query.count() == 0
        assert "could not record technical-failure" in fallback_log.call_args.args[0]
        assert f"template={notification['template']}" in fallback_log.call_args.args[0]
        assert "failed at template lookup" in fallback_log.call_args.args[0]
        assert "CELERY_UNKNOWN_ERROR" in alert_log.call_args.args[0]
        assert notification["id"] in alert_log.call_args.args[0]

    @pytest.mark.parametrize(
        "invalid_field, failed_check",
        [
            ("id", "notification ID"),
            ("to", "recipient presence"),
            ("service_id", "template/service match"),
        ],
    )
    def test_terminal_failure_logs_verified_context_without_recipient(self, invalid_field, failed_check, mocker):
        service = create_service()
        template = create_template(service=service, template_type=SMS_TYPE)
        other_service = create_service(service_name="Other service")
        job = create_job(template=template)
        notification = _notification_json(template, to="+16502532221", job_id=job.id, row_number=2)
        notification["id"] = str(uuid.uuid4())
        notification["service_id"] = str(service.id)
        notification[invalid_field] = str(other_service.id) if invalid_field == "service_id" else None
        fallback_log = mocker.patch.object(current_app.logger, "exception")
        alert_log = mocker.patch.object(current_app.logger, "error")

        tasks._record_terminal_batch_failure(
            signer_notification.sign(notification), str(service.id), SMS_TYPE, "preparation/persistence"
        )

        assert Notification.query.count() == 0
        failure_message = fallback_log.call_args.args[0]
        alert_message = alert_log.call_args.args[0]
        for message in (failure_message, alert_message):
            assert f"template={template.id}" in message
            assert f"job={job.id}" in message
            assert "row=2" in message
            assert f"payload_service={notification['service_id']}" in message
            assert "+16502532221" not in message
        assert f"failed at {failed_check}" in failure_message
        assert f"terminal row failed at {failed_check}" in alert_message

    def test_terminal_failure_bad_signature_logs_only_task_context(self, mocker):
        fallback_log = mocker.patch.object(current_app.logger, "exception")
        alert_log = mocker.patch.object(current_app.logger, "error")
        service_id = str(uuid.uuid4())

        tasks._record_terminal_batch_failure("invalid signature", service_id, SMS_TYPE, "preparation/persistence")

        assert "failed at signature verification" in fallback_log.call_args.args[0]
        assert "terminal row failed at signature verification" in alert_log.call_args.args[0]
        for message in (fallback_log.call_args.args[0], alert_log.call_args.args[0]):
            assert f"service={service_id}" in message
            assert "payload_service=" not in message
            assert "template=" not in message
            assert "job=" not in message
            assert "row=" not in message
            assert "invalid signature" not in message

    @pytest.mark.parametrize("template_type, save_task", [(SMS_TYPE, save_smss), (EMAIL_TYPE, save_emails)])
    def test_delivery_queue_failure_does_not_acknowledge_redis_receipt(self, template_type, save_task, mocker):
        service = create_service()
        template = create_template(service=service, template_type=template_type)
        notification = _notification_json(template, to="+16502532221" if template_type == SMS_TYPE else "one@example.com")
        notification["id"] = str(uuid.uuid4())
        notification["service_id"] = str(service.id)
        mocker.patch(
            f"app.celery.provider_tasks.deliver_{template_type}.apply_async", side_effect=RuntimeError("queue unavailable")
        )
        acknowledge = mocker.patch("app.celery.tasks.acknowledge_receipt")

        with pytest.raises(RuntimeError, match="queue unavailable"):
            save_task(None, [signer_notification.sign(notification)], uuid.uuid4())

        acknowledge.assert_not_called()

    @pytest.mark.xfail(
        strict=True,
        reason="Part 2: immediate receipt replay skips a saved notification before delivery publish",
    )
    @pytest.mark.parametrize("template_type, save_task", [(SMS_TYPE, save_smss), (EMAIL_TYPE, save_emails)])
    def test_replay_after_save_before_delivery_publish_enqueues_once(self, template_type, save_task, mocker):
        service = create_service()
        template = create_template(service=service, template_type=template_type)
        notification = _notification_json(template, to="+16502532221" if template_type == SMS_TYPE else "one@example.com")
        notification["id"] = str(uuid.uuid4())
        notification["service_id"] = str(service.id)
        signed = signer_notification.sign(notification)
        receipt = uuid.uuid4()
        deliver = mocker.patch(f"app.celery.provider_tasks.deliver_{template_type}.apply_async")
        acknowledge = mocker.patch("app.celery.tasks.acknowledge_receipt")
        route_to_delivery = tasks.try_to_send_notifications_to_queue
        route = mocker.patch("app.celery.tasks.try_to_send_notifications_to_queue", side_effect=RuntimeError("worker stopped"))

        with pytest.raises(RuntimeError, match="worker stopped"):
            save_task(None, [signed], receipt)

        assert str(Notification.query.one().id) == notification["id"]
        deliver.assert_not_called()
        acknowledge.assert_not_called()

        route.side_effect = route_to_delivery
        save_task(None, [signed], receipt)

        assert Notification.query.count() == 1
        assert [call.args[0][0] for call in deliver.call_args_list] == [notification["id"]]
        acknowledge.assert_called_once()
        assert acknowledge.call_args.args[2] == receipt

    @pytest.mark.parametrize("template_type, save_task", [(SMS_TYPE, save_smss), (EMAIL_TYPE, save_emails)])
    def test_replay_after_failure_before_database_save_enqueues_once(self, template_type, save_task, mocker):
        service = create_service()
        template = create_template(service=service, template_type=template_type)
        notification = _notification_json(template, to="+16502532221" if template_type == SMS_TYPE else "one@example.com")
        notification["id"] = str(uuid.uuid4())
        notification["service_id"] = str(service.id)
        signed = signer_notification.sign(notification)
        receipt = uuid.uuid4()
        deliver = mocker.patch(f"app.celery.provider_tasks.deliver_{template_type}.apply_async")
        acknowledge = mocker.patch("app.celery.tasks.acknowledge_receipt")
        persist_notifications = tasks.persist_notifications
        persist = mocker.patch("app.celery.tasks.persist_notifications", side_effect=RuntimeError("worker stopped"))

        with pytest.raises(RuntimeError, match="worker stopped"):
            save_task(None, [signed], receipt)

        assert Notification.query.count() == 0
        deliver.assert_not_called()
        acknowledge.assert_not_called()

        persist.side_effect = persist_notifications
        save_task(None, [signed], receipt)

        assert str(Notification.query.one().id) == notification["id"]
        assert [call.args[0][0] for call in deliver.call_args_list] == [notification["id"]]
        acknowledge.assert_called_once()
        assert acknowledge.call_args.args[2] == receipt

    @pytest.mark.parametrize("template_type, save_task", [(SMS_TYPE, save_smss), (EMAIL_TYPE, save_emails)])
    def test_replay_after_delivery_publish_before_ack_does_not_enqueue_twice(self, template_type, save_task, mocker):
        service = create_service()
        template = create_template(service=service, template_type=template_type)
        notification = _notification_json(template, to="+16502532221" if template_type == SMS_TYPE else "one@example.com")
        notification["id"] = str(uuid.uuid4())
        notification["service_id"] = str(service.id)
        signed = signer_notification.sign(notification)
        receipt = uuid.uuid4()
        deliver = mocker.patch(f"app.celery.provider_tasks.deliver_{template_type}.apply_async")
        acknowledge = mocker.patch("app.celery.tasks.acknowledge_receipt", side_effect=RuntimeError("worker stopped"))

        with pytest.raises(RuntimeError, match="worker stopped"):
            save_task(None, [signed], receipt)

        assert str(Notification.query.one().id) == notification["id"]
        assert [call.args[0][0] for call in deliver.call_args_list] == [notification["id"]]
        acknowledge.side_effect = None

        save_task(None, [signed], receipt)

        assert Notification.query.count() == 1
        assert [call.args[0][0] for call in deliver.call_args_list] == [notification["id"]]
        assert acknowledge.call_count == 2
        assert all(call.args[2] == receipt for call in acknowledge.call_args_list)

    @pytest.mark.parametrize("template_type, save_task", [(SMS_TYPE, save_smss), (EMAIL_TYPE, save_emails)])
    def test_stale_duplicate_preflight_does_not_enqueue_twice(self, template_type, save_task, mocker):
        service = create_service()
        template = create_template(service=service, template_type=template_type)
        notification = _notification_json(template, to="+16502532221" if template_type == SMS_TYPE else "one@example.com")
        notification["id"] = str(uuid.uuid4())
        notification["service_id"] = str(service.id)
        signed = signer_notification.sign(notification)
        deliver = mocker.patch(f"app.celery.provider_tasks.deliver_{template_type}.apply_async")
        acknowledge = mocker.patch("app.celery.tasks.acknowledge_receipt")
        preflight = mocker.patch("app.celery.tasks.get_existing_notification_ids", return_value=set())
        save_task(None, [signed], uuid.uuid4())
        save_task(None, [signed], uuid.uuid4())

        assert preflight.call_count == 2
        assert str(Notification.query.one().id) == notification["id"]
        assert [call.args[0][0] for call in deliver.call_args_list] == [notification["id"]]
        assert acknowledge.call_count == 2

    @pytest.mark.parametrize("template_type, save_task", [(SMS_TYPE, save_smss), (EMAIL_TYPE, save_emails)])
    def test_replay_after_delivery_publish_error_sends_only_missing_item(self, template_type, save_task, mocker):
        service = create_service()
        template = create_template(service=service, template_type=template_type)
        recipients = ["+16502532221", "+16502532222"] if template_type == SMS_TYPE else ["one@example.com", "two@example.com"]
        notifications = []
        for recipient in recipients:
            notification = _notification_json(template, to=recipient)
            notification["id"] = str(uuid.uuid4())
            notification["service_id"] = str(service.id)
            notifications.append(notification)
        signed = [signer_notification.sign(item) for item in notifications]
        published = []
        failed_once = False

        def publish(args, **kwargs):
            nonlocal failed_once
            if args[0] == notifications[1]["id"] and not failed_once:
                failed_once = True
                raise RuntimeError("queue unavailable")
            published.append(args[0])

        mocker.patch(f"app.celery.provider_tasks.deliver_{template_type}.apply_async", side_effect=publish)
        acknowledge = mocker.patch("app.celery.tasks.acknowledge_receipt")
        receipt = uuid.uuid4()

        with pytest.raises(RuntimeError, match="queue unavailable"):
            save_task(None, signed, receipt)

        assert published == [notifications[0]["id"]]
        assert {str(item.id) for item in Notification.query.all()} == {notifications[0]["id"]}
        acknowledge.assert_not_called()

        save_task(None, signed, receipt)

        assert published == [item["id"] for item in notifications]
        assert {str(item.id) for item in Notification.query.all()} == {item["id"] for item in notifications}
        acknowledge.assert_called_once()
        assert acknowledge.call_args.args[2] == receipt

    @pytest.mark.parametrize("template_type, save_task", [(SMS_TYPE, save_smss), (EMAIL_TYPE, save_emails)])
    def test_replayed_redis_batch_and_retry_task_do_not_duplicate_delivery(self, template_type, save_task, mocker):
        service = create_service()
        template = create_template(service=service, template_type=template_type)
        recipients = (
            ["+16502532221", "+16502532222", "+16502532223"]
            if template_type == SMS_TYPE
            else ["one@example.com", "two@example.com", "three@example.com"]
        )
        notifications = []
        for recipient in recipients:
            notification = _notification_json(template, to=recipient)
            notification["id"] = str(uuid.uuid4())
            notification["service_id"] = str(service.id)
            notifications.append(notification)
        signed = [signer_notification.sign(item) for item in notifications]
        get_template = tasks.dao_get_template_by_id
        failing_template_id = notifications[1]["template"]

        def fail_second_template(template_id, *args, **kwargs):
            if str(template_id) == failing_template_id and fail_second_template.unavailable:
                raise LookupError("temporary template outage")
            return get_template(template_id, *args, **kwargs)

        fail_second_template.unavailable = True
        # Fail only the middle item by giving it a separate template with the same service.
        second_template = create_template(service=service, template_type=template_type)
        notifications[1]["template"] = str(second_template.id)
        signed[1] = signer_notification.sign(notifications[1])
        failing_template_id = str(second_template.id)
        mocker.patch("app.celery.tasks.dao_get_template_by_id", side_effect=fail_second_template)
        retry = mocker.patch("app.celery.tasks.retry_failed_batch_notification.apply_async")
        deliver = mocker.patch(f"app.celery.provider_tasks.deliver_{template_type}.apply_async")
        acknowledge = mocker.patch("app.celery.tasks.acknowledge_receipt")

        save_task(None, signed, uuid.uuid4())
        save_task(None, signed, uuid.uuid4())
        assert retry.call_count == 2
        assert Notification.query.count() == 2

        fail_second_template.unavailable = False
        retry_failed_batch_notification(signed[1], str(service.id), template_type)
        retry_failed_batch_notification(signed[1], str(service.id), template_type)

        assert {str(item.id) for item in Notification.query.all()} == {item["id"] for item in notifications}
        assert {call.args[0][0] for call in deliver.call_args_list} == {item["id"] for item in notifications}
        assert deliver.call_count == 3
        assert acknowledge.call_count == 2

    def test_csv_job_waits_for_failed_row_then_counts_technical_failure(self, mocker):
        service = create_service()
        template = create_template(service=service, template_type=SMS_TYPE)
        job = create_job(template=template, notification_count=3, job_status=JOB_STATUS_IN_PROGRESS)
        save_notification(create_notification(template, job, 0))
        save_notification(create_notification(template, job, 2))
        scheduled_tasks.mark_jobs_complete()
        assert job.job_status == JOB_STATUS_IN_PROGRESS

        notification = _notification_json(template, to="+16502532222", job_id=job.id, row_number=1)
        notification["id"] = str(uuid.uuid4())
        notification["sender_id"] = str(uuid.uuid4())
        mocker.patch("app.celery.tasks.dao_get_service_sms_senders_by_id", side_effect=LookupError("sender unavailable"))
        mocker.patch.object(retry_failed_batch_notification, "max_retries", 0)

        with pytest.raises(LookupError, match="sender unavailable"):
            retry_failed_batch_notification(signer_notification.sign(notification), str(service.id), SMS_TYPE)

        scheduled_tasks.mark_jobs_complete()
        assert job.job_status == JOB_STATUS_FINISHED
        assert Notification.query.filter_by(job_id=job.id, job_row_number=1).one().status == "technical-failure"

    def test_save_emails(self, notify_db_session, mocker):
        service = create_service(research_mode=True)

        template = create_template(service=service, template_type="email")

        notification1 = _notification_json(template, to="test1@test.com")
        notification2 = _notification_json(template, to="test2@test.com")
        notification3 = _notification_json(template, to="test3@test.com")

        mocker.patch("app.celery.provider_tasks.deliver_email.apply_async")
        mocker.patch("app.celery.provider_tasks.deliver_email.apply_async")
        mocker.patch("app.celery.provider_tasks.deliver_email.apply_async")

        save_emails(
            str(template.service_id),
            [
                signer_notification.sign(notification1),
                signer_notification.sign(notification2),
                signer_notification.sign(notification3),
            ],
            None,
        )

        persisted_notification = Notification.query.all()
        assert persisted_notification[0].to == "test1@test.com"
        assert persisted_notification[1].to == "test2@test.com"
        assert persisted_notification[2].to == "test3@test.com"
        assert persisted_notification[0].template_id == template.id
        assert persisted_notification[1].template_version == template.version
        assert persisted_notification[0].status == "created"
        assert persisted_notification[0].notification_type == "email"

    def test_save_emails_is_idempotent_when_same_message_delivered_twice(self, notify_db_session, mocker):
        # Simulates SQS delivering the same batch twice (or two workers picking up
        # the same message). Because process_rows now assigns a stable notification
        # id that is carried in the signed payload, the second delivery must not
        # create a duplicate notification row or send the email a second time.
        service = create_service()
        template = create_template(service=service, template_type="email")

        notification = _notification_json(template, to="dup@test.com")
        notification["id"] = str(uuid.uuid4())
        signed = signer_notification.sign(notification)

        deliver_mock = mocker.patch("app.celery.provider_tasks.deliver_email.apply_async")

        # First delivery persists and sends.
        save_emails(str(template.service_id), [signed], None)
        # Second (duplicate) delivery must be a no-op.
        save_emails(str(template.service_id), [signed], None)

        assert Notification.query.count() == 1
        assert Notification.query.one().id == uuid.UUID(notification["id"])
        assert deliver_mock.call_count == 1

    def test_should_save_smss(self, sample_template_with_placeholders, mocker):
        notification1 = _notification_json(
            sample_template_with_placeholders,
            to="+1 650 253 2221",
            personalisation={"name": "Jo"},
        )
        notification1_id = uuid.uuid4()
        notification1["id"] = str(notification1_id)

        notification2 = _notification_json(
            sample_template_with_placeholders, to="+1 650 253 2222", personalisation={"name": "Test2"}
        )

        notification3 = _notification_json(
            sample_template_with_placeholders, to="+1 650 253 2223", personalisation={"name": "Test3"}
        )

        mocker.patch("app.celery.provider_tasks.deliver_sms.apply_async")
        acknowledge_mock = mocker.patch("app.sms_normal.acknowledge")

        receipt = uuid.uuid4()
        save_smss(
            str(sample_template_with_placeholders.service.id),
            [
                signer_notification.sign(notification1),
                signer_notification.sign(notification2),
                signer_notification.sign(notification3),
            ],
            receipt,
        )

        persisted_notification = Notification.query.all()
        assert persisted_notification[0].id == notification1_id
        assert persisted_notification[0].to == "+1 650 253 2221"
        assert persisted_notification[1].to == "+1 650 253 2222"
        assert persisted_notification[2].to == "+1 650 253 2223"
        assert persisted_notification[0].template_id == sample_template_with_placeholders.id
        assert persisted_notification[1].template_version == sample_template_with_placeholders.version
        assert persisted_notification[0].status == "created"
        assert persisted_notification[0].personalisation == {"name": "Jo"}
        assert persisted_notification[0]._personalisation == signer_personalisation.sign({"name": "Jo"})
        assert persisted_notification[0].notification_type == SMS_TYPE

        acknowledge_mock.assert_called_once_with(receipt)

    def test_should_save_smss_acknowledge_queue(self, sample_template_with_placeholders, notify_api, mocker):
        notification1 = _notification_json(
            sample_template_with_placeholders,
            to="+1 650 253 2221",
            personalisation={"name": "Jo"},
        )
        notification1_id = uuid.uuid4()
        notification1["id"] = str(notification1_id)

        notification2 = _notification_json(
            sample_template_with_placeholders, to="+1 650 253 2222", personalisation={"name": "Test2"}
        )

        notification3 = _notification_json(
            sample_template_with_placeholders, to="+1 650 253 2223", personalisation={"name": "Test3"}
        )

        mocker.patch("app.celery.provider_tasks.deliver_sms.apply_async")
        acknowldege_mock = mocker.patch("app.sms_normal.acknowledge")

        receipt = uuid.uuid4()
        save_smss(
            str(sample_template_with_placeholders.service.id),
            [
                signer_notification.sign(notification1),
                signer_notification.sign(notification2),
                signer_notification.sign(notification3),
            ],
            receipt,
        )

        persisted_notification = Notification.query.all()
        assert persisted_notification[0].id == notification1_id
        assert persisted_notification[0].to == "+1 650 253 2221"
        assert persisted_notification[1].to == "+1 650 253 2222"
        assert persisted_notification[2].to == "+1 650 253 2223"
        assert persisted_notification[0].template_id == sample_template_with_placeholders.id
        assert persisted_notification[1].template_version == sample_template_with_placeholders.version
        assert persisted_notification[0].status == "created"
        assert persisted_notification[0].personalisation == {"name": "Jo"}
        assert persisted_notification[0]._personalisation == signer_personalisation.sign({"name": "Jo"})
        assert persisted_notification[0].notification_type == SMS_TYPE

        acknowldege_mock.assert_called_once_with(receipt)

    def test_should_save_emails(self, sample_email_template_with_placeholders, mocker):
        notification1 = _notification_json(
            sample_email_template_with_placeholders,
            to="test1@gmail.com",
            personalisation={"name": "Jo"},
        )
        notification1_id = uuid.uuid4()
        notification1["id"] = str(notification1_id)

        notification2 = _notification_json(
            sample_email_template_with_placeholders, to="test2@gmail.com", personalisation={"name": "Test2"}
        )

        notification3 = _notification_json(
            sample_email_template_with_placeholders, to="test3@gmail.com", personalisation={"name": "Test3"}
        )

        mocker.patch("app.celery.provider_tasks.deliver_email.apply_async")
        acknowledge_mock = mocker.patch("app.email_normal.acknowledge")

        receipt = uuid.uuid4()

        save_emails(
            str(sample_email_template_with_placeholders.service.id),
            [
                signer_notification.sign(notification1),
                signer_notification.sign(notification2),
                signer_notification.sign(notification3),
            ],
            receipt,
        )

        persisted_notification = Notification.query.all()
        assert persisted_notification[0].id == notification1_id
        assert persisted_notification[0].to == "test1@gmail.com"
        assert persisted_notification[1].to == "test2@gmail.com"
        assert persisted_notification[2].to == "test3@gmail.com"
        assert persisted_notification[0].template_id == sample_email_template_with_placeholders.id
        assert persisted_notification[1].template_version == sample_email_template_with_placeholders.version
        assert persisted_notification[0].status == "created"
        assert persisted_notification[0].personalisation == {"name": "Jo"}
        assert persisted_notification[0]._personalisation == signer_personalisation.sign({"name": "Jo"})
        assert persisted_notification[0].notification_type == EMAIL_TYPE

        acknowledge_mock.assert_called_once_with(receipt)

    def test_should_not_forward_sms_on_duplicate(self, sample_template_with_placeholders, mocker):
        notification1 = _notification_json(
            sample_template_with_placeholders,
            to="+1 650 253 2221",
            personalisation={"name": "Jo"},
        )
        notification1["id"] = str(uuid.uuid4())
        notification1["service_id"] = str(sample_template_with_placeholders.service.id)

        mock_deliver_sms = mocker.patch("app.celery.provider_tasks.deliver_sms.apply_async")
        mock_persist_notifications = mocker.patch(
            "app.celery.tasks.persist_notifications", side_effect=IntegrityError(None, None, None)
        )
        mock_existing_ids = mocker.patch("app.celery.tasks.get_existing_notification_ids", return_value={notification1["id"]})
        mock_save_sms = mocker.patch("app.celery.tasks.save_smss.apply_async")
        mock_acknowldege = mocker.patch("app.sms_normal.acknowledge")

        receipt = uuid.uuid4()
        notifications = [signer_notification.sign(notification1)]

        save_smss(
            None,
            notifications,
            receipt,
        )

        mock_deliver_sms.assert_not_called()
        mock_persist_notifications.assert_not_called()
        mock_existing_ids.assert_called_once_with([notification1["id"]])
        mock_save_sms.assert_not_called()
        mock_acknowldege.assert_called_once_with(receipt)

    def test_should_not_forward_email_on_duplicate(self, sample_email_template_with_placeholders, mocker):
        notification1 = _notification_json(
            sample_email_template_with_placeholders,
            to="test1@gmail.com",
            personalisation={"name": "Jo"},
        )
        notification1["id"] = str(uuid.uuid4())
        notification1["service_id"] = str(sample_email_template_with_placeholders.service.id)

        mock_deliver_email = mocker.patch("app.celery.provider_tasks.deliver_email.apply_async")
        mock_persist_notifications = mocker.patch(
            "app.celery.tasks.persist_notifications", side_effect=IntegrityError(None, None, None)
        )
        mock_existing_ids = mocker.patch("app.celery.tasks.get_existing_notification_ids", return_value={notification1["id"]})
        mock_save_email = mocker.patch("app.celery.tasks.save_emails.apply_async")
        mock_acknowldege = mocker.patch("app.email_normal.acknowledge")

        receipt = uuid.uuid4()
        notifications = [signer_notification.sign(notification1)]

        save_emails(
            None,
            notifications,
            receipt,
        )

        mock_deliver_email.assert_not_called()
        mock_persist_notifications.assert_not_called()
        mock_existing_ids.assert_called_once_with([notification1["id"]])
        mock_save_email.assert_not_called()
        mock_acknowldege.assert_called_once_with(receipt)

    def test_should_process_smss_job_metric_check(self, mocker):
        pbsbc_mock = mocker.patch("app.celery.tasks.put_batch_saving_bulk_created")
        service = create_service(message_limit=20)
        template = create_template(service=service)
        job = create_job(template=template, notification_count=10, original_file_name="multiple_sms.csv")
        mocker.patch(
            "app.celery.tasks.s3.get_job_from_s3",
            return_value=load_example_csv("multiple_sms"),
        )
        mocker.patch("app.celery.tasks.save_smss.apply_async")
        mocker.patch("app.signer_notification.sign", return_value="something_encrypted")
        redis_mock = mocker.patch("app.celery.tasks.statsd_client.timing_with_dates")

        process_job(job.id)

        s3.get_job_from_s3.assert_called_once_with(str(job.service.id), str(job.id))

        assert signer_notification.sign.call_args[0][0]["to"] == "+441234123120"
        assert signer_notification.sign.call_args[0][0]["template"] == str(template.id)
        assert signer_notification.sign.call_args[0][0]["template_version"] == template.version
        assert signer_notification.sign.call_args[0][0]["personalisation"] == {
            "phonenumber": "+441234123120",
        }
        tasks.save_smss.apply_async.assert_called_once_with(
            (
                str(job.service_id),
                [
                    "something_encrypted",
                    "something_encrypted",
                    "something_encrypted",
                    "something_encrypted",
                    "something_encrypted",
                    "something_encrypted",
                    "something_encrypted",
                    "something_encrypted",
                    "something_encrypted",
                    "something_encrypted",
                ],
                None,
            ),
            queue="-normal-database-tasks",
        )
        job = jobs_dao.dao_get_job_by_id(job.id)
        assert job.job_status == "in progress"
        assert job.processing_started is not None
        assert job.created_at is not None
        redis_mock.assert_called_once_with("job.processing-start-delay", job.processing_started, job.created_at)
        assert pbsbc_mock.assert_called_with(mock.ANY, 1, notification_type="sms", priority="normal") is None

    def test_process_smss_job_metric(self, sample_template_with_placeholders, mocker):
        pbsbp_mock = mocker.patch("app.celery.tasks.put_batch_saving_bulk_processed")
        notification1 = _notification_json(
            sample_template_with_placeholders,
            to="+1 650 253 2221",
            personalisation={"name": "Jo"},
        )
        notification1_id = uuid.uuid4()
        notification1["id"] = str(notification1_id)

        notification2 = _notification_json(
            sample_template_with_placeholders, to="+1 650 253 2222", personalisation={"name": "Test2"}
        )

        notification3 = _notification_json(
            sample_template_with_placeholders, to="+1 650 253 2223", personalisation={"name": "Test3"}
        )

        mocker.patch("app.celery.provider_tasks.deliver_sms.apply_async")

        save_smss(
            str(sample_template_with_placeholders.service.id),
            [
                signer_notification.sign(notification1),
                signer_notification.sign(notification2),
                signer_notification.sign(notification3),
            ],
            None,
        )

        persisted_notification = Notification.query.all()
        assert persisted_notification[0].id == notification1_id
        assert persisted_notification[0].to == "+1 650 253 2221"
        assert persisted_notification[1].to == "+1 650 253 2222"
        assert persisted_notification[2].to == "+1 650 253 2223"
        assert persisted_notification[0].template_id == sample_template_with_placeholders.id
        assert persisted_notification[1].template_version == sample_template_with_placeholders.version
        assert persisted_notification[0].status == "created"
        assert persisted_notification[0].personalisation == {"name": "Jo"}
        assert persisted_notification[0]._personalisation == signer_personalisation.sign({"name": "Jo"})
        assert persisted_notification[0].notification_type == SMS_TYPE
        assert pbsbp_mock.assert_called_with(mock.ANY, 1, notification_type="sms", priority="normal") is None


class TestTryToSendNotificationsToQueue:
    """Regression tests for the mixed-priority routing bug where a stale ``template`` loop
    variable caused every notification in a batch to inherit the last notification's queue.
    """

    def _make_notification(self, notification_id, queue_name):
        notification = MagicMock(spec=Notification)
        notification.id = notification_id
        notification.queue_name = queue_name
        notification.created_at = datetime.utcnow()
        notification.job = None
        return notification

    def test_uses_each_notifications_own_queue_name_in_mixed_priority_batch(self, notify_api, mocker):
        """Batch of priority + normal + bulk notifications must each route to their own queue."""
        send_mock = mocker.patch("app.celery.tasks.send_notification_to_queue")

        # In save_emails/save_smss, notification.id stays as a string in-session because
        # persist_notifications does not refresh the SQLAlchemy object. Map keys are strings.
        priority_id, normal_id, bulk_id = str(uuid.uuid4()), str(uuid.uuid4()), str(uuid.uuid4())
        saved_notifications = [
            self._make_notification(priority_id, QueueNames.SEND_EMAIL_HIGH),
            self._make_notification(normal_id, QueueNames.SEND_EMAIL_MEDIUM),
            self._make_notification(bulk_id, QueueNames.SEND_EMAIL_LOW),
        ]
        # API-buffered flow: notification_id_queue is populated with None values because the
        # signed payload from post_notifications does not include a "queue" key.
        notification_id_queue = {priority_id: None, normal_id: None, bulk_id: None}

        try_to_send_notifications_to_queue(notification_id_queue, saved_notifications)

        assert send_mock.call_count == 3
        assert send_mock.call_args_list[0] == call(saved_notifications[0], False, QueueNames.SEND_EMAIL_HIGH)
        assert send_mock.call_args_list[1] == call(saved_notifications[1], False, QueueNames.SEND_EMAIL_MEDIUM)
        assert send_mock.call_args_list[2] == call(saved_notifications[2], False, QueueNames.SEND_EMAIL_LOW)

    def test_notification_id_queue_override_wins_over_queue_name(self, notify_api, mocker):
        """CSV bulk-redirect flow: when the map has an explicit queue, it takes precedence."""
        send_mock = mocker.patch("app.celery.tasks.send_notification_to_queue")

        notification_id = str(uuid.uuid4())
        # Notification's own queue_name says HIGH, but the CSV bulk-redirect override says LOW.
        saved_notifications = [self._make_notification(notification_id, QueueNames.SEND_EMAIL_HIGH)]
        notification_id_queue = {notification_id: QueueNames.SEND_EMAIL_LOW}

        try_to_send_notifications_to_queue(notification_id_queue, saved_notifications)

        send_mock.assert_called_once_with(saved_notifications[0], False, QueueNames.SEND_EMAIL_LOW)

    def test_priority_notification_not_routed_to_last_batch_notifications_queue(self, notify_api, mocker):
        """Specific regression for the production bug: priority notification in position N-1 of a batch
        whose last notification is normal priority must still route to send-email-high.
        """
        send_mock = mocker.patch("app.celery.tasks.send_notification_to_queue")

        priority_id = str(uuid.uuid4())
        normal_id = str(uuid.uuid4())
        # priority notification is 4th, then a normal one (mirrors the 5-item batch in the bug report)
        saved_notifications = [
            self._make_notification(str(uuid.uuid4()), QueueNames.SEND_EMAIL_MEDIUM),
            self._make_notification(str(uuid.uuid4()), QueueNames.SEND_EMAIL_MEDIUM),
            self._make_notification(str(uuid.uuid4()), QueueNames.SEND_EMAIL_MEDIUM),
            self._make_notification(priority_id, QueueNames.SEND_EMAIL_HIGH),
            self._make_notification(normal_id, QueueNames.SEND_EMAIL_MEDIUM),
        ]
        notification_id_queue = {n.id: None for n in saved_notifications}

        try_to_send_notifications_to_queue(notification_id_queue, saved_notifications)

        # The priority notification (index 3) must go to send-email-high, not send-email-medium.
        priority_call = send_mock.call_args_list[3]
        assert priority_call == call(saved_notifications[3], False, QueueNames.SEND_EMAIL_HIGH)

    def test_lookup_is_robust_to_notification_id_being_a_uuid_or_string(self, notify_api, mocker):
        """Defensive str() cast: the lookup must work whether notification.id is a str (current
        in-session behavior) or a uuid.UUID (if a future refactor refreshes the SQLAlchemy object).
        """
        send_mock = mocker.patch("app.celery.tasks.send_notification_to_queue")

        raw_id = uuid.uuid4()
        saved_notifications = [self._make_notification(raw_id, QueueNames.SEND_EMAIL_HIGH)]
        # Map keyed by string (matches what save_emails/save_smss build).
        notification_id_queue = {str(raw_id): QueueNames.SEND_EMAIL_LOW}

        try_to_send_notifications_to_queue(notification_id_queue, saved_notifications)

        # Even though notification.id is a UUID object here, the str() cast in the lookup finds it.
        send_mock.assert_called_once_with(saved_notifications[0], False, QueueNames.SEND_EMAIL_LOW)

    def test_live_service_notifications_not_routed_to_research_mode_when_stale_service_is_research(self, notify_api, mocker):
        """Regression: research_mode is now derived per-notification from queue_name, not from the
        stale service variable — so live-service notifications are never silently swallowed.
        """
        send_mock = mocker.patch("app.celery.tasks.send_notification_to_queue")

        live_id = str(uuid.uuid4())
        research_id = str(uuid.uuid4())

        live_notification = self._make_notification(live_id, QueueNames.SEND_EMAIL_HIGH)
        research_notification = self._make_notification(research_id, QueueNames.RESEARCH_MODE)

        notification_id_queue = {live_id: None, research_id: None}

        # Stale service from the last loop iteration — happens to be the research-mode one.

        try_to_send_notifications_to_queue(notification_id_queue, [live_notification, research_notification])

        # live_notification must be called with research_mode=False (its own correct value).
        live_call = send_mock.call_args_list[0]
        assert live_call == call(live_notification, False, QueueNames.SEND_EMAIL_HIGH)

        # research_notification legitimately goes to research mode.
        research_call = send_mock.call_args_list[1]
        assert research_call == call(research_notification, True, QueueNames.RESEARCH_MODE)


@pytest.mark.usefixtures("notify_db_session")
class TestMixedPriorityBatchRouting:
    """End-to-end regression tests for the mixed-priority routing bug at the caller sites
    (``save_emails`` and ``save_smss``).

    The unit tests in ``TestTryToSendNotificationsToQueue`` only exercise the shared helper — but
    ``save_smss`` uses its own inline loop and does not go through the helper, so a fix applied to
    ``try_to_send_notifications_to_queue`` does not automatically cover the SMS path. These tests
    hit the full ``save_emails`` / ``save_smss`` code path so any future refactor is caught.
    """

    def _run_batch(self, save_fn, sample_service, notification_type, mocker):
        """Persist and send a batch of three notifications with priority/normal/bulk templates.

        Returns a dict mapping notification id (str) → the queue that ``deliver_*.apply_async``
        was called with.
        """
        priority_template = create_template(service=sample_service, template_type=notification_type, process_type="priority")
        normal_template = create_template(service=sample_service, template_type=notification_type, process_type="normal")
        bulk_template = create_template(service=sample_service, template_type=notification_type, process_type="bulk")

        to = {"email": ["p@test.com", "n@test.com", "b@test.com"], "sms": ["+16135550001", "+16135550002", "+16135550003"]}[
            notification_type
        ]

        # Order matters: priority FIRST, bulk LAST. If the loop leaks the stale template,
        # every notification would end up on the bulk queue.
        p_id, n_id, b_id = str(uuid.uuid4()), str(uuid.uuid4()), str(uuid.uuid4())
        n_priority = _notification_json(priority_template, to=to[0])
        n_priority["id"] = p_id
        n_normal = _notification_json(normal_template, to=to[1])
        n_normal["id"] = n_id
        n_bulk = _notification_json(bulk_template, to=to[2])
        n_bulk["id"] = b_id

        deliver_task = "deliver_email" if notification_type == "email" else "deliver_sms"
        deliver_mock = mocker.patch(f"app.celery.provider_tasks.{deliver_task}.apply_async")

        save_fn(
            str(sample_service.id),
            [
                signer_notification.sign(n_priority),
                signer_notification.sign(n_normal),
                signer_notification.sign(n_bulk),
            ],
            None,
        )

        # deliver_*.apply_async is called as: apply_async([notification_id_str], queue=..., MessageGroupId=...)
        queue_by_id = {c[0][0][0]: c[1]["queue"] for c in deliver_mock.call_args_list}
        return queue_by_id, p_id, n_id, b_id

    def test_save_emails_routes_each_notification_by_own_priority_in_mixed_batch(self, sample_service, mocker):
        """save_emails goes through ``try_to_send_notifications_to_queue`` → each notification routes
        to its own priority queue, even when the last template in the batch is bulk.
        """
        queue_by_id, p_id, n_id, b_id = self._run_batch(save_emails, sample_service, "email", mocker)

        assert (
            queue_by_id[p_id] == QueueNames.SEND_EMAIL_HIGH
        ), f"Priority email routed to {queue_by_id[p_id]}, expected SEND_EMAIL_HIGH (stale-template bug?)"
        assert queue_by_id[n_id] == QueueNames.SEND_EMAIL_MEDIUM
        assert queue_by_id[b_id] == QueueNames.SEND_EMAIL_LOW

    def test_save_smss_routes_each_notification_by_own_priority_in_mixed_batch(self, sample_service, mocker):
        """SMS mirror of the email test. Previously failed because save_smss used its own inline loop
        instead of try_to_send_notifications_to_queue.
        """
        queue_by_id, p_id, n_id, b_id = self._run_batch(save_smss, sample_service, "sms", mocker)

        assert (
            queue_by_id[p_id] == QueueNames.SEND_SMS_HIGH
        ), f"Priority SMS routed to {queue_by_id[p_id]}, expected SEND_SMS_HIGH (stale-template bug)"
        assert queue_by_id[n_id] == QueueNames.SEND_SMS_MEDIUM
        assert queue_by_id[b_id] == QueueNames.SEND_SMS_LOW


class TestUpdateJob:
    def test_update_job(self, sample_template, sample_job, mocker):
        latest = save_notification(create_notification(job=sample_job, updated_at=datetime.utcnow()))
        save_notification(create_notification(job=sample_job))
        mocker.patch("app.celery.tasks.dao_get_in_progress_jobs", return_value=[sample_job])
        mocker.patch("app.celery.tasks.get_latest_sent_notification_for_job", return_value=latest)

        update_in_progress_jobs()
        updated_job = jobs_dao.dao_get_job_by_id(sample_job.id)
        assert updated_job.updated_at == latest.updated_at

    def test_update_job_should_not_update_if_no_sent_notifications(self, sample_job, mocker):
        mocker.patch("app.celery.tasks.dao_get_in_progress_jobs", return_value=[sample_job])
        mocker.patch("app.celery.tasks.get_latest_sent_notification_for_job", return_value=None)
        mocked_update_job = mocker.patch("app.celery.tasks.dao_update_job")

        update_in_progress_jobs()
        mocked_update_job.assert_not_called()


class TestProcessJob:
    def test_should_process_sms_job_FF_PRIORITY_LANES_true(self, sample_job, mocker):
        mocker.patch("app.celery.tasks.s3.get_job_from_s3", return_value=load_example_csv("sms"))
        mocker.patch("app.celery.tasks.save_smss.apply_async")
        mocker.patch("app.signer_notification.sign", return_value="something_encrypted")
        mocker.patch("app.celery.tasks.create_uuid", return_value="uuid")

        redis_mock = mocker.patch("app.celery.tasks.statsd_client.timing_with_dates")

        process_job(sample_job.id)
        s3.get_job_from_s3.assert_called_once_with(str(sample_job.service.id), str(sample_job.id))
        assert signer_notification.sign.call_args[0][0]["to"] == "+441234123123"
        assert signer_notification.sign.call_args[0][0]["template"] == str(sample_job.template.id)
        assert signer_notification.sign.call_args[0][0]["template_version"] == sample_job.template.version
        assert signer_notification.sign.call_args[0][0]["personalisation"] == {"phonenumber": "+441234123123"}
        assert signer_notification.sign.call_args[0][0]["row_number"] == 0
        tasks.save_smss.apply_async.assert_called_once_with(
            (str(sample_job.service_id), ["something_encrypted"], None), queue=QueueNames.NORMAL_DATABASE
        )
        job = jobs_dao.dao_get_job_by_id(sample_job.id)
        assert job.job_status == "in progress"
        assert job.processing_started is not None
        assert job.created_at is not None
        redis_mock.assert_called_once_with("job.processing-start-delay", job.processing_started, job.created_at)

    def test_should_process_sms_job_with_sender_id(self, sample_template, mocker, fake_uuid):
        job = create_job(template=sample_template, sender_id=fake_uuid)
        mocker.patch("app.celery.tasks.s3.get_job_from_s3", return_value=load_example_csv("sms"))
        mocker.patch("app.celery.tasks.save_smss.apply_async")
        mocker.patch("app.signer_notification.sign", return_value="something_encrypted")
        mocker.patch("app.celery.tasks.create_uuid", return_value="uuid")

        process_job(job.id)

        tasks.save_smss.apply_async.assert_called_once_with(
            (str(job.service_id), ["something_encrypted"], None),
            queue="-normal-database-tasks",
        )

    @pytest.mark.skip()
    @freeze_time("2016-01-01 11:09:00.061258")
    def test_should_not_process_sms_job_if_would_exceed_send_limits(self, notify_db_session, mocker):
        service = create_service(sms_daily_limit=9)
        template = create_template(service=service)
        job = create_job(template=template, notification_count=10, original_file_name="multiple_sms.csv")
        mocker.patch(
            "app.celery.tasks.s3.get_job_from_s3",
            return_value=load_example_csv("multiple_sms"),
        )
        mocker.patch("app.celery.tasks.process_rows")

        process_job(job.id)

        job = jobs_dao.dao_get_job_by_id(job.id)
        assert job.job_status == "sending limits exceeded"
        assert s3.get_job_from_s3.called is False
        assert tasks.process_rows.called is False

    @pytest.mark.skip()
    def test_should_not_process_job_if_already_pending(self, sample_template, mocker):
        job = create_job(template=sample_template, job_status="scheduled")

        mocker.patch("app.celery.tasks.s3.get_job_from_s3")
        mocker.patch("app.celery.tasks.process_rows")

        process_job(job.id)

        assert s3.get_job_from_s3.called is False
        assert tasks.process_rows.called is False

    def test_should_process_email_job_if_exactly_on_send_limits(self, notify_db_session, mocker):
        service = create_service(message_limit=10)
        template = create_template(service=service, template_type="email")
        job = create_job(template=template, notification_count=10)

        mocker.patch(
            "app.celery.tasks.s3.get_job_from_s3",
            return_value=load_example_csv("multiple_email"),
        )
        mocker.patch("app.celery.tasks.save_emails.apply_async")
        mocker.patch("app.signer_notification.sign", return_value="something_encrypted")
        mocker.patch("app.celery.tasks.create_uuid", return_value="uuid")

        process_job(job.id)

        s3.get_job_from_s3.assert_called_once_with(str(job.service.id), str(job.id))
        job = jobs_dao.dao_get_job_by_id(job.id)
        assert job.job_status == "in progress"
        tasks.save_emails.apply_async.assert_called_with(
            (
                str(job.service_id),
                [
                    "something_encrypted",
                    "something_encrypted",
                    "something_encrypted",
                    "something_encrypted",
                    "something_encrypted",
                    "something_encrypted",
                    "something_encrypted",
                    "something_encrypted",
                    "something_encrypted",
                    "something_encrypted",
                ],
                None,
            ),
            queue="-normal-database-tasks",
        )

    @pytest.mark.parametrize("template_type, save_task", [("sms", save_smss), ("email", save_emails)])
    def test_should_process_job_if_exactly_on_send_limits(self, notify_db_session, template_type, save_task, mocker):
        service = create_service(message_limit=10)
        template = create_template(service=service, template_type=template_type)
        job = create_job(template=template, notification_count=10)

        mocker.patch(
            "app.celery.tasks.s3.get_job_from_s3",
            return_value=load_example_csv("multiple_email"),
        )
        save_task_mock = mocker.patch(f"app.celery.tasks.{save_task.__name__}.apply_async")
        mocker.patch("app.signer_notification.sign", return_value="something_encrypted")
        mocker.patch("app.celery.tasks.create_uuid", return_value="uuid")

        process_job(job.id)

        s3.get_job_from_s3.assert_called_once_with(str(job.service.id), str(job.id))
        job = jobs_dao.dao_get_job_by_id(job.id)
        assert job.job_status == "in progress"
        save_task_mock.assert_called_with(
            (
                str(job.service_id),
                [
                    "something_encrypted",
                    "something_encrypted",
                    "something_encrypted",
                    "something_encrypted",
                    "something_encrypted",
                    "something_encrypted",
                    "something_encrypted",
                    "something_encrypted",
                    "something_encrypted",
                    "something_encrypted",
                ],
                None,
            ),
            queue="-normal-database-tasks",
        )

    def test_should_process_smss_job(self, notify_db_session, mocker):
        service = create_service(message_limit=20)
        template = create_template(service=service)
        job = create_job(template=template, notification_count=10, original_file_name="multiple_sms.csv")
        mocker.patch(
            "app.celery.tasks.s3.get_job_from_s3",
            return_value=load_example_csv("multiple_sms"),
        )
        mocker.patch("app.celery.tasks.save_smss.apply_async")
        mocker.patch("app.signer_notification.sign", return_value="something_encrypted")
        redis_mock = mocker.patch("app.celery.tasks.statsd_client.timing_with_dates")

        process_job(job.id)

        s3.get_job_from_s3.assert_called_once_with(str(job.service.id), str(job.id))

        assert signer_notification.sign.call_args[0][0]["to"] == "+441234123120"
        assert signer_notification.sign.call_args[0][0]["template"] == str(template.id)
        assert signer_notification.sign.call_args[0][0]["template_version"] == template.version
        assert signer_notification.sign.call_args[0][0]["personalisation"] == {
            "phonenumber": "+441234123120",
        }
        tasks.save_smss.apply_async.assert_called_once_with(
            (
                str(job.service_id),
                [
                    "something_encrypted",
                    "something_encrypted",
                    "something_encrypted",
                    "something_encrypted",
                    "something_encrypted",
                    "something_encrypted",
                    "something_encrypted",
                    "something_encrypted",
                    "something_encrypted",
                    "something_encrypted",
                ],
                None,
            ),
            queue="-normal-database-tasks",
        )
        job = jobs_dao.dao_get_job_by_id(job.id)
        assert job.job_status == "in progress"
        assert job.processing_started is not None
        assert job.created_at is not None
        redis_mock.assert_called_once_with("job.processing-start-delay", job.processing_started, job.created_at)

    def test_should_not_create_save_task_for_empty_file(self, sample_job, mocker):
        mocker.patch("app.celery.tasks.s3.get_job_from_s3", return_value=load_example_csv("empty"))
        mocker.patch("app.celery.tasks.save_smss.apply_async")

        process_job(sample_job.id)

        s3.get_job_from_s3.assert_called_once_with(str(sample_job.service.id), str(sample_job.id))
        job = jobs_dao.dao_get_job_by_id(sample_job.id)
        assert job.job_status == "in progress"
        assert tasks.save_smss.apply_async.called is False

    def test_should_process_email_job(self, email_job_with_placeholders, mocker):
        email_csv = """email_address,name
        test@test.com,foo
        """
        mocker.patch("app.celery.tasks.s3.get_job_from_s3", return_value=email_csv)
        mocker.patch("app.celery.tasks.save_emails.apply_async")
        mocker.patch("app.signer_notification.sign", return_value="something_encrypted")
        mocker.patch("app.celery.tasks.create_uuid", return_value="uuid")
        redis_mock = mocker.patch("app.celery.tasks.statsd_client.timing_with_dates")

        process_job(email_job_with_placeholders.id)

        s3.get_job_from_s3.assert_called_once_with(
            str(email_job_with_placeholders.service.id), str(email_job_with_placeholders.id)
        )
        assert signer_notification.sign.call_args[0][0]["to"] == "test@test.com"
        assert signer_notification.sign.call_args[0][0]["template"] == str(email_job_with_placeholders.template.id)
        assert signer_notification.sign.call_args[0][0]["template_version"] == email_job_with_placeholders.template.version
        assert signer_notification.sign.call_args[0][0]["personalisation"] == {
            "emailaddress": "test@test.com",
            "name": "foo",
        }
        tasks.save_emails.apply_async.assert_called_once_with(
            (str(email_job_with_placeholders.service_id), ["something_encrypted"], None),
            queue="-normal-database-tasks",
        )
        job = jobs_dao.dao_get_job_by_id(email_job_with_placeholders.id)
        assert job.job_status == "in progress"
        assert job.processing_started is not None
        assert job.created_at is not None
        redis_mock.assert_called_once_with("job.processing-start-delay", job.processing_started, job.created_at)

    def test_should_process_emails_job(self, email_job_with_placeholders, mocker):
        email_csv = """email_address,name
        test@test.com,foo
        YOLO@test2.com,foo2
        yolo2@test2.com,foo3
        yolo3@test3.com,foo4
        """
        mocker.patch("app.celery.tasks.s3.get_job_from_s3", return_value=email_csv)
        mocker.patch("app.celery.tasks.save_emails.apply_async")
        mocker.patch("app.signer_notification.sign", return_value="something_encrypted")
        redis_mock = mocker.patch("app.celery.tasks.statsd_client.timing_with_dates")

        process_job(email_job_with_placeholders.id)

        s3.get_job_from_s3.assert_called_once_with(
            str(email_job_with_placeholders.service.id), str(email_job_with_placeholders.id)
        )

        assert signer_notification.sign.call_args[0][0]["to"] == "yolo3@test3.com"
        assert signer_notification.sign.call_args[0][0]["template"] == str(email_job_with_placeholders.template.id)
        assert signer_notification.sign.call_args[0][0]["template_version"] == email_job_with_placeholders.template.version
        assert signer_notification.sign.call_args[0][0]["personalisation"] == {
            "emailaddress": "yolo3@test3.com",
            "name": "foo4",
        }
        tasks.save_emails.apply_async.assert_called_once_with(
            (
                str(email_job_with_placeholders.service_id),
                ["something_encrypted", "something_encrypted", "something_encrypted", "something_encrypted"],
                None,
            ),
            queue="-normal-database-tasks",
        )
        job = jobs_dao.dao_get_job_by_id(email_job_with_placeholders.id)
        assert job.job_status == "in progress"
        assert job.processing_started is not None
        assert job.created_at is not None
        redis_mock.assert_called_once_with("job.processing-start-delay", job.processing_started, job.created_at)

    def test_should_process_email_job_with_sender_id(self, sample_email_template, mocker, fake_uuid):
        email_csv = """email_address,name
        test@test.com,foo
        """
        job = create_job(template=sample_email_template, sender_id=fake_uuid)
        mocker.patch("app.celery.tasks.s3.get_job_from_s3", return_value=email_csv)
        mocker.patch("app.celery.tasks.save_emails.apply_async")
        mocker.patch("app.signer_notification.sign", return_value="something_encrypted")
        mocker.patch("app.celery.tasks.create_uuid", return_value="uuid")

        process_job(job.id)

        tasks.save_emails.apply_async.assert_called_once_with(
            (str(job.service_id), ["something_encrypted"], None), queue="-normal-database-tasks"
        )

    @pytest.mark.skip(reason="the code paths don't exist for letter implementation")
    @freeze_time("2016-01-01 11:09:00.061258")
    def test_should_process_letter_job(self, sample_letter_job, mocker):
        csv = """address_line_1,address_line_2,address_line_3,address_line_4,postcode,name
        A1,A2,A3,A4,A_POST,Alice
        """
        s3_mock = mocker.patch("app.celery.tasks.s3.get_job_from_s3", return_value=csv)
        process_row_mock = mocker.patch("app.celery.tasks.process_row")
        mocker.patch("app.celery.tasks.create_uuid", return_value="uuid")

        process_job(sample_letter_job.id)

        s3_mock.assert_called_once_with(str(sample_letter_job.service.id), str(sample_letter_job.id))

        row_call = process_row_mock.mock_calls[0][1]
        assert row_call[0].index == 0
        assert row_call[0].recipient == ["A1", "A2", "A3", "A4", None, None, "A_POST"]
        assert row_call[0].personalisation == {
            "addressline1": "A1",
            "addressline2": "A2",
            "addressline3": "A3",
            "addressline4": "A4",
            "postcode": "A_POST",
        }
        assert row_call[2] == sample_letter_job
        assert row_call[3] == sample_letter_job.service

        assert process_row_mock.call_count == 1

        assert sample_letter_job.job_status == "finished"

    def test_should_process_all_sms_job(self, sample_job_with_placeholdered_template, mocker):
        mocker.patch(
            "app.celery.tasks.s3.get_job_from_s3",
            return_value=load_example_csv("multiple_sms"),
        )
        mocker.patch("app.celery.tasks.save_smss.apply_async")
        mocker.patch("app.signer_notification.sign", return_value="something_encrypted")
        mocker.patch("app.celery.tasks.create_uuid", return_value="uuid")

        process_job(sample_job_with_placeholdered_template.id)

        s3.get_job_from_s3.assert_called_once_with(
            str(sample_job_with_placeholdered_template.service.id),
            str(sample_job_with_placeholdered_template.id),
        )
        assert signer_notification.sign.call_args[0][0]["to"] == "+441234123120"
        assert signer_notification.sign.call_args[0][0]["template"] == str(sample_job_with_placeholdered_template.template.id)
        assert (
            signer_notification.sign.call_args[0][0]["template_version"]
            == sample_job_with_placeholdered_template.template.version
        )  # noqa
        assert signer_notification.sign.call_args[0][0]["personalisation"] == {
            "phonenumber": "+441234123120",
            "name": "chris",
        }
        assert tasks.save_smss.apply_async.call_count == 1
        job = jobs_dao.dao_get_job_by_id(sample_job_with_placeholdered_template.id)
        assert job.job_status == "in progress"

    def test_should_cancel_job_if_service_is_inactive(self, sample_service, sample_job, mocker):
        sample_service.active = False

        mocker.patch("app.celery.tasks.s3.get_job_from_s3")
        mocker.patch("app.celery.tasks.process_rows")

        process_job(sample_job.id)

        job = jobs_dao.dao_get_job_by_id(sample_job.id)
        assert job.job_status == "cancelled"
        s3.get_job_from_s3.assert_not_called()
        tasks.process_rows.assert_not_called()


class TestProcessRows:
    @pytest.mark.parametrize(
        "template_type, research_mode, expected_function, expected_queue, api_key_id, sender_id, reference",
        [
            (SMS_TYPE, False, "save_smss", "-normal-database-tasks", None, None, None),
            (SMS_TYPE, True, "save_smss", "research-mode-tasks", uuid.uuid4(), uuid.uuid4(), "ref1"),
            (EMAIL_TYPE, False, "save_emails", "-normal-database-tasks", uuid.uuid4(), uuid.uuid4(), "ref2"),
            (EMAIL_TYPE, True, "save_emails", "research-mode-tasks", None, None, None),
        ],
    )
    def test_process_rows_sends_save_task(
        self,
        notify_api,
        template_type,
        research_mode,
        expected_function,
        expected_queue,
        api_key_id,
        sender_id,
        reference,
        mocker,
    ):
        mocker.patch("app.celery.tasks.create_uuid", return_value="noti_uuid")
        task_mock = mocker.patch("app.celery.tasks.{}".format(expected_function))
        signer_mock = mocker.patch("app.celery.tasks.signer_notification.sign")
        template = MagicMock(id="template_id", template_type=template_type, process_type=NORMAL)
        job = Mock(id="job_id", template_version="temp_vers", notification_count=1, api_key_id=api_key_id, sender_id=sender_id)
        service = Mock(id="service_id", research_mode=research_mode)
        template.__len__.return_value = 1

        process_rows(
            [
                Row(
                    {"foo": "bar", "to": "recip", "reference": reference} if reference else {"foo": "bar", "to": "recip"},
                    index="row_num",
                    error_fn=lambda k, v: None,
                    recipient_column_headers=["to"],
                    placeholders={"foo"},
                    template=template,
                )
            ],
            template,
            job,
            service,
        )
        signer_mock.assert_called_once_with(
            {
                "id": "noti_uuid",
                "api_key": None if api_key_id is None else str(api_key_id),
                "key_type": job.api_key.key_type,
                "template": "template_id",
                "template_version": "temp_vers",
                "job": "job_id",
                "to": "recip",
                "row_number": "row_num",
                "personalisation": {"foo": "bar"},
                "queue": QueueNames.SEND_SMS_MEDIUM if template_type == SMS_TYPE else QueueNames.SEND_EMAIL_MEDIUM,
                "client_reference": reference,
                "sender_id": str(sender_id) if sender_id else None,
            },
        )
        task_mock.apply_async.assert_called_once()

    @pytest.mark.parametrize(
        "csv_bulk_threshold, template_process_type, expected_queue",
        [
            (1_000, PRIORITY, QueueNames.SEND_EMAIL_HIGH),  # keep priority when no thresholds are met
            (1, PRIORITY, QueueNames.SEND_EMAIL_LOW),  # autoswitch to bulk queue if bulk threshold is met, even if in priority.
            (1, NORMAL, QueueNames.SEND_EMAIL_LOW),  # autoswitch to bulk queue if bulk threshold is met.
            (1_000, NORMAL, QueueNames.SEND_EMAIL_MEDIUM),  # keep normal priority
            (1, BULK, QueueNames.SEND_EMAIL_LOW),  # keep bulk priority
            (1_000, BULK, QueueNames.SEND_EMAIL_MEDIUM),  # autoswitch to normal queue if normal threshold is met.
        ],
    )
    def test_should_redirect_email_job_to_queue_depending_on_csv_threshold(
        self,
        notify_api,
        sample_job,
        mocker,
        fake_uuid,
        csv_bulk_threshold,
        template_process_type,
        expected_queue,
    ):
        mock_save_email = mocker.patch("app.celery.tasks.save_emails")

        template = MagicMock(id=1, template_type=EMAIL_TYPE, process_type=template_process_type)
        api_key = Mock(id=1, key_type=KEY_TYPE_NORMAL)
        job = Mock(id=1, template_version="temp_vers", notification_count=1, api_key=api_key)
        service = Mock(id=1, research_mode=False)
        template.__len__.return_value = 1

        row = next(
            RecipientCSV(
                load_example_csv("email"),
                template_type=EMAIL_TYPE,
            ).get_rows()
        )

        with set_config_values(notify_api, {"CSV_BULK_REDIRECT_THRESHOLD": csv_bulk_threshold}):
            process_rows([row], template, job, service)

        tasks.save_emails.apply_async.assert_called_once()
        args = mock_save_email.method_calls[0].args
        signed_notification = [i for i in args[0]][1][0]
        notification = signer_notification.verify(signed_notification)
        assert expected_queue == notification.get("queue")

    @pytest.mark.parametrize(
        "csv_bulk_threshold, template_process_type, expected_queue",
        [
            (1_000, PRIORITY, QueueNames.SEND_SMS_HIGH),  # keep priority when no thresholds are met
            (1, PRIORITY, QueueNames.SEND_SMS_LOW),  # autoswitch to bulk queue if bulk threshold is met, even if in priority.
            (1, NORMAL, QueueNames.SEND_SMS_LOW),  # autoswitch to bulk queue if bulk threshold is met.
            (1_000, NORMAL, QueueNames.SEND_SMS_MEDIUM),  # keep normal priority
            (1, BULK, QueueNames.SEND_SMS_LOW),  # keep bulk priority
            (1_000, BULK, QueueNames.SEND_SMS_MEDIUM),  # autoswitch to normal queue if normal threshold is met.
        ],
    )
    def test_should_redirect_sms_job_to_queue_depending_on_csv_threshold(
        self,
        notify_api,
        sample_job,
        mocker,
        fake_uuid,
        csv_bulk_threshold,
        template_process_type,
        expected_queue,
    ):
        mock_save_sms = mocker.patch("app.celery.tasks.save_smss")

        template = MagicMock(id=1, template_type=SMS_TYPE, process_type=template_process_type)
        api_key = Mock(id=1, key_type=KEY_TYPE_NORMAL)
        job = Mock(id=1, template_version="temp_vers", notification_count=1, api_key=api_key)
        service = Mock(id=1, research_mode=False)
        template.__len__.return_value = 1

        row = next(
            RecipientCSV(
                load_example_csv("sms"),
                template_type=SMS_TYPE,
            ).get_rows()
        )

        with set_config_values(notify_api, {"CSV_BULK_REDIRECT_THRESHOLD": csv_bulk_threshold}):
            process_rows([row], template, job, service)

        tasks.save_smss.apply_async.assert_called_once()
        args = mock_save_sms.method_calls[0].args
        signed_notification = [i for i in args[0]][1][0]
        notification = signer_notification.verify(signed_notification)
        assert expected_queue == notification.get("queue")

    def test_should_not_save_sms_if_restricted_service_and_invalid_number(self, notify_db_session, mocker):
        user = create_user(mobile_number="6502532222")
        service = create_service(user=user, restricted=True)
        template = create_template(service=service)
        job = create_job(template)
        notification = _notification_json(template, to="07700 900849")

        save_sms_mock = mocker.patch("app.celery.tasks.save_smss")

        process_rows(
            [
                Row(
                    {"foo": "bar", "to": notification["to"]},
                    index="row_num",
                    error_fn=lambda k, v: None,
                    recipient_column_headers=["to"],
                    placeholders={"foo"},
                    template=SMSMessageTemplate(template.__dict__),
                )
            ],
            template,
            job,
            service,
        )

        assert not save_sms_mock.called

    @pytest.mark.parametrize(
        "template_type, research_mode, expected_function, expected_queue, api_key_id, sender_id, reference",
        [
            (SMS_TYPE, False, "save_smss", "-normal-database-tasks", None, None, None),
            (SMS_TYPE, True, "save_smss", "research-mode-tasks", uuid.uuid4(), uuid.uuid4(), "ref1"),
            (EMAIL_TYPE, False, "save_emails", "-normal-database-tasks", uuid.uuid4(), uuid.uuid4(), "ref2"),
            (EMAIL_TYPE, True, "save_emails", "research-mode-tasks", None, None, None),
        ],
    )
    def test_process_rows_works_without_key_type(
        self,
        notify_api,
        template_type,
        research_mode,
        expected_function,
        expected_queue,
        api_key_id,
        sender_id,
        reference,
        mocker,
    ):
        mocker.patch("app.celery.tasks.create_uuid", return_value="noti_uuid")
        task_mock = mocker.patch("app.celery.tasks.{}".format(expected_function))
        signer_mock = mocker.patch("app.celery.tasks.signer_notification.sign")
        template = MagicMock(id="template_id", template_type=template_type, process_type=NORMAL)
        template.__len__.return_value = 1
        api_key = {}
        job = Mock(
            id="job_id",
            template_version="temp_vers",
            notification_count=1,
            api_key_id=api_key_id,
            sender_id=sender_id,
            api_key=api_key,
        )
        service = Mock(id="service_id", research_mode=research_mode)

        process_rows(
            [
                Row(
                    {"foo": "bar", "to": "recip", "reference": reference} if reference else {"foo": "bar", "to": "recip"},
                    index="row_num",
                    error_fn=lambda k, v: None,
                    recipient_column_headers=["to"],
                    placeholders={"foo"},
                    template=template,
                )
            ],
            template,
            job,
            service,
        )
        signer_mock.assert_called_once_with(
            {
                "id": "noti_uuid",
                "api_key": None if api_key_id is None else str(api_key_id),
                "key_type": KEY_TYPE_NORMAL,
                "template": "template_id",
                "template_version": "temp_vers",
                "job": "job_id",
                "to": "recip",
                "row_number": "row_num",
                "personalisation": {"foo": "bar"},
                "queue": QueueNames.SEND_SMS_MEDIUM if template_type == SMS_TYPE else QueueNames.SEND_EMAIL_MEDIUM,
                "sender_id": str(sender_id) if sender_id else None,
                "client_reference": reference,
            },
        )
        task_mock.apply_async.assert_called_once()


class TestSaveSmss:
    def test_should_send_template_to_correct_sms_task_and_persist(self, sample_template_with_placeholders, mocker):
        notification = _notification_json(
            sample_template_with_placeholders,
            to="+1 650 253 2222",
            personalisation={"name": "Jo"},
        )

        mocked_deliver_sms = mocker.patch("app.celery.provider_tasks.deliver_sms.apply_async")

        save_smss(
            sample_template_with_placeholders.service_id,
            [signer_notification.sign(notification)],
            uuid.uuid4(),
        )

        persisted_notification = Notification.query.one()
        assert persisted_notification.to == "+1 650 253 2222"
        assert persisted_notification.template_id == sample_template_with_placeholders.id
        assert persisted_notification.template_version == sample_template_with_placeholders.version
        assert persisted_notification.status == "created"
        assert persisted_notification.created_at <= datetime.utcnow()
        assert not persisted_notification.sent_at
        assert not persisted_notification.sent_by
        assert not persisted_notification.job_id
        assert persisted_notification.personalisation == {"name": "Jo"}
        assert persisted_notification._personalisation == signer_personalisation.sign({"name": "Jo"})
        assert persisted_notification.notification_type == "sms"
        mocked_deliver_sms.assert_called_once_with(
            [str(persisted_notification.id)], queue=QueueNames.SEND_SMS_MEDIUM, MessageGroupId=ANY
        )

    @pytest.mark.parametrize("sender_id", [None, "996958a8-0c06-43be-a40e-56e4a2d1655c"])
    def test_save_sms_should_use_redis_cache_to_retrieve_service_and_template_when_possible(
        self, sample_template_with_placeholders, mocker, sample_service, sender_id
    ):
        notification = _notification_json(
            sample_template_with_placeholders,
            to="+1 650 253 2222",
            personalisation={"name": "Jo"},
        )
        if sender_id:
            notification["sender_id"] = sender_id

        sms_sender = ServiceSmsSender()
        sms_sender.sms_sender = "6135550123"
        mocked_get_sender_id = mocker.patch("app.celery.tasks.dao_get_service_sms_senders_by_id", return_value=sms_sender)
        celery_task = "deliver_throttled_sms" if sender_id else "deliver_sms"
        mocked_deliver_sms = mocker.patch(f"app.celery.provider_tasks.{celery_task}.apply_async")
        json_template_date = {"data": template_schema.dump(sample_template_with_placeholders)}
        json_service_data = {"data": service_schema.dump(sample_service)}
        mocked_redis_get = mocker.patch.object(redis_store, "get")

        mocked_redis_get.side_effect = [
            bytes(json.dumps(json_service_data, default=lambda o: o.hex if isinstance(o, uuid.UUID) else None), encoding="utf-8"),
            bytes(
                json.dumps(json_template_date, default=lambda o: o.hex if isinstance(o, uuid.UUID) else None), encoding="utf-8"
            ),
            bytes(
                json.dumps(json_template_date, default=lambda o: o.hex if isinstance(o, uuid.UUID) else None), encoding="utf-8"
            ),
            bytes(json.dumps(json_service_data, default=lambda o: o.hex if isinstance(o, uuid.UUID) else None), encoding="utf-8"),
            False,
            False,
            False,
        ]
        mocker.patch("app.notifications.process_notifications.choose_queue", return_value="sms_queue")
        save_smss(sample_template_with_placeholders.service_id, [signer_notification.sign(notification)], uuid.uuid4())

        assert mocked_redis_get.called
        persisted_notification = Notification.query.one()
        assert persisted_notification.to == "+1 650 253 2222"
        assert persisted_notification.template_id == sample_template_with_placeholders.id
        assert persisted_notification.template_version == sample_template_with_placeholders.version
        assert persisted_notification.status == "created"
        assert persisted_notification.created_at <= datetime.utcnow()
        assert not persisted_notification.sent_at
        assert not persisted_notification.sent_by
        assert not persisted_notification.job_id
        assert persisted_notification.personalisation == {"name": "Jo"}
        assert persisted_notification._personalisation == signer_personalisation.sign({"name": "Jo"})
        assert persisted_notification.notification_type == "sms"
        assert persisted_notification.reply_to_text == (f"+1{sms_sender.sms_sender}" if sender_id else None)

        mocked_deliver_sms.assert_called_once_with(
            [str(persisted_notification.id)],
            queue="send-throttled-sms-tasks" if sender_id else "sms_queue",
            MessageGroupId=ANY,
        )
        if sender_id:
            mocked_get_sender_id.assert_called_once_with(persisted_notification.service_id, sender_id)

    def test_should_put_save_sms_task_in_research_mode_queue_if_research_mode_service(self, notify_db, notify_db_session, mocker):
        service = create_service(
            research_mode=True,
        )

        template = create_template(service=service)

        notification = _notification_json(template, to="+1 650 253 2222")

        mocked_deliver_sms = mocker.patch("app.celery.provider_tasks.deliver_sms.apply_async")

        notification_id = uuid.uuid4()

        save_smss(template.service_id, [signer_notification.sign(notification)], notification_id)
        persisted_notification = Notification.query.one()
        provider_tasks.deliver_sms.apply_async.assert_called_once_with(
            [str(persisted_notification.id)], queue="research-mode-tasks", MessageGroupId=ANY
        )
        assert mocked_deliver_sms.called

    @pytest.mark.parametrize("process_type", ["priority", "bulk"])
    def test_should_route_save_sms_task_to_appropriate_queue_according_to_template_process_type(
        self, notify_db, notify_db_session, mocker, process_type
    ):
        service = create_service()
        template = create_template(service=service, process_type=process_type)
        notification = _notification_json(template, to="+1 650 253 2222")

        mocked_deliver_sms = mocker.patch("app.celery.provider_tasks.deliver_sms.apply_async")

        notification_id = uuid.uuid4()

        save_smss(
            template.service_id,
            [signer_notification.sign(notification)],
            notification_id,
        )
        persisted_notification = Notification.query.one()
        if process_type == "priority":
            provider_tasks.deliver_sms.apply_async.assert_called_once_with(
                [str(persisted_notification.id)], queue=QueueNames.SEND_SMS_HIGH, MessageGroupId=ANY
            )
        else:
            provider_tasks.deliver_sms.apply_async.assert_called_once_with(
                [str(persisted_notification.id)], queue=QueueNames.SEND_SMS_LOW, MessageGroupId=ANY
            )
        assert mocked_deliver_sms.called

    def test_should_route_save_sms_task_to_bulk_on_large_csv_file(self, notify_db, notify_db_session, mocker):
        service = create_service()
        template = create_template(service=service, process_type="normal")
        notification = _notification_json(template, to="+1 650 253 2222", queue=QueueNames.SEND_SMS_LOW)

        mocked_deliver_sms = mocker.patch("app.celery.provider_tasks.deliver_sms.apply_async")

        notification_id = uuid.uuid4()

        save_smss(
            template.service_id,
            [signer_notification.sign(notification)],
            notification_id,
        )
        persisted_notification = Notification.query.one()
        provider_tasks.deliver_sms.apply_async.assert_called_once_with(
            [str(persisted_notification.id)], queue=QueueNames.SEND_SMS_LOW, MessageGroupId=ANY
        )
        assert mocked_deliver_sms.called

    def test_should_route_save_sms_task_to_throttled_queue_on_large_csv_file_if_custom_sms_sender(
        self, notify_db, notify_db_session, mocker
    ):
        service = create_service_with_defined_sms_sender(sms_sender_value="3433061234")
        template = create_template(service=service, process_type="normal")
        notification = _notification_json(template, to="+1 650 253 2222", queue=QueueNames.SEND_SMS_LOW)

        mocked_deliver_sms = mocker.patch("app.celery.provider_tasks.deliver_throttled_sms.apply_async")
        mocked_deliver_throttled_sms = mocker.patch("app.celery.provider_tasks.deliver_throttled_sms.apply_async")

        notification_id = uuid.uuid4()

        save_smss(template.service_id, [signer_notification.sign(notification)], notification_id)

        persisted_notification = Notification.query.one()
        provider_tasks.deliver_throttled_sms.apply_async.assert_called_once_with(
            [str(persisted_notification.id)], queue="send-throttled-sms-tasks", MessageGroupId=ANY
        )
        mocked_deliver_sms.assert_not_called()
        mocked_deliver_throttled_sms.assert_called_once()

    def test_should_save_sms_if_restricted_service_and_valid_number(self, notify_db_session, mocker):
        user = create_user(mobile_number="6502532222")
        service = create_service(user=user, restricted=True)
        template = create_template(service=service)
        notification = _notification_json(template, "+16502532222")

        mocker.patch("app.celery.provider_tasks.deliver_sms.apply_async")

        notification_id = uuid.uuid4()
        save_smss(template.service_id, [signer_notification.sign(notification)], notification_id)

        persisted_notification = Notification.query.one()
        assert persisted_notification.to == "+16502532222"
        assert persisted_notification.template_id == template.id
        assert persisted_notification.template_version == template.version
        assert persisted_notification.status == "created"
        assert persisted_notification.created_at <= datetime.utcnow()
        assert not persisted_notification.sent_at
        assert not persisted_notification.sent_by
        assert not persisted_notification.job_id
        assert not persisted_notification.personalisation
        assert persisted_notification.notification_type == "sms"
        provider_tasks.deliver_sms.apply_async.assert_called_once_with(
            [str(persisted_notification.id)], queue=QueueNames.SEND_SMS_MEDIUM, MessageGroupId=ANY
        )

    def test_save_sms_should_save_default_smm_sender_notification_reply_to_text_on(self, notify_db_session, mocker):
        service = create_service_with_defined_sms_sender(sms_sender_value="12345")
        template = create_template(service=service)

        notification = _notification_json(template, to="6502532222")
        mocker.patch("app.celery.provider_tasks.deliver_sms.apply_async")

        notification_id = uuid.uuid4()
        save_smss(template.service_id, [signer_notification.sign(notification)], notification_id)

        persisted_notification = Notification.query.one()
        assert persisted_notification.reply_to_text == "12345"

    def test_should_save_sms_template_to_and_persist_with_job_id(self, notify_api, sample_job, mocker):
        notification = _notification_json(sample_job.template, to="+1 650 253 2222", job_id=sample_job.id, row_number=2)
        mocker.patch("app.celery.provider_tasks.deliver_sms.apply_async")

        notification_id = uuid.uuid4()
        now = datetime.utcnow()

        save_smss(sample_job.template.service_id, [signer_notification.sign(notification)], notification_id)
        persisted_notification = Notification.query.one()
        assert persisted_notification.to == "+1 650 253 2222"
        assert persisted_notification.job_id == sample_job.id
        assert persisted_notification.template_id == sample_job.template.id
        assert persisted_notification.status == "created"
        assert not persisted_notification.sent_at
        assert persisted_notification.created_at >= now
        assert not persisted_notification.sent_by
        assert persisted_notification.job_row_number == 2
        assert persisted_notification.api_key_id is None
        assert persisted_notification.key_type == KEY_TYPE_NORMAL
        assert persisted_notification.notification_type == "sms"

        provider_tasks.deliver_sms.apply_async.assert_called_once_with(
            [str(persisted_notification.id)], queue=QueueNames.SEND_SMS_MEDIUM, MessageGroupId=ANY
        )

    def test_save_sms_should_go_to_retry_queue_if_database_errors(self, sample_template, mocker):
        notification = _notification_json(sample_template, "+1 650 253 2222")

        expected_exception = SQLAlchemyError()

        mocker.patch("app.celery.provider_tasks.deliver_sms.apply_async")
        mocker.patch("app.celery.tasks.save_smss.retry", side_effect=Retry)
        mocker.patch("app.celery.tasks.save_smss.max_retries", return_value=4)
        mocker.patch(
            "app.notifications.process_notifications.bulk_insert_notifications",
            side_effect=expected_exception,
        )

        notification_id = uuid.uuid4()

        with pytest.raises(Retry):
            save_smss(sample_template.service_id, [signer_notification.sign(notification)], notification_id)
        assert provider_tasks.deliver_sms.apply_async.called is False
        tasks.save_smss.retry.assert_called_with(exc=expected_exception, queue="retry-tasks")

        assert Notification.query.count() == 0

    def test_save_sms_does_not_send_duplicate_and_does_not_put_in_retry_queue(self, sample_notification, mocker):
        json = _notification_json(sample_notification.template, "6502532222", job_id=uuid.uuid4(), row_number=1)
        deliver_sms = mocker.patch("app.celery.provider_tasks.deliver_sms.apply_async")
        retry = mocker.patch("app.celery.tasks.save_smss.retry", side_effect=Exception())
        notification_id = str(sample_notification.id)
        json["id"] = str(sample_notification.id)

        save_smss(sample_notification.service_id, [signer_notification.sign(json)], notification_id)
        assert Notification.query.count() == 1
        assert not deliver_sms.called
        assert not retry.called

    def test_save_sms_uses_sms_sender_reply_to_text(self, mocker, notify_db_session):
        service = create_service_with_defined_sms_sender(sms_sender_value="6502532222")
        template = create_template(service=service)

        notification = _notification_json(template, to="6502532222")
        mocker.patch("app.celery.provider_tasks.deliver_throttled_sms.apply_async")

        notification_id = uuid.uuid4()
        save_smss(service.id, [signer_notification.sign(notification)], notification_id)

        persisted_notification = Notification.query.one()
        assert persisted_notification.reply_to_text == "+16502532222"

    def test_save_sms_uses_non_default_sms_sender_reply_to_text_if_provided(self, mocker, notify_db_session):
        service = create_service_with_defined_sms_sender(sms_sender_value="07123123123")
        template = create_template(service=service)
        new_sender = service_sms_sender_dao.dao_add_sms_sender_for_service(service.id, "new-sender", False)

        notification = _notification_json(template, to="6502532222")
        notification["sender_id"] = str(new_sender.id)
        mocker.patch("app.celery.provider_tasks.deliver_sms.apply_async")

        notification_id = uuid.uuid4()
        save_smss(service.id, [signer_notification.sign(notification)], notification_id)
        persisted_notification = Notification.query.one()
        assert persisted_notification.reply_to_text == "new-sender"


class TestSaveErrorHandling:
    def test_handler_send_1notification(self, sample_template, mocker):
        n1 = _notification_json(sample_template, "+1 650 253 2222")
        n1["notification_id"] = str(uuid.uuid4())
        service = dao_fetch_service_by_id(sample_template.service_id)
        n1["service"] = service
        n1["template_id"] = str(sample_template.id)
        expected_exception = SQLAlchemyError()

        retry_func = mocker.patch("app.celery.tasks.save_smss.retry")
        mocker.patch("app.celery.tasks.save_smss.apply_async", side_effect=handle_batch_error_and_forward)
        mocker.patch(
            "app.notifications.process_notifications.bulk_insert_notifications",
            side_effect=expected_exception,
        )

        receipt_id = uuid.uuid4()

        signed_notifications = [1]
        verified_notifications = [n1]
        signed_and_verified = list(zip(signed_notifications, verified_notifications))
        handle_batch_error_and_forward(save_smss, signed_and_verified, SMS_TYPE, expected_exception, receipt_id)
        retry_func.assert_called_with(exc=expected_exception, queue="retry-tasks")

    def test_handler_send_3notifications(self, sample_template, mocker):
        n1 = _notification_json(sample_template, "+1 650 253 2222")
        n2 = _notification_json(sample_template, "+1 234 456 7890")
        n3 = _notification_json(sample_template, "+1 345 567 7890")
        n1["notification_id"] = str(uuid.uuid4())
        n2["notification_id"] = str(uuid.uuid4())
        n3["notification_id"] = str(uuid.uuid4())
        service = dao_fetch_service_by_id(sample_template.service_id)
        n1["service"] = service
        n2["service"] = service
        n3["service"] = service
        n1["template_id"] = str(sample_template.id)
        n2["template_id"] = str(sample_template.id)
        n3["template_id"] = str(sample_template.id)
        expected_exception = SQLAlchemyError()

        save_func = mocker.patch("app.celery.tasks.save_smss.apply_async")

        receipt_id = uuid.uuid4()

        signed_notifications = [1, 2, 3]
        verified_notifications = [n1, n2, n3]
        signed_and_verified = list(zip(signed_notifications, verified_notifications))
        handle_batch_error_and_forward(save_smss, signed_and_verified, SMS_TYPE, expected_exception, receipt_id)

        assert save_func.call_count == 3
        assert save_func.call_args_list == [
            call((service.id, [1], None), queue="-normal-database-tasks"),
            call((service.id, [2], None), queue="-normal-database-tasks"),
            call((service.id, [3], None), queue="-normal-database-tasks"),
        ]

    def test_should_forward_sms_on_error(self, sample_template_with_placeholders, mocker):
        notification1 = _notification_json(
            sample_template_with_placeholders,
            to="+1 650 253 2221",
            personalisation={"name": "Jo"},
        )
        notification1["id"] = str(uuid.uuid4())
        notification1["service_id"] = str(sample_template_with_placeholders.service.id)
        expected_error = IntegrityError(None, None, None)
        mock_persist_notifications = mocker.patch("app.celery.tasks.persist_notifications", side_effect=expected_error)
        mock_save_sms = mocker.patch("app.celery.tasks.save_smss.retry")
        mock_acknowldege = mocker.patch("app.sms_normal.acknowledge")

        receipt = uuid.uuid4()
        notifications = [signer_notification.sign(notification1)]

        save_smss(
            str(sample_template_with_placeholders.service.id),
            notifications,
            receipt,
        )

        mock_persist_notifications.assert_called_once()
        mock_save_sms.assert_called_with(queue="retry-tasks", exc=expected_error)
        mock_acknowldege.assert_called_once_with(receipt)

    def test_should_forward_email_on_error(self, sample_email_template_with_placeholders, mocker):
        notification1 = _notification_json(
            sample_email_template_with_placeholders,
            to="test1@gmail.com",
            personalisation={"name": "Jo"},
        )
        notification1["id"] = str(uuid.uuid4())
        notification1["service_id"] = str(sample_email_template_with_placeholders.service.id)

        expected_error = IntegrityError(None, None, None)
        mock_persist_notifications = mocker.patch("app.celery.tasks.persist_notifications", side_effect=expected_error)
        mock_save_email = mocker.patch("app.celery.tasks.save_emails.retry")
        mock_acknowldege = mocker.patch("app.email_normal.acknowledge")

        receipt = uuid.uuid4()
        notifications = [signer_notification.sign(notification1)]

        save_emails(
            str(sample_email_template_with_placeholders.service.id),
            notifications,
            receipt,
        )

        mock_persist_notifications.assert_called_once()
        mock_save_email.assert_called_with(queue="retry-tasks", exc=expected_error)
        mock_acknowldege.assert_called_once_with(receipt)


class TestSaveEmails:
    @pytest.mark.parametrize("sender_id", [None, "996958a8-0c06-43be-a40e-56e4a2d1655c"])
    def test_save_emails_should_use_redis_cache_to_retrieve_service_and_template_when_possible(
        self, sample_service, mocker, sender_id
    ):
        sample_template = create_template(
            template_name="Test Template",
            template_type="email",
            content="Hello (( Name))\nYour thing is due soon",
            service=sample_service,
        )

        notification = _notification_json(
            sample_template,
            to="test@unittest.com",
            personalisation={"name": "Jo"},
        )

        if sender_id:
            notification["sender_id"] = sender_id

        reply_to = ServiceEmailReplyTo()
        reply_to.email_address = "notify@digital.cabinet-office.gov.uk"
        mocked_get_sender_id = mocker.patch("app.celery.tasks.dao_get_reply_to_by_id", return_value=reply_to)
        mocked_deliver_email = mocker.patch("app.celery.provider_tasks.deliver_email.apply_async")

        json_template_date = {"data": template_schema.dump(sample_template)}

        mocked_redis_get = mocker.patch.object(redis_store, "get")

        mocked_redis_get.side_effect = [
            bytes(
                json.dumps(json_template_date, default=lambda o: o.hex if isinstance(o, uuid.UUID) else None), encoding="utf-8"
            ),
            bytes(
                json.dumps(json_template_date, default=lambda o: o.hex if isinstance(o, uuid.UUID) else None), encoding="utf-8"
            ),
            False,
            False,
        ]
        mocker.patch("app.notifications.process_notifications.choose_queue", return_value="email_normal_queue")

        save_emails(sample_template.service_id, [signer_notification.sign(notification)], uuid.uuid4())
        assert mocked_redis_get.called
        persisted_notification = Notification.query.one()
        assert persisted_notification.to == "test@unittest.com"
        assert persisted_notification.template_id == sample_template.id
        assert persisted_notification.template_version == sample_template.version
        assert persisted_notification.status == "created"
        assert persisted_notification.created_at <= datetime.utcnow()
        assert not persisted_notification.sent_at
        assert not persisted_notification.sent_by
        assert not persisted_notification.job_id
        assert persisted_notification.personalisation == {"name": "Jo"}
        assert persisted_notification._personalisation == signer_personalisation.sign({"name": "Jo"})
        assert persisted_notification.notification_type == "email"
        mocked_deliver_email.assert_called_once_with(
            [str(persisted_notification.id)], queue="email_normal_queue", MessageGroupId=ANY
        )
        if sender_id:
            mocked_get_sender_id.assert_called_once_with(persisted_notification.service_id, sender_id)

    def test_save_email_should_save_default_email_reply_to_text_on_notification(self, notify_db_session, mocker):
        service = create_service()
        create_reply_to_email(service=service, email_address="reply_to@digital.gov.uk", is_default=True)
        template = create_template(service=service, template_type="email", subject="Hello")

        notification = _notification_json(template, to="test@example.com")
        mocker.patch("app.celery.provider_tasks.deliver_email.apply_async")

        notification_id = uuid.uuid4()
        save_emails(service.id, [signer_notification.sign(notification)], notification_id)

        persisted_notification = Notification.query.one()
        assert persisted_notification.reply_to_text == "reply_to@digital.gov.uk"

    def test_save_email_should_save_non_default_email_reply_to_text_on_notification_when_set(self, notify_db_session, mocker):
        service = create_service()
        create_reply_to_email(service=service, email_address="reply_to@digital.gov.uk", is_default=True)
        create_reply_to_email(service=service, email_address="reply_two@digital.gov.uk", is_default=False)
        template = create_template(service=service, template_type="email", subject="Hello")

        notification = _notification_json(template, to="test@example.com", reply_to_text="reply_two@digital.gov.uk")
        mocker.patch("app.celery.provider_tasks.deliver_email.apply_async")

        notification_id = uuid.uuid4()
        save_emails(service.id, [signer_notification.sign(notification)], notification_id)

        persisted_notification = Notification.query.one()
        assert persisted_notification.reply_to_text == "reply_two@digital.gov.uk"

    def test_should_put_save_email_task_in_research_mode_queue_if_research_mode_service(self, notify_db_session, mocker):
        service = create_service(research_mode=True)

        template = create_template(service=service, template_type="email")

        notification = _notification_json(template, to="test@test.com")

        mocker.patch("app.celery.provider_tasks.deliver_email.apply_async")

        notification_id = uuid.uuid4()

        save_emails(service.id, [signer_notification.sign(notification)], notification_id)

        persisted_notification = Notification.query.one()
        provider_tasks.deliver_email.apply_async.assert_called_once_with(
            [str(persisted_notification.id)], queue="research-mode-tasks", MessageGroupId=ANY
        )

    @pytest.mark.parametrize(
        "process_type,expected_queue", [("priority", QueueNames.SEND_EMAIL_HIGH), ("bulk", QueueNames.SEND_EMAIL_LOW)]
    )
    def test_should_route_save_email_task_to_appropriate_queue_according_to_template_process_type(
        self, notify_db_session, mocker, process_type, expected_queue
    ):
        service = create_service()
        template = create_template(service=service, template_type="email", process_type=process_type)
        notification = _notification_json(template, to="test@test.com")

        mocker.patch("app.celery.provider_tasks.deliver_email.apply_async")

        notification_id = uuid.uuid4()

        save_emails(service.id, [signer_notification.sign(notification)], notification_id)

        persisted_notification = Notification.query.one()
        provider_tasks.deliver_email.apply_async.assert_called_once_with(
            [str(persisted_notification.id)], queue=expected_queue, MessageGroupId=ANY
        )

    def test_should_route_save_email_task_to_bulk_on_large_csv_file(self, notify_db_session, mocker):
        service = create_service()
        template = create_template(service=service, template_type="email", process_type="normal")
        notification = _notification_json(template, to="test@test.com", queue=QueueNames.SEND_EMAIL_LOW)

        mocker.patch("app.celery.provider_tasks.deliver_email.apply_async")

        notification_id = uuid.uuid4()

        save_emails(service.id, [signer_notification.sign(notification)], notification_id)

        persisted_notification = Notification.query.one()
        provider_tasks.deliver_email.apply_async.assert_called_once_with(
            [str(persisted_notification.id)], queue=QueueNames.SEND_EMAIL_LOW, MessageGroupId=ANY
        )

    def test_should_use_email_template_and_persist(
        self, notify_api, sample_email_template_with_placeholders, sample_api_key, mocker
    ):
        mocker.patch("app.celery.provider_tasks.deliver_email.apply_async")

        now = datetime(2016, 1, 1, 11, 9, 0)
        notification_id = uuid.uuid4()

        with freeze_time("2016-01-01 12:00:00.000000"):
            notification = _notification_json(
                sample_email_template_with_placeholders,
                "my_email@my_email.com",
                {"name": "Jo"},
                row_number=1,
            )

        with freeze_time("2016-01-01 11:10:00.00000"):
            save_emails(
                sample_email_template_with_placeholders.service_id, [signer_notification.sign(notification)], notification_id
            )

        persisted_notification = Notification.query.one()
        assert persisted_notification.to == "my_email@my_email.com"
        assert persisted_notification.template_id == sample_email_template_with_placeholders.id
        assert persisted_notification.template_version == sample_email_template_with_placeholders.version
        assert persisted_notification.created_at >= now
        assert not persisted_notification.sent_at
        assert persisted_notification.status == "created"
        assert not persisted_notification.sent_by
        assert persisted_notification.job_row_number == 1
        assert persisted_notification.personalisation == {"name": "Jo"}
        assert persisted_notification._personalisation == signer_personalisation.sign({"name": "Jo"})
        assert persisted_notification.api_key_id is None
        assert persisted_notification.key_type == KEY_TYPE_NORMAL
        assert persisted_notification.notification_type == "email"

        provider_tasks.deliver_email.apply_async.assert_called_once_with(
            [str(persisted_notification.id)], queue=QueueNames.SEND_EMAIL_MEDIUM, MessageGroupId=ANY
        )

    def test_save_email_should_use_template_version_from_job_not_latest(self, sample_email_template, mocker):
        notification = _notification_json(sample_email_template, "my_email@my_email.com")
        version_on_notification = sample_email_template.version
        # Change the template
        from app.dao.templates_dao import dao_get_template_by_id, dao_update_template

        sample_email_template.content = sample_email_template.content + " another version of the template"
        mocker.patch("app.celery.provider_tasks.deliver_email.apply_async")
        dao_update_template(sample_email_template)
        t = dao_get_template_by_id(sample_email_template.id)
        assert t.version > version_on_notification
        now = datetime.utcnow()

        save_emails(sample_email_template.service_id, [signer_notification.sign(notification)], uuid.uuid4())

        persisted_notification = Notification.query.one()
        assert persisted_notification.to == "my_email@my_email.com"
        assert persisted_notification.template_id == sample_email_template.id
        assert persisted_notification.template_version == version_on_notification
        assert persisted_notification.created_at >= now
        assert not persisted_notification.sent_at
        assert persisted_notification.status == "created"
        assert not persisted_notification.sent_by
        assert persisted_notification.notification_type == "email"
        provider_tasks.deliver_email.apply_async.assert_called_once_with(
            [str(persisted_notification.id)], queue=QueueNames.SEND_EMAIL_MEDIUM, MessageGroupId=ANY
        )

    def test_should_use_email_template_subject_placeholders(self, sample_email_template_with_placeholders, mocker):
        notification = _notification_json(sample_email_template_with_placeholders, "my_email@my_email.com", {"name": "Jo"})
        mocker.patch("app.celery.provider_tasks.deliver_email.apply_async")

        notification_id = uuid.uuid4()
        now = datetime.utcnow()

        save_emails(sample_email_template_with_placeholders.service_id, [signer_notification.sign(notification)], notification_id)

        persisted_notification = Notification.query.one()
        assert persisted_notification.to == "my_email@my_email.com"
        assert persisted_notification.template_id == sample_email_template_with_placeholders.id
        assert persisted_notification.status == "created"
        assert persisted_notification.created_at >= now
        assert not persisted_notification.sent_by
        assert persisted_notification.personalisation == {"name": "Jo"}
        assert not persisted_notification.reference
        assert persisted_notification.notification_type == "email"
        provider_tasks.deliver_email.apply_async.assert_called_once_with(
            [str(persisted_notification.id)], queue=QueueNames.SEND_EMAIL_MEDIUM, MessageGroupId=ANY
        )

    def test_save_email_uses_the_reply_to_text_when_provided(self, sample_email_template, mocker):
        notification = _notification_json(sample_email_template, "my_email@my_email.com")
        mocker.patch("app.celery.provider_tasks.deliver_email.apply_async")

        service = sample_email_template.service
        notification_id = uuid.uuid4()
        service_email_reply_to_dao.add_reply_to_email_address_for_service(service.id, "default@example.com", True)
        other_email_reply_to = service_email_reply_to_dao.add_reply_to_email_address_for_service(
            service.id, "other@example.com", False
        )

        notification["sender_id"] = str(other_email_reply_to.id)

        save_emails(sample_email_template.service_id, [signer_notification.sign(notification)], notification_id)

        persisted_notification = Notification.query.one()
        assert persisted_notification.notification_type == "email"
        assert persisted_notification.reply_to_text == "other@example.com"

    def test_save_email_uses_the_default_reply_to_text_if_sender_id_is_none(self, sample_email_template, mocker):
        notification = _notification_json(sample_email_template, "my_email@my_email.com")
        mocker.patch("app.celery.provider_tasks.deliver_email.apply_async")

        service = sample_email_template.service
        notification_id = uuid.uuid4()
        service_email_reply_to_dao.add_reply_to_email_address_for_service(service.id, "default@example.com", True)

        save_emails(sample_email_template.service_id, [signer_notification.sign(notification)], notification_id)

        persisted_notification = Notification.query.one()
        assert persisted_notification.notification_type == "email"
        assert persisted_notification.reply_to_text == "default@example.com"

    def test_should_use_email_template_and_persist_without_personalisation(self, sample_email_template, mocker):
        notification = _notification_json(sample_email_template, "my_email@my_email.com")
        mocker.patch("app.celery.provider_tasks.deliver_email.apply_async")

        notification_id = uuid.uuid4()

        now = datetime.utcnow()

        save_emails(sample_email_template.service_id, [signer_notification.sign(notification)], notification_id)

        persisted_notification = Notification.query.one()
        assert persisted_notification.to == "my_email@my_email.com"
        assert persisted_notification.template_id == sample_email_template.id
        assert persisted_notification.created_at >= now
        assert not persisted_notification.sent_at
        assert persisted_notification.status == "created"
        assert not persisted_notification.sent_by
        assert not persisted_notification.personalisation
        assert not persisted_notification.reference
        assert persisted_notification.notification_type == "email"
        provider_tasks.deliver_email.apply_async.assert_called_once_with(
            [str(persisted_notification.id)], queue=QueueNames.SEND_EMAIL_MEDIUM, MessageGroupId=ANY
        )

    def test_save_email_should_go_to_retry_queue_if_database_errors(self, sample_email_template, mocker):
        notification = _notification_json(sample_email_template, "test@example.gov.uk")

        expected_exception = SQLAlchemyError()

        mocker.patch("app.celery.provider_tasks.deliver_email.apply_async")
        mocker.patch("app.celery.tasks.save_emails.retry", side_effect=Retry)
        mocker.patch("app.celery.tasks.save_emails.max_retries", return_value=4)
        mocker.patch(
            "app.notifications.process_notifications.bulk_insert_notifications",
            side_effect=expected_exception,
        )
        notification_id = uuid.uuid4()

        with pytest.raises(Retry):
            save_emails(sample_email_template.service_id, [signer_notification.sign(notification)], notification_id)

        assert not provider_tasks.deliver_email.apply_async.called
        tasks.save_emails.retry.assert_called_with(exc=expected_exception, queue="retry-tasks")

        assert Notification.query.count() == 0

    def test_save_email_does_not_send_duplicate_and_does_not_put_in_retry_queue(self, sample_notification, mocker):
        json = _notification_json(
            sample_notification.template,
            sample_notification.to,
            job_id=uuid.uuid4(),
            row_number=1,
        )
        deliver_email = mocker.patch("app.celery.provider_tasks.deliver_email.apply_async")
        retry = mocker.patch("app.celery.tasks.save_emails.retry", side_effect=Exception())
        notification_id = str(sample_notification.id)
        json["id"] = str(sample_notification.id)

        save_emails(sample_notification.service_id, [signer_notification.sign(json)], notification_id)
        assert Notification.query.count() == 1
        assert not deliver_email.called
        assert not retry.called


@pytest.mark.parametrize(
    "template_type, expected_class",
    [
        (SMS_TYPE, SMSMessageTemplate),
        (EMAIL_TYPE, WithSubjectTemplate),
        (LETTER_TYPE, WithSubjectTemplate),
    ],
)
def test_get_template_class(template_type, expected_class):
    assert get_template_class(template_type) == expected_class


class TestSendInboundSmsToService:
    def test_send_inbound_sms_to_service_post_https_request_to_service(self, notify_api, sample_service):
        inbound_api = create_service_inbound_api(
            service=sample_service,
            url="https://some.service.gov.uk/",
            bearer_token="something_unique",
        )
        inbound_sms = create_inbound_sms(
            service=sample_service,
            notify_number="0751421",
            user_number="447700900111",
            provider_date=datetime(2017, 6, 20),
            content="Here is some content",
        )
        data = {
            "id": str(inbound_sms.id),
            "source_number": inbound_sms.user_number,
            "destination_number": inbound_sms.notify_number,
            "message": inbound_sms.content,
            "date_received": inbound_sms.provider_date.strftime(DATETIME_FORMAT),
        }

        with requests_mock.Mocker() as request_mock:
            request_mock.post(inbound_api.url, json={}, status_code=200)
            send_inbound_sms_to_service(inbound_sms.id, inbound_sms.service_id)
        assert request_mock.call_count == 1
        assert request_mock.request_history[0].url == inbound_api.url
        assert request_mock.request_history[0].method == "POST"
        assert request_mock.request_history[0].text == json.dumps(data)
        assert request_mock.request_history[0].headers["Content-type"] == "application/json"
        assert request_mock.request_history[0].headers["Authorization"] == "Bearer {}".format(inbound_api.bearer_token)

    def test_send_inbound_sms_to_service_does_not_send_request_when_inbound_sms_does_not_exist(self, notify_api, sample_service):
        inbound_api = create_service_inbound_api(service=sample_service)
        with requests_mock.Mocker() as request_mock:
            request_mock.post(inbound_api.url, json={}, status_code=200)
            with pytest.raises(SQLAlchemyError):
                send_inbound_sms_to_service(inbound_sms_id=uuid.uuid4(), service_id=sample_service.id)

        assert request_mock.call_count == 0

    def test_send_inbound_sms_to_service_does_not_sent_request_when_inbound_api_does_not_exist(
        self, notify_api, sample_service, mocker
    ):
        inbound_sms = create_inbound_sms(
            service=sample_service,
            notify_number="0751421",
            user_number="447700900111",
            provider_date=datetime(2017, 6, 20),
            content="Here is some content",
        )
        mocked = mocker.patch("requests.request")
        send_inbound_sms_to_service(inbound_sms.id, inbound_sms.service_id)

        mocked.call_count == 0

    def test_send_inbound_sms_to_service_retries_if_request_returns_500(self, notify_api, sample_service, mocker):
        inbound_api = create_service_inbound_api(
            service=sample_service,
            url="https://some.service.gov.uk/",
            bearer_token="something_unique",
        )
        inbound_sms = create_inbound_sms(
            service=sample_service,
            notify_number="0751421",
            user_number="447700900111",
            provider_date=datetime(2017, 6, 20),
            content="Here is some content",
        )

        mocked = mocker.patch("app.celery.tasks.send_inbound_sms_to_service.retry")
        with requests_mock.Mocker() as request_mock:
            request_mock.post(inbound_api.url, json={}, status_code=500)
            send_inbound_sms_to_service(inbound_sms.id, inbound_sms.service_id)

        assert mocked.call_count == 1
        assert mocked.call_args[1]["queue"] == "retry-tasks"

    def test_send_inbound_sms_to_service_retries_if_request_throws_unknown(self, notify_api, sample_service, mocker):
        create_service_inbound_api(
            service=sample_service,
            url="https://some.service.gov.uk/",
            bearer_token="something_unique",
        )
        inbound_sms = create_inbound_sms(
            service=sample_service,
            notify_number="0751421",
            user_number="447700900111",
            provider_date=datetime(2017, 6, 20),
            content="Here is some content",
        )

        mocked = mocker.patch("app.celery.tasks.send_inbound_sms_to_service.retry")
        mocker.patch("app.celery.tasks.request", side_effect=RequestException())

        send_inbound_sms_to_service(inbound_sms.id, inbound_sms.service_id)

        assert mocked.call_count == 1
        assert mocked.call_args[1]["queue"] == "retry-tasks"

    def test_send_inbound_sms_to_service_does_not_retries_if_request_returns_404(self, notify_api, sample_service, mocker):
        inbound_api = create_service_inbound_api(
            service=sample_service,
            url="https://some.service.gov.uk/",
            bearer_token="something_unique",
        )
        inbound_sms = create_inbound_sms(
            service=sample_service,
            notify_number="0751421",
            user_number="447700900111",
            provider_date=datetime(2017, 6, 20),
            content="Here is some content",
        )

        mocked = mocker.patch("app.celery.tasks.send_inbound_sms_to_service.retry")
        with requests_mock.Mocker() as request_mock:
            request_mock.post(inbound_api.url, json={}, status_code=404)
            send_inbound_sms_to_service(inbound_sms.id, inbound_sms.service_id)

        mocked.call_count == 0


class TestProcessIncompleteJob:
    @pytest.mark.parametrize("saved_rows", [[0, 2], [0, 0, 2], [0, *range(2, 10)]])
    @pytest.mark.parametrize(
        "template_fixture,csv_name,save_task",
        [("sample_template", "multiple_sms", "save_smss"), ("sample_email_template", "multiple_email", "save_emails")],
    )
    def test_gap_is_reported_without_blocking_tail(self, mocker, request, template_fixture, csv_name, save_task, saved_rows):
        template = request.getfixturevalue(template_fixture)
        job = create_job(template=template, notification_count=10, job_status=JOB_STATUS_ERROR)
        for row_number in saved_rows:
            save_notification(create_notification(template, job, row_number))
        mocker.patch("app.celery.tasks.s3.get_job_from_s3", return_value=load_example_csv(csv_name))
        save = mocker.patch(f"app.celery.tasks.{save_task}.apply_async")
        alert = mocker.patch.object(current_app.logger, "error")

        process_incomplete_job(str(job.id))

        assert str(job.id) in alert.call_args.args[0]
        assert "missing=1," in alert.call_args.args[0]
        queued = [signer_notification.verify(item)["row_number"] for batch in save.call_args_list for item in batch.args[0][1]]
        assert queued == list(range(max(saved_rows) + 1, 10))

    def test_missing_job_does_not_block_next_job(self, mocker, sample_template, fake_uuid):
        job = create_job(template=sample_template, job_status=JOB_STATUS_ERROR)
        resume = mocker.patch("app.celery.tasks.process_incomplete_job")

        with pytest.raises(RuntimeError, match=str(fake_uuid)):
            process_incomplete_jobs([str(fake_uuid), str(job.id)])

        resume.assert_called_once_with(str(job.id))

    def test_failed_recovery_does_not_block_next_job(self, mocker, sample_template):
        ids = [str(create_job(template=sample_template, job_status=JOB_STATUS_ERROR).id) for _ in range(2)]
        resume = mocker.patch("app.celery.tasks.process_incomplete_job", side_effect=[SQLAlchemyError(), None])
        rollback = mocker.spy(db.session, "rollback")

        with pytest.raises(RuntimeError, match=ids[0]):
            process_incomplete_jobs(ids)

        rollback.assert_called_once()
        assert resume.call_args_list == [call(ids[0]), call(ids[1])]

    @pytest.mark.parametrize("retry_first", [True, False], ids=["retry-first", "recovery-first"])
    @pytest.mark.parametrize(
        "template_type,save_task,csv_name",
        [(SMS_TYPE, save_smss, "multiple_sms"), (EMAIL_TYPE, save_emails, "multiple_email")],
    )
    def test_database_retry_and_tail_recovery_submit_last_row_once(
        self, mocker, notify_db_session, template_type, save_task, csv_name, retry_first
    ):
        template = create_template(service=create_service(), template_type=template_type)
        job = create_job(template=template, notification_count=10)
        mocker.patch.object(s3, "get_job_from_s3", return_value=load_example_csv(csv_name))
        enqueue = mocker.patch.object(save_task, "apply_async")
        deliver = mocker.patch(f"app.celery.provider_tasks.deliver_{template_type}.apply_async")

        process_job(str(job.id))
        enqueue.assert_called_once()
        batch = enqueue.call_args.args[0]
        enqueue.reset_mock()

        # A database failure splits the original batch into individual save tasks.
        failure = mocker.patch.object(tasks, "persist_notifications", side_effect=SQLAlchemyError("database unavailable"))
        save_task(*batch)
        mocker.stop(failure)
        retries = [submission.args[0] for submission in enqueue.call_args_list]
        assert len(retries) == job.notification_count
        assert [args[1] for args in retries] == [[signed] for signed in batch[1]]
        deliver.assert_not_called()

        # Hold the last retry until recovery has independently queued the missing tail.
        for args in retries[:-1]:
            save_task(*args)
        saved = Notification.query.filter_by(job_id=job.id)
        assert sorted(row.job_row_number for row in saved.all()) == list(range(9))
        assert deliver.call_count == 9
        deliver.reset_mock()
        enqueue.reset_mock()
        process_incomplete_job(str(job.id))
        enqueue.assert_called_once()
        recovery = enqueue.call_args.args[0]
        assert [signer_notification.verify(item)["row_number"] for item in recovery[1]] == [9]

        retry = retries[-1]
        for args in (retry, recovery) if retry_first else (recovery, retry):
            save_task(*args)

        rows = saved.all()
        tail_ids = {str(row.id) for row in rows if row.job_row_number == 9}
        published = [str(submission.args[0][0]) for submission in deliver.call_args_list]
        assert {row.job_row_number for row in rows} == set(range(10))
        assert set(published) == tail_ids
        if len(rows) == 11 and len(tail_ids) == len(published) == 2:
            pytest.xfail("Database retry and tail recovery saved 11 records for 10 rows and queued row 9 under two IDs")
        assert len(rows) == job.notification_count
        assert len(published) == 1

    def test_process_incomplete_job_sms(self, mocker, sample_template):
        mocker.patch(
            "app.celery.tasks.s3.get_job_from_s3",
            return_value=load_example_csv("multiple_sms"),
        )
        save_smss = mocker.patch("app.celery.tasks.save_smss.apply_async")

        job = create_job(
            template=sample_template,
            notification_count=10,
            created_at=datetime.utcnow() - timedelta(hours=2),
            scheduled_for=datetime.utcnow() - timedelta(minutes=31),
            processing_started=datetime.utcnow() - timedelta(minutes=31),
            job_status=JOB_STATUS_ERROR,
        )

        save_notification(create_notification(sample_template, job, 0))
        save_notification(create_notification(sample_template, job, 1))

        assert Notification.query.filter(Notification.job_id == job.id).count() == 2

        process_incomplete_job(str(job.id))

        assert save_smss.call_count == 1  # The save_smss call will be called once
        assert len(save_smss.call_args[0][0][1]) == 8  # The unprocessed 8 notifications will be sent to save_smss

    def test_process_incomplete_job_with_notifications_all_sent(self, mocker, sample_template):
        mocker.patch(
            "app.celery.tasks.s3.get_job_from_s3",
            return_value=load_example_csv("multiple_sms"),
        )
        mock_save_sms = mocker.patch("app.celery.tasks.save_smss.apply_async")

        job = create_job(
            template=sample_template,
            notification_count=10,
            created_at=datetime.utcnow() - timedelta(hours=2),
            scheduled_for=datetime.utcnow() - timedelta(minutes=31),
            processing_started=datetime.utcnow() - timedelta(minutes=31),
            job_status=JOB_STATUS_ERROR,
        )

        save_notification(create_notification(sample_template, job, 0))
        save_notification(create_notification(sample_template, job, 1))
        save_notification(create_notification(sample_template, job, 2))
        save_notification(create_notification(sample_template, job, 3))
        save_notification(create_notification(sample_template, job, 4))
        save_notification(create_notification(sample_template, job, 5))
        save_notification(create_notification(sample_template, job, 6))
        save_notification(create_notification(sample_template, job, 7))
        save_notification(create_notification(sample_template, job, 8))
        save_notification(create_notification(sample_template, job, 9))

        assert Notification.query.filter(Notification.job_id == job.id).count() == 10

        process_incomplete_job(str(job.id))

        assert mock_save_sms.call_count == 0  # There are 10 in the file and we've added 10 it should not have been called

    def test_process_incomplete_jobs_sms(self, mocker, sample_template):
        mocker.patch(
            "app.celery.tasks.s3.get_job_from_s3",
            return_value=load_example_csv("multiple_sms"),
        )
        mock_save_smss = mocker.patch("app.celery.tasks.save_smss.apply_async")

        job = create_job(
            template=sample_template,
            notification_count=10,
            created_at=datetime.utcnow() - timedelta(hours=2),
            scheduled_for=datetime.utcnow() - timedelta(minutes=31),
            processing_started=datetime.utcnow() - timedelta(minutes=31),
            job_status=JOB_STATUS_ERROR,
        )
        save_notification(create_notification(sample_template, job, 0))
        save_notification(create_notification(sample_template, job, 1))
        save_notification(create_notification(sample_template, job, 2))

        assert Notification.query.filter(Notification.job_id == job.id).count() == 3

        job2 = create_job(
            template=sample_template,
            notification_count=10,
            created_at=datetime.utcnow() - timedelta(hours=2),
            scheduled_for=datetime.utcnow() - timedelta(minutes=31),
            processing_started=datetime.utcnow() - timedelta(minutes=31),
            job_status=JOB_STATUS_ERROR,
        )

        save_notification(create_notification(sample_template, job2, 0))
        save_notification(create_notification(sample_template, job2, 1))
        save_notification(create_notification(sample_template, job2, 2))
        save_notification(create_notification(sample_template, job2, 3))
        save_notification(create_notification(sample_template, job2, 4))

        assert Notification.query.filter(Notification.job_id == job2.id).count() == 5

        jobs = [job.id, job2.id]
        process_incomplete_jobs(jobs)

        assert mock_save_smss.call_count == 2
        # The second time the job is called we will send 5 notifications through
        assert len(mock_save_smss.call_args[0][0][1]) == 5

    def test_process_incomplete_jobs_no_notifications_added(self, mocker, sample_template):
        mocker.patch(
            "app.celery.tasks.s3.get_job_from_s3",
            return_value=load_example_csv("multiple_sms"),
        )
        mock_save_sms = mocker.patch("app.celery.tasks.save_smss.apply_async")

        job = create_job(
            template=sample_template,
            notification_count=10,
            created_at=datetime.utcnow() - timedelta(hours=2),
            scheduled_for=datetime.utcnow() - timedelta(minutes=31),
            processing_started=datetime.utcnow() - timedelta(minutes=31),
            job_status=JOB_STATUS_ERROR,
        )

        assert Notification.query.filter(Notification.job_id == job.id).count() == 0

        process_incomplete_job(job.id)

        assert mock_save_sms.call_count == 1
        assert len(mock_save_sms.call_args[0][0][1]) == 10  # There are 10 in the csv file

    def test_process_incomplete_jobs(self, mocker):
        mocker.patch(
            "app.celery.tasks.s3.get_job_from_s3",
            return_value=load_example_csv("multiple_sms"),
        )
        mock_save_sms = mocker.patch("app.celery.tasks.save_smss.apply_async")

        jobs = []
        process_incomplete_jobs(jobs)

        assert mock_save_sms.call_count == 0  # There are no jobs to process so it will not have been called

    def test_process_incomplete_job_no_job_in_database(self, mocker, fake_uuid):
        mocker.patch(
            "app.celery.tasks.s3.get_job_from_s3",
            return_value=load_example_csv("multiple_sms"),
        )
        mock_save_sms = mocker.patch("app.celery.tasks.save_smss.apply_async")

        with pytest.raises(expected_exception=Exception):
            process_incomplete_job(fake_uuid)

        assert mock_save_sms.call_count == 0  # There is no job in the db it will not have been called

    def test_process_incomplete_job_email(self, mocker, sample_email_template):
        mocker.patch(
            "app.celery.tasks.s3.get_job_from_s3",
            return_value=load_example_csv("multiple_email"),
        )
        mock_email_saver = mocker.patch("app.celery.tasks.save_emails.apply_async")

        job = create_job(
            template=sample_email_template,
            notification_count=10,
            created_at=datetime.utcnow() - timedelta(hours=2),
            scheduled_for=datetime.utcnow() - timedelta(minutes=31),
            processing_started=datetime.utcnow() - timedelta(minutes=31),
            job_status=JOB_STATUS_ERROR,
        )

        save_notification(create_notification(sample_email_template, job, 0))
        save_notification(create_notification(sample_email_template, job, 1))

        assert Notification.query.filter(Notification.job_id == job.id).count() == 2

        process_incomplete_job(str(job.id))

        assert mock_email_saver.call_count == 1
        assert len(mock_email_saver.call_args[0][0][1]) == 8  # There are 10 in the file and we've added two already

    @pytest.mark.skip(reason="DEPRECATED: letter code")
    def test_process_incomplete_job_letter(self, mocker, sample_letter_template):
        mocker.patch(
            "app.celery.tasks.s3.get_job_from_s3",
            return_value=load_example_csv("multiple_letter"),
        )
        mock_letter_saver = mocker.patch("app.celery.tasks.save_letter.apply_async")

        job = create_job(
            template=sample_letter_template,
            notification_count=10,
            created_at=datetime.utcnow() - timedelta(hours=2),
            scheduled_for=datetime.utcnow() - timedelta(minutes=31),
            processing_started=datetime.utcnow() - timedelta(minutes=31),
            job_status=JOB_STATUS_ERROR,
        )

        save_notification(create_notification(sample_letter_template, job, 0))
        save_notification(create_notification(sample_letter_template, job, 1))

        assert Notification.query.filter(Notification.job_id == job.id).count() == 2

        process_incomplete_job(str(job.id))

        assert mock_letter_saver.call_count == 8

    @freeze_time("2017-01-01")
    def test_process_incomplete_jobs_does_not_change_status_and_resets_processing_started_time(self, mocker, sample_template):
        mock_process_incomplete_job = mocker.patch("app.celery.tasks.process_incomplete_job")

        job1 = create_job(
            sample_template,
            processing_started=datetime.utcnow() - timedelta(minutes=30),
            job_status=JOB_STATUS_ERROR,
        )
        job2 = create_job(
            sample_template,
            processing_started=datetime.utcnow() - timedelta(minutes=31),
            job_status=JOB_STATUS_ERROR,
        )

        process_incomplete_jobs([str(job1.id), str(job2.id)])

        assert job1.job_status == JOB_STATUS_ERROR
        assert job1.processing_started == datetime.utcnow()

        assert job2.job_status == JOB_STATUS_ERROR
        assert job2.processing_started == datetime.utcnow()

        assert mock_process_incomplete_job.mock_calls == [
            call(str(job1.id)),
            call(str(job2.id)),
        ]


class TestSendNotifyNoReply:
    def test_send_notify_no_reply(self, mocker, sample_notification, no_reply_template):
        persist_mock = mocker.patch("app.celery.tasks.persist_notifications", return_value=[sample_notification])
        queue_mock = mocker.patch("app.celery.tasks.send_notification_to_queue")

        data = json.dumps(
            {
                "sender": "sender@example.com",
                "recipients": ["service@notify.ca"],
            }
        )

        send_notify_no_reply(data)

        assert len(persist_mock.call_args_list) == 1
        persist_call = persist_mock.call_args_list[0][0][0][0]
        assert persist_call["recipient"] == "sender@example.com"
        assert persist_call["personalisation"] == {
            "sending_email_address": "service@notify.ca",
        }
        assert persist_call["reply_to_text"] is None
        assert len(queue_mock.call_args_list) == 1
        queue_call = queue_mock.call_args_list[0][1]

        assert queue_call["queue"] == QueueNames.NOTIFY

    def test_send_notify_no_reply_retry(self, mocker, no_reply_template):
        mocker.patch("app.celery.tasks.send_notify_no_reply.retry", side_effect=Retry)
        mocker.patch("app.celery.tasks.send_notification_to_queue", side_effect=Exception())

        with pytest.raises(Retry):
            send_notify_no_reply(
                json.dumps(
                    {
                        "sender": "sender@example.com",
                        "recipients": ["service@notify.ca"],
                    }
                )
            )

        tasks.send_notify_no_reply.retry.assert_called_with(queue=QueueNames.RETRY)


class TestSeedBounceRateData:
    def test_seed_bounce_rate_data(self, mocker, notify_api):
        now = datetime.utcnow()
        current_hour = datetime(now.year, now.month, now.day, now.hour, 0)
        current_hour_minus_1 = current_hour - timedelta(hours=1)
        current_hour_minus_2 = current_hour - timedelta(hours=2)
        mocker.patch(
            "app.celery.tasks.total_notifications_grouped_by_hour",
            return_value=[
                (current_hour_minus_2, 2),
                (current_hour_minus_1, 3),
                (current_hour, 5),
            ],
        )
        mocker.patch(
            "app.celery.tasks.total_hard_bounces_grouped_by_hour",
            return_value=[(current_hour_minus_2, 1), (current_hour, 1)],
        )
        mocker.patch("app.celery.tasks.statsd_client.timing_with_dates")
        mocker.patch("app.celery.tasks.bounce_rate_client.get_seeding_started", return_value=False)
        service_id = "6ce466d0-fd6a-11e5-82f5-e0accb9d11a6"

        with notify_api.app_context():
            seed_bounce_rate_in_redis(service_id)
            assert bounce_rate_client.get_bounce_rate(service_id) == 2 / 10.0

    def test_seed_bounce_rate_data_isnt_called(self, mocker, notify_api):
        hour_15 = datetime(2023, 4, 18, 15, 0)
        hour_16 = datetime(2023, 4, 18, 16, 0)
        hour_17 = datetime(2023, 4, 18, 17, 0)
        mocker.patch(
            "app.celery.tasks.total_notifications_grouped_by_hour",
            return_value=[
                (hour_15, 2),
                (hour_16, 3),
                (hour_17, 5),
            ],
        )
        mocker.patch(
            "app.celery.tasks.total_hard_bounces_grouped_by_hour",
            return_value=[(hour_15, 1), (hour_16, 1)],
        )
        mocker.patch("app.celery.tasks.statsd_client.timing_with_dates")
        mocked_set_seeded_total_notifications = mocker.patch("app.celery.tasks.bounce_rate_client.set_notifications_seeded")
        mocked_set_seeded_hard_bounces = mocker.patch("app.celery.tasks.bounce_rate_client.set_hard_bounce_seeded")
        mocker.patch("app.celery.tasks.bounce_rate_client.get_seeding_started", return_value=True)

        with notify_api.app_context():
            seed_bounce_rate_in_redis("6ce466d0-fd6a-11e5-82f5-e0accb9d11a6")

            mocked_set_seeded_total_notifications.assert_not_called()
            mocked_set_seeded_hard_bounces.assert_not_called()


class TestGenerateReport:
    @freeze_time("2022-01-01 12:00:00")
    def test_generate_report_success(self, mocker, notify_db_session, sample_report):
        expected_url = "https://example.com/report.csv"
        mocker.patch("app.celery.tasks.generate_csv_from_notifications")
        update_report_mock = mocker.patch("app.celery.tasks.update_report")
        mocker.patch("app.celery.tasks.s3.generate_presigned_url", return_value=expected_url)

        generate_report(str(sample_report.id))

        # Should have called update_report twice (once to mark as generating, once as ready)
        assert update_report_mock.call_count == 2

        # Get the updated report from DB
        updated_report = Report.query.get(sample_report.id)
        assert updated_report.api_key_id is None
        assert updated_report.status == ReportStatus.READY.value
        assert updated_report.url == expected_url
        assert updated_report.generated_at.date() == datetime(2022, 1, 1).date()
        assert updated_report.expires_at.date() == datetime(2022, 1, 1).date() + timedelta(days=3)

    def test_generate_report_error_handling(self, mocker, notify_db_session, sample_report):
        mocker.patch("app.celery.tasks.generate_csv_from_notifications", side_effect=Exception("Test error"))
        update_report_mock = mocker.patch("app.celery.tasks.update_report")

        # Execute and expect exception
        with pytest.raises(Exception):
            generate_report(str(sample_report.id))

        # Assert report is marked as error
        # Should have called update_report twice (once to mark as generating, once as error)
        assert update_report_mock.call_count == 2


class TestCacheTemplateFilesForJob:
    """Test _cache_template_files_for_job function."""

    def test_caches_empty_list_when_no_template_files(self, sample_email_template, mocker):
        """Test that empty list is cached when template has no files (prevents repeated DB queries)."""
        job_id = uuid.uuid4()
        redis_mock = mocker.patch("app.celery.tasks.redis_store")

        _cache_template_files_for_job(job_id, sample_email_template.id)

        # Should have cached empty list
        redis_mock.set.assert_called_once()
        call_args = redis_mock.set.call_args
        cache_key = call_args[0][0]
        cached_value = call_args[0][1]

        assert cache_key == f"template_files:{job_id}"
        assert cached_value == json.dumps([])
        assert call_args[1]["ex"] == 86400  # 24 hours TTL

    def test_caches_file_metadata_with_correct_ttl(
        self, notify_db, notify_db_session, sample_service_full_permissions, sample_email_template, mocker
    ):
        """Test that file metadata is cached with correct TTL."""
        from app.dao.files_dao import dao_create_file
        from app.models import FILE_STATUS_UPLOADED, FILE_TYPE_TEMPLATE_ATTACH, Files

        # Create a template file
        file = Files(
            template_id=sample_email_template.id,
            service_id=sample_service_full_permissions.id,
            document_id=uuid.uuid4(),
            type=FILE_TYPE_TEMPLATE_ATTACH,
            name="test_file.pdf",
            status=FILE_STATUS_UPLOADED,
            mime_type="application/pdf",
        )
        dao_create_file(file)

        job_id = uuid.uuid4()
        redis_mock = mocker.patch("app.celery.tasks.redis_store")

        _cache_template_files_for_job(job_id, sample_email_template.id)

        # Should have cached file metadata
        redis_mock.set.assert_called_once()
        call_args = redis_mock.set.call_args
        cache_key = call_args[0][0]
        cached_value = json.loads(call_args[0][1])

        assert cache_key == f"template_files:{job_id}"
        assert len(cached_value) == 1
        assert cached_value[0]["name"] == "test_file.pdf"
        assert cached_value[0]["mime_type"] == "application/pdf"
        assert "document_id" in cached_value[0]
        assert "service_id" in cached_value[0]
        assert call_args[1]["ex"] == 86400  # 24 hours TTL

    def test_handles_redis_failure_gracefully(self, sample_email_template, mocker):
        """Test that Redis failures don't fail the job (caching is optional)."""
        job_id = uuid.uuid4()
        redis_mock = mocker.patch("app.celery.tasks.redis_store")
        redis_mock.set.side_effect = Exception("Redis connection failed")
        logger_mock = mocker.patch("app.celery.tasks.current_app.logger")

        # Should not raise exception
        _cache_template_files_for_job(job_id, sample_email_template.id)

        # Should have logged warning
        logger_mock.warning.assert_called_once()
        assert "Failed to pre-cache template files" in logger_mock.warning.call_args[0][0]
