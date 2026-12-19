"""Closed numeric language for the offline weekly draft. Labels come from 1a."""

from decimal import Decimal
import html
import json
import re
import unicodedata

from .contracts import decimal_precision, finite_decimal
from .offline_budget import Refused
from .trial_1b0.sandbox_spec import parse_and_validate_result_v1_bytes

# Quantities outside this grammar are refused, never guessed from nearby digits.
AMBIGUOUS = re.compile(
    r"多数|数个|数次|多个|多次|[一二三四五六七八九十零两几半百千万亿倍]|\b(?:one|two|three|four|five|six|seven|eight|nine|ten|"
    r"eleven|twelve|thirteen|fifteen|eighteen|[a-z]+teen|twenty|thirty|forty|fifty|sixty|seventy|eighty|ninety|several|many|few|most|half|double|twice|multiple|all|dozen|hundred|thousand|percent|million)\b",
    re.I,
)
COUNT = re.compile(r"(Observed|Total) (0|[1-9][0-9]*) (rejections|contracts|snapshots|decisions)\.?")
EMPTY = re.compile(
    r"\b(?:no (?:boundary|basis|evidence|anomalies|findings|data|observations)|"
    r"insufficient (?:evidence|data|observations)|(?:evidence|data|coverage) (?:is )?unavailable)\b"
    r"|证据不足|无异常|未发现异常|数据缺失|数据不足",
    re.I,
)


def _check_text(text, local, coverage):
    text = unicodedata.normalize("NFKC", text)
    if AMBIGUOUS.search(text):
        raise Refused("ambiguous quantity")
    if coverage != "complete" and re.search(r"\b(total|overall|entire|complete)\b|全量|总计|合计", text, re.I):
        raise Refused("unsupported coverage claim")
    if not any(c.isnumeric() for c in text):
        return
    chinese_count = re.fullmatch(r"(?:观察到)?(0|[1-9][0-9]*) 个合约。?", text)
    if chinese_count:
        text = f"Observed {chinese_count[1]} contracts"
    count = COUNT.fullmatch(text)
    if count:
        kind, value, unit = count.groups()
        field = {
            "contracts": "unique_contracts",
            "rejections": "observed_count",
            "snapshots": "snapshot_count",
            "decisions": "decision_count",
        }[unit]
        if kind == "Total":
            if unit != "rejections" or coverage != "complete":
                raise Refused("not a complete count")
            field = "count"
        matches = [
            f
            for f in local
            if f["unit"] == unit and f["value"] == int(value) and f["field"] == "rejection_stats." + field
        ]
    else:
        # Prices, boundaries and distances are unambiguous only with the exact
        # trusted label. Dates and ticker digits are rendered by trusted code.
        matches = [f for f in local if f["symbol"] and text == _quantity(f)]
    if len(matches) != 1:
        raise Refused("unbound quantity")


def _quantity(f):
    return f"{f['symbol'] or '-'} {f['side'] or '-'} {f['boundary_path'] or '-'} {f['semantic_kind']} {f['value']} {f['unit']}"


def _escape(text):
    return re.sub(r"([\\`*_{}\[\]()#+.!|>~-])", r"\\\1", html.escape(text))


def checked_explanations(export, rid, raw, *, kind, coverage):
    scope = export.snapshot["scope"]
    auth = export.authorization
    parse_and_validate_result_v1_bytes(
        raw,
        expected_run_id=rid,
        expected_kind=kind,
        expected_snapshot_sha256=export.snapshot_sha256,
        expected_scope=scope,
        real_account_labels=tuple({auth.real_account, *auth.known_other_accounts, *auth.market_accounts}),
    )
    # Strict parsing above checks encoding, duplicate keys, schema and egress.
    # Re-read the same bytes for exact decimal values, never a rounded float.
    result = json.loads(raw, parse_float=Decimal)
    if coverage not in {"complete", "partial", "unavailable"}:
        raise Refused("missing coverage")
    if not result["findings"] and (
        not EMPTY.search(result["summary"]) or not any(EMPTY.search(item["text"]) for item in result["limitations"])
    ):
        raise Refused("empty findings need an explanation")
    facts = {f["fact_id"]: f for f in export.facts}
    if len(facts) != len(export.facts):
        raise Refused("duplicate facts")
    explanations = []
    used = {}
    for item in [result, *result["findings"], *result["risks"], *result["limitations"]]:
        local = {}
        for ref in item["evidence_refs"]:
            fid = ref["fact_id"]
            f = facts.get(fid)
            if (
                not f
                or fid in local
                or f["scope"] != scope
                or f["as_of_utc"] != scope["as_of"]
                or ref["unit"] != f["unit"]
                or decimal_precision(ref["value"]) > f["precision"]
                or finite_decimal(ref["value"], field_name="value") != Decimal(str(f["value"]))
            ):
                raise Refused("fact mismatch")
            if coverage == "unavailable" and f["field"].startswith("rejection_stats."):
                raise Refused("no rejection evidence")
            local[fid] = used[fid] = f
        # Account-wide counts have no ticker or side. A free-form title
        # must not narrow their scope, even to an otherwise authorized symbol.
        if "topic" in item and any(f["field"].startswith("rejection_stats.") and not f["side"] for f in local.values()):
            if item["topic"] not in {"Observed subset", "Account overview", "账户概览", "已观察样本"}:
                raise Refused("account count requires an account-wide heading")
        texts = [item[k] for k in ("summary", "topic", "interpretation", "text") if k in item]
        for text in texts:
            if coverage == "unavailable" and re.search(r"reject|candidate|拒绝|候选|淘汰", text, re.I):
                raise Refused("no rejection evidence")
            _check_text(text, local.values(), coverage)
        explanations.append("- " + " — ".join(map(_escape, texts)) + " " + " ".join(f"`{fid}`" for fid in local))
    return explanations, used


def validate_and_render(export, rid, raw):
    scope = export.snapshot["scope"]
    coverage = export.snapshot["rejection_stats"]["coverage"]
    gaps = export.snapshot["gaps"]
    explanations, used = checked_explanations(export, rid, raw, kind="weekly", coverage=coverage)
    lines = [
        "# 人工审核草稿（离线试验）",
        "",
        "## 确定性事实",
        f"{scope['account_alias']} · {scope['market']} · {scope['as_of']}",
        "覆盖情况 " + coverage,
        "数据缺口 " + (", ".join(gaps) or "无"),
    ]
    for fid, f in used.items():
        lines.append(
            f"- `{fid}` {_escape(f['field'])} · {_escape(_quantity(f))} · {f['observed_at_utc'] or f['as_of_utc']}"
        )
    lines.extend(["", "## Agent 解释", "", *explanations, ""])
    return "\n".join(lines).encode()
