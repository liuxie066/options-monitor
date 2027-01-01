from __future__ import annotations

import ast
import subprocess
import sys
from collections import Counter
from pathlib import Path

import pytest

from scripts.guardrails_check import (
    ProviderBoundaryScan,
    RETIRED_PROVIDER_MODULES,
    WU2_BUSINESS_CORE_TO_VENDOR_APP_WHITELIST,
    WU2_CORE_TO_PROVIDER_INFRA_WHITELIST,
    business_core_to_vendor_app_edges,
    check_provider_layer_boundaries,
    core_direct_adapters_violations,
    core_direct_providers_violations,
    core_direct_vendor_sdk_violations,
    core_to_provider_infra_edges,
    core_vendor_plugin_admission_violations,
    domain_boundary_violations,
    fetch_control_via_futu_gateway_violations,
    futu_cross_vendor_violations,
    longbridge_cross_vendor_violations,
    ports_boundary_violations,
    retired_provider_files_on_disk_violations,
    retired_provider_module_violations,
    scan_provider_boundaries,
)


ROOT = Path(__file__).resolve().parents[1]


def _write(base: Path, rel: str, source: str) -> Path:
    path = base / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(source, encoding="utf-8")
    return path


# ---------------------------------------------------------------------------
# Repository Positive Guards (share one module-scoped single-pass repo scan)
# ---------------------------------------------------------------------------


@pytest.fixture(scope="module")
def repo_boundary_scan() -> ProviderBoundaryScan:
    return scan_provider_boundaries(ROOT)


def test_ports_layer_is_stdlib_only_and_vendor_free(
    repo_boundary_scan: ProviderBoundaryScan,
) -> None:
    assert ports_boundary_violations(ROOT, scan=repo_boundary_scan) == []


def test_domain_never_imports_src_scripts_plugins_or_vendors(
    repo_boundary_scan: ProviderBoundaryScan,
) -> None:
    assert domain_boundary_violations(ROOT, scan=repo_boundary_scan) == []


def test_src_and_domain_do_not_import_fetch_control_via_futu_gateway(
    repo_boundary_scan: ProviderBoundaryScan,
) -> None:
    assert fetch_control_via_futu_gateway_violations(ROOT, scan=repo_boundary_scan) == []


def test_src_and_domain_do_not_import_retired_provider_modules(
    repo_boundary_scan: ProviderBoundaryScan,
) -> None:
    assert retired_provider_module_violations(ROOT, scan=repo_boundary_scan) == []


def test_core_provider_plugin_admission_is_confined_to_allowlist(
    repo_boundary_scan: ProviderBoundaryScan,
) -> None:
    assert core_vendor_plugin_admission_violations(ROOT, scan=repo_boundary_scan) == []


def test_core_never_imports_src_providers_directly(
    repo_boundary_scan: ProviderBoundaryScan,
) -> None:
    assert core_direct_providers_violations(ROOT, scan=repo_boundary_scan) == []


def test_longbridge_never_cross_imports_futu_or_opend(
    repo_boundary_scan: ProviderBoundaryScan,
) -> None:
    assert longbridge_cross_vendor_violations(ROOT, scan=repo_boundary_scan) == []


def test_core_to_provider_infra_matches_exact_wu2_per_symbol_whitelist(
    repo_boundary_scan: ProviderBoundaryScan,
) -> None:
    actual = core_to_provider_infra_edges(ROOT, scan=repo_boundary_scan)
    unexpected = sorted(actual - WU2_CORE_TO_PROVIDER_INFRA_WHITELIST)
    stale = sorted(WU2_CORE_TO_PROVIDER_INFRA_WHITELIST - actual)
    assert unexpected == [], f"Unexpected core->provider_infra edges: {unexpected}"
    assert stale == [], f"Stale whitelist entries (remove them): {stale}"


def test_business_core_to_vendor_app_matches_exact_wu2_per_symbol_whitelist(
    repo_boundary_scan: ProviderBoundaryScan,
) -> None:
    actual = business_core_to_vendor_app_edges(ROOT, scan=repo_boundary_scan)
    unexpected = sorted(actual - WU2_BUSINESS_CORE_TO_VENDOR_APP_WHITELIST)
    stale = sorted(WU2_BUSINESS_CORE_TO_VENDOR_APP_WHITELIST - actual)
    assert unexpected == [], f"Unexpected business_core->vendor_app edges: {unexpected}"
    assert stale == [], f"Stale whitelist entries (remove them): {stale}"


def test_full_check_provider_layer_boundaries_passes_on_repo(
    repo_boundary_scan: ProviderBoundaryScan,
) -> None:
    assert WU2_CORE_TO_PROVIDER_INFRA_WHITELIST == frozenset()
    assert WU2_BUSINESS_CORE_TO_VENDOR_APP_WHITELIST == frozenset()
    assert len(RETIRED_PROVIDER_MODULES) == 40
    assert retired_provider_files_on_disk_violations(ROOT) == []
    assert core_direct_adapters_violations(ROOT, scan=repo_boundary_scan) == []
    assert core_direct_vendor_sdk_violations(ROOT, scan=repo_boundary_scan) == []
    assert futu_cross_vendor_violations(ROOT, scan=repo_boundary_scan) == []
    assert check_provider_layer_boundaries(
        ROOT, check_stale_whitelists=True, scan=repo_boundary_scan
    ) == []


# ---------------------------------------------------------------------------
# Negative Tests (Bypass & Leak Coverage)
# ---------------------------------------------------------------------------


