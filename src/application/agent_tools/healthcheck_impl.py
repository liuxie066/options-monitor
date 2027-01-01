from __future__ import annotations

from contextlib import closing
import importlib
import sqlite3
from pathlib import Path
from typing import Any, Callable

from domain.domain.multi_tick import FEISHU_APP_NOTIFICATION_PROVIDER, normalize_notification_provider
from src.application.account_config import resolve_configured_accounts
from src.application.agent_tool_config import repo_base
from src.application.agent_tool_contracts import AgentToolError
from src.application.inbound_audit_paths import default_audit_db_path
from src.application.channels.status import build_channel_status
from src.application.environment_status import build_effective_env_with_status
from src.application.secret_store.contracts import SecretError
from src.application.wheel.runtime_readiness import build_wheel_activation_readiness
from src.application.ledger.api import ledger_store_payload
from src.application.runtime_config_freshness import infer_runtime_config_market
from src.application.secret_resolver import (
    resolve_feishu_bot_config,
)
from src.application.service_deploy import load_service_profile, service_status_from_profile
from src.application.payload_helpers import as_dict as _dict
from src.application import plugin_runtime


def _quote_probe_message(probe: dict[str, Any], *, ready: bool) -> str:
    watchdog = _dict(probe.get("watchdog"))
    explicit = str(probe.get("message") or "").strip()
    if ready:
        return explicit or str(watchdog.get("message") or "OpenD quote readiness passed")
    if explicit:
        return explicit
    sdk = _dict(probe.get("sdk"))
    if sdk and not bool(sdk.get("ok")):
        return "Futu SDK is unavailable"
    if probe.get("watchdog_ok") is False or watchdog.get("ok") is False:
        return str(
            watchdog.get("error")
            or watchdog.get("message")
            or probe.get("error_code")
            or "OpenD quote readiness failed"
        )
    if probe.get("required_fields_ok") is False:
        rows = _dict(probe.get("required_fields")).get("results") or []
        reasons = []
        for row in rows:
            if not isinstance(row, dict) or row.get("ok"):
                continue
            missing = row.get("missing_snapshot_cols") or []
            observation = _dict(row.get("underlier_observation"))
            if missing:
                reason = "required option fields unavailable: " + ", ".join(missing)
            elif row.get("option_fields_ok") is True and row.get("scan_prerequisites_ok") is False:
                reason = "opening prerequisites unavailable: " + str(
                    observation.get("reason_code") or observation.get("status") or "unknown"
                )
            else:
                reason = "required option fields or opening prerequisites unavailable"
            reasons.append(f"{row.get('symbol') or 'unknown'}: {reason}")
        if reasons:
            return "OpenD quote readiness failed: " + "; ".join(reasons)
        return "OpenD quote required option fields are unavailable"
    return str(probe.get("error_code") or "OpenD quote readiness failed")


def _agent_tool_mode(definition: Any, *, write_enabled: bool) -> str:
    capabilities = set(definition.capabilities)
    if definition.requires_confirm and "release_metadata" in capabilities:
        return "write_preview_default"
    if definition.requires_confirm and "config_write" in capabilities:
        return "write" if write_enabled else "read_preview_only"
    if definition.is_pure_read():
        return "read"
    if definition.read_only and definition.side_effects:
        return "read_with_local_cache"
    return definition.resolved_risk_level()


def _agent_tool_availability(*, write_enabled: bool) -> dict[str, dict[str, Any]]:
    registry = importlib.import_module("src.application.agent_tool_registry")
    return {
        definition.name: {"available": True, "mode": _agent_tool_mode(definition, write_enabled=write_enabled)}
        for definition in registry.AGENT_TOOL_DEFINITIONS
    }


