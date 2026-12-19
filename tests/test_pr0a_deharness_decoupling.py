from __future__ import annotations

import ast
import json
import os
import sqlite3
import subprocess
import sys
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace

import pytest

from src.application.agent_tool_contracts import AgentToolError


REPO_ROOT = Path(__file__).resolve().parents[1]

BLOCKED_LEGACY_MODULES = (
    "src.application.bot.host",
    "src.application.bot.runtime",
    "src.application.bot.memory",
    "src.application.bot.model_config",
    "src.infrastructure.openai_chat_completions",
    "src.infrastructure.openai_responses",
)


def _run_isolated_python(code: str, *, blocked: tuple[str, ...] = BLOCKED_LEGACY_MODULES, env: dict[str, str] | None = None) -> dict:
    harness = f"""
import importlib.abc
import json
import sys

BLOCKED = set({list(blocked)!r})

class _Blocker(importlib.abc.MetaPathFinder):
    def find_spec(self, fullname, path, target=None):
        if fullname in BLOCKED or any(fullname.startswith(prefix + ".") for prefix in BLOCKED):
            raise ImportError(f"blocked legacy module: {{fullname}}")
        return None

sys.meta_path.insert(0, _Blocker())

{code}
"""
    proc_env = dict(os.environ)
    proc_env["PYTHONDONTWRITEBYTECODE"] = "1"
    proc_env["PYTHONPATH"] = str(REPO_ROOT)
    if env:
        proc_env.update(env)
    proc = subprocess.run(
        [sys.executable, "-c", harness],
        cwd=str(REPO_ROOT),
        env=proc_env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"isolated subprocess failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    lines = [line for line in proc.stdout.splitlines() if line.strip()]
    return json.loads(lines[-1])


def _imported_modules(path: Path, *, top_level_only: bool = False) -> set[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    nodes = tree.body if top_level_only else list(ast.walk(tree))
    out: set[str] = set()
    for node in nodes:
        if isinstance(node, ast.ImportFrom) and node.module:
            out.add(node.module)
        elif isinstance(node, ast.Import):
            for alias in node.names:
                out.add(alias.name)
    return out


def test_pr0a_static_import_boundaries() -> None:
    for rel in (
        "src/application/inbound_audit_paths.py",
        "src/application/operation_timeline.py",
        "src/application/agent_tools/diagnostics.py",
        "src/application/agent_tools/healthcheck_impl.py",
    ):
        imports = _imported_modules(REPO_ROOT / rel)
        assert not any(mod.startswith("src.application.bot") for mod in imports), (rel, sorted(imports))

    host_schema_imports = _imported_modules(REPO_ROOT / "src/application/bot/host_schema.py")
    assert not any(mod.startswith("src.application.bot") for mod in host_schema_imports)

    for rel in (
        "src/application/bot/config_scope.py",
        "src/application/bot/control/config_loader.py",
        "src/application/bot/host_store.py",
        "src/application/bot/memory.py",
    ):
        imports = _imported_modules(REPO_ROOT / rel)
        assert "src.application.bot.model_config" not in imports, (rel, sorted(imports))

    host_store_imports = _imported_modules(REPO_ROOT / "src/application/bot/host_store.py")
    assert "src.application.bot.memory" not in host_store_imports

    control_diag_top = _imported_modules(REPO_ROOT / "src/application/bot/control/diagnostics.py", top_level_only=True)
    assert "src.infrastructure.openai_chat_completions" not in control_diag_top
    assert "src.infrastructure.openai_responses" not in control_diag_top

    inbound_control_top = _imported_modules(REPO_ROOT / "src/application/bot/control/inbound_control.py", top_level_only=True)
    assert "src.application.bot.control.model_operations" not in inbound_control_top

    model_ops_top = _imported_modules(REPO_ROOT / "src/application/bot/control/model_operations.py", top_level_only=True)
    assert "src.application.bot.control.llm_model_profiles" not in model_ops_top


def test_pr0a_isolated_diagnostics_timeline_healthcheck_and_close_advice_dto(tmp_path: Path) -> None:
    db_path = tmp_path / "inbound_control.sqlite3"
    with closing(sqlite3.connect(db_path)) as conn, conn:
        conn.execute(
            """CREATE TABLE inbound_pending_operations (
                id INTEGER PRIMARY KEY, operation_id TEXT, command_id TEXT,
                channel TEXT, sender_id TEXT, conversation_id TEXT, operation_type TEXT,
                status TEXT, payload_json TEXT, preview_json TEXT, result_json TEXT,
                created_at TEXT)"""
        )
        conn.execute(
            """INSERT INTO inbound_pending_operations VALUES (
                1, 'op_1', 'cmd_1', 'feishu', 'PRIVATE-sender', 'PRIVATE-conv',
                'manual_open', 'applied', '{"arguments":{"account":"lx","symbol":"NVDA"}}',
                '{}', '{"result":{"event_id":"ev_1","record_id":"rec_1"}}',
                '2026-12-17T01:00:00+00:00')"""
        )
        conn.execute(
            """INSERT INTO inbound_pending_operations VALUES (
                2, 'op_other', 'cmd_other', 'feishu', 'other-sender', 'other-conv',
                'manual_open', 'applied', '{}', '{}', '{}',
                '2026-12-17T02:00:00+00:00')"""
        )
        conn.execute(
            """CREATE TABLE inbound_command_audit (
                id INTEGER PRIMARY KEY, command_id TEXT, channel TEXT, sender_id TEXT,
                conversation_id TEXT, message_id TEXT, raw_text TEXT, tool_name TEXT,
                response_json TEXT, created_at TEXT)"""
        )
        conn.execute(
            """INSERT INTO inbound_command_audit VALUES (
                1, 'cmd_1', 'feishu', 'PRIVATE-sender', 'PRIVATE-conv', 'msg_1',
                'PRIVATE-raw', 'inbound.manual_trade',
                '{"data":{"operation_id":"op_1","operation_type":"manual_open","receipt":{"message_id":"out_1","delivery_confirmed":true}}}',
                '2026-12-17T01:00:00+00:00')"""
        )

    result = _run_isolated_python(
        f"""
from pathlib import Path
from src.application.agent_tools import diagnostics
from src.application.inbound_audit_paths import default_audit_db_path

data, warnings, meta = diagnostics._operation_timeline_tool({{
    "audit_db": {str(db_path)!r},
    "authenticated_channel": "feishu",
    "authenticated_sender_id": "PRIVATE-sender",
    "authenticated_conversation_id": "PRIVATE-conv",
    "limit": 5,
}})
bot_control_after_diagnostics = sorted(m for m in sys.modules if m.startswith("src.application.bot.control"))

from src.application.agent_tools import healthcheck_impl, close_advice_read_impl
resolved_audit = healthcheck_impl._audit_db_path({{}}, environ={{"OM_INBOUND_AUDIT_DB": {str(db_path)!r}}})
default_path = default_audit_db_path(repo_root=Path({str(tmp_path)!r}), environ={{}})
dto = close_advice_read_impl.PositionQuery(symbol="NVDA", expiration=close_advice_read_impl.PositionExpirationQuery(within_days=7))
loaded_blocked = [m for m in sys.modules if m in BLOCKED]
print(json.dumps({{
    "timeline_count": data["timeline_count"],
    "operation_ids": [item["identity"]["operation_id"] for item in data["timelines"]],
    "private_leaked": "PRIVATE-" in json.dumps(data, ensure_ascii=False),
    "resolved_audit": str(resolved_audit),
    "default_path": str(default_path),
    "dto_symbol": dto.symbol,
    "dto_within_days": dto.expiration.within_days,
    "bot_control_after_diagnostics": bot_control_after_diagnostics,
    "audit_loaded": "src.application.bot.control.audit" in sys.modules,
    "op_diag_loaded": "src.application.bot.control.operation_diagnostics" in sys.modules,
    "loaded_blocked": sorted(loaded_blocked),
}}, ensure_ascii=False))
"""
    )

    assert result["timeline_count"] == 1
    assert result["operation_ids"] == ["op_1"]
    assert result["private_leaked"] is False
    assert result["resolved_audit"] == str(db_path.resolve())
    assert result["default_path"].endswith("output_shared/state/inbound_control.sqlite3")
    assert result["dto_symbol"] == "NVDA"
    assert result["dto_within_days"] == 7
    assert result["bot_control_after_diagnostics"] == []
    assert result["audit_loaded"] is False
    assert result["op_diag_loaded"] is False
    assert result["loaded_blocked"] == []


def test_pr0a_isolated_read_scope_and_config_generation(tmp_path: Path) -> None:
    from src.application.config_yaml import build_yaml_runtime_config_file

    us_path = tmp_path / "config.us.json"
    hk_path = tmp_path / "config.hk.json"
    for market, out_path in (("us", us_path), ("hk", hk_path)):
        build_yaml_runtime_config_file(
            repo_root=REPO_ROOT,
            market=market,
            config_path=REPO_ROOT / "configs/examples/config.yaml.example",
            output_config_path=out_path,
        )
    bot_cfg_path = tmp_path / "config.bot.json"
    bot_cfg_path.write_text(
        json.dumps(
            {
                "bot": {"enabled": True, "read_markets": ["us", "hk"]},
                "channels": {"feishu": {"enabled": True, "receive_enabled": False}},
                "_generated": {"generated_at": "2026-12-17T00:00:00+00:00"},
            }
        ),
        encoding="utf-8",
    )

    result = _run_isolated_python(
        f"""
import json
from pathlib import Path
from types import SimpleNamespace
from src.application.agent_tool_contracts import AgentToolError
from src.application.bot.config_scope import resolve_replay_authorization
from src.application.bot.control.config_loader import load_bot_read_scope, require_inbound_channel

bot_path = Path({str(bot_cfg_path)!r})
markets, gen1 = load_bot_read_scope(config_path=bot_path, primary_market="us")

req = SimpleNamespace(
    channel="feishu",
    sender_id="ou_1",
    conversation_id="conv_1",
    message_id="msg_1",
    config_key="us",
    config_path=None,
    bot_config_path=str(bot_path),
    reply_context={{"reply_sender_identity": "ou_1"}},
)
auth = resolve_replay_authorization(req)

channel_error = None
try:
    require_inbound_channel("feishu", bot_config_path=str(bot_path))
except AgentToolError as exc:
    channel_error = exc.code

bot_path.write_text(
    json.dumps({{
        "bot": {{"enabled": True, "read_markets": ["us"]}},
        "channels": {{"feishu": {{"enabled": True, "receive_enabled": False}}}},
        "_generated": {{"generated_at": "2026-12-17T00:01:00+00:00"}},
    }}),
    encoding="utf-8",
)
markets2, gen2 = load_bot_read_scope(config_path=bot_path, primary_market="us")

print(json.dumps({{
    "markets": sorted(markets),
    "markets2": sorted(markets2),
    "generation_changed": gen1 != gen2,
    "scope_present": bool(auth.get("scope")),
    "channel_error": channel_error,
    "loaded_blocked": sorted(m for m in sys.modules if m in BLOCKED),
}}))
""",
        env={"OM_RUNTIME_ROOT": str(tmp_path)},
    )

    assert result["markets"] == ["hk", "us"]
    assert result["markets2"] == ["us"]
    assert result["generation_changed"] is True
    assert result["scope_present"] is True
    assert result["channel_error"] in {"CHANNEL_PLUGIN_NOT_INSTALLED", "CHANNEL_RECEIVE_DISABLED"}
    assert result["loaded_blocked"] == []


def test_pr0a_isolated_runtime_status_and_bot_control_diagnostics(tmp_path: Path) -> None:
    bot_cfg = tmp_path / "config.bot.json"
    bot_cfg.write_text(
        json.dumps(
            {
                "bot": {
                    "enabled": True,
                    "context_window_messages": 6,
                    "default_market_scope": "us",
                    "llm": {
                        "provider": "deepseek",
                        "base_url": "https://api.deepseek.com",
                        "model": "deepseek-chat",
                        "api_key_env": "DEEPSEEK_API_KEY",
                        "context_window_tokens": 24000,
                        "max_output_tokens": 2048,
                    },
                }
            }
        ),
        encoding="utf-8",
    )

    result = _run_isolated_python(
        f"""
from pathlib import Path
from src.application.agent_tools.runtime_status_impl import _bot_runtime_summary
from src.application.bot.control.diagnostics import check_bot_control_status

det_only = _bot_runtime_summary(
    base=Path({str(tmp_path)!r}),
    runtime_root=Path({str(tmp_path)!r}),
    payload={{"bot_config_path": {str(bot_cfg)!r}}},
    mask_path=str,
    include_legacy_llm_diagnostics=False,
)
with_blocked_openai = _bot_runtime_summary(
    base=Path({str(tmp_path)!r}),
    runtime_root=Path({str(tmp_path)!r}),
    payload={{"bot_config_path": {str(bot_cfg)!r}}},
    mask_path=str,
    include_legacy_llm_diagnostics=True,
)
control_diag = check_bot_control_status(
    repo_root=Path({str(tmp_path)!r}),
    config_path=Path({str(bot_cfg)!r}),
    include_local_env_file=False,
)
print(json.dumps({{
    "det_available": det_only["available"],
    "det_enabled": det_only["config"]["enabled"],
    "det_endpoint": det_only["llm"]["endpoint_url"],
    "blocked_available": with_blocked_openai["available"],
    "blocked_endpoint": with_blocked_openai["llm"]["endpoint_url"],
    "control_ok": control_diag["summary"]["ok"],
    "control_status": control_diag["summary"]["status"],
    "loaded_blocked": sorted(m for m in sys.modules if m in BLOCKED),
}}))
"""
    )

    assert result["det_available"] is True
    assert result["det_enabled"] is True
    assert result["det_endpoint"] is None
    assert result["blocked_available"] is True
    assert result["blocked_endpoint"] is None
    assert result["control_ok"] is True
    assert result["control_status"] == "ready"
    assert result["loaded_blocked"] == []


def test_pr0a_isolated_end_to_end_healthcheck_and_runtime_status_tools(tmp_path: Path) -> None:
    from src.application.config_yaml import build_yaml_runtime_config_file

    us_cfg = tmp_path / "config.us.json"
    build_yaml_runtime_config_file(
        repo_root=REPO_ROOT,
        market="us",
        config_path=REPO_ROOT / "configs/examples/config.yaml.example",
        output_config_path=us_cfg,
    )
    bot_cfg = tmp_path / "resolved" / "config.bot.json"
    bot_cfg.parent.mkdir(parents=True, exist_ok=True)
    bot_cfg.write_text(json.dumps({"bot": {"enabled": False}}), encoding="utf-8")

    result = _run_isolated_python(
        f"""
from pathlib import Path
from src.application.agent_tools import diagnostics

hc_data, hc_warnings, _hc_meta = diagnostics._healthcheck_tool({{
    "config_path": {str(us_cfg)!r},
    "probe_futu": False,
}})
rs_data, rs_warnings, _rs_meta = diagnostics._runtime_status_tool({{
    "config_path": {str(us_cfg)!r},
    "bot_config_path": {str(bot_cfg)!r},
}})
print(json.dumps({{
    "hc_has_checks": isinstance(hc_data.get("checks"), list) and len(hc_data["checks"]) > 0,
    "rs_bot_available": rs_data.get("bot_runtime", {{}}).get("available"),
    "rs_bot_enabled": rs_data.get("bot_runtime", {{}}).get("config", {{}}).get("enabled"),
    "rs_llm_endpoint": rs_data.get("bot_runtime", {{}}).get("llm", {{}}).get("endpoint_url"),
    "loaded_blocked": sorted(m for m in sys.modules if m in BLOCKED),
}}))
""",
        env={"OM_RUNTIME_ROOT": str(tmp_path)},
    )

    assert result["hc_has_checks"] is True
    assert result["rs_bot_available"] is True
    assert result["rs_bot_enabled"] is False
    assert result["rs_llm_endpoint"] is None
    assert result["loaded_blocked"] == []


def test_pr0a_check_bot_llm_loads_only_requested_legacy_provider_module(tmp_path: Path) -> None:
    bot_cfg = tmp_path / "config.bot.json"
    bot_cfg.write_text(
        json.dumps(
            {
                "bot": {
                    "enabled": True,
                    "llm": {
                        "provider": "deepseek",
                        "base_url": "https://api.deepseek.com",
                        "model": "deepseek-chat",
                        "api_key_env": "DEEPSEEK_API_KEY",
                        "context_window_tokens": 24000,
                        "max_output_tokens": 2048,
                    },
                }
            }
        ),
        encoding="utf-8",
    )

    result = _run_isolated_python(
        f"""
from pathlib import Path
from src.application.bot.control.diagnostics import check_bot_llm

out = check_bot_llm(
    repo_root=Path({str(tmp_path)!r}),
    config_path=Path({str(bot_cfg)!r}),
    include_local_env_file=False,
)
print(json.dumps({{
    "endpoint_url": out["llm"]["endpoint_url"],
    "chat_completions_loaded": "src.infrastructure.openai_chat_completions" in sys.modules,
    "responses_loaded": "src.infrastructure.openai_responses" in sys.modules,
}}))
""",
        blocked=("src.infrastructure.openai_responses",),
    )

    assert result["endpoint_url"] == "https://api.deepseek.com/chat/completions"
    assert result["chat_completions_loaded"] is True
    assert result["responses_loaded"] is False


def test_pr0a_isolated_host_store_fresh_upgrade_and_outbox_only(tmp_path: Path) -> None:
    fresh_db = tmp_path / "fresh.sqlite3"
    legacy_db = tmp_path / "legacy.sqlite3"
    outbox_db = tmp_path / "outbox.sqlite3"

    # Prepare legacy schema missing newer columns and containing a legacy in-flight Feishu reply + terminal reply.
    with closing(sqlite3.connect(legacy_db)) as conn, conn:
        conn.executescript(
            """
            CREATE TABLE bot_sessions (
                session_key TEXT PRIMARY KEY,
                messages_json TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );
            CREATE TABLE bot_runs (
                run_id TEXT PRIMARY KEY,
                request_id TEXT NOT NULL,
                contract_id TEXT NOT NULL,
                session_key TEXT,
                status TEXT NOT NULL,
                cancel_requested INTEGER NOT NULL DEFAULT 0,
                events_json TEXT NOT NULL,
                started_at TEXT NOT NULL,
                finished_at TEXT,
                response_json TEXT
            );
            CREATE TABLE bot_reply_outbox (
                delivery_key TEXT PRIMARY KEY,
                channel TEXT NOT NULL,
                session_key TEXT,
                run_id TEXT,
                payload_json TEXT NOT NULL,
                status TEXT NOT NULL,
                attempt_count INTEGER NOT NULL DEFAULT 0,
                next_attempt_at TEXT NOT NULL,
                last_error TEXT,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                delivered_at TEXT
            );
            INSERT INTO bot_reply_outbox VALUES (
                'feishu:legacy-inflight', 'feishu', 'sess1', 'run1',
                '{"text":"pending"}', 'retryable_failed', 1,
                '2026-12-17T00:00:00+00:00', 'timeout',
                '2026-12-17T00:00:00+00:00', '2026-12-17T00:00:00+00:00', NULL
            );
            INSERT INTO bot_reply_outbox VALUES (
                'feishu:legacy-delivered', 'feishu', 'sess1', 'run2',
                '{"text":"secret-body"}', 'delivered', 1,
                '2026-12-17T00:00:00+00:00', 'old_err',
                '2026-12-17T00:00:00+00:00', '2026-12-17T00:00:00+00:00', '2026-12-17T00:01:00+00:00'
            );
            """
        )

    result = _run_isolated_python(
        f"""
import sqlite3
from contextlib import closing
from pathlib import Path
from src.application.bot.host_store import BotHostStore

# 1. Fresh DB
fresh = BotHostStore(Path({str(fresh_db)!r}))
fresh._ensure_schema()
with closing(sqlite3.connect(fresh.path)) as conn:
    fresh_tables = sorted(r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'"))

# 2. Legacy DB upgrade
legacy = BotHostStore(Path({str(legacy_db)!r}))
legacy._ensure_schema()
with closing(sqlite3.connect(legacy.path)) as conn:
    legacy_tables = sorted(r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'"))
    inflight_row = conn.execute(
        "SELECT status, last_error FROM bot_reply_outbox WHERE delivery_key='feishu:legacy-inflight'"
    ).fetchone()
    delivered_row = conn.execute(
        "SELECT payload_json, last_error FROM bot_reply_outbox WHERE delivery_key='feishu:legacy-delivered'"
    ).fetchone()
    run_cols = sorted(r[1] for r in conn.execute("PRAGMA table_info(bot_runs)"))
    reply_cols = sorted(r[1] for r in conn.execute("PRAGMA table_info(bot_reply_outbox)"))

# 3. Outbox-only path
outbox = BotHostStore(Path({str(outbox_db)!r}))
row = outbox.enqueue_reply(
    delivery_key="feishu:cmd_outbox_1",
    channel="feishu",
    payload={{"message_id": "m1", "text": "hello deterministic"}},
)
claimed = outbox.claim_reply(channel="feishu")
delivered_ok = outbox.mark_reply_delivered(
    delivery_key="feishu:cmd_outbox_1",
    attempt_count=claimed["attempt_count"],
    receipt={{"message_id": "om_out_1"}},
)
with closing(sqlite3.connect(outbox.path)) as conn:
    outbox_row = conn.execute(
        "SELECT status, payload_json FROM bot_reply_outbox WHERE delivery_key='feishu:cmd_outbox_1'"
    ).fetchone()

print(json.dumps({{
    "fresh_tables": fresh_tables,
    "legacy_tables": legacy_tables,
    "inflight_status": inflight_row[0],
    "inflight_error": inflight_row[1],
    "delivered_payload": delivered_row[0],
    "delivered_error": delivered_row[1],
    "run_cols_has_admission": "admission_state" in run_cols and "progress_json" in run_cols,
    "reply_cols_has_upgrade": {{"receipt_json", "authorization_json", "replay_until"}} <= set(reply_cols),
    "outbox_enqueued_key": row["delivery_key"],
    "outbox_claimed_key": claimed["delivery_key"] if claimed else None,
    "outbox_delivered_ok": delivered_ok,
    "outbox_delivered_status": outbox_row[0] if outbox_row else None,
    "outbox_delivered_scrubbed": outbox_row[1] == "{{}}" if outbox_row else False,
    "loaded_blocked": sorted(m for m in sys.modules if m in BLOCKED),
}}))
"""
    )

    assert "bot_reply_outbox" in result["fresh_tables"]
    assert "bot_memory" not in result["fresh_tables"]
    assert "bot_memory_jobs" not in result["fresh_tables"]
    assert "bot_memory" not in result["legacy_tables"]
    assert result["inflight_status"] == "delivery_unknown"
    assert result["inflight_error"] == "delivery_outcome_unknown"
    assert result["delivered_payload"] == "{}"
    assert result["delivered_error"] is None
    assert result["run_cols_has_admission"] is True
    assert result["reply_cols_has_upgrade"] is True
    assert result["outbox_enqueued_key"] == "feishu:cmd_outbox_1"
    assert result["outbox_claimed_key"] == "feishu:cmd_outbox_1"
    assert result["outbox_delivered_ok"] is True
    assert result["outbox_delivered_status"] == "delivered"
    assert result["outbox_delivered_scrubbed"] is True
    assert result["loaded_blocked"] == []


def test_pr0a_setup_check_splits_diagnostics_but_preserves_bot_ready_formula(monkeypatch, tmp_path: Path, capsys) -> None:
    from src.application.setup.check import run_setup_check
    import src.interfaces.cli.main as cli
    from src.interfaces.cli.home import render_setup_check

    root = tmp_path / "repo"
    (root / "src").mkdir(parents=True)
    (root / "om").write_text("#!/usr/bin/env bash\n", encoding="utf-8")
    (root / "VERSION").write_text("4.6.102\n", encoding="utf-8")
    runtime = tmp_path / "runtime"
    (runtime / "resolved").mkdir(parents=True)
    (runtime / "output_shared" / "state").mkdir(parents=True)
    bot_cfg = runtime / "resolved" / "config.bot.json"
    bot_cfg.write_text(json.dumps({"bot": {"enabled": True}}), encoding="utf-8")

    monkeypatch.delenv("OM_ENV_FILE", raising=False)
    monkeypatch.setenv("OM_RUNTIME_ROOT", str(runtime))
    monkeypatch.setenv("OM_INBOUND_AUDIT_DB", str(runtime / "output_shared" / "state" / "inbound_control.sqlite3"))
    monkeypatch.setattr("src.application.setup.check.shutil.which", lambda _name: None)

    missing_model = run_setup_check(repo_root=root, markets=["us"], include_local_env_file=False)
    checks = {item["name"]: item for item in missing_model["checks"]}
    diag = missing_model["bot_diagnostics"]

    assert diag["deterministic_config"]["ok"] is True
    assert diag["deterministic_config"]["enabled"] is True
    assert diag["storage"]["ok"] is True
    assert "installed" in diag["channels"] and "receive_enabled" in diag["channels"]
    assert diag["model"]["ok"] is False
    assert diag["model"]["error"] == "model_context_missing"
    assert checks["bot.model_context"]["status"] == "error"
    assert checks["bot.session_path"]["status"] == "ok"
    assert missing_model["summary"]["bot_ready"] is False
    assert missing_model["summary"]["ok"] is False
    assert missing_model["summary"]["error_count"] >= 1
    assert "可选 Bot：未就绪或未配置" in render_setup_check(missing_model)

    monkeypatch.setattr(cli, "repo_base", lambda: root)
    exit_code = cli.main(["setup", "check", "--market", "us", "--no-local-env-file", "--format", "text"])
    rendered_cli = capsys.readouterr().out
    assert exit_code == 2
    assert "可选 Bot：未就绪或未配置" in rendered_cli

    # Now add a valid model context -> bot_ready becomes True and home view reflects it.
    bot_cfg.write_text(
        json.dumps(
            {
                "bot": {
                    "enabled": True,
                    "llm": {
                        "provider": "ollama",
                        "base_url": "http://127.0.0.1:11434/v1",
                        "model": "local-test",
                        "context_window_tokens": 24000,
                        "max_output_tokens": 2048,
                    },
                }
            }
        ),
        encoding="utf-8",
    )
    ready = run_setup_check(repo_root=root, markets=["us"], include_local_env_file=False)
    assert ready["bot_diagnostics"]["deterministic_config"]["ok"] is True
    assert ready["bot_diagnostics"]["storage"]["ok"] is True
    assert ready["bot_diagnostics"]["model"]["ok"] is True
    assert ready["summary"]["bot_ready"] is True
    assert "可选 Bot：就绪" in render_setup_check(ready)

    # Disabled bot keeps bot_ready False and info-level skipped checks.
    bot_cfg.write_text(json.dumps({"bot": {"enabled": False}}), encoding="utf-8")
    disabled = run_setup_check(repo_root=root, markets=["us"], include_local_env_file=False)
    disabled_checks = {item["name"]: item for item in disabled["checks"]}
    assert disabled["bot_diagnostics"]["deterministic_config"]["disabled"] is True
    assert disabled["bot_diagnostics"]["model"]["skipped"] is True
    assert disabled["bot_diagnostics"]["storage"]["skipped"] is True
    assert disabled["bot_diagnostics"]["channels"]["skipped"] is True
    assert disabled_checks["bot.model_context"]["status"] == "info"
    assert disabled_checks["bot.session_path"]["status"] == "info"
    assert disabled["summary"]["bot_ready"] is False
    assert "可选 Bot：未就绪或未配置" in render_setup_check(disabled)


def test_pr0a_model_operations_isolated_and_preserves_original_semantics(monkeypatch, tmp_path: Path) -> None:
    # 1a. Deterministic command handling does not load model_operations.
    isolation = _run_isolated_python(
        f"""
from pathlib import Path
from src.application.bot.control.command_parser import parse_bot_control_command
from src.application.bot.control.contracts import BotInboundRequest
from src.application.bot.control.inbound_control import execute_explicit_control
from src.application.bot.control.operation_store import InboundOperationStore

help_cmd = parse_bot_control_command("/help")
req = BotInboundRequest(channel="local", sender_id="op", conversation_id="conv", text="/help")
res = execute_explicit_control(
    help_cmd,
    request=req,
    command_id="in_help_1",
    operation_store=InboundOperationStore(Path({str(tmp_path / "ops.sqlite3")!r})),
)
print(json.dumps({{
    "help_ok": res.ok,
    "model_ops_loaded": "src.application.bot.control.model_operations" in sys.modules,
    "loaded_blocked": sorted(m for m in sys.modules if m in BLOCKED),
}}))
"""
    )
    assert isolation["help_ok"] is True
    assert isolation["model_ops_loaded"] is False
    assert isolation["loaded_blocked"] == []

    # 1b. Importing model_operations itself does not eagerly load llm_model_profiles or config_authoring_transaction.
    model_ops_import = _run_isolated_python(
        """
import src.application.bot.control.model_operations  # noqa: F401
print(json.dumps({
    "llm_profiles_loaded": "src.application.bot.control.llm_model_profiles" in sys.modules,
    "authoring_tx_loaded": "src.application.config_authoring_transaction" in sys.modules,
    "loaded_blocked": sorted(m for m in sys.modules if m in BLOCKED),
}))
"""
    )
    assert model_ops_import["llm_profiles_loaded"] is False
    assert model_ops_import["authoring_tx_loaded"] is False
    assert model_ops_import["loaded_blocked"] == []

    # 2. Existing /model parse and preview/cancel/list semantics remain unchanged.
    from src.application.bot.control.command_parser import parse_bot_control_command
    from src.application.bot.control.contracts import BotInboundRequest
    from src.application.bot.control.model_operations import ModelOperationDeps, handle_model_operation
    from src.application.bot.control.operation_store import InboundOperationStore

    assert parse_bot_control_command("/model").intent_name == "model_list"
    assert parse_bot_control_command("/model list").arguments == {"view": "list"}
    assert parse_bot_control_command("/model current").arguments == {"view": "current"}
    assert parse_bot_control_command("/model use fast-model").intent_name == "model_use"
    assert parse_bot_control_command("/model use fast-model").arguments == {"model_profile": "fast-model"}
    assert parse_bot_control_command("/confirm model").intent_name == "model_confirm"
    assert parse_bot_control_command("/cancel model").intent_name == "model_cancel"
    with pytest.raises(AgentToolError):
        parse_bot_control_command("/model use")

    cfg_yaml = tmp_path / "config.yaml"
    cfg_yaml.write_text("bot:\n  enabled: true\n", encoding="utf-8")
    bot_json = tmp_path / "config.bot.json"
    bot_json.write_text(json.dumps({"bot": {"enabled": True}}), encoding="utf-8")
    fake_profile = SimpleNamespace(
        name="fast-model",
        public_payload=lambda active=True: {
            "name": "fast-model",
            "active": active,
            "provider": "openai",
            "model": "gpt-test",
        },
    )
    deps = ModelOperationDeps(
        configured_model_profiles_payload=lambda **kw: {
            "summary": {"active_model": "base-model"},
            "models": [{"name": "base-model", "active": True, "provider": "openai", "model": "gpt-base", "api_key_configured": True}],
        },
        current_model_payload=lambda **kw: {"summary": {"active_model": kw["config_doc"].get("active", "base-model")}},
        switch_active_model_profile=lambda doc, name: ({**doc, "active": name}, fake_profile),
        config_source_sha256=lambda _p: "sha256-fixture",
        publish_yaml_config_generation=lambda **kw: {"write_applied": True, "backup_path": None, "audit_id": "a1", "source_revision": {}, "bot": {}, "markets": {}},
        default_yaml_bot_config_path=lambda **kw: bot_json,
        default_yaml_config_path=lambda **kw: cfg_yaml,
        load_yaml_config_file=lambda _p: {"active": "base-model", "markets": {"us": {}}},
        resolve_yaml_config_path=lambda _p, **kw: cfg_yaml,
    )
    store = InboundOperationStore(tmp_path / "model_ops.sqlite3")
    req = BotInboundRequest(
        channel="local",
        sender_id="op",
        conversation_id="conv",
        text="/model",
        bot_config_path=str(bot_json),
    )

    monkeypatch.setenv("OM_INBOUND_OPERATIONS_ENABLED", "1")
    monkeypatch.setenv("OM_INBOUND_MODEL_WRITE_ENABLED", "1")
    monkeypatch.setenv("OM_INBOUND_ADMIN_OPEN_IDS", "local:op")
    monkeypatch.setenv("OM_INBOUND_OPERATION_HMAC_KEY", "test-hmac-key-pr0a")

    listed = handle_model_operation(parse_bot_control_command("/model"), req, command_id="in_m1", store=store, deps=deps)
    assert listed["ok"] is True
    assert listed["data"]["status"] == "listed"
    assert "当前模型：base-model" in listed["data"]["response_text"]

    preview = handle_model_operation(parse_bot_control_command("/model use fast-model"), req, command_id="in_m2", store=store, deps=deps)
    assert preview["ok"] is True
    assert preview["data"]["status"] == "previewed"
    op_id = preview["data"]["operation_id"]

    cancelled = handle_model_operation(parse_bot_control_command(f"/cancel model {op_id}"), req, command_id="in_m3", store=store, deps=deps)
    assert cancelled["ok"] is True
    assert cancelled["data"]["status"] == "cancelled"

    preview2 = handle_model_operation(parse_bot_control_command("/model use fast-model"), req, command_id="in_m4", store=store, deps=deps)
    assert preview2["ok"] is True
    op_id2 = preview2["data"]["operation_id"]
    applied = handle_model_operation(parse_bot_control_command(f"/confirm model {op_id2}"), req, command_id="in_m5", store=store, deps=deps)
    assert applied["ok"] is True
    assert applied["data"]["status"] == "applied"
    assert applied["data"]["result"]["active_model"] == "fast-model"


def test_pr0a_legacy_bot_memory_initializes_lazily_without_model_config(tmp_path: Path) -> None:
    db_path = tmp_path / "memory_lazy.sqlite3"
    bot_cfg = tmp_path / "config.bot.json"
    bot_cfg.write_text(json.dumps({"bot": {"enabled": True, "read_markets": ["us"]}}), encoding="utf-8")

    result = _run_isolated_python(
        f"""
import sqlite3
from contextlib import closing
from pathlib import Path
from src.application.bot.contracts import ExecutionContract
from src.application.bot.control.config_loader import load_bot_read_scope
from src.application.bot.host_store import BotHostStore
from src.application.bot.memory import BotMemoryStore, scope_from_contract

host = BotHostStore(Path({str(db_path)!r}))
host._ensure_schema()
with closing(sqlite3.connect(host.path)) as conn:
    before_tables = sorted(r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'"))

memory = BotMemoryStore(host)
with closing(sqlite3.connect(host.path)) as conn:
    after_tables = sorted(r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'"))

markets, gen = load_bot_read_scope(config_path=Path({str(bot_cfg)!r}), primary_market="us")
contract = ExecutionContract(
    "c1", "q1", "om_chat", "channel",
    {{
        "authenticated_channel": "feishu",
        "authenticated_sender_id": "ou_1",
        "authenticated_conversation_id": "conv_1",
        "config_key": "us",
        "bot_config_path": {str(bot_cfg)!r},
        "read_markets": sorted(markets),
        "read_generation": gen,
    }},
    {{}}, {{}},
)
scope = scope_from_contract(contract)
recalled = memory.recall(scope)
print(json.dumps({{
    "before_has_memory": "bot_memory" in before_tables,
    "after_has_memory": "bot_memory" in after_tables and "bot_memory_jobs" in after_tables,
    "recalled_items": recalled["items"],
    "model_config_loaded": "src.application.bot.model_config" in sys.modules,
}}))
""",
        blocked=("src.application.bot.model_config", "src.application.bot.host", "src.application.bot.runtime"),
    )

    assert result["before_has_memory"] is False
    assert result["after_has_memory"] is True
    assert result["recalled_items"] == []
    assert result["model_config_loaded"] is False


def test_pr0a_model_settings_import_stays_lightweight_and_read_scope_error_compat(tmp_path: Path) -> None:
    bot_cfg = tmp_path / "config.bot.json"
    bot_cfg.write_text(json.dumps({"bot": {"enabled": True, "read_markets": ["us", "us"]}}), encoding="utf-8")
    valid_cfg = tmp_path / "config.bot.valid.json"
    valid_cfg.write_text(json.dumps({"bot": {"enabled": True, "read_markets": ["us", "hk"]}}), encoding="utf-8")
    missing_cfg = tmp_path / "missing.bot.json"

    result = _run_isolated_python(
        f"""
from pathlib import Path
from src.application.bot.model_config import ModelSettings

settings = ModelSettings.from_config({{
    "provider": "deepseek",
    "model": "test-model",
    "context_window_tokens": 64000,
    "max_output_tokens": 2048,
}})
after_model_settings = {{
    "config_validator": "src.application.config_validator" in sys.modules,
    "config_yaml": "src.application.config_yaml" in sys.modules,
    "pandas": "pandas" in sys.modules,
    "config_loader": "src.application.bot.control.config_loader" in sys.modules,
}}

from src.application.agent_tool_contracts import AgentToolError
from src.application.bot.model_config import load_bot_read_scope as compat_load_bot_read_scope
from src.application.bot.control.config_loader import load_bot_read_scope as canonical_load_bot_read_scope

compat_dup = None
try:
    compat_load_bot_read_scope(config_path=Path({str(bot_cfg)!r}), primary_market="us")
except AgentToolError as exc:
    compat_dup = {{"code": exc.code, "error": exc.details.get("error"), "hint": exc.hint}}

canonical_dup = None
try:
    canonical_load_bot_read_scope(config_path=Path({str(bot_cfg)!r}), primary_market="us")
except AgentToolError as exc:
    canonical_dup = {{"code": exc.code, "error": exc.details.get("error"), "hint": exc.hint}}

missing_err = None
try:
    compat_load_bot_read_scope(config_path=Path({str(missing_cfg)!r}), primary_market="us")
except AgentToolError as exc:
    missing_err = {{"code": exc.code, "error": exc.details.get("error")}}

markets, gen = compat_load_bot_read_scope(config_path=Path({str(valid_cfg)!r}), primary_market="us")
print(json.dumps({{
    "max_output_tokens": settings.process_payload()["max_output_tokens"],
    "after_model_settings": after_model_settings,
    "compat_dup": compat_dup,
    "canonical_dup": canonical_dup,
    "missing_err": missing_err,
    "valid_markets": sorted(markets),
    "has_gen": bool(gen),
}}))
""",
        blocked=(),
    )

    assert result["max_output_tokens"] == 2048
    assert result["after_model_settings"] == {
        "config_validator": False,
        "config_yaml": False,
        "pandas": False,
        "config_loader": False,
    }
    assert result["compat_dup"] == {"code": "CONFIG_ERROR", "error": "invalid_bot_config", "hint": None}
    assert result["canonical_dup"] == {"code": "CONFIG_ERROR", "error": "invalid_bot_config", "hint": None}
    assert result["missing_err"] == {"code": "CONFIG_ERROR", "error": "bot_config_not_found"}
    assert result["valid_markets"] == ["hk", "us"]
    assert result["has_gen"] is True


@pytest.mark.parametrize(
    "provider,base_url,model,api_key_env,expected_module,expected_endpoint",
    [
        (
            "deepseek",
            "https://api.deepseek.com",
            "deepseek-chat",
            "DEEPSEEK_API_KEY",
            "src.infrastructure.openai_chat_completions",
            "https://api.deepseek.com/chat/completions",
        ),
        (
            "openai",
            "https://api.openai.com/v1",
            "gpt-5-mini",
            "OPENAI_API_KEY",
            "src.infrastructure.openai_responses",
            "https://api.openai.com/v1/responses",
        ),
    ],
)
def test_pr0a_public_runtime_status_makes_zero_legacy_provider_import_attempts(
    tmp_path: Path,
    provider: str,
    base_url: str,
    model: str,
    api_key_env: str,
    expected_module: str,
    expected_endpoint: str,
) -> None:
    from src.application.config_yaml import build_yaml_runtime_config_file

    us_cfg = tmp_path / "config.us.json"
    build_yaml_runtime_config_file(
        repo_root=REPO_ROOT,
        market="us",
        config_path=REPO_ROOT / "configs/examples/config.yaml.example",
        output_config_path=us_cfg,
    )
    bot_cfg = tmp_path / "resolved" / "config.bot.json"
    bot_cfg.parent.mkdir(parents=True, exist_ok=True)
    bot_cfg.write_text(
        json.dumps(
            {
                "bot": {
                    "enabled": True,
                    "context_window_messages": 6,
                    "default_market_scope": "us",
                    "llm": {
                        "provider": provider,
                        "base_url": base_url,
                        "model": model,
                        "api_key_env": api_key_env,
                        "context_window_tokens": 24000,
                        "max_output_tokens": 2048,
                    },
                }
            }
        ),
        encoding="utf-8",
    )

    result = _run_isolated_python(
        f"""
import importlib.abc
from src.application.agent_tools import diagnostics

WATCHED = {{
    "src.infrastructure.openai_chat_completions",
    "src.infrastructure.openai_responses",
}}
attempts = []

class _ImportAttemptRecorder(importlib.abc.MetaPathFinder):
    def find_spec(self, fullname, path, target=None):
        if fullname in WATCHED or any(fullname.startswith(prefix + ".") for prefix in WATCHED):
            attempts.append(fullname)
        return None

sys.meta_path.insert(0, _ImportAttemptRecorder())

public_data, _public_warnings, _public_meta = diagnostics._runtime_status_tool({{
    "config_path": {str(us_cfg)!r},
    "bot_config_path": {str(bot_cfg)!r},
}})
public_attempts = list(attempts)
public_loaded = sorted(m for m in WATCHED if m in sys.modules)

private_data, _private_warnings, _private_meta = diagnostics._private_runtime_status_tool({{
    "config_path": {str(us_cfg)!r},
    "bot_config_path": {str(bot_cfg)!r},
}})
private_attempts = list(attempts)
private_loaded = sorted(m for m in WATCHED if m in sys.modules)

print(json.dumps({{
    "public_available": public_data.get("bot_runtime", {{}}).get("available"),
    "public_enabled": public_data.get("bot_runtime", {{}}).get("config", {{}}).get("enabled"),
    "public_provider": public_data.get("bot_runtime", {{}}).get("llm", {{}}).get("provider"),
    "public_has_endpoint": "endpoint_url" in public_data.get("bot_runtime", {{}}).get("llm", {{}}),
    "public_attempts": public_attempts,
    "public_loaded": public_loaded,
    "private_endpoint": private_data.get("bot_runtime", {{}}).get("llm", {{}}).get("endpoint_url"),
    "private_attempts": private_attempts,
    "private_loaded": private_loaded,
}}))
""",
        blocked=(),
        env={"OM_RUNTIME_ROOT": str(tmp_path)},
    )

    assert result["public_available"] is True
    assert result["public_enabled"] is True
    assert result["public_provider"] == provider
    assert result["public_has_endpoint"] is False
    assert result["public_attempts"] == []
    assert result["public_loaded"] == []
    assert result["private_endpoint"] == expected_endpoint
    assert result["private_loaded"] == [expected_module]
    assert expected_module in result["private_attempts"]


@pytest.mark.parametrize(
    "case,content,expected_enabled,expected_disabled,expected_ok,expected_error,expected_bot_ready",
    [
        ("empty_object", "{}", False, True, False, None, False),
        ("empty_bot_section", '{"bot": {}}', False, True, False, None, False),
        ("missing_file", None, False, False, False, "bot_config_not_found", False),
        ("explicit_disabled", '{"bot": {"enabled": false}}', False, True, False, None, False),
        ("explicit_enabled_missing_model", '{"bot": {"enabled": true}}', True, False, True, None, False),
    ],
)
def test_pr0a_setup_check_bot_diagnostics_matches_bot_settings_enabled(
    monkeypatch,
    tmp_path: Path,
    case: str,
    content: str | None,
    expected_enabled: bool,
    expected_disabled: bool,
    expected_ok: bool,
    expected_error: str | None,
    expected_bot_ready: bool,
) -> None:
    from src.application.bot.control.diagnostics import check_bot_control_status
    from src.application.setup.check import run_setup_check

    root = tmp_path / "repo"
    (root / "src").mkdir(parents=True)
    (root / "om").write_text("#!/usr/bin/env bash\n", encoding="utf-8")
    (root / "VERSION").write_text("4.6.102\n", encoding="utf-8")
    runtime = tmp_path / "runtime"
    (runtime / "resolved").mkdir(parents=True)
    (runtime / "output_shared" / "state").mkdir(parents=True)
    bot_cfg = runtime / "resolved" / "config.bot.json"
    if content is not None:
        bot_cfg.write_text(content, encoding="utf-8")

    monkeypatch.delenv("OM_ENV_FILE", raising=False)
    monkeypatch.setenv("OM_RUNTIME_ROOT", str(runtime))
    monkeypatch.setenv("OM_INBOUND_AUDIT_DB", str(runtime / "output_shared" / "state" / "inbound_control.sqlite3"))
    monkeypatch.setattr("src.application.setup.check.shutil.which", lambda _name: None)

    out = run_setup_check(repo_root=root, markets=["us"], include_local_env_file=False)
    det = out["bot_diagnostics"]["deterministic_config"]
    checks = {item["name"]: item for item in out["checks"]}

    assert det["enabled"] is expected_enabled, case
    assert det["disabled"] is expected_disabled, case
    assert det["ok"] is expected_ok, case
    assert det["error"] == expected_error, case
    assert out["summary"]["bot_ready"] is expected_bot_ready, case

    if case == "explicit_disabled":
        assert checks["bot.model_context"]["status"] == "info"
        assert checks["bot.session_path"]["status"] == "info"
    else:
        assert checks["bot.model_context"]["status"] == "error"
        assert checks["bot.session_path"]["status"] == "ok"

    if content is not None:
        control = check_bot_control_status(
            repo_root=root,
            config_path=bot_cfg,
            include_local_env_file=False,
        )
        assert det["enabled"] is control["summary"]["bot_enabled"], case
        assert control["config"]["loaded"] is True, case
        assert control["summary"]["warning_count"] == 0, case


def test_pr0a_setup_check_channels_receive_enabled_independent_of_default_bot_disabled(
    monkeypatch,
    tmp_path: Path,
) -> None:
    from src.application.bot.control.config_loader import require_inbound_channel
    from src.application.setup.check import run_setup_check
    from src.interfaces.cli.home import render_setup_check

    root = tmp_path / "repo"
    (root / "src").mkdir(parents=True)
    (root / "om").write_text("#!/usr/bin/env bash\n", encoding="utf-8")
    (root / "VERSION").write_text("4.6.102\n", encoding="utf-8")
    runtime = tmp_path / "runtime"
    (runtime / "resolved").mkdir(parents=True)
    (runtime / "output_shared" / "state").mkdir(parents=True)
    bot_cfg = runtime / "resolved" / "config.bot.json"

    monkeypatch.delenv("OM_ENV_FILE", raising=False)
    monkeypatch.setenv("OM_RUNTIME_ROOT", str(runtime))
    monkeypatch.setenv("OM_INBOUND_AUDIT_DB", str(runtime / "output_shared" / "state" / "inbound_control.sqlite3"))
    monkeypatch.setattr("src.application.setup.check.shutil.which", lambda _name: None)

    installed_map = {"feishu": True, "wechat_clawbot": False}
    monkeypatch.setattr(
        "src.application.setup.check.channel_plugin_installed",
        lambda name: installed_map.get(name, False),
    )
    monkeypatch.setattr(
        "src.application.channels.plugins.channel_plugin_installed",
        lambda name: installed_map.get(name, False),
    )

    # 1. Default-disabled Bot (bot.enabled omitted) + Feishu receive enabled.
    bot_cfg.write_text(
        json.dumps({"channels": {"feishu": {"enabled": True, "receive_enabled": True}}}),
        encoding="utf-8",
    )
    require_inbound_channel("feishu", bot_config_path=str(bot_cfg))
    out = run_setup_check(repo_root=root, markets=["us"], include_local_env_file=False)
    checks = {item["name"]: item for item in out["checks"]}
    diag = out["bot_diagnostics"]
    assert diag["deterministic_config"]["enabled"] is False
    assert diag["deterministic_config"]["disabled"] is True
    assert diag["deterministic_config"]["ok"] is False
    assert diag["deterministic_config"]["error"] is None
    assert diag["channels"]["skipped"] is False
    assert diag["channels"]["installed"] == {"feishu": True, "wechat_clawbot": False}
    assert diag["channels"]["receive_enabled"] == {"feishu": True, "wechat_clawbot": False}
    assert diag["channels"]["ready_channels"] == ["feishu"]
    assert diag["channels"]["ok"] is True
    assert diag["channels"]["error"] is None
    assert diag["storage"]["ok"] is True
    assert diag["model"]["ok"] is False
    assert checks["bot.model_context"]["status"] == "error"
    assert checks["bot.session_path"]["status"] == "ok"
    assert out["summary"]["bot_ready"] is False
    assert "可选 Bot：未就绪或未配置" in render_setup_check(out)

    # 2. Default-disabled Bot + Feishu receive explicitly disabled.
    bot_cfg.write_text(
        json.dumps({"channels": {"feishu": {"enabled": True, "receive_enabled": False}}}),
        encoding="utf-8",
    )
    closed = run_setup_check(repo_root=root, markets=["us"], include_local_env_file=False)
    assert closed["bot_diagnostics"]["channels"]["skipped"] is False
    assert closed["bot_diagnostics"]["channels"]["receive_enabled"] == {"feishu": False, "wechat_clawbot": False}
    assert closed["bot_diagnostics"]["channels"]["ready_channels"] == []
    assert closed["bot_diagnostics"]["channels"]["ok"] is False
    assert closed["bot_diagnostics"]["channels"]["error"] is None

    # 3. Explicitly disabled Bot keeps skipped semantics for channels, storage, and model.
    bot_cfg.write_text(
        json.dumps({"bot": {"enabled": False}, "channels": {"feishu": {"enabled": True, "receive_enabled": True}}}),
        encoding="utf-8",
    )
    explicit_disabled = run_setup_check(repo_root=root, markets=["us"], include_local_env_file=False)
    explicit_checks = {item["name"]: item for item in explicit_disabled["checks"]}
    assert explicit_disabled["bot_diagnostics"]["deterministic_config"]["disabled"] is True
    assert explicit_disabled["bot_diagnostics"]["channels"]["skipped"] is True
    assert explicit_disabled["bot_diagnostics"]["channels"]["receive_enabled"] == {
        "feishu": False,
        "wechat_clawbot": False,
    }
    assert explicit_disabled["bot_diagnostics"]["channels"]["ready_channels"] == []
    assert explicit_disabled["bot_diagnostics"]["channels"]["ok"] is False
    assert explicit_disabled["bot_diagnostics"]["channels"]["error"] is None
    assert explicit_checks["bot.model_context"]["status"] == "info"
    assert explicit_checks["bot.session_path"]["status"] == "info"
    assert explicit_disabled["summary"]["bot_ready"] is False

    # 4. Missing config file reports channels not skipped and not enabled with explicit error.
    bot_cfg.unlink()
    missing = run_setup_check(repo_root=root, markets=["us"], include_local_env_file=False)
    assert missing["bot_diagnostics"]["deterministic_config"]["error"] == "bot_config_not_found"
    assert missing["bot_diagnostics"]["channels"]["skipped"] is False
    assert missing["bot_diagnostics"]["channels"]["receive_enabled"] == {"feishu": False, "wechat_clawbot": False}
    assert missing["bot_diagnostics"]["channels"]["ready_channels"] == []
    assert missing["bot_diagnostics"]["channels"]["ok"] is False
    assert missing["bot_diagnostics"]["channels"]["error"] == "bot_config_not_found"

    # 5. Corrupt JSON and structurally invalid schema report invalid_bot_config on channels.
    for broken_payload in ("{broken", json.dumps({"channels": {"feishu": {"enabled": "yes"}}})):
        bot_cfg.write_text(broken_payload, encoding="utf-8")
        broken = run_setup_check(repo_root=root, markets=["us"], include_local_env_file=False)
        assert broken["bot_diagnostics"]["deterministic_config"]["error"] == "invalid_bot_config"
        assert broken["bot_diagnostics"]["channels"]["skipped"] is False
        assert broken["bot_diagnostics"]["channels"]["receive_enabled"] == {"feishu": False, "wechat_clawbot": False}
        assert broken["bot_diagnostics"]["channels"]["ready_channels"] == []
        assert broken["bot_diagnostics"]["channels"]["ok"] is False
        assert broken["bot_diagnostics"]["channels"]["error"] == "invalid_bot_config"


@pytest.mark.parametrize(
    "case",
    [
        "omit_bot_feishu_on",
        "empty_bot_feishu_on",
        "explicit_disabled_feishu_on",
        "omit_bot_feishu_off",
        "omit_bot_missing_snapshot",
        "omit_bot_corrupt_snapshot",
        "omit_bot_stale_snapshot",
        "enabled_missing_model_feishu_on",
        "enabled_valid_model_feishu_on",
    ],
)
def test_pr0a_setup_check_yaml_cli_channels_vs_explicit_bot_opt_out(
    monkeypatch,
    tmp_path: Path,
    capsys,
    case: str,
) -> None:
    import socket
    import yaml

    import src.interfaces.cli.main as cli
    from src.application.bot.control.config_loader import require_inbound_channel
    from src.application.config_yaml import build_yaml_bot_config_file, build_yaml_runtime_config_file
    from src.application.config_yaml_init import init_yaml_config
    from src.interfaces.cli.home import render_setup_check

    runtime_dir = tmp_path / "runtime"
    source = runtime_dir / "config.yaml"
    market_snapshot = runtime_dir / "config.us.json"
    bot_snapshot = runtime_dir / "resolved" / "config.bot.json"
    init_yaml_config(
        repo_root=REPO_ROOT,
        output_config_yaml_path=source,
        runtime_output_dir=runtime_dir,
        bot_output_config_path=bot_snapshot,
        markets=["us"],
        us_symbols=["AAPL"],
        account_label="review",
        futu_acc_id="123456",
    )

    document = yaml.safe_load(source.read_text(encoding="utf-8"))
    feishu_receive_on = case != "omit_bot_feishu_off"
    document["channels"] = {
        "feishu": {"enabled": True, "receive_enabled": feishu_receive_on},
    }
    if case in {
        "omit_bot_feishu_on",
        "omit_bot_feishu_off",
        "omit_bot_missing_snapshot",
        "omit_bot_corrupt_snapshot",
        "omit_bot_stale_snapshot",
    }:
        document.pop("bot", None)
    elif case == "empty_bot_feishu_on":
        document["bot"] = {}
    elif case == "explicit_disabled_feishu_on":
        document["bot"] = {"enabled": False}
    elif case == "enabled_missing_model_feishu_on":
        document["bot"] = {"enabled": True}
    elif case == "enabled_valid_model_feishu_on":
        document["bot"] = {
            "enabled": True,
            "llm": {
                "provider": "ollama",
                "model": "local-test",
                "base_url": "http://127.0.0.1:11434/v1",
                "context_window_tokens": 24000,
                "max_output_tokens": 2048,
            },
        }
    source.write_text(yaml.safe_dump(document, sort_keys=False), encoding="utf-8")

    # Rebuild both market and Bot snapshots from the same updated YAML source.
    build_yaml_runtime_config_file(
        repo_root=REPO_ROOT,
        market="us",
        config_path=source,
        output_config_path=market_snapshot,
    )
    build_yaml_bot_config_file(
        repo_root=REPO_ROOT,
        config_path=source,
        output_config_path=bot_snapshot,
    )

    if case == "omit_bot_missing_snapshot":
        bot_snapshot.unlink()
    elif case == "omit_bot_corrupt_snapshot":
        bot_snapshot.write_text("{broken", encoding="utf-8")
    elif case == "omit_bot_stale_snapshot":
        stale_payload = json.loads(bot_snapshot.read_text(encoding="utf-8"))
        stale_payload["_resolved"]["config_yaml_path"] = "/another-instance/config.yaml"
        bot_snapshot.write_text(json.dumps(stale_payload), encoding="utf-8")

    setup_root = tmp_path / "repo"
    (setup_root / "src").mkdir(parents=True)
    (setup_root / "om").write_text("#!/usr/bin/env bash\n", encoding="utf-8")
    (setup_root / "VERSION").write_text("4.6.102\n", encoding="utf-8")
    (runtime_dir / "output_shared" / "state").mkdir(parents=True, exist_ok=True)

    installed_map = {"feishu": True, "wechat_clawbot": False}
    monkeypatch.delenv("OM_ENV_FILE", raising=False)
    monkeypatch.setenv("OM_RUNTIME_ROOT", str(runtime_dir))
    monkeypatch.setenv("OM_INBOUND_AUDIT_DB", str(runtime_dir / "output_shared" / "state" / "inbound_control.sqlite3"))
    monkeypatch.setattr(cli, "repo_base", lambda: setup_root)
    monkeypatch.setattr("src.application.setup.check.shutil.which", lambda _name: None)
    monkeypatch.setattr(
        "src.application.setup.check.inspect_futu_sdk_earnings_calendar_capability",
        lambda: {"supported": True, "minimum_version": "10.9.6908"},
    )
    monkeypatch.setattr(
        "src.application.setup.check.channel_plugin_installed",
        lambda name: installed_map.get(name, False),
    )
    monkeypatch.setattr(
        "src.application.channels.plugins.channel_plugin_installed",
        lambda name: installed_map.get(name, False),
    )
    monkeypatch.setattr(socket.socket, "connect", lambda *a, **kw: pytest.fail("setup must stay offline"))

    if case in {
        "omit_bot_feishu_on",
        "empty_bot_feishu_on",
        "explicit_disabled_feishu_on",
        "enabled_missing_model_feishu_on",
        "enabled_valid_model_feishu_on",
    }:
        require_inbound_channel("feishu", bot_config_path=str(bot_snapshot))
    elif case == "omit_bot_feishu_off":
        with pytest.raises(AgentToolError) as exc:
            require_inbound_channel("feishu", bot_config_path=str(bot_snapshot))
        assert exc.value.code == "CHANNEL_RECEIVE_DISABLED"

    before = {p.relative_to(runtime_dir): p.read_bytes() for p in runtime_dir.rglob("*") if p.is_file()}
    rc = cli.main(["setup", "check", "--market", "us", "--no-local-env-file"])
    response = json.loads(capsys.readouterr().out)
    data = response["data"]
    checks = {item["name"]: item for item in data["checks"]}
    diag = data["bot_diagnostics"]
    det = diag["deterministic_config"]
    channels = diag["channels"]
    rendered = render_setup_check(data)

    assert channels["installed"] == {"feishu": True, "wechat_clawbot": False}, case
    assert {p.relative_to(runtime_dir): p.read_bytes() for p in runtime_dir.rglob("*") if p.is_file()} == before, case

    if case in {"omit_bot_feishu_on", "empty_bot_feishu_on"}:
        assert rc == 0 and response["ok"] is True, case
        assert data["summary"]["error_count"] == 0, case
        assert data["summary"]["bot_ready"] is False, case
        assert det["enabled"] is False and det["disabled"] is True and det["ok"] is False and det["error"] is None
        assert channels["skipped"] is False
        assert channels["receive_enabled"] == {"feishu": True, "wechat_clawbot": False}
        assert channels["ready_channels"] == ["feishu"]
        assert channels["ok"] is True
        assert channels["error"] is None
        assert diag["storage"]["skipped"] is True and diag["model"]["skipped"] is True
        assert checks["bot.model_context"]["status"] == "info"
        assert checks["bot.session_path"]["status"] == "info"
        assert "可选 Bot：未就绪或未配置" in rendered
    elif case == "explicit_disabled_feishu_on":
        assert rc == 0 and response["ok"] is True, case
        assert data["summary"]["error_count"] == 0, case
        assert data["summary"]["bot_ready"] is False, case
        assert det["enabled"] is False and det["disabled"] is True and det["ok"] is False and det["error"] is None
        assert channels["skipped"] is True
        assert channels["receive_enabled"] == {"feishu": False, "wechat_clawbot": False}
        assert channels["ready_channels"] == []
        assert channels["ok"] is False
        assert channels["error"] is None
        assert diag["storage"]["skipped"] is True and diag["model"]["skipped"] is True
        assert checks["bot.model_context"]["status"] == "info"
        assert checks["bot.session_path"]["status"] == "info"
        assert "可选 Bot：未就绪或未配置" in rendered
    elif case in {
        "omit_bot_feishu_off",
        "omit_bot_missing_snapshot",
        "omit_bot_corrupt_snapshot",
        "omit_bot_stale_snapshot",
    }:
        expected_channel_error = {
            "omit_bot_feishu_off": None,
            "omit_bot_missing_snapshot": "bot_config_not_found",
            "omit_bot_corrupt_snapshot": "invalid_bot_config",
            "omit_bot_stale_snapshot": "stale_bot_config",
        }[case]
        assert rc == 0 and response["ok"] is True, case
        assert data["summary"]["error_count"] == 0, case
        assert data["summary"]["bot_ready"] is False, case
        assert det["enabled"] is False and det["disabled"] is True and det["ok"] is False and det["error"] is None
        assert channels["skipped"] is False
        assert channels["receive_enabled"] == {"feishu": False, "wechat_clawbot": False}
        assert channels["ready_channels"] == []
        assert channels["ok"] is False
        assert channels["error"] == expected_channel_error, case
        assert diag["storage"]["skipped"] is True and diag["model"]["skipped"] is True
        assert checks["bot.model_context"]["status"] == "info"
        assert checks["bot.session_path"]["status"] == "info"
        assert "可选 Bot：未就绪或未配置" in rendered
    elif case == "enabled_missing_model_feishu_on":
        assert rc == 2 and response["ok"] is False, case
        assert data["summary"]["error_count"] == 1, case
        assert data["summary"]["bot_ready"] is False, case
        assert det["enabled"] is True and det["disabled"] is False and det["ok"] is True and det["error"] is None
        assert channels["skipped"] is False
        assert channels["receive_enabled"] == {"feishu": True, "wechat_clawbot": False}
        assert channels["ready_channels"] == ["feishu"]
        assert channels["ok"] is True
        assert channels["error"] is None
        assert diag["storage"]["ok"] is True and diag["storage"]["skipped"] is False
        assert diag["model"]["ok"] is False and diag["model"]["skipped"] is False
        assert checks["bot.model_context"]["status"] == "error"
        assert checks["bot.session_path"]["status"] == "ok"
        assert "可选 Bot：未就绪或未配置" in rendered
    else:
        assert case == "enabled_valid_model_feishu_on"
        assert rc == 0 and response["ok"] is True, case
        assert data["summary"]["error_count"] == 0, case
        assert data["summary"]["bot_ready"] is True, case
        assert det["enabled"] is True and det["disabled"] is False and det["ok"] is True and det["error"] is None
        assert channels["skipped"] is False
        assert channels["receive_enabled"] == {"feishu": True, "wechat_clawbot": False}
        assert channels["ready_channels"] == ["feishu"]
        assert channels["ok"] is True
        assert channels["error"] is None
        assert diag["storage"]["ok"] is True and diag["storage"]["skipped"] is False
        assert diag["model"]["ok"] is True and diag["model"]["skipped"] is False
        assert checks["bot.model_context"]["status"] == "ok"
        assert checks["bot.session_path"]["status"] == "ok"
        assert "可选 Bot：就绪" in rendered


@pytest.mark.parametrize(
    "case",
    [
        "omit_bot_feishu_off_tampered_on",
        "omit_bot_feishu_off_deleted_channels",
        "omit_bot_feishu_on_tampered_off",
        "omit_bot_feishu_on_deleted_channels",
        "omit_bot_no_channels_added_channels",
        "omit_bot_both_omit_channels",
        "omit_bot_invalid_schema_snapshot",
        "omit_bot_non_object_snapshot",
        "omit_bot_empty_object_snapshot",
        "enabled_valid_model_channels_tampered_on",
        "enabled_valid_model_deleted_channels",
    ],
)
def test_pr0a_setup_check_yaml_cli_channel_snapshot_drift_and_error_distinction(
    monkeypatch,
    tmp_path: Path,
    capsys,
    case: str,
) -> None:
    import socket
    import yaml

    import src.interfaces.cli.main as cli
    from src.application.config_yaml import build_yaml_bot_config_file, build_yaml_runtime_config_file
    from src.application.config_yaml_init import init_yaml_config
    from src.interfaces.cli.home import render_setup_check

    runtime_dir = tmp_path / "runtime"
    source = runtime_dir / "config.yaml"
    market_snapshot = runtime_dir / "config.us.json"
    bot_snapshot = runtime_dir / "resolved" / "config.bot.json"
    init_yaml_config(
        repo_root=REPO_ROOT,
        output_config_yaml_path=source,
        runtime_output_dir=runtime_dir,
        bot_output_config_path=bot_snapshot,
        markets=["us"],
        us_symbols=["AAPL"],
        account_label="review",
        futu_acc_id="123456",
    )

    document = yaml.safe_load(source.read_text(encoding="utf-8"))
    if case in {"omit_bot_no_channels_added_channels", "omit_bot_both_omit_channels"}:
        document.pop("channels", None)
    elif case in {
        "omit_bot_feishu_off_tampered_on",
        "omit_bot_feishu_off_deleted_channels",
        "enabled_valid_model_channels_tampered_on",
    }:
        document["channels"] = {
            "feishu": {"enabled": True, "receive_enabled": False},
        }
    else:
        document["channels"] = {
            "feishu": {"enabled": True, "receive_enabled": True},
        }

    enabled_bot_case = case.startswith("enabled_valid_model_")
    if enabled_bot_case:
        document["bot"] = {
            "enabled": True,
            "llm": {
                "provider": "ollama",
                "model": "local-test",
                "base_url": "http://127.0.0.1:11434/v1",
                "context_window_tokens": 24000,
                "max_output_tokens": 2048,
            },
        }
    else:
        document.pop("bot", None)
    source.write_text(yaml.safe_dump(document, sort_keys=False), encoding="utf-8")

    build_yaml_runtime_config_file(
        repo_root=REPO_ROOT,
        market="us",
        config_path=source,
        output_config_path=market_snapshot,
    )
    build_yaml_bot_config_file(
        repo_root=REPO_ROOT,
        config_path=source,
        output_config_path=bot_snapshot,
    )

    payload = json.loads(bot_snapshot.read_text(encoding="utf-8"))
    if case in {"omit_bot_feishu_off_tampered_on", "enabled_valid_model_channels_tampered_on"}:
        payload["channels"]["feishu"]["receive_enabled"] = True
        bot_snapshot.write_text(json.dumps(payload), encoding="utf-8")
    elif case in {
        "omit_bot_feishu_off_deleted_channels",
        "omit_bot_feishu_on_deleted_channels",
        "enabled_valid_model_deleted_channels",
    }:
        payload.pop("channels", None)
        bot_snapshot.write_text(json.dumps(payload), encoding="utf-8")
    elif case == "omit_bot_feishu_on_tampered_off":
        payload["channels"]["feishu"]["receive_enabled"] = False
        bot_snapshot.write_text(json.dumps(payload), encoding="utf-8")
    elif case == "omit_bot_no_channels_added_channels":
        payload["channels"] = {"feishu": {"enabled": True, "receive_enabled": True}}
        bot_snapshot.write_text(json.dumps(payload), encoding="utf-8")
    elif case == "omit_bot_invalid_schema_snapshot":
        payload["channels"] = {"feishu": {"enabled": "yes"}}
        bot_snapshot.write_text(json.dumps(payload), encoding="utf-8")
    elif case == "omit_bot_non_object_snapshot":
        bot_snapshot.write_text("[]", encoding="utf-8")
    elif case == "omit_bot_empty_object_snapshot":
        bot_snapshot.write_text("{}", encoding="utf-8")

    setup_root = tmp_path / "repo"
    (setup_root / "src").mkdir(parents=True)
    (setup_root / "om").write_text("#!/usr/bin/env bash\n", encoding="utf-8")
    (setup_root / "VERSION").write_text("4.6.102\n", encoding="utf-8")
    (runtime_dir / "output_shared" / "state").mkdir(parents=True, exist_ok=True)

    # Mark both channel plugins installed so deleting `channels` would have falsely
    # reported both channels ready if snapshot channels parity were skipped.
    installed_map = {"feishu": True, "wechat_clawbot": True}
    monkeypatch.delenv("OM_ENV_FILE", raising=False)
    monkeypatch.setenv("OM_RUNTIME_ROOT", str(runtime_dir))
    monkeypatch.setenv("OM_INBOUND_AUDIT_DB", str(runtime_dir / "output_shared" / "state" / "inbound_control.sqlite3"))
    monkeypatch.setattr(cli, "repo_base", lambda: setup_root)
    monkeypatch.setattr("src.application.setup.check.shutil.which", lambda _name: None)
    monkeypatch.setattr(
        "src.application.setup.check.inspect_futu_sdk_earnings_calendar_capability",
        lambda: {"supported": True, "minimum_version": "10.9.6908"},
    )
    monkeypatch.setattr(
        "src.application.setup.check.channel_plugin_installed",
        lambda name: installed_map.get(name, False),
    )
    monkeypatch.setattr(
        "src.application.channels.plugins.channel_plugin_installed",
        lambda name: installed_map.get(name, False),
    )
    monkeypatch.setattr(socket.socket, "connect", lambda *a, **kw: pytest.fail("setup must stay offline"))

    before = {p.relative_to(runtime_dir): p.read_bytes() for p in runtime_dir.rglob("*") if p.is_file()}
    rc = cli.main(["setup", "check", "--market", "us", "--no-local-env-file"])
    response = json.loads(capsys.readouterr().out)
    data = response["data"]
    checks = {item["name"]: item for item in data["checks"]}
    diag = data["bot_diagnostics"]
    det = diag["deterministic_config"]
    channels = diag["channels"]
    rendered = render_setup_check(data)

    assert rc == 0 and response["ok"] is True, case
    assert data["summary"]["error_count"] == 0, case
    assert channels["installed"] == installed_map, case
    assert channels["skipped"] is False, case
    assert {p.relative_to(runtime_dir): p.read_bytes() for p in runtime_dir.rglob("*") if p.is_file()} == before, case

    if case == "omit_bot_both_omit_channels":
        assert data["summary"]["bot_ready"] is False
        assert det["enabled"] is False and det["disabled"] is True and det["ok"] is False and det["error"] is None
        assert channels["ok"] is True
        assert channels["error"] is None
        assert channels["receive_enabled"] == {"feishu": True, "wechat_clawbot": True}
        assert channels["ready_channels"] == ["feishu", "wechat_clawbot"]
        assert diag["storage"]["skipped"] is True and diag["model"]["skipped"] is True
        assert checks["bot.model_context"]["status"] == "info"
        assert checks["bot.session_path"]["status"] == "info"
        assert "可选 Bot：未就绪或未配置" in rendered
    elif enabled_bot_case:
        # Tightening channel snapshot parity must not alter legacy enabled-Bot error counts or exit codes.
        assert data["summary"]["bot_ready"] is True, case
        assert det["enabled"] is True and det["disabled"] is False and det["ok"] is True and det["error"] is None
        assert diag["storage"]["ok"] is True and diag["storage"]["skipped"] is False
        assert diag["model"]["ok"] is True and diag["model"]["skipped"] is False
        assert checks["bot.model_context"]["status"] == "ok"
        assert checks["bot.session_path"]["status"] == "ok"
        assert channels["ok"] is False
        assert channels["receive_enabled"] == {"feishu": False, "wechat_clawbot": False}
        assert channels["ready_channels"] == []
        assert channels["error"] == "stale_bot_config"
        assert "可选 Bot：就绪" in rendered
    else:
        expected_error = (
            "invalid_bot_config"
            if case in {"omit_bot_invalid_schema_snapshot", "omit_bot_non_object_snapshot"}
            else "stale_bot_config"
        )
        assert data["summary"]["bot_ready"] is False, case
        assert det["enabled"] is False and det["disabled"] is True and det["ok"] is False and det["error"] is None
        assert diag["storage"]["skipped"] is True and diag["model"]["skipped"] is True
        assert checks["bot.model_context"]["status"] == "info"
        assert checks["bot.session_path"]["status"] == "info"
        assert channels["ok"] is False, case
        assert channels["receive_enabled"] == {"feishu": False, "wechat_clawbot": False}, case
        assert channels["ready_channels"] == [], case
        assert channels["error"] == expected_error, case
        assert "可选 Bot：未就绪或未配置" in rendered


@pytest.mark.parametrize(
    "provider,base_url,model,api_key_env,expected_module,expected_endpoint",
    [
        (
            "deepseek",
            "https://api.deepseek.com",
            "deepseek-chat",
            "DEEPSEEK_API_KEY",
            "src.infrastructure.openai_chat_completions",
            "https://api.deepseek.com/chat/completions",
        ),
        (
            "openai",
            "https://api.openai.com/v1",
            "gpt-5-mini",
            "OPENAI_API_KEY",
            "src.infrastructure.openai_responses",
            "https://api.openai.com/v1/responses",
        ),
    ],
)
def test_pr0a_public_runtime_status_rejects_string_and_non_bool_legacy_flag_with_zero_import_attempts(
    tmp_path: Path,
    provider: str,
    base_url: str,
    model: str,
    api_key_env: str,
    expected_module: str,
    expected_endpoint: str,
) -> None:
    from src.application.config_yaml import build_yaml_runtime_config_file

    us_cfg = tmp_path / "config.us.json"
    build_yaml_runtime_config_file(
        repo_root=REPO_ROOT,
        market="us",
        config_path=REPO_ROOT / "configs/examples/config.yaml.example",
        output_config_path=us_cfg,
    )
    bot_cfg = tmp_path / "resolved" / "config.bot.json"
    bot_cfg.parent.mkdir(parents=True, exist_ok=True)
    bot_cfg.write_text(
        json.dumps(
            {
                "bot": {
                    "enabled": True,
                    "context_window_messages": 6,
                    "default_market_scope": "us",
                    "llm": {
                        "provider": provider,
                        "base_url": base_url,
                        "model": model,
                        "api_key_env": api_key_env,
                        "context_window_tokens": 24000,
                        "max_output_tokens": 2048,
                    },
                }
            }
        ),
        encoding="utf-8",
    )

    result = _run_isolated_python(
        f"""
import importlib.abc
from src.application.agent_tools import diagnostics
from src.application.tool_execution import execute_tool

WATCHED = {{
    "src.infrastructure.openai_chat_completions",
    "src.infrastructure.openai_responses",
}}
attempts = []

class _ImportAttemptRecorder(importlib.abc.MetaPathFinder):
    def find_spec(self, fullname, path, target=None):
        if fullname in WATCHED or any(fullname.startswith(prefix + ".") for prefix in WATCHED):
            attempts.append(fullname)
        return None

sys.meta_path.insert(0, _ImportAttemptRecorder())

base_payload = {{
    "config_path": {str(us_cfg)!r},
    "bot_config_path": {str(bot_cfg)!r},
}}
flag_values = [None, False, "false", "0", "no", "off", "", "true", 1]
public_results = []
for flag in flag_values:
    payload = dict(base_payload)
    if flag is not None:
        payload["include_legacy_llm_diagnostics"] = flag
    before = len(attempts)
    resp = execute_tool("runtime_status", payload)
    after = len(attempts)
    llm_payload = resp.get("data", {{}}).get("bot_runtime", {{}}).get("llm", {{}})
    public_results.append({{
        "flag": flag,
        "ok": resp.get("ok"),
        "has_endpoint": "endpoint_url" in llm_payload,
        "attempts": attempts[before:after],
    }})

private_disabled_attempts = []
private_disabled_endpoints = []
for flag in (False, "false", "0"):
    before = len(attempts)
    priv_off, _w, _m = diagnostics._private_runtime_status_tool({{
        **base_payload,
        "include_legacy_llm_diagnostics": flag,
    }})
    private_disabled_attempts.append(attempts[before:])
    private_disabled_endpoints.append(priv_off.get("bot_runtime", {{}}).get("llm", {{}}).get("endpoint_url"))

loaded_before_private_default = sorted(m for m in WATCHED if m in sys.modules)
before_default = len(attempts)
priv_default, _w, _m = diagnostics._private_runtime_status_tool(dict(base_payload))
default_attempts = attempts[before_default:]
loaded_after_private_default = sorted(m for m in WATCHED if m in sys.modules)

print(json.dumps({{
    "public_results": public_results,
    "private_disabled_attempts": private_disabled_attempts,
    "private_disabled_endpoints": private_disabled_endpoints,
    "loaded_before_private_default": loaded_before_private_default,
    "default_endpoint": priv_default.get("bot_runtime", {{}}).get("llm", {{}}).get("endpoint_url"),
    "default_attempts": default_attempts,
    "loaded_after_private_default": loaded_after_private_default,
}}))
""",
        blocked=(),
        env={"OM_RUNTIME_ROOT": str(tmp_path)},
    )

    for entry in result["public_results"]:
        assert entry["ok"] is True, entry
        assert entry["has_endpoint"] is False, entry
        assert entry["attempts"] == [], entry
    assert result["private_disabled_attempts"] == [[], [], []]
    assert result["private_disabled_endpoints"] == [None, None, None]
    assert result["loaded_before_private_default"] == []
    assert result["default_endpoint"] == expected_endpoint
    assert expected_module in result["default_attempts"]
    assert result["loaded_after_private_default"] == [expected_module]


def test_pr0a_check_bot_control_status_distinguishes_empty_object_from_missing_file(
    monkeypatch,
    tmp_path: Path,
) -> None:
    from src.application.bot.control.diagnostics import check_bot_control_status

    repo_root = tmp_path / "repo"
    repo_root.mkdir(parents=True)
    runtime_root = tmp_path / "runtime"
    (runtime_root / "resolved").mkdir(parents=True)
    monkeypatch.setenv("OM_RUNTIME_ROOT", str(runtime_root))

    # 1. Explicit existing empty object `{}` must report loaded=True, status=disabled, warning_count=0.
    empty_cfg = tmp_path / "empty.bot.json"
    empty_cfg.write_text("{}", encoding="utf-8")
    empty_out = check_bot_control_status(
        repo_root=repo_root,
        config_path=empty_cfg,
        include_local_env_file=False,
    )
    empty_checks = {item["name"]: item for item in empty_out["checks"]}
    assert empty_out["config"]["loaded"] is True
    assert empty_out["summary"]["ok"] is True
    assert empty_out["summary"]["status"] == "disabled"
    assert empty_out["summary"]["bot_enabled"] is False
    assert empty_out["summary"]["error_count"] == 0
    assert empty_out["summary"]["warning_count"] == 0
    assert empty_checks["bot_config"]["status"] == "ok"

    # 2. Explicit existing `{"bot": {}}` matches empty object semantics.
    empty_bot_cfg = tmp_path / "empty_bot.bot.json"
    empty_bot_cfg.write_text('{"bot": {}}', encoding="utf-8")
    empty_bot_out = check_bot_control_status(
        repo_root=repo_root,
        config_path=empty_bot_cfg,
        include_local_env_file=False,
    )
    empty_bot_checks = {item["name"]: item for item in empty_bot_out["checks"]}
    assert empty_bot_out["config"]["loaded"] is True
    assert empty_bot_out["summary"]["status"] == "disabled"
    assert empty_bot_out["summary"]["warning_count"] == 0
    assert empty_bot_checks["bot_config"]["status"] == "ok"

    # 3. Default path missing file reports loaded=False and a warning.
    missing_default_out = check_bot_control_status(
        repo_root=repo_root,
        config_path=None,
        include_local_env_file=False,
    )
    missing_default_checks = {item["name"]: item for item in missing_default_out["checks"]}
    assert missing_default_out["config"]["loaded"] is False
    assert missing_default_out["summary"]["ok"] is True
    assert missing_default_out["summary"]["status"] == "disabled"
    assert missing_default_out["summary"]["warning_count"] == 1
    assert missing_default_checks["bot_config"]["status"] == "warn"
    assert "not found" in missing_default_checks["bot_config"]["message"]

    # 4. Default path existing empty object `{}` reports loaded=True and no missing-file warning.
    default_cfg = runtime_root / "resolved" / "config.bot.json"
    default_cfg.write_text("{}", encoding="utf-8")
    existing_default_out = check_bot_control_status(
        repo_root=repo_root,
        config_path=None,
        include_local_env_file=False,
    )
    existing_default_checks = {item["name"]: item for item in existing_default_out["checks"]}
    assert existing_default_out["config"]["loaded"] is True
    assert existing_default_out["summary"]["status"] == "disabled"
    assert existing_default_out["summary"]["warning_count"] == 0
    assert existing_default_checks["bot_config"]["status"] == "ok"

    # 5. Explicit missing path still raises CONFIG_ERROR.
    with pytest.raises(AgentToolError) as exc:
        check_bot_control_status(
            repo_root=repo_root,
            config_path=tmp_path / "does_not_exist.bot.json",
            include_local_env_file=False,
        )
    assert exc.value.code == "CONFIG_ERROR"
    assert "Bot config not found" in exc.value.message


def test_pr0a_bot_memory_store_closes_init_connections_immediately_without_gc(monkeypatch, tmp_path: Path) -> None:
    import gc

    from src.application.bot import memory as bot_memory
    from src.application.bot.host_store import BotHostStore

    db_path = tmp_path / "memory_conn_close.sqlite3"
    host = BotHostStore(db_path)
    host._ensure_schema()

    opened: list[sqlite3.Connection] = []
    real_connect = host._connect

    def _tracking_connect(*args, **kwargs):
        conn = real_connect(*args, **kwargs)
        opened.append(conn)
        return conn

    monkeypatch.setattr(host, "_connect", _tracking_connect)

    was_enabled = gc.isenabled()
    gc.disable()
    try:
        for _ in range(10):
            bot_memory.BotMemoryStore(host)

        assert len(opened) >= 10
        open_before_gc = 0
        for conn in opened:
            try:
                conn.execute("SELECT 1")
                open_before_gc += 1
            except sqlite3.ProgrammingError:
                pass
        assert open_before_gc == 0

        # Error path during ensure_schema must also close the connection immediately.
        prev_count = len(opened)
        monkeypatch.setattr(bot_memory, "ensure_schema", lambda _conn: (_ for _ in ()).throw(RuntimeError("boom")))
        with pytest.raises(RuntimeError, match="boom"):
            bot_memory.BotMemoryStore(host)

        assert len(opened) > prev_count
        for conn in opened[prev_count:]:
            with pytest.raises(sqlite3.ProgrammingError):
                conn.execute("SELECT 1")
    finally:
        if was_enabled:
            gc.enable()
        gc.collect()


@pytest.mark.parametrize(
    "provider,base_url,model,api_key_env,expected_module,expected_endpoint",
    [
        (
            "deepseek",
            "https://api.deepseek.com",
            "deepseek-chat",
            "DEEPSEEK_API_KEY",
            "src.infrastructure.openai_chat_completions",
            "https://api.deepseek.com/chat/completions",
        ),
        (
            "openai",
            "https://api.openai.com/v1",
            "gpt-5-mini",
            "OPENAI_API_KEY",
            "src.infrastructure.openai_responses",
            "https://api.openai.com/v1/responses",
        ),
    ],
)
def test_pr0a_quality_and_research_runtime_status_skip_legacy_llm_provider_imports(
    tmp_path: Path,
    provider: str,
    base_url: str,
    model: str,
    api_key_env: str,
    expected_module: str,
    expected_endpoint: str,
) -> None:
    """Quality checks and research collect must not attempt legacy LLM provider imports while direct private diagnostics keep endpoint_url."""
    from src.application.config_yaml import build_yaml_runtime_config_file

    us_cfg = tmp_path / "config.us.json"
    build_yaml_runtime_config_file(
        repo_root=REPO_ROOT,
        market="us",
        config_path=REPO_ROOT / "configs/examples/config.yaml.example",
        output_config_path=us_cfg,
    )
    bot_cfg = tmp_path / "resolved" / "config.bot.json"
    bot_cfg.parent.mkdir(parents=True, exist_ok=True)
    bot_cfg.write_text(
        json.dumps(
            {
                "bot": {
                    "enabled": True,
                    "context_window_messages": 6,
                    "default_market_scope": "us",
                    "llm": {
                        "provider": provider,
                        "base_url": base_url,
                        "model": model,
                        "api_key_env": api_key_env,
                        "context_window_tokens": 24000,
                        "max_output_tokens": 2048,
                    },
                }
            }
        ),
        encoding="utf-8",
    )
    env_file = tmp_path / "empty.env"
    env_file.write_text("", encoding="utf-8")

    result = _run_isolated_python(
        f"""
import importlib.abc
from pathlib import Path

WATCHED = {{
    "src.infrastructure.openai_chat_completions",
    "src.infrastructure.openai_responses",
}}
attempts = []

class _ImportAttemptRecorder(importlib.abc.MetaPathFinder):
    def find_spec(self, fullname, path, target=None):
        if fullname in WATCHED or any(fullname.startswith(prefix + ".") for prefix in WATCHED):
            attempts.append(fullname)
        return None

sys.meta_path.insert(0, _ImportAttemptRecorder())

from src.application import agent_tool_config
from src.application.agent_tools import diagnostics, runtime_status_impl
from src.application.quality.runtime_status_facade import read_runtime_status
from src.application.quality.service import OMQualityService
from src.application.research.facade import run_research_collect

root = Path({str(tmp_path)!r})
agent_tool_config.repo_base = lambda: root
diagnostics.repo_base = lambda: root
runtime_status_impl.service_drift_status = lambda **_kw: {{"summary": {{"ok": True, "status": "ok"}}}}
runtime_status_impl.build_channel_status = lambda **_kw: {{"channels": {{}}}}
runtime_status_impl.service_status_from_profile = lambda _profile, **_kw: {{"services": []}}
runtime_status_impl._tick_unit_execution_status = lambda _market: "ok"

quality_uses_facade = OMQualityService().runtime_status_fn is read_runtime_status

before_quality = len(attempts)
quality_resp = read_runtime_status(
    "runtime_status",
    {{"config_key": "us", "include_service_status": True}},
)
quality_attempts = attempts[before_quality:]
quality_loaded = sorted(m for m in WATCHED if m in sys.modules)

before_research = len(attempts)
research_resp = run_research_collect(
    {{"config_path": {str(us_cfg)!r}, "scope": "quality"}},
    repo_base_fn=lambda: root,
)
research_attempts = attempts[before_research:]
research_loaded = sorted(m for m in WATCHED if m in sys.modules)

before_private = len(attempts)
private_data, _private_warnings, _private_meta = diagnostics._private_runtime_status_tool(
    {{"config_key": "us"}},
)
private_attempts = attempts[before_private:]
private_loaded = sorted(m for m in WATCHED if m in sys.modules)

quality_bot = quality_resp.get("data", {{}}).get("bot_runtime", {{}})
print(json.dumps({{
    "quality_uses_facade": quality_uses_facade,
    "quality_ok": quality_resp.get("ok"),
    "quality_bot_available": quality_bot.get("available"),
    "quality_bot_enabled": quality_bot.get("config", {{}}).get("enabled"),
    "quality_bot_provider": quality_bot.get("llm", {{}}).get("provider"),
    "quality_bot_endpoint": quality_bot.get("llm", {{}}).get("endpoint_url"),
    "quality_attempts": quality_attempts,
    "quality_loaded": quality_loaded,
    "research_ok": research_resp.get("ok"),
    "research_tool_name": research_resp.get("tool_name"),
    "research_attempts": research_attempts,
    "research_loaded": research_loaded,
    "private_endpoint": private_data.get("bot_runtime", {{}}).get("llm", {{}}).get("endpoint_url"),
    "private_attempts": private_attempts,
    "private_loaded": private_loaded,
}}))
""",
        blocked=(),
        env={
            "OM_RUNTIME_ROOT": str(tmp_path),
            "OM_ENV_FILE": str(env_file),
            "OM_SECRET_BACKEND": "env",
        },
    )

    assert result["quality_uses_facade"] is True
    assert result["quality_ok"] is True
    assert result["quality_bot_available"] is True
    assert result["quality_bot_enabled"] is True
    assert result["quality_bot_provider"] == provider
    assert result["quality_bot_endpoint"] is None
    assert result["quality_attempts"] == []
    assert result["quality_loaded"] == []
    assert result["research_ok"] is True
    assert result["research_tool_name"] == "research.collect"
    assert result["research_attempts"] == []
    assert result["research_loaded"] == []
    assert result["private_endpoint"] == expected_endpoint
    assert expected_module in result["private_attempts"]
    assert result["private_loaded"] == [expected_module]


@pytest.mark.parametrize(
    "provider,base_url,model,api_key_env,expected_module",
    [
        (
            "deepseek",
            "https://api.deepseek.com",
            "deepseek-chat",
            "DEEPSEEK_API_KEY",
            "src.infrastructure.openai_chat_completions",
        ),
        (
            "openai",
            "https://api.openai.com/v1",
            "gpt-5-mini",
            "OPENAI_API_KEY",
            "src.infrastructure.openai_responses",
        ),
    ],
)
def test_pr0a_quality_and_research_survive_injected_legacy_llm_provider_init_errors(
    tmp_path: Path,
    provider: str,
    base_url: str,
    model: str,
    api_key_env: str,
    expected_module: str,
) -> None:
    """Injecting RuntimeError on legacy provider import/init must not break quality or research chains, while still triggering on direct private diagnostics."""
    from src.application.config_yaml import build_yaml_runtime_config_file

    us_cfg = tmp_path / "config.us.json"
    build_yaml_runtime_config_file(
        repo_root=REPO_ROOT,
        market="us",
        config_path=REPO_ROOT / "configs/examples/config.yaml.example",
        output_config_path=us_cfg,
    )
    bot_cfg = tmp_path / "resolved" / "config.bot.json"
    bot_cfg.parent.mkdir(parents=True, exist_ok=True)
    bot_cfg.write_text(
        json.dumps(
            {
                "bot": {
                    "enabled": True,
                    "context_window_messages": 6,
                    "default_market_scope": "us",
                    "llm": {
                        "provider": provider,
                        "base_url": base_url,
                        "model": model,
                        "api_key_env": api_key_env,
                        "context_window_tokens": 24000,
                        "max_output_tokens": 2048,
                    },
                }
            }
        ),
        encoding="utf-8",
    )
    env_file = tmp_path / "empty.env"
    env_file.write_text("", encoding="utf-8")

    result = _run_isolated_python(
        f"""
import importlib.abc
import importlib.machinery
from pathlib import Path

WATCHED = {{
    "src.infrastructure.openai_chat_completions",
    "src.infrastructure.openai_responses",
}}
attempts = []

class _ExplodingLoader(importlib.abc.Loader):
    def create_module(self, spec):
        return None

    def exec_module(self, module):
        raise RuntimeError(f"injected legacy provider init failure: {{module.__name__}}")

class _InjectedInitFaultFinder(importlib.abc.MetaPathFinder):
    def find_spec(self, fullname, path, target=None):
        if fullname in WATCHED or any(fullname.startswith(prefix + ".") for prefix in WATCHED):
            attempts.append(fullname)
            return importlib.machinery.ModuleSpec(fullname, _ExplodingLoader())
        return None

sys.meta_path.insert(0, _InjectedInitFaultFinder())

from src.application import agent_tool_config
from src.application.agent_tools import diagnostics, runtime_status_impl
from src.application.quality.runtime_status_facade import read_runtime_status
from src.application.research.facade import run_research_collect

root = Path({str(tmp_path)!r})
agent_tool_config.repo_base = lambda: root
diagnostics.repo_base = lambda: root
runtime_status_impl.service_drift_status = lambda **_kw: {{"summary": {{"ok": True, "status": "ok"}}}}
runtime_status_impl.build_channel_status = lambda **_kw: {{"channels": {{}}}}
runtime_status_impl.service_status_from_profile = lambda _profile, **_kw: {{"services": []}}
runtime_status_impl._tick_unit_execution_status = lambda _market: "ok"

before_quality = len(attempts)
quality_resp = read_runtime_status(
    "runtime_status",
    {{"config_key": "us", "include_service_status": True}},
)
quality_attempts = attempts[before_quality:]

before_research = len(attempts)
research_resp = run_research_collect(
    {{"config_path": {str(us_cfg)!r}, "scope": "quality"}},
    repo_base_fn=lambda: root,
)
research_attempts = attempts[before_research:]

private_error = None
before_private = len(attempts)
try:
    diagnostics._private_runtime_status_tool({{"config_key": "us"}})
except RuntimeError as exc:
    private_error = str(exc)
private_attempts = attempts[before_private:]

print(json.dumps({{
    "quality_ok": quality_resp.get("ok"),
    "quality_error": quality_resp.get("error"),
    "quality_endpoint": quality_resp.get("data", {{}}).get("bot_runtime", {{}}).get("llm", {{}}).get("endpoint_url"),
    "quality_attempts": quality_attempts,
    "research_ok": research_resp.get("ok"),
    "research_error": research_resp.get("error"),
    "research_attempts": research_attempts,
    "private_error": private_error,
    "private_attempts": private_attempts,
}}))
""",
        blocked=(),
        env={
            "OM_RUNTIME_ROOT": str(tmp_path),
            "OM_ENV_FILE": str(env_file),
            "OM_SECRET_BACKEND": "env",
        },
    )

    assert result["quality_ok"] is True, result
    assert result["quality_error"] is None
    assert result["quality_endpoint"] is None
    assert result["quality_attempts"] == []
    assert result["research_ok"] is True, result
    assert result["research_error"] is None
    assert result["research_attempts"] == []
    assert result["private_error"] == f"injected legacy provider init failure: {expected_module}"
    assert expected_module in result["private_attempts"]
