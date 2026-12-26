"""Lightweight live runtime wiring for host DeepSeek credentials, /prompt, and weekly analysis."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import secrets
import stat
import subprocess
import sys
import threading
from typing import Any

from src.application.account_config import accounts_from_config
from src.application.analysis.contracts import (
    ALLOWED_MARKETS,
    AnalysisExportError,
    SNAPSHOT_SCHEMA_VERSION,
    canonical_json_sha256,
    format_utc_iso,
    is_valid_account_label,
)
from src.application.analysis.production_adapter import (
    ProductionAdapterConfig,
    ProductionModeBAdapter,
    ProductionModeBOutcome,
    ProductionTaskRequest,
    SandboxCleanupFn,
    SandboxExecutorFn,
)
from src.application.analysis.production_baseline import (
    PRODUCTION_DEFAULT_JOBS_HOST_ROOT,
    PRODUCTION_ENTRY_ENABLED_DEFAULT,
    PRODUCTION_MODE_B_UNIT_TEMPLATE_DEFAULT,
    ProductionAnalysisError,
    ProductionModeBUnitConfig,
    SandboxResourceLimits,
)
from src.application.analysis.uds_auth_proxy import UpstreamEndpointConfig
from src.application.analysis.weekly_export import WeeklyAnalysisExport, export_weekly_analysis_snapshot
from src.application.analysis_routing import PROMPT_NOT_OPEN_TEXT
from src.application.reports.store import get_run, list_runs
from src.application.secret_store.contracts import SecretBackendUnavailable
from src.application.secret_store.registry import LLM_DEEPSEEK_API_KEY, require_credential_spec
from src.infrastructure.io_utils import atomic_write_json, atomic_write_text
from src.infrastructure.secret_store.systemd_credentials import (
    DEFAULT_ENCRYPTED_STORE,
    MAX_SECRET_BYTES,
    SYSTEMD_CREDS_COMMAND,
    SystemdCredentialProvider,
)


ANALYSIS_REQUEST_SCHEMA_VERSION = "om.analysis.request.v1"
ANALYSIS_ENABLED_ENV = "OM_ANALYSIS_ENABLED"
DEFAULT_ANALYSIS_MODEL = "deepseek-chat"
DEFAULT_DEEPSEEK_HOST = "api.deepseek.com"
DEFAULT_DEEPSEEK_PATH = "/v1/chat/completions"
WEEKLY_ANALYSIS_GUIDANCE = (
    "Weekly input is host-validated and compactly aggregated. "
    "Base quantitative findings on outbound_package.snapshot.rejection_stats, "
    "candidate_summary.scope_summaries (per symbol and strategy_mode counts, rates, "
    "policy_boundaries, and reject_thresholds), symbols, and facts. "
    "Treat representative_samples as bounded diagnostic examples (check occurrence_count "
    "and candidate_summary.compaction), not an exhaustive contract list. "
    "Use snapshot_timeline, snapshots, rejection_stats.coverage, and gaps for completeness. "
    "Preserve run_id, kind, scope, and snapshot_sha256 exactly as provided in this task request."
)

_ACCOUNT_ALIAS_ORDER: tuple[str, ...] = ("account_a", "account_b")
_FALSE_VALUES = frozenset({"0", "false", "no", "off", "disabled"})
_TRUE_VALUES = frozenset({"1", "true", "yes", "on", "enabled"})


def is_analysis_enabled(
    *,
    environ: Mapping[str, str] | None = None,
    explicit: bool | None = None,
) -> bool:
    """Resolve whether live analysis is enabled (default-on via PRODUCTION_ENTRY_ENABLED_DEFAULT)."""
    if explicit is not None:
        return bool(explicit)
    env = os.environ if environ is None else environ
    raw = str(env.get(ANALYSIS_ENABLED_ENV) or "").strip().lower()
    if raw in _FALSE_VALUES:
        return False
    if raw in _TRUE_VALUES:
        return True
    return bool(PRODUCTION_ENTRY_ENABLED_DEFAULT)


def _validate_api_key_value(value: str | None) -> str | None:
    if not isinstance(value, str):
        return None
    cleaned = value.strip()
    if not cleaned or "\x00" in cleaned or "\r" in cleaned or "\n" in cleaned:
        return None
    if len(cleaned.encode("utf-8")) > MAX_SECRET_BYTES:
        return None
    return cleaned


def read_host_deepseek_api_key(
    *,
    environ: Mapping[str, str] | None = None,
    encrypted_store: str | Path = DEFAULT_ENCRYPTED_STORE,
    run_command: Callable[..., Any] = subprocess.run,
    allow_systemd_creds_decrypt: bool = True,
    geteuid: Callable[[], int] | None = None,
) -> str:
    """Read host DeepSeek API key in memory (never written to disk, sandbox, or logs).

    Resolution order:
    1. ``$CREDENTIALS_DIRECTORY/om-llm-deepseek-api-key`` (primary path for systemd services in both
       ``runtime-files`` and ``load-credential-encrypted`` modes).
    2. Controlled ``/usr/bin/systemd-creds decrypt /etc/credstore.encrypted/om-llm-deepseek-api-key -``
       (Linux root diagnostic/manual CLI invocation only; skipped for non-root users because
       ``/etc/credstore.encrypted`` is ``0700 root:root``).
    3. Explicit host environment fallback (``DEEPSEEK_API_KEY`` / ``OM_LLM_API_KEY``).
    """
    env = os.environ if environ is None else environ
    spec = require_credential_spec(LLM_DEEPSEEK_API_KEY)

    cred_dir = str(env.get("CREDENTIALS_DIRECTORY") or "").strip()
    if cred_dir:
        try:
            key = _validate_api_key_value(SystemdCredentialProvider(cred_dir).get(LLM_DEEPSEEK_API_KEY))
        except SecretBackendUnavailable:
            key = None
        if key:
            return key

    euid_fn = geteuid if geteuid is not None else getattr(os, "geteuid", None)
    is_root = callable(euid_fn) and int(euid_fn()) == 0
    if allow_systemd_creds_decrypt and sys.platform == "linux" and is_root:
        store_path = Path(encrypted_store)
        cred_path = store_path / spec.systemd_credential_id
        try:
            st = cred_path.lstat()
            is_regular = stat.S_ISREG(st.st_mode) and 0 < st.st_size <= MAX_SECRET_BYTES
        except OSError:
            is_regular = False
        if is_regular:
            try:
                completed = run_command(
                    [
                        SYSTEMD_CREDS_COMMAND,
                        "decrypt",
                        f"--name={spec.systemd_credential_id}",
                        str(cred_path),
                        "-",
                    ],
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.DEVNULL,
                    text=True,
                    timeout=5.0,
                    check=False,
                )
            except (OSError, subprocess.SubprocessError):
                completed = None
            if completed is not None and int(getattr(completed, "returncode", 1)) == 0:
                key = _validate_api_key_value(getattr(completed, "stdout", None))
                if key:
                    return key

    for env_name in ("DEEPSEEK_API_KEY", "OM_LLM_API_KEY"):
        key = _validate_api_key_value(env.get(env_name))
        if key:
            return key

    raise ProductionAnalysisError(
        "ANALYSIS_CREDENTIAL_MISSING",
        "DeepSeek API key is unavailable on host",
    )


def default_analysis_model(*, environ: Mapping[str, str] | None = None) -> str:
    env = os.environ if environ is None else environ
    raw = str(env.get("OM_ANALYSIS_MODEL") or "").strip()
    return raw or DEFAULT_ANALYSIS_MODEL


def build_default_production_adapter(
    *,
    environ: Mapping[str, str] | None = None,
    enabled: bool | None = None,
    model_id: str | None = None,
    wall_timeout_sec: float | None = None,
    credential_provider: Callable[[], str] | None = None,
    executor: SandboxExecutorFn | None = None,
    cleanup_executor: SandboxCleanupFn | None = None,
) -> ProductionModeBAdapter:
    """Build the lean Mode B production adapter using verified 1b-0 defaults."""
    env = os.environ if environ is None else environ
    selected_model = str(model_id or default_analysis_model(environ=env)).strip() or DEFAULT_ANALYSIS_MODEL
    jobs_root = str(env.get("OM_ANALYSIS_JOBS_DIR") or "").strip() or PRODUCTION_DEFAULT_JOBS_HOST_ROOT
    codex_bin = str(env.get("OM_ANALYSIS_CODEX_BIN") or "").strip() or None
    unit_template = str(env.get("OM_ANALYSIS_UNIT_TEMPLATE") or "").strip() or PRODUCTION_MODE_B_UNIT_TEMPLATE_DEFAULT

    python_override = str(env.get("OM_ANALYSIS_PYTHON_BIN") or "").strip()
    if python_override and python_override != "/usr/bin/python3":
        raise ProductionAnalysisError("ANALYSIS_PYTHON_REQUIRES_UNIT_INSTALL",
                                      "Python changes require rendering and installing the systemd unit")

    limits = SandboxResourceLimits(
        file_max="32M",
        memory_high="768M",
        memory_max="1G",
        cpu_quota="100%",
        tasks_max=64,
    )
    unit_config = ProductionModeBUnitConfig(
        limits=limits,
        jobs_host_root=jobs_root,
        unit_template=unit_template,
    )
    upstream = UpstreamEndpointConfig(
        provider_protocol="deepseek_chat_completions",
        host=DEFAULT_DEEPSEEK_HOST,
        path=DEFAULT_DEEPSEEK_PATH,
    )
    cfg_kwargs: dict[str, Any] = {
        "unit_config": unit_config,
        "codex_bin": codex_bin,
        "upstream": upstream,
        "allowed_models": frozenset({selected_model}),
        "jobs_dir": Path(jobs_root),
        "enabled": is_analysis_enabled(environ=env, explicit=enabled),
        "unit_template": unit_template,
    }
    if wall_timeout_sec is not None:
        cfg_kwargs["wall_timeout_sec"] = float(wall_timeout_sec)
    config = ProductionAdapterConfig(**cfg_kwargs)
    provider = credential_provider or (lambda: read_host_deepseek_api_key(environ=env))
    return ProductionModeBAdapter(
        config,
        credential_provider=provider,
        executor=executor,
        cleanup_executor=cleanup_executor,
    )


def build_prompt_analysis_request(
    *,
    question: str,
    market: str = "US",
    account_alias: str = "account_a",
    model_id: str | None = None,
    run_id: str | None = None,
    as_of_utc: str | None = None,
    real_account_labels: Sequence[str] = (),
) -> ProductionTaskRequest:
    """Wrap a private /prompt question into a standard om.analysis.request.v1 task request."""
    cleaned_question = str(question or "").strip()
    if not cleaned_question:
        raise ProductionAnalysisError("INVALID_PROMPT_QUESTION", "prompt question must be non-empty")
    normalized_market = str(market or "US").strip().upper()
    if normalized_market not in ALLOWED_MARKETS:
        normalized_market = "US"
    task_run_id = run_id or secrets.token_hex(16)
    as_of = as_of_utc or format_utc_iso(datetime.now(timezone.utc))
    scope = {
        "account_alias": account_alias,
        "market": normalized_market,
        "as_of": as_of,
        "schema_version": SNAPSHOT_SCHEMA_VERSION,
    }
    snapshot_body = {
        "kind": "instant",
        "scope": scope,
        "question": cleaned_question,
    }
    snapshot_sha256 = canonical_json_sha256(snapshot_body)
    input_payload = {
        "schema_version": ANALYSIS_REQUEST_SCHEMA_VERSION,
        "run_id": task_run_id,
        "kind": "instant",
        "scope": scope,
        "snapshot_sha256": snapshot_sha256,
        "question": cleaned_question,
    }
    selected_model = str(model_id or default_analysis_model()).strip() or DEFAULT_ANALYSIS_MODEL
    return ProductionTaskRequest(
        run_id=task_run_id,
        kind="instant",
        scope=scope,
        snapshot_sha256=snapshot_sha256,
        input_payload=input_payload,
        model_id=selected_model,
        real_account_labels=tuple(str(item) for item in real_account_labels if str(item).strip()),
    )


def build_weekly_analysis_request(
    *,
    exported: WeeklyAnalysisExport,
    model_id: str | None = None,
    run_id: str | None = None,
    real_account_labels: Sequence[str] = (),
) -> ProductionTaskRequest:
    """Wrap a host-aggregated WeeklyAnalysisExport into a standard om.analysis.request.v1 task request."""
    task_run_id = run_id or secrets.token_hex(16)
    scope = dict(exported.snapshot["scope"])
    input_payload = {
        "schema_version": ANALYSIS_REQUEST_SCHEMA_VERSION,
        "run_id": task_run_id,
        "kind": "weekly",
        "scope": scope,
        "snapshot_sha256": exported.snapshot_sha256,
        "analysis_guidance": WEEKLY_ANALYSIS_GUIDANCE,
        "outbound_package": exported.outbound_package,
    }
    selected_model = str(model_id or default_analysis_model()).strip() or DEFAULT_ANALYSIS_MODEL
    return ProductionTaskRequest(
        run_id=task_run_id,
        kind="weekly",
        scope=scope,
        snapshot_sha256=exported.snapshot_sha256,
        input_payload=input_payload,
        model_id=selected_model,
        real_account_labels=tuple(str(item) for item in real_account_labels if str(item).strip()),
    )


def render_analysis_result_for_mobile(
    result_payload: Mapping[str, Any],
    *,
    max_chars: int = 1800,
) -> str:
    """Render validated om.analysis.result.v1 into concise mobile-friendly plain text."""
    lines: list[str] = []
    summary = str(result_payload.get("summary") or "").strip()
    if summary:
        lines.append(summary)

    findings = result_payload.get("findings")
    if isinstance(findings, list) and findings:
        lines.append("")
        lines.append("要点：")
        for item in findings[:6]:
            if not isinstance(item, Mapping):
                continue
            topic = str(item.get("topic") or "").strip()
            interp = str(item.get("interpretation") or "").strip()
            if topic and interp:
                lines.append(f"- {topic}：{interp}")
            elif interp:
                lines.append(f"- {interp}")

    risks = result_payload.get("risks")
    if isinstance(risks, list) and risks:
        lines.append("")
        lines.append("风险：")
        for item in risks[:4]:
            if isinstance(item, Mapping) and str(item.get("text") or "").strip():
                lines.append(f"- {str(item['text']).strip()}")

    limitations = result_payload.get("limitations")
    if isinstance(limitations, list) and limitations:
        lines.append("")
        lines.append("说明：")
        for item in limitations[:4]:
            if isinstance(item, Mapping) and str(item.get("text") or "").strip():
                lines.append(f"- {str(item['text']).strip()}")

    rendered = "\n".join(lines).strip() or "分析已完成，但未返回可展示摘要。"
    if max_chars > 0 and len(rendered) > max_chars:
        rendered = rendered[: max(0, max_chars - 12)].rstrip() + "\n...(内容已截断)"
    return rendered


def format_analysis_failure_message(reason_code: str) -> str:
    """Return a clear, credential-free user-facing degradation message for analysis failures."""
    code = str(reason_code or "ANALYSIS_FAILED").strip() or "ANALYSIS_FAILED"
    if code == "PRODUCTION_ENTRY_DISABLED":
        return PROMPT_NOT_OPEN_TEXT
    if code == "ADAPTER_RUN_CANCELLED":
        return "分析已取消。"
    if code in {"ANALYSIS_CREDENTIAL_MISSING", "PROXY_CREDENTIAL_UNAVAILABLE", "PROXY_CREDENTIAL_INVALID"}:
        return "分析未执行：宿主机未就绪 DeepSeek 凭据，请检查凭据配置后重试。"
    if code == "ADAPTER_SANDBOX_TIMEOUT":
        return "分析超时未完成，请稍后重试或简化问题。"
    if code == "ADAPTER_NON_LINUX_HOST":
        return "分析未执行：当前宿主机不是 Linux systemd 沙箱环境。"
    if code == "ADAPTER_SANDBOX_GID_MISMATCH":
        return "分析未执行：宿主机任务目录属组未对齐沙箱组（ADAPTER_SANDBOX_GID_MISMATCH），请检查部署用户属组并重启服务。"
    if code == "ADAPTER_RESULT_PERMISSION_DENIED":
        return "分析执行失败：宿主机无权读取沙箱输出（ADAPTER_RESULT_PERMISSION_DENIED），请检查沙箱 UMask=0007 与属组配置。"
    if code == "EGRESS_FORBIDDEN_LITERAL":
        return "分析未执行：请求或结果包含真实账户名，请去掉具体账户名后重试。"
    return f"分析执行失败（{code}），未生成有效结论，请稍后重试。"


@dataclass(frozen=True)
class PromptAnalysisOutcome:
    """Result of executing one private /prompt analysis request."""

    ok: bool
    status: str
    reason_code: str
    response_text: str
    run_id: str | None = None
    result_payload: dict[str, Any] | None = None
    audit: dict[str, Any] | None = None


def run_prompt_analysis(
    *,
    question: str,
    market: str = "US",
    account_alias: str = "account_a",
    real_account_labels: Sequence[str] = (),
    run_id: str | None = None,
    wall_timeout_sec: float | None = None,
    cancel_event: threading.Event | None = None,
    cancel_check: Callable[[], bool] | None = None,
    enabled: bool | None = None,
    adapter: ProductionModeBAdapter | None = None,
    model_id: str | None = None,
    environ: Mapping[str, str] | None = None,
    max_reply_chars: int = 1800,
) -> PromptAnalysisOutcome:
    """Execute one private /prompt question through Mode B adapter with clear degradation."""
    if not is_analysis_enabled(environ=environ, explicit=enabled):
        return PromptAnalysisOutcome(
            ok=True,
            status="not_open",
            reason_code="PRODUCTION_ENTRY_DISABLED",
            response_text=PROMPT_NOT_OPEN_TEXT,
        )

    effective_model = model_id
    if adapter is not None and effective_model is None:
        effective_model = sorted(adapter.config.allowed_models)[0]
    try:
        task_req = build_prompt_analysis_request(
            question=question,
            market=market,
            account_alias=account_alias,
            model_id=effective_model or default_analysis_model(environ=environ),
            run_id=run_id,
            real_account_labels=real_account_labels,
        )
    except ProductionAnalysisError as exc:
        return PromptAnalysisOutcome(
            ok=False,
            status="failed",
            reason_code=exc.code,
            response_text=format_analysis_failure_message(exc.code),
        )

    if adapter is None:
        # Fail fast before creating sandbox directories if host credentials are missing.
        try:
            read_host_deepseek_api_key(environ=environ)
        except ProductionAnalysisError as exc:
            return PromptAnalysisOutcome(
                ok=False,
                status="failed",
                reason_code=exc.code,
                response_text=format_analysis_failure_message(exc.code),
                run_id=task_req.run_id,
            )
        try:
            live_adapter = build_default_production_adapter(
                environ=environ,
                enabled=True,
                model_id=task_req.model_id,
                wall_timeout_sec=wall_timeout_sec,
            )
        except ProductionAnalysisError as exc:
            return PromptAnalysisOutcome(
                ok=False,
                status="failed",
                reason_code=exc.code,
                response_text=format_analysis_failure_message(exc.code),
                run_id=task_req.run_id,
            )
    else:
        live_adapter = adapter

    outcome: ProductionModeBOutcome = live_adapter.run_single_task(
        task_req,
        cancel_event=cancel_event,
        cancel_check=cancel_check,
    )
    audit_dict = outcome.audit.to_dict()
    if outcome.reason_code == "PRODUCTION_ENTRY_DISABLED":
        return PromptAnalysisOutcome(
            ok=True,
            status="not_open",
            reason_code=outcome.reason_code,
            response_text=PROMPT_NOT_OPEN_TEXT,
            run_id=task_req.run_id,
            audit=audit_dict,
        )
    if outcome.reason_code == "ADAPTER_RUN_CANCELLED":
        return PromptAnalysisOutcome(
            ok=False,
            status="cancelled",
            reason_code=outcome.reason_code,
            response_text=format_analysis_failure_message(outcome.reason_code),
            run_id=task_req.run_id,
            audit=audit_dict,
        )
    if not outcome.ok or not isinstance(outcome.result_payload, dict):
        return PromptAnalysisOutcome(
            ok=False,
            status="failed",
            reason_code=outcome.reason_code,
            response_text=format_analysis_failure_message(outcome.reason_code),
            run_id=task_req.run_id,
            audit=audit_dict,
        )
    return PromptAnalysisOutcome(
        ok=True,
        status="completed",
        reason_code="OK",
        response_text=render_analysis_result_for_mobile(outcome.result_payload, max_chars=max_reply_chars),
        run_id=task_req.run_id,
        result_payload=outcome.result_payload,
        audit=audit_dict,
    )


def _discover_accounts_for_market(
    *,
    runtime_root: Path,
    market: str,
    evidence_payload: Mapping[str, Any] | None,
) -> tuple[list[str], bool]:
    """Return (all_accounts, is_synthetic_default) without silently truncating accounts."""
    found: list[str] = []
    seen: set[str] = set()

    def _add(raw: Any) -> None:
        label = str(raw or "").strip().lower()
        if label and is_valid_account_label(label) and label not in seen:
            seen.add(label)
            found.append(label)

    config_file = runtime_root / f"config.{market.lower()}.json"
    if config_file.is_file():
        try:
            cfg = json.loads(config_file.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            cfg = None
        if isinstance(cfg, dict):
            for acct in accounts_from_config(cfg, fallback=()):
                _add(acct)

    if isinstance(evidence_payload, Mapping):
        snapshots = evidence_payload.get("snapshots")
        if isinstance(snapshots, list):
            for snap in snapshots:
                if isinstance(snap, Mapping) and str(snap.get("market") or "").upper() == market:
                    _add(snap.get("account"))

    if not found:
        return ["default"], True
    return found, False


def render_weekly_analysis_markdown(report: Mapping[str, Any]) -> str:
    """Render saved weekly analysis results into concise Markdown."""
    lines = [
        f"# 周报 AI 分析（source_run_id: {report.get('source_run_id') or '-'}）",
        "",
        f"- 状态：{report.get('status') or 'unknown'}",
        f"- 原因：{report.get('reason_code') or 'OK'}",
    ]
    items = report.get("items")
    if isinstance(items, list) and items:
        for item in items:
            if not isinstance(item, Mapping):
                continue
            market = item.get("market") or "-"
            account_alias = item.get("account_alias") or "-"
            lines.append("")
            lines.append(f"## {market} / {account_alias}")
            if item.get("ok") and isinstance(item.get("result"), Mapping):
                lines.append(render_analysis_result_for_mobile(item["result"], max_chars=4000))
            else:
                lines.append(str(item.get("message") or format_analysis_failure_message(str(item.get("reason_code") or ""))))
    elif report.get("message"):
        lines.extend(["", str(report["message"])])
    return "\n".join(lines).rstrip() + "\n"


def run_weekly_analysis(
    *,
    runtime_root: str | Path,
    source_run_id: str | None = None,
    markets: Sequence[str] | None = None,
    accounts: Sequence[str] | None = None,
    require_delivered: bool = False,
    enabled: bool | None = None,
    adapter: ProductionModeBAdapter | None = None,
    model_id: str | None = None,
    environ: Mapping[str, str] | None = None,
    save_artifacts: bool = True,
) -> dict[str, Any]:
    """Run weekly_export -> ProductionModeBAdapter for a completed config_review run.

    Hard protection: never modifies or rolls back report.json / candidate_evidence.json / run.json;
    optional AI artifacts are written under ``<run_dir>/analysis/`` only.
    """
    runtime_dir = Path(runtime_root).expanduser().resolve()
    if not is_analysis_enabled(environ=environ, explicit=enabled):
        return {
            "ok": True,
            "status": "skipped",
            "reason_code": "PRODUCTION_ENTRY_DISABLED",
            "message": "周报 AI 分析已显式关闭，已跳过。",
            "source_run_id": source_run_id,
            "items": [],
        }

    resolved_run_id = source_run_id
    if not resolved_run_id:
        runs = list_runs(runtime_dir, "config_review", limit=20)
        succeeded = next((r for r in runs if r.get("status") == "succeeded"), None)
        if succeeded is None:
            return {
                "ok": False,
                "status": "failed",
                "reason_code": "SOURCE_RUN_NOT_FOUND",
                "message": "未找到已成功的 config_review 周报运行记录。",
                "source_run_id": None,
                "items": [],
            }
        resolved_run_id = str(succeeded["run_id"])

    try:
        run_view = get_run(runtime_dir, "config_review", resolved_run_id)
    except Exception as exc:
        return {
            "ok": False,
            "status": "failed",
            "reason_code": "SOURCE_RUN_NOT_FOUND",
            "message": f"无法读取周报运行记录（{type(exc).__name__}）。",
            "source_run_id": resolved_run_id,
            "items": [],
        }

    run_dir = Path(str(run_view["run_dir"]))
    try:
        report_payload = json.loads((run_dir / "report.json").read_text(encoding="utf-8"))
        evidence_payload = json.loads((run_dir / "candidate_evidence.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {
            "ok": False,
            "status": "failed",
            "reason_code": "SOURCE_ARTIFACTS_UNREADABLE",
            "message": "周报主产物不可读，未执行 AI 分析。",
            "source_run_id": resolved_run_id,
            "items": [],
        }

    selected_markets: list[str] = []
    if markets:
        for item in markets:
            mkt = str(item or "").strip().upper()
            if mkt in ALLOWED_MARKETS and mkt not in selected_markets:
                selected_markets.append(mkt)
    else:
        for entry in report_payload.get("markets") or []:
            if isinstance(entry, Mapping):
                mkt = str(entry.get("market") or "").strip().upper()
                if mkt in ALLOWED_MARKETS and mkt not in selected_markets:
                    selected_markets.append(mkt)

    if not selected_markets:
        return {
            "ok": False,
            "status": "failed",
            "reason_code": "REPORT_MARKET_MISSING",
            "message": "周报未包含可分析的市场（US/HK）。",
            "source_run_id": resolved_run_id,
            "items": [],
        }

    effective_model = model_id
    if adapter is not None and effective_model is None:
        effective_model = sorted(adapter.config.allowed_models)[0]
    effective_model = str(effective_model or default_analysis_model(environ=environ)).strip() or DEFAULT_ANALYSIS_MODEL

    if adapter is None:
        try:
            read_host_deepseek_api_key(environ=environ)
        except ProductionAnalysisError as exc:
            return {
                "ok": False,
                "status": "failed",
                "reason_code": exc.code,
                "message": format_analysis_failure_message(exc.code),
                "source_run_id": resolved_run_id,
                "items": [],
            }
        try:
            live_adapter = build_default_production_adapter(
                environ=environ,
                enabled=True,
                model_id=effective_model,
            )
        except ProductionAnalysisError as exc:
            return {
                "ok": False,
                "status": "failed",
                "reason_code": exc.code,
                "message": format_analysis_failure_message(exc.code),
                "source_run_id": resolved_run_id,
                "items": [],
            }
    else:
        live_adapter = adapter

    items: list[dict[str, Any]] = []
    any_failed = False
    first_error_code = "OK"

    for market in selected_markets:
        if accounts:
            market_accounts = [str(a).strip().lower() for a in accounts if str(a).strip()]
            is_synthetic_default = False
        else:
            market_accounts, is_synthetic_default = _discover_accounts_for_market(
                runtime_root=runtime_dir,
                market=market,
                evidence_payload=evidence_payload,
            )
        forbidden_account_labels = () if is_synthetic_default else tuple(market_accounts)
        for idx, real_account in enumerate(market_accounts):
            if idx >= len(_ACCOUNT_ALIAS_ORDER):
                any_failed = True
                if first_error_code == "OK":
                    first_error_code = "ACCOUNT_ALIAS_CAPACITY_EXCEEDED"
                items.append(
                    {
                        "ok": False,
                        "market": market,
                        "account_alias": f"unmapped_{idx + 1}",
                        "reason_code": "ACCOUNT_ALIAS_CAPACITY_EXCEEDED",
                        "message": f"市场 {market} 账户数量超出别名容量上限（最多支持 {len(_ACCOUNT_ALIAS_ORDER)} 个账户），已显式跳过超出账户。",
                    }
                )
                continue
            alias = _ACCOUNT_ALIAS_ORDER[idx]
            other_accounts = tuple(acct for acct in market_accounts if acct != real_account)
            try:
                exported = export_weekly_analysis_snapshot(
                    runtime_root=runtime_dir,
                    source_run_id=resolved_run_id,
                    market=market,
                    account_alias=alias,
                    real_account=real_account,
                    known_other_accounts=other_accounts,
                    require_delivered=require_delivered,
                )
            except AnalysisExportError as exc:
                any_failed = True
                if first_error_code == "OK":
                    first_error_code = exc.code
                items.append(
                    {
                        "ok": False,
                        "market": market,
                        "account_alias": alias,
                        "reason_code": exc.code,
                        "message": f"周报数据导出失败（{exc.code}）。",
                    }
                )
                continue

            req = build_weekly_analysis_request(
                exported=exported,
                model_id=effective_model,
                real_account_labels=forbidden_account_labels,
            )
            task_run_id = req.run_id
            outcome = live_adapter.run_single_task(req)
            if outcome.ok and isinstance(outcome.result_payload, dict):
                items.append(
                    {
                        "ok": True,
                        "market": market,
                        "account_alias": alias,
                        "run_id": task_run_id,
                        "reason_code": "OK",
                        "summary_text": render_analysis_result_for_mobile(outcome.result_payload),
                        "result": outcome.result_payload,
                        "audit": outcome.audit.to_dict(),
                    }
                )
            else:
                any_failed = True
                if first_error_code == "OK":
                    first_error_code = outcome.reason_code
                items.append(
                    {
                        "ok": False,
                        "market": market,
                        "account_alias": alias,
                        "run_id": task_run_id,
                        "reason_code": outcome.reason_code,
                        "message": format_analysis_failure_message(outcome.reason_code),
                        "audit": outcome.audit.to_dict(),
                    }
                )

    succeeded_count = sum(1 for item in items if item.get("ok"))
    if succeeded_count == len(items) and items:
        status = "succeeded"
        reason_code = "OK"
        message = f"已完成 {succeeded_count} 项周报 AI 分析。"
    elif succeeded_count > 0:
        status = "partial"
        reason_code = first_error_code
        message = f"周报 AI 分析部分完成（成功 {succeeded_count}/{len(items)}，首个失败码 {first_error_code}）。"
    else:
        status = "failed"
        reason_code = first_error_code if first_error_code != "OK" else "ANALYSIS_FAILED"
        message = format_analysis_failure_message(reason_code)

    result: dict[str, Any] = {
        "ok": not any_failed and bool(items),
        "status": status,
        "reason_code": reason_code,
        "message": message,
        "source_run_id": resolved_run_id,
        "generated_at_utc": format_utc_iso(datetime.now(timezone.utc)),
        "items": items,
    }

    if save_artifacts:
        analysis_dir = run_dir / "analysis"
        try:
            analysis_dir.mkdir(parents=True, exist_ok=True)
            json_path = analysis_dir / "weekly_analysis.json"
            md_path = analysis_dir / "weekly_analysis.md"
            atomic_write_json(json_path, result)
            atomic_write_text(md_path, render_weekly_analysis_markdown(result), encoding="utf-8")
            result["artifacts"] = {
                "json": str(json_path),
                "markdown": str(md_path),
            }
        except OSError as exc:
            result["artifact_write_error"] = type(exc).__name__

    return result


__all__ = [
    "ANALYSIS_ENABLED_ENV",
    "ANALYSIS_REQUEST_SCHEMA_VERSION",
    "DEFAULT_ANALYSIS_MODEL",
    "DEFAULT_DEEPSEEK_HOST",
    "DEFAULT_DEEPSEEK_PATH",
    "PromptAnalysisOutcome",
    "WEEKLY_ANALYSIS_GUIDANCE",
    "build_default_production_adapter",
    "build_prompt_analysis_request",
    "build_weekly_analysis_request",
    "default_analysis_model",
    "format_analysis_failure_message",
    "is_analysis_enabled",
    "read_host_deepseek_api_key",
    "render_analysis_result_for_mobile",
    "render_weekly_analysis_markdown",
    "run_prompt_analysis",
    "run_weekly_analysis",
]
