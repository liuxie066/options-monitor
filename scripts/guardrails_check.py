#!/usr/bin/env python3
from __future__ import annotations

import argparse
import ast
import fnmatch
import hashlib
import json
import re
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parents[1]
TEXT_SUFFIXES = {
    ".cfg",
    ".conf",
    ".csv",
    ".env",
    ".ini",
    ".json",
    ".jsonl",
    ".md",
    ".plist",
    ".service",
    ".txt",
    ".rst",
    ".py",
    ".sh",
    ".toml",
    ".tsv",
    ".xml",
    ".yml",
    ".yaml",
    ".mk",
}
TEXT_FILENAMES = {"Makefile"}
LineReader = Callable[[Path], list[str]]
PathExists = Callable[[Path], bool]

# Reviewed historical artifacts predate the untracked-process-artifact contract.
LEGACY_PROCESS_ARTIFACTS = frozenset({
    "docs/reviews/auto-intake-fixes-20260922/validation.md",
    "docs/reviews/bot-tool-definition-size-20261105.md",
    "docs/reviews/bot-tool-discovery-20261105.json",
    "docs/reviews/bot-tool-discovery-20261105.md",
    "docs/reviews/bot-tool-discovery-20261105.py",
    "docs/reviews/code-review-20260922-203108.md",
})

RUNTIME_TERMS = (
    "运行入口",
    "入口配置",
    "主运行入口",
    "runtime entry",
    "run entry",
    "entry config",
)
NEGATION_TERMS = (
    "非运行入口",
    "不是",
    "不要将",
    "禁止",
    "forbid",
    "forbidden",
    "not",
    "historical",
    "history",
    "deprecated",
    "示例",
    "example",
)
FORBIDDEN_CONFIG_MARKERS = (
    "config.json",
    "config.scheduled",
    "config.market_us",
    "config.market_hk",
)

LIVING_DOC_HISTORY_HEADING = "## 迁移与历史兼容"
REPO_PATH_PREFIXES = (
    "src/",
    "domain/",
    "scripts/",
    "tests/",
    ".github/",
    "configs/",
    "agent-runtime/",
)
_MARKDOWN_LINK_RE = re.compile(r"\[[^]]+\]\(([^)]+)\)")
_INLINE_CODE_RE = re.compile(r"(?<!`)`([^`\n]+)`(?!`)")
_PATH_LIFECYCLE_PREFIX_RE = re.compile(
    r"(?:\b(?:historical|removed|deleted|retired|deprecated|proposed|planned|example)\b"
    r"|历史(?:路径|文件)?|已删除|已移除|已退役|已弃用|拟新增|计划新增|待新增|示例)"
    r"\s*[:：]?\s*$",
    re.IGNORECASE,
)
_NONDETERMINISTIC_PATH_CHARS = frozenset("*?[]{}<>")

ROOT_RUNTIME_CONFIG_EXACT = {
    "config.assistant.json",
    "config.bot.json",
    "config.json",
    "config.us.json",
    "config.hk.json",
    "config.scheduled.json",
}

# SHA-256 fingerprints avoid re-publishing the private values this check blocks.
# The token digest corresponds to a known broker identifier that previously
# entered tracked files. Full-line fingerprints cover production snapshots
# without blocking ordinary test numbers that happen to share one value.
KNOWN_PRIVATE_TOKEN_SHA256 = {
    "01a806970fce6590f0af7cd15d336a96810218f0147e70ba665e32fefb9feb71",
}

# Lower-cased SHA-256 fingerprints of personal commit email addresses that
# entered this public repository. The original addresses must not be copied
# into tracked policy or test fixtures.
KNOWN_PRIVATE_EMAIL_SHA256 = {
    "25656499f9f41c50ab3f80ba30aa23d635f6a7c251804491afd99c32d519a65a",
    "976e5655efa1fd82592a512b235a385027e006ea07ce050bcd71d45fa4d9c70c",
}

KNOWN_PRIVATE_LINE_SHA256 = {
    "9b19f299f62267c705ea86cc4eb849e26f6a02b1578f20a9ac74ffce8d30b6f2",
    "2a7a08a8b323faea1cb3144509ed99bff332964c1c40a4d4cbb0f9f9635afd14",
    "c07135572e8789d3f7174f85e5542487cac1cd700e6bd64e80883bd80b1f8898",
    "2d3aba7adc7213770b12004eece3132390413aaf6dc7ceeb8d29cc33ce41662b",
    "01d2f0535d856c424a4214e9aff069ce3440cfe907cc68d1618a85fe62b6a267",
    "ce2feed25ba7244bd6dd00efdfb1fc172afd7aa430325e308149e2d3a389d7c2",
    "90fc60d9f64e135b14d41b36ff3fd988fc5b16fbb712c24fd35fc47a5fa3f682",
    "e8379c40054669b7dc387ec19a2594d1479c0ecda15287cb57c752acc87c4d3f",
    "d3f52111abd0cc4d9e656bac3fc96c3f65eaa090207707b18e0c59ba00f68c32",
    "3f43289b9200c28e69a3cf2dad3e3ab0ec9c9578dd9f7f93ae4ffdd9f05be197",
    "f4b84e64b1111efa4db644ee5454a56918e73ce6b1a4c71b00c5524be5cd4d5c",
    "1535deeb01fb464b700f709770d9f8138ae93a7ecf0d2a86430dffa2f292f308",
    "a36901de3b1d2cadda16f450ca5d1d3359744b5e8d11ac43e775cf06f37c2f60",
    "f49c4053151818de855302ce3248b4f7e53544bb72c011d2f28c8fb5c0fba721",
    "c810e7d8c82dc94208eb82c1368d3c596c42bb35c91e459e2920c59cd0a4dc42",
    "a6f94e8d099ddf20e07991116cdfa102f420196c7b25f1162062e5dbf0a81c65",
    "1c66818855aba589b0b6425ede42ebdcc9e514e830b6c06950a266986d9b3868",
    "331cb588fa20e449578865ae09cc3841bf08dedafc8023f817e52a305e302a67",
}

# Exact-line hashes for deliberate invalid security fixtures. Keep this narrow:
# paths are not allowlisted, so moving a real credential into a test still fails.
KNOWN_SAFE_SECRET_FIXTURE_LINE_SHA256 = {
    "365c29c8194eaf2f2faaae0a39458ad91dcedf424588e64a62925db45cd094cf",
    "975e4c7110a231ade2bea4e298bf77ced793b902cef07d72a89065e62f80969c",
}

_SENSITIVE_TOKEN_RE = re.compile(r"(?<![A-Za-z0-9])[-+]?\d+(?:\.\d+)?(?![A-Za-z0-9])")
_EMAIL_RE = re.compile(
    r"(?i)(?<![A-Z0-9._%+-])[A-Z0-9._%+-]+@[A-Z0-9.-]+\.[A-Z]{2,}(?![A-Z0-9.-])"
)
_HIGH_CONFIDENCE_CREDENTIAL_PATTERNS = (
    re.compile(r"-----BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY-----"),
    re.compile(r"(?<![A-Za-z0-9])sk-(?:proj-|svcacct-|ant-)?[A-Za-z0-9_-]{20,}"),
    re.compile(r"(?<![A-Za-z0-9])AKIA[0-9A-Z]{16}(?![0-9A-Z])"),
    re.compile(r"(?<![A-Za-z0-9])AIza[0-9A-Za-z_-]{35}(?![0-9A-Za-z_-])"),
    re.compile(r"(?<![A-Za-z0-9])gh[pousr]_[A-Za-z0-9]{30,}(?![A-Za-z0-9])"),
    re.compile(r"(?<![A-Za-z0-9])xox[baprs]-[A-Za-z0-9-]{20,}(?![A-Za-z0-9-])"),
    re.compile(r"(?<![A-Za-z0-9])sk_live_[A-Za-z0-9]{20,}(?![A-Za-z0-9])"),
    re.compile(r"[A-Za-z][A-Za-z0-9+.-]*://[^/@\s:]+:[^/@\s]+@"),
    re.compile(
        r"(?i)(?:facebook|meta)[A-Za-z0-9_.-]{0,40}"
        r"(?:app[_-]?secret|secret[_-]?id)\s*[\"']?\s*[:=]\s*[\"']?[0-9a-f]{32}"
    ),
)
_PATH_COMPONENT = r"([A-Za-z0-9._\-\u3400-\u9fff]+)"
_ABSOLUTE_HOME_RE = re.compile(rf"/(?:Users|home)/{_PATH_COMPONENT}/")
_ABSOLUTE_VOLUME_RE = re.compile(rf"/Volumes/{_PATH_COMPONENT}/")
_GENERIC_PATH_COMPONENTS = frozenset(
    {"alice", "bob", "me", "om", "user", "users", "test", "example", "runner", "workspace"}
)
ROOT_RUNTIME_CONFIG_PATTERNS = (
    "config.market_*.json",
    "config.market_*.json.deprecated",
    "config.local*.json",
    "config.*.bak.*",
)

# Declared public surface. Only these roots are compared across revisions; a
# module's surface is its ``__all__`` when that is statically resolvable, and
# otherwise its own top-level public definitions and constants.
PUBLIC_SURFACE_ROOTS = ("src", "domain", "scripts")
PUBLIC_SURFACE_LEDGER = Path("docs/public_surface_retirements.json")
PUBLIC_SURFACE_LEDGER_HEADING = "retirements"
PUBLIC_SURFACE_LEDGER_KEYS = frozenset({"module", "name", "reason"})
PUBLIC_SURFACE_WILDCARD = "*"
PUBLIC_SURFACE_MIN_REASON_LENGTH = 20
PUBLIC_SURFACE_SAMPLE_LIMIT = 12
# ``D``/``M``/``T`` can take a declared name away; ``A`` only adds surface and is
# the one status this check skips. Any other status means git is describing a
# state the check cannot interpret, and that is reported instead of skipped.
_PUBLIC_SURFACE_STATUSES = frozenset({"D", "M", "T"})
_PUBLIC_SURFACE_SKIPPED_STATUSES = frozenset({"A"})
_PUBLIC_SURFACE_SYMLINK_MODE = "120000"
_PUBLIC_SURFACE_CALLS = frozenset({"sorted", "list", "tuple", "set", "frozenset"})
_PUBLIC_SURFACE_ALL_MUTATORS = frozenset({"append", "extend", "insert", "remove", "pop", "clear"})


class PublicSurfaceUnavailable(Exception):
    """Raised when a module's declared public surface is not statically readable."""


class Violation:
    def __init__(self, path: Path, line_no: int, reason: str, line: str) -> None:
        self.path = path
        self.line_no = line_no
        self.reason = reason
        self.line = line

    def render(self) -> str:
        return f"{self.path}:{self.line_no}: {self.reason}\n  {self.line.strip()}"


def git_index_paths() -> list[Path]:
    try:
        out = subprocess.check_output(["git", "ls-files", "-z"], cwd=str(ROOT))
    except Exception as exc:
        raise SystemExit(f"[guardrails] failed to list files: {exc}")

    return [
        Path(raw.decode("utf-8", errors="surrogateescape"))
        for raw in out.split(b"\0")
        if raw
    ]


def tracked_file_paths() -> list[Path]:
    paths = git_index_paths()

    files: list[Path] = []
    for rel in paths:
        p = ROOT / rel
        if not p.is_file():
            continue
        files.append(rel)
    return files


def staged_file_paths() -> list[Path]:
    try:
        out = subprocess.check_output(
            ["git", "diff", "--cached", "--name-only", "--diff-filter=ACMR", "-z"],
            cwd=str(ROOT),
        )
    except Exception as exc:
        raise SystemExit(f"[guardrails] failed to list staged files: {exc}") from exc
    return [
        Path(raw.decode("utf-8", errors="surrogateescape"))
        for raw in out.split(b"\0")
        if raw
    ]


def text_tracked_files(paths: list[Path]) -> list[Path]:
    files: list[Path] = []
    for rel in paths:
        p = ROOT / rel
        if p.name in TEXT_FILENAMES or p.suffix in TEXT_SUFFIXES:
            files.append(p)
    return files


def text_staged_files(paths: list[Path]) -> list[Path]:
    return [
        ROOT / rel
        for rel in paths
        if rel.name in TEXT_FILENAMES or rel.suffix in TEXT_SUFFIXES
    ]


def is_root_runtime_config_path(path: Path) -> bool:
    if len(path.parts) != 1:
        return False
    name = path.name
    if name in ROOT_RUNTIME_CONFIG_EXACT:
        return True
    return any(fnmatch.fnmatchcase(name, pattern) for pattern in ROOT_RUNTIME_CONFIG_PATTERNS)


def is_doc_file(path: Path) -> bool:
    return path.suffix in {".md", ".txt", ".rst"}


def read_lines(path: Path) -> list[str]:
    return path.read_text(encoding="utf-8", errors="ignore").splitlines()


def read_staged_lines(path: Path) -> list[str]:
    rel = path.relative_to(ROOT).as_posix()
    try:
        out = subprocess.check_output(["git", "show", f":{rel}"], cwd=str(ROOT))
    except Exception as exc:
        raise SystemExit(f"[guardrails] failed to read staged file {rel}: {exc}") from exc
    return out.decode("utf-8", errors="ignore").splitlines()


def working_tree_path_exists(path: Path) -> bool:
    root = ROOT.resolve()
    candidate = (root / path).resolve()
    try:
        candidate.relative_to(root)
    except ValueError:
        return False
    return candidate.exists()


def index_path_exists(path: Path, index_paths: set[str]) -> bool:
    key = path.as_posix().rstrip("/")
    if not key or key == "." or ".." in path.parts:
        return False
    return key in index_paths or any(item.startswith(f"{key}/") for item in index_paths)


