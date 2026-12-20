"""Trusted synthetic projections only. No runtime directory discovery, network or broker."""

from dataclasses import dataclass, field
from datetime import date, datetime
import math
import unicodedata

from .contracts import (
    ALLOWED_ACCOUNT_ALIASES,
    MARKET_CURRENCY,
    SNAPSHOT_SCHEMA_VERSION,
    canonical_json_sha256,
    format_utc_iso,
    parse_utc_timestamp,
    decimal_precision,
)
from .egress_guard import validate_egress_payload, validate_egress_text
from .offline_budget import Refused
from .weekly_export import KNOWN_REJECT_REASONS
from .scope_manifest import VerifiedScopeAuthorization


@dataclass(frozen=True, repr=False)
class Instant:
    authorization: VerifiedScopeAuthorization
    snapshot: dict
    facts: list
    snapshot_sha256: str
    versions: str


@dataclass(frozen=True, repr=False)
class FixtureRun:
    """Synthetic source owner supplies the trusted digest separately from the projection."""

    sequence: int
    portfolio: dict
    candidates: dict
    references: dict
    seal: str
    max_age: dict = field(default_factory=dict)


def seal(portfolio, candidates, references):
    return canonical_json_sha256([portfolio, candidates, references])


def question_text(text, auth):
    text = unicodedata.normalize("NFKC", text).strip()
    if not text or any(unicodedata.category(c).startswith("C") for c in text):
        raise Refused("invalid question")
    return validate_egress_text(
        text,
        field_name="question",
        max_length=500,
        forbidden_literals={auth.real_account, *auth.market_accounts, *auth.known_other_accounts},
    )


