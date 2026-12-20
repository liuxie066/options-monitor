"""P1 fail-closed egress safety filter for analysis exports, reasons, questions, responses, and metadata."""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping
import math
import re
from typing import Any
import unicodedata

from src.application.analysis.contracts import (
    ALLOWED_ACCOUNT_ALIASES,
    ALLOWED_MARKETS,
    AnalysisExportError,
    is_valid_account_label,
)


DEFAULT_MAX_TEXT_LENGTH = 4096
DEFAULT_MAX_DEPTH = 24
DEFAULT_MAX_NODES = 100000

_ZERO_WIDTH_RE = re.compile(r"[\u200b\u200c\u200d\u2060\ufeff\u00ad]")
_BIDI_RE = re.compile(r"[\u202a-\u202e\u2066-\u2069\u200e\u200f\u061c]")
_CONTROL_CHAR_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f]")
_INVISIBLE_MN_RE = re.compile(
    r"[\u034f\u115f\u1160\u17b4\u17b5\u180b-\u180e\u3164\ufe00-\ufe0f\U000e0100-\U000e01ef]"
)
_SAFE_NUMERIC_METRIC_KEYS = frozenset(
    {
        "count",
        "decision_count",
        "delta",
        "dte",
        "max_dte",
        "min_dte",
        "multiplier",
        "observed_count",
        "precision",
        "price",
        "quantity",
        "snapshot_count",
        "strike",
        "unique_contracts",
        "value",
    }
)

# High-confidence credential / secret / cookie patterns (P1 & T08).
# Use ASCII identifier boundaries so markers adjacent to CJK characters are still caught.
_CREDENTIAL_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "api_key_prefix",
        re.compile(
            r"(?<![A-Za-z0-9_])(?:sk-(?:proj-|live-|test-)?[A-Za-z0-9_-]{8,}|gh[pousr]_[A-Za-z0-9]{12,}|AKIA[0-9A-Z]{16}|xox[baprs]-[A-Za-z0-9-]{10,})(?![A-Za-z0-9_])"
        ),
    ),
    ("bearer_or_basic_auth", re.compile(r"(?<![A-Za-z0-9_])(?:bearer|basic)\s+[A-Za-z0-9._~+/=-]{8,}", re.IGNORECASE)),
    ("jwt_token", re.compile(r"(?<![A-Za-z0-9_-])eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}(?![A-Za-z0-9_-])")),
    ("pem_private_key", re.compile(r"-----BEGIN\s+(?:[A-Z0-9][A-Z0-9 ]*)?PRIVATE KEY-----")),
    ("cookie_header", re.compile(r"(?<![A-Za-z0-9_-])['\"]?(?:set[-_]?)?cookies?['\"]?\s*[:=]\s*['\"]?[^\s'\"}{,;]+", re.IGNORECASE)),
    (
        "cookie_token",
        re.compile(
            r"(?<![A-Za-z0-9_])['\"]?(?:"
            r"session[-_]?id|jsessionid|csrf[-_]?token|x[-_]?csrf[-_]?token|phpsessid|connect\.sid"
            r"|auth[-_]?token|x[-_]?auth[-_]?token|access[-_]?token|refresh[-_]?token|id[-_]?token|bearer[-_]?token|bot[-_]?token"
            r"|app[-_]?secret|client[-_]?secret|api[-_]?key|x[-_]?api[-_]?key|api[-_]?secret|secret[-_]?key|private[-_]?key"
            r"|signing[-_]?key|hmac[-_]?key|proxy[-_]?authorization|authorization|password|passwd|credentials?|secret|token"
            r")['\"]?\s*[:=：]\s*['\"]?[^\s'\"}{,;]{3,}",
            re.IGNORECASE,
        ),
    ),
    ("zh_credential_assignment", re.compile(r"(?:密钥|令牌|密码|凭据)\s*[:=：]\s*['\"]?[^\s'\"}{,;]{3,}")),
    ("feishu_app_id", re.compile(r"(?<![A-Za-z0-9_])cli_[a-f0-9]{12,}(?![A-Za-z0-9_])", re.IGNORECASE)),
)

