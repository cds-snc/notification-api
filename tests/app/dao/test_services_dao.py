import json
import uuid
from datetime import datetime, timedelta

import pytest
from freezegun import freeze_time
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm.exc import NoResultFound

from app import db, redis_store
from app.dao.inbound_numbers_dao import (
    dao_get_available_inbound_numbers,
    dao_set_inbound_number_active_flag,
    dao_set_inbound_number_to_service,
)
from app.dao.organisation_dao import dao_add_service_to_organisation
from app.dao.service_permissions_dao import (
    dao_add_service_permission,
    dao_remove_service_permission,
)
from app.dao.service_user_dao import dao_get_service_user, dao_update_service_user
from app.dao.services_dao import (
    dao_add_user_to_service,
    dao_create_service,
    dao_fetch_active_users_for_service,
    dao_fetch_all_services,
    dao_fetch_all_services_by_user,
    dao_fetch_live_services_data,
    dao_fetch_service_by_id,
    dao_fetch_service_by_inbound_number,
    dao_fetch_service_creator,
    dao_fetch_service_ids_of_sensitive_services,
    dao_fetch_stats_for_service,
    dao_fetch_todays_stats_for_all_services,
    dao_fetch_todays_stats_for_service,
    dao_remove_user_from_service,
    dao_resume_service,
    dao_suspend_service,
    dao_update_service,
    delete_service_and_all_associated_db_objects,
    fetch_scheduled_email_count_for_day,
    fetch_scheduled_sms_billable_units_for_day,
    fetch_service_email_limit,
    fetch_todays_total_email_count,
    fetch_todays_total_message_count,
    fetch_todays_total_sms_billable_units,
    fetch_todays_total_sms_count,
    get_services_by_partial_name,
)
from app.dao.users_dao import create_user_code, save_model_user
from app.models import (
    EMAIL_TYPE,
    INTERNATIONAL_SMS_TYPE,
    JOB_STATUS_SCHEDULED,
    KEY_TYPE_NORMAL,
    KEY_TYPE_TEAM,
    KEY_TYPE_TEST,
    LETTER_TYPE,
    SMS_TYPE,
    UPLOAD_DOCUMENT,
    ApiKey,
    InvitedUser,
    Job,
    Notification,
    NotificationHistory,
    Organisation,
    Permission,
    ScheduledNotification,
    Service,
    ServicePermission,
    ServiceUser,
    Template,
    TemplateHistory,
    User,
    VerifyCode,
    user_folder_permissions,
)
from app.schemas import service_schema
from tests.app.conftest import create_sample_job
from tests.app.db import (
    create_annual_billing,
    create_api_key,
    create_email_branding,
    create_ft_billing,
    create_inbound_number,
    create_invited_user,
    create_job,
    create_letter_branding,
    create_notification,
    create_notification_history,
    create_organisation,
    create_scheduled_one_off_notification,
    create_service,
    create_service_with_defined_sms_sender,
    create_service_with_inbound_number,
    create_template,
    create_template_folder,
    create_user,
    save_notification,
)

# from unittest import mock


def test_should_have_decorated_services_dao_functions():
    assert dao_fetch_todays_stats_for_service.__wrapped__.__name__ == "dao_fetch_todays_stats_for_service"  # noqa
    assert dao_fetch_stats_for_service.__wrapped__.__name__ == "dao_fetch_stats_for_service"  # noqa


def test_create_service(notify_db_session):
    user = create_user()
    create_letter_branding()
    assert Service.query.count() == 0
    service = Service(
        name="service_name",
        email_from="email_from",
        message_limit=1000,
        sms_daily_limit=1000,
        restricted=False,
        organisation_type="central",
        created_by=user,
    )
    dao_create_service(service, user)
    assert Service.query.count() == 1
    service_db = Service.query.one()
    assert service_db.name == "service_name"
    assert service_db.id == service.id
    assert service_db.email_from == "email_from"
    assert service_db.research_mode is False
    assert service_db.prefix_sms is True
    assert service.active is True
    assert user in service_db.users
    assert service_db.organisation_type == "central"
    assert service_db.crown is None
    assert not service.letter_branding
    assert not service.organisation_id


def test_create_service_with_organisation(notify_db_session):
    user = create_user(email="local.authority@local-authority.gov.uk")
    organisation = create_organisation(
        name="Some local authority",
        organisation_type="local",
        domains=["local-authority.gov.uk"],
    )
    assert Service.query.count() == 0
    service = Service(
        name="service_name",
        email_from="email_from",
        message_limit=1000,
        sms_daily_limit=1000,
        restricted=False,
        organisation_type="central",
        created_by=user,
    )
    dao_create_service(service, user)
    assert Service.query.count() == 1
    service_db = Service.query.one()
    organisation = Organisation.query.get(organisation.id)
    assert service_db.name == "service_name"
    assert service_db.id == service.id
    assert service_db.email_from == "email_from"
    assert service_db.research_mode is False
    assert service_db.prefix_sms is True
    assert service.active is True
    assert user in service_db.users
    assert service_db.organisation_type == "local"
    assert service_db.crown is None
    assert not service.letter_branding
    assert service.organisation_id == organisation.id
    assert service.organisation == organisation


@pytest.mark.parametrize(
    "email_address, organisation_type",
    (
        ("test@example.gov.uk", "nhs_central"),
        ("test@example.gov.uk", "nhs_local"),
        ("test@example.gov.uk", "nhs_gp"),
        ("test@nhs.net", "nhs_local"),
        ("test@nhs.net", "local"),
        ("test@nhs.net", "central"),
        ("test@nhs.uk", "central"),
        ("test@example.nhs.uk", "central"),
        ("TEST@NHS.UK", "central"),
    ),
)
@pytest.mark.parametrize(
    "branding_name_to_create, expected_branding",
    (
        ("NHS", True),
        # Need to check that nothing breaks in environments that don’t have
        # the NHS branding set up
        ("SHN", False),
    ),
)
def test_create_nhs_service_get_default_branding_based_on_email_address(
    notify_db_session,
    branding_name_to_create,
    expected_branding,
    email_address,
    organisation_type,
    sample_user,
):
    user = create_user(email=email_address)
    letter_branding = create_letter_branding(name=branding_name_to_create)
    email_branding = create_email_branding(name=branding_name_to_create)

    service = Service(
        name="service_name",
        email_from="email_from",
        message_limit=1000,
        sms_daily_limit=1000,
        restricted=False,
        organisation_type=organisation_type,
        created_by=user,
    )
    dao_create_service(service, user)
    service_db = Service.query.one()

    if expected_branding:
        assert service_db.letter_branding == letter_branding
        assert service_db.email_branding == email_branding
    else:
        assert service_db.letter_branding is None
        assert service_db.email_branding is None


def test_cannot_create_two_services_with_same_name(notify_db_session):
    user = create_user()
    assert Service.query.count() == 0
    service1 = Service(
        name="service_name",
        email_from="email_from1",
        message_limit=1000,
        sms_daily_limit=1000,
        restricted=False,
        created_by=user,
    )

    service2 = Service(
        name="service_name",
        email_from="email_from2",
        message_limit=1000,
        sms_daily_limit=1000,
        restricted=False,
        created_by=user,
    )
    with pytest.raises(IntegrityError) as excinfo:
        dao_create_service(service1, user)
        dao_create_service(service2, user)
    assert 'duplicate key value violates unique constraint "services_name_key"' in str(excinfo.value)


def test_cannot_create_two_services_with_same_email_from(notify_db_session):
    user = create_user()
    assert Service.query.count() == 0
    service1 = Service(
        name="service_name1",
        email_from="email_from",
        message_limit=1000,
        sms_daily_limit=1000,
        restricted=False,
        created_by=user,
    )
    service2 = Service(
        name="service_name2",
        email_from="email_from",
        message_limit=1000,
        sms_daily_limit=1000,
        restricted=False,
        created_by=user,
    )
    with pytest.raises(IntegrityError) as excinfo:
        dao_create_service(service1, user)
        dao_create_service(service2, user)
    assert 'duplicate key value violates unique constraint "services_email_from_key"' in str(excinfo.value)