def run_healthcheck_tool(
    payload: dict[str, Any],
    *,
    load_runtime_config: Callable[..., tuple[Any, dict[str, Any]]],
    validate_runtime_config: Callable[..., Any],
    normalize_accounts: Callable[..., list[str]],
    accounts_from_config: Callable[..., list[str]],
    resolve_data_config_ref: Callable[[dict[str, Any], dict[str, Any]], str | None],
    resolve_public_data_config_path: Callable[[dict[str, Any], dict[str, Any]], Any],
    read_json_object_or_empty: Callable[[Any], dict[str, Any]],
    mask_path: Callable[[Any], str],
    list_account_config_views: Callable[[dict[str, Any]], list[Any]],
    mask_account_id: Callable[[Any], str],
    infer_futu_portfolio_settings: Callable[..., dict[str, Any]],
    load_option_positions_repo: Callable[[Any], Any],
    run_futu_doctor: Callable[..., dict[str, Any]],
    write_tools_enabled: Callable[[], bool],
    resolve_account_broker_binding_sets: Callable[..., dict[str, Any]],
    resolve_futu_quote_route: Callable[..., Any],
    build_ready_futu_broker_gateway: Callable[..., Any],
) -> tuple[dict[str, Any], list[str], dict[str, Any]]:
    del load_option_positions_repo
    config_path, cfg = load_runtime_config(
        config_key=payload.get("config_key"),
        config_path=payload.get("config_path"),
    )
    validate_runtime_config(cfg, allow_empty_symbols=True)
    configured_accounts = accounts_from_config(cfg)
    accounts = normalize_accounts(payload.get("accounts"), fallback=tuple(configured_accounts))
    try:
        accounts = resolve_configured_accounts({"accounts": configured_accounts}, accounts)
    except ValueError as exc:
        raise AgentToolError(code="INPUT_ERROR", message=str(exc)) from exc

    warnings: list[str] = []
    effective_env, environment = build_effective_env_with_status(
        env_file=payload.get("env_file"),
        mask_path=mask_path,
    )
    warnings.extend(str(item) for item in effective_env.warnings)
    credential_context_available = bool(
        _dict(_dict(environment.get("secret_credentials")).get("summary")).get("ok")
    )
    checks: list[dict[str, Any]] = []
    checks.append({"name": "runtime_config", "status": "ok", "message": "config validation passed"})

    market_plugin = "market-" + str(_dict(cfg.get("market_data")).get("provider", "opend"))
    market_installed = plugin_runtime.plugin_installed(market_plugin)
    checks.append({
        "name": "market_plugin", "status": "ok" if market_installed else "error",
        "message": (f"market plugin available: {market_plugin}" if market_installed else
                    f"required built-in market capability unavailable: {market_plugin}; run om plugins list"),
        "value": {"plugin_id": market_plugin, "installed": market_installed},
    })

    checks.append(
        {
            "name": "accounts",
            "status": "ok",
            "message": f"resolved {len(accounts)} account(s)",
            "value": accounts,
        }
    )

    portfolio_cfg = _dict(cfg.get("portfolio"))
    data_config_ref = resolve_data_config_ref(payload, portfolio_cfg)
    data_config_path = resolve_public_data_config_path(payload, portfolio_cfg)
    if data_config_path.exists():
        checks.append(
            {
                "name": "data_config",
                "status": "ok",
                "message": ("portfolio.data_config found" if data_config_ref else "portfolio runtime data config found"),
                "value": mask_path(data_config_path),
            }
        )
    else:
        status = "error" if data_config_ref else "ok"
        message = (
            "portfolio.data_config missing"
            if data_config_ref
            else "portfolio.data_config not configured; using runtime-root ledger defaults"
        )
        checks.append(
            {
                "name": "data_config",
                "status": status,
                "message": message,
            }
        )
        if data_config_ref:
            warnings.append("Configured portfolio.data_config is missing.")

    symbol_names = {
        str(item.get("symbol") or "").strip().upper()
        for item in (cfg.get("symbols") or [])
        if isinstance(item, dict)
    }
    starter_symbol_names = {"NVDA", "0700.HK"}
    if symbol_names and symbol_names <= starter_symbol_names:
        checks.append(
            {
                "name": "starter_symbols",
                "status": "warn",
                "message": "example starter symbol is still present",
            }
        )
        warnings.append("Replace example starter symbols before enabling long-term use or sends.")
    if str(portfolio_cfg.get("data_config") or "").strip().startswith("secrets/"):
        checks.append(
            {
                "name": "starter_data_config",
                "status": "warn",
                "message": "repo-local secrets data_config is still in use",
            }
        )
        warnings.append("Move portfolio.data_config away from repo-local secrets or remove it and use runtime-root defaults.")

    notifications = _dict(cfg.get("notifications"))
    if (
        isinstance(notifications, dict)
        and normalize_notification_provider(notifications.get("provider") or notifications.get("channel"))
        == FEISHU_APP_NOTIFICATION_PROVIDER
    ):
        bot_cfg = resolve_feishu_bot_config(notifications, environ=effective_env.values, metadata_only=True)
        target = str(bot_cfg.user_open_id or "").strip()
        if target in {"ou_xxx", "user:ou_xxx", "chat:chat_xxx"}:
            checks.append(
                {
                    "name": "notification_target_placeholder",
                    "status": "warn",
                    "message": "Feishu bot notification target is still using the example placeholder value",
                }
            )
            warnings.append("Replace the example Feishu bot user open_id before enabling real sends.")
        send_missing = list(bot_cfg.credential_missing_fields)
        if not credential_context_available:
            send_missing = [name for name in send_missing if name != bot_cfg.app_secret_credential_name]
        if not target:
            send_missing.append(bot_cfg.user_open_id_env)
        if send_missing or not credential_context_available:
            message = (
                "Feishu bot credential presence could not be verified: secret backend unavailable in this diagnostic context"
                if not credential_context_available
                else "Feishu bot send configuration is incomplete"
            )
            if send_missing:
                message += "; missing configuration: " + ", ".join(send_missing)
            checks.append(
                {
                    "name": "notification_credentials",
                    "status": "error" if send_missing else "skipped",
                    "message": message,
                    "value": {
                        **bot_cfg.redacted_status(),
                        "credential_context_available": credential_context_available,
                    },
                }
            )
            warnings.append(message)
        else:
            if bot_cfg.app_id == "cli_xxx" or bot_cfg.app_secret == "xxx":
                checks.append(
                    {
                        "name": "notification_credentials_placeholder",
                        "status": "warn",
                        "message": "Feishu bot credentials are still using example placeholder values",
                    }
                )
                warnings.append("Replace example Feishu bot credentials before enabling real sends.")
            checks.append(
                {
                    "name": "notification_credentials",
                    "status": "ok",
                    "message": "Feishu bot send configuration is configured",
                    "value": bot_cfg.redacted_status(),
                }
            )

    feishu_inbound_check, feishu_inbound_warnings = _feishu_inbound_check(
        payload,
        mask_path=mask_path,
        environ=effective_env.values,
        credential_context_available=credential_context_available,
    )
    checks.append(feishu_inbound_check)
    warnings.extend(feishu_inbound_warnings)
    feishu_service_check, feishu_service_warnings = _feishu_ws_service_check(payload, mask_path=mask_path)
    checks.append(feishu_service_check)
    warnings.extend(feishu_service_warnings)

    channel_status = build_channel_status(
        base=repo_base(),
        runtime_root=Path(config_path).parent,
        payload=payload,
        environ=effective_env.values,
        mask_path=mask_path,
        include_service_status=bool(payload.get("include_service_status", False)),
    )
    channel_health_raw = channel_status.get("channels")
    channel_health = channel_health_raw if isinstance(channel_health_raw, dict) else {}
    channel_health_check, channel_health_warnings = _channel_health_check(
        channel_status, credential_context_available=credential_context_available,
    )
    checks.append(channel_health_check)
    warnings.extend(channel_health_warnings)

    ledger_store: dict[str, Any] = {}
    option_positions_bootstrap_status = None
    option_positions_bootstrap_message = None
    if data_config_path.exists() or not data_config_ref:
        try:
            ledger_store = _dict(ledger_store_payload(data_config_path))
            db_exists = bool(ledger_store.get("db_exists"))
            counts_readable = (
                ledger_store.get("trade_event_count") is not None
                and ledger_store.get("position_lot_count") is not None
            )
            checks.append(
                {
                    "name": "ledger_store",
                    "status": (
                        "ok"
                        if db_exists and counts_readable
                        else "warn"
                    ),
                    "message": (
                        f"sqlite={ledger_store.get('sqlite_path')} "
                        f"trade_events={ledger_store.get('trade_event_count')} "
                        f"position_lots={ledger_store.get('position_lot_count')}"
                    ),
                    "value": ledger_store,
                }
            )
            for warning in ledger_store.get("warnings") or []:
                warnings.append(str(warning))
            option_positions_bootstrap_status = "read_only_inspection"
            if not db_exists:
                option_positions_bootstrap_message = (
                    "ledger SQLite is missing; healthcheck did not create it"
                )
                warnings.append(option_positions_bootstrap_message)
            elif not counts_readable:
                option_positions_bootstrap_message = (
                    "ledger SQLite could not be inspected read-only"
                )
                warnings.append(option_positions_bootstrap_message)
            else:
                option_positions_bootstrap_message = (
                    "ledger SQLite inspected read-only; bootstrap was not run"
                )
        except Exception as exc:
            option_positions_bootstrap_status = (
                "degraded_option_positions_read_only_inspection_failed"
            )
            option_positions_bootstrap_message = str(exc)

    if option_positions_bootstrap_status:
        bootstrap_check_status = "ok"
        if (
            option_positions_bootstrap_status.startswith("degraded_")
            or "missing" in str(option_positions_bootstrap_message or "")
            or "could not" in str(option_positions_bootstrap_message or "")
        ):
            bootstrap_check_status = "warn"
            warnings.append(f"option_positions bootstrap degraded: {option_positions_bootstrap_message or option_positions_bootstrap_status}")
        checks.append(
            {
                "name": "option_positions_bootstrap",
                "status": bootstrap_check_status,
                "message": (option_positions_bootstrap_message or option_positions_bootstrap_status),
                "value": {"status": option_positions_bootstrap_status},
            }
        )

    wheel_activation_readiness = build_wheel_activation_readiness(
        config=cfg,
        market=infer_runtime_config_market(
            config_key=payload.get("config_key"),
            config_path=config_path,
            config=cfg,
        ),
        accounts=accounts,
        sqlite_path=ledger_store.get("sqlite_path"),
    )
    wheel_monitoring_gate = str(
        wheel_activation_readiness.get("monitoring_gate") or "disabled"
    )
    wheel_account_count = int(wheel_activation_readiness.get("account_count") or 0)
    wheel_message = (
        "Wheel monitoring is enabled"
        if wheel_monitoring_gate == "enabled"
        else "Wheel monitoring is not configured"
        if wheel_account_count == 0
        else "Wheel monitoring is fail-closed: "
        f"{wheel_activation_readiness.get('reason_code')}"
    )
    wheel_remediation = str(wheel_activation_readiness.get("remediation_command") or "").strip()
    if wheel_remediation:
        wheel_message = f"{wheel_message}; Run: {wheel_remediation}"
    checks.append(
        {
            "name": "wheel_activation_readiness",
            "status": (
                "ok"
                if wheel_monitoring_gate == "enabled" or wheel_account_count == 0
                else "error"
                if wheel_monitoring_gate == "config_mismatch"
                else "warn"
            ),
            "message": wheel_message,
            "value": wheel_activation_readiness,
        }
    )

    mapping_errors: list[str] = []
    mapping_preview: dict[str, dict[str, Any]] = {}
    primary_errors: list[str] = []
    primary_preview: dict[str, dict[str, Any]] = {}
    account_views = {item.account: item for item in list_account_config_views(cfg)}
    for account in accounts:
        account_view = account_views[account]
        runtime_plan = account_view.runtime_plan
        source_plan = account_view.portfolio_source_plan
        account_type = account_view.account_type
        mapped_ids = account_view.futu_acc_ids
        trade_intake_enabled = bool(getattr(runtime_plan, "trade_intake_enabled", account_type == "futu"))
        portfolio_source = str(getattr(runtime_plan, "portfolio_source", source_plan.primary_source) or source_plan.primary_source)
        trade_source = str(getattr(runtime_plan, "trade_source", "api" if account_type == "futu" else "manual") or "")
        primary_preview[account] = {
            "type": account_type,
            "source": portfolio_source,
            "trade_source": trade_source,
            "trade_intake_enabled": trade_intake_enabled,
            "ready": False,
        }
        mapping_preview[account] = {
            "type": account_type,
            "portfolio_source": portfolio_source,
            "trade_source": trade_source,
            "trade_intake_enabled": trade_intake_enabled,
            "futu_account_ids": [mask_account_id(x) for x in mapped_ids],
        }
        broker_plugin = "broker-" + account_type
        installed = plugin_runtime.plugin_installed(broker_plugin)
        primary_preview[account].update(plugin_id=broker_plugin,
                                        status="available" if installed else "plugin_not_installed")
        if not installed:
            checks.append({
                "name": f"broker_plugin_{account}", "status": "skipped", "required": False,
                "message": f"built-in broker capability unavailable: {broker_plugin}; run om plugins list",
                "value": {"account": account, "plugin_id": broker_plugin, "ready": False},
            })
            continue
        if account_type == "longbridge":
            from src.application.account_config import resolve_account_longbridge_settings
            from src.application.broker_identity import compute_longbridge_credential_binding_sha256

            settings = resolve_account_longbridge_settings(cfg, account=account)
            try:
                bound = compute_longbridge_credential_binding_sha256(settings, environ=effective_env.values) == settings.get("credential_binding_sha256")
            except ValueError:
                bound = False
            identity = {"broker_account_id": mask_account_id(settings["account_id"]),
                        "binding_method": "user_confirmed_credentials_sha256", "broker_echoed": False,
                        "credential_binding_valid": bound}
            mapping_preview[account].pop("futu_account_ids")
            mapping_preview[account].update(identity)
            primary_preview[account].update(identity, ready=bound, asset_api_verified=False)
            if not bound:
                error = f"{account}: longbridge credential/account binding is missing or does not match current credentials"
                mapping_errors.append(error)
                primary_errors.append(error)
            checks.append({"name": f"longbridge_asset_readiness_{account}", "status": "skipped",
                           "message": "Longbridge asset API readiness is unverified; this check validates credential binding only",
                           "value": {"account": account, **identity, "asset_api_verified": False}})
            continue
        if not mapped_ids:
            mapping_errors.append(f"{account}: missing account_settings.{account}.futu.account_id")
            primary_errors.append(f"{account}: missing account_settings.{account}.futu.account_id")
            continue
        for acc_id in mapped_ids:
            if str(acc_id).startswith("REAL_"):
                mapping_errors.append(f"{account}: placeholder futu acc_id {acc_id}")
                primary_errors.append(f"{account}: placeholder futu acc_id {acc_id}")
            elif not str(acc_id).isdigit():
                mapping_errors.append(f"{account}: futu acc_id must be digits only")
                primary_errors.append(f"{account}: futu acc_id must be digits only")
        primary_preview[account]["futu_account_ids"] = [mask_account_id(x) for x in mapped_ids]
        host = str(getattr(runtime_plan, "futu_host", "") or "").strip()
        port = getattr(runtime_plan, "futu_port", None)
        if host and port:
            mapping_preview[account]["opend"] = {"host": host, "port": int(port)}
            primary_preview[account]["opend"] = {"host": host, "port": int(port)}
        primary_preview[account]["ready"] = not any(msg.startswith(f"{account}:") for msg in primary_errors)

    checks.append(
        {
            "name": "account_primary_paths",
            "status": ("error" if primary_errors else "ok"),
            "message": ("; ".join(primary_errors) if primary_errors else f"resolved primary account paths for {len(accounts)} account(s)"),
            "value": primary_preview,
        }
    )
    checks.append(
        {
            "name": "account_mapping",
            "status": ("error" if mapping_errors else "ok"),
            "message": ("; ".join(mapping_errors) if mapping_errors else f"resolved account runtime setup for {len(accounts)} account(s)"),
            "value": mapping_preview,
        }
    )
    if mapping_errors:
        warnings.append("Complete the configured broker account settings in config.yaml and rebuild the runtime snapshots.")
    elif any(str(value) == "user1" for value in accounts):
        warnings.append("You are still using the starter account label 'user1'; rename it before long-term use if this is not intentional.")

    # Build account-specific health checks for OpenD
    opend_endpoints: dict[str, dict[str, Any]] = {}
    for account in accounts:
        acc_view = account_views[account]
        if primary_preview[account]["status"] == "plugin_not_installed":
            continue
        runtime_plan = acc_view.runtime_plan
        if acc_view.account_type == "futu":
            host = str(getattr(runtime_plan, "futu_host", "") or "").strip()
            port = getattr(runtime_plan, "futu_port", None)
            telnet_port = getattr(runtime_plan, "futu_telnet_port", None)
            if not host or not port:
                acc_settings = infer_futu_portfolio_settings(cfg, account=account)
                host = str(acc_settings.get("host") or "").strip()
                port = acc_settings.get("port")
            try:
                port_value = int(port or 0)
            except Exception:
                port_value = 0
            if host and port_value > 0:
                normalized_host = host.lower()
                key = f"{normalized_host}:{port_value}"
                if key not in opend_endpoints:
                    opend_endpoints[key] = {
                        "host": normalized_host,
                        "port": port_value,
                        "telnet_port": telnet_port,
                        "accounts": [],
                    }
                elif opend_endpoints[key].get("telnet_port") in (None, "") and telnet_port not in (None, ""):
                    opend_endpoints[key]["telnet_port"] = telnet_port
                if account not in opend_endpoints[key]["accounts"]:
                    opend_endpoints[key]["accounts"].append(account)

    broker_bindings = resolve_account_broker_binding_sets([(None, cfg)])
    quote_route = resolve_futu_quote_route(cfg)
    quote_ready = False
    quote_skipped = False
    quote_message = "canonical Futu quote route is missing or conflicting"
    quote_global_state: dict[str, Any] = {}
    quote_required_fields: dict[str, Any] = {}
    quote_telnet: dict[str, Any] = {}
    if not market_installed:
        quote_message = f"required market plugin missing: {market_plugin}"
    elif quote_route.ok:
        quote_symbols = list(
            dict.fromkeys(
                str(member.symbol or "").strip().upper()
                for member in quote_route.members
                if str(member.symbol or "").strip()
            )
        )[:1]
        quote_key = f"{quote_route.host}:{quote_route.port}"
        quote_endpoint = opend_endpoints.get(quote_key) or {}
        quote_probe = {"ok": False, "message": "canonical Futu quote route has no representative symbol"}
        if quote_symbols:
            try:
                quote_probe = run_futu_doctor(
                    host=str(quote_route.host),
                    port=int(quote_route.port or 0),
                    symbols=quote_symbols,
                    timeout_sec=int(payload.get("timeout_sec") or 20),
                    telnet_host=str(payload.get("opend_telnet_host") or "127.0.0.1"),
                    telnet_port=int(
                        payload.get("opend_telnet_port")
                        or quote_endpoint.get("telnet_port")
                        or 22222
                    ),
                    required_capability="quote",
                )
            except SecretError:
                quote_probe = {"ok": False, "skipped": True, "message": "secret backend unavailable"}
        quote_ready = bool(quote_probe.get("ok"))
        quote_skipped = bool(quote_probe.get("skipped"))
        quote_watchdog = _dict(quote_probe.get("watchdog"))
        quote_global_state = _dict(quote_watchdog.get("state"))
        quote_telnet = _dict(quote_probe.get("telnet"))
        quote_required_fields = _dict(quote_probe.get("required_fields"))
        quote_message = _quote_probe_message(quote_probe, ready=quote_ready)
    if quote_route.ok and quote_route.host is not None and quote_route.port is not None:
        quote_key = f"{quote_route.host}:{quote_route.port}"
        if quote_key not in opend_endpoints:
            opend_endpoints[quote_key] = {
                "host": quote_route.host,
                "port": quote_route.port,
                "telnet_port": None,
                "accounts": [],
            }

    broker_typed_evidence: dict[str, dict[str, Any]] = {}
    readiness_results: dict[str, dict[str, Any]] = {}
    opend_ready_by_account: dict[str, bool] = {}
    for key, ep in opend_endpoints.items():
        ep_host = ep["host"]
        ep_port = ep["port"]
        endpoint_is_quote = bool(
            quote_route.ok
            and str(quote_route.host) == str(ep_host).strip().lower()
            and int(quote_route.port or 0) == int(ep_port)
        )
        endpoint_ok = quote_ready if endpoint_is_quote else True
        endpoint_messages: list[str] = []
        if endpoint_is_quote:
            endpoint_messages.append(f"quote: {quote_message}")
        for account in ep["accounts"]:
            binding = broker_bindings.get(account)
            ready = False
            message = "broker binding is unavailable"
            if binding is not None and binding.ok:
                gateway = None
                try:
                    gateway = build_ready_futu_broker_gateway(
                        host=str(binding.host),
                        port=int(binding.port or 0),
                        expected_account_ids=binding.required_account_ids,
                        trd_env=str(binding.trd_env),
                        is_option_chain_cache_enabled=False,
                    )
                    ready = True
                    message = "OpenD broker readiness passed"
                except SecretError:
                    message = "OpenD broker readiness skipped: secret backend unavailable"
                except Exception as exc:
                    message = f"OpenD broker readiness failed: {type(exc).__name__}: {exc}"
                finally:
                    if gateway is not None:
                        gateway.close()
            elif binding is not None:
                message = "; ".join(binding.errors) or message
            broker_typed_evidence[account] = {
                "ready": ready,
                "message": message,
                "skipped": "secret backend unavailable" in message,
                "global_state": {
                    "program_status_type": "READY" if ready else "UNKNOWN",
                    "trd_logined": ready,
                },
            }
            opend_ready_by_account[account] = ready
            endpoint_ok = endpoint_ok and ready
            endpoint_messages.append(f"{account}: {message}")
        capability_status: dict[str, str] = {}
        if ep["accounts"]:
            capability_status["broker"] = (
                "ok"
                if all(
                    broker_typed_evidence[account]["ready"]
                    for account in ep["accounts"]
                )
                else "error"
            )
        if endpoint_is_quote:
            capability_status["quote"] = "ok" if quote_ready else "error"
        readiness = {
            "ok": endpoint_ok,
            "message": "; ".join(endpoint_messages),
            "watchdog": {
                "state": (
                    quote_global_state
                    if endpoint_is_quote and quote_global_state
                    else {"program_status_type": "READY" if endpoint_ok else "UNKNOWN"}
                )
            },
            "telnet": quote_telnet if endpoint_is_quote else {},
            "capabilities": capability_status,
        }
        readiness_results[key] = readiness

    # Global path if no specific account needs Futu but global settings exist.
    futu_settings = infer_futu_portfolio_settings(cfg)
    futu_host = str(futu_settings.get("host") or "").strip()
    try:
        futu_port = int(futu_settings.get("port") or 0)
    except Exception:
        futu_port = 0

    if opend_endpoints:
        aggregate_readiness_status = "ok" if quote_ready else "error"
        aggregate_readiness_message = (
            "all OpenD readiness checks passed"
            if quote_ready
            else quote_message
        )
        for key, ep in opend_endpoints.items():
            ep_host = ep["host"]
            ep_port = ep["port"]
            readiness = readiness_results[key]
            readiness_ok = bool(readiness.get("ok"))
            ep_accounts = ep["accounts"]
            for account in ep_accounts:
                opend_ready_by_account[account] = readiness_ok

            if readiness_ok:
                readiness_message = (
                    f"OpenD readiness passed for {', '.join(ep_accounts)}"
                    if ep_accounts
                    else str(readiness.get("message") or "OpenD quote readiness passed")
                )
            else:
                watchdog = _dict(readiness.get("watchdog"))
                readiness_message = f"{', '.join(ep_accounts)}: " + str(
                    watchdog.get("message")
                    or watchdog.get("error")
                    or readiness.get("message")
                    or readiness.get("watchdog_raw")
                    or "OpenD readiness probe failed"
                )

            checks.append(
                {
                    "name": f"opend_readiness_{key.replace('.', '_').replace(':', '_')}",
                    "status": ("ok" if readiness_ok else "error"),
                    "message": readiness_message,
                    "value": {
                        "host": ep_host,
                        "port": ep_port,
                        "accounts": ep_accounts,
                        "global_state": _dict(readiness.get("watchdog")).get("state"),
                        "telnet": _dict(readiness.get("telnet")),
                        "capabilities": dict(readiness.get("capabilities") or {}),
                    },
                }
            )
            if not readiness_ok:
                aggregate_readiness_status = "error"
                aggregate_readiness_message = readiness_message
                warnings.append(
                    f"OpenD endpoint {key}"
                    + (f" for {', '.join(ep_accounts)}" if ep_accounts else "")
                    + " is not ready."
                )
            telnet = _dict(readiness.get("telnet"))
            if telnet and not bool(telnet.get("ok")):
                warnings.append("OpenD Telnet is not listening; phone verification cannot be submitted through telnet.")
        checks.append(
            {
                "name": "opend_readiness",
                "status": aggregate_readiness_status,
                "message": aggregate_readiness_message,
            }
        )
        if not quote_ready:
            warnings.append("Canonical Futu quote capability is not ready.")
    elif futu_host and futu_port > 0:
        readiness_ok = bool(
            quote_ready
            and str(quote_route.host) == futu_host.strip().lower()
            and int(quote_route.port or 0) == futu_port
        )
        for account in accounts:
            if account_views[account].account_type == "futu":
                opend_ready_by_account[account] = readiness_ok
        checks.append(
            {
                "name": "opend_readiness_global",
                "status": ("ok" if readiness_ok else "error"),
                "message": (
                    "Global OpenD quote readiness passed"
                    if readiness_ok
                    else quote_message
                ),
                "value": {
                    "host": futu_host,
                    "port": futu_port,
                    "global_state": quote_global_state,
                    "telnet": quote_telnet,
                    "capabilities": {
                        "quote": "ok" if readiness_ok else "error"
                    },
                },
            }
        )
    else:
        checks.append(
            {
                "name": "opend_endpoint",
                "status": "error",
                "message": "OpenD host/port not found in account_settings or symbols[].fetch",
            }
        )
        warnings.append("Set account_settings.<account>.futu.host/port or symbols[].fetch.source=futu for the public install flow.")

    # Add typed capability facts without changing legacy readiness projections,
    # counts, or warning semantics.
    for account in accounts:
        if account_views[account].account_type != "futu":
            continue
        if primary_preview[account]["status"] == "plugin_not_installed":
            continue
        binding = broker_bindings.get(account)
        broker_ready = False
        value: dict[str, Any] = {"account": account}
        message = "broker binding is unavailable"
        if binding is not None:
            value.update(
                {
                    "host": binding.host,
                    "port": binding.port,
                    "trd_env": binding.trd_env,
                    "required_account_id_count": len(binding.required_account_ids),
                    "masked_required_account_ids": [mask_account_id(item) for item in binding.required_account_ids],
                }
            )
        if account in broker_typed_evidence:
            broker_ready = bool(broker_typed_evidence[account]["ready"])
            message = str(broker_typed_evidence[account]["message"])
        elif binding is not None and binding.ok:
            message = "broker endpoint is not available to the account health projection"
        elif binding is not None:
            message = "; ".join(binding.errors) or message
        checks.append(
            {
                "name": (
                    f"opend_broker_readiness_{account}_"
                    f"{str(getattr(binding, 'host', None) or 'unknown').replace('.', '_').replace(':', '_')}_"
                    f"{int(getattr(binding, 'port', None) or 0)}"
                ),
                "status": "ok" if broker_ready else "skipped" if broker_typed_evidence.get(account, {}).get("skipped") else "error",
                "message": message,
                "value": {
                    **value,
                    "capability": "broker",
                    "accounts": [account],
                    "ready": broker_ready,
                    "global_state": dict(
                        broker_typed_evidence.get(account, {}).get("global_state") or {}
                    ),
                    "telnet": {},
                    "matched_account_id_count": (
                        len(binding.required_account_ids)
                        if broker_ready and binding is not None
                        else 0
                    ),
                },
                "summary_excluded": True,
            }
        )
        opend_ready_by_account[account] = broker_ready

    checks.append(
        {
            "name": (
                "opend_quote_readiness_"
                f"{str(quote_route.host or 'unknown').replace('.', '_').replace(':', '_')}_"
                f"{int(quote_route.port or 0)}"
            ),
            "status": "ok" if quote_ready else "skipped" if quote_skipped else "error",
            "message": quote_message,
            "value": {
                "capability": "quote",
                "host": quote_route.host,
                "port": quote_route.port,
                "accounts": [],
                "ready": quote_ready,
                "global_state": quote_global_state,
                "telnet": quote_telnet,
                "member_count": len(quote_route.members),
                "required_fields": quote_required_fields,
            },
            "summary_excluded": True,
        }
    )

    account_paths: dict[str, dict[str, Any]] = {}
    for account in accounts:
        primary = dict(primary_preview.get(account) or {})
        primary_source = str(primary.get("source") or "").strip()
        account_type = str(primary.get("type") or "").strip()
        primary_ok = bool(primary.get("ready")) and bool(opend_ready_by_account.get(account))

        account_paths[account] = {
            "type": account_type,
            "primary": {
                "source": (primary_source or None),
                "ok": bool(primary_ok),
                "plugin_id": primary.get("plugin_id"),
                "status": primary.get("status"),
                **({"trade_source": primary.get("trade_source")} if primary.get("trade_source") is not None else {}),
                **({"trade_intake_enabled": primary.get("trade_intake_enabled")} if primary.get("trade_intake_enabled") is not None else {}),
                **({"futu_account_ids": primary.get("futu_account_ids")} if primary.get("futu_account_ids") is not None else {}),
                **({"opend": primary.get("opend")} if primary.get("opend") is not None else {}),
                **({key: primary[key] for key in ("broker_account_id", "binding_method", "broker_echoed", "credential_binding_valid", "asset_api_verified") if key in primary}
                   if account_type == "longbridge" else {}),
            },
        }

    tools = _agent_tool_availability(write_enabled=write_tools_enabled())
    critical = [
        item for item in checks
        if item["status"] == "error" and not bool(item.get("summary_excluded"))
    ]
    skipped = [item for item in checks if item["status"] == "skipped" and item.get("required", True)]
    return (
        {
            "config": {
                "config_path": mask_path(config_path),
                "accounts": accounts,
            },
            "environment": environment,
            "account_paths": account_paths,
            "channel_health": channel_health,
            "channel_status": channel_status,
            "wheel_activation_readiness": wheel_activation_readiness,
            "checks": checks,
            "tools": tools,
            "side_lanes": {
                "research": {
                    "available": True,
                    "agent_tool": False,
                    "entrypoint": "./om research ...",
                    "mode": "read_only_evidence",
                }
            },
            "summary": {
                "ok": not critical and not skipped,
                "critical_count": len(critical),
                "skipped_count": len(skipped),
                "reason_code": "SECRET_BACKEND_UNAVAILABLE" if skipped else None,
                "warning_count": len(warnings) + len(
                    [item for item in checks if item["status"] == "warn" and not bool(item.get("summary_excluded"))]
                ),
                "wheel_activation_monitoring_gate": wheel_activation_readiness.get(
                    "monitoring_gate"
                ),
                "wheel_activation_reason_code": wheel_activation_readiness.get(
                    "reason_code"
                ),
                "wheel_activation_enabled_account_count": wheel_activation_readiness.get(
                    "enabled_account_count"
                ),
            },
        },
        warnings,
        {"config_path": mask_path(config_path)},
    )