def _local_markdown_targets(
    document: Path,
    lines: list[str],
    *,
    path_exists: PathExists,
) -> tuple[list[Path], list[Violation]]:
    root = ROOT.resolve()
    targets: list[Path] = []
    issues: list[Violation] = []
    for idx, line in enumerate(lines, start=1):
        for raw_target in _MARKDOWN_LINK_RE.findall(line):
            parsed = urlsplit(raw_target.strip())
            if parsed.scheme or parsed.netloc or not parsed.path.lower().endswith(".md"):
                continue
            candidate = (document.parent / parsed.path).resolve()
            try:
                relative = candidate.relative_to(root)
            except ValueError:
                continue
            if path_exists(relative):
                targets.append(candidate)
            else:
                issues.append(
                    Violation(
                        document.relative_to(root),
                        idx,
                        "indexed living-doc target does not exist",
                        line,
                    )
                )
    return targets, issues


def living_document_paths(
    *,
    line_reader: LineReader = read_lines,
    path_exists: PathExists = working_tree_path_exists,
) -> tuple[list[Path], list[Violation]]:
    root = ROOT.resolve()
    index = root / "docs" / "INDEX.md"
    if not path_exists(Path("docs/INDEX.md")):
        return [], [
            Violation(
                Path("docs/INDEX.md"),
                1,
                "living-doc authority index does not exist",
                "<missing docs/INDEX.md>",
            )
        ]

    index_lines: list[str] = []
    for line in line_reader(index):
        if line.strip() == LIVING_DOC_HISTORY_HEADING:
            break
        index_lines.append(line)

    direct, issues = _local_markdown_targets(index, index_lines, path_exists=path_exists)
    documents = [index, *direct]
    for document in direct:
        relative = document.relative_to(root)
        if document.name != "README.md" or relative.parts[:1] != ("docs",) or len(relative.parts) < 3:
            continue
        nested, nested_issues = _local_markdown_targets(
            document,
            line_reader(document),
            path_exists=path_exists,
        )
        documents.extend(nested)
        issues.extend(nested_issues)
    return list(dict.fromkeys(documents)), issues


def _normalized_repo_path(token: str) -> Path | None:
    value = token.strip()
    if not value.startswith(REPO_PATH_PREFIXES):
        return None
    if (
        any(character.isspace() for character in value)
        or any(character in _NONDETERMINISTIC_PATH_CHARS for character in value)
        or "..." in value
    ):
        return None
    value = value.split("::", 1)[0]
    value = re.sub(r":\d+(?:-\d+)?$", "", value)
    return Path(value)


def check_living_doc_repo_paths(
    files: list[Path],
    *,
    line_reader: LineReader = read_lines,
    path_exists: PathExists = working_tree_path_exists,
) -> list[Violation]:
    issues: list[Violation] = []
    module_names: dict[Path, frozenset[str]] = {}
    for path in files:
        lines = line_reader(path)
        _, link_issues = _local_markdown_targets(path, lines, path_exists=path_exists)
        issues.extend(link_issues)
        for idx, line in enumerate(lines, start=1):
            for match in _INLINE_CODE_RE.finditer(line):
                token = match.group(1)
                relative = _normalized_repo_path(token)
                if relative is None:
                    continue
                if _PATH_LIFECYCLE_PREFIX_RE.search(line[: match.start()]):
                    continue
                if path_exists(relative):
                    _, separator, symbol = token.partition("::")
                    if separator and relative.suffix == ".py" and symbol.isidentifier():
                        try:
                            if relative not in module_names:
                                module_names[relative] = _bound_names(
                                    _parse_module("\n".join(line_reader(ROOT.resolve() / relative)))
                                )
                            if symbol in module_names[relative]:
                                continue
                            reason = "indexed living-doc Python symbol does not exist"
                        except (OSError, UnicodeError, PublicSurfaceUnavailable):
                            reason = "indexed living-doc Python symbol cannot be verified"
                        issues.append(Violation(path.relative_to(ROOT.resolve()), idx, reason, line))
                    continue
                issues.append(
                    Violation(
                        path.relative_to(ROOT.resolve()),
                        idx,
                        "indexed living-doc repository path does not exist",
                        line,
                    )
                )
    return issues


def check_runtime_entry_wording(
    files: list[Path],
    *,
    line_reader: LineReader = read_lines,
) -> list[Violation]:
    issues: list[Violation] = []
    for path in files:
        if not is_doc_file(path):
            continue
        for idx, line in enumerate(line_reader(path), start=1):
            if _has_forbidden_delta_win_rate_claim(line):
                issues.append(
                    Violation(
                        path.relative_to(ROOT),
                        idx,
                        "forbidden wording equating 1-|Delta| with win rate",
                        line,
                    )
                )
            lowered = line.lower()
            if not any(marker in lowered for marker in FORBIDDEN_CONFIG_MARKERS):
                continue
            if not any(term in lowered for term in RUNTIME_TERMS):
                continue
            if any(term in lowered for term in NEGATION_TERMS):
                continue
            issues.append(
                Violation(
                    path.relative_to(ROOT),
                    idx,
                    "forbidden runtime-entry wording for config.json/config.scheduled/config.market_*",
                    line,
                )
            )
    return issues


_DELTA_WIN_RATE_RE = re.compile(r"1\s*-\s*(?:\|\s*delta\s*\||abs\(\s*delta\s*\))", re.IGNORECASE)
_WIN_RATE_CLAIM_TERMS = ("胜率", "win rate", "win_rate")


def _has_forbidden_delta_win_rate_claim(line: str) -> bool:
    lowered = line.lower()
    if not _DELTA_WIN_RATE_RE.search(lowered):
        return False
    if not any(term in lowered for term in _WIN_RATE_CLAIM_TERMS):
        return False
    if any(term in lowered for term in NEGATION_TERMS) or any(
        term in lowered for term in ("不能", "不得", "不可", "≠", "!=", "不是", "不代表", "非", "切勿", "严禁")
    ):
        return False
    return True


def check_runtime_config_tracking(files: list[Path]) -> list[Violation]:
    issues: list[Violation] = []
    for path in files:
        if not is_root_runtime_config_path(path):
            continue
        issues.append(
            Violation(
                path,
                1,
                "root runtime config must stay untracked; commit templates under configs/examples/ instead",
                "<tracked runtime config>",
            )
        )
    return issues


def check_process_artifact_tracking(files: list[Path]) -> list[Violation]:
    return [
        Violation(path, 1, "process artifacts must stay untracked", "<tracked process artifact>")
        for path in files
        if path.as_posix().startswith(("docs/reviews/", "docs/plans/", "docs/gateflow/"))
        and path.as_posix() not in LEGACY_PROCESS_ARTIFACTS
    ]


def check_sensitive_repository_artifacts(
    files: list[Path],
    *,
    line_reader: LineReader = read_lines,
) -> list[Violation]:
    """Reject known private fingerprints and literal personal host layouts."""

    issues: list[Violation] = []
    for raw_path in files:
        path = raw_path if raw_path.is_absolute() else ROOT / raw_path
        if path.name not in TEXT_FILENAMES and path.suffix not in TEXT_SUFFIXES:
            continue
        for idx, line in enumerate(line_reader(path), start=1):
            normalized_line = " ".join(line.split())
            line_sha256 = hashlib.sha256(normalized_line.encode("utf-8")).hexdigest()
            if (
                line_sha256 in KNOWN_PRIVATE_LINE_SHA256
            ):
                issues.append(
                    Violation(
                        path.relative_to(ROOT),
                        idx,
                        "known production-derived repository line must not be tracked",
                        "<redacted private fingerprint>",
                    )
                )
            if (
                line_sha256 not in KNOWN_SAFE_SECRET_FIXTURE_LINE_SHA256
                and any(pattern.search(line) for pattern in _HIGH_CONFIDENCE_CREDENTIAL_PATTERNS)
            ):
                issues.append(
                    Violation(
                        path.relative_to(ROOT),
                        idx,
                        "high-confidence credential pattern must not be tracked",
                        "<redacted credential pattern>",
                    )
                )
            for match in _SENSITIVE_TOKEN_RE.finditer(line):
                token = match.group(0)
                if hashlib.sha256(token.encode("utf-8")).hexdigest() in KNOWN_PRIVATE_TOKEN_SHA256:
                    issues.append(
                        Violation(
                            path.relative_to(ROOT),
                            idx,
                            "known private runtime or financial fingerprint must not be tracked",
                            "<redacted private fingerprint>",
                        )
                    )
                    break
            for match in _EMAIL_RE.finditer(line):
                email = match.group(0).lower()
                if hashlib.sha256(email.encode("utf-8")).hexdigest() in KNOWN_PRIVATE_EMAIL_SHA256:
                    issues.append(
                        Violation(
                            path.relative_to(ROOT),
                            idx,
                            "known personal email fingerprint must not be tracked",
                            "<redacted private email>",
                        )
                    )
                    break
            for match in _ABSOLUTE_HOME_RE.finditer(line):
                if match.group(1).lower() not in _GENERIC_PATH_COMPONENTS:
                    issues.append(
                        Violation(
                            path.relative_to(ROOT),
                            idx,
                            "literal personal home path must use a generic placeholder",
                            "<redacted personal path>",
                        )
                    )
                    break
            for match in _ABSOLUTE_VOLUME_RE.finditer(line):
                if match.group(1).lower() not in _GENERIC_PATH_COMPONENTS:
                    issues.append(
                        Violation(
                            path.relative_to(ROOT),
                            idx,
                            "literal personal volume path must use a generic placeholder",
                            "<redacted personal path>",
                        )
                    )
                    break
    return issues


def check_git_identity_privacy() -> list[Violation]:
    """Reject a repository-effective author email already classified private."""

    try:
        result = subprocess.run(
            ["git", "config", "--get", "user.email"],
            cwd=str(ROOT),
            check=False,
            capture_output=True,
            text=True,
        )
    except Exception as exc:
        raise SystemExit(f"[guardrails] failed to read git author identity: {exc}") from exc
    email = result.stdout.strip().lower()
    if not email:
        return []
    digest = hashlib.sha256(email.encode("utf-8")).hexdigest()
    if digest not in KNOWN_PRIVATE_EMAIL_SHA256:
        return []
    return [
        Violation(
            Path(".git/config"),
            1,
            "repository-effective git author email is a known private address; use a noreply identity",
            "<redacted private email>",
        )
    ]


def _string_constant(node: ast.expr | None) -> str | None:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    return None


def _module_all_value(tree: ast.Module) -> ast.expr | None:
    for node in tree.body:
        if isinstance(node, ast.Assign):
            targets = [target for target in node.targets if isinstance(target, ast.Name)]
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            targets = [node.target]
        else:
            continue
        for target in targets:
            if isinstance(target, ast.Name) and target.id == "__all__":
                return node.value
    return None


_MODULE_SCOPE_CONTROL = (
    ast.If,
    ast.Try,
    ast.TryStar,
    ast.Match,
    ast.For,
    ast.While,
    ast.With,
    ast.AsyncWith,
    ast.AsyncFor,
)


def _module_scope_statements(tree: ast.Module):
    """Module-scope statements, descending into control flow but never into a ``def`` or ``class``.

    A name bound under ``if``/``try`` is still bound in the module namespace, so
    reading only the direct children of the module body made a guarded definition
    look like a removal.

    The set of statements to descend into has to be complete: every container the
    walk does not enter is a place a definition can hide, and a definition the
    reading never sees is a name this check does not protect.
    """
    stack = list(reversed(tree.body))
    while stack:
        node = stack.pop()
        yield node
        if isinstance(node, _MODULE_SCOPE_CONTROL):
            # ``Match`` is the one container here without a ``body``; read each
            # attribute a container may use instead of assuming which it has.
            stack.extend(reversed(getattr(node, "body", [])))
            stack.extend(reversed(getattr(node, "orelse", [])))
            stack.extend(reversed(getattr(node, "finalbody", [])))
            for handler in getattr(node, "handlers", []):
                stack.extend(reversed(handler.body))
            for case in getattr(node, "cases", []):
                stack.extend(reversed(case.body))


def _assignment_targets(node: ast.stmt) -> list[ast.expr]:
    if isinstance(node, ast.Assign):
        return list(node.targets)
    if isinstance(node, ast.AnnAssign):
        return [node.target]
    return []


def _starts_at_all(node: ast.expr) -> bool:
    """Whether ``node`` is ``__all__`` itself or an item/attribute reached through it."""
    while isinstance(node, (ast.Subscript, ast.Attribute)):
        node = node.value
    return isinstance(node, ast.Name) and node.id == "__all__"


def _module_all_unreadable_reason(tree: ast.Module) -> str | None:
    """Why a module-level ``__all__`` cannot be trusted, or ``None`` when it can.

    Only one shape is followed: a single top-level assignment to a literal that
    ``_resolve_declared_sequence`` can read. Every other way of building
    ``__all__`` is reported, because reading those as "this module declares
    nothing" would quietly stop protecting the names it still exports.
    """
    top_level = {id(node) for node in tree.body}
    assignments = 0
    for node in _module_scope_statements(tree):
        if isinstance(node, ast.AugAssign) and _starts_at_all(node.target):
            return "`__all__` is built with an augmented assignment; assign it once as a literal"
        if isinstance(node, ast.Delete) and any(_starts_at_all(target) for target in node.targets):
            return "`__all__` is deleted; the declared surface must be a single literal assignment"
        if isinstance(node, ast.Expr) and isinstance(node.value, ast.Call):
            function = node.value.func
            if (
                isinstance(function, ast.Attribute)
                and function.attr in _PUBLIC_SURFACE_ALL_MUTATORS
                and _starts_at_all(function.value)
            ):
                return f"`__all__` is mutated with .{function.attr}(...); assign it once as a literal"
        for target in _assignment_targets(node):
            if isinstance(target, ast.Name) and target.id == "__all__":
                if id(node) not in top_level:
                    return (
                        "`__all__` is assigned inside a conditional or try block; "
                        "assign it once at the top level"
                    )
                assignments += 1
            elif _starts_at_all(target):
                return (
                    f"`__all__` is modified in place with `{ast.unparse(target)}`; "
                    "assign it once as a literal"
                )
    if assignments > 1:
        return "`__all__` is assigned more than once; the declared surface must be a single literal"
    return None


