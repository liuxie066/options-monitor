SELECTED_PYTHON := $(shell bash -c 'source scripts/python_runtime.sh && om_select_repo_python "$(CURDIR)"')
ifeq ($(strip $(SELECTED_PYTHON)),)
$(error options-monitor requires Python >= 3.12; runtime selection failed)
endif
PYTHON := $(SELECTED_PYTHON)

test:
	$(PYTHON) -m pytest

test-fast:
	$(PYTHON) -m pytest -m "not benchmark and not historical_upgrade"

test-all: test

smoke:
	$(PYTHON) tests/run_smoke.py

lint:
	$(PYTHON) -m ruff check .
	$(PYTHON) scripts/generate_dependency_graph.py --check

cli-schema:
	chmod +x ./om
	./om --schema

cli-smoke:
	chmod +x ./om
	$(PYTHON) -m pytest tests/test_cli_version_and_schema.py tests/test_cli_tools.py tests/test_agent_public_guide.py

release-check:
	chmod +x ./om
	$(PYTHON) scripts/release_check.py --require-current-taxonomy --require-delta-coverage

release-preflight:
	bash scripts/release_preflight.sh $(ARGS)
