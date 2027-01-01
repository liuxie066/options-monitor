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
from collections.abc import Callable, Iterable
from dataclasses import dataclass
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
    # WU-4 retired src/application/plugins/* and pure transport compatibility shells (10)
    "src.application.plugins",
    "src.application.plugins.feishu",
    "src.application.plugins.feishu.bot",
    "src.application.plugins.feishu.ws_client",
    "src.application.plugins.wechat",
    "src.application.plugins.wechat.ilink_client",
    "src.application.plugins.pm",
    "src.application.plugins.pm.client",
    "src.infrastructure.portfolio_management_client",
    "src.infrastructure.feishu_ws_client",
})

ALL_TRACKED_PROVIDER_TARGET_MODULES = (
    PROVIDER_INFRA_MODULES | IN_PLACE_VENDOR_APP_MODULES | RETIRED_PROVIDER_MODULES
)

VENDOR_SDK_TOP_MODULES = frozenset({"futu", "longbridge", "lark_oapi"})

CORE_VENDOR_SDK_FUNCTION_ALLOWLIST: dict[tuple[str, str], frozenset[str]] = {
    ("src/application/plugin_runtime.py", "validate_longbridge_sdk"): frozenset({"longbridge"}),
    ("src/application/plugin_runtime.py", "validate_feishu_sdk"): frozenset({"lark_oapi"}),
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
    "adapters",
    "providers",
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


@dataclass(frozen=True)
class BoundaryEdgeRecord:
    """Single statically extracted provider-boundary edge with exact line and definition owner."""

    edge: EdgeTuple
    lineno: int
    enclosing_owner: str


@dataclass(frozen=True)
class ScannedModule:
    """Single-pass AST scan result for one Python file."""

    rel: str
    cur_mod: str
    is_pkg: bool
    edges: tuple[BoundaryEdgeRecord, ...]
    ports_violations: tuple[Violation, ...]


@dataclass(frozen=True)
class ProviderBoundaryScan:
    """Immutable single-pass scan snapshot shared across all provider-boundary rules."""

    root: Path
    is_full_root_scan: bool
    modules: dict[str, ScannedModule]
    edge_lines: dict[EdgeTuple, int]


_TRACKED_PREFIX_MODULES = frozenset({
    "src",
    "src.infrastructure",
    "src.application",
    "src.adapters",
    "src.providers",
    "src.ports",
})


def _collect_ports_violations(
    *,
    rel: Path,
    cur_mod: str,
    is_pkg: bool,
    tree: ast.Module,
    tracked_call_aliases: dict[str, set[str]],
) -> list[Violation]:
    """Validate pure-stdlib, zero-dynamic-import, and vendor-free identifier rules for src/ports/."""
    issues: list[Violation] = []
    stdlib = sys.stdlib_module_names
    for node in ast.walk(tree):
        t = type(node)
        if t is ast.Import:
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
        elif t is ast.ImportFrom:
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
        elif t is ast.Call:
            fn = node.func
            tfn = type(fn)
            flagged = False
            if tfn is ast.Attribute and fn.attr in {"import_module", "require_plugin"}:
                flagged = True
            elif tfn is ast.Name and (
                fn.id in tracked_call_aliases or fn.id in {"import_module", "__import__", "require_plugin"}
            ):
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
        elif t is ast.FunctionDef or t is ast.AsyncFunctionDef:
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
        elif t is ast.ClassDef:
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


def _record_lazy_dict_edges(
    rel: str,
    target_name: str,
    value: ast.Dict,
    lineno: int,
    enclosing_owner: str,
    out: list[BoundaryEdgeRecord],
) -> None:
    for item in value.values:
        item_lineno = getattr(item, "lineno", lineno)
        if (
            type(item) is ast.Tuple
            and len(item.elts) >= 2
            and type(item.elts[0]) is ast.Constant
            and isinstance(item.elts[0].value, str)
        ):
            sym = str(item.elts[1].value) if type(item.elts[1]) is ast.Constant else "<lazy>"
            out.append(
                BoundaryEdgeRecord(
                    (rel, item.elts[0].value, target_name, sym),
                    item_lineno,
                    enclosing_owner,
                )
            )
        elif type(item) is ast.Constant and isinstance(item.value, str):
            out.append(
                BoundaryEdgeRecord(
                    (rel, item.value, target_name, "<lazy>"),
                    item_lineno,
                    enclosing_owner,
                )
            )


def _scan_single_file(path: Path, root: Path) -> ScannedModule:
    """Parse one Python file once and extract flat architectural boundary facts.

    Uses pure static AST definition-body boundaries (``enclosing_owner``) and a
    file-level multi-valued import-alias map. Intentionally does not implement
    a Python lexical-scope, closure-rebinding, or control-flow interpreter.
    """
    rel = path.relative_to(root).as_posix()
    cur_mod = _module_name_for_path(path, root)
    is_pkg = path.name == "__init__.py"
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=rel)

    edges: list[BoundaryEdgeRecord] = []
    tracked_mod_aliases: dict[str, set[str]] = {}
    tracked_dotted_roots: set[str] = set()
    tracked_call_aliases: dict[str, set[str]] = {}
    raw_attrs: list[tuple[ast.Attribute, str]] = []
    raw_calls: list[tuple[ast.Call, str]] = []
    stdlib = sys.stdlib_module_names

    # Iterative DFS preserving exact static definition-body ownership:
    # - Module-level statements (and ordinary compound blocks) have owner == "".
    # - Top-level def/async def decorators/defaults/annotations stay at owner == "";
    #   only its own body (and ordinary compound blocks inside it) gets owner == fn.name.
    # - Any nested def/async def/class/lambda (or module-level class/lambda) transitions
    #   to a qualified structural label so outer function allowlists never leak inward.
    stack: list[tuple[ast.AST, str]] = [(stmt, "") for stmt in reversed(tree.body)]
    while stack:
        node, owner = stack.pop()
        t = type(node)
        if t is ast.FunctionDef or t is ast.AsyncFunctionDef:
            child_owner = node.name if not owner else f"{owner}.{node.name}"
            for stmt in reversed(node.body):
                stack.append((stmt, child_owner))
            if node.returns is not None:
                stack.append((node.returns, owner))
            for arg in (
                list(node.args.posonlyargs)
                + list(node.args.args)
                + list(node.args.kwonlyargs)
                + ([node.args.vararg] if node.args.vararg else [])
                + ([node.args.kwarg] if node.args.kwarg else [])
            ):
                if arg.annotation is not None:
                    stack.append((arg.annotation, owner))
            for default in node.args.defaults:
                stack.append((default, owner))
            for kw_default in node.args.kw_defaults:
                if kw_default is not None:
                    stack.append((kw_default, owner))
            for dec in reversed(node.decorator_list):
                stack.append((dec, owner))
            continue
        if t is ast.ClassDef:
            child_owner = f"class:{node.name}" if not owner else f"{owner}.class:{node.name}"
            for stmt in reversed(node.body):
                stack.append((stmt, child_owner))
            for kw in node.keywords:
                stack.append((kw.value, owner))
            for base in node.bases:
                stack.append((base, owner))
            for dec in reversed(node.decorator_list):
                stack.append((dec, owner))
            continue
        if t is ast.Lambda:
            child_owner = "<lambda>" if not owner else f"{owner}.<lambda>"
            stack.append((node.body, child_owner))
            for default in node.args.defaults:
                stack.append((default, owner))
            for kw_default in node.args.kw_defaults:
                if kw_default is not None:
                    stack.append((kw_default, owner))
            continue

        if t is ast.Import:
            ln = node.lineno
            for alias in node.names:
                edges.append(BoundaryEdgeRecord((rel, alias.name, "import", "<module>"), ln, owner))
                if alias.asname:
                    val = alias.name
                    if _is_tracked_alias_target_module(val) or val in _TRACKED_PREFIX_MODULES:
                        tracked_mod_aliases.setdefault(alias.asname, set()).add(val)
                else:
                    top = alias.name.split(".", 1)[0]
                    if _is_tracked_alias_target_module(alias.name):
                        tracked_dotted_roots.add(top)
                        tracked_mod_aliases.setdefault(top, set()).add(top)
            continue
        if t is ast.ImportFrom:
            ln = node.lineno
            base = (
                _resolve_relative_module_name(cur_mod, is_pkg=is_pkg, level=node.level, module=node.module)
                if node.level
                else (node.module or "")
            )
            for alias in node.names:
                if alias.name == "*":
                    edges.append(BoundaryEdgeRecord((rel, base, "from_import", "*"), ln, owner))
                    continue
                full = f"{base}.{alias.name}" if base else alias.name
                local_name = alias.asname or alias.name
                if (
                    base in {"src.infrastructure.futu_gateway", "src.adapters.futu.gateway"}
                    and alias.name in FETCH_CONTROL_PRIMITIVES
                ):
                    edges.append(BoundaryEdgeRecord((rel, base, "from_import", alias.name), ln, owner))
                elif (
                    full in ALL_TRACKED_PROVIDER_TARGET_MODULES
                    or full == "src.adapters"
                    or full.startswith("src.adapters.")
                    or full == "src.providers"
                    or full.startswith("src.providers.")
                    or _matches_provider_plugin_module(full)
                ):
                    edges.append(BoundaryEdgeRecord((rel, full, "from_module", "<module>"), ln, owner))
                else:
                    edges.append(BoundaryEdgeRecord((rel, base, "from_import", alias.name), ln, owner))
                if _is_tracked_alias_target_module(full) or full in _TRACKED_PREFIX_MODULES:
                    tracked_mod_aliases.setdefault(local_name, set()).add(full)
                root_mod = full.split(".", 1)[0]
                if full == "src.application.plugin_runtime.require_plugin" or (
                    full.endswith(".require_plugin") and root_mod not in stdlib
                ):
                    tracked_call_aliases.setdefault(local_name, set()).add("require_plugin")
                elif full == "importlib.import_module" or full.endswith(".import_module"):
                    tracked_call_aliases.setdefault(local_name, set()).add("import_module")
                elif full == "builtins.__import__":
                    tracked_call_aliases.setdefault(local_name, set()).add("__import__")
            continue

        if t is ast.Assign:
            val = node.value
            if type(val) is ast.Dict:
                for target in node.targets:
                    if type(target) is ast.Name and target.id in {"_LAZY_EXPORTS", "_LAZY_IMPORTS"}:
                        _record_lazy_dict_edges(rel, target.id, val, node.lineno, owner, edges)
        elif t is ast.AnnAssign:
            val = node.value
            if (
                val is not None
                and type(val) is ast.Dict
                and type(node.target) is ast.Name
                and node.target.id in {"_LAZY_EXPORTS", "_LAZY_IMPORTS"}
            ):
                _record_lazy_dict_edges(rel, node.target.id, val, node.lineno, owner, edges)
        elif t is ast.Attribute:
            raw_attrs.append((node, owner))
        elif t is ast.Call:
            raw_calls.append((node, owner))

        children = list(ast.iter_child_nodes(node))
        if children:
            for child in reversed(children):
                stack.append((child, owner))

    if tracked_mod_aliases or tracked_dotted_roots:
        for attr_node, owner in raw_attrs:
            unwound = _unwind_attribute_chain(attr_node)
            if unwound is None:
                continue
            root_name, attrs = unwound
            mapped_targets = tracked_mod_aliases.get(root_name)
            if not mapped_targets:
                continue
            suffix = ".".join(attrs)
            ln = getattr(attr_node, "lineno", 1)
            for mapped in mapped_targets:
                full_dotted = f"{mapped}.{suffix}"
                mod_part, attr_name = full_dotted.rsplit(".", 1)
                if _is_tracked_alias_target_module(mod_part):
                    edges.append(BoundaryEdgeRecord((rel, mod_part, "alias_attr", attr_name), ln, owner))

    for call_node, owner in raw_calls:
        fn = call_node.func
        tfn = type(fn)
        fn_names: tuple[str, ...] = ()
        if tfn is ast.Attribute:
            if fn.attr == "require_plugin":
                fn_names = ("require_plugin",)
            elif fn.attr == "import_module":
                fn_names = ("import_module",)
        elif tfn is ast.Name:
            if fn.id in tracked_call_aliases:
                fn_names = tuple(sorted(tracked_call_aliases[fn.id]))
            elif fn.id in {"require_plugin", "import_module", "__import__"}:
                fn_names = (fn.id,)
        if not fn_names:
            continue
        ln = getattr(call_node, "lineno", 1)
        for fn_name in fn_names:
            kw_names = ("plugin_id", "name") if fn_name == "require_plugin" else ("name",)
            target_str = _call_target_string(call_node, keyword_names=kw_names)
            if target_str is not None:
                edges.append(BoundaryEdgeRecord((rel, target_str, fn_name, "<dynamic>"), ln, owner))
            elif fn_name == "require_plugin":
                # Keep non-literal require_plugin calls visible so domain/ forbids them fail-closed.
                edges.append(BoundaryEdgeRecord((rel, "<dynamic>", "require_plugin", "<dynamic>"), ln, owner))

    ports_violations: tuple[Violation, ...] = ()
    if rel.startswith("src/ports/"):
        ports_violations = tuple(
            _collect_ports_violations(
                rel=Path(rel),
                cur_mod=cur_mod,
                is_pkg=is_pkg,
                tree=tree,
                tracked_call_aliases=tracked_call_aliases,
            )
        )

    return ScannedModule(
        rel=rel,
        cur_mod=cur_mod,
        is_pkg=is_pkg,
        edges=tuple(edges),
        ports_violations=ports_violations,
    )