def _module_literal_bindings(tree: ast.Module) -> dict[str, ast.expr]:
    """Freeze proven single-name values in assignment order, before ``__all__``."""
    bindings: dict[str, ast.expr] = {}
    for node in tree.body:
        if any(
            isinstance(target, ast.Name) and target.id == "__all__"
            for target in _assignment_targets(node)
        ):
            break
        if isinstance(node, ast.Assign) and len(node.targets) == 1:
            target = node.targets[0]
        elif isinstance(node, ast.AnnAssign):
            target = node.target
        else:
            continue
        if isinstance(target, ast.Name) and node.value is not None:
            resolved = _resolve_declared_sequence(node.value, bindings, frozenset())
            if resolved is None:
                bindings.pop(target.id, None)
            else:
                # Later rebinding must not change the value captured by an alias.
                bindings[target.id] = ast.Set(
                    elts=[ast.Constant(value=name) for name in sorted(resolved)],
                )
    return bindings


def _resolve_declared_sequence(
    node: ast.expr,
    bindings: dict[str, ast.expr],
    seen: frozenset[str],
) -> frozenset[str] | None:
    """Resolve an expression that yields declared names, or ``None`` when it cannot be read."""
    constant = _string_constant(node)
    if constant is not None:
        return frozenset({constant})
    if isinstance(node, (ast.List, ast.Tuple, ast.Set)):
        names: set[str] = set()
        for element in node.elts:
            resolved = _resolve_declared_sequence(element, bindings, seen)
            if resolved is None:
                return None
            names |= resolved
        return frozenset(names)
    if isinstance(node, ast.Starred):
        return _resolve_declared_sequence(node.value, bindings, seen)
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        left = _resolve_declared_sequence(node.left, bindings, seen)
        right = _resolve_declared_sequence(node.right, bindings, seen)
        if left is None or right is None:
            return None
        return left | right
    if isinstance(node, ast.Dict):
        keys: set[str] = set()
        for key in node.keys:
            text = _string_constant(key)
            if text is None:
                return None
            keys.add(text)
        return frozenset(keys)
    if isinstance(node, ast.Call):
        function = node.func
        if isinstance(function, ast.Name) and function.id in _PUBLIC_SURFACE_CALLS and len(node.args) == 1:
            return _resolve_declared_sequence(node.args[0], bindings, seen)
        if isinstance(function, ast.Attribute) and function.attr == "keys" and not node.args:
            return _resolve_declared_sequence(function.value, bindings, seen)
        return None
    if isinstance(node, ast.Name):
        binding = bindings.get(node.id)
        if binding is None or node.id in seen:
            return None
        return _resolve_declared_sequence(binding, bindings, seen | {node.id})
    return None


def _conventional_public_names(tree: ast.Module) -> frozenset[str]:
    """Names a module declares without ``__all__``: its own top-level public definitions.

    A ``def``/``class`` guarded by ``if``/``try`` still ships that name, so the
    walk descends into module-level control flow for definitions. Plain
    assignments are read only at the top level: a name assigned inside a guard is
    how a module spells a platform fallback (``except ImportError: fcntl = None``)
    or a temporary used by an error message, and protecting those would fail
    changes that never touched the public surface.
    """
    names: set[str] = set()
    top_level = {id(node) for node in tree.body}
    for node in _module_scope_statements(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            if not node.name.startswith("_"):
                names.add(node.name)
        elif id(node) not in top_level:
            continue
        elif isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name) and not target.id.startswith("_"):
                    names.add(target.id)
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            if not node.target.id.startswith("_"):
                names.add(node.target.id)
    return frozenset(names)


def _parse_module(source: str) -> ast.Module:
    try:
        return ast.parse(source)
    except SyntaxError as exc:
        raise PublicSurfaceUnavailable(
            f"module source does not parse ({exc.msg} at line {exc.lineno})"
        ) from exc


def _explicit_all_names(tree: ast.Module) -> frozenset[str] | None:
    """Resolved ``__all__``, or ``None`` when the module does not declare one."""
    unreadable = _module_all_unreadable_reason(tree)
    if unreadable is not None:
        raise PublicSurfaceUnavailable(unreadable)
    explicit = _module_all_value(tree)
    if explicit is None:
        return None
    resolved = _resolve_declared_sequence(explicit, _module_literal_bindings(tree), frozenset())
    if resolved is None:
        raise PublicSurfaceUnavailable(
            "`__all__` is not statically resolvable; declare it as a literal list of names "
            "so the public surface can be compared across revisions"
        )
    return resolved


def _bound_names(tree: ast.Module) -> frozenset[str]:
    """Every name the module binds at module scope, whether by definition, assignment or import.

    Control flow counts: a name bound inside ``if``/``try`` is reachable on the
    module just the same, so treating it as gone would fail a change that only
    moved the definition behind a guard.
    """
    names: set[str] = set()
    for node in _module_scope_statements(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            names.add(node.name)
        elif isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name):
                    names.add(target.id)
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            names.add(node.target.id)
        elif isinstance(node, ast.Import):
            for alias in node.names:
                names.add(alias.asname or alias.name.split(".")[0])
        elif isinstance(node, ast.ImportFrom):
            for alias in node.names:
                if alias.name != "*":
                    names.add(alias.asname or alias.name)
    return frozenset(names)


def declared_public_names(source: str) -> frozenset[str]:
    """Declared public names of one module.

    ``__all__`` wins when it is a statically resolvable literal (including
    starred references to module-level literals, ``dict.keys()`` and
    ``sorted(...)``). A module without ``__all__`` declares the top-level names
    it defines itself, so re-exports must be listed in ``__all__`` to be
    protected. Anything else raises rather than guessing.
    """
    tree = _parse_module(source)
    explicit = _explicit_all_names(tree)
    return _conventional_public_names(tree) if explicit is None else explicit


def present_public_names(source: str) -> frozenset[str]:
    """Names the module still exposes, used to decide whether a declared name disappeared.

    A module that declares ``__all__`` is held to it, so dropping a name from
    ``__all__`` is a removal. Without ``__all__`` every top-level binding counts
    -- imports included -- because a name re-exported by an alias is still
    reachable even though the module no longer defines it.
    """
    tree = _parse_module(source)
    explicit = _explicit_all_names(tree)
    return _bound_names(tree) if explicit is None else explicit


def _git_blob_text(spec: str) -> str | None:
    """Text of ``git show <spec>``, or ``None`` when that object does not exist."""
    result = subprocess.run(
        ["git", "show", spec],
        cwd=str(ROOT),
        check=False,
        capture_output=True,
    )
    if result.returncode != 0:
        return None
    return result.stdout.decode("utf-8", errors="ignore")


def _head_file_text(relative: str, *, staged: bool) -> str | None:
    if staged:
        return _git_blob_text(f":{relative}")
    path = ROOT / relative
    if not path.is_file():
        return None
    return path.read_text(encoding="utf-8", errors="ignore")


def _git_tree_mode(revision: str, relative: str) -> str | None:
    """Mode of ``relative`` in ``revision``'s tree, or ``None`` when it is not in it.

    Reads the tree alone, so it still answers when the blob is not available
    locally -- a partial clone, a pruned object store -- which is exactly the
    case that must not be mistaken for "the path is gone".
    """
    result = subprocess.run(
        ["git", "--literal-pathspecs", "ls-tree", "-z", revision, "--", relative],
        cwd=str(ROOT),
        check=False,
        capture_output=True,
    )
    if result.returncode != 0:
        raise SystemExit(
            f"[guardrails] failed to read the tree of {revision}: "
            f"{result.stderr.decode('utf-8', errors='ignore').strip()}"
        )
    entry = result.stdout.decode("utf-8", errors="surrogateescape")
    if not entry:
        return None
    return entry.split("\t", 1)[0].split(" ", 1)[0]


def _head_entry_mode(relative: str, *, staged: bool) -> str | None:
    """Git mode of the module at the revision under review, ``None`` when it is not there.

    Only the mode is asked for, so a symlink is recognisable before its content
    (the link target's path, which can pass for valid Python) is read as source.
    """
    if staged:
        result = subprocess.run(
            ["git", "--literal-pathspecs", "ls-files", "-s", "-z", "--", relative],
            cwd=str(ROOT),
            check=False,
            capture_output=True,
        )
        if result.returncode != 0 or not result.stdout:
            return None
        return result.stdout.decode("utf-8", errors="surrogateescape").split(" ", 1)[0]
    if (ROOT / relative).is_symlink():
        return _PUBLIC_SURFACE_SYMLINK_MODE
    return None


def _head_module_exists(relative: str, *, staged: bool) -> bool:
    """Whether the module is still there at the revision under review.

    Deliberately mirrors ``_head_file_text``: the index under ``--staged``, the
    working tree otherwise, so the answer cannot disagree with the content the
    check actually compared. A symlink counts as present even when it dangles --
    this check never follows links, so "still there" must not depend on where one
    points.
    """
    if staged:
        return _head_file_text(relative, staged=True) is not None
    path = ROOT / relative
    return path.is_symlink() or path.is_file()


def _git_revision_exists(revision: str) -> bool:
    result = subprocess.run(
        ["git", "cat-file", "-e", f"{revision}^{{commit}}"],
        cwd=str(ROOT),
        check=False,
        capture_output=True,
    )
    return result.returncode == 0


def _public_surface_changed_paths(base_revision: str, *, staged: bool) -> list[tuple[str, str]]:
    command = ["git", "diff", "--name-status", "--no-renames", "-z"]
    if staged:
        command.append("--cached")
    command.append(base_revision)
    command.append("--")
    command.extend(f"{root}/" for root in PUBLIC_SURFACE_ROOTS)
    result = subprocess.run(command, cwd=str(ROOT), check=False, capture_output=True)
    if result.returncode != 0:
        raise SystemExit(
            "[guardrails] failed to diff the public surface against "
            f"{base_revision}: {result.stderr.decode('utf-8', errors='ignore').strip()}"
        )
    fields = [
        field.decode("utf-8", errors="surrogateescape")
        for field in result.stdout.split(b"\0")
        if field
    ]
    return [(fields[index], fields[index + 1]) for index in range(0, len(fields) - 1, 2)]


def public_surface_removals(
    base_revision: str,
    *,
    staged: bool,
) -> tuple[list[tuple[str, str]], list[Violation]]:
    """``[(module, name)]`` declared at ``base_revision`` and gone at head, plus read issues."""
    removals: list[tuple[str, str]] = []
    issues: list[Violation] = []
    for status, relative in _public_surface_changed_paths(base_revision, staged=staged):
        if not relative.endswith(".py") or status in _PUBLIC_SURFACE_SKIPPED_STATUSES:
            continue
        if status not in _PUBLIC_SURFACE_STATUSES:
            issues.append(
                Violation(
                    Path(relative),
                    1,
                    f"git reports status {status!r} for this module, which this check cannot "
                    "interpret; finish the operation in progress and run it again",
                    status,
                )
            )
            continue
        if _git_tree_mode(base_revision, relative) == _PUBLIC_SURFACE_SYMLINK_MODE:
            issues.append(
                Violation(
                    Path(relative),
                    1,
                    "the module is a symbolic link at the base revision, so its declared "
                    "public surface cannot be compared",
                    status,
                )
            )
            continue
        if _head_entry_mode(relative, staged=staged) == _PUBLIC_SURFACE_SYMLINK_MODE:
            issues.append(
                Violation(
                    Path(relative),
                    1,
                    "the module is a symbolic link at the revision under review, so its declared "
                    "public surface cannot be compared",
                    status,
                )
            )
            continue
        base_text = _git_blob_text(f"{base_revision}:{relative}")
        if base_text is None:
            issues.append(
                Violation(
                    Path(relative),
                    1,
                    f"the module's content at base {base_revision[:12]} could not be read, so its "
                    "declared public surface cannot be compared",
                    status,
                )
            )
            continue
        head_text = _head_file_text(relative, staged=staged)
        try:
            base_names = declared_public_names(base_text)
        except PublicSurfaceUnavailable as exc:
            issues.append(
                Violation(
                    Path(relative),
                    1,
                    "declared public surface cannot be read at the base revision",
                    str(exc),
                )
            )
            continue
        try:
            head_names = present_public_names(head_text) if head_text is not None else frozenset()
        except PublicSurfaceUnavailable as exc:
            issues.append(
                Violation(
                    Path(relative),
                    1,
                    "declared public surface cannot be read at the revision under review",
                    str(exc),
                )
            )
            continue
        for name in sorted(base_names - head_names):
            removals.append((relative, name))
    return removals, issues