# IM / external identity markers (P1 & T08).
_IDENTITY_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("feishu_id", re.compile(r"(?<![A-Za-z0-9_])(?:ou|oc|on|om)_[a-f0-9]{12,}(?![A-Za-z0-9_])", re.IGNORECASE)),
    (
        "wechat_id",
        re.compile(
            r"(?:(?<![A-Za-z0-9_])wxid_[A-Za-z0-9_-]{4,}|(?<![A-Za-z0-9_.-])[A-Za-z0-9_.-]+@chatroom)(?![A-Za-z0-9_])",
            re.IGNORECASE,
        ),
    ),
    ("email_address", re.compile(r"(?<![A-Za-z0-9._%+-])[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}(?![A-Za-z0-9.-])")),
    (
        "broker_account_number",
        re.compile(
            r"(?:(?:券商号|资金账号|真实账号)(?:\s*[:=：])?\s*['\"]?[A-Za-z0-9_-]{4,}"
            r"|(?<![A-Za-z0-9_])['\"]?(?:broker[_\s-]?account(?:[_\s-]?(?:id|no|num|number))?|futu[_\s-]?acc(?:ount)?[_\s-]?id|real[_\s-]?account)['\"]?\s*[:=：]\s*['\"]?[A-Za-z0-9_-]{4,}"
            r"|(?<![A-Za-z0-9_])(?:broker[_\s-]?account(?:[_\s-]?(?:id|no|num|number))?|futu[_\s-]?acc(?:ount)?[_\s-]?id|real[_\s-]?account)\s+[A-Za-z0-9_-]{4,})",
            re.IGNORECASE,
        ),
    ),
)

# Internal networks, loopback, link-local, metadata endpoints, URLs, internal hostnames (P1 & T08).
_NETWORK_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("url_scheme", re.compile(r"(?<![A-Za-z0-9_])(?:https?|wss?|file|ftp|ssh|unix)://", re.IGNORECASE)),
    ("loopback_or_private_ipv4", re.compile(
        r"(?<![0-9.])("
        r"127(?:\.\d{1,3}){3}"
        r"|10(?:\.\d{1,3}){3}"
        r"|192\.168(?:\.\d{1,3}){2}"
        r"|172\.(?:1[6-9]|2\d|3[0-1])(?:\.\d{1,3}){2}"
        r"|169\.254(?:\.\d{1,3}){2}"
        r"|100\.(?:6[4-9]|[7-9]\d|1[01]\d|12[0-7])(?:\.\d{1,3}){2}"
        r"|0\.0\.0\.0"
        r")(?![0-9.])"
    )),
    ("ipv6_local_or_private", re.compile(r"(?:^|[\s\[(\"'=:]|(?<![A-Za-z0-9:]))(?:::1|fe[89ab][0-9a-f]:|f[cd][0-9a-f]{2}:)", re.IGNORECASE)),
    ("localhost_or_internal_host", re.compile(r"(?<![A-Za-z0-9_.-])(?:localhost|[A-Za-z0-9-]+\.(?:local|internal|lan|home\.arpa|corp|intranet))(?![A-Za-z0-9_.-])", re.IGNORECASE)),
    ("hostname_metadata", re.compile(r"(?<![A-Za-z0-9_])['\"]?hostname['\"]?\s*[:=]\s*['\"]?[^\s'\"}{,;]+", re.IGNORECASE)),
)

# Local filesystem paths & runtime artifact paths (P1 & T08).
_PATH_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("unix_absolute_path", re.compile(r"(?<![A-Za-z0-9._-])/(?:Users|home|var|etc|tmp|Volumes|run|opt|root|proc|sys|dev|usr|bin|sbin|private|Library)/[^\s'\"<>]*")),
    (
        "unix_general_absolute_path",
        re.compile(
            r"(?<![A-Za-z0-9._%+-/])/(?:"
            r"[A-Za-z0-9._-]+(?:/[A-Za-z0-9._-]+)+/?"
            r"|[A-Za-z0-9._-]+\.(?:json|yaml|yml|toml|ini|env|conf|cfg|log|txt|md|py|sh|db|sqlite|sqlite3|key|pem|crt|sock|pid|csv|tar|gz|zip)(?![A-Za-z0-9._-])"
            r")",
            re.IGNORECASE,
        ),
    ),
    ("home_tilde_path", re.compile(r"(?<![A-Za-z0-9._-])~/[^\s'\"<>]+")),
    ("windows_path", re.compile(r"(?<![A-Za-z0-9._-])(?:[A-Za-z]:\\|\\\\[A-Za-z0-9_.-]+\\)")),
    ("runtime_relative_path", re.compile(r"(?<![A-Za-z0-9_.-])(?:output_runs|reports/config_review|reports/analysis-drafts|om-analysis-proxy)/[^\s'\"<>]+")),
    ("path_traversal", re.compile(r"(?:^|[/\\])\.\.(?:[/\\]|$)")),
)