def _feishu_inbound_check(
    payload: dict[str, Any],
    *,
    mask_path: Callable[[Any], str],
    environ: dict[str, str],
    credential_context_available: bool,
) -> tuple[dict[str, Any], list[str]]:
    bot_cfg = resolve_feishu_bot_config(environ=environ, metadata_only=True)
    audit_path = _audit_db_path(payload, environ=environ)
    value: dict[str, Any] = {
        "audit_db": mask_path(audit_path),
        "audit_db_exists": audit_path.exists(),
        "credentials_configured": bot_cfg.credentials_ready and credential_context_available,
        "credential_context_available": credential_context_available,
        "allowed_open_ids_count": len(bot_cfg.allowed_open_ids),
        "pending_store": {},
    }
    configured = bool(
        bot_cfg.credentials_ready
        or bot_cfg.allowed_open_ids
        or payload.get("inbound_audit_db")
        or payload.get("audit_db")
        or environ.get("OM_INBOUND_AUDIT_DB")
    )
    if not configured and not audit_path.exists():
        return (
            {
                "name": "feishu_inbound",
                "status": "info",
                "message": "Feishu inbound is not configured and no audit DB exists",
                "value": value,
            },
            [],
        )

    problems: list[str] = []
    if not credential_context_available:
        problems.append("Feishu Bot credential presence is unverified: secret backend unavailable in this diagnostic context")
    elif not bot_cfg.credentials_ready:
        problems.append("Feishu Bot app credentials are incomplete")
    if not bot_cfg.allowed_open_ids:
        problems.append("Feishu inbound sender allowlist is empty")
    if not audit_path.exists():
        problems.append("inbound audit DB does not exist")
        return (
            {
                "name": "feishu_inbound",
                "status": "warn",
                "message": "; ".join(problems),
                "value": value,
            },
            [f"Feishu inbound audit DB missing: {mask_path(audit_path)}"],
        )

    audit_status = _read_recent_feishu_audit(audit_path, limit=5)
    value.update(audit_status)
    value["pending_store"] = _read_pending_store_status(audit_path)
    if audit_status.get("error"):
        problems.append(str(audit_status["error"]))
    if value["pending_store"].get("error"):
        problems.append(str(value["pending_store"]["error"]))

    recent_rows = audit_status.get("recent_rows") if isinstance(audit_status.get("recent_rows"), list) else []
    if not recent_rows:
        problems.append("no recent Feishu inbound audit events found")
    else:
        latest = _dict(recent_rows[0])
        missing_latest_fields = [
            key
            for key in ("sender_id", "conversation_id", "message_id")
            if not str(latest.get(key) or "").strip()
        ]
        value["latest_event"] = {
            "created_at": latest.get("created_at"),
            "sender_id": latest.get("sender_id"),
            "conversation_id": latest.get("conversation_id"),
            "message_id": latest.get("message_id"),
            "intent_name": latest.get("intent_name"),
            "decision": latest.get("decision"),
            "result_ok": bool(latest.get("result_ok")),
            "missing_fields": missing_latest_fields,
        }
        if missing_latest_fields:
            problems.append("latest Feishu inbound event is missing " + ", ".join(missing_latest_fields))
        sender = str(latest.get("sender_id") or "").strip()
        if bot_cfg.allowed_open_ids and sender and sender not in set(bot_cfg.allowed_open_ids):
            problems.append("latest Feishu sender is not in OM_FEISHU_BOT_ALLOWED_OPEN_IDS")

    if not problems:
        return (
            {
                "name": "feishu_inbound",
                "status": "ok",
                "message": "Feishu inbound audit and pending store are readable",
                "value": value,
            },
            [],
        )
    return (
        {
            "name": "feishu_inbound",
            "status": "warn",
            "message": "; ".join(problems),
            "value": value,
        },
        ["Feishu inbound check warning: " + "; ".join(problems)],
    )


