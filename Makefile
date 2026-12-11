.PHONY: setup test test-coverage lint typecheck build verify quality-check

# --- Setup ---
setup:
	uv sync --group test --group dev

# --- Testing ---
# pytest-xdist worker count; PYTEST_WORKERS=0 runs the suite in one process.
PYTEST_WORKERS ?= auto

test:
	uv run pytest -n $(PYTEST_WORKERS)

test-coverage:
	uv run pytest -n $(PYTEST_WORKERS) --cov=runpod --cov-report=term-missing --cov-report=xml

# --- Typecheck ---
typecheck:
	uv run mypy

# --- Build ---
build:
	uv build

verify: build
	uv run twine check dist/*

# --- Lint ---
lint:
	uv run ruff check .

# --- Quality Gate ---
quality-check: lint typecheck test-coverage