# Control commands and operational action directives (P1, P4, P7, T08).
_CONTROL_COMMAND_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("slash_command", re.compile(r"(?<![A-Za-z0-9._-])/(?:prompt|confirm|cancel|reject|positions|status|help|model|buy|sell|trade|order|exec|run|upgrade|deploy)(?![A-Za-z0-9_])", re.IGNORECASE)),
    ("zh_control_directive", re.compile(r"(?:确认执行|取消当前分析|取消分析|停止分析|立即下单|执行买入|执行卖出)")),
    (
        "cli_or_systemd_invocation",
        re.compile(
            r"(?:\./om-agent(?![A-Za-z0-9_])|(?<![A-Za-z0-9_])om-agent\s+run(?![A-Za-z0-9_])|(?<![A-Za-z0-9_])systemd-run(?![A-Za-z0-9_])|(?<![A-Za-z0-9_])systemctl\s+(?:start|stop|restart|reset-failed)(?![A-Za-z0-9_]))",
            re.IGNORECASE,
        ),
    ),
)

# Explicit allowlist for structured CLI metadata objects (T08 / P1).
CLI_METADATA_ALLOWED_KEYS: frozenset[str] = frozenset(
    {
        "schema_version",
        "run_id",
        "kind",
        "scope",
        "account_alias",
        "market",
        "as_of",
        "snapshot_sha256",
        "fact_table_version",
        "export_bundle_schema_version",
        "report_version",
        "evidence_version",
        "model",
        "timeout_sec",
        "max_output_bytes",
    }
)

# Sensitive structured object keys blocked regardless of value formatting (T08 / P1).
_SENSITIVE_KEY_GROUPS: tuple[tuple[str, frozenset[str]], ...] = (
    (
        "credential",
        frozenset(
            {
                "cookie",
                "cookies",
                "setcookie",
                "authorization",
                "proxyauthorization",
                "apikey",
                "xapikey",
                "apisecret",
                "accesstoken",
                "refreshtoken",
                "authtoken",
                "xauthtoken",
                "idtoken",
                "bearertoken",
                "token",
                "sessionid",
                "jsessionid",
                "csrftoken",
                "xcsrftoken",
                "phpsessid",
                "connectsid",
                "appsecret",
                "clientsecret",
                "secret",
                "secretkey",
                "privatekey",
                "password",
                "passwd",
                "credential",
                "credentials",
                "signingkey",
                "hmackey",
                "密钥",
                "令牌",
                "密码",
                "凭据",
            }
        ),
    ),
    (
        "identity",
        frozenset(
            {
                "brokeraccount",
                "brokeraccountid",
                "brokeraccountnumber",
                "brokeraccountno",
                "realaccount",
                "accountnumber",
                "accountno",
                "accountid",
                "futuaccid",
                "futuaccountid",
                "fundaccount",
                "openid",
                "unionid",
                "userid",
                "senderid",
                "chatid",
                "conversationid",
                "wechatid",
                "wxid",
                "feishuid",
                "email",
                "emailaddress",
                "phone",
                "phonenumber",
                "realname",
                "fullname",
                "username",
                "operatorid",
                "券商号",
                "资金账号",
                "真实账号",
                "邮箱",
                "手机号",
                "真实姓名",
            }
        ),
    ),
    (
        "network",
        frozenset(
            {
                "hostname",
                "internalhost",
                "upstreamurl",
                "proxyurl",
                "endpointurl",
                "ipaddress",
                "clientip",
                "remoteip",
                "localip",
                "privateip",
                "serverip",
                "hostip",
                "xforwardedfor",
                "xrealip",
                "主机名",
                "内网地址",
            }
        ),
    ),
    (
        "path",
        frozenset(
            {
                "sourcepath",
                "filepath",
                "localpath",
                "abspath",
                "absolutepath",
                "configpath",
                "manifestpath",
                "runtimeroot",
                "configsroot",
                "workdir",
                "workingdir",
                "workingdirectory",
                "cwd",
                "homedir",
                "homedirectory",
                "socketpath",
                "本机路径",
            }
        ),
    ),
)


def _normalize_key_compact(key: str) -> str:
    nfkc = unicodedata.normalize("NFKC", key)
    compact = _ZERO_WIDTH_RE.sub("", nfkc).strip().casefold()
    return re.sub(r"[\s._-]+", "", compact)


def _check_sensitive_object_key(key: str, *, field_path: str) -> None:
    compact = _normalize_key_compact(key)
    for group_name, key_set in _SENSITIVE_KEY_GROUPS:
        if compact in key_set:
            raise AnalysisExportError(
                f"EGRESS_{group_name.upper()}_BLOCKED",
                f"{field_path} uses forbidden sensitive key category {group_name}",
                details={"field": field_path, "category": group_name, "rule": "sensitive_key"},
            )


