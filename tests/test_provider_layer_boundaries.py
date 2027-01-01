from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

from scripts.guardrails_check import (
    WU2_BUSINESS_CORE_TO_VENDOR_APP_WHITELIST,
    WU2_CORE_TO_PROVIDER_INFRA_WHITELIST,
    business_core_to_vendor_app_edges,
    check_provider_layer_boundaries,
    core_direct_providers_violations,
    core_to_provider_infra_edges,
    core_vendor_plugin_admission_violations,
    domain_boundary_violations,
    fetch_control_via_futu_gateway_violations,
    longbridge_cross_vendor_violations,
    ports_boundary_violations,
    retired_provider_module_violations,
)


ROOT = Path(__file__).resolve().parents[1]


def _write(base: Path, rel: str, source: str) -> Path:
    path = base / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(source, encoding="utf-8")
    return path


# ---------------------------------------------------------------------------
# Repository Positive Guards
# ---------------------------------------------------------------------------


def test_ports_layer_is_stdlib_only_and_vendor_free() -> None:
    assert ports_boundary_violations(ROOT) == []


def test_domain_never_imports_src_scripts_plugins_or_vendors() -> None:
    assert domain_boundary_violations(ROOT) == []


def test_src_and_domain_do_not_import_fetch_control_via_futu_gateway() -> None:
    assert fetch_control_via_futu_gateway_violations(ROOT) == []


def test_src_and_domain_do_not_import_retired_provider_modules() -> None:
    assert retired_provider_module_violations(ROOT) == []


def test_core_provider_plugin_admission_is_confined_to_allowlist() -> None:
    assert core_vendor_plugin_admission_violations(ROOT) == []


def test_core_never_imports_src_providers_directly() -> None:
    assert core_direct_providers_violations(ROOT) == []


def test_longbridge_never_cross_imports_futu_or_opend() -> None:
    assert longbridge_cross_vendor_violations(ROOT) == []


def test_core_to_provider_infra_matches_exact_wu2_per_symbol_whitelist() -> None:
    actual = core_to_provider_infra_edges(ROOT)
    unexpected = sorted(actual - WU2_CORE_TO_PROVIDER_INFRA_WHITELIST)
    stale = sorted(WU2_CORE_TO_PROVIDER_INFRA_WHITELIST - actual)
    assert unexpected == [], f"Unexpected core->provider_infra edges: {unexpected}"
    assert stale == [], f"Stale whitelist entries (remove them): {stale}"


def test_business_core_to_vendor_app_matches_exact_wu2_per_symbol_whitelist() -> None:
    actual = business_core_to_vendor_app_edges(ROOT)
    unexpected = sorted(actual - WU2_BUSINESS_CORE_TO_VENDOR_APP_WHITELIST)
    stale = sorted(WU2_BUSINESS_CORE_TO_VENDOR_APP_WHITELIST - actual)
    assert unexpected == [], f"Unexpected business_core->vendor_app edges: {unexpected}"
    assert stale == [], f"Stale whitelist entries (remove them): {stale}"


def test_full_check_provider_layer_boundaries_passes_on_repo() -> None:
    assert check_provider_layer_boundaries(ROOT, check_stale_whitelists=True) == []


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


def test_negative_lexical_scope_aliases_not_clobbered_by_later_function(tmp_path: Path) -> None:
    """Finding 12: later function reusing an alias name must not hide earlier violation."""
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
        "src/application/legit_shadow.py",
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
    assert not any(p == "src/application/legit_shadow.py" for p, _ln in by_path), by_path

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
    assert "src/application/legit_shadow.py" not in combined


def test_finding12_class_scope_and_closure_late_import_boundaries(tmp_path: Path) -> None:
    """Finding 12 R2: class bodies do not shadow method globals; enclosing function late imports resolve in closures."""
    # Exact R2 counterexample 1: class-body `import os as rt` MUST NOT shadow module `rt` inside method `f`
    _write(
        tmp_path,
        "src/application/class_escape.py",
        "import src.application.plugin_runtime as rt\n"
        "class A:\n"
        "    import os as rt\n"
        "    def f(self):\n"
        "        return rt.require_plugin('market-opend')\n",
    )
    # Exact R2 counterexample 2: enclosing function late `from ... import require_plugin as rp` binds closure in `f`
    _write(
        tmp_path,
        "src/application/closure_late_import.py",
        "def outer():\n"
        "    def f():\n"
        "        return rp('broker-futu')\n"
        "    from src.application.plugin_runtime import require_plugin as rp\n"
        "    return f()\n",
    )
    # Closure late attribute alias assignment after nested def
    _write(
        tmp_path,
        "src/application/closure_late_attr_alias.py",
        "def outer():\n"
        "    def f():\n"
        "        return rp('market-opend')\n"
        "    import src.application.plugin_runtime as rt\n"
        "    rp = rt.require_plugin\n"
        "    return f()\n",
    )
    # Legitimate shadowing controls (MUST NOT report false positives):
    # - class-body expression directly shadowed by class-body `import os as rt`
    # - outer function shadowing module-level `rp` with `import os as rp` for nested closure
    _write(
        tmp_path,
        "src/application/legit_class_and_closure_shadow.py",
        "import os as rt\n"
        "class B:\n"
        "    import os as rt\n"
        "    x = rt.require_plugin('market-opend')\n"
        "def safe_outer():\n"
        "    def inner():\n"
        "        return rp('broker-futu')\n"
        "    import os as rp\n"
        "    return inner\n",
    )

    violations = check_provider_layer_boundaries(tmp_path, check_stale_whitelists=False)
    by_path = {(str(v.path), v.line_no): v.reason + " " + v.line for v in violations}
    assert any(p == "src/application/class_escape.py" and ln == 5 for p, ln in by_path), by_path
    assert any(p == "src/application/closure_late_import.py" and ln == 3 for p, ln in by_path), by_path
    assert any(p == "src/application/closure_late_attr_alias.py" and ln == 3 for p, ln in by_path), by_path
    assert not any(p == "src/application/legit_class_and_closure_shadow.py" for p, _ln in by_path), by_path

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
    assert "src/application/class_escape.py:5:" in combined
    assert "src/application/closure_late_import.py:3:" in combined
    assert "src/application/closure_late_attr_alias.py:3:" in combined
    assert "src/application/legit_class_and_closure_shadow.py" not in combined


