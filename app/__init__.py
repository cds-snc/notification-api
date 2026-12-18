import os
import random
import re
import string
import uuid
from time import monotonic
from typing import Any

from dotenv import load_dotenv
from flask import g, jsonify, make_response, request  # type: ignore
from flask_marshmallow import Marshmallow
from flask_migrate import Migrate
from flask_redis import FlaskRedis
from notifications_utils import logging, request_helper
from notifications_utils.clients.redis.annual_limit import RedisAnnualLimit
from notifications_utils.clients.redis.bounce_rate import RedisBounceRate
from notifications_utils.clients.redis.redis_client import RedisClient
from notifications_utils.clients.statsd.statsd_client import StatsdClient
from notifications_utils.clients.zendesk.zendesk_client import ZendeskClient
from werkzeug.exceptions import HTTPException as WerkzeugHTTPException
from werkzeug.local import LocalProxy

from app.aws.metrics_logger import MetricsLogger
from app.celery.celery import NotifyCelery
from app.clients import Clients
from app.clients.airtable.airtable_client import AirtableClient
from app.clients.airtable.models import GrowthNewsletterSubscriber, LatestNewsletterTemplate, NewsletterSubscriber
from app.clients.document_download import DocumentDownloadClient
from app.clients.email.aws_ses import AwsSesClient
from app.clients.performance_platform.performance_platform_client import (
    PerformancePlatformClient,
)
from app.clients.sms.aws_pinpoint import AwsPinpointClient
from app.clients.sms.aws_sns import AwsSnsClient
from app.dbsetup import RoutingSQLAlchemy, enable_sqlalchemy_debug_logging
from app.encryption import CryptoSigner
from app.json_provider import NotifyJSONProvider
from app.otel_request_metrics import init_otel_request_metrics
from app.queue import RedisQueue
from app.rate_limiter import initialize_rate_limiter

DATETIME_FORMAT = "%Y-%m-%dT%H:%M:%S.%fZ"
DATE_FORMAT = "%Y-%m-%d"

load_dotenv()

db: RoutingSQLAlchemy = RoutingSQLAlchemy()
migrate = Migrate()
marshmallow = Marshmallow()
notify_celery = NotifyCelery()
aws_ses_client = AwsSesClient()
aws_sns_client = AwsSnsClient()
aws_pinpoint_client = AwsPinpointClient()
signer_notification = CryptoSigner()
signer_personalisation = CryptoSigner()
signer_complaint = CryptoSigner()
signer_delivery_status = CryptoSigner()
signer_bearer_token = CryptoSigner()
signer_api_key = CryptoSigner()
signer_inbound_sms = CryptoSigner()
zendesk_client = ZendeskClient()
statsd_client = StatsdClient()
flask_redis = FlaskRedis()
flask_cache_ops = FlaskRedis(config_prefix="CACHE_OPS")
redis_store = RedisClient()
bounce_rate_client = RedisBounceRate(redis_store)
annual_limit_client = RedisAnnualLimit(redis_store)
metrics_logger = MetricsLogger()
# TODO: Rework instantiation to decouple redis_store.redis_store and pass it in.\
email_queue = RedisQueue("email")
sms_queue = RedisQueue("sms")
performance_platform_client = PerformancePlatformClient()
document_download_client = DocumentDownloadClient()
airtable_client = AirtableClient()

clients = Clients()

api_user: Any = LocalProxy(lambda: g.api_user)
authenticated_service: Any = LocalProxy(lambda: g.authenticated_service)

sms_bulk = RedisQueue("sms", process_type="bulk")
sms_normal = RedisQueue("sms", process_type="normal")
sms_priority = RedisQueue("sms", process_type="priority")
email_bulk = RedisQueue("email", process_type="bulk")
email_normal = RedisQueue("email", process_type="normal")
email_priority = RedisQueue("email", process_type="priority")

sms_bulk_publish = RedisQueue("sms", process_type="bulk")
sms_normal_publish = RedisQueue("sms", process_type="normal")
sms_priority_publish = RedisQueue("sms", process_type="priority")
email_bulk_publish = RedisQueue("email", process_type="bulk")
email_normal_publish = RedisQueue("email", process_type="normal")
email_priority_publish = RedisQueue("email", process_type="priority")


