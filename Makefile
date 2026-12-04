.PHONY: setup test test-coverage lint build verify quality-check

# --- Setup ---
setup:
	uv sync --group test --group dev

# --- Testing ---
test:
	uv run pytest

test-coverage:
	uv run pytest --cov=runpod --cov-report=term-missing --cov-report=xml

# --- Build ---
build:
	uv build

verify: build
	uv run twine check dist/*

# --- Lint ---
lint:
	uv run ruff check .

# --- Quality Gate ---
quality-check: lint test-coverage