def _scan_paths(root: Path, paths: Iterable[Path], *, is_full_root_scan: bool) -> ProviderBoundaryScan:
    resolved_root = root.resolve()
    unique_paths: dict[str, Path] = {}
    for path in paths:
        if path.is_file():
            rel = path.relative_to(root).as_posix()
            unique_paths.setdefault(rel, path)
    modules: dict[str, ScannedModule] = {}
    edge_lines: dict[EdgeTuple, int] = {}
    for rel in sorted(unique_paths):
        scanned = _scan_single_file(unique_paths[rel], root)
        modules[rel] = scanned
        for record in scanned.edges:
            edge_lines.setdefault(record.edge, record.lineno)
    return ProviderBoundaryScan(
        root=resolved_root,
        is_full_root_scan=is_full_root_scan,
        modules=modules,
        edge_lines=edge_lines,
    )


def _full_provider_boundary_files(root: Path) -> list[Path]:
    files: list[Path] = []
    for subdir in ("src", "domain", "plugins/broker-longbridge/src"):
        base = root / subdir
        if base.is_dir():
            files.extend(base.rglob("*.py"))
    return sorted(files)


def scan_provider_boundaries(root: Path = ROOT) -> ProviderBoundaryScan:
    """Scan all provider-boundary Python files under ``root`` once (≤1 ``ast.parse`` per file)."""
    return _scan_paths(root, _full_provider_boundary_files(root), is_full_root_scan=True)


