from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

from scripts.guardrails_check import (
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
    assert WU2_CORE_TO_PROVIDER_INFRA_WHITELIST == frozenset()
    assert WU2_BUSINESS_CORE_TO_VENDOR_APP_WHITELIST == frozenset()
    assert len(RETIRED_PROVIDER_MODULES) == 30
    assert retired_provider_files_on_disk_violations(ROOT) == []
    assert core_direct_adapters_violations(ROOT) == []
    assert core_direct_vendor_sdk_violations(ROOT) == []
    assert futu_cross_vendor_violations(ROOT) == []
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


def test_issue1676_12_closure_rebinding_bare_annotation_pre_call_and_cli_lines(tmp_path: Path) -> None:
    """Issue #1676 #12: unconditional sequential rebinding (def rp / rp = stub) suppresses false
    positive in nested closure, while bare type annotation (rp: object), pre-rebind call,
    no-override, define-before-assign, and one-sided conditional rebind all remain flagged with
    exact CLI line numbers.
    """
    # 1. Exact issue-1676 counterexample: def rp(name) unconditionally shadows rp -> 0 violations
    _write(
        tmp_path,
        "src/application/rebind_def.py",
        "import src.application.plugin_runtime as rt\n"
        "def outer():\n"
        "    rp = rt.require_plugin\n"
        "    def rp(name): return name\n"
        "    def f(): return rp('broker-futu')\n"
        "    return f()\n",
    )
    # 2. Exact issue-1676 variant: rp = stub (outer param) unconditionally shadows rp -> 0 violations
    _write(
        tmp_path,
        "src/application/rebind_stub.py",
        "import src.application.plugin_runtime as rt\n"
        "def outer(stub):\n"
        "    rp = rt.require_plugin\n"
        "    rp = stub\n"
        "    def f(): return rp('broker-futu')\n"
        "    return f()\n",
    )
    # 3. Bare type annotation (no value) MUST NOT clear rp -> flagged on line 5
    _write(
        tmp_path,
        "src/application/bare_ann.py",
        "import src.application.plugin_runtime as rt\n"
        "def outer():\n"
        "    rp = rt.require_plugin\n"
        "    rp: object\n"
        "    def f(): return rp('broker-futu')\n"
        "    return f()\n",
    )
    # 4. Pre-rebind call (f defined and called BEFORE rp = stub) MUST remain flagged on line 4
    _write(
        tmp_path,
        "src/application/call_before_rebind.py",
        "import src.application.plugin_runtime as rt\n"
        "def outer(stub):\n"
        "    rp = rt.require_plugin\n"
        "    def f(): return rp('broker-futu')\n"
        "    x = f()\n"
        "    rp = stub\n"
        "    return x\n",
    )
    # 5. No override control -> flagged on line 4
    _write(
        tmp_path,
        "src/application/no_override.py",
        "import src.application.plugin_runtime as rt\n"
        "def outer():\n"
        "    rp = rt.require_plugin\n"
        "    def f(): return rp('broker-futu')\n"
        "    return f()\n",
    )
    # 6. Define-before-assign -> flagged on line 3
    _write(
        tmp_path,
        "src/application/def_before_assign.py",
        "import src.application.plugin_runtime as rt\n"
        "def outer():\n"
        "    def f(): return rp('broker-futu')\n"
        "    rp = rt.require_plugin\n"
        "    return f()\n",
    )
    # 7. One-sided conditional rebind -> conservatively remains flagged on line 6
    _write(
        tmp_path,
        "src/application/conditional_rebind.py",
        "import src.application.plugin_runtime as rt\n"
        "def outer(flag, stub):\n"
        "    rp = rt.require_plugin\n"
        "    if flag:\n"
        "        rp = stub\n"
        "    def f(): return rp('broker-futu')\n"
        "    return f()\n",
    )

    violations = check_provider_layer_boundaries(tmp_path, check_stale_whitelists=False)
    by_path = {(str(v.path), v.line_no): v.reason + " " + v.line for v in violations}
    assert not any(p == "src/application/rebind_def.py" for p, _ln in by_path), by_path
    assert not any(p == "src/application/rebind_stub.py" for p, _ln in by_path), by_path
    assert any(p == "src/application/bare_ann.py" and ln == 5 for p, ln in by_path), by_path
    assert any(p == "src/application/call_before_rebind.py" and ln == 4 for p, ln in by_path), by_path
    assert any(p == "src/application/no_override.py" and ln == 4 for p, ln in by_path), by_path
    assert any(p == "src/application/def_before_assign.py" and ln == 3 for p, ln in by_path), by_path
    assert any(p == "src/application/conditional_rebind.py" and ln == 6 for p, ln in by_path), by_path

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
    assert "src/application/rebind_def.py" not in combined
    assert "src/application/rebind_stub.py" not in combined
    assert "src/application/bare_ann.py:5:" in combined
    assert "src/application/call_before_rebind.py:4:" in combined
    assert "src/application/no_override.py:4:" in combined
    assert "src/application/def_before_assign.py:3:" in combined
    assert "src/application/conditional_rebind.py:6:" in combined


def test_wu3_hard_locks_adapters_sdk_narrow_admission_and_bilateral_isolation(tmp_path: Path) -> None:
    """WU-3 hard locks:
    1. Core (application/interfaces/infrastructure) cannot import src.adapters directly outside provider_admission.py;
    2. Core cannot import futu or longbridge SDK directly, EXCEPT plugin_runtime.py::validate_longbridge_sdk for longbridge;
    3. opend_upgrade_receipt.py may ONLY call require_plugin('market-opend'), NOT broker-futu / broker-longbridge;
    4. Bilateral futu <-> longbridge cross-import isolation;
    5. Zero compatibility shells on disk for retired provider modules.
    """
    # 1. Core direct adapters import (allowed in provider_admission.py, forbidden elsewhere)
    _write(tmp_path, "src/application/provider_admission.py", "from src.adapters.futu import retcodes\n")
    _write(tmp_path, "src/application/bad_core_adapter.py", "from src.adapters.futu import gateway\n")
    _write(tmp_path, "src/interfaces/bad_cli_adapter.py", "import src.adapters.longbridge.gateway as lg\n")
    _write(tmp_path, "src/infrastructure/bad_infra_adapter.py", "import importlib\nimportlib.import_module('src.adapters.futu.doctor')\n")

    adapter_v = core_direct_adapters_violations(tmp_path)
    assert not any(e[0] == "src/application/provider_admission.py" for e in adapter_v)
    assert any(e[0] == "src/application/bad_core_adapter.py" for e in adapter_v)
    assert any(e[0] == "src/interfaces/bad_cli_adapter.py" for e in adapter_v)
    assert any(e[0] == "src/infrastructure/bad_infra_adapter.py" for e in adapter_v)

    # 2. Core direct vendor SDK hard lock with exact function-level allowlist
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

    # 3. opend_upgrade_receipt.py narrow allowlist (market-opend only)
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

    # 4. Bilateral futu <-> longbridge isolation
    _write(tmp_path, "src/adapters/longbridge/bad_lb.py", "from src.adapters.futu import gateway\n")
    _write(tmp_path, "src/adapters/futu/bad_ft.py", "from src.adapters.longbridge import gateway\n")
    assert any(e[0] == "src/adapters/longbridge/bad_lb.py" for e in longbridge_cross_vendor_violations(tmp_path))
    assert any(e[0] == "src/adapters/futu/bad_ft.py" for e in futu_cross_vendor_violations(tmp_path))

    # 5. Retired provider module shell on disk is rejected
    _write(tmp_path, "src/infrastructure/futu_gateway.py", "# shell\n")
    disk_v = retired_provider_files_on_disk_violations(tmp_path)
    assert any(str(v.path) == "src/infrastructure/futu_gateway.py" for v in disk_v)


def test_r1_05_core_vendor_sdk_lexical_alias_dynamic_imports_shadowing_and_cli_lines(
    tmp_path: Path,
) -> None:
    """R1-05: core_direct_vendor_sdk_violations reuses lexical boundary edges:
    - Catches aliased dynamic imports (from importlib import import_module as load; load('futu')
      and load('longbridge.openapi'), import importlib as il; il.import_module('futu'));
    - Does NOT false-positive on legitimately shadowed local helpers;
    - Preserves exact function-level allowlist plugin_runtime.py::validate_longbridge_sdk
      (for longbridge only, not futu, not other functions);
    - Reports exact line numbers via guardrails_check.py CLI.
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
        "src/application/shadowed_sdk_ok.py",
        "from importlib import import_module as load\n"
        "def ok():\n"
        "    def load(name):\n"
        "        return name\n"
        "    return load('futu')\n",
    )
    _write(
        tmp_path,
        "src/application/plugin_runtime.py",
        "from importlib import import_module as load\n"
        "def validate_longbridge_sdk():\n"
        "    return load('longbridge.openapi')\n"
        "def validate_longbridge_sdk_bad_futu():\n"
        "    return load('futu')\n",
    )

    sdk_v = core_direct_vendor_sdk_violations(tmp_path)
    sdk_lines = {(str(v.path), v.line_no) for v in sdk_v}
    assert ("src/application/aliased_sdk.py", 2) in sdk_lines
    assert ("src/application/aliased_sdk.py", 3) in sdk_lines
    assert ("src/application/aliased_sdk.py", 5) in sdk_lines
    assert not any(p == "src/application/shadowed_sdk_ok.py" for p, _ in sdk_lines)
    assert ("src/application/plugin_runtime.py", 3) not in sdk_lines
    assert ("src/application/plugin_runtime.py", 5) in sdk_lines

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
    assert "src/application/plugin_runtime.py:5:" in out
    assert "shadowed_sdk_ok.py" not in out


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


def test_r2_05a_unshadowed_builtin_import_alias_assign_annassign_and_shadowing(
    tmp_path: Path,
) -> None:
    """R2-05a: Unshadowed builtin __import__ assigned to an alias (Assign or valued AnnAssign)
    must be caught as a lexical dynamic import edge with exact CLI line numbers, while
    legitimate shadowing of __import__ (param, local def, module def) produces zero violations.
    """
    _write(
        tmp_path,
        "src/application/alias_builtin_import_module.py",
        "import_module = __import__\n"
        "import_module('futu')\n",
    )
    _write(
        tmp_path,
        "src/application/alias_builtin_load.py",
        "load = __import__\n"
        "load('longbridge.openapi')\n",
    )
    _write(
        tmp_path,
        "src/application/alias_builtin_annassign.py",
        "load: object = __import__\n"
        "load('futu')\n",
    )
    _write(
        tmp_path,
        "src/application/alias_builtin_late_module.py",
        "def f():\n"
        "    return late_load('futu')\n"
        "late_load = __import__\n",
    )
    _write(
        tmp_path,
        "src/application/shadowed_builtin_ok.py",
        "def param_shadow(__import__):\n"
        "    load = __import__\n"
        "    return load('futu')\n"
        "def local_def_shadow():\n"
        "    def __import__(name):\n"
        "        return name\n"
        "    load: object = __import__\n"
        "    return load('futu')\n",
    )
    _write(
        tmp_path,
        "src/application/module_shadowed_builtin_ok.py",
        "def __import__(name):\n"
        "    return name\n"
        "load = __import__\n"
        "load('futu')\n"
        "def f():\n"
        "    return load('longbridge')\n",
    )

    sdk_v = core_direct_vendor_sdk_violations(tmp_path)
    sdk_lines = {(str(v.path), v.line_no) for v in sdk_v}
    assert ("src/application/alias_builtin_import_module.py", 2) in sdk_lines, sdk_lines
    assert ("src/application/alias_builtin_load.py", 2) in sdk_lines, sdk_lines
    assert ("src/application/alias_builtin_annassign.py", 2) in sdk_lines, sdk_lines
    assert ("src/application/alias_builtin_late_module.py", 2) in sdk_lines, sdk_lines
    assert not any(p == "src/application/shadowed_builtin_ok.py" for p, _ in sdk_lines), sdk_lines
    assert not any(p == "src/application/module_shadowed_builtin_ok.py" for p, _ in sdk_lines), sdk_lines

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
    assert "src/application/alias_builtin_import_module.py:2:" in out
    assert "src/application/alias_builtin_load.py:2:" in out
    assert "src/application/alias_builtin_annassign.py:2:" in out
    assert "src/application/alias_builtin_late_module.py:2:" in out
    assert "shadowed_builtin_ok.py" not in out
    assert "module_shadowed_builtin_ok.py" not in out


def test_r2_05b_module_level_unconditional_rebind_and_contrasts(
    tmp_path: Path,
) -> None:
    """R2-05b: Module-level unconditional rebinding (def / assign) completed before def f
    suppresses false positives inside f, while no-rebind, call-before-rebind, def-before-rebind,
    late post-def import, bare annotation, and one-sided conditional rebind remain flagged with
    exact CLI line numbers.
    """
    # Positive suppression: exact R2-05b counterexample (module-level def rebind before def f)
    _write(
        tmp_path,
        "src/application/mod_rebind_def_ok.py",
        "from importlib import import_module as load\n"
        "def load(name): return name\n"
        "def f(): return load('futu')\n"
        "f()\n",
    )
    # Positive suppression: module-level unconditional assignment rebind before def f
    _write(
        tmp_path,
        "src/application/mod_rebind_assign_ok.py",
        "from importlib import import_module as load\n"
        "def stub(name): return name\n"
        "load = stub\n"
        "def f(): return load('futu')\n"
        "f()\n",
    )
    # Contrast 1: no rebinding -> flagged on line 2
    _write(
        tmp_path,
        "src/application/mod_no_rebind.py",
        "from importlib import import_module as load\n"
        "def f(): return load('futu')\n"
        "f()\n",
    )
    # Contrast 2: call BEFORE overwrite -> flagged on line 2
    _write(
        tmp_path,
        "src/application/mod_call_before_rebind.py",
        "from importlib import import_module as load\n"
        "load('futu')\n"
        "def load(name): return name\n",
    )
    # Contrast 3: def f BEFORE overwrite (definition-point conservative rule) -> flagged on line 2
    _write(
        tmp_path,
        "src/application/mod_def_before_rebind.py",
        "from importlib import import_module as load\n"
        "def f(): return load('futu')\n"
        "def load(name): return name\n",
    )
    # Contrast 4: late post-definition import -> flagged on line 1
    _write(
        tmp_path,
        "src/application/mod_late_import.py",
        "def f(): return load('futu')\n"
        "from importlib import import_module as load\n",
    )
    # Contrast 5: shadow before def f, then late import after def f -> flagged on line 2
    _write(
        tmp_path,
        "src/application/mod_shadow_then_late_import.py",
        "def load(name): return name\n"
        "def f(): return load('futu')\n"
        "from importlib import import_module as load\n",
    )
    # Contrast 6: bare module-level annotation does NOT clear -> flagged on line 3
    _write(
        tmp_path,
        "src/application/mod_bare_ann.py",
        "from importlib import import_module as load\n"
        "load: object\n"
        "def f(): return load('futu')\n",
    )
    # Contrast 7: one-sided conditional rebind does NOT clear -> flagged on line 4
    _write(
        tmp_path,
        "src/application/mod_conditional_rebind.py",
        "from importlib import import_module as load\n"
        "if True:\n"
        "    def load(name): return name\n"
        "def f(): return load('futu')\n",
    )

    sdk_v = core_direct_vendor_sdk_violations(tmp_path)
    sdk_lines = {(str(v.path), v.line_no) for v in sdk_v}
    assert not any(p == "src/application/mod_rebind_def_ok.py" for p, _ in sdk_lines), sdk_lines
    assert not any(p == "src/application/mod_rebind_assign_ok.py" for p, _ in sdk_lines), sdk_lines
    assert ("src/application/mod_no_rebind.py", 2) in sdk_lines, sdk_lines
    assert ("src/application/mod_call_before_rebind.py", 2) in sdk_lines, sdk_lines
    assert ("src/application/mod_def_before_rebind.py", 2) in sdk_lines, sdk_lines
    assert ("src/application/mod_late_import.py", 1) in sdk_lines, sdk_lines
    assert ("src/application/mod_shadow_then_late_import.py", 2) in sdk_lines, sdk_lines
    assert ("src/application/mod_bare_ann.py", 3) in sdk_lines, sdk_lines
    assert ("src/application/mod_conditional_rebind.py", 4) in sdk_lines, sdk_lines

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
    assert "mod_rebind_def_ok.py" not in out
    assert "mod_rebind_assign_ok.py" not in out
    assert "src/application/mod_no_rebind.py:2:" in out
    assert "src/application/mod_call_before_rebind.py:2:" in out
    assert "src/application/mod_def_before_rebind.py:2:" in out
    assert "src/application/mod_late_import.py:1:" in out
    assert "src/application/mod_shadow_then_late_import.py:2:" in out
    assert "src/application/mod_bare_ann.py:3:" in out
    assert "src/application/mod_conditional_rebind.py:4:" in out


def test_r3_05b1_post_import_called_before_later_def_overwrite_both_sdk_and_plugin(
    tmp_path: Path,
) -> None:
    """R3-05b-1: Post-def import followed by a call and THEN a trailing def overwrite must still
    alert on line 1 for both direct vendor SDK dynamic imports and require_plugin admission,
    while legitimate early unconditional def rebinding before def f keeps zero violations.
    """
    _write(
        tmp_path,
        "src/application/r3_05b1_sdk.py",
        "def f(): return load('futu')\n"
        "from importlib import import_module as load\n"
        "f()\n"
        "def load(name): return name\n",
    )
    _write(
        tmp_path,
        "src/application/r3_05b1_plugin.py",
        "def f(): return load('broker-futu')\n"
        "from src.application.plugin_runtime import require_plugin as load\n"
        "f()\n"
        "def load(name): return name\n",
    )
    _write(
        tmp_path,
        "src/application/r3_05b1_early_rebind_sdk_ok.py",
        "from importlib import import_module as load\n"
        "def load(name): return name\n"
        "def f(): return load('futu')\n"
        "f()\n",
    )
    _write(
        tmp_path,
        "src/application/r3_05b1_early_rebind_plugin_ok.py",
        "from src.application.plugin_runtime import require_plugin as load\n"
        "def load(name): return name\n"
        "def f(): return load('broker-futu')\n"
        "f()\n",
    )

    sdk_v = core_direct_vendor_sdk_violations(tmp_path)
    sdk_lines = {(str(v.path), v.line_no) for v in sdk_v}
    assert ("src/application/r3_05b1_sdk.py", 1) in sdk_lines, sdk_lines
    assert not any(p == "src/application/r3_05b1_early_rebind_sdk_ok.py" for p, _ in sdk_lines), sdk_lines

    all_v = check_provider_layer_boundaries(tmp_path, check_stale_whitelists=False)
    all_lines = {(str(v.path), v.line_no) for v in all_v}
    assert ("src/application/r3_05b1_sdk.py", 1) in all_lines, all_lines
    assert ("src/application/r3_05b1_plugin.py", 1) in all_lines, all_lines
    assert not any(p == "src/application/r3_05b1_early_rebind_sdk_ok.py" for p, _ in all_lines), all_lines
    assert not any(p == "src/application/r3_05b1_early_rebind_plugin_ok.py" for p, _ in all_lines), all_lines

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
    assert "src/application/r3_05b1_sdk.py:1:" in out
    assert "src/application/r3_05b1_plugin.py:1:" in out
    assert "r3_05b1_early_rebind_sdk_ok.py" not in out
    assert "r3_05b1_early_rebind_plugin_ok.py" not in out


def test_r3_05b2_try_except_and_zero_iter_loop_preserve_import_both_sdk_and_plugin(
    tmp_path: Path,
) -> None:
    """R3-05b-2: Fallback def in except branch or def inside a possibly-zero-iteration for/while
    loop must NOT clear a potentially active import for either vendor SDK dynamic imports or
    require_plugin admission, reporting exact CLI lines 5 (try/except) and 4 (loop), while
    unconditional def rebind remains zero-violation.
    """
    _write(
        tmp_path,
        "src/application/r3_05b2_try_sdk.py",
        "try:\n"
        "    from importlib import import_module as load\n"
        "except ImportError:\n"
        "    def load(name): return name\n"
        "def f(): return load('futu')\n"
        "f()\n",
    )
    _write(
        tmp_path,
        "src/application/r3_05b2_try_plugin.py",
        "try:\n"
        "    from src.application.plugin_runtime import require_plugin as load\n"
        "except ImportError:\n"
        "    def load(name): return name\n"
        "def f(): return load('broker-futu')\n"
        "f()\n",
    )
    _write(
        tmp_path,
        "src/application/r3_05b2_loop_sdk.py",
        "from importlib import import_module as load\n"
        "for _ in ():\n"
        "    def load(name): return name\n"
        "def f(): return load('futu')\n"
        "f()\n",
    )
    _write(
        tmp_path,
        "src/application/r3_05b2_loop_plugin.py",
        "from src.application.plugin_runtime import require_plugin as load\n"
        "for _ in ():\n"
        "    def load(name): return name\n"
        "def f(): return load('broker-futu')\n"
        "f()\n",
    )
    _write(
        tmp_path,
        "src/application/r3_05b2_while_sdk.py",
        "from importlib import import_module as load\n"
        "while False:\n"
        "    def load(name): return name\n"
        "def f(): return load('futu')\n"
        "f()\n",
    )
    _write(
        tmp_path,
        "src/application/r3_05b2_unconditional_ok.py",
        "from importlib import import_module as load\n"
        "def load(name): return name\n"
        "def f(): return load('futu')\n"
        "f()\n",
    )

    all_v = check_provider_layer_boundaries(tmp_path, check_stale_whitelists=False)
    all_lines = {(str(v.path), v.line_no) for v in all_v}
    assert ("src/application/r3_05b2_try_sdk.py", 5) in all_lines, all_lines
    assert ("src/application/r3_05b2_try_plugin.py", 5) in all_lines, all_lines
    assert ("src/application/r3_05b2_loop_sdk.py", 4) in all_lines, all_lines
    assert ("src/application/r3_05b2_loop_plugin.py", 4) in all_lines, all_lines
    assert ("src/application/r3_05b2_while_sdk.py", 4) in all_lines, all_lines
    assert not any(p == "src/application/r3_05b2_unconditional_ok.py" for p, _ in all_lines), all_lines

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
    assert "src/application/r3_05b2_try_sdk.py:5:" in out
    assert "src/application/r3_05b2_try_plugin.py:5:" in out
    assert "src/application/r3_05b2_loop_sdk.py:4:" in out
    assert "src/application/r3_05b2_loop_plugin.py:4:" in out
    assert "src/application/r3_05b2_while_sdk.py:4:" in out
    assert "r3_05b2_unconditional_ok.py" not in out
