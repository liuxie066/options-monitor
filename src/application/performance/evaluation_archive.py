"""Convert retained broker books into existing evaluation facts without opening a provider."""
from collections import Counter, defaultdict
from datetime import datetime
from decimal import DecimalException
import json
from pathlib import Path

from domain.domain.option_position_identity import normalize_broker, normalize_currency
from domain.domain.performance.evaluation import has_evidence_refs, number
from domain.domain.performance.models import OptionInstrumentKey
from domain.domain.position_snapshot import normalize_position_snapshot_input, position_snapshot_scope_errors
from domain.domain.trade_contract_identity import canonical_contract_symbol
from domain.domain.symbol_identity import canonical_symbol, symbol_market
from domain.domain.trade_execution import _parse_futu_option_code, execution_instant_milliseconds
from src.application.account_config import account_settings_from_config
from src.application.futu_position_book import evidence_digest as _digest
from src.application.futu_resource_observation import project_resources, same_stock_instant
from src.application.performance.evaluation_retention import retain_generation, retained_generations
from src.application import agent_tool_config
from src.application.agent_tool_contracts import AgentToolError
from src.application.ledger.api import LEDGER_DB_RELATIVE_PATH
from src.application.opend_normalize import (
    POSITION_ACCOUNT_FIELDS, POSITION_CODE_FIELDS, POSITION_CURRENCY_FIELDS, POSITION_QUANTITY_FIELDS,
)
from src.application.prepared_portfolio_context import PreparedPortfolioContextError, load_prepared_portfolio_context_receipt
from src.application.tick_run_workspace import AccountRunConfigError, read_account_run_state_bytes_safely


_CURRENCY = {"HK": "HKD", "US": "USD"}
_UNARCHIVED_MARKETS = frozenset({"CN"})
_BROKER = normalize_broker("futu")
_MANIFEST = "prepared_portfolio_context.v1.json"
_INVALID = (ValueError, KeyError, TypeError, AttributeError, DecimalException, OverflowError)


def _owners(config, accounts):
    # Inspect configured ownership metadata for alias collisions, never another
    # account's ledger or run directory. A default portfolio is not an identity.
    by_physical = defaultdict(set)
    for account, record in account_settings_from_config(config).items():
        settings = record.get("futu", {})
        external = str(settings.get("account_id") or "").strip()
        if (normalize_broker(record["type"]) == _BROKER and settings.get("trd_env", "").upper() == "REAL"
                and external.isdecimal() and int(external) > 0):
            by_physical[external].add(account)
    return {account: external for external, names in by_physical.items() if len(names) == 1
            for account in names if account in accounts}


def _receipt(root, run_id, account, *, with_config=False):
    # Both immutable manifests are owned by the same run/account. Never load
    # config.override, the option payload, live provider settings or a current pointer.
    reference = json.loads(read_account_run_state_bytes_safely(
        base=root, run_id=run_id, account=account, name="prepared_option_positions_context.json"))
    if (reference["schema_version"] != "prepared_option_positions_context"
            or reference["run_id"] != run_id or reference["account"] != account or reference["status"] != "ready"):
        raise ValueError("archive_scope")
    path = root / "output_runs" / run_id / "accounts" / account / "state" / _MANIFEST
    receipt = load_prepared_portfolio_context_receipt(
        manifest_path=path, expected_base=root, expected_run_id=run_id,
        expected_account=account, expected_account_config_sha256=reference["account_config_sha256"])
    meta, payload = receipt["manifest"], receipt["payload"]
    if (not payload or meta["portfolio_source_name"] != "futu" or meta["portfolio_source_account"] != account
            or meta["portfolio_context_relpath"] != f"portfolio_context.{meta['payload_sha256']}.json"):
        raise ValueError("archive_unavailable")
    if with_config:
        return payload, meta["payload_sha256"], reference["account_config_sha256"]
    return payload, meta["payload_sha256"]


def _source_field(raw, names, normalize):
    # Accept native aliases, but never resolve contradictory evidence by key order.
    values = {normalize(raw[name]) for name in names if raw.get(name) not in (None, "")}
    if len(values) != 1:
        raise ValueError("position_source_mismatch")
    return values.pop()


def _source_text(value):
    return str(value).strip().upper()