def _ensure_scan(
    root: Path,
    scan: ProviderBoundaryScan | None,
    paths_fn: Callable[[Path], list[Path]],
    *,
    require_full: bool = False,
) -> ProviderBoundaryScan:
    if scan is not None:
        if scan.root != root.resolve():
            raise ValueError(
                f"ProviderBoundaryScan root mismatch: expected {root.resolve()}, got {scan.root}"
            )
        if require_full and not scan.is_full_root_scan:
            raise ValueError(
                "check_provider_layer_boundaries requires a full-root ProviderBoundaryScan "
                "from scan_provider_boundaries(root)"
            )
        return scan
    if require_full:
        return scan_provider_boundaries(root)
    return _scan_paths(root, paths_fn(root), is_full_root_scan=False)


def extract_provider_boundary_edges_with_context(
    path: Path, root: Path
) -> list[tuple[EdgeTuple, int, str]]:
    """Extract flat provider boundary edges with exact AST lines and static definition owner."""
    scanned = _scan_single_file(path, root)
    return [(rec.edge, rec.lineno, rec.enclosing_owner) for rec in scanned.edges]


def extract_provider_boundary_edges_with_lines(path: Path, root: Path) -> list[tuple[EdgeTuple, int]]:
    """Extract flat provider boundary edges with exact AST line numbers."""
    scanned = _scan_single_file(path, root)
    return [(rec.edge, rec.lineno) for rec in scanned.edges]


