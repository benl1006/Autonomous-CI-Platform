# ============================================================
# Root Makefile — Autonomous-CI-Platform
# Orchestrator (Go) is run natively in dev; ai-service/Postgres/Redis
# run via docker-compose. Prod containerizes the orchestrator too —
# see docker-compose.prod.yml.
# ============================================================

COMPOSE      = docker-compose
PROD_COMPOSE = $(COMPOSE) -f docker-compose.yml -f docker-compose.prod.yml
ORCH_DIR     = orchestrator
BUILD_DIR    = $(ORCH_DIR)/out
BINARY_NAME  = orchestrator-bin

.PHONY: help dev dev-up dev-down dev-restart dev-logs migrate-reset \
        orch-run orch-build orch-build-linux orch-build-windows orch-clean \
        run-windows test test-orch test-ai smoke-ai fmt \
        prod-up prod-down prod-logs

help:
	@echo "Infra (dev — ai-service, postgres, redis; orchestrator runs natively):"
	@echo "  make dev-up          # build + start infra in the background"
	@echo "  make dev-down        # stop infra"
	@echo "  make dev-restart     # dev-down + dev-up"
	@echo "  make dev-logs        # tail ai-service + celery-worker logs"
	@echo "  make migrate-reset   # wipe DB volume (re-runs migrations on next dev-up)"
	@echo ""
	@echo "Orchestrator (native):"
	@echo "  make orch-run        # go run ./cmd (run this in its own terminal)"
	@echo "  make orch-build      # build binary for current OS/arch"
	@echo "  make orch-build-linux / orch-build-windows"
	@echo "  make orch-clean      # remove build artifacts"
	@echo "  make run-windows     # build for windows, start ngrok, run binary"
	@echo ""
	@echo "Prod (orchestrator containerized, see docker-compose.prod.yml):"
	@echo "  make prod-up         # build + start orchestrator, ai-service, postgres, redis"
	@echo "  make prod-down       # stop everything"
	@echo "  make prod-logs       # tail orchestrator + ai-service + celery-worker logs"
	@echo ""
	@echo "Combined:"
	@echo "  make dev             # start infra, then reminds you to run orch-run"
	@echo "  make test            # go test ./... + pytest inside ai-service container"
	@echo "  make smoke-ai REPO_URL=<git url>  # live check: acts as the orchestrator against a running ai-service"
	@echo "  make fmt             # gofmt the orchestrator"

# ---------------------------------------------------------------
# Infra: ai-service, postgres, redis (docker-compose, dev)
# ---------------------------------------------------------------

dev-up:
	$(COMPOSE) up --build -d

dev-down:
	$(COMPOSE) down

dev-restart: dev-down dev-up

dev-logs:
	$(COMPOSE) logs -f ai-service celery-worker

# Drops the postgres volume so migrations/*.sql re-run on next dev-up.
migrate-reset:
	$(COMPOSE) down -v

# ---------------------------------------------------------------
# Orchestrator (native — NOT containerized in dev, see architecture notes)
# ---------------------------------------------------------------

orch-run:
	cd $(ORCH_DIR) && go run ./cmd

orch-build:
	cd $(ORCH_DIR) && go build -o out/$(BINARY_NAME) ./cmd

orch-build-linux:
	cd $(ORCH_DIR) && GOOS=linux GOARCH=amd64 go build -o out/$(BINARY_NAME)-linux-amd64 ./cmd

orch-build-windows:
	cd $(ORCH_DIR) && GOOS=windows GOARCH=amd64 go build -o out/$(BINARY_NAME).exe ./cmd

orch-clean:
	cd $(ORCH_DIR) && go clean && rm -rf out

fmt:
	cd $(ORCH_DIR) && gofmt -l -w .

# Matches the old orchestrator/makefile's run-windows target:
# build for windows, launch ngrok, run the binary.
run-windows: orch-clean orch-build-windows
	@echo Starting ngrok and app...
	powershell -Command "Start-Process ngrok -ArgumentList 'http 8080'"
	$(ORCH_DIR)/out/$(BINARY_NAME).exe

# ---------------------------------------------------------------
# Prod (orchestrator containerized — see docker-compose.prod.yml)
# ---------------------------------------------------------------

prod-up:
	$(PROD_COMPOSE) up --build -d

prod-down:
	$(PROD_COMPOSE) down

prod-logs:
	$(PROD_COMPOSE) logs -f orchestrator ai-service celery-worker

# ---------------------------------------------------------------
# Combined
# ---------------------------------------------------------------

dev: dev-up
	@echo "ai-service, postgres, redis are up (docker-compose)."
	@echo "Now run 'make orch-run' in a separate terminal to start the orchestrator."

test-orch:
	cd $(ORCH_DIR) && go test ./...

test-ai:
	$(COMPOSE) run --rm ai-service pytest

# Live check of the running ai-service: acts as the orchestrator and needs a real
# GEMINI_API_KEY. Usage: make smoke-ai REPO_URL=https://github.com/<owner>/<repo>.git
smoke-ai:
	python ai_engine/tools/smoke_check.py --repo-url "$(REPO_URL)" --failing-round

test: test-orch test-ai