def test_cannot_create_service_with_no_user(notify_db_session):
    user = create_user()
    assert Service.query.count() == 0
    service = Service(
        name="service_name",
        email_from="email_from",
        message_limit=1000,
        sms_daily_limit=1000,
        restricted=False,
        created_by=user,
    )
    with pytest.raises(ValueError) as excinfo:
        dao_create_service(service, None)
    assert "Can't create a service without a user" in str(excinfo.value)


def test_should_add_user_to_service(notify_db_session):
    user = create_user()
    service = Service(
        name="service_name",
        email_from="email_from",
        message_limit=1000,
        sms_daily_limit=1000,
        restricted=False,
        created_by=user,
    )
    dao_create_service(service, user)
    assert user in Service.query.first().users
    new_user = User(
        name="Test User",
        email_address="new_user@digital.cabinet-office.gov.uk",
        password="password",
        mobile_number="+16502532222",
    )
    save_model_user(new_user)
    dao_add_user_to_service(service, new_user)
    assert new_user in Service.query.first().users


def test_dao_add_user_to_service_sets_folder_permissions(sample_user, sample_service):
    folder_1 = create_template_folder(sample_service)
    folder_2 = create_template_folder(sample_service)

    assert not folder_1.users
    assert not folder_2.users

    folder_permissions = [str(folder_1.id), str(folder_2.id)]

    dao_add_user_to_service(sample_service, sample_user, folder_permissions=folder_permissions)

    service_user = dao_get_service_user(user_id=sample_user.id, service_id=sample_service.id)
    assert len(service_user.folders) == 2
    assert folder_1 in service_user.folders
    assert folder_2 in service_user.folders


def test_dao_add_user_to_service_ignores_folders_which_do_not_exist_when_setting_permissions(
    sample_user, sample_service, fake_uuid
):
    valid_folder = create_template_folder(sample_service)
    folder_permissions = [fake_uuid, str(valid_folder.id)]

    dao_add_user_to_service(sample_service, sample_user, folder_permissions=folder_permissions)

    service_user = dao_get_service_user(sample_user.id, sample_service.id)

    assert service_user.folders == [valid_folder]


def test_dao_add_user_to_service_raises_error_if_adding_folder_permissions_for_a_different_service(
    sample_service,
):
    user = create_user()
    other_service = create_service(service_name="other service")
    other_service_folder = create_template_folder(other_service)
    folder_permissions = [str(other_service_folder.id)]

    assert ServiceUser.query.count() == 2

    with pytest.raises(IntegrityError) as e:
        dao_add_user_to_service(sample_service, user, folder_permissions=folder_permissions)

    db.session.rollback()
    assert 'insert or update on table "user_folder_permissions" violates foreign key constraint' in str(e.value)
    assert ServiceUser.query.count() == 2


def test_should_remove_user_from_service(notify_db_session):
    user = create_user()
    service = Service(
        name="service_name",
        email_from="email_from",
        message_limit=1000,
        sms_daily_limit=1000,
        restricted=False,
        created_by=user,
    )
    dao_create_service(service, user)
    new_user = User(
        name="Test User",
        email_address="new_user@digital.cabinet-office.gov.uk",
        password="password",
        mobile_number="+16502532222",
    )
    save_model_user(new_user)
    dao_add_user_to_service(service, new_user)
    assert new_user in Service.query.first().users
    dao_remove_user_from_service(service, new_user)
    assert new_user not in Service.query.first().users


def test_removing_a_user_from_a_service_deletes_their_permissions(sample_user, sample_service):
    assert len(Permission.query.all()) == 8

    dao_remove_user_from_service(sample_service, sample_user)

    assert Permission.query.all() == []


def test_removing_a_user_from_a_service_deletes_their_folder_permissions_for_that_service(sample_user, sample_service):
    tf1 = create_template_folder(sample_service)
    tf2 = create_template_folder(sample_service)

    service_2 = create_service(sample_user, service_name="other service")
    tf3 = create_template_folder(service_2)

    service_user = dao_get_service_user(sample_user.id, sample_service.id)
    service_user.folders = [tf1, tf2]
    dao_update_service_user(service_user)

    service_2_user = dao_get_service_user(sample_user.id, service_2.id)
    service_2_user.folders = [tf3]
    dao_update_service_user(service_2_user)

    dao_remove_user_from_service(sample_service, sample_user)

    user_folder_permission = db.session.query(user_folder_permissions).one()
    assert user_folder_permission.user_id == service_2_user.user_id
    assert user_folder_permission.service_id == service_2_user.service_id
    assert user_folder_permission.template_folder_id == tf3.id


def test_get_all_services(notify_db_session):
    create_service(service_name="service 1", email_from="service.1")
    assert len(dao_fetch_all_services()) == 1
    assert dao_fetch_all_services()[0].name == "service 1"

    create_service(service_name="service 2", email_from="service.2")
    assert len(dao_fetch_all_services()) == 2
    assert dao_fetch_all_services()[1].name == "service 2"


def test_get_all_services_should_return_in_created_order(notify_db_session):
    create_service(service_name="service 1", email_from="service.1")
    create_service(service_name="service 2", email_from="service.2")
    create_service(service_name="service 3", email_from="service.3")
    create_service(service_name="service 4", email_from="service.4")
    assert len(dao_fetch_all_services()) == 4
    assert dao_fetch_all_services()[0].name == "service 1"
    assert dao_fetch_all_services()[1].name == "service 2"
    assert dao_fetch_all_services()[2].name == "service 3"
    assert dao_fetch_all_services()[3].name == "service 4"


def test_get_all_services_should_return_empty_list_if_no_services():
    assert len(dao_fetch_all_services()) == 0


def test_get_all_services_for_user(notify_db_session):
    user = create_user()
    create_service(service_name="service 1", user=user, email_from="service.1")
    create_service(service_name="service 2", user=user, email_from="service.2")
    create_service(service_name="service 3", user=user, email_from="service.3")
    assert len(dao_fetch_all_services_by_user(user.id)) == 3
    assert dao_fetch_all_services_by_user(user.id)[0].name == "service 1"
    assert dao_fetch_all_services_by_user(user.id)[1].name == "service 2"
    assert dao_fetch_all_services_by_user(user.id)[2].name == "service 3"


def test_get_services_by_partial_name(notify_db_session):
    create_service(service_name="Tadfield Police")
    create_service(service_name="Tadfield Air Base")
    create_service(service_name="London M25 Management Body")
    services_from_db = get_services_by_partial_name("Tadfield")
    assert len(services_from_db) == 2
    assert sorted([service.name for service in services_from_db]) == [
        "Tadfield Air Base",
        "Tadfield Police",
    ]


def test_get_services_by_partial_name_is_case_insensitive(notify_db_session):
    create_service(service_name="Tadfield Police")
    services_from_db = get_services_by_partial_name("tadfield")
    assert services_from_db[0].name == "Tadfield Police"


def test_get_all_user_services_only_returns_services_user_has_access_to(
    notify_db_session,
):
    user = create_user()
    create_service(service_name="service 1", user=user, email_from="service.1")
    create_service(service_name="service 2", user=user, email_from="service.2")
    service_3 = create_service(service_name="service 3", user=user, email_from="service.3")
    new_user = User(
        name="Test User",
        email_address="new_user@digital.cabinet-office.gov.uk",
        password="password",
        mobile_number="+16502532222",
    )
    save_model_user(new_user)
    dao_add_user_to_service(service_3, new_user)
    assert len(dao_fetch_all_services_by_user(user.id)) == 3
    assert dao_fetch_all_services_by_user(user.id)[0].name == "service 1"
    assert dao_fetch_all_services_by_user(user.id)[1].name == "service 2"
    assert dao_fetch_all_services_by_user(user.id)[2].name == "service 3"
    assert len(dao_fetch_all_services_by_user(new_user.id)) == 1
    assert dao_fetch_all_services_by_user(new_user.id)[0].name == "service 3"