def _normalize_variants(text: str) -> tuple[str, str, str]:
    """Return raw, NFKC-normalized, and zero-width-stripped NFKC variants for obfuscation detection."""
    nfkc = unicodedata.normalize("NFKC", text)
    compact = _ZERO_WIDTH_RE.sub("", nfkc)
    return text, nfkc, compact


def _prepare_forbidden_literals(forbidden_literals: Iterable[str] | None) -> tuple[tuple[str, str], ...]:
    prepared: list[tuple[str, str]] = []
    if not forbidden_literals:
        return ()
    seen: set[str] = set()
    for raw in forbidden_literals:
        if not isinstance(raw, str):
            continue
        cleaned = raw.strip()
        if not cleaned:
            continue
        norm = _ZERO_WIDTH_RE.sub("", unicodedata.normalize("NFKC", cleaned)).casefold()
        if not norm or norm in seen:
            continue
        if len(norm) < 2 and not is_valid_account_label(norm):
            continue
        seen.add(norm)
        prepared.append((cleaned, norm))
    return tuple(prepared)


_HWS = " \u00a0\u3000"
_OPEN_QUOTE_CHARS = "'\"「『“(["
_ASCII_WORD_CHARS = frozenset("abcdefghijklmnopqrstuvwxyz0123456789_")

_CURRENCY_SYMBOL_END_RE = re.compile(r"(?:us\$|hk\$|[\$＄¥￥€£])$")
_CURRENCY_CODE_END_RE = re.compile(r"(?<![a-z0-9_])(?:usd|hkd|cny|rmb|eur|gbp|jpy|cad|aud|sgd|chf|usdt)$")
_CURRENCY_PREFIX_END_RE = re.compile(
    r"(?:us\$|hk\$|[\$＄¥￥€£]|(?<![a-z0-9_])(?:usd|hkd|cny|rmb|eur|gbp|jpy|cad|aud|sgd|chf|usdt))$"
)
_DIGIT_DOT_END_RE = re.compile(r"\d\.$")
_DTE_END_RE = re.compile(r"(?<![a-z0-9_])dte$")
_ZH_ACCOUNT_NOUN_END_RE = re.compile(r"(?:账户|账号|户名|户号|用户|客户|标签|标识|代号)$")
_ZH_ACCOUNT_NOUN_OPT_SUFFIX_END_RE = re.compile(
    r"(?:账户|账号|户名|户号|用户|客户|标签|标识|代号)(?:名称|标签|标识|编号|名|号|id|code|label|tag)?$"
)
_ZH_SELF_ACCOUNT_END_RE = re.compile(r"(?:本户|他户|甲户|乙户|该户)$")
_ZH_OPT_SUBNOUN_SUFFIXES = ("标签", "标识", "名称", "名", "编号", "号", "id", "code", "label", "tag")
_EN_ACCOUNT_NOUNS = (
    "identifier",
    "operator",
    "account",
    "client",
    "holder",
    "trader",
    "owner",
    "actor",
    "label",
    "acct",
    "user",
    "tag",
    "id",
)
_EN_ACCOUNT_PREFIX_END_RE = re.compile(
    r"(?<![a-z0-9_])(?:real|actual|raw|other|own|broker|fund|futu|sub|client|member|target|source)$"
)
_EN_ACCOUNT_SUBNOUNS = ("number", "label", "name", "code", "num", "tag", "id", "no")
_EN_COPULAS = ("was", "is", "as")

_BUSINESS_UNIT_SUFFIX_BODY = (
    r"(?:"
    r"[%％]"
    r"|(?:bps?|pct)(?![a-z0-9_])"
    r"|(?:个)?(?:百分点|基点)"
    r"|(?:usd|hkd|cny|rmb|eur|gbp|jpy|cad|aud|sgd|chf|usdt)(?![a-z0-9_])"
    r"|(?:美元|美金|港元|港币|人民币|欧元|英镑|日元|元|块|刀)"
    r"|(?:dte|days?|trading[ \u00a0\u3000]+days?|calendar[ \u00a0\u3000]+days?|weeks?|months?|years?|hours?|hrs?|mins?|minutes?|secs?|seconds?)(?![a-z0-9_])"
    r"|(?:个)?(?:交易日|自然日|工作日|星期|礼拜|月|小时|钟头|季度)"
    r"|(?:天|日|周|年|分钟|秒)"
    r"|(?:contracts?|shares?|lots?|strikes?|symbols?|snapshots?|decisions?|rejects?|rejections?|observations?|gaps?|times?)(?![a-z0-9_])"
    r"|(?:股|份|张|手|笔|条|次|项|家|倍|档|组|只)"
    r"|个(?:合约|标的|策略|方向|窗口|快照|样本|缺口|发现|风险|限制|点)"
    r")"
)