def test_negative_alias_attr_fetch_control_via_futu_gateway_is_caught(tmp_path: Path) -> None:
    _write(
        tmp_path,
        "src/application/bad_alias_import.py",
        "import src.infrastructure.futu_gateway as fg\n"
        "def run():\n"
        "    return fg.check_fetch_control()\n",
    )
    _write(
        tmp_path,
        "src/application/bad_from_alias.py",
        "from src.infrastructure import futu_gateway as fg\n"
        "def run():\n"
        "    return fg.wait_fetch_control(0.1)\n",
    )
    violations = fetch_control_via_futu_gateway_violations(tmp_path)
    assert ("src/application/bad_alias_import.py", "src.infrastructure.futu_gateway", "alias_attr", "check_fetch_control") in violations
    assert ("src/application/bad_from_alias.py", "src.infrastructure.futu_gateway", "alias_attr", "wait_fetch_control") in violations


def test_negative_qualified_and_keyword_require_plugin_bypasses_are_caught(tmp_path: Path) -> None:
    _write(
        tmp_path,
        "src/application/bad_qualified_rp.py",
        "from src.application import plugin_runtime as runtime\n"
        "def run():\n"
        "    return runtime.require_plugin('broker-futu')\n",
    )
    _write(
        tmp_path,
        "src/application/bad_kwarg_rp.py",
        "from src.application import plugin_runtime as runtime\n"
        "def run():\n"
        "    return runtime.require_plugin(plugin_id='market-opend')\n",
    )
    _write(
        tmp_path,
        "src/application/bad_aliased_fn_rp.py",
        "from src.application.plugin_runtime import require_plugin as rp\n"
        "def run():\n"
        "    return rp(plugin_id='broker-longbridge')\n",
    )
    violations = core_vendor_plugin_admission_violations(tmp_path)
    assert ("src/application/bad_qualified_rp.py", "broker-futu", "require_plugin", "<dynamic>") in violations
    assert ("src/application/bad_kwarg_rp.py", "market-opend", "require_plugin", "<dynamic>") in violations
    assert ("src/application/bad_aliased_fn_rp.py", "broker-longbridge", "require_plugin", "<dynamic>") in violations


@pytest.mark.parametrize(
    ("rel", "source"),
    [
        ("src/ports/leak_sdk.py", "import futu\n"),
        ("src/ports/leak_pandas.py", "import pandas as pd\n"),
        ("src/ports/leak_internal.py", "from src.application import plugin_runtime\n"),
        ("src/ports/leak_field.py", "from dataclasses import dataclass\n@dataclass\nclass Bad:\n    futu_account_id: str\n"),
        ("src/ports/leak_trd_env.py", "def f(trd_env: str) -> None:\n    pass\n"),
        ("src/ports/leak_host_port.py", "def connect(host: str, port: int) -> None:\n    pass\n"),
        ("src/ports/leak_snapshot.py", "class OpenDOptionSnapshot:\n    pass\n"),
    ],
)
def test_negative_src_ports_import_and_vendor_word_leaks_are_caught(
    tmp_path: Path, rel: str, source: str
) -> None:
    _write(tmp_path, rel, source)
    violations = ports_boundary_violations(tmp_path)
    assert violations, f"Expected ports boundary violation for {rel}"
    assert any(item.path.as_posix() == rel for item in violations)


@pytest.mark.parametrize(
    ("rel", "source"),
    [
        ("src/application/bad_static.py", "from src.infrastructure.futu_dataframe import dataframe_records\n"),
        ("src/infrastructure/bad_rel.py", "from .futu_dataframe import dataframe_records\n"),
        ("src/application/bad_dyn.py", "import importlib\nimportlib.import_module(name='src.infrastructure.futu_dataframe')\n"),
        ("src/application/bad_alias.py", "import src.infrastructure.futu_dataframe as fd\n"),
        ("src/application/bad_md.py", "from src.application.market_data_provider import resolve_market_data_provider\n"),
        ("src/application/bad_bp.py", "from src.application.broker_provider import resolve_broker_portfolio_provider\n"),
    ],
)
def test_negative_retired_modules_are_caught(tmp_path: Path, rel: str, source: str) -> None:
    _write(tmp_path, rel, source)
    violations = retired_provider_module_violations(tmp_path)
    assert violations, f"Expected retired module violation for {rel}"
    assert any(edge[0] == rel for edge in violations)


@pytest.mark.parametrize(
    ("rel", "source"),
    [
        ("domain/domain/bad_ports.py", "from src.ports import MarketQuotePort\n"),
        ("domain/domain/bad_app.py", "from src.application import provider_admission\n"),
        ("domain/domain/bad_futu.py", "import futu\n"),
    ],
)
def test_negative_domain_reverse_imports_are_caught(tmp_path: Path, rel: str, source: str) -> None:
    _write(tmp_path, rel, source)
    violations = domain_boundary_violations(tmp_path)
    assert violations, f"Expected domain boundary violation for {rel}"
    assert any(edge[0] == rel for edge in violations)