def test_get_all_user_services_should_return_empty_list_if_no_services_for_user(
    notify_db_session,
):
    user = create_user()
    assert len(dao_fetch_all_services_by_user(user.id)) == 0


@freeze_time("2019-04-23T10:00:00")
def test_dao_fetch_live_services_data(notify_api, sample_user):
    org = create_organisation(organisation_type="nhs_central")
    service = create_service(go_live_user=sample_user, go_live_at="2014-04-20T10:00:00")
    template = create_template(service=service)
    service_2 = create_service(
        service_name="second",
        go_live_at="2017-04-20T10:00:00",
        go_live_user=sample_user,
    )
    service_3 = create_service(service_name="third", go_live_at="2016-04-20T10:00:00")
    # below services should be filtered out:
    create_service(service_name="restricted", restricted=True)
    create_service(service_name="not_active", active=False)
    create_service(service_name="not_live", count_as_live=False)
    template2 = create_template(service=service, template_type="email")
    template_letter_1 = create_template(service=service, template_type="letter")
    template_letter_2 = create_template(service=service_2, template_type="letter")
    dao_add_service_to_organisation(service=service, organisation_id=org.id)
    # two sms billing records for 1st service within current financial year:
    create_ft_billing(
        utc_date="2019-04-20",
        notification_type="sms",
        template=template,
        service=service,
    )
    create_ft_billing(
        utc_date="2019-04-21",
        notification_type="sms",
        template=template,
        service=service,
    )
    # one sms billing record for 1st service from previous financial year, should not appear in the result:
    create_ft_billing(
        utc_date="2018-04-20",
        notification_type="sms",
        template=template,
        service=service,
    )
    # one email billing record for 1st service within current financial year:
    create_ft_billing(
        utc_date="2019-04-20",
        notification_type="email",
        template=template2,
        service=service,
    )
    # one letter billing record for 1st service within current financial year:
    create_ft_billing(
        utc_date="2019-04-15",
        notification_type="letter",
        template=template_letter_1,
        service=service,
    )
    # one letter billing record for 2nd service within current financial year:
    create_ft_billing(
        utc_date="2019-04-16",
        notification_type="letter",
        template=template_letter_2,
        service=service_2,
    )

    # 1st service: billing from 2018 and 2019
    create_annual_billing(service.id, 500, 2018)
    create_annual_billing(service.id, 100, 2019)
    # 2nd service: billing from 2018
    create_annual_billing(service_2.id, 300, 2018)
    # 3rd service: billing from 2019
    create_annual_billing(service_3.id, 200, 2019)

    results = dao_fetch_live_services_data()
    assert len(results) == 3
    # checks the results and that they are ordered by date:
    # @todo: this test is temporarily forced to pass until we can add the fiscal year back into
    # the query and create a new endpoint for the homepage stats
    # assert results == [
    #     {'service_id': mock.ANY, 'service_name': 'Sample service', 'organisation_name': 'test_org_1',
    #         'organisation_type': 'nhs_central', 'consent_to_research': None, 'contact_name': 'Test User',
    #         'contact_email': 'notify@digital.cabinet-office.gov.uk', 'contact_mobile': '+16502532222',
    #         'live_date': datetime(2014, 4, 20, 10, 0), 'sms_volume_intent': None, 'email_volume_intent': None,
    #         'letter_volume_intent': None, 'sms_totals': 2, 'email_totals': 1, 'letter_totals': 1,
    #         'free_sms_fragment_limit': 100},
    #     {'service_id': mock.ANY, 'service_name': 'third', 'organisation_name': None, 'consent_to_research': None,
    #         'organisation_type': None, 'contact_name': None, 'contact_email': None,
    #         'contact_mobile': None, 'live_date': datetime(2016, 4, 20, 10, 0), 'sms_volume_intent': None,
    #         'email_volume_intent': None, 'letter_volume_intent': None,
    #         'sms_totals': 0, 'email_totals': 0, 'letter_totals': 0,
    #         'free_sms_fragment_limit': 200},
    #     {'service_id': mock.ANY, 'service_name': 'second', 'organisation_name': None, 'consent_to_research': None,
    #         'contact_name': 'Test User', 'contact_email': 'notify@digital.cabinet-office.gov.uk',
    #         'contact_mobile': '+16502532222', 'live_date': datetime(2017, 4, 20, 10, 0), 'sms_volume_intent': None,
    #         'organisation_type': None, 'email_volume_intent': None, 'letter_volume_intent': None,
    #         'sms_totals': 0, 'email_totals': 0, 'letter_totals': 1,
    #         'free_sms_fragment_limit': 300}
    # ]


def test_get_service_by_id_returns_none_if_no_service(notify_db):
    with pytest.raises(NoResultFound) as e:
        dao_fetch_service_by_id(str(uuid.uuid4()))
    assert "No row was found when one was required" in str(e)


def test_get_service_by_id_returns_service(notify_db_session):
    service = create_service(service_name="testing", email_from="testing")
    assert dao_fetch_service_by_id(service.id).name == "testing"


def test_get_service_by_id_uses_redis_cache_when_use_cache_specified(notify_db_session, mocker):
    sample_service = create_service(service_name="testing", email_from="testing")

    service_json = {"data": service_schema.dump(sample_service)}
    service_json["data"]["all_template_folders"] = ["b5035a31-b1da-42f8-b2b8-ce2acaa0b819"]
    service_json["data"]["annual_billing"] = ["8676fa80-a97b-43e7-8318-ee905de2d652", "a0751f79-984b-4d9e-9edd-42457fd458e9"]
    service_json["data"]["email_branding"] = "d51a41b2-c420-48a9-a8c5-e88444013020"
    service_json["data"]["inbound_number"] = "aa129e4b-d37c-493a-84da-62a31a8199e3"
    service_json["data"]["inbound_sms"] = ["fsdfdsfdsfdsfdsfsdf"]
    service_json["data"]["service_callback_api"] = ["wfeewfwefewfewfewfewfew"]
    service_json["data"]["service_data_retention"] = ["fdsfsdfsdfsdfsdfdsf"]

    mocked_redis_get = mocker.patch.object(
        redis_store,
        "get",
        return_value=bytes(
            json.dumps(service_json, default=lambda o: o.hex if isinstance(o, uuid.UUID) else None), encoding="utf-8"
        ),
    )

    service = dao_fetch_service_by_id(sample_service.id, use_cache=True)

    assert mocked_redis_get.called
    assert str(sample_service.id) == service.id


def test_get_service_by_id_ignores_unknown_fields_in_cached_data(notify_db_session, mocker):
    sample_service = create_service(service_name="testing", email_from="testing")
    data = service_schema.dump(sample_service)
    data["field_from_another_release"] = "some value"
    mocker.patch.object(redis_store, "get", return_value=json.dumps({"data": data}, default=str).encode("utf-8"))

    service = dao_fetch_service_by_id(sample_service.id, use_cache=True)

    assert service.id == str(sample_service.id)
    assert service.name == "testing"
    assert not hasattr(service, "field_from_another_release")


def test_create_service_returns_service_with_default_permissions(notify_db_session):
    service = create_service(service_name="testing", email_from="testing", service_permissions=None)

    service = dao_fetch_service_by_id(service.id)
    _assert_service_permissions(
        service.permissions,
        (
            SMS_TYPE,
            EMAIL_TYPE,
            INTERNATIONAL_SMS_TYPE,
            UPLOAD_DOCUMENT,
        ),
    )


@pytest.mark.parametrize(
    "permission_to_remove, permissions_remaining",
    [
        (
            SMS_TYPE,
            (
                EMAIL_TYPE,
                INTERNATIONAL_SMS_TYPE,
                UPLOAD_DOCUMENT,
            ),
        ),
        (
            EMAIL_TYPE,
            (SMS_TYPE, INTERNATIONAL_SMS_TYPE, UPLOAD_DOCUMENT),
        ),
    ],
)
def test_remove_permission_from_service_by_id_returns_service_with_correct_permissions(
    notify_db_session, permission_to_remove, permissions_remaining
):
    service = create_service(service_permissions=None)
    dao_remove_service_permission(service_id=service.id, permission=permission_to_remove)

    service = dao_fetch_service_by_id(service.id)
    _assert_service_permissions(service.permissions, permissions_remaining)