def create_app(application, config=None):
    from app.caching import init_dogpile_cache
    from app.config import configs

    if config is None:
        notify_environment = os.getenv("NOTIFY_ENVIRONMENT", "development")
        config = configs[notify_environment]
        application.config.from_object(configs[notify_environment])
    else:
        application.config.from_object(config)

    if application.config["FF_ENABLE_INLINE_IMAGES"]:
        from notifications_utils.template import HTMLEmailTemplate

        if not getattr(HTMLEmailTemplate, "supports_inline_images", False):
            raise RuntimeError("FF_ENABLE_INLINE_IMAGES requires a notification-utils release with inline image support")

    if application.config.get("FF_EMBED_BRANDING_IMAGES"):
        from notifications_utils.template import HTMLEmailTemplate

        if not getattr(HTMLEmailTemplate, "supports_embedded_email_assets", False):
            raise RuntimeError("FF_EMBED_BRANDING_IMAGES requires a notification-utils release with embedded email asset support")

    def use_psycopg2(uri):
        if isinstance(uri, str) and uri.startswith("postgresql://"):
            return uri.replace("postgresql://", "postgresql+psycopg2://", 1)
        return uri

    def use_psycopg2_bind(bind):
        if isinstance(bind, dict):
            return {**bind, "url": use_psycopg2(bind.get("url"))}
        return use_psycopg2(bind)

    for key in ("SQLALCHEMY_DATABASE_URI", "SQLALCHEMY_DATABASE_READER_URI"):
        application.config[key] = use_psycopg2(application.config.get(key))
    # Build new bind dicts: from_object() shares the config class's dicts, so mutating them in place
    # would leak into the Config class and any other app created from it.
    binds = application.config.get("SQLALCHEMY_BINDS")
    if binds:
        application.config["SQLALCHEMY_BINDS"] = {name: use_psycopg2_bind(bind) for name, bind in binds.items()}

    application.config["NOTIFY_APP_NAME"] = application.name
    init_app(application)
    application.json = NotifyJSONProvider(application)
    request_helper.init_app(application)
    db.init_app(application)
    enable_sqlalchemy_debug_logging(application, db)
    migrate.init_app(application, db=db)
    marshmallow.init_app(application)
    zendesk_client.init_app(application)
    statsd_client.init_app(application)
    logging.init_app(application, statsd_client)
    # Ugly temporary hack to get the rate limiter debug logging to work in staging.
    # This should be removed when we have a better way of configuring logging levels
    # for specific loggers.
    if application.config.get("NOTIFY_ENVIRONMENT") == "staging":
        import logging as stdlib_logging

        stdlib_logging.getLogger("app.rate_limiter").setLevel(stdlib_logging.DEBUG)
    if application.config.get("OTEL_REQUEST_METRICS_ENABLED", False):
        init_otel_request_metrics(application)
    aws_sns_client.init_app(application, statsd_client=statsd_client)
    aws_pinpoint_client.init_app(
        application,
        statsd_client=statsd_client,
        dedicated_region=application.config["AWS_DEDICATED_LONG_CODES_REGION"],
        tollfree_region=application.config["AWS_TOLL_FREE_REGION"],
    )
    aws_ses_client.init_app(application.config["AWS_REGION"], statsd_client=statsd_client)
    notify_celery.init_app(application)
    NewsletterSubscriber.init_app(application)
    GrowthNewsletterSubscriber.init_app(application)
    LatestNewsletterTemplate.init_app(application)

    signer_notification.init_app(application, secret_key=application.config["SECRET_KEY"], salt="notification")
    signer_personalisation.init_app(application, secret_key=application.config["SECRET_KEY"], salt="personalisation")
    signer_complaint.init_app(application, secret_key=application.config["SECRET_KEY"], salt="complaint")
    signer_delivery_status.init_app(application, secret_key=application.config["SECRET_KEY"], salt="delivery_status")
    signer_bearer_token.init_app(application, secret_key=application.config["SECRET_KEY"], salt="bearer_token")
    signer_api_key.init_app(application, secret_key=application.config["SECRET_KEY"], salt="api_key")
    signer_inbound_sms.init_app(application, secret_key=application.config["SECRET_KEY"], salt="inbound_sms")

    performance_platform_client.init_app(application)
    document_download_client.init_app(application)
    airtable_client.init_app(application)
    clients.init_app(sms_clients=[aws_sns_client, aws_pinpoint_client], email_clients=[aws_ses_client])

    # Initialize the rate limiter for SMS delivery tasks, then wrap it in a
    # BufferedRateLimiter to reduce network round-trips per Celery worker.
    initialize_rate_limiter(application.config["CELERY_DELIVER_SMS_RATE_LIMIT_PER_MINUTE"], namespace="sms").buffered(
        application.config["SMS_RATE_LIMITER_BATCH"]
    )

    flask_redis.init_app(application)
    flask_cache_ops.init_app(application)
    redis_store.init_app(application)
    bounce_rate_client.init_app(application)
    init_dogpile_cache(application)
    if application.config.get("FF_USE_DOGPILE_CACHING", False) is True:
        from app.cache.cache_events import register_cache_orm_events

        register_cache_orm_events()

    sms_bulk_publish.init_app(flask_cache_ops, metrics_logger)
    sms_normal_publish.init_app(flask_cache_ops, metrics_logger)
    sms_priority_publish.init_app(flask_cache_ops, metrics_logger)
    email_bulk_publish.init_app(flask_cache_ops, metrics_logger)
    email_normal_publish.init_app(flask_cache_ops, metrics_logger)
    email_priority_publish.init_app(flask_cache_ops, metrics_logger)

    sms_bulk.init_app(flask_cache_ops, metrics_logger)
    sms_normal.init_app(flask_cache_ops, metrics_logger)
    sms_priority.init_app(flask_cache_ops, metrics_logger)
    email_bulk.init_app(flask_cache_ops, metrics_logger)
    email_normal.init_app(flask_cache_ops, metrics_logger)
    email_priority.init_app(flask_cache_ops, metrics_logger)

    # Celery worker pods never serve HTTP and have no need for REST API blueprints
    # or CLI commands. Skipping them avoids importing ~30 blueprint modules, their
    # schemas, and view functions, which saves a significant amount of RAM per pod.
    is_celery_worker = application.name == "celery"

    if not is_celery_worker:
        register_blueprint(application)
        register_v2_blueprints(application)

    # Log the application configuration
    application.logger.info(f"Notify config: {config.get_safe_config()}")

    if not is_celery_worker:
        # avoid circular imports by importing these files later
        from app.commands.bulk_db import setup_bulk_db_commands
        from app.commands.deprecated import setup_deprecated_commands
        from app.commands.support import setup_support_commands
        from app.commands.test_data import setup_test_data_commands

        setup_support_commands(application)
        setup_bulk_db_commands(application)
        setup_test_data_commands(application)
        setup_deprecated_commands(application)

    return application