def _matches_option(code, market, key):
    # The snapshot's source_code is just a copy. Compare independent contract terms.
    terms = _parse_futu_option_code(code)
    return (terms.get("option_code_market") == market and canonical_symbol(code) == key.symbol
            and terms["option_type"] == key.option_type and terms["expiration_ymd"] == key.expiration_ymd
            and terms["strike"] is not None and number(terms["strike"]) == key.strike)


def _observed_amount(value):
    try:
        return str(number(value))
    except (ValueError, TypeError, DecimalException):
        return None


def _book_rows(book, external, *, at, source_time, scoped_response=False):
    stocks, options = defaultdict(dict), defaultdict(dict)
    native = all(proof.get("source") == "opend" and proof.get("payload_version") == "futu-opend-position.v1"
                 for proof in book["source_evidence"])
    seen_codes, disputed = set(), set()
    for row in book["rows"]:
        instrument, raw = row["instrument_ref"], row["source_row"]
        market, currency = instrument["market"], instrument["currency"]
        shares = number(row["quantity"])
        code = _source_field(raw, POSITION_CODE_FIELDS, _source_text)
        quantity = _source_field(raw, POSITION_QUANTITY_FIELDS, number)
        explicit = any(raw.get(k) not in (None, "") for k in POSITION_ACCOUNT_FIELDS)
        if ((explicit or not scoped_response) and _source_field(raw, POSITION_ACCOUNT_FIELDS, str) != external
                or code != instrument["source_code"] or shares <= 0 or quantity.copy_abs() != shares):
            raise ValueError("position_source_mismatch")
        if market in _UNARCHIVED_MARKETS:
            symbol = canonical_contract_symbol(instrument["symbol"])
            has_currency = any(raw.get(k) not in (None, "") for k in POSITION_CURRENCY_FIELDS)
            if (instrument["asset_type"] != "stock" or not symbol or symbol != canonical_contract_symbol(code)
                    or symbol_market(code) != market or normalize_currency(currency) != "CNY"
                    or (has_currency and _source_field(raw, POSITION_CURRENCY_FIELDS, normalize_currency) != "CNY")
                    or any(_source_text(raw[k]) != "REAL" for k in ("trd_env", "trdEnv", "trade_env", "tradeEnv")
                           if raw.get(k) not in (None, ""))):
                raise ValueError("position_identity_mismatch")
            continue
        if (market not in _CURRENCY or _CURRENCY[market] != currency
                or _source_field(raw, POSITION_CURRENCY_FIELDS, _source_text) != currency
                or (shares != shares.to_integral_value() and not (native and instrument["asset_type"] == "stock"))):
            raise ValueError("position_source_mismatch")
        if instrument["asset_type"] == "stock":
            symbol = canonical_contract_symbol(instrument["symbol"])
            if (not symbol or symbol != canonical_contract_symbol(code) or symbol_market(code) != market
                    or row["position_side"] != "long" or quantity <= 0 or symbol in stocks[currency]
                    or any(_source_text(raw[k]) != "LONG" for k in ("position_side", "positionSide", "side")
                           if raw.get(k) not in (None, ""))
                    or any(_source_text(raw[k]) != "REAL" for k in ("trd_env", "trdEnv", "trade_env", "tradeEnv")
                           if raw.get(k) not in (None, ""))):
                raise ValueError("position_identity_mismatch")
            # No cash or free-share certification can be inferred from a holding.
            nominal = _observed_amount(raw.get("nominal_price"))
            total = _observed_amount(raw.get("market_val"))
            # The share count used to apportion value must match the same
            # holding instant as the collateral observation.
            if (not same_stock_instant(book, raw, at, source_time, holding=True)
                    or not native and nominal and total and number(nominal) * shares != number(total)):
                nominal = None
            stocks[currency][symbol] = {"symbol": symbol, "position_side": "long", "total_shares": str(shares),
                                       "nominal_price": nominal, "market_value": total}
        else:
            key = OptionInstrumentKey(**{k: instrument[k] for k in (
                "symbol", "option_type", "strike", "expiration_ymd", "currency", "multiplier")})
            side = row["position_side"]
            # A mislabelled Call can claim the same Put key as a real holding.
            # Check the native code before trusting the column-derived identity.
            if (code, side) in seen_codes:
                raise ValueError("duplicate_option_position")
            seen_codes.add((code, side))
            if not _matches_option(code, market, key):
                disputed.add(key.instrument_key)
                continue
            identity = key.instrument_key, side
            if identity in options[currency]:
                raise ValueError("duplicate_option_position")
            price = None
            try:
                mark = number(raw["nominal_price"])
                sign = -1 if side == "short" else 1
                if mark > 0 and number(raw["market_val"]) == sign * mark * shares * key.multiplier:
                    price = str(mark)
            except _INVALID:
                pass  # This instrument has a position but no usable book price.
            options[currency][identity] = {"instrument_key": key.instrument_key, "side": side,
                                          "contracts": int(shares), "price": price}
    # Neither input order nor an apparently valid sibling can resolve disputed size.
    for positions in options.values():
        for item in positions.values():
            if item["instrument_key"] in disputed:
                item["price"] = None
    return stocks, options