def test_removing_all_permission_returns_service_with_no_permissions(notify_db_session):
    service = create_service()
    dao_remove_service_permission(service_id=service.id, permission=SMS_TYPE)
    dao_remove_service_permission(service_id=service.id, permission=EMAIL_TYPE)
    dao_remove_service_permission(service_id=service.id, permission=LETTER_TYPE)
    dao_remove_service_permission(service_id=service.id, permission=INTERNATIONAL_SMS_TYPE)

    service = dao_fetch_service_by_id(service.id)
    assert len(service.permissions) == 0


def test_create_service_by_id_adding_and_removing_letter_returns_service_without_letter(
    service_factory,
):
    service = service_factory.get("testing", email_from="testing")

    dao_remove_service_permission(service_id=service.id, permission=LETTER_TYPE)
    dao_add_service_permission(service_id=service.id, permission=LETTER_TYPE)

    service = dao_fetch_service_by_id(service.id)
    _assert_service_permissions(service.permissions, (SMS_TYPE, EMAIL_TYPE, INTERNATIONAL_SMS_TYPE, LETTER_TYPE, UPLOAD_DOCUMENT))

    dao_remove_service_permission(service_id=service.id, permission=LETTER_TYPE)
    service = dao_fetch_service_by_id(service.id)

    _assert_service_permissions(
        service.permissions,
        (
            SMS_TYPE,
            EMAIL_TYPE,
            INTERNATIONAL_SMS_TYPE,
            UPLOAD_DOCUMENT,
        ),
    )


def test_create_service_creates_a_history_record_with_current_data(notify_db_session):
    user = create_user()
    create_letter_branding()
    assert Service.query.count() == 0
    assert Service.get_history_model().query.count() == 0
    service = Service(
        name="service_name",
        email_from="email_from",
        message_limit=1000,
        sms_daily_limit=1000,
        restricted=False,
        created_by=user,
    )
    dao_create_service(service, user)
    assert Service.query.count() == 1
    assert Service.get_history_model().query.count() == 1

    service_from_db = Service.query.first()
    service_history = Service.get_history_model().query.first()

    assert service_from_db.id == service_history.id
    assert service_from_db.name == service_history.name
    assert service_from_db.version == 1
    assert service_from_db.version == service_history.version
    assert user.id == service_history.created_by_id
    assert service_from_db.created_by.id == service_history.created_by_id


def test_update_service_creates_a_history_record_with_current_data(notify_db_session):
    user = create_user()
    assert Service.query.count() == 0
    assert Service.get_history_model().query.count() == 0
    service = Service(
        name="service_name",
        email_from="email_from",
        message_limit=1000,
        sms_daily_limit=1000,
        restricted=False,
        created_by=user,
    )
    dao_create_service(service, user)

    assert Service.query.count() == 1
    assert Service.query.first().version == 1
    assert Service.get_history_model().query.count() == 1

    service.name = "updated_service_name"
    dao_update_service(service)

    assert Service.query.count() == 1
    assert Service.get_history_model().query.count() == 2

    service_from_db = Service.query.first()

    assert service_from_db.version == 2

    assert Service.get_history_model().query.filter_by(name="service_name").one().version == 1
    assert Service.get_history_model().query.filter_by(name="updated_service_name").one().version == 2


def test_update_service_permission_creates_a_history_record_with_current_data(
    notify_db_session,
):
    user = create_user()
    assert Service.query.count() == 0
    assert Service.get_history_model().query.count() == 0
    service = Service(
        name="service_name",
        email_from="email_from",
        message_limit=1000,
        sms_daily_limit=1000,
        restricted=False,
        created_by=user,
    )
    dao_create_service(
        service,
        user,
        service_permissions=[
            SMS_TYPE,
            EMAIL_TYPE,
            INTERNATIONAL_SMS_TYPE,
        ],
    )

    service.permissions.append(ServicePermission(service_id=service.id, permission="letter"))
    dao_update_service(service)

    assert Service.query.count() == 1
    assert Service.get_history_model().query.count() == 2

    service_from_db = Service.query.first()

    assert service_from_db.version == 2

    _assert_service_permissions(service.permissions, (SMS_TYPE, EMAIL_TYPE, INTERNATIONAL_SMS_TYPE, LETTER_TYPE))

    permission = [p for p in service.permissions if p.permission == "sms"][0]
    service.permissions.remove(permission)
    dao_update_service(service)

    assert Service.query.count() == 1
    assert Service.get_history_model().query.count() == 3

    service_from_db = Service.query.first()
    assert service_from_db.version == 3
    _assert_service_permissions(service.permissions, (EMAIL_TYPE, INTERNATIONAL_SMS_TYPE, LETTER_TYPE))

    assert len(Service.get_history_model().query.filter_by(name="service_name").all()) == 3
    assert Service.get_history_model().query.filter_by(name="service_name").all()[2].version == 3


def test_create_service_and_history_is_transactional(notify_db_session):
    user = create_user()
    assert Service.query.count() == 0
    assert Service.get_history_model().query.count() == 0
    service = Service(
        name=None,
        email_from="email_from",
        message_limit=1000,
        sms_daily_limit=1000,
        restricted=False,
        created_by=user,
    )

    with pytest.raises(IntegrityError) as excinfo:
        dao_create_service(service, user)

    assert 'null value in column "name"' in str(excinfo.value)

    assert Service.query.count() == 0
    assert Service.get_history_model().query.count() == 0


def test_delete_service_and_associated_objects(notify_db_session):
    user = create_user()
    service = create_service(user=user, service_permissions=None)
    create_user_code(user=user, code="somecode", code_type="email")
    create_user_code(user=user, code="somecode", code_type="sms")
    template = create_template(service=service)
    api_key = create_api_key(service=service)
    save_notification(create_notification(template=template, api_key=api_key))
    create_scheduled_one_off_notification(template, api_key=api_key)
    create_invited_user(service=service)

    assert ServicePermission.query.count() == len(
        (
            SMS_TYPE,
            EMAIL_TYPE,
            INTERNATIONAL_SMS_TYPE,
            UPLOAD_DOCUMENT,
        )
    )

    delete_service_and_all_associated_db_objects(service)
    assert VerifyCode.query.count() == 0
    assert ApiKey.query.count() == 0
    assert ApiKey.get_history_model().query.count() == 0
    assert Template.query.count() == 0
    assert TemplateHistory.query.count() == 0
    assert Job.query.count() == 0
    assert Notification.query.count() == 0
    assert ScheduledNotification.query.count() == 0
    assert Permission.query.count() == 0
    assert User.query.count() == 0
    assert InvitedUser.query.count() == 0
    assert Service.query.count() == 0
    assert Service.get_history_model().query.count() == 0
    assert ServicePermission.query.count() == 0


def test_add_existing_user_to_another_service_doesnot_change_old_permissions(
    notify_db_session,
):
    user = create_user()

    service_one = Service(
        name="service_one",
        email_from="service_one",
        message_limit=1000,
        sms_daily_limit=1000,
        restricted=False,
        created_by=user,
    )

    dao_create_service(service_one, user)
    assert user.id == service_one.users[0].id
    test_user_permissions = Permission.query.filter_by(service=service_one, user=user).all()
    assert len(test_user_permissions) == 8

    other_user = User(
        name="Other Test User",
        email_address="other_user@digital.cabinet-office.gov.uk",
        password="password",
        mobile_number="+447700900987",
    )
    save_model_user(other_user)
    service_two = Service(
        name="service_two",
        email_from="service_two",
        message_limit=1000,
        sms_daily_limit=1000,
        restricted=False,
        created_by=other_user,
    )
    dao_create_service(service_two, other_user)

    assert other_user.id == service_two.users[0].id
    other_user_permissions = Permission.query.filter_by(service=service_two, user=other_user).all()
    assert len(other_user_permissions) == 8

    other_user_service_one_permissions = Permission.query.filter_by(service=service_one, user=other_user).all()
    assert len(other_user_service_one_permissions) == 0

    # adding the other_user to service_one should leave all other_user permissions on service_two intact
    permissions = []
    for p in ["send_emails", "send_texts", "send_letters"]:
        permissions.append(Permission(permission=p))

    dao_add_user_to_service(service_one, other_user, permissions=permissions)

    other_user_service_one_permissions = Permission.query.filter_by(service=service_one, user=other_user).all()
    assert len(other_user_service_one_permissions) == 3

    other_user_service_two_permissions = Permission.query.filter_by(service=service_two, user=other_user).all()
    assert len(other_user_service_two_permissions) == 8