_BUSINESS_DIGIT_RIGHT_RE = re.compile(
    r"^(?:"
    r"\.\d"
    r"|(?:,\d{3})+(?!\d)[ \u00a0\u3000]*"
    + _BUSINESS_UNIT_SUFFIX_BODY
    + r"|(?:[ \u00a0\u3000]*[-~–—至到][ \u00a0\u3000]*|[ \u00a0\u3000]+to[ \u00a0\u3000]+)\d+(?:\.\d+)?[ \u00a0\u3000]*"
    + _BUSINESS_UNIT_SUFFIX_BODY
    + r"|[ \u00a0\u3000]*"
    + _BUSINESS_UNIT_SUFFIX_BODY
    + r"|-(?:day|days|week|weeks|month|months|year|years|hour|hours|min|mins|dte)(?![a-z0-9_])"
    r")"
)

_BUSINESS_METRIC_KEY_END_RE = re.compile(
    r"(?<![a-z0-9_])(?:"
    r"dte|min_dte|max_dte|strike|min_strike|max_strike|price|cost|threshold|signed_pct|iv|rv"
    r"|count|observed_count|snapshot_count|decision_count|unique_contracts|strike_only_count"
    r"|min_observations|min_exposure_dates|recommend_pressure_pct|recommend_strike_only_count"
    r"|recommend_strike_only_rate_pct|recommend_unique_contracts|recommend_rejection_dates"
    r"|unchanged_pressure_pct|unchanged_rejection_rate_pct|max_price_age_hours"
    r")$"
)


def _is_en_account_head(text: str) -> bool:
    for noun in _EN_ACCOUNT_NOUNS:
        if not text.endswith(noun):
            continue
        pos = len(text) - len(noun)
        if pos == 0 or text[pos - 1] not in _ASCII_WORD_CHARS:
            return True
        if _EN_ACCOUNT_PREFIX_END_RE.search(text[:pos].rstrip(" _-")):
            return True
    return False


def _has_explicit_account_left(left: str) -> bool:
    core = left.rstrip(_HWS)
    if core and core[-1] in _OPEN_QUOTE_CHARS:
        core = core[:-1].rstrip(_HWS)
    if not core:
        return False

    if _ZH_ACCOUNT_NOUN_END_RE.search(core):
        return True

    if core[-1] in "为是:=：#":
        before_conn = core[:-1].rstrip(_HWS)
        if _ZH_ACCOUNT_NOUN_OPT_SUFFIX_END_RE.search(before_conn):
            return True
        if _ZH_SELF_ACCOUNT_END_RE.search(before_conn):
            return True
        for sub in _ZH_OPT_SUBNOUN_SUFFIXES:
            if before_conn.endswith(sub) and _ZH_SELF_ACCOUNT_END_RE.search(
                before_conn[: -len(sub)].rstrip(_HWS)
            ):
                return True

    step1 = core[:-1].rstrip(_HWS) if core[-1] in ":=：#-" else core
    step2 = step1
    for cop in _EN_COPULAS:
        if step1.endswith(cop):
            before_cop = step1[: -len(cop)]
            if before_cop and before_cop[-1] in _HWS:
                step2 = before_cop.rstrip(_HWS)
                break
    if _is_en_account_head(step2):
        return True
    for sub in _EN_ACCOUNT_SUBNOUNS:
        if step2.endswith(sub) and _is_en_account_head(step2[: -len(sub)].rstrip(" _-")):
            return True
    return False


def _strip_numeric_sign_or_currency_prefix(left: str) -> str:
    trimmed = left.rstrip(_HWS)
    after_sign = trimmed[:-1] if trimmed and trimmed[-1] in "+-" else trimmed
    before_currency = after_sign.rstrip(_HWS)
    match = _CURRENCY_PREFIX_END_RE.search(before_currency)
    if match is not None:
        return before_currency[: match.start()]
    return after_sign