def test_negative_guardrails_cli_check_provider_boundaries_exits_nonzero(tmp_path: Path) -> None:
    _write(
        tmp_path,
        "src/application/rogue_caller.py",
        "from src.application import plugin_runtime as rt\n"
        "def bad():\n"
        "    return rt.require_plugin(plugin_id='broker-futu')\n",
    )
    proc = subprocess.run(
        [
            sys.executable,
            str(ROOT / "scripts" / "guardrails_check.py"),
            "--check-provider-boundaries",
            "--provider-boundaries-root",
            str(tmp_path),
        ],
        cwd=str(ROOT),
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert proc.returncode != 0
    combined = proc.stdout + proc.stderr
    assert "src/application/rogue_caller.py:3:" in combined
    assert "broker-futu" in combined


def test_negative_flat_multi_alias_and_ports_relative_escape(tmp_path: Path) -> None:
    """Flat file-level multi-alias import map prevents later unrelated import aliases
    from erasing earlier tracked aliases, catches src/ports relative escapes and aliased
    dynamic imports, and keeps files with no tracked imports clean.
    """
    _write(
        tmp_path,
        "src/infrastructure/a.py",
        "def a():\n"
        "    import src.infrastructure.futu_gateway as fg\n"
        "    fg.check_fetch_control()\n"
        "def b():\n"
        "    import os as fg\n"
        "    return fg.name\n",
    )
    _write(
        tmp_path,
        "src/application/x.py",
        "def a():\n"
        "    from src.application.plugin_runtime import require_plugin as rp\n"
        "    rp('broker-futu')\n"
        "def b():\n"
        "    import os as rp\n"
        "    return rp.name\n",
    )
    _write(
        tmp_path,
        "src/application/swapped.py",
        "def b():\n"
        "    import os as rp\n"
        "    return rp.name\n"
        "def a():\n"
        "    def inner():\n"
        "        from src.application.plugin_runtime import require_plugin as rp\n"
        "        return rp('market-opend')\n"
        "    return inner()\n",
    )
    _write(
        tmp_path,
        "src/application/legit_no_tracked_import.py",
        "import os as fg\n"
        "def safe(fg):\n"
        "    return fg.check_fetch_control()\n"
        "def also_safe():\n"
        "    import os as rp\n"
        "    return rp.name\n",
    )
    _write(
        tmp_path,
        "src/ports/rel_escape.py",
        "from ..application import account_config\n",
    )
    _write(
        tmp_path,
        "src/ports/aliased_dynamic.py",
        "from importlib import import_module as load\n"
        "def bad():\n"
        "    return load('futu')\n",
    )

    violations = check_provider_layer_boundaries(tmp_path, check_stale_whitelists=False)
    by_path = {(str(v.path), v.line_no): v.reason + " " + v.line for v in violations}
    assert any(p == "src/infrastructure/a.py" and ln == 3 for p, ln in by_path), by_path
    assert any(p == "src/application/x.py" and ln == 3 for p, ln in by_path), by_path
    assert any(p == "src/application/swapped.py" and ln == 7 for p, ln in by_path), by_path
    assert any(p == "src/ports/rel_escape.py" and ln == 1 for p, ln in by_path), by_path
    assert any(p == "src/ports/aliased_dynamic.py" and ln == 3 for p, ln in by_path), by_path
    assert not any(p == "src/application/legit_no_tracked_import.py" for p, _ln in by_path), by_path

    proc = subprocess.run(
        [
            sys.executable,
            str(ROOT / "scripts" / "guardrails_check.py"),
            "--check-provider-boundaries",
            "--provider-boundaries-root",
            str(tmp_path),
        ],
        cwd=str(ROOT),
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert proc.returncode != 0
    combined = proc.stdout + proc.stderr
    assert "src/infrastructure/a.py:3:" in combined
    assert "src/application/x.py:3:" in combined
    assert "src/application/swapped.py:7:" in combined
    assert "src/ports/rel_escape.py:1:" in combined
    assert "src/ports/aliased_dynamic.py:3:" in combined
    assert "src/application/legit_no_tracked_import.py" not in combined


def test_wu3_hard_locks_adapters_sdk_narrow_admission_and_bilateral_isolation(tmp_path: Path) -> None:
    """WU-3 hard locks:
    1. Core (application/interfaces/infrastructure) cannot import src.adapters directly outside provider_admission.py;
    2. Core cannot import futu or longbridge SDK directly, EXCEPT plugin_runtime.py::validate_longbridge_sdk for longbridge;
    3. opend_upgrade_receipt.py may ONLY call require_plugin('market-opend'), NOT broker-futu / broker-longbridge;
    4. Bilateral futu <-> longbridge cross-import isolation;
    5. Zero compatibility shells on disk for retired provider modules.
    """
    _write(tmp_path, "src/application/provider_admission.py", "from src.adapters.futu import retcodes\n")
    _write(tmp_path, "src/application/bad_core_adapter.py", "from src.adapters.futu import gateway\n")
    _write(tmp_path, "src/interfaces/bad_cli_adapter.py", "import src.adapters.longbridge.gateway as lg\n")
    _write(tmp_path, "src/infrastructure/bad_infra_adapter.py", "import importlib\nimportlib.import_module('src.adapters.futu.doctor')\n")

    adapter_v = core_direct_adapters_violations(tmp_path)
    assert not any(e[0] == "src/application/provider_admission.py" for e in adapter_v)
    assert any(e[0] == "src/application/bad_core_adapter.py" for e in adapter_v)
    assert any(e[0] == "src/interfaces/bad_cli_adapter.py" for e in adapter_v)
    assert any(e[0] == "src/infrastructure/bad_infra_adapter.py" for e in adapter_v)

    _write(
        tmp_path,
        "src/application/plugin_runtime.py",
        "def validate_longbridge_sdk():\n"
        "    from longbridge.openapi import Config\n"
        "    return Config\n"
        "def other_fn():\n"
        "    import longbridge\n"
        "    return longbridge\n",
    )
    _write(tmp_path, "src/application/bad_sdk_futu.py", "import futu\n")
    _write(tmp_path, "src/infrastructure/bad_sdk_dyn.py", "import importlib\nimportlib.import_module('longbridge.openapi')\n")

    sdk_v = core_direct_vendor_sdk_violations(tmp_path)
    sdk_lines = {(str(v.path), v.line_no) for v in sdk_v}
    assert ("src/application/plugin_runtime.py", 2) not in sdk_lines
    assert ("src/application/plugin_runtime.py", 5) in sdk_lines
    assert ("src/application/bad_sdk_futu.py", 1) in sdk_lines
    assert ("src/infrastructure/bad_sdk_dyn.py", 2) in sdk_lines

    _write(
        tmp_path,
        "src/application/opend_upgrade_receipt.py",
        "from src.application.plugin_runtime import require_plugin\n"
        "def ok():\n"
        "    return require_plugin('market-opend')\n"
        "def bad():\n"
        "    return require_plugin('broker-futu')\n",
    )
    adm_v = core_vendor_plugin_admission_violations(tmp_path)
    assert not any(e[0] == "src/application/opend_upgrade_receipt.py" and e[1] == "market-opend" for e in adm_v)
    assert any(e[0] == "src/application/opend_upgrade_receipt.py" and e[1] == "broker-futu" for e in adm_v)

    _write(tmp_path, "src/adapters/longbridge/bad_lb.py", "from src.adapters.futu import gateway\n")
    _write(tmp_path, "src/adapters/futu/bad_ft.py", "from src.adapters.longbridge import gateway\n")
    assert any(e[0] == "src/adapters/longbridge/bad_lb.py" for e in longbridge_cross_vendor_violations(tmp_path))
    assert any(e[0] == "src/adapters/futu/bad_ft.py" for e in futu_cross_vendor_violations(tmp_path))

    _write(tmp_path, "src/infrastructure/futu_gateway.py", "# shell\n")
    disk_v = retired_provider_files_on_disk_violations(tmp_path)
    assert any(str(v.path) == "src/infrastructure/futu_gateway.py" for v in disk_v)


def test_r1_05_core_vendor_sdk_dynamic_imports_function_boundary_and_cli_lines(
    tmp_path: Path,
) -> None:
    """Core direct vendor SDK hard lock:
    - Catches aliased dynamic imports (from importlib import import_module as load; load('futu')
      and load('longbridge.openapi'), import importlib as il; il.import_module('futu.common'));
    - Exact static definition-body boundary for plugin_runtime.py::validate_longbridge_sdk:
      allows direct longbridge import in its own body (including try block), while rejecting
      nested def helper, nested async def ahelper, nested class C, futu imports, and other
      top-level functions with exact CLI line numbers;
    - Does NOT false-positive on a normal local helper in a file that never imported import_module.
    """
    _write(
        tmp_path,
        "src/application/aliased_sdk.py",
        "from importlib import import_module as load\n"
        "load('futu')\n"
        "load('longbridge.openapi')\n"
        "import importlib as il\n"
        "il.import_module('futu.common')\n",
    )
    _write(
        tmp_path,
        "src/application/local_helper_ok.py",
        "def load(name):\n"
        "    return name\n"
        "def ok():\n"
        "    return load('futu')\n",
    )
    _write(
        tmp_path,
        "src/application/plugin_runtime.py",
        "def validate_longbridge_sdk():\n"
        "    try:\n"
        "        from longbridge.openapi import Config\n"
        "    except ImportError:\n"
        "        return None\n"
        "    def helper():\n"
        "        import longbridge\n"
        "    async def ahelper():\n"
        "        import longbridge\n"
        "    class C:\n"
        "        import longbridge\n"
        "    return Config\n"
        "def validate_longbridge_sdk_bad_futu():\n"
        "    from importlib import import_module as load\n"
        "    return load('futu')\n",
    )

    sdk_v = core_direct_vendor_sdk_violations(tmp_path)
    sdk_lines = {(str(v.path), v.line_no) for v in sdk_v}
    assert ("src/application/aliased_sdk.py", 2) in sdk_lines
    assert ("src/application/aliased_sdk.py", 3) in sdk_lines
    assert ("src/application/aliased_sdk.py", 5) in sdk_lines
    assert not any(p == "src/application/local_helper_ok.py" for p, _ in sdk_lines)
    assert ("src/application/plugin_runtime.py", 3) not in sdk_lines
    assert ("src/application/plugin_runtime.py", 7) in sdk_lines
    assert ("src/application/plugin_runtime.py", 9) in sdk_lines
    assert ("src/application/plugin_runtime.py", 11) in sdk_lines
    assert ("src/application/plugin_runtime.py", 15) in sdk_lines

    proc = subprocess.run(
        [
            sys.executable,
            str(ROOT / "scripts" / "guardrails_check.py"),
            "--check-provider-boundaries",
            "--provider-boundaries-root",
            str(tmp_path),
        ],
        cwd=str(ROOT),
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert proc.returncode == 1
    out = proc.stdout + proc.stderr
    assert "src/application/aliased_sdk.py:2:" in out
    assert "src/application/aliased_sdk.py:3:" in out
    assert "src/application/aliased_sdk.py:5:" in out
    assert "src/application/plugin_runtime.py:3:" not in out
    assert "src/application/plugin_runtime.py:7:" in out
    assert "src/application/plugin_runtime.py:9:" in out
    assert "src/application/plugin_runtime.py:11:" in out
    assert "src/application/plugin_runtime.py:15:" in out
    assert "local_helper_ok.py" not in out


def test_r1_06_bilateral_cross_vendor_plugin_id_hard_lock_and_cli_lines(
    tmp_path: Path,
) -> None:
    """R1-06: Bilateral futu <-> longbridge isolation also blocks cross-vendor require_plugin
    plugin IDs (including market-opend from longbridge, broker-futu from longbridge, and
    broker-longbridge from futu), while allowing same-vendor plugin IDs and reporting exact CLI lines.
    """
    _write(
        tmp_path,
        "src/adapters/longbridge/bad_plugin.py",
        "from src.application.plugin_runtime import require_plugin as rp\n"
        "rp('broker-futu')\n"
        "rp('market-opend')\n"
        "rp('broker-longbridge')\n",
    )
    _write(
        tmp_path,
        "src/adapters/futu/bad_plugin.py",
        "from src.application.plugin_runtime import require_plugin\n"
        "require_plugin('broker-longbridge')\n"
        "require_plugin('market-opend')\n"
        "require_plugin('broker-futu')\n",
    )

    lb_v = longbridge_cross_vendor_violations(tmp_path)
    ft_v = futu_cross_vendor_violations(tmp_path)
    assert any(e[0] == "src/adapters/longbridge/bad_plugin.py" and e[1] == "broker-futu" for e in lb_v)
    assert any(e[0] == "src/adapters/longbridge/bad_plugin.py" and e[1] == "market-opend" for e in lb_v)
    assert not any(e[0] == "src/adapters/longbridge/bad_plugin.py" and e[1] == "broker-longbridge" for e in lb_v)
    assert any(e[0] == "src/adapters/futu/bad_plugin.py" and e[1] == "broker-longbridge" for e in ft_v)
    assert not any(e[0] == "src/adapters/futu/bad_plugin.py" and e[1] == "market-opend" for e in ft_v)
    assert not any(e[0] == "src/adapters/futu/bad_plugin.py" and e[1] == "broker-futu" for e in ft_v)

    proc = subprocess.run(
        [
            sys.executable,
            str(ROOT / "scripts" / "guardrails_check.py"),
            "--check-provider-boundaries",
            "--provider-boundaries-root",
            str(tmp_path),
        ],
        cwd=str(ROOT),
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert proc.returncode == 1
    out = proc.stdout + proc.stderr
    assert "src/adapters/longbridge/bad_plugin.py:2:" in out
    assert "src/adapters/longbridge/bad_plugin.py:3:" in out
    assert "src/adapters/longbridge/bad_plugin.py:4:" not in out
    assert "src/adapters/futu/bad_plugin.py:2:" in out
    assert "src/adapters/futu/bad_plugin.py:3:" not in out
    assert "src/adapters/futu/bad_plugin.py:4:" not in out


def test_single_pass_parses_each_python_file_at_most_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Single-pass invariant: check_provider_layer_boundaries parses every expected .py file
    under src/ and domain/ exactly once (no missed files, no duplicate parses), retired-file
    on-disk check parses 0 files, and check_stale_whitelists=True still flags stale entries.
    """
    expected_rels = {
        "src/ports/sample.py",
        "domain/domain/sample.py",
        "src/application/sample.py",
        "src/interfaces/sample.py",
        "src/infrastructure/sample.py",
        "src/adapters/futu/sample.py",
        "src/adapters/longbridge/sample.py",
    }
    for rel in sorted(expected_rels):
        _write(tmp_path, rel, "import json\nVALUE = 1\n")

    orig_parse = ast.parse
    parsed_counts: Counter[str] = Counter()

    def counting_parse(source: str, filename: str = "<unknown>", *args, **kwargs):
        parsed_counts[filename] += 1
        return orig_parse(source, filename, *args, **kwargs)

    monkeypatch.setattr(ast, "parse", counting_parse)

    assert retired_provider_files_on_disk_violations(tmp_path) == []
    assert sum(parsed_counts.values()) == 0

    issues = check_provider_layer_boundaries(tmp_path, check_stale_whitelists=False)
    assert issues == []
    assert set(parsed_counts.keys()) == expected_rels
    assert all(count == 1 for count in parsed_counts.values()), dict(parsed_counts)

    # Verify stale whitelist detection stays wired using a temporary synthetic whitelist entry
    parsed_counts.clear()
    stale_edge = ("src/application/sample.py", "src.infrastructure.fake_provider", "import", "<module>")
    monkeypatch.setattr(
        "scripts.guardrails_check.WU2_CORE_TO_PROVIDER_INFRA_WHITELIST",
        frozenset({stale_edge}),
    )
    stale_issues = check_provider_layer_boundaries(tmp_path, check_stale_whitelists=True)
    assert any("stale WU2_CORE_TO_PROVIDER_INFRA_WHITELIST" in item.reason for item in stale_issues)
    assert set(parsed_counts.keys()) == expected_rels
    assert all(count == 1 for count in parsed_counts.values()), dict(parsed_counts)

    # Reject subset or wrong-root scans passed to full-root boundary check
    subset_scan = ProviderBoundaryScan(
        root=tmp_path.resolve(),
        is_full_root_scan=False,
        modules={},
        edge_lines={},
    )
    with pytest.raises(ValueError, match="full-root"):
        check_provider_layer_boundaries(tmp_path, check_stale_whitelists=False, scan=subset_scan)

    wrong_root_scan = ProviderBoundaryScan(
        root=ROOT.resolve(),
        is_full_root_scan=True,
        modules={},
        edge_lines={},
    )
    with pytest.raises(ValueError, match="root mismatch"):
        check_provider_layer_boundaries(tmp_path, check_stale_whitelists=False, scan=wrong_root_scan)


def test_negative_direct_dunder_import_lazy_dicts_and_ports_nonliteral_dynamic(
    tmp_path: Path,
) -> None:
    """Cover direct __import__, _LAZY_EXPORTS/_LAZY_IMPORTS targeting adapters/SDK/retired
    modules, non-literal dynamic imports in src/ports, and non-literal require_plugin in domain.
    """
    _write(
        tmp_path,
        "src/application/bad_dunder.py",
        "__import__('futu')\n"
        "__import__(name='longbridge.openapi')\n",
    )
    _write(
        tmp_path,
        "src/application/bad_lazy.py",
        "_LAZY_EXPORTS = {\n"
        "    'gw': ('src.adapters.futu.gateway', 'FutuGateway'),\n"
        "    'sdk': ('futu', 'OpenQuoteContext'),\n"
        "}\n"
        "_LAZY_IMPORTS = {\n"
        "    'old': ('src.infrastructure.futu_gateway', 'FutuGateway'),\n"
        "}\n",
    )
    _write(
        tmp_path,
        "src/ports/bad_nonliteral.py",
        "import importlib\n"
        "from importlib import import_module as load\n"
        "def f(mod_name: str):\n"
        "    importlib.import_module(mod_name)\n"
        "    return load(mod_name)\n",
    )
    _write(
        tmp_path,
        "domain/domain/bad_nonliteral_plugin.py",
        "from src.application.plugin_runtime import require_plugin\n"
        "def f(pid: str):\n"
        "    return require_plugin(pid)\n",
    )

    sdk_v = core_direct_vendor_sdk_violations(tmp_path)
    sdk_lines = {(str(v.path), v.line_no) for v in sdk_v}
    assert ("src/application/bad_dunder.py", 1) in sdk_lines
    assert ("src/application/bad_dunder.py", 2) in sdk_lines
    assert ("src/application/bad_lazy.py", 3) in sdk_lines

    adapter_v = core_direct_adapters_violations(tmp_path)
    assert any(e[0] == "src/application/bad_lazy.py" and e[1] == "src.adapters.futu.gateway" for e in adapter_v)

    retired_v = retired_provider_module_violations(tmp_path)
    assert any(e[0] == "src/application/bad_lazy.py" and e[1] == "src.infrastructure.futu_gateway" for e in retired_v)

    ports_v = ports_boundary_violations(tmp_path)
    ports_lines = {(str(v.path), v.line_no) for v in ports_v}
    assert ("src/ports/bad_nonliteral.py", 4) in ports_lines
    assert ("src/ports/bad_nonliteral.py", 5) in ports_lines

    dom_v = domain_boundary_violations(tmp_path)
    assert any(
        e[0] == "domain/domain/bad_nonliteral_plugin.py" and e[2] == "require_plugin"
        for e in dom_v
    ), dom_v


def test_positive_allowlisted_composition_root_and_non_vendor_plugins(tmp_path: Path) -> None:
    """Allowlisted composition root, narrow opend_upgrade_receipt, non-vendor plugins,
    validate_longbridge_sdk direct body (including try block), and unrelated local helpers
    produce zero violations.
    """
    _write(
        tmp_path,
        "src/application/provider_admission.py",
        "from src.adapters.futu import gateway as fg\n"
        "from src.adapters.longbridge import gateway as lg\n"
        "from src.application.plugin_runtime import require_plugin\n"
        "def boot():\n"
        "    require_plugin('broker-futu')\n"
        "    require_plugin('market-opend')\n"
        "    require_plugin('broker-longbridge')\n"
        "    return fg, lg\n",
    )
    _write(
        tmp_path,
        "src/application/opend_upgrade_receipt.py",
        "from src.application.plugin_runtime import require_plugin\n"
        "def run():\n"
        "    return require_plugin('market-opend')\n",
    )
    _write(
        tmp_path,
        "src/application/non_vendor_plugins.py",
        "from src.application.plugin_runtime import require_plugin\n"
        "def run():\n"
        "    return (require_plugin('feishu'), require_plugin('pm'), require_plugin('position-advice'))\n",
    )
    _write(
        tmp_path,
        "src/application/plugin_runtime.py",
        "def validate_longbridge_sdk():\n"
        "    try:\n"
        "        from longbridge.openapi import Config, TradeContext\n"
        "    except ImportError:\n"
        "        return None\n"
        "    return (Config, TradeContext)\n",
    )
    _write(
        tmp_path,
        "src/application/local_load_ok.py",
        "def load(name: str) -> str:\n"
        "    return name\n"
        "def run():\n"
        "    return load('futu')\n",
    )

    assert check_provider_layer_boundaries(tmp_path, check_stale_whitelists=False) == []


def test_r1_fix01_builtins_dunder_import_direct_alias_ports_core_and_bilateral_with_cli_lines(
    tmp_path: Path,
) -> None:
    """R1-01: Direct `from builtins import __import__ as load` alias triggers ports (non-literal),
    core SDK, and bilateral futu <-> longbridge checks with exact line numbers, while unrelated
    local helpers and other builtins aliases stay clean.
    """
    _write(
        tmp_path,
        "src/ports/bad_builtin_load.py",
        "from builtins import __import__ as load\n"
        "def f(name: str): return load(name)\n",
    )
    _write(
        tmp_path,
        "src/application/bad_builtin_load.py",
        "from builtins import __import__ as load\n"
        "load('futu')\n",
    )
    _write(
        tmp_path,
        "src/adapters/longbridge/bad_builtin_load.py",
        "from builtins import __import__ as load\n"
        "load('futu')\n",
    )
    _write(
        tmp_path,
        "src/adapters/futu/bad_builtin_load.py",
        "from builtins import __import__ as load\n"
        "load('longbridge.openapi')\n",
    )
    _write(
        tmp_path,
        "src/application/ok_local_load.py",
        "def load(name: str) -> str:\n"
        "    return name\n"
        "load('futu')\n",
    )
    _write(
        tmp_path,
        "src/application/ok_builtins_other.py",
        "from builtins import len as load\n"
        "load('futu')\n",
    )

    ports_lines = {(str(v.path), v.line_no) for v in ports_boundary_violations(tmp_path)}
    assert ("src/ports/bad_builtin_load.py", 2) in ports_lines, ports_lines

    sdk_lines = {(str(v.path), v.line_no) for v in core_direct_vendor_sdk_violations(tmp_path)}
    assert ("src/application/bad_builtin_load.py", 2) in sdk_lines, sdk_lines
    assert not any(p in {"src/application/ok_local_load.py", "src/application/ok_builtins_other.py"} for p, _ in sdk_lines)

    lb_v = longbridge_cross_vendor_violations(tmp_path)
    assert ("src/adapters/longbridge/bad_builtin_load.py", "futu", "__import__", "<dynamic>") in lb_v

    ft_v = futu_cross_vendor_violations(tmp_path)
    assert ("src/adapters/futu/bad_builtin_load.py", "longbridge.openapi", "__import__", "<dynamic>") in ft_v

    proc = subprocess.run(
        [
            sys.executable,
            str(ROOT / "scripts" / "guardrails_check.py"),
            "--check-provider-boundaries",
            "--provider-boundaries-root",
            str(tmp_path),
        ],
        cwd=str(ROOT),
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert proc.returncode == 1
    out = proc.stdout + proc.stderr
    assert "src/ports/bad_builtin_load.py:2:" in out
    assert "src/application/bad_builtin_load.py:2:" in out
    assert "src/adapters/longbridge/bad_builtin_load.py:2:" in out
    assert "src/adapters/futu/bad_builtin_load.py:2:" in out
    assert "ok_local_load.py" not in out
    assert "ok_builtins_other.py" not in out


def test_wu4_retired_plugins_and_transport_shells_caught_on_disk_and_import(tmp_path: Path) -> None:
    """WU-4: Removed src/application/plugins/* and retired infrastructure transport shells
    must be rejected both on disk (0 AST parses) and when imported statically or dynamically.
    """
    _write(tmp_path, "src/application/plugins/__init__.py", "# shell\n")
    _write(tmp_path, "src/application/plugins/feishu/bot.py", "# shell\n")
    _write(tmp_path, "src/infrastructure/portfolio_management_client.py", "# shell\n")
    _write(tmp_path, "src/infrastructure/feishu_ws_client.py", "# shell\n")
    _write(
        tmp_path,
        "src/application/bad_wu4_imports.py",
        "import importlib\n"
        "from src.application.plugins.pm import PortfolioManagementClient\n"
        "from src.infrastructure.portfolio_management_client import DEFAULT_SERVICE_URL\n"
        "from src.infrastructure.feishu_ws_client import start_feishu_ws_client\n"
        "importlib.import_module('src.application.plugins.wechat.ilink_client')\n",
    )

    disk_paths = {v.path.as_posix() for v in retired_provider_files_on_disk_violations(tmp_path)}
    assert "src/application/plugins/__init__.py" in disk_paths
    assert "src/application/plugins/feishu/bot.py" in disk_paths
    assert "src/infrastructure/portfolio_management_client.py" in disk_paths
    assert "src/infrastructure/feishu_ws_client.py" in disk_paths

    import_targets = {e[1] for e in retired_provider_module_violations(tmp_path)}
    assert "src.application.plugins.pm" in import_targets
    assert "src.infrastructure.portfolio_management_client" in import_targets
    assert "src.infrastructure.feishu_ws_client" in import_targets
    assert "src.application.plugins.wechat.ilink_client" in import_targets


def test_wu4_core_lark_oapi_hard_lock_and_validate_feishu_sdk_function_boundary(tmp_path: Path) -> None:
    """WU-4: lark_oapi is forbidden across core (application/interfaces/infrastructure),
    allowlisted ONLY in the direct body of src/application/plugin_runtime.py::validate_feishu_sdk
    (nested defs/classes do not inherit the exception), while src/adapters/feishu/ws_client.py is allowed.
    """
    _write(
        tmp_path,
        "src/application/plugin_runtime.py",
        "def validate_feishu_sdk():\n"
        "    try:\n"
        "        import lark_oapi as lark\n"
        "        from lark_oapi.core.enum import LogLevel\n"
        "    except ImportError:\n"
        "        return None\n"
        "    def inner():\n"
        "        import lark_oapi\n"
        "    class InnerCls:\n"
        "        import lark_oapi\n"
        "    return (lark, LogLevel)\n"
        "def other_fn():\n"
        "    import lark_oapi\n",
    )
    _write(tmp_path, "src/infrastructure/bad_lark.py", "import lark_oapi\n")
    _write(tmp_path, "src/adapters/feishu/ws_client.py", "import lark_oapi\n")

    sdk_lines = {(v.path.as_posix(), v.line_no) for v in core_direct_vendor_sdk_violations(tmp_path)}
    assert ("src/application/plugin_runtime.py", 3) not in sdk_lines
    assert ("src/application/plugin_runtime.py", 4) not in sdk_lines
    assert ("src/application/plugin_runtime.py", 8) in sdk_lines
    assert ("src/application/plugin_runtime.py", 10) in sdk_lines
    assert ("src/application/plugin_runtime.py", 13) in sdk_lines
    assert ("src/infrastructure/bad_lark.py", 1) in sdk_lines
    assert not any(path == "src/adapters/feishu/ws_client.py" for path, _ in sdk_lines)


def test_wu4_wechat_ilink_client_declared_public_names_and_error_identity() -> None:
    """WU-4: wechat_clawbot/ilink_client.py preserves all 6 declared public names via __all__
    and shares the exact WechatClawbotError class object with contracts and adapter.
    """
    from scripts.guardrails_check import declared_public_names
    from src.adapters.wechat import ilink_client as adapter_ilink
    from src.application.channels.wechat_clawbot import contracts, ilink_client as facade_ilink

    text = (ROOT / "src/application/channels/wechat_clawbot/ilink_client.py").read_text(encoding="utf-8")
    assert declared_public_names(text) == frozenset({
        "DEFAULT_ILINK_BASE_URL",
        "HttpJsonFn",
        "ILINK_CHANNEL_VERSION",
        "WechatClawbotClient",
        "WechatClawbotError",
        "http_json",
    })
    assert adapter_ilink.WechatClawbotError is facade_ilink.WechatClawbotError
    assert adapter_ilink.WechatClawbotError is contracts.WechatClawbotError


def test_r1_fix02_fetch_control_direct_from_current_futu_gateway_abs_rel_and_alias(
    tmp_path: Path,
) -> None:
    """R1-02: Importing fetch_control primitives directly from current src.adapters.futu.gateway
    via absolute, relative, or aliased `from ... import` is caught with exact line numbers,
    without weakening core_direct_adapters_violations or flagging legitimate fetch_control imports.
    """
    _write(
        tmp_path,
        "src/adapters/futu/bad_abs_fc.py",
        "from src.adapters.futu.gateway import check_fetch_control\n",
    )
    _write(
        tmp_path,
        "src/adapters/futu/bad_rel_fc.py",
        "# comment\n"
        "from .gateway import wait_fetch_control as wait\n",
    )
    _write(
        tmp_path,
        "src/application/bad_core_gateway_fc.py",
        "from src.adapters.futu.gateway import check_fetch_control\n",
    )
    _write(
        tmp_path,
        "src/adapters/futu/ok_infra_fc.py",
        "from src.infrastructure.fetch_control import check_fetch_control, wait_fetch_control\n",
    )
    _write(
        tmp_path,
        "src/adapters/futu/ok_gateway_normal.py",
        "from .gateway import FutuGateway\n",
    )
    _write(
        tmp_path,
        "src/adapters/futu/gateway.py",
        "from src.infrastructure.fetch_control import check_fetch_control\n",
    )

    fc_v = fetch_control_via_futu_gateway_violations(tmp_path)
    assert ("src/adapters/futu/bad_abs_fc.py", "src.adapters.futu.gateway", "from_import", "check_fetch_control") in fc_v
    assert ("src/adapters/futu/bad_rel_fc.py", "src.adapters.futu.gateway", "from_import", "wait_fetch_control") in fc_v
    assert ("src/application/bad_core_gateway_fc.py", "src.adapters.futu.gateway", "from_import", "check_fetch_control") in fc_v
    assert not any(e[0] in {"src/adapters/futu/ok_infra_fc.py", "src/adapters/futu/ok_gateway_normal.py", "src/adapters/futu/gateway.py"} for e in fc_v)

    adapter_v = core_direct_adapters_violations(tmp_path)
    assert any(e[0] == "src/application/bad_core_gateway_fc.py" for e in adapter_v), adapter_v

    proc = subprocess.run(
        [
            sys.executable,
            str(ROOT / "scripts" / "guardrails_check.py"),
            "--check-provider-boundaries",
            "--provider-boundaries-root",
            str(tmp_path),
        ],
        cwd=str(ROOT),
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert proc.returncode == 1
    out = proc.stdout + proc.stderr
    assert "src/adapters/futu/bad_abs_fc.py:1:" in out
    assert "src/adapters/futu/bad_rel_fc.py:2:" in out
    assert "src/application/bad_core_gateway_fc.py:1:" in out
    assert "ok_infra_fc.py" not in out
    assert "ok_gateway_normal.py" not in out
    assert "src/adapters/futu/gateway.py:" not in out


def test_r1_fix03_domain_forbids_bare_adapters_providers_and_om_prefix(tmp_path: Path) -> None:
    """R1-03: domain_boundary_violations blocks bare adapters, providers, and om_* root packages
    per plan §5.1 rule 2 while allowing stdlib and intra-domain imports.
    """
    _write(tmp_path, "domain/domain/bad_adapters.py", "import adapters\n")
    _write(tmp_path, "domain/domain/bad_from_adapters.py", "from adapters import futu\n")
    _write(tmp_path, "domain/domain/bad_providers.py", "import providers.market\n")
    _write(tmp_path, "domain/domain/bad_om_other.py", "import om_other\n")
    _write(tmp_path, "domain/domain/bad_om_pa.py", "import om_position_advice_plugin\n")
    _write(
        tmp_path,
        "domain/domain/ok_stdlib_and_domain.py",
        "import json\n"
        "from dataclasses import dataclass\n"
        "from domain.domain import types\n",
    )

    dom_v = domain_boundary_violations(tmp_path)
    bad_files = {edge[0] for edge in dom_v}
    assert "domain/domain/bad_adapters.py" in bad_files
    assert "domain/domain/bad_from_adapters.py" in bad_files
    assert "domain/domain/bad_providers.py" in bad_files
    assert "domain/domain/bad_om_other.py" in bad_files
    assert "domain/domain/bad_om_pa.py" in bad_files
    assert "domain/domain/ok_stdlib_and_domain.py" not in bad_files

    proc = subprocess.run(
        [
            sys.executable,
            str(ROOT / "scripts" / "guardrails_check.py"),
            "--check-provider-boundaries",
            "--provider-boundaries-root",
            str(tmp_path),
        ],
        cwd=str(ROOT),
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert proc.returncode == 1
    out = proc.stdout + proc.stderr
    assert "domain/domain/bad_adapters.py:1:" in out
    assert "domain/domain/bad_from_adapters.py:1:" in out
    assert "domain/domain/bad_providers.py:1:" in out
    assert "domain/domain/bad_om_other.py:1:" in out
    assert "domain/domain/bad_om_pa.py:1:" in out
    assert "ok_stdlib_and_domain.py" not in out