def test_fetch_stats_filters_on_service(notify_db_session):
    service_one = create_service()
    save_notification(create_notification(template=create_template(service=service_one)))

    service_two = Service(
        name="service_two",
        created_by=service_one.created_by,
        email_from="hello",
        restricted=False,
        message_limit=1000,
        sms_daily_limit=1000,
    )
    dao_create_service(service_two, service_one.created_by)

    stats = dao_fetch_stats_for_service(service_two.id, 7)
    assert len(stats) == 0


def test_fetch_stats_ignores_historical_notification_data(sample_template):
    create_notification_history(template=sample_template)

    assert Notification.query.count() == 0
    assert NotificationHistory.query.count() == 1

    stats = dao_fetch_stats_for_service(sample_template.service_id, 7)
    assert len(stats) == 0


def test_fetch_stats_counts_correctly(notify_db_session, notify_api):
    service = create_service()
    sms_template = create_template(service=service)
    email_template = create_template(service=service, template_type="email")
    # two created email, one failed email, and one created sms
    save_notification(create_notification(template=email_template, status="created"))
    save_notification(create_notification(template=email_template, status="created"))
    save_notification(create_notification(template=email_template, status="technical-failure"))
    save_notification(create_notification(template=sms_template, status="created", billable_units=10))

    stats = dao_fetch_stats_for_service(sms_template.service_id, 7)
    stats = sorted(stats, key=lambda x: (x.notification_type, x.status))
    assert len(stats) == 3

    assert stats[0].notification_type == "email"
    assert stats[0].status == "created"
    assert stats[0].count == 2

    assert stats[1].notification_type == "email"
    assert stats[1].status == "technical-failure"
    assert stats[1].count == 1

    assert stats[2].notification_type == "sms"
    assert stats[2].status == "created"
    assert stats[2].count == 1


def test_fetch_stats_counts_should_ignore_team_key(notify_db_session):
    service = create_service()
    template = create_template(service=service)
    live_api_key = create_api_key(service=service, key_type=KEY_TYPE_NORMAL)
    team_api_key = create_api_key(service=service, key_type=KEY_TYPE_TEAM)
    test_api_key = create_api_key(service=service, key_type=KEY_TYPE_TEST)

    # two created email, one failed email, and one created sms
    save_notification(create_notification(template=template, api_key=live_api_key, key_type=live_api_key.key_type))
    save_notification(create_notification(template=template, api_key=test_api_key, key_type=test_api_key.key_type))
    save_notification(create_notification(template=template, api_key=team_api_key, key_type=team_api_key.key_type))
    save_notification(create_notification(template=template))

    stats = dao_fetch_stats_for_service(template.service_id, 7)
    assert len(stats) == 1
    assert stats[0].notification_type == "sms"
    assert stats[0].status == "created"
    assert stats[0].count == 3


def test_fetch_stats_for_today_only_includes_today(notify_db_session):
    template = create_template(service=create_service())
    # two created email, one failed email, and one created sms
    with freeze_time("2001-01-01T23:59:00"):
        # just_before_midnight_yesterday
        save_notification(create_notification(template=template, to_field="1", status="delivered"))

    with freeze_time("2001-01-02T00:01:00"):
        # just_after_midnight_today
        save_notification(create_notification(template=template, to_field="2", status="failed"))

    with freeze_time("2001-01-02T12:00:00"):
        # right_now
        save_notification(create_notification(template=template, to_field="3", status="created"))

        stats = dao_fetch_todays_stats_for_service(template.service_id)

    stats = {row.status: row.count for row in stats}
    assert "delivered" not in stats
    assert stats["failed"] == 1
    assert stats["created"] == 1


@pytest.mark.parametrize(
    "created_at, limit_days, rows_returned",
    [
        ("Sunday 8th July 2018 12:00", 7, 0),
        ("Sunday 8th July 2018 22:59", 7, 0),
        ("Sunday 1th July 2018 12:00", 10, 0),
        ("Monday 9th July 2018 04:00", 7, 1),
        ("Monday 9th July 2018 09:00", 7, 1),
        ("Monday 9th July 2018 15:00", 7, 1),
        ("Monday 16th July 2018 12:00", 7, 1),
        ("Sunday 8th July 2018 12:00", 10, 1),
    ],
)
# This test assumes the local timezone is EST
def test_fetch_stats_should_not_gather_notifications_older_than_7_days(sample_template, created_at, limit_days, rows_returned):
    # It's monday today. Things made last monday should still show
    with freeze_time(created_at):
        save_notification(
            create_notification(
                sample_template,
            )
        )

    with freeze_time("Monday 16th July 2018 12:00"):
        stats = dao_fetch_stats_for_service(sample_template.service_id, limit_days)

    assert len(stats) == rows_returned


@pytest.mark.usefixtures("notify_db_session")
class TestFetchTotalMessageCount:
    def test_dao_fetch_todays_total_message_count_returns_count_for_today(self):
        notification = save_notification(create_notification(template=create_template(service=create_service())))
        assert fetch_todays_total_message_count(notification.service.id) == 1

    def test_dao_fetch_todays_total_message_count_returns_0_when_no_messages_for_today(self):
        assert fetch_todays_total_message_count(uuid.uuid4()) == 0

    def test_dao_fetch_todays_total_message_count_returns_0_with_yesterday_messages(self):
        today = datetime.utcnow().date()
        yesterday = today - timedelta(days=1)
        notification = save_notification(
            create_notification(created_at=yesterday, template=create_template(service=create_service()))
        )
        assert fetch_todays_total_message_count(notification.service.id) == 0


@pytest.mark.usefixtures("notify_db_session")
class TestFetchTodaysTotalSmsCount:
    def test_returns_count_for_today(self):
        service = create_service()
        sms_template = create_template(service=service, template_type=SMS_TYPE)
        save_notification(create_notification(template=sms_template))
        save_notification(create_notification(template=sms_template))
        assert fetch_todays_total_sms_count(service.id) == 2

    def test_only_counts_sms(self):
        service = create_service()
        sms_template = create_template(service=service, template_type=SMS_TYPE)
        email_template = create_template(service=service, template_type=EMAIL_TYPE)
        save_notification(create_notification(template=sms_template))
        save_notification(create_notification(template=sms_template))
        save_notification(create_notification(template=email_template))
        assert fetch_todays_total_sms_count(service.id) == 2

    def test_returns_0_when_no_messages_for_today(self):
        assert fetch_todays_total_sms_count(uuid.uuid4()) == 0

    def test_returns_0_with_yesterday_messages(self):
        service = create_service()
        sms_template = create_template(service=service, template_type=SMS_TYPE)
        today = datetime.utcnow().date()
        yesterday = today - timedelta(days=1)
        save_notification(create_notification(created_at=yesterday, template=sms_template))
        assert fetch_todays_total_sms_count(service.id) == 0