def extract_provider_boundary_edges(path: Path, root: Path) -> list[EdgeTuple]:
    """Extract static, alias-attribute, qualified-call, keyword-arg, and lazy edges."""
    scanned = _scan_single_file(path, root)
    return [rec.edge for rec in scanned.edges]


def _core_application_interface_files(root: Path) -> list[Path]:
    files: list[Path] = []
    for subdir in ("src/application", "src/interfaces", "src/infrastructure"):
        base = root / subdir
        if base.is_dir():
            files.extend(base.rglob("*.py"))
    return sorted(files)


def _src_and_domain_files(root: Path) -> list[Path]:
    files: list[Path] = []
    for subdir in ("src", "domain"):
        base = root / subdir
        if base.is_dir():
            files.extend(base.rglob("*.py"))
    return sorted(files)


def _ports_files(root: Path) -> list[Path]:
    ports_dir = root / "src" / "ports"
    return sorted(ports_dir.rglob("*.py")) if ports_dir.is_dir() else []


def _domain_files(root: Path) -> list[Path]:
    domain_dir = root / "domain"
    return sorted(domain_dir.rglob("*.py")) if domain_dir.is_dir() else []


def _longbridge_candidate_files(root: Path) -> list[Path]:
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
    return sorted(p for p in candidates if p.is_file())