def _retirement_entries(
    source: str | None,
    *,
    label: str,
) -> tuple[list[dict[str, str]], list[Violation]]:
    if source is None:
        return [], []
    try:
        payload = json.loads(source)
    except json.JSONDecodeError as exc:
        return [], [
            Violation(PUBLIC_SURFACE_LEDGER, exc.lineno, f"{label}: retirement ledger is not valid JSON", exc.msg)
        ]
    if not isinstance(payload, dict) or not isinstance(payload.get(PUBLIC_SURFACE_LEDGER_HEADING), list):
        return [], [
            Violation(
                PUBLIC_SURFACE_LEDGER,
                1,
                f"{label}: retirement ledger must be an object with a '{PUBLIC_SURFACE_LEDGER_HEADING}' list",
                "<no retirements list>",
            )
        ]

    entries: list[dict[str, str]] = []
    issues: list[Violation] = []
    for index, raw in enumerate(payload[PUBLIC_SURFACE_LEDGER_HEADING], start=1):
        rendered = json.dumps(raw, ensure_ascii=False, sort_keys=True)
        if not isinstance(raw, dict) or set(raw) != PUBLIC_SURFACE_LEDGER_KEYS:
            issues.append(
                Violation(
                    PUBLIC_SURFACE_LEDGER,
                    1,
                    f"{label}: retirement entry #{index} must have exactly "
                    f"{sorted(PUBLIC_SURFACE_LEDGER_KEYS)}",
                    rendered,
                )
            )
            continue
        module = raw["module"]
        name = raw["name"]
        reason = raw["reason"]
        if not all(isinstance(value, str) for value in (module, name, reason)):
            issues.append(
                Violation(
                    PUBLIC_SURFACE_LEDGER,
                    1,
                    f"{label}: retirement entry #{index} must use string values",
                    rendered,
                )
            )
            continue
        if not module.endswith(".py") or module.startswith("/") or ".." in Path(module).parts:
            issues.append(
                Violation(
                    PUBLIC_SURFACE_LEDGER,
                    1,
                    f"{label}: retirement entry #{index} must name a repository-relative .py module",
                    rendered,
                )
            )
            continue
        if not module.startswith(tuple(f"{root}/" for root in PUBLIC_SURFACE_ROOTS)):
            issues.append(
                Violation(
                    PUBLIC_SURFACE_LEDGER,
                    1,
                    f"{label}: retirement entry #{index} names a module outside the checked roots "
                    f"{list(PUBLIC_SURFACE_ROOTS)}",
                    rendered,
                )
            )
            continue
        if name != PUBLIC_SURFACE_WILDCARD and not name.isidentifier():
            issues.append(
                Violation(
                    PUBLIC_SURFACE_LEDGER,
                    1,
                    f"{label}: retirement entry #{index} must name a declared identifier "
                    f"or '{PUBLIC_SURFACE_WILDCARD}' for a retired module",
                    rendered,
                )
            )
            continue
        if len(reason.strip()) < PUBLIC_SURFACE_MIN_REASON_LENGTH:
            issues.append(
                Violation(
                    PUBLIC_SURFACE_LEDGER,
                    1,
                    f"{label}: retirement entry #{index} must explain why the name is gone "
                    f"(at least {PUBLIC_SURFACE_MIN_REASON_LENGTH} characters)",
                    rendered,
                )
            )
            continue
        entries.append({"module": module, "name": name, "reason": reason})
    return entries, issues


def check_public_surface(base_revision: str, *, staged: bool = False) -> list[Violation]:
    """Require every disappeared declared public name to be recorded in the retirement ledger."""
    if not _git_revision_exists(base_revision):
        raise SystemExit(
            f"[guardrails] public-surface base revision {base_revision!r} is not available locally; "
            "fetch it before running this check"
        )
    issues: list[Violation] = []
    ledger_relative = PUBLIC_SURFACE_LEDGER.as_posix()
    base_ledger = _git_blob_text(f"{base_revision}:{ledger_relative}")
    if base_ledger is None and _git_tree_mode(base_revision, ledger_relative) is not None:
        # The ledger is in the base tree but not readable here. Reading that as
        # "no ledger at base" would empty the append-only comparison and let this
        # very change drop recorded retirements unnoticed.
        issues.append(
            Violation(
                PUBLIC_SURFACE_LEDGER,
                1,
                f"the retirement ledger at base {base_revision[:12]} could not be read, so "
                "append-only cannot be verified for this change",
                ledger_relative,
            )
        )
    base_entries, base_issues = _retirement_entries(
        base_ledger,
        label=f"base {base_revision[:12]}",
    )
    issues.extend(base_issues)
    head_entries, head_issues = _retirement_entries(
        _head_file_text(PUBLIC_SURFACE_LEDGER.as_posix(), staged=staged),
        label="head",
    )
    issues.extend(head_issues)

    head_keys = {(entry["module"], entry["name"]) for entry in head_entries}
    base_keys = {(entry["module"], entry["name"]) for entry in base_entries}
    for module, name in sorted(base_keys - head_keys):
        if name == PUBLIC_SURFACE_WILDCARD and _head_module_exists(module, staged=staged):
            # The module came back, so this entry no longer records a retirement
            # -- it would otherwise exempt every later removal from that module
            # (see the wildcard exemption below). Restoring a retired module
            # means dropping its now-false entry, and that has to be allowed --
            # but only dropping it: rewriting the '*' into some other entry for
            # the same module would just re-exempt a name that is still there.
            if not any(other == module for other, _ in head_keys):
                continue
        issues.append(
            Violation(
                PUBLIC_SURFACE_LEDGER,
                1,
                "retirement ledger entries are append-only; this recorded retirement was dropped "
                "(a '*' entry stays until the module it retires is back)",
                f"{module} :: {name}",
            )
        )

    for entry in head_entries:
        if entry["name"] != PUBLIC_SURFACE_WILDCARD:
            continue
        if _head_module_exists(entry["module"], staged=staged):
            issues.append(
                Violation(
                    PUBLIC_SURFACE_LEDGER,
                    1,
                    f"a '{PUBLIC_SURFACE_WILDCARD}' retirement is only valid when the module itself is gone, "
                    "and it still exists",
                    entry["module"],
                )
            )

    removals, removal_issues = public_surface_removals(base_revision, staged=staged)
    issues.extend(removal_issues)
    uncovered: dict[str, list[str]] = {}
    for module, name in removals:
        if (module, name) in head_keys:
            continue
        if (module, PUBLIC_SURFACE_WILDCARD) in head_keys and not _head_module_exists(
            module, staged=staged
        ):
            continue
        uncovered.setdefault(module, []).append(name)
    for module, names in sorted(uncovered.items()):
        sample = ", ".join(names[:PUBLIC_SURFACE_SAMPLE_LIMIT])
        if len(names) > PUBLIC_SURFACE_SAMPLE_LIMIT:
            sample = f"{sample}, … {len(names) - PUBLIC_SURFACE_SAMPLE_LIMIT} more"
        issues.append(
            Violation(
                Path(module),
                1,
                f"{len(names)} declared public name(s) disappeared without a retirement record in "
                f"{PUBLIC_SURFACE_LEDGER.as_posix()}",
                sample,
            )
        )
    return issues


# ---------------------------------------------------------------------------
# Provider / Ports Layer AST Boundary Guardrails (single-source scanner)
# ---------------------------------------------------------------------------

EdgeTuple = tuple[str, str, str, str]  # (file_rel, target_module, form, symbol)

PROVIDER_INFRA_MODULES: frozenset[str] = frozenset()

IN_PLACE_VENDOR_APP_MODULES: frozenset[str] = frozenset()

RETIRED_PROVIDER_MODULES = frozenset({
    # WU-2 retired facades / shells
    "src.infrastructure.futu_dataframe",
    "src.application.market_data_provider",
    "src.application.broker_provider",
    # WU-3 retired OpenD / Futu modules (24)
    "src.infrastructure.futu_gateway",
    "src.infrastructure.futu_gateway_pool",
    "src.infrastructure.opend_retcodes",
    "src.application.opend_rate_gate",
    "src.application.opend_call_coordinator",
    "src.application.futu_quote_routing",
    "src.application.plugins.market_opend",
    "src.application.plugins.market_opend.upgrade",
    "src.application.opend_expiration_cache",
    "src.application.option_chain_fetching",
    "src.application.opend_market_snapshot_fetching",
    "src.application.opend_symbol_chain_fetching",
    "src.application.opend_symbol_fetching",
    "src.application.opend_symbol_fetching_cli",
    "src.infrastructure.opend_watchdog",
    "src.application.futu_doctor",
    "src.application.futu_routing_audit",
    "src.application.plugins.broker_futu",
    "src.application.futu_portfolio_context",
    "src.application.futu_option_terms",
    "src.application.quality.opend_position_adapter",
    "src.infrastructure.futu_history_deals",
    "src.infrastructure.futu_trade_push",
    "src.application.trades.futu_detail_lookup",
    # WU-3 retired Longbridge modules (3)
    "src.application.plugins.broker_longbridge",
    "src.infrastructure.longbridge_gateway",
    "src.application.longbridge_portfolio_context",
})

ALL_TRACKED_PROVIDER_TARGET_MODULES = (
    PROVIDER_INFRA_MODULES | IN_PLACE_VENDOR_APP_MODULES | RETIRED_PROVIDER_MODULES
)

VENDOR_SDK_TOP_MODULES = frozenset({"futu", "longbridge"})

CORE_VENDOR_SDK_FUNCTION_ALLOWLIST: dict[tuple[str, str], frozenset[str]] = {
    ("src/application/plugin_runtime.py", "validate_longbridge_sdk"): frozenset({"longbridge"}),
}

FETCH_CONTROL_PRIMITIVES = frozenset({
    "check_fetch_control",
    "wait_fetch_control",
    "_FetchControlTimeout",
    "FetchControlTimeout",
    "SUPERVISED_SUBPROCESS_PARENT_ENV",
})

DOMAIN_FORBIDDEN_ROOT_SEGMENTS = frozenset({
    "src",
    "scripts",
    "plugins",
    "futu",
    "opend",
    "longbridge",
    "om_market_opend",
    "om_broker_futu",
    "om_broker_longbridge",
})

PROVIDER_PLUGIN_IDS = frozenset({
    "market-opend",
    "broker-futu",
    "broker-longbridge",
})

PROVIDER_PLUGIN_MODULE_PREFIXES = frozenset({
    "om_market_opend",
    "om_broker_futu",
    "om_broker_longbridge",
    "src.application.plugins.market_opend",
    "src.application.plugins.broker_futu",
    "src.application.plugins.broker_longbridge",
    "src.adapters.futu.market_opend",
    "src.adapters.futu.broker_futu",
    "src.adapters.longbridge",
})

CORE_PROVIDER_ADMISSION_ALLOWLIST_BY_FILE: dict[str, frozenset[str]] = {
    "src/application/provider_admission.py": PROVIDER_PLUGIN_IDS,
    "src/application/opend_upgrade_receipt.py": frozenset({"market-opend"}),
}

CORE_PROVIDER_ADMISSION_ALLOWLIST = frozenset(CORE_PROVIDER_ADMISSION_ALLOWLIST_BY_FILE)

PORTS_FORBIDDEN_VENDOR_IDENTIFIERS = frozenset({
    "futu_account_id",
    "trd_env",
    "host",
    "port",
    "OpenDOptionSnapshot",
    "FutuGateway",
    "LongbridgeGateway",
    "OpenDHistoryDealClient",
    "OpenDTradePushListener",
})

WU2_CORE_TO_PROVIDER_INFRA_WHITELIST: frozenset[EdgeTuple] = frozenset()

WU2_BUSINESS_CORE_TO_VENDOR_APP_WHITELIST: frozenset[EdgeTuple] = frozenset()


def _module_name_for_path(path: Path, root: Path) -> str:
    rel = path.relative_to(root).with_suffix("")
    parts = list(rel.parts)
    if parts and parts[-1] == "__init__":
        parts = parts[:-1]
    return ".".join(parts)


def _resolve_relative_module_name(cur_mod: str, *, is_pkg: bool, level: int, module: str | None) -> str:
    parts = cur_mod.split(".")
    base = parts if is_pkg else parts[:-1]
    if level > 1:
        base = base[: max(0, len(base) - (level - 1))]
    if module:
        return ".".join(base + module.split("."))
    return ".".join(base)


def _matches_provider_plugin_module(target: str) -> bool:
    return any(
        target == prefix or target.startswith(prefix + ".")
        for prefix in PROVIDER_PLUGIN_MODULE_PREFIXES
    )


def _call_target_string(node: ast.Call, *, keyword_names: tuple[str, ...]) -> str | None:
    if node.args:
        val = _string_constant(node.args[0])
        if val is not None:
            return val
    for kw in node.keywords:
        if kw.arg in keyword_names:
            val = _string_constant(kw.value)
            if val is not None:
                return val
    return None


def _unwind_attribute_chain(node: ast.Attribute) -> tuple[str, list[str]] | None:
    attrs: list[str] = []
    cur: ast.expr = node
    while isinstance(cur, ast.Attribute):
        attrs.append(cur.attr)
        cur = cur.value
    if not isinstance(cur, ast.Name):
        return None
    attrs.reverse()
    return cur.id, attrs


def _is_tracked_alias_target_module(mod: str) -> bool:
    return (
        mod in ALL_TRACKED_PROVIDER_TARGET_MODULES
        or mod == "src.application.plugin_runtime"
        or mod == "src.adapters"
        or mod.startswith("src.adapters.")
        or mod == "src.providers"
        or mod.startswith("src.providers.")
        or mod == "src.ports"
        or mod.startswith("src.ports.")
        or _matches_provider_plugin_module(mod)
    )


