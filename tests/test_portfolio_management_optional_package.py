"""Built-in PM module lazy-loading and boundary tests."""
from __future__ import annotations

import os
from pathlib import Path
import subprocess
import sys

import pytest


ROOT = Path(__file__).resolve().parents[1]
ABSENT_PLUGIN = '''
import sys
from src.application import plugin_runtime as _pr
_orig_installed = _pr.plugin_installed
_pr.plugin_installed = lambda plugin_id: False if plugin_id == "pm" else _orig_installed(plugin_id)
'''


def _run(code: str) -> None:
    result = subprocess.run(
        [sys.executable, "-c", code], cwd=ROOT, capture_output=True,
        text=True, timeout=60, env={**os.environ, "OM_SECRET_BACKEND": "env"},
    )
    assert result.returncode == 0, result.stdout + result.stderr


@pytest.mark.parametrize("entry,args", [
    ("src.interfaces.cli.main", ["help"]),
    ("src.interfaces.cli.main", ["--version", "--json"]),
    ("src.interfaces.cli.main", ["--schema"]),
])
def test_core_public_startup_without_plugin(entry, args):
    _run(ABSENT_PLUGIN + f'''
from importlib import import_module
assert import_module({entry!r}).main({args!r}) == 0
assert "src.adapters.pm" not in sys.modules
assert "src.application.plugins.pm" not in sys.modules
assert "om_pm_plugin" not in sys.modules
''')


def test_absent_plugin_preserves_core_exports_disabled_and_unavailable():
    _run(ABSENT_PLUGIN + '''
from src.application.portfolio_management import (
    load_portfolio_management_client_class,
    resolve_portfolio_management_client,
    portfolio_management_failure_code,
    PORTFOLIO_MANAGEMENT_DISABLED,
    PORTFOLIO_MANAGEMENT_UNAVAILABLE,
)
from src.application.portfolio_management_contract import (
    PortfolioManagementError,
    PortfolioManagementUnavailableError,
    PortfolioManagementProtocolError,
    resolve_portfolio_service_origin,
    _validate_valuation_evidence_response,
)
assert resolve_portfolio_service_origin("http://localhost:8765") == "http://localhost:8765"
assert resolve_portfolio_management_client({}) == PORTFOLIO_MANAGEMENT_DISABLED
try:
    _validate_valuation_evidence_response({}, requested_accounts=["sample"])
except PortfolioManagementProtocolError:
    pass
else:
    raise AssertionError("validation was bypassed")
for construct in (
    lambda: load_portfolio_management_client_class()(),
    lambda: resolve_portfolio_management_client({"portfolio_management": {"enabled": True}}),
):
    try:
        construct()
    except PortfolioManagementUnavailableError as exc:
        assert isinstance(exc, PortfolioManagementError)
        assert portfolio_management_failure_code(exc) == PORTFOLIO_MANAGEMENT_UNAVAILABLE
        assert "pm" in str(exc)
    else:
        raise AssertionError("missing plugin was accepted")
assert "src.adapters.pm" not in sys.modules
assert "src.application.plugins.pm" not in sys.modules
assert "om_pm_plugin" not in sys.modules
''')


def test_installed_plugin_remains_unloaded_when_disabled():
    _run('''
import sys
from src.application.plugin_runtime import PLUGINS, plugin_installed
assert PLUGINS["pm"]["delivery"] == "builtin"
assert plugin_installed("pm") is True
from src.application.portfolio_management import resolve_portfolio_management_client, PORTFOLIO_MANAGEMENT_DISABLED
assert resolve_portfolio_management_client({"portfolio_management": {"enabled": False}}) == PORTFOLIO_MANAGEMENT_DISABLED
assert "src.adapters.pm" not in sys.modules
assert "src.application.plugins.pm" not in sys.modules
assert "om_pm_plugin" not in sys.modules
''')


def test_installed_plugin_uses_shared_errors_and_compatibility_constructor():
    from importlib.metadata import PackageNotFoundError, distribution

    from src.adapters import pm as pm_plugin
    from src.application.portfolio_management import (
        load_portfolio_management_client_class,
        resolve_portfolio_management_client,
    )
    from src.application.portfolio_management_contract import PortfolioManagementConfigError

    with pytest.raises(PackageNotFoundError):
        distribution("om-pm-plugin")
    client = resolve_portfolio_management_client({"portfolio_management": {"enabled": True}})
    assert isinstance(client, pm_plugin.PortfolioManagementClient)
    assert isinstance(load_portfolio_management_client_class()(), pm_plugin.PortfolioManagementClient)
    with pytest.raises(PortfolioManagementConfigError):
        resolve_portfolio_management_client(
            {"portfolio_management": {"enabled": True}},
            service_url="https://remote.invalid",
        )


def test_injected_client_still_bypasses_optional_package():
    _run(ABSENT_PLUGIN + '''
from src.application.portfolio_management import resolve_portfolio_management_client
client = object()
assert resolve_portfolio_management_client({}, client=client) is client
''')


def test_application_maps_missing_plugin_without_exposing_retired_reads():
    _run(ABSENT_PLUGIN + '''
from src.application.portfolio_assignment_scenario import read_portfolio_valuation_evidence, PortfolioEvidenceReadError
try:
    read_portfolio_valuation_evidence(accounts=["lx"], supplemental_codes=[],
        runtime_config={"portfolio_management": {"enabled": True}})
except PortfolioEvidenceReadError as exc:
    assert exc.code == "PORTFOLIO_MANAGEMENT_UNAVAILABLE"
else:
    raise AssertionError("missing plugin was accepted")
''')