def _futu_adapter_files(root: Path) -> list[Path]:
    base = root / "src/adapters/futu"
    return sorted(base.rglob("*.py")) if base.is_dir() else []


def _is_core_rel(rel: str) -> bool:
    return rel.startswith(("src/application/", "src/interfaces/", "src/infrastructure/"))


def _is_longbridge_rel(rel: str) -> bool:
    return rel in {
        "src/infrastructure/longbridge_gateway.py",
        "src/application/longbridge_portfolio_context.py",
    } or rel.startswith((
        "src/adapters/longbridge/",
        "src/application/plugins/broker_longbridge/",
        "plugins/broker-longbridge/src/",
        "src/providers/longbridge/",
    ))


def _is_in_place_vendor_or_admission(rel: str, cur_mod: str) -> bool:
    return (
        rel == "src/application/provider_admission.py"
        or cur_mod in IN_PLACE_VENDOR_APP_MODULES
    )


def ports_boundary_violations(
    root: Path,
    *,
    scan: ProviderBoundaryScan | None = None,
) -> list[Violation]:
    """Ensure src/ports/ is stdlib-only and free of vendor-specific identifiers."""
    active_scan = _ensure_scan(root, scan, _ports_files)
    issues: list[Violation] = []
    for rel, mod in active_scan.modules.items():
        if rel.startswith("src/ports/"):
            issues.extend(mod.ports_violations)
    return issues