def _has_business_digit_left(left: str) -> bool:
    if _DIGIT_DOT_END_RE.search(left):
        return True
    trimmed = left.rstrip(_HWS)
    had_trailing_hws = len(trimmed) < len(left)
    if had_trailing_hws and _DTE_END_RE.search(trimmed):
        return True
    has_sign = bool(trimmed) and trimmed[-1] in "+-"
    after_sign = trimmed[:-1] if has_sign else trimmed
    before_sign_trimmed = after_sign.rstrip(_HWS)
    had_hws_before = len(before_sign_trimmed) < len(after_sign) if has_sign else had_trailing_hws
    if _CURRENCY_SYMBOL_END_RE.search(before_sign_trimmed):
        return True
    if had_hws_before and _CURRENCY_CODE_END_RE.search(before_sign_trimmed):
        return True
    if before_sign_trimmed and before_sign_trimmed[-1] in ":=：":
        metric_prefix = before_sign_trimmed[:-1].rstrip(_HWS)
        if _BUSINESS_METRIC_KEY_END_RE.search(metric_prefix):
            return True
    return False


def _is_explicit_business_digit_occurrence(haystack_casefold: str, start: int, end: int) -> bool:
    """Return True iff a single-digit occurrence is an unambiguous P1 business quantity, not an identity label."""
    left = haystack_casefold[:start]
    right = haystack_casefold[end:]
    if _has_explicit_account_left(left):
        return False
    left_without_prefix = _strip_numeric_sign_or_currency_prefix(left)
    if left_without_prefix != left and _has_explicit_account_left(left_without_prefix):
        return False
    return bool(_BUSINESS_DIGIT_RIGHT_RE.match(right) or _has_business_digit_left(left))


def _contains_literal_token(haystack_casefold: str, needle_casefold: str) -> bool:
    if len(needle_casefold) >= 4:
        return needle_casefold in haystack_casefold
    # Short identifiers (1-3 chars, e.g. valid single-char account label "a" or "5" or "lx") use token
    # boundaries to avoid false positives inside unrelated words or anonymous aliases ("account_a")
    # while catching standalone identifier leaks.
    escaped = re.escape(needle_casefold)
    if len(needle_casefold) == 1 and needle_casefold.isdigit():
        # Evaluate every standalone single-digit occurrence independently (no whole-sentence exemption):
        # allow unambiguous P1 business quantities/units/decimals/versions, block standalone or identity contexts.
        for match in re.finditer(rf"(?<![a-z0-9_]){escaped}(?![a-z0-9_])", haystack_casefold):
            if not _is_explicit_business_digit_occurrence(haystack_casefold, match.start(), match.end()):
                return True
        return False
    return bool(re.search(rf"(?<![a-z0-9_]){escaped}(?![a-z0-9_])", haystack_casefold))


def validate_egress_text(
    text: Any,
    *,
    field_name: str,
    forbidden_literals: Iterable[str] | None = None,
    reject_control_commands: bool = True,
    max_length: int = DEFAULT_MAX_TEXT_LENGTH,
    allow_newlines: bool = False,
) -> str:
    """Fail-closed safety validation for any text entering or leaving the analysis boundary."""
    if not isinstance(text, str):
        raise AnalysisExportError(
            "EGRESS_UNVERIFIABLE_TYPE",
            f"{field_name} must be a string",
            details={"field": field_name},
        )
    if len(text) > max_length:
        raise AnalysisExportError(
            "EGRESS_TEXT_TOO_LONG",
            f"{field_name} exceeds maximum allowed length {max_length}",
            details={"field": field_name, "length": len(text), "max_length": max_length},
        )
    if _BIDI_RE.search(text):
        raise AnalysisExportError(
            "EGRESS_CONTROL_CHAR_FORBIDDEN",
            f"{field_name} contains forbidden bidirectional control character",
            details={"field": field_name, "category": "bidi_control"},
        )
    if _ZERO_WIDTH_RE.search(text) or _INVISIBLE_MN_RE.search(text) or any(
        unicodedata.category(ch) == "Cf" for ch in text
    ):
        raise AnalysisExportError(
            "EGRESS_CONTROL_CHAR_FORBIDDEN",
            f"{field_name} contains forbidden zero-width/format character",
            details={"field": field_name, "category": "zero_width"},
        )
    if _CONTROL_CHAR_RE.search(text):
        raise AnalysisExportError(
            "EGRESS_CONTROL_CHAR_FORBIDDEN",
            f"{field_name} contains forbidden control character",
            details={"field": field_name, "category": "control_char"},
        )
    if not allow_newlines and ("\n" in text or "\r" in text or "\t" in text):
        raise AnalysisExportError(
            "EGRESS_CONTROL_CHAR_FORBIDDEN",
            f"{field_name} contains disallowed whitespace control character",
            details={"field": field_name, "category": "newline_or_tab"},
        )

    variants = _normalize_variants(text)
    prepared_literals = _prepare_forbidden_literals(forbidden_literals)
    if prepared_literals:
        for variant in variants:
            folded = variant.casefold()
            for _, needle in prepared_literals:
                if _contains_literal_token(folded, needle):
                    raise AnalysisExportError(
                        "EGRESS_SENSITIVE_LITERAL_BLOCKED",
                        f"{field_name} contains forbidden trusted-domain identifier",
                        details={"field": field_name, "category": "trusted_literal"},
                    )

    pattern_groups: list[tuple[str, tuple[tuple[str, re.Pattern[str]], ...]]] = [
        ("credential", _CREDENTIAL_PATTERNS),
        ("identity", _IDENTITY_PATTERNS),
        ("network", _NETWORK_PATTERNS),
        ("path", _PATH_PATTERNS),
    ]
    if reject_control_commands:
        pattern_groups.append(("control_command", _CONTROL_COMMAND_PATTERNS))

    for variant in variants:
        for group_name, patterns in pattern_groups:
            for rule_name, pattern in patterns:
                if pattern.search(variant):
                    raise AnalysisExportError(
                        f"EGRESS_{group_name.upper()}_BLOCKED",
                        f"{field_name} blocked by egress rule {group_name}:{rule_name}",
                        details={"field": field_name, "category": group_name, "rule": rule_name},
                    )

    return text