class _LexicalProviderBoundaryVisitor(ast.NodeVisitor):
    """Lexically-scoped AST walker matching Python class-scope & function-closure rules."""

    def __init__(self, *, rel: str, cur_mod: str, is_pkg: bool) -> None:
        self.rel = rel
        self.cur_mod = cur_mod
        self.is_pkg = is_pkg
        self.edges: list[tuple[EdgeTuple, int]] = []
        self.edges_with_context: list[tuple[EdgeTuple, int, str]] = []
        self._scope_names: list[str] = []
        # Each frame is (kind, current_bindings, closure_bindings):
        # - kind in {"module", "function", "class", "comp"}
        # - Python class bodies are NEVER enclosing lexical scopes for nested defs/lambdas.
        # - Enclosing function bodies expose their full-body closure_bindings to nested defs.
        self.scopes: list[tuple[str, dict[str, str | None], dict[str, str | None]]] = [
            ("module", {}, {})
        ]

    def _append_edge(self, edge: EdgeTuple, lineno: int) -> None:
        self.edges.append((edge, lineno))
        enclosing = ".".join(self._scope_names) if self._scope_names else ""
        self.edges_with_context.append((edge, lineno, enclosing))

    def _bind_import_node(self, node: ast.Import | ast.ImportFrom, scope: dict[str, str | None], *, record: bool) -> None:
        lineno = getattr(node, "lineno", 1)
        if isinstance(node, ast.Import):
            for alias in node.names:
                if record:
                    self._append_edge((self.rel, alias.name, "import", "<module>"), lineno)
                if alias.asname:
                    scope[alias.asname] = alias.name
                else:
                    top = alias.name.split(".", 1)[0]
                    scope[top] = top
        elif isinstance(node, ast.ImportFrom):
            base = (
                _resolve_relative_module_name(
                    self.cur_mod, is_pkg=self.is_pkg, level=node.level, module=node.module
                )
                if node.level
                else (node.module or "")
            )
            for alias in node.names:
                if alias.name == "*":
                    if record:
                        self._append_edge((self.rel, base, "from_import", "*"), lineno)
                    continue
                full = f"{base}.{alias.name}" if base else alias.name
                local_name = alias.asname or alias.name
                scope[local_name] = full
                if record:
                    if (
                        full in ALL_TRACKED_PROVIDER_TARGET_MODULES
                        or full == "src.adapters"
                        or full.startswith("src.adapters.")
                        or full == "src.providers"
                        or full.startswith("src.providers.")
                        or _matches_provider_plugin_module(full)
                    ):
                        self._append_edge((self.rel, full, "from_module", "<module>"), lineno)
                    else:
                        self._append_edge((self.rel, base, "from_import", alias.name), lineno)

    def _lookup_entry(self, name: str) -> tuple[bool, str | None]:
        last_idx = len(self.scopes) - 1
        for idx in range(last_idx, -1, -1):
            kind, current, closure = self.scopes[idx]
            if idx == last_idx:
                if name in current:
                    return True, current[name]
            else:
                if kind == "class":
                    # Python class bodies do not participate in lexical closure lookup.
                    continue
                if name in closure:
                    return True, closure[name]
                if name in current:
                    return True, current[name]
        return False, None

    def _lookup(self, name: str) -> str | None:
        found, val = self._lookup_entry(name)
        return val if found else None

    def _resolve_value_name(self, name: str) -> str | None:
        found, val = self._lookup_entry(name)
        if found:
            return val
        if name == "__import__":
            return "builtins.__import__"
        return None

    def _is_shadowed(self, name: str) -> bool:
        found, _ = self._lookup_entry(name)
        return found

    def _shadow_target_in(
        self,
        target: ast.expr,
        scope: dict[str, str | None],
        *,
        preserve_existing: bool = False,
    ) -> None:
        if isinstance(target, ast.Name):
            if not preserve_existing or scope.get(target.id) is None:
                scope[target.id] = None
        elif isinstance(target, (ast.Tuple, ast.List)):
            for elt in target.elts:
                self._shadow_target_in(elt, scope, preserve_existing=preserve_existing)
        elif isinstance(target, ast.Starred):
            self._shadow_target_in(target.value, scope, preserve_existing=preserve_existing)

    def _shadow_target(self, target: ast.expr) -> None:
        self._shadow_target_in(target, self.scopes[-1][1])

    def _lookup_in_enclosing_scopes_entry(self, name: str) -> tuple[bool, str | None]:
        for idx in range(len(self.scopes) - 1, -1, -1):
            kind, current, closure = self.scopes[idx]
            if kind == "class":
                # Python class bodies do not participate in lexical closure lookup.
                continue
            if name in closure:
                return True, closure[name]
            if name in current:
                return True, current[name]
        return False, None

    def _lookup_in_enclosing_scopes(self, name: str) -> str | None:
        found, val = self._lookup_in_enclosing_scopes_entry(name)
        return val if found else None

    def _collect_local_bindings_pass1(
        self, stmts: list[ast.stmt], scope: dict[str, str | None], *, include_shadows: bool
    ) -> None:
        for stmt in stmts:
            if isinstance(stmt, (ast.Import, ast.ImportFrom)):
                self._bind_import_node(stmt, scope, record=False)
            elif include_shadows and isinstance(stmt, ast.Assign):
                for target in stmt.targets:
                    self._shadow_target_in(target, scope, preserve_existing=True)
            elif include_shadows and isinstance(stmt, ast.AnnAssign) and stmt.value is not None:
                self._shadow_target_in(stmt.target, scope, preserve_existing=True)
            elif include_shadows and isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                if scope.get(stmt.name) is None:
                    scope[stmt.name] = None
            elif isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                continue
            elif isinstance(stmt, (ast.If, ast.For, ast.AsyncFor, ast.While)):
                # Conditional/loop branches may not execute; still collect tracked imports,
                # but do not erase already-collected bindings with conditional shadows.
                self._collect_local_bindings_pass1(stmt.body, scope, include_shadows=False)
                self._collect_local_bindings_pass1(stmt.orelse, scope, include_shadows=False)
            elif isinstance(stmt, (ast.With, ast.AsyncWith)):
                if include_shadows:
                    for item in stmt.items:
                        if item.optional_vars is not None:
                            self._shadow_target_in(item.optional_vars, scope, preserve_existing=True)
                self._collect_local_bindings_pass1(stmt.body, scope, include_shadows=include_shadows)
            elif isinstance(stmt, ast.Try):
                self._collect_local_bindings_pass1(stmt.body, scope, include_shadows=False)
                for handler in stmt.handlers:
                    self._collect_local_bindings_pass1(handler.body, scope, include_shadows=False)
                self._collect_local_bindings_pass1(stmt.orelse, scope, include_shadows=False)
                self._collect_local_bindings_pass1(stmt.finalbody, scope, include_shadows=False)
            elif hasattr(ast, "TryStar") and isinstance(stmt, ast.TryStar):
                self._collect_local_bindings_pass1(stmt.body, scope, include_shadows=False)
                for handler in stmt.handlers:
                    self._collect_local_bindings_pass1(handler.body, scope, include_shadows=False)
                self._collect_local_bindings_pass1(stmt.orelse, scope, include_shadows=False)
                self._collect_local_bindings_pass1(stmt.finalbody, scope, include_shadows=False)
            elif hasattr(ast, "Match") and isinstance(stmt, ast.Match):
                for case in stmt.cases:
                    self._collect_local_bindings_pass1(case.body, scope, include_shadows=False)

    def _resolve_prebind_expr(
        self,
        expr: ast.expr,
        scope: dict[str, str | None],
        *,
        use_enclosing: bool,
    ) -> str | None:
        def _resolve_name(name: str) -> str | None:
            if name in scope:
                return scope[name]
            if use_enclosing:
                found, val = self._lookup_in_enclosing_scopes_entry(name)
                if found:
                    return val
            if name == "__import__":
                return "builtins.__import__"
            return None

        if isinstance(expr, ast.Name):
            return _resolve_name(expr.id)
        if isinstance(expr, ast.Attribute):
            unwound = _unwind_attribute_chain(expr)
            if unwound is not None:
                root_name, attrs = unwound
                base = _resolve_name(root_name)
                if base:
                    return f"{base}.{'.'.join(attrs)}"
        return None

    def _resolve_alias_assignments_pass2(
        self,
        stmts: list[ast.stmt],
        scope: dict[str, str | None],
        *,
        include_shadows: bool,
        use_enclosing: bool,
    ) -> bool:
        changed = False
        for stmt in stmts:
            if isinstance(stmt, ast.Assign):
                for target in stmt.targets:
                    if isinstance(target, ast.Name) and isinstance(stmt.value, (ast.Name, ast.Attribute)):
                        mapped = self._resolve_prebind_expr(
                            stmt.value, scope, use_enclosing=use_enclosing
                        )
                        if mapped is not None and scope.get(target.id) != mapped:
                            scope[target.id] = mapped
                            changed = True
            elif isinstance(stmt, ast.AnnAssign) and stmt.value is not None:
                if isinstance(stmt.target, ast.Name) and isinstance(stmt.value, (ast.Name, ast.Attribute)):
                    mapped = self._resolve_prebind_expr(
                        stmt.value, scope, use_enclosing=use_enclosing
                    )
                    if mapped is not None and scope.get(stmt.target.id) != mapped:
                        scope[stmt.target.id] = mapped
                        changed = True
            elif isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                continue
            elif isinstance(stmt, (ast.If, ast.For, ast.AsyncFor, ast.While)):
                if self._resolve_alias_assignments_pass2(
                    stmt.body, scope, include_shadows=include_shadows, use_enclosing=use_enclosing
                ):
                    changed = True
                if self._resolve_alias_assignments_pass2(
                    stmt.orelse, scope, include_shadows=include_shadows, use_enclosing=use_enclosing
                ):
                    changed = True
            elif isinstance(stmt, (ast.With, ast.AsyncWith)):
                if self._resolve_alias_assignments_pass2(
                    stmt.body, scope, include_shadows=include_shadows, use_enclosing=use_enclosing
                ):
                    changed = True
            elif isinstance(stmt, ast.Try):
                for branch in (stmt.body, stmt.orelse, stmt.finalbody):
                    if self._resolve_alias_assignments_pass2(
                        branch, scope, include_shadows=include_shadows, use_enclosing=use_enclosing
                    ):
                        changed = True
                for handler in stmt.handlers:
                    if self._resolve_alias_assignments_pass2(
                        handler.body, scope, include_shadows=include_shadows, use_enclosing=use_enclosing
                    ):
                        changed = True
            elif hasattr(ast, "TryStar") and isinstance(stmt, ast.TryStar):
                for branch in (stmt.body, stmt.orelse, stmt.finalbody):
                    if self._resolve_alias_assignments_pass2(
                        branch, scope, include_shadows=include_shadows, use_enclosing=use_enclosing
                    ):
                        changed = True
                for handler in stmt.handlers:
                    if self._resolve_alias_assignments_pass2(
                        handler.body, scope, include_shadows=include_shadows, use_enclosing=use_enclosing
                    ):
                        changed = True
            elif hasattr(ast, "Match") and isinstance(stmt, ast.Match):
                for case in stmt.cases:
                    if self._resolve_alias_assignments_pass2(
                        case.body, scope, include_shadows=include_shadows, use_enclosing=use_enclosing
                    ):
                        changed = True
        return changed

    def _prebind_statements_non_descending(
        self,
        stmts: list[ast.stmt],
        scope: dict[str, str | None],
        *,
        include_shadows: bool,
        use_enclosing: bool = False,
    ) -> None:
        self._collect_local_bindings_pass1(stmts, scope, include_shadows=include_shadows)
        for _ in range(max(2, len(stmts) + 1)):
            if not self._resolve_alias_assignments_pass2(
                stmts, scope, include_shadows=include_shadows, use_enclosing=use_enclosing
            ):
                break

    def _bind_arg_names(self, args: ast.arguments, scope: dict[str, str | None]) -> None:
        for arg in (
            list(args.posonlyargs)
            + list(args.args)
            + list(args.kwonlyargs)
            + ([args.vararg] if args.vararg else [])
            + ([args.kwarg] if args.kwarg else [])
        ):
            scope[arg.arg] = None

    def _visit_scoped_body(
        self,
        stmts: list[ast.stmt],
        current_scope: dict[str, str | None],
        closure_scope: dict[str, str | None],
        *,
        use_enclosing: bool,
    ) -> None:
        for idx, stmt in enumerate(stmts):
            closure_scope.clear()
            closure_scope.update(current_scope)
            if idx + 1 < len(stmts):
                tail_scope: dict[str, str | None] = {}
                self._prebind_statements_non_descending(
                    stmts[idx + 1:],
                    tail_scope,
                    include_shadows=True,
                    use_enclosing=use_enclosing,
                )
                for name, val in tail_scope.items():
                    if name not in closure_scope:
                        closure_scope[name] = val
                    elif closure_scope[name] is None and val is not None:
                        closure_scope[name] = val
            self.visit(stmt)

    def visit_Module(self, node: ast.Module) -> None:
        # Preserve sequential definition-point bindings in mod_current while merging
        # trailing module-level tracked bindings into mod_closure for nested defs.
        _, mod_current, mod_closure = self.scopes[0]
        self._visit_scoped_body(node.body, mod_current, mod_closure, use_enclosing=True)

    def visit_Import(self, node: ast.Import) -> None:
        self._bind_import_node(node, self.scopes[-1][1], record=True)

    def visit_ImportFrom(self, node: ast.ImportFrom) -> None:
        self._bind_import_node(node, self.scopes[-1][1], record=True)

    def _visit_func(self, node: ast.FunctionDef | ast.AsyncFunctionDef) -> None:
        for dec in node.decorator_list:
            self.visit(dec)
        for default in list(node.args.defaults) + [d for d in node.args.kw_defaults if d is not None]:
            self.visit(default)
        for arg in (
            list(node.args.posonlyargs)
            + list(node.args.args)
            + list(node.args.kwonlyargs)
            + ([node.args.vararg] if node.args.vararg else [])
            + ([node.args.kwarg] if node.args.kwarg else [])
        ):
            if arg.annotation is not None:
                self.visit(arg.annotation)
        if node.returns is not None:
            self.visit(node.returns)
        self.scopes[-1][1][node.name] = None
        current_scope: dict[str, str | None] = {}
        closure_scope: dict[str, str | None] = {}
        self._bind_arg_names(node.args, current_scope)
        self.scopes.append(("function", current_scope, closure_scope))
        self._scope_names.append(node.name)
        try:
            self._visit_scoped_body(node.body, current_scope, closure_scope, use_enclosing=True)
        finally:
            self._scope_names.pop()
            self.scopes.pop()

    def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
        self._visit_func(node)

    def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:
        self._visit_func(node)

    def visit_Lambda(self, node: ast.Lambda) -> None:
        for default in list(node.args.defaults) + [d for d in node.args.kw_defaults if d is not None]:
            self.visit(default)
        child_scope: dict[str, str | None] = {}
        self._bind_arg_names(node.args, child_scope)
        self.scopes.append(("function", child_scope, dict(child_scope)))
        try:
            self.visit(node.body)
        finally:
            self.scopes.pop()

    def visit_ClassDef(self, node: ast.ClassDef) -> None:
        for dec in node.decorator_list:
            self.visit(dec)
        for base in node.bases:
            self.visit(base)
        for kw in node.keywords:
            self.visit(kw.value)
        self.scopes.append(("class", {}, {}))
        self._scope_names.append(f"class:{node.name}")
        try:
            for stmt in node.body:
                self.visit(stmt)
        finally:
            self._scope_names.pop()
            self.scopes.pop()
        self.scopes[-1][1][node.name] = None

    def visit_If(self, node: ast.If) -> None:
        self.visit(node.test)
        kind, current, closure = self.scopes[-1]
        before = dict(current)
        body_scope = dict(before)
        self.scopes[-1] = (kind, body_scope, closure)
        try:
            for stmt in node.body:
                self.visit(stmt)
            if node.orelse:
                else_scope = dict(before)
                self.scopes[-1] = (kind, else_scope, closure)
                for stmt in node.orelse:
                    self.visit(stmt)
                merged = dict(before)
                for name in set(body_scope) | set(else_scope):
                    b_in, e_in = name in body_scope, name in else_scope
                    b_val, e_val = body_scope.get(name), else_scope.get(name)
                    if b_in and e_in:
                        if b_val == e_val:
                            merged[name] = b_val
                        elif b_val is not None:
                            merged[name] = b_val
                        elif e_val is not None:
                            merged[name] = e_val
                        else:
                            merged[name] = None
                    elif b_in and b_val is not None:
                        merged[name] = b_val
                    elif e_in and e_val is not None:
                        merged[name] = e_val
                current.clear()
                current.update(merged)
            else:
                merged = dict(before)
                for name, val in body_scope.items():
                    if val is not None:
                        merged[name] = val
                current.clear()
                current.update(merged)
        finally:
            self.scopes[-1] = (kind, current, closure)

    def _visit_comprehension(self, generators: list[ast.comprehension], exprs: list[ast.expr]) -> None:
        if generators:
            self.visit(generators[0].iter)
        self.scopes.append(("comp", {}, {}))
        try:
            for idx, gen in enumerate(generators):
                if idx > 0:
                    self.visit(gen.iter)
                self._shadow_target(gen.target)
                for cond in gen.ifs:
                    self.visit(cond)
            for expr in exprs:
                self.visit(expr)
        finally:
            self.scopes.pop()

    def visit_ListComp(self, node: ast.ListComp) -> None:
        self._visit_comprehension(node.generators, [node.elt])

    def visit_SetComp(self, node: ast.SetComp) -> None:
        self._visit_comprehension(node.generators, [node.elt])

    def visit_GeneratorExp(self, node: ast.GeneratorExp) -> None:
        self._visit_comprehension(node.generators, [node.elt])

    def visit_DictComp(self, node: ast.DictComp) -> None:
        self._visit_comprehension(node.generators, [node.key, node.value])

    @staticmethod
    def _merge_may_execute_scopes(
        before: dict[str, str | None],
        branches: list[dict[str, str | None]],
        *,
        exhaustive: bool,
    ) -> dict[str, str | None]:
        merged = dict(before)
        all_names: set[str] = set()
        for branch in branches:
            all_names.update(branch)
        for name in all_names:
            non_none = next((branch[name] for branch in branches if branch.get(name) is not None), None)
            if non_none is not None:
                merged[name] = non_none
            elif exhaustive and branches and all(name in branch and branch[name] is None for branch in branches):
                merged[name] = None
        return merged

    def visit_For(self, node: ast.For) -> None:
        self.visit(node.iter)
        kind, current, closure = self.scopes[-1]
        before = dict(current)
        body_scope = dict(before)
        else_scope = dict(before)
        try:
            self.scopes[-1] = (kind, body_scope, closure)
            self._shadow_target(node.target)
            for stmt in node.body:
                self.visit(stmt)
            if node.orelse:
                self.scopes[-1] = (kind, else_scope, closure)
                for stmt in node.orelse:
                    self.visit(stmt)
            merged = self._merge_may_execute_scopes(
                before,
                [body_scope, else_scope] if node.orelse else [body_scope],
                exhaustive=False,
            )
            current.clear()
            current.update(merged)
        finally:
            self.scopes[-1] = (kind, current, closure)

    def visit_AsyncFor(self, node: ast.AsyncFor) -> None:
        self.visit_For(node)  # type: ignore[arg-type]

    def visit_While(self, node: ast.While) -> None:
        self.visit(node.test)
        kind, current, closure = self.scopes[-1]
        before = dict(current)
        body_scope = dict(before)
        else_scope = dict(before)
        try:
            self.scopes[-1] = (kind, body_scope, closure)
            for stmt in node.body:
                self.visit(stmt)
            if node.orelse:
                self.scopes[-1] = (kind, else_scope, closure)
                for stmt in node.orelse:
                    self.visit(stmt)
            merged = self._merge_may_execute_scopes(
                before,
                [body_scope, else_scope] if node.orelse else [body_scope],
                exhaustive=False,
            )
            current.clear()
            current.update(merged)
        finally:
            self.scopes[-1] = (kind, current, closure)

    def _visit_try_node(self, node: ast.AST) -> None:
        kind, current, closure = self.scopes[-1]
        before = dict(current)
        try_scope = dict(before)
        handler_scopes: list[dict[str, str | None]] = []
        try:
            self.scopes[-1] = (kind, try_scope, closure)
            for stmt in getattr(node, "body", ()):
                self.visit(stmt)
            normal_scope = dict(try_scope)
            orelse = getattr(node, "orelse", ())
            if orelse:
                self.scopes[-1] = (kind, normal_scope, closure)
                for stmt in orelse:
                    self.visit(stmt)
            handlers = getattr(node, "handlers", ())
            for handler in handlers:
                handler_scope = dict(before)
                for name, val in try_scope.items():
                    if val is not None:
                        handler_scope[name] = val
                self.scopes[-1] = (kind, handler_scope, closure)
                if handler.type is not None:
                    self.visit(handler.type)
                if handler.name:
                    handler_scope[handler.name] = None
                for stmt in handler.body:
                    self.visit(stmt)
                handler_scopes.append(handler_scope)
            merged = self._merge_may_execute_scopes(
                before,
                [normal_scope, *handler_scopes],
                exhaustive=True,
            )
            current.clear()
            current.update(merged)
        finally:
            self.scopes[-1] = (kind, current, closure)
        for stmt in getattr(node, "finalbody", ()):
            self.visit(stmt)

    def visit_Try(self, node: ast.Try) -> None:
        self._visit_try_node(node)

    def visit_TryStar(self, node: ast.AST) -> None:
        self._visit_try_node(node)

    def visit_Match(self, node: ast.AST) -> None:
        self.visit(getattr(node, "subject"))
        kind, current, closure = self.scopes[-1]
        before = dict(current)
        case_scopes: list[dict[str, str | None]] = []
        try:
            for case in getattr(node, "cases", ()):
                case_scope = dict(before)
                self.scopes[-1] = (kind, case_scope, closure)
                if getattr(case, "guard", None) is not None:
                    self.visit(case.guard)
                for stmt in case.body:
                    self.visit(stmt)
                case_scopes.append(case_scope)
            merged = self._merge_may_execute_scopes(before, case_scopes, exhaustive=False)
            current.clear()
            current.update(merged)
        finally:
            self.scopes[-1] = (kind, current, closure)

    def visit_With(self, node: ast.With) -> None:
        for item in node.items:
            self.visit(item.context_expr)
            if item.optional_vars is not None:
                self._shadow_target(item.optional_vars)
        for stmt in node.body:
            self.visit(stmt)

    def visit_AsyncWith(self, node: ast.AsyncWith) -> None:
        self.visit_With(node)  # type: ignore[arg-type]

    def visit_ExceptHandler(self, node: ast.ExceptHandler) -> None:
        if node.type is not None:
            self.visit(node.type)
        if node.name:
            self.scopes[-1][1][node.name] = None
        for stmt in node.body:
            self.visit(stmt)

    def _record_lazy_dict(self, target_name: str, value: ast.Dict, lineno: int) -> None:
        for item in value.values:
            item_lineno = getattr(item, "lineno", lineno)
            if (
                isinstance(item, ast.Tuple)
                and len(item.elts) >= 2
                and isinstance(item.elts[0], ast.Constant)
                and isinstance(item.elts[0].value, str)
            ):
                sym = (
                    str(item.elts[1].value)
                    if isinstance(item.elts[1], ast.Constant)
                    else "<lazy>"
                )
                self._append_edge((self.rel, item.elts[0].value, target_name, sym), item_lineno)
            elif isinstance(item, ast.Constant) and isinstance(item.value, str):
                self._append_edge((self.rel, item.value, target_name, "<lazy>"), item_lineno)

    def visit_Assign(self, node: ast.Assign) -> None:
        self.visit(node.value)
        lineno = getattr(node, "lineno", 1)
        for target in node.targets:
            if (
                isinstance(target, ast.Name)
                and target.id in {"_LAZY_EXPORTS", "_LAZY_IMPORTS"}
                and isinstance(node.value, ast.Dict)
            ):
                self._record_lazy_dict(target.id, node.value, lineno)
            elif isinstance(target, ast.Name) and isinstance(node.value, ast.Name):
                mapped = self._resolve_value_name(node.value.id)
                self.scopes[-1][1][target.id] = mapped
            elif isinstance(target, ast.Name) and isinstance(node.value, ast.Attribute):
                unwound = _unwind_attribute_chain(node.value)
                mapped_val = None
                if unwound is not None:
                    root_name, attrs = unwound
                    base = self._lookup(root_name)
                    if base:
                        mapped_val = f"{base}.{'.'.join(attrs)}"
                self.scopes[-1][1][target.id] = mapped_val
            else:
                self._shadow_target(target)

    def visit_AnnAssign(self, node: ast.AnnAssign) -> None:
        if node.annotation is not None:
            self.visit(node.annotation)
        if node.value is not None:
            self.visit(node.value)
            if (
                isinstance(node.target, ast.Name)
                and node.target.id in {"_LAZY_EXPORTS", "_LAZY_IMPORTS"}
                and isinstance(node.value, ast.Dict)
            ):
                self._record_lazy_dict(node.target.id, node.value, getattr(node, "lineno", 1))
                return
            if isinstance(node.target, ast.Name) and isinstance(node.value, ast.Name):
                self.scopes[-1][1][node.target.id] = self._resolve_value_name(node.value.id)
                return
            if isinstance(node.target, ast.Name) and isinstance(node.value, ast.Attribute):
                unwound = _unwind_attribute_chain(node.value)
                mapped_val = None
                if unwound is not None:
                    root_name, attrs = unwound
                    base = self._lookup(root_name)
                    if base:
                        mapped_val = f"{base}.{'.'.join(attrs)}"
                self.scopes[-1][1][node.target.id] = mapped_val
                return
            self._shadow_target(node.target)

    def visit_Attribute(self, node: ast.Attribute) -> None:
        unwound = _unwind_attribute_chain(node)
        if unwound is not None:
            root_name, attrs = unwound
            mapped = self._lookup(root_name)
            if mapped:
                full_dotted = f"{mapped}.{'.'.join(attrs)}"
                mod_part, attr_name = full_dotted.rsplit(".", 1)
                if _is_tracked_alias_target_module(mod_part):
                    self._append_edge(
                        (self.rel, mod_part, "alias_attr", attr_name), getattr(node, "lineno", 1)
                    )
        self.generic_visit(node)

    def visit_Call(self, node: ast.Call) -> None:
        fn = node.func
        fn_name: str | None = None
        kw_names: tuple[str, ...] = ()
        if isinstance(fn, ast.Attribute):
            if fn.attr == "require_plugin":
                unwound = _unwind_attribute_chain(fn)
                root_mapped = self._lookup(unwound[0]) if unwound is not None else None
                # Treat any `.require_plugin(...)` call as plugin admission unless explicitly
                # shadowed to an unrelated stdlib module (e.g. `import os as rt`).
                if unwound is None or root_mapped is None or root_mapped not in sys.stdlib_module_names:
                    fn_name = "require_plugin"
                    kw_names = ("plugin_id", "name")
            elif fn.attr == "import_module":
                fn_name = "import_module"
                kw_names = ("name",)
        elif isinstance(fn, ast.Name):
            mapped = self._lookup(fn.id)
            if mapped is not None:
                root_mod = mapped.split(".", 1)[0]
                if mapped == "src.application.plugin_runtime.require_plugin" or (
                    mapped.endswith(".require_plugin") and root_mod not in sys.stdlib_module_names
                ):
                    fn_name = "require_plugin"
                    kw_names = ("plugin_id", "name")
                elif mapped == "importlib.import_module" or mapped.endswith(".import_module"):
                    fn_name = "import_module"
                    kw_names = ("name",)
                elif mapped == "builtins.__import__":
                    fn_name = "__import__"
                    kw_names = ("name",)
            else:
                # Only treat bare name when not locally shadowed by an unrelated import/binding
                if not self._is_shadowed(fn.id):
                    if fn.id == "require_plugin":
                        fn_name = "require_plugin"
                        kw_names = ("plugin_id", "name")
                    elif fn.id == "import_module":
                        fn_name = "import_module"
                        kw_names = ("name",)
                    elif fn.id == "__import__":
                        fn_name = "__import__"
                        kw_names = ("name",)
        if fn_name is not None:
            target_str = _call_target_string(node, keyword_names=kw_names)
            if target_str is not None:
                self._append_edge(
                    (self.rel, target_str, fn_name, "<dynamic>"), getattr(node, "lineno", 1)
                )
        self.generic_visit(node)


