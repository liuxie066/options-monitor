from __future__ import annotations

import subprocess
import os
import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable

from src.application.account_config import accounts_from_config_path
from src.application.system_alerts import report_system_failure, retire_system_failure
from src.application.trades.account_mapping import resolve_trade_intake_config
from src.application.trades.listener_watchdog import check_source
from src.infrastructure.io_utils import read_json
from src.infrastructure.run_log import create_run_id

# The intake writes its status file once per work-loop iteration, so the
# no-heartbeat window has to cover one iteration. Measured on production
# 2026-09-24 over 16h of audit records (n=163 lx / 166 sy), from the interval
# between consecutive `backfill_check_finished` records, which land at the end of
# an iteration: 331s at p50, 424s at p90, and 583s at worst. 1200s is ~2x that
# worst case, so a healthy intake stays silent while a hung one is still caught
# within ~21 minutes. Re-measure when the loop's work changes — a longer backfill
# lookback, a slower broker, or a new per-iteration stage all widen the cycle.
_HEARTBEAT_STALE_SECONDS = 1200

def alert_failed_service(*, unit: str, market: str, config_path: str, runtime_root: str | Path) -> int:
    if unit == "options-monitor-trade-intake.service":
        return check_trade_intake_heartbeat(unit=unit, market=market, config_path=config_path,
                                            runtime_root=runtime_root, unit_active_fn=lambda _unit: False)
    config_file = Path(config_path)
    config = read_json(config_file, {})
    if not isinstance(config, dict) or not config:
        print("<3>SERVICE_FAILURE_ALERT_CONFIG_UNAVAILABLE")
        return 1
    try:
        accounts = accounts_from_config_path(config_file, fallback=()) or ["-"]
    except Exception:
        accounts = ["-"]
    base = Path(runtime_root)
    pending = read_json(base / "output_shared" / "state" / "opend_phone_verify_pending.json", {})
    login_state = "phone_verify_pending" if isinstance(pending, dict) and pending.get("pending") else "unknown"
    run_id = create_run_id()
    now = datetime.now(timezone.utc).isoformat()
    reason_by_account: dict[str, str] = {}
    try:
        intake = resolve_trade_intake_config(config)
        for source in intake.get("sources") or []:
            status_path = Path(source["status_path"])
            if not status_path.is_absolute():
                status_path = base / status_path
            status = read_json(status_path, {})
            if isinstance(status, dict) and status.get("status") == "blocked":
                reason = str(status.get("reason_code") or status.get("error_code") or "").strip()
                if reason:
                    reason_by_account[str(source.get("account") or "")] = reason
    except (KeyError, TypeError, ValueError):
        pass
    results = []
    for account in accounts:
        try:
            results.append(report_system_failure(
                base=base, config=config, unit=unit, market=market, account=account,
                failure_code=reason_by_account.get(account, "SERVICE_TERMINAL_FAILURE"), stage="unit_failed", run_id=run_id,
                rc=-1, first_error_at=now, opend_login_state=login_state,
            ))
        except Exception:
            print("<3>SERVICE_ALERT_INFRA_FAILED")
            return 1
    if all(item in {"confirmed", "suppressed"} for item in results):
        return 0
    print("<3>SERVICE_FAILURE_ALERT_UNCONFIRMED " + ",".join(results))
    return 1


def check_trade_intake_heartbeat(
    *, unit: str, market: str, config_path: str, runtime_root: str | Path,
    unit_active_fn: Callable[[str], bool] | None = None,
    now: datetime | None = None,
) -> int:
    config = read_json(Path(config_path), {})
    if not isinstance(config, dict) or not config:
        print("<3>INTAKE_HEARTBEAT_CONFIG_UNAVAILABLE")
        return 1
    base = Path(runtime_root)
    try:
        sources = [source for source in resolve_trade_intake_config(config).get("sources") or []
                   if source.get("enabled", True)]
        if not sources:
            raise ValueError("no enabled trade intake sources")
        service_started_at = None
        if unit_active_fn is not None:
            active = unit_active_fn(unit)
        else:
            result = subprocess.run(["systemctl", "show", unit, "--property=ActiveState",
                                     "--property=ExecMainStartTimestamp"], capture_output=True, text=True, timeout=5,
                                    env={**os.environ, "TZ": "UTC", "LC_ALL": "C"})
            properties = dict(line.split("=", 1) for line in result.stdout.splitlines() if "=" in line)
            label = properties.get("ActiveState") if result.returncode == 0 else None
            active = True if label in {"active", "activating"} else False if label in {"inactive", "failed"} else None
            raw_started = properties.get("ExecMainStartTimestamp", "")
            if raw_started:
                try:
                    local = datetime.strptime(raw_started.rsplit(" ", 1)[0], "%a %Y-%m-%d %H:%M:%S")
                    service_started_at = local.replace(tzinfo=timezone.utc)
                except ValueError:
                    active = None
        checked_at = now or datetime.now(timezone.utc)
        results: list[str] = []
        # Retire the old capacity incidents without claiming the disk recovered.
        for threshold in (85, 90):
            retire_system_failure(
                base=base, unit="options-monitor-root-disk",
                market="host", account="system", failure_code=f"ROOT_DISK_USAGE_{threshold}",
                stage="disk_capacity",
            )
        for source in sources:
            status_path = Path(source["status_path"])
            if not status_path.is_absolute():
                status_path = base / status_path
            missing = False
            try:
                status = json.loads(status_path.read_text(encoding="utf-8"))
            except FileNotFoundError:
                status, missing = {}, True
            except (OSError, ValueError):
                status = {}
            status = status if isinstance(status, dict) else {}
            account = str(source.get("account") or "").strip().lower()
            results.append(check_source(base=base, config=config, unit=unit, market=market, source=source,
                                        status=status, active=active, now=checked_at,
                                        service_started_at=service_started_at, status_missing=missing))
        if all(result in {"confirmed", "suppressed", "no_incident"} for result in results):
            return 0
        print("<3>INTAKE_HEARTBEAT_ALERT_UNCONFIRMED")
        return 1
    except Exception as error:
        # Name the cause: an internal error here used to surface as a bare
        # "infrastructure failure", which reads like the monitored system's fault.
        print(f"<3>INTAKE_HEARTBEAT_ALERT_INFRA_FAILED error={error!r}")
        return 1