def _revision(payload):
    book = payload["position_snapshot_input"]
    receipt = payload.get("evaluation_position_receipt")
    if isinstance(receipt, dict) and "revision" in receipt:
        if "revision" in book and book["revision"] != receipt["revision"]:
            return None
        return receipt["revision"]
    return book.get("revision", 1)


def _observations(payload, digest, account, external, at, revision, config_digest=None):
    raw = payload["position_snapshot_input"]
    book = normalize_position_snapshot_input(raw)
    owner = book["broker_account_ref"]
    authority = payload["capacity_authority"]
    if (payload["portfolio_source_name"] != "futu" or payload["source_account_identifiers"] != [external]
            or normalize_broker(payload["filters"]["broker"]) != _BROKER
            or authority["logical_account"] != account or str(authority["futu_account_id"]) != external
            or authority["trd_env"] != "REAL" or authority["status"] != "available"
            or payload["capacity_identity_hash"] != _digest(authority)
            or owner["broker_account_id"] != f"futu:REAL:{external}" or book["source_id"] != "futu-opend.positions"
            or not has_evidence_refs(book) or not book["source_evidence"]):
        raise ValueError("archive_identity")
    for proof in book["source_evidence"]:
        if (proof["account"] != account or proof["source_id"] != book["source_id"]
                or proof["source_record_identity"] != book["snapshot_id"] or proof["data_type"] != "position"
                or proof["received_at_ms"] != at):
            raise ValueError("archive_provenance")
    scope = book["scope"]
    scope_markets = set(scope["markets"])
    archived_markets = [market for market in scope["markets"] if market in _CURRENCY]
    excluded_markets = [market for market in scope["markets"] if market in _UNARCHIVED_MARKETS]
    if (not archived_markets or not scope_markets <= (_CURRENCY.keys() | _UNARCHIVED_MARKETS)
            or raw.get("withdrawn") or raw.get("revoked")
            or position_snapshot_scope_errors(raw, account_label=account, environment="REAL", broker_id="futu",
                external_account_id=external, market=archived_markets[0], asset_type="stock",
                now_utc=datetime.fromisoformat(book["observed_at_utc"].replace("Z", "+00:00")))):
        raise ValueError("archive_incomplete")
    selected = payload.get("evaluation_position_receipt")
    physical = _digest(["futu", "REAL", external])
    if "evaluation_position_receipt" in payload:
        source, = book["source_evidence"]
        if (selected.get("withdrawn") or selected.get("revoked")
                or selected["schema_version"] != "futu_position_receipt.v1" or selected["complete"] is not True
                or selected["physical_account_ref"] != physical or selected["snapshot_id"] != book["snapshot_id"]
                or selected["observed_at_ms"] != at or selected["response_sha256"] != source["content_digest"]
                or not isinstance(selected["contracts"], list) or "option" in scope["asset_types"]):
            raise ValueError("position_response_unverified")
    source_time = payload.get("source_observed_at") or payload.get("as_of_utc")
    stocks, options = _book_rows(book, external, at=at, source_time=source_time,
                                 scoped_response=selected is not None)
    try:
        resources = project_resources(payload, book, external, config_digest, source_time) if selected else {}
    except _INVALID:
        resources = {}  # Optional observations cannot invalidate a verified book.
    output = []
    for market in archived_markets:
        currency = _CURRENCY[market]
        output.append({"account": account, "broker": _BROKER, "currency": currency, "environment": "REAL",
                       "physical_account_ref": physical, "kind": "stock",
                       "source": "broker_book", "snapshot_id": book["snapshot_id"], "revision": revision,
                       "observed_at_ms": at, "balance_boundary": "after_events", "complete": True,
                       "evidence_refs": [digest], "positions": list(stocks[currency].values()),
                       **({"excluded_markets": excluded_markets} if excluded_markets else {}),
                       **({"resources": resources[currency]} if currency in resources else {}),
                       **({"observed_contracts": [c for c in selected["contracts"] if c["terms"][-1] == currency],
                           "response_sha256": selected["response_sha256"]} if selected else {}),
                       **({"option_positions": list(options[currency].values())} if "option" in scope["asset_types"] else {})})
    return output