def extract_provider_boundary_edges_with_context(
    path: Path, root: Path
) -> list[tuple[EdgeTuple, int, str]]:
    """Extract lexically-scoped provider boundary edges with exact AST lines and enclosing scope."""
    rel = path.relative_to(root).as_posix()
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=rel)
    cur_mod = _module_name_for_path(path, root)
    is_pkg = path.name == "__init__.py"
    visitor = _LexicalProviderBoundaryVisitor(rel=rel, cur_mod=cur_mod, is_pkg=is_pkg)
    visitor.visit(tree)
    return visitor.edges_with_context


def extract_provider_boundary_edges_with_lines(path: Path, root: Path) -> list[tuple[EdgeTuple, int]]:
    """Extract lexically-scoped provider boundary edges with exact AST line numbers."""
    return [(edge, lineno) for edge, lineno, _enclosing in extract_provider_boundary_edges_with_context(path, root)]


def extract_provider_boundary_edges(path: Path, root: Path) -> list[EdgeTuple]:
    """Extract static, alias-attribute, qualified-call, keyword-arg, and lazy edges."""
    return [edge for edge, _lineno in extract_provider_boundary_edges_with_lines(path, root)]


def _collect_provider_edges_with_lines(paths: list[Path], root: Path) -> list[tuple[EdgeTuple, int]]:
    edges: list[tuple[EdgeTuple, int]] = []
    for path in sorted(paths):
        if path.is_file():
            edges.extend(extract_provider_boundary_edges_with_lines(path, root))
    return edges