def _channel_health_check(
    channel_status: dict[str, Any], *, credential_context_available: bool,
) -> tuple[dict[str, Any], list[str]]:
    channels_raw = channel_status.get("channels")
    channels: dict[str, Any] = channels_raw if isinstance(channels_raw, dict) else {}
    unavailable = [
        str(name)
        for name, raw in channels.items()
        if isinstance(raw, dict)
        and (bool(raw.get("profile_enabled")) or bool(raw.get("service_present")))
        and not bool(raw.get("available"))
        and not (name == "feishu" and not credential_context_available)
    ]
    status = "warn" if unavailable else "ok"
    message = "channel health is readable"
    warnings: list[str] = []
    if unavailable:
        message = "configured channel is not available: " + ", ".join(sorted(unavailable))
        warnings.append(message)
    if not credential_context_available and _dict(channels.get("feishu")).get("configured"):
        status = "warn"
        context_message = "Feishu channel readiness is unverified: secret backend unavailable in this diagnostic context"
        message = context_message + ("; " + message if unavailable else "")
        warnings.append(context_message)
    return (
        {
            "name": "channel_health",
            "status": status,
            "message": message,
            "value": channel_status,
        },
        warnings,
    )


def _feishu_ws_service_check(payload: dict[str, Any], *, mask_path: Callable[[Any], str]) -> tuple[dict[str, Any], list[str]]:
    profile_raw = str(payload.get("profile_path") or "").strip()
    include_status = bool(payload.get("include_service_status"))
    if not profile_raw:
        return (
            {
                "name": "feishu_ws_service",
                "status": "info",
                "message": "service profile not provided; skip Feishu WS service status",
                "value": {"status_checked": False},
            },
            [],
        )
    profile_path = Path(profile_raw).expanduser()
    value: dict[str, Any] = {
        "profile_path": mask_path(profile_path),
        "status_checked": include_status,
    }
    if not profile_path.exists():
        return (
            {
                "name": "feishu_ws_service",
                "status": "warn",
                "message": "service profile does not exist",
                "value": value,
            },
            [f"Feishu WS service profile missing: {mask_path(profile_path)}"],
        )
    try:
        profile = load_service_profile(profile_path)
        service_status = service_status_from_profile(profile, include_status=include_status)
    except Exception as exc:
        return (
            {
                "name": "feishu_ws_service",
                "status": "warn",
                "message": f"failed to inspect service profile: {type(exc).__name__}: {exc}",
                "value": value,
            },
            [f"Feishu WS service profile inspect failed: {type(exc).__name__}: {exc}"],
        )
    services = [_dict(item) for item in service_status.get("services") or []]
    feishu_service = next((item for item in services if str(item.get("name") or "") == "options-monitor-feishu-ws.service"), None)
    value.update(
        {
            "provider": service_status.get("provider"),
            "service_present": feishu_service is not None,
            "service": feishu_service,
        }
    )
    if service_status.get("manual_review_required"):
        value["manual_review_required"] = service_status["manual_review_required"]
    if feishu_service is None:
        return (
            {
                "name": "feishu_ws_service",
                "status": "warn",
                "message": "options-monitor-feishu-ws.service is not present in service profile",
                "value": value,
            },
            ["Feishu WS service is missing from service profile."],
        )
    if include_status and str(feishu_service.get("status") or "") != "ok":
        return (
            {
                "name": "feishu_ws_service",
                "status": "warn",
                "message": "options-monitor-feishu-ws.service is not active",
                "value": value,
            },
            ["Feishu WS service is not active."],
        )
    message = "options-monitor-feishu-ws.service is present"
    if include_status:
        message = "options-monitor-feishu-ws.service is active"
    return (
        {
            "name": "feishu_ws_service",
            "status": "ok",
            "message": message,
            "value": value,
        },
        [],
    )