def register_notify_blueprint(application, blueprint, auth_function, prefix=None):
    if not blueprint._got_registered_once:
        blueprint.before_request(auth_function)
        if prefix:
            application.register_blueprint(blueprint, url_prefix=prefix)
        else:
            application.register_blueprint(blueprint)


def register_blueprint(application):
    from app.accept_invite.rest import accept_invite
    from app.api_key.rest import api_key_blueprint, sre_tools_blueprint
    from app.authentication.auth import (
        requires_admin_auth,
        requires_auth,
        requires_cache_clear_auth,
        requires_cypress_auth,
        requires_no_auth,
        requires_scan_verdict_auth,
        requires_sre_auth,
    )
    from app.billing.rest import billing_blueprint
    from app.cache.rest import cache_blueprint
    from app.complaint.complaint_rest import complaint_blueprint
    from app.cypress.rest import cypress_blueprint
    from app.email_branding.rest import email_branding_blueprint
    from app.events.rest import events as events_blueprint
    from app.files.rest import files_blueprint, scan_verdict_callback_blueprint
    from app.inbound_number.rest import inbound_number_blueprint
    from app.inbound_sms.rest import inbound_sms as inbound_sms_blueprint
    from app.invite.rest import invite as invite_blueprint
    from app.job.rest import job_blueprint
    from app.letter_branding.letter_branding_rest import letter_branding_blueprint
    from app.letters.rest import letter_job
    from app.newsletter.rest import newsletter_blueprint
    from app.notifications.rest import notifications as notifications_blueprint
    from app.organisation.invite_rest import organisation_invite_blueprint
    from app.organisation.rest import organisation_blueprint
    from app.platform_stats.rest import platform_stats_blueprint
    from app.provider_details.rest import provider_details as provider_details_blueprint
    from app.report.rest import report_blueprint
    from app.service.callback_rest import service_callback_blueprint
    from app.service.rest import service_blueprint
    from app.status.healthcheck import status as status_blueprint
    from app.support.rest import support_blueprint
    from app.template.rest import template_blueprint
    from app.template.template_category_rest import template_category_blueprint
    from app.template_folder.rest import template_folder_blueprint
    from app.template_statistics.rest import (
        template_statistics as template_statistics_blueprint,
    )
    from app.user.rest import user_blueprint

    register_notify_blueprint(application, service_blueprint, requires_admin_auth, "/service")

    register_notify_blueprint(application, user_blueprint, requires_admin_auth, "/user")

    register_notify_blueprint(application, template_blueprint, requires_admin_auth)

    register_notify_blueprint(application, status_blueprint, requires_no_auth)

    register_notify_blueprint(application, notifications_blueprint, requires_auth)

    register_notify_blueprint(application, files_blueprint, requires_admin_auth)

    register_notify_blueprint(application, scan_verdict_callback_blueprint, requires_scan_verdict_auth)

    register_notify_blueprint(application, job_blueprint, requires_admin_auth)

    register_notify_blueprint(application, invite_blueprint, requires_admin_auth)

    register_notify_blueprint(application, inbound_number_blueprint, requires_admin_auth)

    register_notify_blueprint(application, inbound_sms_blueprint, requires_admin_auth)

    register_notify_blueprint(application, accept_invite, requires_admin_auth, "/invite")

    register_notify_blueprint(application, template_statistics_blueprint, requires_admin_auth)

    register_notify_blueprint(application, events_blueprint, requires_admin_auth)

    register_notify_blueprint(application, provider_details_blueprint, requires_admin_auth, "/provider-details")

    register_notify_blueprint(application, email_branding_blueprint, requires_admin_auth, "/email-branding")

    register_notify_blueprint(application, api_key_blueprint, requires_admin_auth, "/api-key")

    register_notify_blueprint(application, sre_tools_blueprint, requires_sre_auth, "/sre-tools")

    register_notify_blueprint(application, letter_job, requires_admin_auth)

    register_notify_blueprint(application, billing_blueprint, requires_admin_auth)

    register_notify_blueprint(application, service_callback_blueprint, requires_admin_auth)

    register_notify_blueprint(application, organisation_blueprint, requires_admin_auth, "/organisations")

    register_notify_blueprint(application, organisation_invite_blueprint, requires_admin_auth)

    register_notify_blueprint(application, complaint_blueprint, requires_admin_auth)

    register_notify_blueprint(application, platform_stats_blueprint, requires_admin_auth, "/platform-stats")

    register_notify_blueprint(application, template_folder_blueprint, requires_admin_auth)

    register_notify_blueprint(application, letter_branding_blueprint, requires_admin_auth)

    register_notify_blueprint(application, template_category_blueprint, requires_admin_auth)

    register_notify_blueprint(application, cypress_blueprint, requires_cypress_auth, "/cypress")

    register_notify_blueprint(application, support_blueprint, requires_admin_auth, "/support")

    register_notify_blueprint(application, cache_blueprint, requires_cache_clear_auth)

    register_notify_blueprint(application, report_blueprint, requires_admin_auth)

    register_notify_blueprint(application, newsletter_blueprint, requires_admin_auth)