def retain_prepared_book(*, root, run_id, account, config, config_digest, portfolio_digest, option_digest):
    """Require both owner-validated manifests before persisting an observation."""
    from src.application.prepared_option_positions_context import load_prepared_option_positions_context_receipt

    external = _owners(config, [account]).get(account)
    if not external:
        raise ValueError("position_binding")
    state = root / "output_runs" / run_id / "accounts" / account / "state"
    expected = dict(expected_base=root, expected_run_id=run_id, expected_account=account,
                    expected_account_config_sha256=config_digest, expected_runtime_config=config)
    ref = load_prepared_option_positions_context_receipt(
        manifest_path=state / "prepared_option_positions_context.json",
        expected_manifest_sha256=option_digest, **expected)
    receipt = load_prepared_portfolio_context_receipt(
        manifest_path=state / _MANIFEST, expected_manifest_sha256=portfolio_digest, **expected)
    payload, meta = receipt["payload"], receipt["manifest"]
    if (ref["manifest"]["status"] != "ready" or meta["portfolio_source_name"] != "futu"
            or meta["portfolio_source_account"] != account or not payload
            or meta["portfolio_context_relpath"] != f"portfolio_context.{meta['payload_sha256']}.json"):
        raise ValueError("position_manifests")
    raw = payload["position_snapshot_input"]
    identity, revision = raw["snapshot_id"], _revision(payload)
    at = execution_instant_milliseconds(raw["observed_at_utc"])
    physical = _digest(["futu", "REAL", external])
    if raw["broker_account_ref"]["broker_account_id"] != f"futu:REAL:{external}":
        raise ValueError("position_owner")
    if not isinstance(identity, str) or not identity.strip() or type(at) is not int or not 0 < at < 10**16:
        raise ValueError("position_identity")
    try:
        rows = _observations(payload, meta["payload_sha256"], account, external, at, revision, config_digest)
    except _INVALID:
        # Keep the cancellation or invalid generation as a barrier to stale prices.
        rows = None
    retain_generation(root, account, physical, identity, at, revision, rows)
    return bool(rows) and type(revision) is int and 1 <= revision < 10**16


def _retained_books(root, owners, start, end, native):
    # A brief revision is not a position revision. Native immutable snapshots
    # have one generation. Inspect extensions before the v1 normalizer drops them.
    generations = defaultdict(list)
    rejected = Counter()
    runs = root / "output_runs"
    selected = set()
    for run in sorted(runs.iterdir()) if runs.is_dir() else ():
        if run.is_symlink() or not run.is_dir():
            continue
        for account, external in owners.items():
            if not (run / "accounts" / account / "state" / _MANIFEST).is_file():
                continue
            try:
                payload, digest, config_digest = _receipt(root, run.name, account, with_config=True)
                raw = payload["position_snapshot_input"]
                at = execution_instant_milliseconds(raw["observed_at_utc"])
                identity = raw["snapshot_id"]
                if not isinstance(identity, str) or not identity.strip() or type(at) is not int or not 0 < at < 10**16:
                    raise ValueError("snapshot_identity")
            except (*_INVALID, OSError, AccountRunConfigError, PreparedPortfolioContextError):
                rejected["archive_receipt_unverified"] += 1
                continue
            revision = _revision(payload)
            try:
                rows = _observations(payload, digest, account, external, at, revision, config_digest)
            except _INVALID:
                rows = None
            key = account, _digest(identity)
            if start <= at <= end or any(start <= r["resources"]["cash"]["at_ms"] <= end
                                         for r in rows or () if "cash" in r.get("resources", {})):
                selected.add(key)
            generations[key].append((revision, rows))
    for account, external in owners.items():
        physical = _digest(["futu", "REAL", external])
        for key, revision, rows in retained_generations(root, account, physical, start, end, rejected, selected):
            generations[account, key].append((revision, rows))
    observations = []
    for identity in sorted(selected):
        versions = generations[identity]
        if any(type(r) is not int or r < 1 for r, _ in versions):
            rejected["archive_revision_invalid"] += 1
            continue
        latest = max(r for r, _ in versions)
        current = [rows for r, rows in versions if r == latest]
        if not all(current):
            rejected["archive_position_unverified"] += 1
            continue
        # Equal holdings at the same instant may carry different prices. Retain
        # every distinct source for endpoint agreement, never select by amount.
        if len({tuple((r["observed_at_ms"], r["currency"]) for r in rows) for rows in current}) != 1:
            rejected["archive_revision_conflict"] += 1
            continue
        distinct = {}
        references = defaultdict(set)
        for rows in current:
            for row in rows:
                if "resources" in row:
                    native.append(row)
                    row = {k: v for k, v in row.items() if k != "resources"}
                if not start <= row["observed_at_ms"] <= end:
                    continue
                key = _digest({k: v for k, v in row.items() if k != "evidence_refs"})
                distinct[key] = row
                references[key].update(row["evidence_refs"])
        # Disk enumeration and run order need not agree. Keep every source of
        # a common book without letting the first filename decide a signed page.
        for key in sorted(distinct, key=lambda k: (distinct[k]["currency"], k)):
            observations.append({**distinct[key], "snapshot_id": key, "evidence_refs": sorted(references[key])})
    return observations, rejected