def _audit_db_path(payload: dict[str, Any], *, environ: dict[str, str]) -> Path:
    raw = str(payload.get("inbound_audit_db") or payload.get("audit_db") or "").strip()
    if raw:
        return Path(raw).expanduser().resolve()
    raw = str(environ.get("OM_INBOUND_AUDIT_DB") or "").strip()
    if raw:
        path = Path(raw).expanduser()
        return path if path.is_absolute() else (repo_base() / path).resolve()
    return default_audit_db_path()


def _read_recent_feishu_audit(path: Path, *, limit: int) -> dict[str, Any]:
    try:
        uri = f"{Path(path).resolve().as_uri()}?mode=ro"
        with closing(sqlite3.connect(uri, uri=True)) as conn:
            conn.execute("PRAGMA query_only=ON")
            conn.row_factory = sqlite3.Row
            table = conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name='inbound_command_audit'"
            ).fetchone()
            if table is None:
                return {"audit_table_present": False, "recent_count": 0, "recent_rows": []}
            rows = conn.execute(
                """
                SELECT *
                FROM inbound_command_audit
                WHERE channel = 'feishu'
                ORDER BY created_at DESC, id DESC
                LIMIT ?
                """,
                (max(1, min(int(limit), 20)),),
            ).fetchall()
        out = [_row_to_public_dict(row) for row in rows]
        return {"audit_table_present": True, "recent_count": len(out), "recent_rows": out}
    except Exception as exc:
        return {
            "audit_table_present": None,
            "recent_count": 0,
            "recent_rows": [],
            "error": f"failed to read inbound audit DB: {type(exc).__name__}: {exc}",
        }


def _read_pending_store_status(path: Path) -> dict[str, Any]:
    try:
        uri = f"{Path(path).resolve().as_uri()}?mode=ro"
        with closing(sqlite3.connect(uri, uri=True)) as conn:
            conn.execute("PRAGMA query_only=ON")
            table = conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name='inbound_pending_operations'"
            ).fetchone()
            if table is None:
                return {"readable": True, "table_present": False, "previewed_count": 0}
            previewed_count = conn.execute(
                "SELECT COUNT(*) FROM inbound_pending_operations WHERE status = 'previewed'"
            ).fetchone()[0]
        return {"readable": True, "table_present": True, "previewed_count": int(previewed_count or 0)}
    except Exception as exc:
        return {
            "readable": False,
            "table_present": None,
            "previewed_count": 0,
            "error": f"failed to read inbound pending store: {type(exc).__name__}: {exc}",
        }


def _row_to_public_dict(row: sqlite3.Row) -> dict[str, Any]:
    return {key: row[key] for key in row.keys()}
