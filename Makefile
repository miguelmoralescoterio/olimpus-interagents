VENV := .venv
PY := $(VENV)/bin/python
PYTEST := $(VENV)/bin/pytest
DEV_REQS := requirements-dev.txt
RUNTIME_REQS := skills/interagents/requirements.txt

# Sentinel file marks "deps are up-to-date with the reqs files". `make`
# rebuilds it whenever either reqs file is newer (or it's missing), so
# pulling new deps just means re-running `make test`.
DEPS_STAMP := $(VENV)/.deps-stamp

COVERAGE_XML := coverage.xml
BASE ?= origin/develop
NEW_CODE_MIN_COVERAGE := 98.5

# Non-regression floors, see docs/coverage.md. Raise them as coverage goes up.
COVERAGE := $(VENV)/bin/coverage
TOTAL_FLOOR := 92.5
FLOORED_FILES_MIN := 98.5
FLOORED_FILES := skills/interagents/bin/interagents.py skills/interagents/bin/mcp_stdio.py

.PHONY: test test-fast coverage coverage-floor coverage-diff architecture-check clean help
.DEFAULT_GOAL := help

help:
	@echo "Targets (installs stay inside $(VENV); system Python is never modified):"
	@echo "  make test                Run the full pytest suite and enforce the coverage floors."
	@echo "  make test-fast           Skip subprocess-spawning tests (@pytest.mark.slow)."
	@echo "  make coverage            Full suite with line and branch coverage."
	@echo "  make coverage-diff       Require $(NEW_CODE_MIN_COVERAGE)% on changed lines and, for new files, line+branch."
	@echo "  make architecture-check  Check layering, adapter independence and the plugin symlinks."
	@echo "  make clean               Remove $(VENV)."

test: $(DEPS_STAMP)
	$(PYTEST) -q --cov --cov-report=
	@$(MAKE) --no-print-directory coverage-floor

test-fast: $(DEPS_STAMP)
	$(PYTEST) -q -m "not slow"

coverage: $(DEPS_STAMP)
	$(PYTEST) -q --cov --cov-report=term-missing --cov-report=xml:$(COVERAGE_XML)
	@$(MAKE) --no-print-directory coverage-floor

# Reads the data of the last full --cov run. One report per file, so a good file
# cannot average away a bad one.
coverage-floor:
	@echo "Total line+branch coverage (floor $(TOTAL_FLOOR)):"
	@$(COVERAGE) report --precision=2 --format=total --fail-under=$(TOTAL_FLOOR)
	@for f in $(FLOORED_FILES); do \
		echo "$$f (floor $(FLOORED_FILES_MIN)):"; \
		$(COVERAGE) report --precision=2 --format=total --include="$$f" --fail-under=$(FLOORED_FILES_MIN) || exit 1; \
	done

# diff-cover only sees lines; new files are also held to the threshold on lines
# plus branches, because they have no legacy baseline to excuse them.
coverage-diff: coverage
	$(VENV)/bin/diff-cover $(COVERAGE_XML) --compare-branch=$(BASE) --fail-under=$(NEW_CODE_MIN_COVERAGE)
	@new="$$(git diff --name-only --diff-filter=A $(BASE)...HEAD -- '*.py' | grep -v '^tests/test_' | grep -v '^tests/conftest.py$$' | paste -sd, -)"; \
	if [ -n "$$new" ]; then \
		echo "New files (line+branch): $$new"; \
		$(VENV)/bin/coverage report --include="$$new" --fail-under=$(NEW_CODE_MIN_COVERAGE); \
	fi

architecture-check:
	python3 -I scripts/architecture_check.py

clean:
	rm -rf $(VENV)

$(DEPS_STAMP): $(DEV_REQS) $(RUNTIME_REQS)
	@if command -v uv >/dev/null 2>&1; then \
		echo "Bootstrapping $(VENV) with uv..."; \
		uv venv $(VENV); \
		uv pip install -p $(VENV) -r $(DEV_REQS); \
	else \
		echo "Bootstrapping $(VENV) with python3 -m venv (uv not found)..."; \
		python3 -m venv $(VENV); \
		$(VENV)/bin/pip install -r $(DEV_REQS); \
	fi
	@touch $(DEPS_STAMP)