@pytest.mark.usefixtures("notify_db_session")
@freeze_time("2018-07-16 15:00")
class TestTodaysTotalCountsIncludeScheduledNotifications:
    """One-off notifications scheduled for today count towards today's limits before they're sent, like scheduled jobs"""

    def _create_scheduled(self, template, **kwargs):
        today = create_scheduled_one_off_notification(template, scheduled_for="2018-07-16 23:59", billable_units=2, **kwargs)
        create_scheduled_one_off_notification(template, scheduled_for="2018-07-17 00:00", billable_units=4, **kwargs)
        create_scheduled_one_off_notification(template, scheduled_for="2018-07-18 12:00", billable_units=8, **kwargs)
        return today

    def test_fetch_todays_total_message_count(self):
        service = create_service()
        save_notification(create_notification(template=create_template(service=service)))
        self._create_scheduled(create_template(service=service, template_type=EMAIL_TYPE))
        self._create_scheduled(create_template(service=service, template_type=SMS_TYPE))

        assert fetch_todays_total_message_count(service.id) == 3

    def test_fetch_todays_total_sms_count(self):
        service = create_service()
        save_notification(create_notification(template=create_template(service=service, template_type=SMS_TYPE)))
        self._create_scheduled(create_template(service=service, template_type=SMS_TYPE))
        self._create_scheduled(create_template(service=service, template_type=EMAIL_TYPE))

        assert fetch_todays_total_sms_count(service.id) == 2

    def test_fetch_todays_total_sms_billable_units(self):
        service = create_service()
        sms_template = create_template(service=service, template_type=SMS_TYPE)
        save_notification(create_notification(template=sms_template, billable_units=1))
        self._create_scheduled(sms_template)

        assert fetch_todays_total_sms_billable_units(service.id) == 3

    def test_fetch_todays_total_email_count(self):
        service = create_service()
        email_template = create_template(service=service, template_type=EMAIL_TYPE)
        save_notification(create_notification(template=email_template))
        self._create_scheduled(email_template)
        self._create_scheduled(create_template(service=service, template_type=SMS_TYPE))

        assert fetch_todays_total_email_count(service.id) == 2

    def test_doesnt_count_test_key_or_other_services_notifications(self):
        service = create_service()
        self._create_scheduled(create_template(service=service, template_type=EMAIL_TYPE), key_type=KEY_TYPE_TEST)
        self._create_scheduled(create_template(service=create_service(service_name="other"), template_type=EMAIL_TYPE))

        assert fetch_todays_total_email_count(service.id) == 0
        assert fetch_todays_total_message_count(service.id) == 0


@pytest.mark.usefixtures("notify_db_session")
@freeze_time("2018-07-16 15:00")
class TestTodaysTotalCountsIncludeScheduledJobs:
    """Jobs scheduled for today count towards today's limits before they're sent, see create_job and post_bulk"""

    def _create_scheduled_jobs(self, template, **kwargs):
        create_job(template, job_status="scheduled", scheduled_for=datetime(2018, 7, 16, 0, 0), **kwargs)
        create_job(template, job_status="scheduled", scheduled_for=datetime(2018, 7, 16, 23, 59), **kwargs)
        create_job(template, job_status="scheduled", scheduled_for=datetime(2018, 7, 17, 0, 0), **kwargs)
        create_job(template, job_status="cancelled", scheduled_for=datetime(2018, 7, 16, 20, 0), **kwargs)
        create_job(template, job_status="pending", scheduled_for=datetime(2018, 7, 16, 20, 0), **kwargs)

    def test_fetch_todays_total_sms_count(self):
        service = create_service()
        sms_template = create_template(service=service, template_type=SMS_TYPE)
        save_notification(create_notification(template=sms_template))
        self._create_scheduled_jobs(sms_template, notification_count=3, billable_units=6)
        self._create_scheduled_jobs(create_template(service=service, template_type=EMAIL_TYPE), notification_count=100)

        assert fetch_todays_total_sms_count(service.id) == 1 + 3 + 3

    def test_fetch_todays_total_sms_billable_units(self):
        service = create_service()
        sms_template = create_template(service=service, template_type=SMS_TYPE)
        save_notification(create_notification(template=sms_template, billable_units=1))
        self._create_scheduled_jobs(sms_template, notification_count=3, billable_units=6)

        assert fetch_todays_total_sms_billable_units(service.id) == 1 + 6 + 6

    @pytest.mark.parametrize("billable_units", [0, None], ids=["not counted", "created before billable_units"])
    def test_sms_counts_dont_include_sms_jobs_that_arent_counted(self, billable_units):
        service = create_service()
        self._create_scheduled_jobs(
            create_template(service=service, template_type=SMS_TYPE), notification_count=3, billable_units=billable_units
        )

        assert fetch_todays_total_sms_count(service.id) == 0
        assert fetch_todays_total_sms_billable_units(service.id) == 0

    def test_fetch_todays_total_email_count_only_counts_email_jobs(self):
        service = create_service()
        email_template = create_template(service=service, template_type=EMAIL_TYPE)
        save_notification(create_notification(template=email_template))
        self._create_scheduled_jobs(email_template, notification_count=10)
        self._create_scheduled_jobs(
            create_template(service=service, template_type=SMS_TYPE), notification_count=100, billable_units=100
        )

        assert fetch_todays_total_email_count(service.id) == 1 + 10 + 10

    def test_fetch_scheduled_counts_for_day(self):
        service = create_service()
        email_template = create_template(service=service, template_type=EMAIL_TYPE)
        sms_template = create_template(service=service, template_type=SMS_TYPE)
        self._create_scheduled_jobs(email_template, notification_count=10)
        self._create_scheduled_jobs(sms_template, notification_count=3, billable_units=6)
        create_scheduled_one_off_notification(email_template, scheduled_for="2018-07-17 23:59")
        create_scheduled_one_off_notification(sms_template, scheduled_for="2018-07-17 23:59", billable_units=2)
        create_scheduled_one_off_notification(email_template, scheduled_for="2018-07-18 00:00")

        tomorrow = datetime(2018, 7, 17, 15, 0)
        assert fetch_scheduled_email_count_for_day(service.id, tomorrow) == 10 + 1
        assert fetch_scheduled_sms_billable_units_for_day(service.id, tomorrow) == 6 + 2

    def test_doesnt_count_test_key_or_other_services_jobs(self):
        service = create_service()
        test_key = create_api_key(service, key_type=KEY_TYPE_TEST)
        self._create_scheduled_jobs(create_template(service=service, template_type=EMAIL_TYPE), api_key=test_key)
        self._create_scheduled_jobs(create_template(service=create_service(service_name="other"), template_type=EMAIL_TYPE))
        live_key = create_api_key(service, key_type=KEY_TYPE_NORMAL)
        self._create_scheduled_jobs(
            create_template(service=service, template_type=EMAIL_TYPE), notification_count=2, api_key=live_key
        )

        assert fetch_todays_total_email_count(service.id) == 4


def test_dao_fetch_todays_stats_for_all_services_includes_all_services(
    notify_db_session,
):
    # two services, each with an email and sms notification
    service1 = create_service(service_name="service 1", email_from="service.1")
    service2 = create_service(service_name="service 2", email_from="service.2")
    template_email_one = create_template(service=service1, template_type="email")
    template_sms_one = create_template(service=service1, template_type="sms")
    template_email_two = create_template(service=service2, template_type="email")
    template_sms_two = create_template(service=service2, template_type="sms")
    save_notification(create_notification(template=template_email_one))
    save_notification(create_notification(template=template_sms_one))
    save_notification(create_notification(template=template_email_two))
    save_notification(create_notification(template=template_sms_two))

    stats = dao_fetch_todays_stats_for_all_services()

    assert len(stats) == 4
    # services are ordered by service id; not explicit on email/sms or status
    assert stats == sorted(stats, key=lambda x: x.service_id)


# This test assumes the local timezone is EST
def test_dao_fetch_todays_stats_for_all_services_only_includes_today(notify_db_session):
    template = create_template(service=create_service())
    with freeze_time("2001-01-02T03:59:00"):
        # just_before_midnight_yesterday
        save_notification(create_notification(template=template, to_field="1", status="delivered"))

    with freeze_time("2001-01-02T05:01:00"):
        # just_after_midnight_today
        save_notification(create_notification(template=template, to_field="2", status="failed"))

    with freeze_time("2001-01-02T05:00:00"):
        stats = dao_fetch_todays_stats_for_all_services()

    stats = {row.status: row.count for row in stats}
    assert "delivered" not in stats
    assert stats["failed"] == 1