def domain_boundary_violations(
    root: Path,
    *,
    scan: ProviderBoundaryScan | None = None,
) -> list[EdgeTuple]:
    active_scan = _ensure_scan(root, scan, _domain_files)
    violations: list[EdgeTuple] = []
    for rel, mod in active_scan.modules.items():
        if not rel.startswith("domain/"):
            continue
        for rec in mod.edges:
            _rel, target, form, _sym = rec.edge
            if form == "require_plugin":
                violations.append(rec.edge)
                continue
            if target in {"__future__", "concurrent.futures"}:
                continue
            first = target.split(".", 1)[0]
            if first in DOMAIN_FORBIDDEN_ROOT_SEGMENTS or first.startswith(
                ("futu_", "opend_", "longbridge_", "om_")
            ):
                violations.append(rec.edge)
    return sorted(set(violations))


def fetch_control_via_futu_gateway_violations(
    root: Path,
    *,
    scan: ProviderBoundaryScan | None = None,
) -> list[EdgeTuple]:
    active_scan = _ensure_scan(root, scan, _src_and_domain_files)
    violations: list[EdgeTuple] = []
    for rel, mod in active_scan.modules.items():
        if not rel.startswith(("src/", "domain/")):
            continue
        if rel in {"src/infrastructure/futu_gateway.py", "src/adapters/futu/gateway.py"}:
            continue
        for rec in mod.edges:
            _rel, target, form, sym = rec.edge
            if (
                target in {"src.infrastructure.futu_gateway", "src.adapters.futu.gateway"}
                and form in {"from_import", "alias_attr", "_LAZY_EXPORTS", "_LAZY_IMPORTS"}
                and sym in FETCH_CONTROL_PRIMITIVES
            ):
                violations.append(rec.edge)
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


def retired_provider_module_violations(
    root: Path,
    *,
    scan: ProviderBoundaryScan | None = None,
) -> list[EdgeTuple]:
    active_scan = _ensure_scan(root, scan, _src_and_domain_files)
    violations: list[EdgeTuple] = []
    for rel, mod in active_scan.modules.items():
        if not rel.startswith(("src/", "domain/")):
            continue
        for rec in mod.edges:
            if rec.edge[1] in RETIRED_PROVIDER_MODULES:
                violations.append(rec.edge)
    return sorted(set(violations))


def core_vendor_plugin_admission_violations(
    root: Path,
    *,
    scan: ProviderBoundaryScan | None = None,
) -> list[EdgeTuple]:
    active_scan = _ensure_scan(root, scan, _core_application_interface_files)
    violations: list[EdgeTuple] = []
    for rel, mod in active_scan.modules.items():
        if not _is_core_rel(rel):
            continue
        allowed_plugins = CORE_PROVIDER_ADMISSION_ALLOWLIST_BY_FILE.get(rel)
        for rec in mod.edges:
            _rel, target, form, sym = rec.edge
            if form == "require_plugin" and target in PROVIDER_PLUGIN_IDS:
                if allowed_plugins is not None and target in allowed_plugins:
                    continue
                violations.append(rec.edge)
            elif _matches_provider_plugin_module(target):
                if rel == "src/application/provider_admission.py":
                    continue
                violations.append(rec.edge)
            elif target == "src.application.plugin_runtime" and form == "alias_attr" and sym == "require_plugin":
                continue
    return sorted(set(violations))


def core_direct_providers_violations(
    root: Path,
    *,
    scan: ProviderBoundaryScan | None = None,
) -> list[EdgeTuple]:
    active_scan = _ensure_scan(root, scan, _core_application_interface_files)
    violations: list[EdgeTuple] = []
    for rel, mod in active_scan.modules.items():
        if not _is_core_rel(rel):
            continue
        for rec in mod.edges:
            target = rec.edge[1]
            if target == "src.providers" or target.startswith("src.providers."):
                violations.append(rec.edge)
    return sorted(set(violations))