def _collect_provider_edges(paths: list[Path], root: Path) -> list[EdgeTuple]:
    return [edge for edge, _lineno in _collect_provider_edges_with_lines(paths, root)]


def _core_application_interface_files(root: Path) -> list[Path]:
    files: list[Path] = []
    for subdir in ("src/application", "src/interfaces", "src/infrastructure"):
        base = root / subdir
        if base.is_dir():
            files.extend(base.rglob("*.py"))
    return sorted(files)


def _is_in_place_vendor_or_admission(rel: str, cur_mod: str) -> bool:
    return (
        rel == "src/application/provider_admission.py"
        or rel.startswith("src/application/plugins/")
        or cur_mod in IN_PLACE_VENDOR_APP_MODULES
    )


def ports_boundary_violations(root: Path) -> list[Violation]:
    """Ensure src/ports/ is stdlib-only and free of vendor-specific identifiers."""
    ports_dir = root / "src" / "ports"
    if not ports_dir.is_dir():
        return []
    issues: list[Violation] = []
    stdlib = sys.stdlib_module_names
    for path in sorted(ports_dir.rglob("*.py")):
        rel = path.relative_to(root)
        rel_posix = rel.as_posix()
        cur_mod = _module_name_for_path(path, root)
        is_pkg = path.name == "__init__.py"
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=rel_posix)

        # Lexically-scoped import / dynamic-import check inside src/ports/
        for edge, lineno in extract_provider_boundary_edges_with_lines(path, root):
            _e_rel, target, form, _sym = edge
            if form in {"import_module", "__import__", "require_plugin"}:
                issues.append(
                    Violation(
                        rel,
                        lineno,
                        "src/ports must not perform dynamic imports or plugin admission",
                        f"{form}({target!r})",
                    )
                )

        # Also catch dynamic import calls with non-literal args via lexical scope
        class _PortsDynamicImportVisitor(ast.NodeVisitor):
            def __init__(self) -> None:
                self.scopes: list[dict[str, str | None]] = [{}]

            def _lookup(self, name: str) -> str | None:
                for sc in reversed(self.scopes):
                    if name in sc:
                        return sc[name]
                return None

            def _bind_import(self, node: ast.Import | ast.ImportFrom, sc: dict[str, str | None]) -> None:
                if isinstance(node, ast.Import):
                    for a in node.names:
                        sc[a.asname or a.name.split(".", 1)[0]] = a.name if a.asname else a.name.split(".", 1)[0]
                else:
                    base = (
                        _resolve_relative_module_name(cur_mod, is_pkg=is_pkg, level=node.level, module=node.module)
                        if node.level
                        else (node.module or "")
                    )
                    for a in node.names:
                        if a.name != "*":
                            sc[a.asname or a.name] = f"{base}.{a.name}" if base else a.name

            def visit_Module(self, node: ast.Module) -> None:
                for st in node.body:
                    if isinstance(st, (ast.Import, ast.ImportFrom)):
                        self._bind_import(st, self.scopes[0])
                for st in node.body:
                    self.visit(st)

            def visit_Import(self, node: ast.Import) -> None:
                self._bind_import(node, self.scopes[-1])

            def visit_ImportFrom(self, node: ast.ImportFrom) -> None:
                self._bind_import(node, self.scopes[-1])

            def _enter_func(self, node: ast.FunctionDef | ast.AsyncFunctionDef) -> None:
                child: dict[str, str | None] = {}
                for arg in (
                    list(node.args.posonlyargs)
                    + list(node.args.args)
                    + list(node.args.kwonlyargs)
                    + ([node.args.vararg] if node.args.vararg else [])
                    + ([node.args.kwarg] if node.args.kwarg else [])
                ):
                    child[arg.arg] = None
                self.scopes.append(child)
                try:
                    for st in node.body:
                        self.visit(st)
                finally:
                    self.scopes.pop()

            def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
                self._enter_func(node)

            def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:
                self._enter_func(node)

            def visit_ClassDef(self, node: ast.ClassDef) -> None:
                self.scopes.append({})
                try:
                    for st in node.body:
                        self.visit(st)
                finally:
                    self.scopes.pop()

            def visit_Call(self, node: ast.Call) -> None:
                fn = node.func
                flagged = False
                if isinstance(fn, ast.Attribute) and fn.attr in {"import_module", "require_plugin"}:
                    flagged = True
                elif isinstance(fn, ast.Name):
                    mapped = self._lookup(fn.id)
                    if mapped is not None:
                        if mapped in {"importlib.import_module", "builtins.__import__"} or mapped.endswith(
                            (".import_module", ".require_plugin")
                        ):
                            flagged = True
                    elif not any(fn.id in sc for sc in self.scopes) and fn.id in {
                        "import_module",
                        "__import__",
                        "require_plugin",
                    }:
                        flagged = True
                if flagged:
                    issues.append(
                        Violation(
                            rel,
                            getattr(node, "lineno", 1),
                            "src/ports must not perform dynamic imports or plugin admission",
                            ast.unparse(node),
                        )
                    )
                self.generic_visit(node)

        _PortsDynamicImportVisitor().visit(tree)

        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    top = alias.name.split(".", 1)[0]
                    if top not in stdlib and top != "__future__":
                        issues.append(
                            Violation(
                                rel,
                                getattr(node, "lineno", 1),
                                "src/ports must be stdlib-only; forbidden import",
                                f"import {alias.name}",
                            )
                        )
            elif isinstance(node, ast.ImportFrom):
                mod = (
                    _resolve_relative_module_name(cur_mod, is_pkg=is_pkg, level=node.level, module=node.module)
                    if node.level
                    else (node.module or "")
                )
                top = mod.split(".", 1)[0] if mod else ""
                if mod != "src.ports" and not mod.startswith("src.ports.") and top not in stdlib and top != "__future__":
                    issues.append(
                        Violation(
                            rel,
                            getattr(node, "lineno", 1),
                            "src/ports must be stdlib-only; forbidden from-import",
                            f"from {'.' * node.level}{node.module or ''} import ... (resolves to {mod or '<empty>'})",
                        )
                    )
            elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                if node.name in PORTS_FORBIDDEN_VENDOR_IDENTIFIERS:
                    issues.append(
                        Violation(
                            rel,
                            node.lineno,
                            "src/ports public symbol leaks vendor-specific identifier",
                            f"def {node.name}(...)",
                        )
                    )
                all_args = (
                    list(node.args.posonlyargs)
                    + list(node.args.args)
                    + list(node.args.kwonlyargs)
                    + ([node.args.vararg] if node.args.vararg else [])
                    + ([node.args.kwarg] if node.args.kwarg else [])
                )
                for arg in all_args:
                    if arg.arg in PORTS_FORBIDDEN_VENDOR_IDENTIFIERS:
                        issues.append(
                            Violation(
                                rel,
                                getattr(arg, "lineno", node.lineno),
                                "src/ports parameter name leaks vendor-specific identifier",
                                f"{node.name}(..., {arg.arg}=...)",
                            )
                        )
            elif isinstance(node, ast.ClassDef):
                if node.name in PORTS_FORBIDDEN_VENDOR_IDENTIFIERS:
                    issues.append(
                        Violation(
                            rel,
                            node.lineno,
                            "src/ports class name leaks vendor-specific identifier",
                            f"class {node.name}",
                        )
                    )
                for stmt in node.body:
                    if isinstance(stmt, ast.AnnAssign) and isinstance(stmt.target, ast.Name):
                        if stmt.target.id in PORTS_FORBIDDEN_VENDOR_IDENTIFIERS:
                            issues.append(
                                Violation(
                                    rel,
                                    stmt.lineno,
                                    "src/ports class field leaks vendor-specific identifier",
                                    f"{node.name}.{stmt.target.id}",
                                )
                            )
                    elif isinstance(stmt, ast.Assign):
                        for target in stmt.targets:
                            if isinstance(target, ast.Name) and target.id in PORTS_FORBIDDEN_VENDOR_IDENTIFIERS:
                                issues.append(
                                    Violation(
                                        rel,
                                        stmt.lineno,
                                        "src/ports class attribute leaks vendor-specific identifier",
                                        f"{node.name}.{target.id}",
                                    )
                                )
        for stmt in tree.body:
            if isinstance(stmt, ast.Assign):
                for target in stmt.targets:
                    if isinstance(target, ast.Name) and target.id in PORTS_FORBIDDEN_VENDOR_IDENTIFIERS:
                        issues.append(
                            Violation(
                                rel,
                                stmt.lineno,
                                "src/ports module symbol leaks vendor-specific identifier",
                                target.id,
                            )
                        )
            elif isinstance(stmt, ast.AnnAssign) and isinstance(stmt.target, ast.Name):
                if stmt.target.id in PORTS_FORBIDDEN_VENDOR_IDENTIFIERS:
                    issues.append(
                        Violation(
                            rel,
                            stmt.lineno,
                            "src/ports module symbol leaks vendor-specific identifier",
                            stmt.target.id,
                        )
                    )
    return issues


def domain_boundary_violations(root: Path) -> list[EdgeTuple]:
    domain_dir = root / "domain"
    if not domain_dir.is_dir():
        return []
    violations: list[EdgeTuple] = []
    for edge in _collect_provider_edges(list(domain_dir.rglob("*.py")), root):
        _rel, target, form, _sym = edge
        if form == "require_plugin":
            violations.append(edge)
            continue
        if target in {"__future__", "concurrent.futures"}:
            continue
        first = target.split(".", 1)[0]
        if first in DOMAIN_FORBIDDEN_ROOT_SEGMENTS or first.startswith(("futu_", "opend_", "longbridge_")):
            violations.append(edge)
    return sorted(set(violations))


def fetch_control_via_futu_gateway_violations(root: Path) -> list[EdgeTuple]:
    files: list[Path] = []
    if (root / "src").is_dir():
        files.extend((root / "src").rglob("*.py"))
    if (root / "domain").is_dir():
        files.extend((root / "domain").rglob("*.py"))
    violations: list[EdgeTuple] = []
    for edge in _collect_provider_edges(files, root):
        rel, target, form, sym = edge
        if rel in {"src/infrastructure/futu_gateway.py", "src/adapters/futu/gateway.py"}:
            continue
        if (
            target in {"src.infrastructure.futu_gateway", "src.adapters.futu.gateway"}
            and form in {"from_import", "alias_attr", "_LAZY_EXPORTS", "_LAZY_IMPORTS"}
            and sym in FETCH_CONTROL_PRIMITIVES
        ):
            violations.append(edge)
    return sorted(set(violations))


def retired_provider_files_on_disk_violations(root: Path) -> list[Violation]:
    issues: list[Violation] = []
    for mod in sorted(RETIRED_PROVIDER_MODULES):
        rel_base = Path(*mod.split("."))
        for candidate in (rel_base.with_suffix(".py"), rel_base / "__init__.py"):
            if (root / candidate).exists() or (root / candidate).is_symlink():
                issues.append(
                    Violation(
                        candidate,
                        1,
                        "retired provider module must not exist on disk (zero compatibility shells)",
                        mod,
                    )
                )
    return issues


def retired_provider_module_violations(root: Path) -> list[EdgeTuple]:
    files: list[Path] = []
    if (root / "src").is_dir():
        files.extend((root / "src").rglob("*.py"))
    if (root / "domain").is_dir():
        files.extend((root / "domain").rglob("*.py"))
    violations: list[EdgeTuple] = []
    for edge in _collect_provider_edges(files, root):
        _rel, target, _form, _sym = edge
        if target in RETIRED_PROVIDER_MODULES:
            violations.append(edge)
    return sorted(set(violations))


def core_vendor_plugin_admission_violations(root: Path) -> list[EdgeTuple]:
    violations: list[EdgeTuple] = []
    for edge in _collect_provider_edges(_core_application_interface_files(root), root):
        rel, target, form, sym = edge
        allowed_plugins = CORE_PROVIDER_ADMISSION_ALLOWLIST_BY_FILE.get(rel)
        if form == "require_plugin" and target in PROVIDER_PLUGIN_IDS:
            if allowed_plugins is not None and target in allowed_plugins:
                continue
            violations.append(edge)
        elif _matches_provider_plugin_module(target):
            if rel == "src/application/provider_admission.py":
                continue
            violations.append(edge)
        elif target == "src.application.plugin_runtime" and form == "alias_attr" and sym == "require_plugin":
            continue
    return sorted(set(violations))


def core_direct_providers_violations(root: Path) -> list[EdgeTuple]:
    violations: list[EdgeTuple] = []
    for edge in _collect_provider_edges(_core_application_interface_files(root), root):
        _rel, target, _form, _sym = edge
        if target == "src.providers" or target.startswith("src.providers."):
            violations.append(edge)
    return sorted(set(violations))


