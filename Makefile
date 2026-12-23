DB ?= gear.db

.PHONY: setup test lint fmt migrate audit check client-install client-test client-build e2e store-shots serve ios image scan deploy logs start-over coverage coverage-floors

setup:
	./bin/setup

test:
	uv run pytest

lint:
	uv run ruff check .
	uv run ruff format --check .
	uv run ty check
	cd client && npm run lint
	@if xcrun --find swift-format >/dev/null 2>&1; then xcrun swift-format lint --strict --recursive ios/App/App; else echo "swift-format missing; Swift lint skipped"; fi

fmt:
	uv run ruff check --fix .
	uv run ruff format .
	@if xcrun --find swift-format >/dev/null 2>&1; then xcrun swift-format format --in-place --recursive ios/App/App; fi

migrate:
	uv run gear-migrate --db $(DB)

audit:
	uv run pip-audit --ignore-vuln CVE-2026-137940
	cd client && npm audit --omit=dev

client-install:
	cd client && npm ci

client-test:
	cd client && npm test

client-build:
	cd client && npm run build

# Browser tests: a real server, a real browser, the built client. Seconds, not milliseconds.
e2e: client-build
	cd client && npm run e2e

# App Store screenshots from demo data (bin/store-scene), into client/store-shots/.
store-shots: client-build
	rm -rf client/store-shots
	cd client && npx playwright test --config playwright.store.config.ts

# The API with the built client in front of it, as deployed.
serve: client-build
	uv run gear-serve --db $(DB) --static client/dist

# Line and branch coverage of the server and client unit tests, not the browser tests. Reports only.
coverage:
	uv run pytest --cov --cov-report=term-missing:skip-covered --cov-report=html:coverage/python
	cd client && npx vitest run --coverage

# Server floors, checked against the last coverage run. Fails after checking them all. Only CI calls this.
coverage-floors:
	@rc=0; \
	uv run coverage report --precision=1 --format=total --fail-under=92 || rc=1; \
	for f in sync replay events; do \
	  uv run coverage report --precision=1 --include="src/gear_tracker/$$f.py" --format=total --fail-under=95 || rc=1; \
	done; \
	exit $$rc

check: lint test client-test

# The iPhone app (NFR-DEP-11): the client built for it, copied into ios/. IOS_SERVER_URL is the
# server's public address, path included, e.g. https://example.org/gear. See docs/deploy.md.
# Not SERVER_URL: that one makes any client build a native one, so it must never sit in the shell.
ios:
	@test -n "$(IOS_SERVER_URL)" || { echo "set IOS_SERVER_URL to the server's address, e.g. https://example.org/gear"; exit 1; }
	cd client && SERVER_URL=$(IOS_SERVER_URL) GIT_SHA=$(GIT_SHA) npm run build
	cd client && npx cap sync ios

# --- deployment ------------------------------------------------------------
# DOCKER_HOST points at the server, so these build and run there. The image is
# then native to that machine and never crosses architectures. See docs/deploy.md.

IMAGE ?= gear-tracker
# ios-* tags mark iPhone app uploads, not server releases.
TAG   ?= $(shell git describe --tags --always --dirty --exclude 'ios-*')
# The commit the client is built from, baked in and shown in Settings.
GIT_SHA ?= $(shell git rev-parse --short HEAD)
# The path the app is served from. Baked into the client at build time.
GEAR_BASE ?= /
# What starts the container once the image is built. The default is the compose
# file beside this one, for a box of its own. A host that runs the app next to
# other things sets this in .envrc, so nothing about that host is committed.
GEAR_DEPLOY ?= docker compose --project-name gear-tracker up --detach
GEAR_LOGS   ?= docker compose --project-name gear-tracker logs --follow --tail 50
# What stops it, for start-over. Same reason as GEAR_DEPLOY.
GEAR_STOP   ?= docker compose --project-name gear-tracker stop
# The directory on the server holding gear.db, photos/ and seed.toml. Only
# start-over needs it here; compose reads it from the environment.
GEAR_DATA   ?=
# compose reads it from the environment, so a command-line GEAR_DATA reaches it too.
export GEAR_DATA

# --pull, or the server keeps building on whatever base image it cached first,
# and Debian's fixes never arrive.
image:
	docker build --pull --build-arg BASE_PATH=$(GEAR_BASE) --build-arg GIT_SHA=$(GIT_SHA) --tag $(IMAGE):$(TAG) --tag $(IMAGE):latest .
	@echo "built $(IMAGE):$(TAG), serving from $(GEAR_BASE)"

# High and critical advisories in the image that already have a fix. Trivy runs
# on the laptop and reads the image from the server.
scan:
	trivy image --quiet --table-mode detailed --ignore-unfixed --severity HIGH,CRITICAL --exit-code 1 $(IMAGE):$(TAG)

deploy: image
	@if command -v trivy >/dev/null; then $(MAKE) --no-print-directory scan; else echo "trivy is not installed: deploying unscanned"; fi
	GEAR_TAG=$(TAG) $(GEAR_DEPLOY)
	@case "$(TAG)" in *-dirty) echo "dirty tree: not moving the deployed tag";; *) git tag --force deployed HEAD && echo "tag deployed -> $(GIT_SHA)";; esac

logs:
	$(GEAR_LOGS)

# Back to an empty database, keeping the old one. The data directory is on the
# server, so the move runs in a throwaway container mounting the same path.
# Nothing is deleted; remove the old-* directory by hand once you are sure.
start-over:
	@test -n "$(GEAR_DATA)" || { echo "set GEAR_DATA to the server directory holding gear.db"; exit 1; }
	$(GEAR_STOP)
	docker run --rm --entrypoint sh --volume $(GEAR_DATA):/data $(IMAGE):latest -c '\
	  set -eu; \
	  old=/data/old-$$(date +%Y%m%d-%H%M%S); mkdir "$$old"; \
	  for f in gear.db gear.db-wal gear.db-shm photos; do \
	    if [ -e "/data/$$f" ]; then mv "/data/$$f" "$$old/"; fi; \
	  done; \
	  echo "moved aside into $$old"'
	$(GEAR_DEPLOY)

# Targets that stay on one machine: phones, signing teams. Not committed.
-include Makefile.local
