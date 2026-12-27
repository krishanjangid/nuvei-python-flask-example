PYTHON ?= python3
PORT ?= 8000

.PHONY: run test lint

run: .venv/ready .env
	.venv/bin/flask run --port $(PORT)

test: .venv/ready
	.venv/bin/pytest

lint: .venv/ready
	.venv/bin/ruff check .
	.venv/bin/ruff format --check .

.venv/ready: requirements.txt requirements-dev.txt
	$(PYTHON) -m venv --clear .venv
	.venv/bin/pip install --disable-pip-version-check --requirement requirements-dev.txt
	touch .venv/ready

.env:
	@echo "Run 'cp .env.example .env' and put your sandbox keys in it." && exit 1
