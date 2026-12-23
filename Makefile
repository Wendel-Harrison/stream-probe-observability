.PHONY: help venv install lint format test test-cov run run-once up up-demo down logs status smoke

PYTHON ?= python3
VENV ?= .venv
BIN := $(VENV)/bin

help:
	@echo "stream-probe-observability — Available targets:"
	@echo "  make install     Create venv and install package + dev dependencies"
	@echo "  make lint        Run ruff linter and format check"
	@echo "  make format      Auto-format code with ruff"
	@echo "  make test        Run pytest unit test suite"
	@echo "  make test-cov    Run pytest with coverage report"
	@echo "  make run-once    Execute one live probe pass and print JSON summary"
	@echo "  make run         Run stream-probe locally on :9108"
	@echo "  make up          Start full stack (stream-probe + Prometheus + Grafana)"
	@echo "  make up-demo     Start stack + local HLS fault simulator on :8089"
	@echo "  make down        Stop and remove Docker Compose services"
	@echo "  make logs        Tail Docker Compose logs"
	@echo "  make status      Fetch live /api/v1/status JSON from running probe"
	@echo "  make smoke       Run end-to-end health & metrics smoke test"

$(BIN)/pytest: pyproject.toml
	$(PYTHON) -m venv $(VENV)
	$(BIN)/pip install --upgrade pip
	$(BIN)/pip install -e ".[dev]"

install: $(BIN)/pytest

lint: $(BIN)/pytest
	$(BIN)/ruff check src tests scripts
	$(BIN)/ruff format --check src tests scripts

format: $(BIN)/pytest
	$(BIN)/ruff check --fix src tests scripts
	$(BIN)/ruff format src tests scripts

test: $(BIN)/pytest
	$(BIN)/pytest

test-cov: $(BIN)/pytest
	$(BIN)/pytest --cov=stream_probe --cov-report=term-missing

run-once: $(BIN)/pytest
	$(BIN)/stream-probe --config config/targets.yaml --once

run: $(BIN)/pytest
	$(BIN)/stream-probe --config config/targets.yaml --port 9108

up:
	docker compose up -d --build

up-demo:
	PROBE_ENABLE_STREAMS=local-fault-simulator docker compose --profile demo up -d --build

down:
	docker compose --profile demo down

logs:
	docker compose logs -f --tail=100

status:
	curl -fsS http://localhost:9108/api/v1/status

smoke:
	bash scripts/smoke-test.sh
