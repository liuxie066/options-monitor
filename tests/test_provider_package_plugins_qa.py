"""Offline QA for built-in provider capabilities (market-opend, broker-futu, broker-longbridge)."""
from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys

import pytest

from src.application import plugin_runtime
from src.interfaces.cli import main as cli_main


ROOT = Path(__file__).resolve().parents[1]
PROVIDERS = {
    "market-opend": ("om-market-opend-plugin", "src.application.plugins.market_opend"),
    "broker-futu": ("om-broker-futu-plugin", "src.application.plugins.broker_futu"),
    "broker-longbridge": ("om-broker-longbridge-plugin", "src.application.plugins.broker_longbridge"),
}


def _run_isolated(code: str, *, extra_paths: list[Path] | None = None) -> subprocess.CompletedProcess[str]:
    guard = (
        "import socket, urllib.request\n"
        "def _deny(*a, **kw):\n"
        "    raise AssertionError('offline provider QA attempted network I/O')\n"
        "socket.socket.connect = _deny\n"
        "socket.create_connection = _deny\n"
        "urllib.request.urlopen = _deny\n"
    )
    prefix = ""
    if extra_paths:
        prefix = (
            "import sys\n"
            + "".join(f"sys.path.insert(0, {str(p)!r})\n" for p in reversed(extra_paths))
        )
    return subprocess.run(
        [sys.executable, "-B", "-c", prefix + guard + code],
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=60,
        env={**os.environ, "OM_SECRET_BACKEND": "env", "PYTHONDONTWRITEBYTECODE": "1"},
    )


@pytest.mark.parametrize("plugin_id", sorted(PROVIDERS))
def test_builtin_provider_is_in_tree_lazy_and_has_no_retired_external_dist(plugin_id: str) -> None:
    retired_dist, module_name = PROVIDERS[plugin_id]
    spec = plugin_runtime.PLUGINS[plugin_id]
    assert spec["delivery"] == "builtin"
    assert spec["module"] == module_name
    assert plugin_runtime.builtin_plugin_available(plugin_id, repo_root=ROOT) is True

    proc = _run_isolated(f"""
import importlib.metadata as m, sys
from src.application import plugin_runtime as pr
assert pr.plugin_installed({plugin_id!r}) is True
assert {module_name!r} not in sys.modules
assert "futu" not in sys.modules and "longbridge" not in sys.modules
try:
    m.distribution({retired_dist!r})
except m.PackageNotFoundError:
    pass
else:
    raise AssertionError("retired external provider distribution still installed")
mod = pr.require_plugin({plugin_id!r})
assert mod.__name__ == {module_name!r}
assert "futu" not in sys.modules and "longbridge" not in sys.modules
""")
    assert proc.returncode == 0, proc.stdout + proc.stderr


def test_public_startup_and_cli_plugins_list_stay_read_only_and_cold() -> None:
    proc = _run_isolated("""
import io, json, sys
from contextlib import redirect_stdout
from src.interfaces.cli.main import main
for argv in (["help"], ["--version", "--json"], ["--schema"]):
    buf = io.StringIO()
    with redirect_stdout(buf):
        assert main(argv) == 0
buf = io.StringIO()
with redirect_stdout(buf):
    assert main(["plugins", "list", "--format", "json"]) == 0
payload = json.loads(buf.getvalue())
assert payload["ok"] is True
assert payload["retired_distributions"] == []
by_id = {row["id"]: row for row in payload["plugins"]}
for pid in ("market-opend", "broker-futu", "broker-longbridge"):
    assert by_id[pid]["delivery"] == "builtin"
    assert by_id[pid]["installed"] is True
    assert by_id[pid]["status"] == "builtin"
for mod in (
    "src.application.plugins.market_opend",
    "src.application.plugins.broker_futu",
    "src.application.plugins.broker_longbridge",
    "futu",
    "longbridge",
):
    assert mod not in sys.modules, f"cold start imported {mod}"
""")
    assert proc.returncode == 0, proc.stdout + proc.stderr


@pytest.mark.parametrize("action", ["install", "uninstall"])
def test_retired_plugin_cli_mutation_subcommands_are_rejected(action: str) -> None:
    with pytest.raises(SystemExit) as exc:
        cli_main.parse_args(["plugins", action, "market-opend"])
    assert exc.value.code == 2


def test_longbridge_missing_sdk_fails_explicitly_without_touching_network(tmp_path: Path) -> None:
    base_site = tmp_path / "no-lb-site"
    base_site.mkdir()
    wt_site = next(Path(p) for p in sys.path if Path(p).name == "site-packages" and Path(p).is_dir())
    for item in wt_site.iterdir():
        if item.name.lower().replace("-", "_").startswith("longbridge"):
            continue
        (base_site / item.name).symlink_to(item, target_is_directory=item.is_dir())

    proc = subprocess.run(
        [
            sys.executable,
            "-I",
            "-B",
            "-c",
            (
                "import sys\n"
                "sys.path[:] = [p for p in sys.path if 'site-packages' not in p]\n"
                f"sys.path.insert(0, {str(ROOT)!r})\n"
                f"sys.path.insert(0, {str(base_site)!r})\n"
                "from src.application.plugin_runtime import validate_longbridge_sdk\n"
                "try:\n"
                "    validate_longbridge_sdk()\n"
                "except ImportError as exc:\n"
                "    assert 'requirements/longbridge.txt' in str(exc), str(exc)\n"
                "else:\n"
                "    raise AssertionError('missing longbridge SDK was accepted')\n"
            ),
        ],
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