def core_direct_adapters_violations(
    root: Path,
    *,
    scan: ProviderBoundaryScan | None = None,
) -> list[EdgeTuple]:
    active_scan = _ensure_scan(root, scan, _core_application_interface_files)
    violations: list[EdgeTuple] = []
    for rel, mod in active_scan.modules.items():
        if not _is_core_rel(rel) or rel == "src/application/provider_admission.py":
            continue
        for rec in mod.edges:
            target = rec.edge[1]
            if target == "src.adapters" or target.startswith("src.adapters."):
                violations.append(rec.edge)
    return sorted(set(violations))


def core_direct_vendor_sdk_violations(
    root: Path,
    *,
    scan: ProviderBoundaryScan | None = None,
) -> list[Violation]:
    """Forbid direct vendor SDK imports in core except exact top-level function body allowlist."""
    active_scan = _ensure_scan(root, scan, _core_application_interface_files)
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
    for rel_posix, mod in active_scan.modules.items():
        if not _is_core_rel(rel_posix):
            continue
        rel = Path(rel_posix)
        for rec in mod.edges:
            _e_rel, target_mod, form, _sym = rec.edge
            if form not in sdk_edge_forms or not target_mod:
                continue
            top = target_mod.split(".", 1)[0]
            if top not in VENDOR_SDK_TOP_MODULES:
                continue
            allowed = CORE_VENDOR_SDK_FUNCTION_ALLOWLIST.get((rel_posix, rec.enclosing_owner))
            if allowed is not None and top in allowed:
                continue
            dedup_key = (rel_posix, rec.lineno, form, target_mod)
            if dedup_key in seen:
                continue
            seen.add(dedup_key)
            issues.append(
                Violation(
                    rel,
                    rec.lineno,
                    "core modules must not import vendor SDKs directly "
                    "(only plugin_runtime.py::validate_longbridge_sdk for longbridge and "
                    "plugin_runtime.py::validate_feishu_sdk for lark_oapi are allowlisted)",
                    f"{form}: {target_mod}",
                )
            )
    return issues


def longbridge_cross_vendor_violations(
    root: Path,
    *,
    scan: ProviderBoundaryScan | None = None,
) -> list[EdgeTuple]:
    active_scan = _ensure_scan(root, scan, _longbridge_candidate_files)
    violations: list[EdgeTuple] = []
    for rel, mod in active_scan.modules.items():
        if not _is_longbridge_rel(rel):
            continue
        for rec in mod.edges:
            target = rec.edge[1]
            if target in {"__future__", "concurrent.futures"}:
                continue
            if target in {"market-opend", "broker-futu"}:
                violations.append(rec.edge)
                continue
            segs = target.split(".")
            if any(
                seg in {"futu", "opend", "om_market_opend", "om_broker_futu", "market_opend", "broker_futu"}
                or seg.startswith(("futu_", "opend_"))
                for seg in segs
            ):
                violations.append(rec.edge)
    return sorted(set(violations))


def futu_cross_vendor_violations(
    root: Path,
    *,
    scan: ProviderBoundaryScan | None = None,
) -> list[EdgeTuple]:
    active_scan = _ensure_scan(root, scan, _futu_adapter_files)
    violations: list[EdgeTuple] = []
    for rel, mod in active_scan.modules.items():
        if not rel.startswith("src/adapters/futu/"):
            continue
        for rec in mod.edges:
            target = rec.edge[1]
            if target in {"__future__", "concurrent.futures"}:
                continue
            if target == "broker-longbridge":
                violations.append(rec.edge)
                continue
            segs = target.split(".")
            if any(
                seg in {"longbridge", "om_broker_longbridge", "broker_longbridge"}
                or seg.startswith("longbridge_")
                for seg in segs
            ):
                violations.append(rec.edge)
    return sorted(set(violations))


