.DEFAULT_GOAL := help
SHELL := /bin/bash
DATE = $(shell date +%Y-%m-%d:%H:%M:%S)

APP_VERSION_FILE = app/version.py

GIT_BRANCH ?= $(shell git symbolic-ref --short HEAD 2> /dev/null || echo "detached")
GIT_COMMIT ?= $(shell git rev-parse HEAD)
AWS_PROFILE ?= notify-staging
AWS_CLI ?= /usr/local/bin/aws
LOCAL_UTILS_PATH ?= /notification-utils

.PHONY: help
help:
	@cat $(MAKEFILE_LIST) | grep -E '^[a-zA-Z_-]+:.*?## .*$$' | sort | awk 'BEGIN {FS = ":.*?## "}; {printf "\033[36m%-30s\033[0m %s\n", $$1, $$2}'

.PHONY: generate-openapi
generate-openapi: ## Generate EN and FR OpenAPI YAML files from the Jinja2 template and translations CSV
	poetry run python scripts/generate_openapi.py

.PHONY: generate-version-file
generate-version-file: ## Generates the app version file
	@printf "__commit_sha__ = \"${GIT_COMMIT}\"\n__time__ = \"${DATE}\"\n" > ${APP_VERSION_FILE}

.PHONY: test
test: generate-version-file ## Run tests
	./scripts/run_tests.sh

.PHONY: freeze-requirements
freeze-requirements:
	poetry lock --no-update

.PHONY: test-requirements
test-requirements:
	poetry check --lock

.PHONY: use-local-utils
use-local-utils: ## Use the local notification-utils checkout (editable) instead of the pinned git tag
	@test -f "$(LOCAL_UTILS_PATH)/pyproject.toml" || { echo "No notification-utils checkout found at $(LOCAL_UTILS_PATH). Mount it there or run: make use-local-utils LOCAL_UTILS_PATH=/path/to/notification-utils"; exit 1; }
	poetry run python -m pip install --no-deps -e "$(LOCAL_UTILS_PATH)"
	@poetry run python -c "import notifications_utils; print('notifications_utils ->', notifications_utils.__file__)"
	@echo "Restart Flask and any Celery workers to pick up the change. Re-run this after any 'poetry install'."

.PHONY: use-remote-utils
use-remote-utils: ## Revert notifications-utils to the git tag pinned in poetry.lock
	poetry run python -m pip uninstall -y notifications-utils
	poetry install --no-root
	@poetry run python -c "import notifications_utils; print('notifications_utils ->', notifications_utils.__file__)"

.PHONY: coverage
coverage: venv ## Create coverage report
	. venv/bin/activate && coveralls

.PHONY: clean
clean:
	rm -rf node_modules cache target venv .coverage build tests/.cache

.PHONY: format
format:
	ruff check --fix .
	ruff check
	ruff format .
	mypy ./

.PHONY: smoke-test
smoke-test:
	cd tests_smoke && poetry run python smoke_test.py

.PHONY: smoke-test-dev
smoke-test-dev:
	cd tests_smoke && poetry run python smoke_test.py --nofiles --nocsv

.PHONY: smoke-test-local
smoke-test-local:
	cd tests_smoke && poetry run python smoke_test.py --local --nofiles

.PHONY: smoke-test-staging
smoke-test-staging:
	"$(AWS_CLI)" sso login --profile notify-staging
	AWS_PROFILE=notify-staging make smoke-test

.PHONY: smoke-test-prod
smoke-test-prod:
	"$(AWS_CLI)" sso login --profile notify-prod
	AWS_PROFILE=notify-prod make smoke-test

.PHONY: aws-login
aws-login: ## Log in to AWS SSO for local staging development
	@test -x "$(AWS_CLI)" || (echo "AWS CLI v2 is required; rebuild the dev container"; exit 1)
	@"$(AWS_CLI)" --version 2>&1 | grep -q 'aws-cli/2\.' || (echo "AWS CLI v2 is required; rebuild the dev container"; exit 1)
	@if identity_output=$$("$(AWS_CLI)" sts get-caller-identity --profile "$(AWS_PROFILE)" 2>&1); then \
		echo "AWS SSO session already active for $(AWS_PROFILE)"; \
	else \
		printf '%s\n' "$$identity_output"; \
		echo "AWS SSO session missing or expired; starting login"; \
		"$(AWS_CLI)" sso login --profile "$(AWS_PROFILE)"; \
	fi

.PHONY: run
run: aws-login ## Run the web app with the staging AWS SSO profile
	AWS_PROFILE="$(AWS_PROFILE)" poetry run flask run -p 6011 --host=0.0.0.0

.PHONY: run-ci
run-ci: ## Run the web app with AWS credentials from the environment (CI)
	env -u AWS_PROFILE poetry run flask run -p 6011 --host=0.0.0.0

.PHONY: run-celery-local
run-celery-local: aws-login ## Run the celery workers with all the queues
	AWS_PROFILE="$(AWS_PROFILE)" poetry run ./scripts/run_celery_local.sh

.PHONY: run-celery-local-filtered
run-celery-local-filtered: aws-login ## Run the celery workers with all queues but filter out common scheduled tasks
	AWS_PROFILE="$(AWS_PROFILE)" poetry run ./scripts/run_celery_local.sh 2>&1 >/dev/null | grep -iEv 'beat|in-flight-to-inbox|run-scheduled-jobs|check-job-status'

.PHONY: run-celery-local-filtered-ci
run-celery-local-filtered-ci: ## Run filtered celery workers using AWS credentials from the environment (CI)
	env -u AWS_PROFILE poetry run ./scripts/run_celery_local.sh 2>&1 >/dev/null | grep -iEv 'beat|in-flight-to-inbox|run-scheduled-jobs|check-job-status'

.PHONY: run-celery-purge
run-celery-purge: ## Purge the celery queues
	poetry run ./scripts/run_celery_purge.sh

.PHONY: run-billing-for-day
run-billing-for-day: ## Run the nightly billing task for a given day (usage: make run-billing-for-day DAY=2026-02-27)
ifndef DAY
	$(error DAY is required. Usage: make run-billing-for-day DAY=2026-02-27)
endif
	poetry run python -c "\
from application import create_app; from flask import Flask; \
app = Flask('billing'); create_app(app); \
app.app_context().push(); \
from app.celery.reporting_tasks import create_nightly_billing_for_day; \
create_nightly_billing_for_day('$(DAY)')"

.PHONY: run-db
run-db: ## psql to access dev database
	psql postgres://postgres:chummy@db:5432/notification_api