def instant_input(auth, runs, question, now: datetime, *, fresh_at: datetime | None = None):
    if (
        not isinstance(auth, VerifiedScopeAuthorization)
        or auth.account_alias not in ALLOWED_ACCOUNT_ALIASES
        or auth.market not in MARKET_CURRENCY
    ):
        raise Refused("scope")
    if not runs or any(type(r.sequence) is not int for r in runs):
        raise Refused("source missing")
    run = max(runs, key=lambda r: r.sequence)
    if sum(r.sequence == run.sequence for r in runs) != 1:
        raise Refused("ambiguous source")
    p, c, refs = run.portfolio, run.candidates, run.references
    expected = [auth.source_run_id, auth.real_account, auth.market, auth.config_generation_id, auth.config_sha256]
    roles = {"required_data_snapshot", "status_index", "owner_snapshots", "prepared_portfolio_context"}
    if (
        not auth.authorized_symbols
        or auth.real_account not in auth.market_accounts
        or run.seal != seal(p, c, refs)
        or set(refs) != roles
        or p["schema"] != "runtime_portfolio_snapshot.v2"
        or p["cash_schema"] != "broker_cash.v3"
        or p["positions_schema"] != "broker_positions.v2"
        or c["schema"] != "opening_candidate_snapshot.v5"
        or any(record["binding"] != expected for record in (p, c, *refs.values()))
        or p["replay_bindings"] != {k: canonical_json_sha256(v) for k, v in refs.items()}
        or c["required_data_manifest_sha256"] != p["replay_bindings"]["required_data_snapshot"]
    ):
        raise Refused("source binding")

    check_now = fresh_at if fresh_at is not None else now

    def fresh(role, raw):
        limit = run.max_age.get(role)
        if type(limit) is not int or limit <= 0:
            raise Refused("age policy")
        age = (check_now - parse_utc_timestamp(raw, field_name=role)).total_seconds()
        if age < 0:
            raise Refused("future source")
        return age <= limit

    if type(run.max_age.get("quote")) is not int or run.max_age["quote"] <= 0:
        raise Refused("quote age policy")
    for name in ("positions", "cash", "ledger", "occupation", "required"):
        if not fresh(name, p["observed"][name]):
            raise Refused("stale core")
    if p["observed"]["occupation"] != p["observed"]["ledger"] or not fresh("candidates", c["sealed_at_utc"]):
        raise Refused("stale source")
    scope = dict(
        account_alias=auth.account_alias,
        market=auth.market,
        as_of=format_utc_iso(now),
        schema_version=SNAPSHOT_SCHEMA_VERSION,
    )
    currency = MARKET_CURRENCY[auth.market]
    gaps = set()
    facts = []

    def amount(sym, name, value, unit, at, side=None, contract=None):
        if value is None:
            gaps.add(name + "_missing")
            return None
        if type(value) not in (int, float) or not math.isfinite(value):
            raise Refused("bad value")
        facts.append(
            dict(
                fact_id=f"f{len(facts) + 1}",
                scope=scope,
                as_of_utc=scope["as_of"],
                observed_at_utc=at,
                symbol=sym,
                side=side,
                boundary_path=contract,
                field=name,
                semantic_kind=name,
                value=value,
                unit=unit,
                precision=decimal_precision(value),
            )
        )
        return value

    quotes = refs["required_data_snapshot"]["quotes"]
    symbols = []
    stocks = []
    items = []
    for sym in sorted(auth.authorized_symbols):
        quote = quotes.get(sym)
        at = quote["source_observed_at"] if quote else None
        price = quote["spot"] if at and fresh("quote", at) else None
        if price is None:
            gaps.add("quote_unavailable")
        strategies = {}
        for strategy in ("sell_put", "sell_call"):
            rule = p.get("strategies", {}).get(sym, {}).get(strategy)
            if rule is None:
                gaps.add("strategy_unavailable")
                strategies[strategy] = None
            else:
                strategies[strategy] = {
                    key: amount(sym, key, rule.get(key), currency, scope["as_of"], strategy, key)
                    for key in ("min_strike", "max_strike")
                }
        symbols.append(
            dict(
                canonical_symbol=sym,
                strategies=strategies,
                spot=None
                if price is None
                else dict(value=amount(sym, "spot", price, currency, at), currency=currency, observed_at_utc=at),
            )
        )
        if sym in p["stocks"]:
            stock = p["stocks"][sym]
            stamp = p["observed"]["positions"]
            if stock["currency"] != currency or stock["shares"] is None:
                raise Refused("currency")
            gaps.add("position_weight_unavailable")
            stocks.append(
                dict(
                    symbol=sym,
                    weight_pct=None,
                    unit="shares",
                    currency=currency,
                    shares=amount(sym, "shares", stock["shares"], "shares", stamp),
                    avg_cost=amount(
                        sym,
                        "avg_cost",
                        stock.get("avg_cost") if stock.get("cost_basis_complete") is True else None,
                        currency,
                        stamp,
                    ),
                    market_value=amount(
                        sym, "market_value", stock.get("market_value") if price is not None else None, currency, at
                    ),
                    position_observed_at_utc=stamp,
                    price_observed_at_utc=at if price is not None else None,
                )
            )
        for entry in c["items"]:
            if entry["symbol"] != sym:
                continue
            row = entry["normalized_input"]
            if entry["strategy_mode"] not in ("put", "call") or row["currency"] != currency:
                raise Refused("candidate scope")
            stamp = row["observed_at_utc"]
            if not fresh("candidates", stamp):
                gaps.add("candidate_stale")
                continue
            item = dict(
                symbol=sym, strategy_mode=entry["strategy_mode"], candidate_ref=f"c{len(items) + 1}", currency=currency
            )
            rejects = entry.get("rejects", [])
            if type(rejects) is not list or any(code not in KNOWN_REJECT_REASONS for code in rejects):
                raise Refused("unknown rejection")
            item["rejects"] = list(rejects)
            item["contract_ref"] = item["candidate_ref"]
            spot_time = row.get("spot_observed_at_utc")
            spot_fresh = bool(price is not None and spot_time and fresh("quote", spot_time))
            item["spot_observed_at_utc"] = spot_time if spot_fresh else None
            if not spot_fresh:
                gaps.add("candidate_price_missing")
            if row.get("strike") is None or type(row.get("dte")) is not int or row["dte"] < 0:
                raise Refused("candidate contract")
            for name, unit in (
                ("strike", currency),
                ("dte", "days"),
                ("annualized_return", "ratio"),
                ("net_income_cny", "CNY"),
                ("iv_rv_ratio", "ratio"),
                ("iv_minus_rv", "ratio"),
                ("iv", "ratio"),
                ("rv", "ratio"),
                ("estimated_fee", currency),
            ):
                item[name] = amount(
                    sym,
                    name,
                    row.get(name) if spot_fresh or name in ("strike", "dte", "estimated_fee") else None,
                    unit,
                    stamp,
                    entry["strategy_mode"],
                    item["candidate_ref"],
                )
            items.append(item)
    reliable = p["cash_balance_reliable"] is True
    if p["currency"] != currency or c["universe_status"] not in ("complete", "partial", "unavailable"):
        raise Refused("invalid coverage")
    if c["universe_status"] == "unavailable" and items:
        raise Refused("unavailable candidate universe")
    if not reliable:
        gaps.add("unreliable_cash")
    cash_at = p["observed"]["cash"]
    balances = [
        dict(
            currency=currency,
            reliable=reliable,
            observed_at_utc=cash_at,
            cash_power=amount(None, "cash_power", p.get("cash_power") if reliable else None, currency, cash_at),
            cash_capacity=amount(
                None, "cash_capacity", p.get("cash_capacity") if reliable else None, currency, cash_at
            ),
            available_cash=amount(None, "available_cash", p.get("cash") if reliable else None, currency, cash_at),
        )
    ]
    secured = p["observed"]["occupation"]
    occupation = [
        dict(
            currency=currency,
            total_secured=amount(None, "total_secured", p.get("secured"), currency, secured),
            observed_at_utc=secured,
        )
    ]
    if p["options_complete"] is not True:
        gaps.add("options_incomplete")
    options = []
    for opt in p["options"]:
        sym = opt["symbol"]
        if sym not in auth.authorized_symbols:
            continue
        if opt["side"] not in ("put", "call") or opt["currency"] != currency:
            raise Refused("option scope")
        stamp = p["observed"]["ledger"]
        options.append(
            dict(
                symbol=sym,
                side=opt["side"],
                contract_ref=f"o{len(options) + 1}",
                expiration=date.fromisoformat(opt["expiration"]).isoformat(),
                currency=currency,
                contracts=amount(
                    sym, "contracts", opt["contracts"], "contracts", stamp, opt["side"], f"o{len(options) + 1}"
                ),
                strike=amount(sym, "strike", opt["strike"], currency, stamp, opt["side"], f"o{len(options) + 1}"),
                observed_at_utc=stamp,
            )
        )
    snapshot = dict(
        kind="instant",
        scope=scope,
        question=question_text(question, auth),
        source_versions=dict(
            runtime_portfolio_schema=p["schema"],
            opening_candidate_schema=c["schema"],
            config_generation_digest=canonical_json_sha256(auth.config_generation_id)[:16],
        ),
        positions=dict(stocks=stocks, options=options),
        funds=dict(balances=balances, cash_secured_occupations=occupation),
        symbols=symbols,
        candidates=dict(sealed_at_utc=c["sealed_at_utc"], universe_status=c["universe_status"], items=items),
        gaps=sorted(gaps),
    )
    package = dict(snapshot=snapshot, facts=facts)
    validate_egress_payload(
        package,
        context="instant",
        forbidden_literals={auth.real_account, *auth.market_accounts, *auth.known_other_accounts},
    )
    digest = canonical_json_sha256(package)
    return Instant(
        auth,
        snapshot,
        facts,
        digest,
        canonical_json_sha256([auth.manifest_sha256, run.seal, run.max_age, digest, "instant-v1"]),
    )