def register_v2_blueprints(application):
    from app.authentication.auth import requires_auth, requires_no_auth
    from app.v2.api_spec.get_api_spec import v2_api_spec_blueprint
    from app.v2.inbound_sms.get_inbound_sms import (
        v2_inbound_sms_blueprint as get_inbound_sms,
    )
    from app.v2.manage_template import (  # noqa
        delete_template,
        get_template,
        get_template_categories,
        patch_template,
        post_template,
        v2_manage_template_blueprint,
    )
    from app.v2.manage_template_folder import (  # noqa
        delete_folder,
        get_folder,
        patch_folder,
        post_folder,
        v2_manage_template_folder_blueprint,
    )
    from app.v2.notifications import (  # noqa
        cancel_bulk_job,
        delete_notifications,
        get_bulk_jobs,
        get_notifications,
        post_notifications,
        v2_notification_blueprint,
    )
    from app.v2.reports import (  # noqa
        get_report_content,
        get_reports,
        post_reports,
        v2_reports_blueprint,
    )
    from app.v2.template import (  # noqa
        get_template,
        post_template,
        v2_template_blueprint,
    )
    from app.v2.templates.get_templates import v2_templates_blueprint as get_templates

    register_notify_blueprint(application, v2_notification_blueprint, requires_auth)

    register_notify_blueprint(application, get_templates, requires_auth)

    register_notify_blueprint(application, v2_template_blueprint, requires_auth)

    register_notify_blueprint(application, v2_manage_template_blueprint, requires_auth)

    register_notify_blueprint(application, v2_manage_template_folder_blueprint, requires_auth)

    register_notify_blueprint(application, get_inbound_sms, requires_auth)

    register_notify_blueprint(application, v2_api_spec_blueprint, requires_no_auth)

    if application.config["FF_REPORT_API"]:
        register_notify_blueprint(application, v2_reports_blueprint, requires_auth)


