# Unix-oriented entry points for the CentralBrain quality gate.
# On Windows, run: powershell -File scripts/check.ps1
# Tags are written as :gate so the production centralbrain-app:local tag is left alone.

PYTHON ?= python3
COMPOSE_TEST = docker compose -f docker-compose.test.yml
TEST_DSN = postgresql://centralbrain:change-me@127.0.0.1:55432/centralbrain_test

.PHONY: help check lint types test-db-up test-db-down test build scan images

help:
	@echo "make check        Full local quality gate (scripts/check.sh)"
	@echo "make lint         ruff"
	@echo "make types        mypy (pragmatic baseline)"
	@echo "make test-db-up   Start disposable Postgres on 127.0.0.1:55432"
	@echo "make test-db-down Stop the test database and delete its volume"
	@echo "make test         pytest against the test compose DSN"
	@echo "make build        Build centralbrain-app:gate and centralbrain:gate"
	@echo "make scan         Scan :gate images (trivy or docker scout)"

check:
	bash scripts/check.sh

lint:
	$(PYTHON) -m ruff check central_brain tests scripts

types:
	$(PYTHON) -m mypy

test-db-up:
	$(COMPOSE_TEST) up -d --wait

test-db-down:
	$(COMPOSE_TEST) down -v

test: test-db-up
	CENTRALBRAIN_TEST_DATABASE_URL="$(TEST_DSN)" $(PYTHON) -m pytest -q

build:
	docker build -t centralbrain-app:gate .
	docker build -f docker-allinone/Dockerfile -t centralbrain:gate .

scan: build
	@if docker scout --help >/dev/null 2>&1; then \
	  docker scout cves centralbrain-app:gate; \
	  docker scout cves centralbrain:gate; \
	else \
	  echo "docker scout not available; trying trivy via docker run"; \
	  docker run --rm -v /var/run/docker.sock:/var/run/docker.sock aquasec/trivy:latest image --scanners vuln --severity HIGH,CRITICAL --exit-code 0 centralbrain-app:gate; \
	  docker run --rm -v /var/run/docker.sock:/var/run/docker.sock aquasec/trivy:latest image --scanners vuln --severity HIGH,CRITICAL --exit-code 0 centralbrain:gate; \
	fi

images:
	powershell -File scripts/tag-images.ps1 || bash scripts/tag-images.sh