def test_finding12_module_import_outer_alias_inner_closure_boundaries(tmp_path: Path) -> None:
    """Finding 12 R3: module-level import aliased in outer function and invoked in inner closure
    (defined before or after assignment), multi-hop/annotated aliases, class-in-function escape,
    plus legitimate shadowing and non-provider controls and exact CLI line numbers.
    """
    # Exact R3 counterexample: module import -> outer alias -> inner closure call (def after assign)
    _write(
        tmp_path,
        "src/application/mod_outer_alias_after.py",
        "import src.application.plugin_runtime as rt\n"
        "def outer():\n"
        "    rp = rt.require_plugin\n"
        "    def f(): return rp('broker-futu')\n"
        "    return f()\n",
    )
    # Inner def BEFORE assignment in outer referencing module-level import
    _write(
        tmp_path,
        "src/application/mod_outer_alias_before.py",
        "import src.application.plugin_runtime as rt\n"
        "def outer():\n"
        "    def f():\n"
        "        return rp('market-opend')\n"
        "    rp = rt.require_plugin\n"
        "    return f()\n",
    )
    # Multi-hop + annotated alias + nested 3-level closure
    _write(
        tmp_path,
        "src/application/multihop_closure_alias.py",
        "import src.application.plugin_runtime as rt\n"
        "def grand():\n"
        "    mod = rt\n"
        "    def outer():\n"
        "        rp: object = mod.require_plugin\n"
        "        def inner():\n"
        "            return rp('broker-longbridge')\n"
        "        return inner()\n"
        "    return outer()\n",
    )
    # Class body inside outer function shadowing rp MUST NOT shadow method calling outer's rp
    _write(
        tmp_path,
        "src/application/outer_alias_class_method.py",
        "import src.application.plugin_runtime as rt\n"
        "def outer():\n"
        "    rp = rt.require_plugin\n"
        "    class C:\n"
        "        import os as rp\n"
        "        def m(self):\n"
        "            return rp('broker-futu')\n"
        "    return C().m()\n",
    )
    # Legitimate shadowing and non-provider controls (MUST produce zero violations)
    _write(
        tmp_path,
        "src/application/legit_outer_alias_controls.py",
        "import src.application.plugin_runtime as rt\n"
        "import os as std_rt\n"
        "def shadowed_param(rt):\n"
        "    rp = rt.require_plugin\n"
        "    def f(): return rp('broker-futu')\n"
        "    return f()\n"
        "def shadowed_stdlib():\n"
        "    rp = std_rt.require_plugin\n"
        "    def f(): return rp('broker-futu')\n"
        "    return f()\n"
        "def non_provider_plugin():\n"
        "    rp = rt.require_plugin\n"
        "    def f(): return rp('feishu')\n"
        "    return f()\n"
        "def local_object_shadow():\n"
        "    helper = object()\n"
        "    rp = helper.require_plugin\n"
        "    def f(): return rp('broker-futu')\n"
        "    return f()\n",
    )

    violations = check_provider_layer_boundaries(tmp_path, check_stale_whitelists=False)
    by_path = {(str(v.path), v.line_no): v.reason + " " + v.line for v in violations}
    assert any(p == "src/application/mod_outer_alias_after.py" and ln == 4 for p, ln in by_path), by_path
    assert any(p == "src/application/mod_outer_alias_before.py" and ln == 4 for p, ln in by_path), by_path
    assert any(p == "src/application/multihop_closure_alias.py" and ln == 7 for p, ln in by_path), by_path
    assert any(p == "src/application/outer_alias_class_method.py" and ln == 7 for p, ln in by_path), by_path
    assert not any(p == "src/application/legit_outer_alias_controls.py" for p, _ln in by_path), by_path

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
    assert "src/application/mod_outer_alias_after.py:4:" in combined
    assert "src/application/mod_outer_alias_before.py:4:" in combined
    assert "src/application/multihop_closure_alias.py:7:" in combined
    assert "src/application/outer_alias_class_method.py:7:" in combined
    assert "src/application/legit_outer_alias_controls.py" not in combined