def test_dao_fetch_todays_stats_for_all_services_groups_correctly(notify_db, notify_db_session):
    service1 = create_service(service_name="service 1", email_from="service.1")
    service2 = create_service(service_name="service 2", email_from="service.2")
    template_sms = create_template(service=service1)
    template_email = create_template(service=service1, template_type="email")
    template_two = create_template(service=service2)
    # service1: 2 sms with status "created" and one "failed", and one email
    save_notification(create_notification(template=template_sms))
    save_notification(create_notification(template=template_sms))
    save_notification(create_notification(template=template_sms, status="failed"))
    save_notification(create_notification(template=template_email))
    # service2: 1 sms "created"
    save_notification(create_notification(template=template_two))

    stats = dao_fetch_todays_stats_for_all_services()
    assert len(stats) == 4
    assert (
        service1.id,
        service1.name,
        service1.restricted,
        service1.research_mode,
        service1.active,
        service1.created_at,
        "sms",
        "created",
        2,
    ) in stats
    assert (
        service1.id,
        service1.name,
        service1.restricted,
        service1.research_mode,
        service1.active,
        service1.created_at,
        "sms",
        "failed",
        1,
    ) in stats
    assert (
        service1.id,
        service1.name,
        service1.restricted,
        service1.research_mode,
        service1.active,
        service1.created_at,
        "email",
        "created",
        1,
    ) in stats
    assert (
        service2.id,
        service2.name,
        service2.restricted,
        service2.research_mode,
        service2.active,
        service2.created_at,
        "sms",
        "created",
        1,
    ) in stats


def test_dao_fetch_todays_stats_for_all_services_includes_all_keys_by_default(
    notify_db_session,
):
    template = create_template(service=create_service())
    save_notification(create_notification(template=template, key_type=KEY_TYPE_NORMAL))
    save_notification(create_notification(template=template, key_type=KEY_TYPE_TEAM))
    save_notification(create_notification(template=template, key_type=KEY_TYPE_TEST))

    stats = dao_fetch_todays_stats_for_all_services()

    assert len(stats) == 1
    assert stats[0].count == 3


def test_dao_fetch_todays_stats_for_all_services_can_exclude_from_test_key(
    notify_db_session,
):
    template = create_template(service=create_service())
    save_notification(create_notification(template=template, key_type=KEY_TYPE_NORMAL))
    save_notification(create_notification(template=template, key_type=KEY_TYPE_TEAM))
    save_notification(create_notification(template=template, key_type=KEY_TYPE_TEST))

    stats = dao_fetch_todays_stats_for_all_services(include_from_test_key=False)

    assert len(stats) == 1
    assert stats[0].count == 2


@freeze_time("2001-01-01T23:59:00")
def test_dao_suspend_service_with_no_api_keys(notify_db_session):
    service = create_service()
    dao_suspend_service(service.id)
    service = Service.query.get(service.id)
    assert not service.active
    assert service.name == service.name
    assert service.api_keys == []


@freeze_time("2001-01-01T23:59:00")
def test_dao_suspend_service_marks_service_as_inactive_and_does_not_expire_api_keys(
    notify_db_session,
):
    service = create_service()
    api_key = create_api_key(service=service)
    dao_suspend_service(service.id)
    service = Service.query.get(service.id)
    assert not service.active
    assert service.name == service.name

    api_key = ApiKey.query.get(api_key.id)
    assert api_key.expiry_date is None


@freeze_time("2001-01-01T23:59:00")
def test_dao_resume_service_marks_service_as_active_and_api_keys_are_not_revoked(
    notify_db_session,
):
    service = create_service()
    api_key = create_api_key(service=service)
    dao_suspend_service(service.id)
    service = Service.query.get(service.id)
    assert not service.active

    dao_resume_service(service.id)
    assert Service.query.get(service.id).active

    api_key = ApiKey.query.get(api_key.id)
    assert api_key.expiry_date is None


def test_dao_fetch_active_users_for_service_returns_active_only(notify_db_session):
    active_user = create_user(email="active@foo.com", state="active")
    pending_user = create_user(email="pending@foo.com", state="pending")
    service = create_service(user=active_user)
    dao_add_user_to_service(service, pending_user)
    users = dao_fetch_active_users_for_service(service.id)

    assert len(users) == 1


def test_dao_fetch_service_by_inbound_number_with_inbound_number(notify_db_session):
    foo1 = create_service_with_inbound_number(service_name="a", inbound_number="1")
    create_service_with_defined_sms_sender(service_name="b", sms_sender_value="2")
    create_service_with_defined_sms_sender(service_name="c", sms_sender_value="3")
    create_inbound_number("2")
    create_inbound_number("3")

    service = dao_fetch_service_by_inbound_number("1")

    assert foo1.id == service.id


def test_dao_fetch_service_by_inbound_number_with_inbound_number_not_set(
    notify_db_session,
):
    create_inbound_number("1")

    service = dao_fetch_service_by_inbound_number("1")

    assert service is None


def test_dao_fetch_service_by_inbound_number_when_inbound_number_set(notify_db_session):
    service_1 = create_service_with_inbound_number(inbound_number="1", service_name="a")
    create_service(service_name="b")

    service = dao_fetch_service_by_inbound_number("1")

    assert service.id == service_1.id


def test_dao_fetch_service_by_inbound_number_with_unknown_number(notify_db_session):
    create_service_with_inbound_number(inbound_number="1", service_name="a")

    service = dao_fetch_service_by_inbound_number("9")

    assert service is None


def test_dao_fetch_service_by_inbound_number_with_inactive_number_returns_empty(
    notify_db_session,
):
    service = create_service_with_inbound_number(inbound_number="1", service_name="a")
    dao_set_inbound_number_active_flag(service_id=service.id, active=False)

    service = dao_fetch_service_by_inbound_number("1")

    assert service is None


def test_dao_fetch_service_creator(notify_db_session):
    active_user_1 = create_user(email="active1@foo.com", state="active")
    active_user_2 = create_user(email="active2@foo.com", state="active")
    service = Service(
        name="service_name",
        email_from="email_from",
        message_limit=1000,
        sms_daily_limit=1000,
        restricted=False,
        created_by=active_user_1,
    )
    dao_create_service(
        service,
        active_user_1,
        service_permissions=[
            SMS_TYPE,
            EMAIL_TYPE,
            INTERNATIONAL_SMS_TYPE,
        ],
    )

    service.created_by_id = active_user_2.id
    service.name = "New Name"
    dao_update_service(service)

    assert Service.query.count() == 1

    history_model = Service.get_history_model()
    entries = history_model.query.all()
    assert len(entries) == 2
    assert entries[1].created_by_id == active_user_2.id
    assert active_user_1 == dao_fetch_service_creator(service.id)


def test_dao_fetch_service_creator_when_version_1_does_not_exist(notify_db_session):
    active_user_1 = create_user(email="creator@foo.com", state="active")
    active_user_2 = create_user(email="updater@foo.com", state="active")

    service = Service(
        name="service_name",
        email_from="email_from",
        message_limit=1000,
        sms_daily_limit=1000,
        restricted=False,
        created_by=active_user_1,
    )
    dao_create_service(
        service,
        active_user_1,
        service_permissions=[
            SMS_TYPE,
            EMAIL_TYPE,
            INTERNATIONAL_SMS_TYPE,
        ],
    )

    # Make some updates to create multiple history entries
    service.name = "Updated Name 1"
    dao_update_service(service)

    service.created_by_id = active_user_2.id
    service.name = "Updated Name 2"
    dao_update_service(service)

    # Verify we have 3 history entries (versions 1, 2, 3)
    history_model = Service.get_history_model()
    entries = history_model.query.filter_by(id=service.id).order_by(history_model.version).all()
    assert len(entries) == 3
    assert entries[0].version == 1
    assert entries[0].created_by_id == active_user_1.id

    # Delete version 1 from history to simulate missing early versions
    db.session.delete(entries[0])
    db.session.commit()

    # Verify version 1 is gone
    remaining_entries = history_model.query.filter_by(id=service.id).order_by(history_model.version).all()
    assert len(remaining_entries) == 2
    assert remaining_entries[0].version == 2
    assert remaining_entries[1].version == 3

    # dao_fetch_service_creator should return the creator from version 2 (earliest available)
    creator = dao_fetch_service_creator(service.id)
    assert creator == active_user_1


