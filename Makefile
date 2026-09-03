# Every target here is referenced by CLAUDE.md. Targets whose implementation
# lands in a later phase fail loudly rather than succeeding silently
# (WORKFLOW.md section 7: "Silent success is the enemy"), and FINDINGS.md F-068.

.PHONY: setup test test-fast lint check preflight paper gate token clean

VENV := .venv
PY   := $(VENV)/bin/python
PIP  := $(VENV)/bin/pip

setup:
	python3 -m venv $(VENV)
	$(PIP) install --upgrade pip
	$(PIP) install -e ".[dev]"
	$(VENV)/bin/pre-commit install

test:
	$(VENV)/bin/pytest -q

test-fast:
	$(VENV)/bin/pytest -q -m "not integration"

token:
	$(PY) autologin.py check

gate:
	$(PY) -m tools.phase_gate $(PHASE)

lint:
	$(VENV)/bin/ruff check algoframework tools tests autologin.py
	$(VENV)/bin/ruff format --check algoframework tools tests autologin.py
	$(VENV)/bin/mypy
	$(PY) -m tools.lint

check: lint test

preflight:
	@echo "make preflight is a Phase 5 target (PLAN.md Phase 5, four-layer preflight)."
	@echo "It is not implemented yet. See docs/FINDINGS.md F-068."
	@exit 1

paper:
	@echo "make paper is a Phase 4 target (PLAN.md Phase 4, PaperBroker)."
	@echo "It is not implemented yet. See docs/FINDINGS.md F-068."
	@exit 1

clean:
	find . -type d -name __pycache__ -prune -exec rm -rf {} +
	rm -rf .pytest_cache .mypy_cache .ruff_cache