_ARRAY_INDEX_RE = re.compile(r"\[\d+\]")

_CLI_METADATA_CLOSED_VALUE_VALIDATORS: dict[str, Callable[[str], bool]] = {
    "account_alias": lambda value: value in ALLOWED_ACCOUNT_ALIASES,
    "scope.account_alias": lambda value: value in ALLOWED_ACCOUNT_ALIASES,
    "market": lambda value: value in ALLOWED_MARKETS,
    "scope.market": lambda value: value in ALLOWED_MARKETS,
    "kind": lambda value: value in {"weekly", "instant"},
}


def _normalize_relative_path(path: str, *, context: str) -> str:
    prefix = f"{context}."
    rel = path[len(prefix):] if path.startswith(prefix) else ""
    return _ARRAY_INDEX_RE.sub("[]", rel)


def validate_egress_payload(
    payload: Any,
    *,
    context: str,
    forbidden_literals: Iterable[str] | None = None,
    reject_control_commands: bool = True,
    max_text_length: int = DEFAULT_MAX_TEXT_LENGTH,
    allow_newlines: bool = False,
    max_depth: int = DEFAULT_MAX_DEPTH,
    max_nodes: int = DEFAULT_MAX_NODES,
    allowed_keys: Iterable[str] | None = None,
    trusted_value_validators: Mapping[str, Callable[[str], bool]] | None = None,
) -> None:
    """Recursively validate an outbound JSON-compatible structure with fail-closed rules."""
    prepared_literals = _prepare_forbidden_literals(forbidden_literals)
    literal_strings = tuple(raw for raw, _ in prepared_literals)
    numeric_forbidden_literals = frozenset(
        norm for _, norm in prepared_literals if norm.isdigit() and len(norm) >= 4
    )
    effective_allowed_keys: frozenset[str] | None = None
    effective_value_validators: Mapping[str, Callable[[str], bool]] | None = trusted_value_validators
    if allowed_keys is not None:
        effective_allowed_keys = frozenset(allowed_keys)
    elif context == "cli_metadata":
        effective_allowed_keys = CLI_METADATA_ALLOWED_KEYS
        if effective_value_validators is None:
            effective_value_validators = _CLI_METADATA_CLOSED_VALUE_VALIDATORS
    visited = 0

    def _walk(node: Any, path: str, depth: int) -> None:
        nonlocal visited
        visited += 1
        if visited > max_nodes:
            raise AnalysisExportError(
                "EGRESS_PAYLOAD_TOO_LARGE",
                f"{context} exceeds maximum node budget",
                details={"context": context},
            )
        if depth > max_depth:
            raise AnalysisExportError(
                "EGRESS_PAYLOAD_TOO_DEEP",
                f"{context} exceeds maximum nesting depth",
                details={"context": context},
            )
        if node is None or isinstance(node, bool):
            return
        if isinstance(node, int):
            if numeric_forbidden_literals:
                leaf_key = path.rsplit(".", 1)[-1].split("[", 1)[0]
                if not (effective_allowed_keys is not None and leaf_key in _SAFE_NUMERIC_METRIC_KEYS):
                    if str(node) in numeric_forbidden_literals:
                        raise AnalysisExportError(
                            "EGRESS_SENSITIVE_LITERAL_BLOCKED",
                            f"{path} contains forbidden trusted-domain numeric identifier",
                            details={"field": path, "category": "trusted_literal"},
                        )
            return
        if isinstance(node, float):
            if not math.isfinite(node):
                raise AnalysisExportError(
                    "EGRESS_NON_FINITE_NUMBER",
                    f"{path} contains non-finite float",
                    details={"field": path},
                )
            return
        if isinstance(node, str):
            value_literals: tuple[str, ...] = literal_strings
            if effective_value_validators is not None:
                rel_path = _normalize_relative_path(path, context=context)
                validator = effective_value_validators.get(rel_path)
                if validator is not None:
                    if validator(node):
                        value_literals = ()
                    else:
                        validate_egress_text(
                            node,
                            field_name=path,
                            forbidden_literals=literal_strings,
                            reject_control_commands=reject_control_commands,
                            max_length=max_text_length,
                            allow_newlines=allow_newlines,
                        )
                        raise AnalysisExportError(
                            "EGRESS_SCHEMA_VALUE_INVALID",
                            f"{path} value violates closed protocol enum",
                            details={"field": path, "context": context},
                        )
            validate_egress_text(
                node,
                field_name=path,
                forbidden_literals=value_literals,
                reject_control_commands=reject_control_commands,
                max_length=max_text_length,
                allow_newlines=allow_newlines,
            )
            return
        if isinstance(node, list):
            for idx, item in enumerate(node):
                _walk(item, f"{path}[{idx}]", depth + 1)
            return
        if isinstance(node, dict):
            for key, value in node.items():
                if not isinstance(key, str):
                    raise AnalysisExportError(
                        "EGRESS_UNVERIFIABLE_KEY",
                        f"{path} has non-string object key",
                        details={"field": path},
                    )
                child_path = f"{path}.{key}"
                key_is_allowlisted = effective_allowed_keys is not None and key in effective_allowed_keys
                validate_egress_text(
                    key,
                    field_name=f"{path}.<key>",
                    forbidden_literals=() if key_is_allowlisted else literal_strings,
                    reject_control_commands=reject_control_commands,
                    max_length=256,
                    allow_newlines=False,
                )
                _check_sensitive_object_key(key, field_path=child_path)
                if context == "cli_metadata":
                    if key == "account_alias" or _normalize_key_compact(key) == "accountalias":
                        if not isinstance(value, str) or value not in ALLOWED_ACCOUNT_ALIASES:
                            raise AnalysisExportError(
                                "EGRESS_IDENTITY_BLOCKED",
                                f"{child_path} must be an allowed anonymous account alias",
                                details={"field": child_path, "context": context, "category": "identity", "rule": "account_alias_enum"},
                            )
                    elif key == "scope" and not isinstance(value, dict):
                        raise AnalysisExportError(
                            "EGRESS_UNVERIFIABLE_TYPE",
                            f"{child_path} must be a JSON object in {context}",
                            details={"field": child_path, "context": context},
                        )
                    elif key == "market" and (not isinstance(value, str) or value not in ALLOWED_MARKETS):
                        raise AnalysisExportError(
                            "EGRESS_METADATA_VALUE_INVALID",
                            f"{child_path} must be an allowed market in {context}",
                            details={"field": child_path, "context": context},
                        )
                _walk(value, child_path, depth + 1)
                if isinstance(value, str) or (isinstance(value, (int, float)) and not isinstance(value, bool)):
                    pair_text = f"{key}={value}"
                    pair_forbidden = () if key_is_allowlisted else literal_strings
                    validate_egress_text(
                        pair_text,
                        field_name=child_path,
                        forbidden_literals=pair_forbidden,
                        reject_control_commands=reject_control_commands,
                        max_length=max_text_length + len(key) + 1,
                        allow_newlines=allow_newlines,
                    )
                if effective_allowed_keys is not None and key not in effective_allowed_keys:
                    raise AnalysisExportError(
                        "EGRESS_METADATA_KEY_FORBIDDEN",
                        f"{child_path} key is not permitted in {context}",
                        details={"field": child_path, "context": context},
                    )
            return
        raise AnalysisExportError(
            "EGRESS_UNVERIFIABLE_TYPE",
            f"{path} has unsupported type {type(node).__name__}",
            details={"field": path},
        )

    _walk(payload, context, 0)


__all__ = [
    "CLI_METADATA_ALLOWED_KEYS",
    "DEFAULT_MAX_DEPTH",
    "DEFAULT_MAX_NODES",
    "DEFAULT_MAX_TEXT_LENGTH",
    "validate_egress_payload",
    "validate_egress_text",
]