def core_direct_adapters_violations(root: Path) -> list[EdgeTuple]:
    violations: list[EdgeTuple] = []
    for edge in _collect_provider_edges(_core_application_interface_files(root), root):
        rel, target, _form, _sym = edge
        if rel == "src/application/provider_admission.py":
            continue
        if target == "src.adapters" or target.startswith("src.adapters."):
            violations.append(edge)
    return sorted(set(violations))


def core_direct_vendor_sdk_violations(root: Path) -> list[Violation]:
    """Forbid direct vendor SDK imports in core except exact function-level allowlist.

    Reuses the lexically-scoped boundary extractor so aliased dynamic imports
    (e.g. ``from importlib import import_module as load; load('futu')``) and
    legitimate local shadowing follow the exact same lexical rules as all other
    provider boundary checks.
    """
    issues: list[Violation] = []
    seen: set[tuple[str, int, str, str]] = set()
    sdk_edge_forms = {
        "import",
        "from_import",
        "from_module",
        "_LAZY_EXPORTS",
        "_LAZY_IMPORTS",
        "import_module",
        "__import__",
    }
    for path in _core_application_interface_files(root):
        rel = path.relative_to(root)
        rel_posix = rel.as_posix()
        for edge, lineno, enclosing_fn in extract_provider_boundary_edges_with_context(path, root):
            _e_rel, target_mod, form, _sym = edge
            if form not in sdk_edge_forms or not target_mod:
                continue
            top = target_mod.split(".", 1)[0]
            if top not in VENDOR_SDK_TOP_MODULES:
                continue
            allowed = CORE_VENDOR_SDK_FUNCTION_ALLOWLIST.get((rel_posix, enclosing_fn))
            if allowed is not None and top in allowed:
                continue
            dedup_key = (rel_posix, lineno, form, target_mod)
            if dedup_key in seen:
                continue
            seen.add(dedup_key)
            issues.append(
                Violation(
                    rel,
                    lineno,
                    "core modules must not import vendor SDKs directly "
                    "(only plugin_runtime.py::validate_longbridge_sdk is allowlisted for longbridge)",
                    f"{form}: {target_mod}",
                )
            )
    return issues


def longbridge_cross_vendor_violations(root: Path) -> list[EdgeTuple]:
    candidates: list[Path] = [
        root / "src/infrastructure/longbridge_gateway.py",
        root / "src/application/longbridge_portfolio_context.py",
    ]
    for subdir in (
        "src/adapters/longbridge",
        "src/application/plugins/broker_longbridge",
        "plugins/broker-longbridge/src",
        "src/providers/longbridge",
    ):
        base = root / subdir
        if base.is_dir():
            candidates.extend(base.rglob("*.py"))
    violations: list[EdgeTuple] = []
    for edge in _collect_provider_edges(candidates, root):
        _rel, target, _form, _sym = edge
        if target in {"__future__", "concurrent.futures"}:
            continue
        if target in {"market-opend", "broker-futu"}:
            violations.append(edge)
            continue
        segs = target.split(".")
        if any(
            seg in {"futu", "opend", "om_market_opend", "om_broker_futu", "market_opend", "broker_futu"}
            or seg.startswith(("futu_", "opend_"))
            for seg in segs
        ):
            violations.append(edge)
    return sorted(set(violations))


def futu_cross_vendor_violations(root: Path) -> list[EdgeTuple]:
    candidates: list[Path] = []
    base = root / "src/adapters/futu"
    if base.is_dir():
        candidates.extend(base.rglob("*.py"))
    violations: list[EdgeTuple] = []
    for edge in _collect_provider_edges(candidates, root):
        _rel, target, _form, _sym = edge
        if target in {"__future__", "concurrent.futures"}:
            continue
        if target == "broker-longbridge":
            violations.append(edge)
            continue
        segs = target.split(".")
        if any(
            seg in {"longbridge", "om_broker_longbridge", "broker_longbridge"}
            or seg.startswith("longbridge_")
            for seg in segs
        ):
            violations.append(edge)
    return sorted(set(violations))


def core_to_provider_infra_edges(root: Path) -> set[EdgeTuple]:
    out: set[EdgeTuple] = set()
    for path in _core_application_interface_files(root):
        rel = path.relative_to(root).as_posix()
        cur_mod = _module_name_for_path(path, root)
        if _is_in_place_vendor_or_admission(rel, cur_mod):
            continue
        for edge in extract_provider_boundary_edges(path, root):
            if edge[1] in PROVIDER_INFRA_MODULES:
                out.add(edge)
    return out


def business_core_to_vendor_app_edges(root: Path) -> set[EdgeTuple]:
    out: set[EdgeTuple] = set()
    for path in _core_application_interface_files(root):
        rel = path.relative_to(root).as_posix()
        cur_mod = _module_name_for_path(path, root)
        if _is_in_place_vendor_or_admission(rel, cur_mod):
            continue
        for edge in extract_provider_boundary_edges(path, root):
            if edge[1] in IN_PLACE_VENDOR_APP_MODULES:
                out.add(edge)
    return out


def _edge_line_map(root: Path) -> dict[EdgeTuple, int]:
    line_map: dict[EdgeTuple, int] = {}
    for subdir in ("src", "domain"):
        base = root / subdir
        if not base.is_dir():
            continue
        for path in sorted(base.rglob("*.py")):
            for edge, lineno in extract_provider_boundary_edges_with_lines(path, root):
                line_map.setdefault(edge, lineno)
    return line_map


def check_provider_layer_boundaries(
    root: Path = ROOT,
    *,
    check_stale_whitelists: bool | None = None,
) -> list[Violation]:
    """Run all WU-2 provider & ports architectural boundary guards."""
    issues: list[Violation] = []
    if check_stale_whitelists is None:
        check_stale_whitelists = root.resolve() == ROOT.resolve()

    issues.extend(ports_boundary_violations(root))
    line_map = _edge_line_map(root)

    for edge in domain_boundary_violations(root):
        rel, target, form, sym = edge
        issues.append(
            Violation(
                Path(rel),
                line_map.get(edge, 1),
                "domain must not import src, scripts, plugins, or vendor SDKs",
                f"{form}: {target} ({sym})",
            )
        )

    for edge in fetch_control_via_futu_gateway_violations(root):
        rel, target, form, sym = edge
        issues.append(
            Violation(
                Path(rel),
                line_map.get(edge, 1),
                "fetch_control primitives must be imported from src.infrastructure.fetch_control, not futu_gateway",
                f"{form}: {target}.{sym}",
            )
        )

    issues.extend(retired_provider_files_on_disk_violations(root))

    for edge in retired_provider_module_violations(root):
        rel, target, form, sym = edge
        issues.append(
            Violation(
                Path(rel),
                line_map.get(edge, 1),
                "retired provider facade/shell module must not be imported",
                f"{form}: {target} ({sym})",
            )
        )

    for edge in core_vendor_plugin_admission_violations(root):
        rel, target, form, sym = edge
        issues.append(
            Violation(
                Path(rel),
                line_map.get(edge, 1),
                "provider plugin admission is restricted to src/application/provider_admission.py "
                "(and opend_upgrade_receipt.py for market-opend only)",
                f"{form}: {target} ({sym})",
            )
        )

    for edge in core_direct_providers_violations(root):
        rel, target, form, sym = edge
        issues.append(
            Violation(
                Path(rel),
                line_map.get(edge, 1),
                "core must not import src.providers directly",
                f"{form}: {target} ({sym})",
            )
        )

    for edge in core_direct_adapters_violations(root):
        rel, target, form, sym = edge
        issues.append(
            Violation(
                Path(rel),
                line_map.get(edge, 1),
                "core must not import src.adapters directly outside src/application/provider_admission.py",
                f"{form}: {target} ({sym})",
            )
        )

    issues.extend(core_direct_vendor_sdk_violations(root))

    for edge in longbridge_cross_vendor_violations(root):
        rel, target, form, sym = edge
        issues.append(
            Violation(
                Path(rel),
                line_map.get(edge, 1),
                "longbridge modules must not cross-import futu/opend modules",
                f"{form}: {target} ({sym})",
            )
        )

    for edge in futu_cross_vendor_violations(root):
        rel, target, form, sym = edge
        issues.append(
            Violation(
                Path(rel),
                line_map.get(edge, 1),
                "futu/opend adapter modules must not cross-import longbridge modules",
                f"{form}: {target} ({sym})",
            )
        )

    actual_infra = core_to_provider_infra_edges(root)
    for edge in sorted(actual_infra - WU2_CORE_TO_PROVIDER_INFRA_WHITELIST):
        rel, target, form, sym = edge
        issues.append(
            Violation(
                Path(rel),
                line_map.get(edge, 1),
                "unexpected business-core import of provider infrastructure module",
                f"{form}: {target} ({sym})",
            )
        )
    if check_stale_whitelists:
        for edge in sorted(WU2_CORE_TO_PROVIDER_INFRA_WHITELIST - actual_infra):
            rel, target, form, sym = edge
            issues.append(
                Violation(
                    Path(rel),
                    1,
                    "stale WU2_CORE_TO_PROVIDER_INFRA_WHITELIST entry (remove it)",
                    f"{form}: {target} ({sym})",
                )
            )

    actual_app = business_core_to_vendor_app_edges(root)
    for edge in sorted(actual_app - WU2_BUSINESS_CORE_TO_VENDOR_APP_WHITELIST):
        rel, target, form, sym = edge
        issues.append(
            Violation(
                Path(rel),
                line_map.get(edge, 1),
                "unexpected business-core import of in-place vendor application module",
                f"{form}: {target} ({sym})",
            )
        )
    if check_stale_whitelists:
        for edge in sorted(WU2_BUSINESS_CORE_TO_VENDOR_APP_WHITELIST - actual_app):
            rel, target, form, sym = edge
            issues.append(
                Violation(
                    Path(rel),
                    1,
                    "stale WU2_BUSINESS_CORE_TO_VENDOR_APP_WHITELIST entry (remove it)",
                    f"{form}: {target} ({sym})",
                )
            )

    return issues


def main() -> None:
    parser = argparse.ArgumentParser(description="Guardrails checks for docs and runtime config tracking")
    parser.add_argument("--check-doc-wording", action="store_true", help="check docs wording for runtime entry")
    parser.add_argument(
        "--check-runtime-config-tracking",
        action="store_true",
        help="check that root runtime configs and new process artifacts are not tracked by git",
    )
    parser.add_argument(
        "--check-sensitive-artifacts",
        action="store_true",
        help="check tracked text for known private fingerprints and personal paths",
    )
    parser.add_argument(
        "--check-public-surface",
        action="store_true",
        help="check that declared public names were not removed without a retirement ledger entry",
    )
    parser.add_argument(
        "--public-surface-base",
        metavar="REV",
        default=None,
        help=(
            "base revision the declared public surface is compared against; "
            "required by --check-public-surface, never defaulted"
        ),
    )
    parser.add_argument(
        "--check-provider-boundaries",
        action="store_true",
        help="check pure-leaf src/ports, domain isolation, and provider layer AST boundaries",
    )
    parser.add_argument(
        "--provider-boundaries-root",
        metavar="DIR",
        default=None,
        help="optional repository root override for --check-provider-boundaries",
    )
    parser.add_argument(
        "--staged",
        action="store_true",
        help="check the staged index content of changed files instead of the working tree",
    )
    args = parser.parse_args()

    if args.check_public_surface and not args.public_surface_base:
        raise SystemExit(
            "[guardrails] --check-public-surface requires --public-surface-base <revision>; "
            "the comparison is never skipped silently"
        )
    if args.public_surface_base and not args.check_public_surface:
        raise SystemExit(
            "[guardrails] --public-surface-base is only meaningful together with --check-public-surface"
        )
    if args.provider_boundaries_root and not args.check_provider_boundaries:
        raise SystemExit(
            "[guardrails] --provider-boundaries-root is only meaningful together with --check-provider-boundaries"
        )

    run_doc = args.check_doc_wording
    run_tracking = args.check_runtime_config_tracking
    run_sensitive = args.check_sensitive_artifacts
    run_provider_boundaries = args.check_provider_boundaries
    if (
        not run_doc
        and not run_tracking
        and not run_sensitive
        and not args.check_public_surface
        and not run_provider_boundaries
    ):
        run_doc = True
        run_tracking = True
        run_sensitive = True
        run_provider_boundaries = True

    if args.staged:
        tracked_paths = staged_file_paths()
        files = text_staged_files(tracked_paths)
        line_reader = read_staged_lines
        index_paths = {path.as_posix() for path in git_index_paths()}
        path_exists = lambda path: index_path_exists(path, index_paths)
    else:
        tracked_paths = tracked_file_paths()
        files = text_tracked_files(tracked_paths)
        line_reader = read_lines
        path_exists = working_tree_path_exists
    issues: list[Violation] = []

    if run_doc:
        issues.extend(check_runtime_entry_wording(files, line_reader=line_reader))
        living_docs, living_doc_issues = living_document_paths(
            line_reader=line_reader,
            path_exists=path_exists,
        )
        issues.extend(living_doc_issues)
        issues.extend(
            check_living_doc_repo_paths(
                living_docs,
                line_reader=line_reader,
                path_exists=path_exists,
            )
        )
    if run_tracking:
        issues.extend(check_runtime_config_tracking(tracked_paths))
        issues.extend(check_process_artifact_tracking(git_index_paths()))
    if run_sensitive:
        issues.extend(check_sensitive_repository_artifacts(files, line_reader=line_reader))
        issues.extend(check_git_identity_privacy())
    if args.check_public_surface:
        issues.extend(check_public_surface(args.public_surface_base, staged=args.staged))
    if run_provider_boundaries:
        boundaries_root = (
            Path(args.provider_boundaries_root).resolve()
            if args.provider_boundaries_root
            else ROOT
        )
        issues.extend(check_provider_layer_boundaries(boundaries_root))

    if issues:
        print(f"[guardrails] FAILED ({len(issues)} issue(s))")
        for item in issues:
            print(item.render())
        sys.exit(1)

    print("[guardrails] OK")


if __name__ == "__main__":
    main()