def core_to_provider_infra_edges(
    root: Path,
    *,
    scan: ProviderBoundaryScan | None = None,
) -> set[EdgeTuple]:
    active_scan = _ensure_scan(root, scan, _core_application_interface_files)
    out: set[EdgeTuple] = set()
    for rel, mod in active_scan.modules.items():
        if not _is_core_rel(rel) or _is_in_place_vendor_or_admission(rel, mod.cur_mod):
            continue
        for rec in mod.edges:
            if rec.edge[1] in PROVIDER_INFRA_MODULES:
                out.add(rec.edge)
    return out


def business_core_to_vendor_app_edges(
    root: Path,
    *,
    scan: ProviderBoundaryScan | None = None,
) -> set[EdgeTuple]:
    active_scan = _ensure_scan(root, scan, _core_application_interface_files)
    out: set[EdgeTuple] = set()
    for rel, mod in active_scan.modules.items():
        if not _is_core_rel(rel) or _is_in_place_vendor_or_admission(rel, mod.cur_mod):
            continue
        for rec in mod.edges:
            if rec.edge[1] in IN_PLACE_VENDOR_APP_MODULES:
                out.add(rec.edge)
    return out


def check_provider_layer_boundaries(
    root: Path = ROOT,
    *,
    check_stale_whitelists: bool | None = None,
    scan: ProviderBoundaryScan | None = None,
) -> list[Violation]:
    """Run all provider & ports architectural boundary guards in a single AST pass."""
    issues: list[Violation] = []
    if check_stale_whitelists is None:
        check_stale_whitelists = root.resolve() == ROOT.resolve()

    active_scan = _ensure_scan(root, scan, _full_provider_boundary_files, require_full=True)
    line_map = active_scan.edge_lines

    issues.extend(ports_boundary_violations(root, scan=active_scan))

    for edge in domain_boundary_violations(root, scan=active_scan):
        rel, target, form, sym = edge
        issues.append(
            Violation(
                Path(rel),
                line_map.get(edge, 1),
                "domain must not import src, scripts, plugins, or vendor SDKs",
                f"{form}: {target} ({sym})",
            )
        )

    for edge in fetch_control_via_futu_gateway_violations(root, scan=active_scan):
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

    for edge in retired_provider_module_violations(root, scan=active_scan):
        rel, target, form, sym = edge
        issues.append(
            Violation(
                Path(rel),
                line_map.get(edge, 1),
                "retired provider facade/shell module must not be imported",
                f"{form}: {target} ({sym})",
            )
        )

    for edge in core_vendor_plugin_admission_violations(root, scan=active_scan):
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

    for edge in core_direct_providers_violations(root, scan=active_scan):
        rel, target, form, sym = edge
        issues.append(
            Violation(
                Path(rel),
                line_map.get(edge, 1),
                "core must not import src.providers directly",
                f"{form}: {target} ({sym})",
            )
        )

    for edge in core_direct_adapters_violations(root, scan=active_scan):
        rel, target, form, sym = edge
        issues.append(
            Violation(
                Path(rel),
                line_map.get(edge, 1),
                "core must not import src.adapters directly outside src/application/provider_admission.py",
                f"{form}: {target} ({sym})",
            )
        )

    issues.extend(core_direct_vendor_sdk_violations(root, scan=active_scan))

    for edge in longbridge_cross_vendor_violations(root, scan=active_scan):
        rel, target, form, sym = edge
        issues.append(
            Violation(
                Path(rel),
                line_map.get(edge, 1),
                "longbridge modules must not cross-import futu/opend modules",
                f"{form}: {target} ({sym})",
            )
        )

    for edge in futu_cross_vendor_violations(root, scan=active_scan):
        rel, target, form, sym = edge
        issues.append(
            Violation(
                Path(rel),
                line_map.get(edge, 1),
                "futu/opend adapter modules must not cross-import longbridge modules",
                f"{form}: {target} ({sym})",
            )
        )

    actual_infra = core_to_provider_infra_edges(root, scan=active_scan)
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

    actual_app = business_core_to_vendor_app_edges(root, scan=active_scan)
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