def init_app(app):
    @app.before_request
    def record_user_agent():
        statsd_client.incr("user-agent.{}".format(process_user_agent(request.headers.get("User-Agent", None))))

    @app.before_request
    def record_request_details():
        g.start = monotonic()
        g.endpoint = request.endpoint

    @app.after_request
    def after_request(response):
        ALLOWED_ORIGINS = {
            "https://documentation.notification.canada.ca",
            "https://documentation.staging.notification.cdssandbox.xyz",
            "https://documentation.dev.notification.cdssandbox.xyz",
            "https://cds-snc.github.io",
        }
        # allow the locally-run documentation site to hit this API for manual testing
        if app.config.get("NOTIFY_ENVIRONMENT") == "development":
            ALLOWED_ORIGINS.update({"http://localhost:8081", "http://0.0.0.0:8081"})
        origin = request.headers.get("Origin")
        if origin in ALLOWED_ORIGINS:
            response.headers["Access-Control-Allow-Origin"] = origin
        response.headers.add("Access-Control-Allow-Headers", "Content-Type,Authorization")
        response.headers.add("Access-Control-Allow-Methods", "GET,PUT,POST,PATCH,DELETE")
        return response

    @app.errorhandler(Exception)
    def exception(error):
        app.logger.exception(error)
        # error.code is set for our exception types.
        msg = getattr(error, "message", str(error))
        code = getattr(error, "code", 500)
        return jsonify(result="error", message=msg), code

    @app.errorhandler(WerkzeugHTTPException)
    def werkzeug_exception(e):
        return make_response(jsonify(result="error", message=e.description), e.code, e.get_headers())

    @app.errorhandler(404)
    def page_not_found(e):
        msg = e.description or "Not found"
        return jsonify(result="error", message=msg), 404


def create_uuid():
    return str(uuid.uuid4())


def create_random_identifier():
    return "".join(random.choice(string.ascii_uppercase + string.digits) for _ in range(16))


def process_user_agent(user_agent_string):
    if user_agent_string is None:
        return "unknown"

    m = re.search(
        r"^(?P<name>notify.*)/(?P<version>\d+.\d+.\d+)$",
        user_agent_string,
        re.IGNORECASE,
    )
    if m:
        return f'{m.group("name").lower()}.{m.group("version").replace(".", "-")}'
    return "non-notify-user-agent"