def attach_archives(evidence, *, path, config, config_key, accounts, broker, period, native):
    """An operator owns valuation. Independently confirmed bounds can still inform risk."""
    facts = evidence["facts"]
    # A terms-only file permits automatic prices. The bindings generated
    # for those prices cannot grant the file authority over collateral.
    supplied_bindings = "physical_account_bindings" in facts
    bound = supplied_bindings or "custody_observations" in facts
    accept_points = evidence["status"] == "uncollected" or supplied_bindings
    points = []
    result = _attach(facts, path, config, config_key, accounts, broker, period, points, bound)
    if accept_points and result["status"] in ("received", "archive_absent", "archive_unverified", "operator_bound"):
        native.extend(points)
    return {"status": "operator_bound"} if bound else result


def _attach(facts, path, config, config_key, accounts, broker, period, native, bound):
    """The canonical store and generated market config must identify the same runtime."""
    if path is None or (broker and broker != _BROKER):
        return {"status": "not_applicable"}
    path = Path(path).resolve()
    if path.parts[-len(LEDGER_DB_RELATIVE_PATH.parts):] != LEDGER_DB_RELATIVE_PATH.parts:
        return {"status": "archive_root_unavailable"}
    root = path.parents[len(LEDGER_DB_RELATIVE_PATH.parts) - 1]
    runs = root / "output_runs"
    if runs.is_symlink():
        return {"status": "archive_unavailable"}
    if not runs.is_dir() and not (root / "output_accounts").is_dir():
        return {"status": "archive_absent"}
    try:
        if config is None:
            if config_key not in {"us", "hk"}:
                return {"status": "archive_scope_unverified"}
            _, config = agent_tool_config.load_runtime_config(config_key=config_key, config_path=root / f"config.{config_key}.json")
        if Path(config["config_source_path"]).resolve().parent != root:
            return {"status": "archive_root_mismatch"}
        owners = _owners(config, accounts)
        if not owners:
            return {"status": "archive_scope_unverified"}
        start = getattr(period, "valuation_open_at_ms", period.effective_start_at_ms)
        end = period.effective_end_exclusive_at_ms - int(period.is_current and not period.explicit_end)
        books, rejected = _retained_books(root, owners, start, end, native)
        if bound:
            return {"status": "operator_bound"}
    except (*_INVALID, OSError, AgentToolError):
        return {"status": "archive_unavailable"}
    scopes = {}
    for row in books:
        scope = row["account"], row["broker"], row["currency"]
        scopes[scope] = {k: row[k] for k in ("account", "broker", "currency", "environment", "physical_account_ref")}
    if books:
        facts["physical_account_bindings"] = [{**item, "evidence_refs": [_digest(item)]} for item in scopes.values()]
        facts["custody_observations"] = books
    excluded = sorted({market for row in books for market in row.get("excluded_markets", ())})
    return {"status": "received" if books else "archive_unverified" if rejected else "archive_absent",
            "observations": len(books), "rejected": dict(rejected),
            **({"excluded_markets": excluded} if excluded else {})}