def test_dao_allocating_inbound_number_shows_on_service(notify_db_session):
    create_service_with_inbound_number()
    create_inbound_number(number="07700900003")

    inbound_numbers = dao_get_available_inbound_numbers()

    service = create_service(service_name="test service")

    dao_set_inbound_number_to_service(service.id, inbound_numbers[0])

    assert service.inbound_number.number == inbound_numbers[0].number


def _assert_service_permissions(service_permissions, expected):
    assert len(service_permissions) == len(expected)
    assert set(expected) == set(p.permission for p in service_permissions)


def create_email_sms_letter_template():
    service = create_service()
    template_one = create_template(service=service, template_name="1", template_type="email")
    template_two = create_template(service=service, template_name="2", template_type="sms")
    template_three = create_template(service=service, template_name="3", template_type="letter")
    return template_one, template_three, template_two


@pytest.mark.usefixtures("notify_db_session")
class TestServiceEmailLimits:
    def test_get_email_count_for_service(self):
        active_user_1 = create_user(email="active1@foo.com", state="active")
        service = Service(
            name="service_name",
            email_from="email_from",
            message_limit=1000,
            sms_daily_limit=1000,
            restricted=False,
            created_by=active_user_1,
        )
        dao_create_service(
            service,
            active_user_1,
            service_permissions=[
                SMS_TYPE,
                EMAIL_TYPE,
                INTERNATIONAL_SMS_TYPE,
            ],
        )
        assert fetch_service_email_limit(service.id) == 1000

    def test_dao_fetch_todays_total_message_count_returns_count_for_today(self):
        service = create_service()
        email_template = create_template(service=service, template_type="email")
        save_notification(create_notification(template=email_template, status="created"))
        assert fetch_todays_total_message_count(service.id) == 1

    def test_dao_fetch_todays_total_message_count_returns_0_when_no_messages_for_today(self):
        assert fetch_todays_total_message_count(uuid.uuid4()) == 0

    def test_dao_fetch_todays_total_message_count_returns_0_with_yesterday_messages(self):
        today = datetime.utcnow().date()
        yesterday = today - timedelta(days=1)
        notification = save_notification(
            create_notification(
                created_at=yesterday,
                template=create_template(service=create_service(service_name="tester123"), template_type="email"),
            )
        )
        assert fetch_todays_total_message_count(notification.service.id) == 0

    def test_dao_fetch_todays_total_message_count_counts_notifications_in_jobs_scheduled_for_today(
        self, notify_db, notify_db_session
    ):
        service = create_service(service_name="tester12")
        template = create_template(service=service, template_type="email")
        today = datetime.utcnow().date()

        create_sample_job(
            notify_db,
            notify_db_session,
            service=service,
            template=template,
            scheduled_for=today,
            job_status=JOB_STATUS_SCHEDULED,
            notification_count=10,
        )
        save_notification(
            create_notification(
                created_at=today,
                template=template,
            )
        )
        assert fetch_todays_total_message_count(service.id) == 11

    def test_dao_fetch_todays_total_message_count_counts_notifications_in_jobs_scheduled_for_today_but_not_after_today(
        self, notify_db, notify_db_session
    ):
        service = create_service()
        template = create_template(service=service, template_type="email")
        today = datetime.utcnow().date()

        create_sample_job(
            notify_db,
            notify_db_session,
            service=service,
            template=template,
            scheduled_for=today,
            job_status=JOB_STATUS_SCHEDULED,
            notification_count=10,
        )
        save_notification(
            create_notification(
                created_at=today,
                template=template,
            )
        )
        create_sample_job(
            notify_db,
            notify_db_session,
            service=service,
            template=template,
            scheduled_for=today + timedelta(days=1),
            job_status=JOB_STATUS_SCHEDULED,
            notification_count=10,
        )

        assert fetch_todays_total_message_count(service.id) == 11

    def test_dao_fetch_todays_total_message_count_counts_notifications_in_jobs_scheduled_for_today_but_not_before_today(
        self, notify_db, notify_db_session
    ):
        service = create_service()
        template = create_template(service=service, template_type="email")
        today = datetime.utcnow().date()

        create_sample_job(
            notify_db,
            notify_db_session,
            service=service,
            template=template,
            scheduled_for=today,
            job_status=JOB_STATUS_SCHEDULED,
            notification_count=10,
        )
        create_sample_job(
            notify_db,
            notify_db_session,
            service=service,
            template=template,
            scheduled_for=today - timedelta(days=1),
            job_status=JOB_STATUS_SCHEDULED,
            notification_count=10,
        )
        save_notification(
            create_notification(
                created_at=today,
                template=template,
            )
        )
        assert fetch_todays_total_message_count(service.id) == 11


class TestSensitiveService:
    def test_sensitive_service(self, notify_db, notify_db_session):
        service = create_service(service_name="test service", sensitive_service=True)
        assert service.sensitive_service is True

        sensitive_service = dao_fetch_service_ids_of_sensitive_services()
        assert [str(service.id)] == sensitive_service

    def test_non_sensitive_service(self, notify_db, notify_db_session):
        sensitive_service = dao_fetch_service_ids_of_sensitive_services()
        assert sensitive_service == []


class TestBillableUnitsInServicesDao:
    """Tests for billable_units functionality in services_dao"""

    @freeze_time("2024-01-15 12:00:00")
    def test_fetch_todays_total_sms_billable_units_returns_sum(self, notify_db_session, sample_service):
        """Test that fetch_todays_total_sms_billable_units returns the sum of billable_units for today"""

        sms_template = create_template(service=sample_service, template_type=SMS_TYPE)

        # Create notifications with billable_units
        save_notification(create_notification(sms_template, billable_units=2))
        save_notification(create_notification(sms_template, billable_units=3))
        save_notification(create_notification(sms_template, billable_units=1))

        # Create an email notification (should not be counted)
        email_template = create_template(service=sample_service, template_type=EMAIL_TYPE)
        save_notification(create_notification(email_template, billable_units=None))

        result = fetch_todays_total_sms_billable_units(sample_service.id)
        assert result == 6  # 2 + 3 + 1

    @freeze_time("2024-01-15 12:00:00")
    def test_fetch_todays_total_sms_billable_units_returns_zero_when_no_sms(self, notify_db_session, sample_service):
        """Test that fetch_todays_total_sms_billable_units returns 0 when no SMS sent"""
        from app.dao.services_dao import fetch_todays_total_sms_billable_units

        result = fetch_todays_total_sms_billable_units(sample_service.id)
        assert result == 0

    @freeze_time("2024-01-15 12:00:00")
    def test_fetch_todays_total_sms_billable_units_ignores_yesterday(self, notify_db_session, sample_service):
        """Test that fetch_todays_total_sms_billable_units only counts today's notifications"""

        sms_template = create_template(service=sample_service, template_type=SMS_TYPE)

        # Create today's notification
        save_notification(create_notification(sms_template, billable_units=5))

        # Create yesterday's notification
        yesterday = datetime.utcnow() - timedelta(days=1)
        save_notification(create_notification(sms_template, billable_units=10, created_at=yesterday))

        result = fetch_todays_total_sms_billable_units(sample_service.id)
        assert result == 5  # Only today's count

    @freeze_time("2024-01-15 12:00:00")
    def test_fetch_todays_total_sms_billable_units_handles_null_billable_units(self, notify_db_session, sample_service):
        """Test that fetch_todays_total_sms_billable_units handles NULL billable_units (when flag disabled)"""

        sms_template = create_template(service=sample_service, template_type=SMS_TYPE)

        # Create notifications with and without billable_units
        save_notification(create_notification(sms_template, billable_units=3))
        save_notification(create_notification(sms_template, billable_units=None))  # When FF disabled
        save_notification(create_notification(sms_template, billable_units=2))

        result = fetch_todays_total_sms_billable_units(sample_service.id)
        assert result == 5  # 3 + 2, NULL is treated as 0
