"""Offline verification of repository root SKILL.md and linked operational docs against the real native `./om` CLI."""
from __future__ import annotations

import argparse
from importlib import import_module
import itertools
import json
from pathlib import Path
import re
import shlex
import subprocess
import sys
from typing import Any, Callable

import pytest

from src.application.secret_store.registry import CREDENTIAL_SPECS
from src.interfaces.cli import cli_runtime
from src.interfaces.cli import main as cli_main
from src.interfaces.cli import option_positions
from src.interfaces.cli import registry as cli_registry
from src.interfaces.cli import schema_registry
from src.interfaces.cli import wheel
from src.interfaces.cli.symbols import _parser as symbols_parser

ROOT = Path(__file__).resolve().parents[1]
SKILL_MD = ROOT / "SKILL.md"
_CHOICE_PLACEHOLDER_RE = re.compile(r"^<([^<>|]+(?:\|[^<>|]+)+)>$")
_ANY_PLACEHOLDER_RE = re.compile(r"<[^<>\s]+>")
_DISCOVERY_TEMPLATE_PATTERNS = (
    re.compile(r"^(?:\./)?om\s+<resource>\s+--schema$"),
    re.compile(r"^(?:\./)?om\s+<resource>\s+<action>\s+--schema$"),
    re.compile(r"^(?:\./)?om\s+<cmd>\s+--help$"),
    re.compile(r"^(?:\./)?om\s+<cmd>\s+<subcmd>\s+--help$"),
    re.compile(r"^(?:\./)?om\s+<resource>\s+\[action\]\s+\[flags\]\s+--json$"),
)


def _split_shell_segments(line: str) -> list[str]:
    """Split a shell command line on unquoted `&&`, `||`, and `;` so chained commands are never silently dropped."""
    segments: list[str] = []
    buf: list[str] = []
    quote: str | None = None
    idx = 0
    length = len(line)
    while idx < length:
        ch = line[idx]
        if quote is not None:
            buf.append(ch)
            if ch == "\\" and quote == '"' and idx + 1 < length:
                idx += 1
                buf.append(line[idx])
            elif ch == quote:
                quote = None
            idx += 1
            continue
        if ch in {"'", '"'}:
            quote = ch
            buf.append(ch)
            idx += 1
            continue
        if ch == "\\" and idx + 1 < length:
            buf.append(ch)
            idx += 1
            buf.append(line[idx])
            idx += 1
            continue
        if line[idx : idx + 2] in {"&&", "||"}:
            segment = "".join(buf).strip()
            if segment:
                segments.append(segment)
            buf = []
            idx += 2
            continue
        if ch == ";":
            segment = "".join(buf).strip()
            if segment:
                segments.append(segment)
            buf = []
            idx += 1
            continue
        buf.append(ch)
        idx += 1
    tail = "".join(buf).strip()
    if tail:
        segments.append(tail)
    return segments


def _iter_non_fenced_lines(markdown_text: str) -> list[str]:
    """Yield markdown lines outside fenced code blocks (` ``` ` / `~~~`) so shell comments never look like headings."""
    lines: list[str] = []
    fence_char: str | None = None
    fence_len = 0
    for raw_line in markdown_text.splitlines():
        match = re.match(r"^[ \t]*(`{3,}|~{3,})(.*)$", raw_line)
        if match:
            marker = match.group(1)
            rest = match.group(2).strip()
            if fence_char is None:
                fence_char = marker[0]
                fence_len = len(marker)
                continue
            if marker[0] == fence_char and len(marker) >= fence_len and not rest:
                fence_char = None
                fence_len = 0
                continue
        if fence_char is None:
            lines.append(raw_line)
    return lines


def _load_hidden_spec(name: str):
    loader = cli_main._HIDDEN_SPEC_LOADERS[name]
    module_name, attr_name = loader.split(":", 1)
    return getattr(import_module(module_name), attr_name)()


def _expand_choice_placeholders(argv: list[str]) -> list[list[str]]:
    """Expand bounded `<a|b|c>` choice placeholders so every documented choice is validated."""
    options_per_pos: list[list[str]] = []
    for tok in argv:
        match = _CHOICE_PLACEHOLDER_RE.match(tok)
        if match:
            options_per_pos.append(match.group(1).split("|"))
        else:
            options_per_pos.append([tok])
    return [list(combo) for combo in itertools.product(*options_per_pos)]


def _global_flag_specs(root_schema: dict[str, Any]) -> tuple[set[str], set[str], dict[str, set[str]]]:
    """Return (all_global_flags, boolean_global_flags, enum_by_flag) from real root schema."""
    all_flags: set[str] = {"--help", "-h"}
    bool_flags: set[str] = {"--help", "-h"}
    enums: dict[str, set[str]] = {}
    for param in root_schema.get("global_flags", []):
        flags = list(param.get("flags") or [])
        all_flags.update(flags)
        if param.get("type") == "boolean":
            bool_flags.update(flags)
        if param.get("enum"):
            enum_values = {str(v) for v in param["enum"]}
            for flag in flags:
                enums[flag] = enum_values
    return all_flags, bool_flags, enums


def _action_param_specs(parameters: list[dict[str, Any]]) -> tuple[set[str], set[str], dict[str, set[str]]]:
    """Return (all_flags, boolean_flags, enum_by_flag) from real schema parameters."""
    all_flags: set[str] = set()
    bool_flags: set[str] = set()
    enums: dict[str, set[str]] = {}
    for param in parameters:
        flags = [f for f in (param.get("flags") or []) if f.startswith("-")]
        all_flags.update(flags)
        if param.get("type") == "boolean":
            bool_flags.update(flags)
        if param.get("enum"):
            enum_values = {str(v) for v in param["enum"]}
            for flag in flags:
                enums[flag] = enum_values
    return all_flags, bool_flags, enums


def _hidden_action_param_specs(spec: Any, action_spec: Any) -> tuple[set[str], set[str], dict[str, set[str]]]:
    """Return (all_flags, boolean_flags, enum_by_flag) from real hidden CommandGroupSpec/ActionSpec."""
    all_flags: set[str] = set()
    bool_flags: set[str] = set()
    enums: dict[str, set[str]] = {}
    params = list(getattr(spec, "common_parameters", ())) + list(getattr(action_spec, "parameters", ()))
    for param in params:
        flags = [f for f in param.flags if f.startswith("-")]
        all_flags.update(flags)
        is_bool = (
            param.action in {"store_true", "store_false"}
            or (param.action is None and param.parser_type is None and param.param_type == "boolean")
        )
        if is_bool:
            bool_flags.update(flags)
        if param.enum:
            enum_values = {str(v) for v in param.enum}
            for flag in flags:
                enums[flag] = enum_values
    return all_flags, bool_flags, enums


def _extract_option_pairs(argv: list[str], *, boolean_flags: set[str]) -> list[tuple[str, str | None]]:
    """Extract (flag, value_or_none) pairs from argv."""
    pairs: list[tuple[str, str | None]] = []
    idx = 0
    while idx < len(argv):
        tok = argv[idx]
        if tok == "--":
            break
        if tok.startswith("--") and "=" in tok:
            flag, val = tok.split("=", 1)
            pairs.append((flag, val))
            idx += 1
            continue
        if tok.startswith("-") and tok != "-" and not re.match(r"^-\d", tok):
            if tok in boolean_flags:
                pairs.append((tok, None))
                idx += 1
            elif idx + 1 < len(argv) and not argv[idx + 1].startswith("-"):
                pairs.append((tok, argv[idx + 1]))
                idx += 2
            else:
                pairs.append((tok, None))
                idx += 1
            continue
        idx += 1
    return pairs


def _match_longest_action_tokens(rest: list[str], action_names: list[str]) -> tuple[list[str], list[str]] | None:
    """Match longest space-separated action name against leading non-flag tokens of `rest`."""
    candidates = sorted((name.split() for name in action_names), key=len, reverse=True)
    for parts in candidates:
        if len(rest) >= len(parts) and rest[: len(parts)] == parts:
            return parts, rest[len(parts) :]
    return None


def _heading_to_gfm_anchor(heading_text: str) -> str:
    """Convert a Markdown heading title to a GitHub-style anchor slug."""
    cleaned = heading_text.strip().lower()
    cleaned = re.sub(r"[`*_~]", "", cleaned)
    cleaned = re.sub(r"[^\w\u4e00-\u9fff\s-]", "", cleaned)
    cleaned = re.sub(r"\s+", "-", cleaned).strip("-")
    return cleaned


def _validate_markdown_doc_links(
    markdown_text: str,
    *,
    base_dir: Path,
    repo_root: Path = ROOT,
    check_git_export: bool = True,
) -> list[tuple[str, str | None]]:
    """Verify every local relative `.md` link exists, has a valid `#anchor`, and is exported in release archives."""
    links: list[tuple[str, str | None]] = []
    for raw_href in re.findall(r"\]\(([^)\s]+)\)", markdown_text):
        if "://" in raw_href or raw_href.startswith("#"):
            continue
        rel_path_str, _, anchor = raw_href.partition("#")
        if not rel_path_str.endswith(".md"):
            continue
        target = (base_dir / rel_path_str).resolve()
        assert target.is_file(), f"Broken local markdown link: {raw_href!r} (resolved to {target})"
        if anchor:
            headings = [
                _heading_to_gfm_anchor(m.group(1))
                for line in _iter_non_fenced_lines(target.read_text(encoding="utf-8"))
                if (m := re.match(r"^#{1,6}\s+(.+?)\s*$", line))
            ]
            assert anchor in headings, f"Broken markdown anchor {raw_href!r}; available headings: {headings}"
        if check_git_export:
            rel_to_repo = target.relative_to(repo_root.resolve())
            paths_to_check = [rel_to_repo, *rel_to_repo.parents]
            paths_to_check = [p for p in paths_to_check if p != Path(".")]
            attrs_out = subprocess.check_output(
                ["git", "-C", str(repo_root), "check-attr", "-z", "--stdin", "export-ignore"],
                input=("\0".join(sorted(p.as_posix() for p in paths_to_check)) + "\0").encode("utf-8"),
            ).decode("utf-8").split("\0")
            ignored = [
                attrs_out[i]
                for i in range(0, len(attrs_out) - 1, 3)
                if attrs_out[i + 2] == "set"
            ]
            assert not ignored, f"Linked doc {raw_href!r} is export-ignored in release archive via: {ignored}"
        links.append((rel_path_str, anchor or None))
    return links


@pytest.fixture
def cli_env(tmp_path):
    for name in ("home", "runtime", "tmp", "guard"):
        (tmp_path / name).mkdir()
    empty = tmp_path / "empty.env"
    empty.write_text("")
    (tmp_path / "guard" / "sitecustomize.py").write_text(
        "import sys\n"
        "def offline(event, args):\n"
        "    if event in ('socket.connect', 'socket.bind', 'socket.getaddrinfo', 'socket.sendto'):\n"
        "        raise RuntimeError('offline test')\n"
        "sys.addaudithook(offline)\n"
    )
    return {
        "PATH": f"{Path(sys.executable).parent}:/usr/bin:/bin:/usr/sbin:/sbin",
        "HOME": str(tmp_path / "home"),
        "XDG_CONFIG_HOME": str(tmp_path / "home"),
        "TMPDIR": str(tmp_path / "tmp"),
        "OM_RUNTIME_ROOT": str(tmp_path / "runtime"),
        "OM_ENV_FILE": str(empty),
        "OM_PYTHON": sys.executable,
        "OM_SECRET_BACKEND": "env",
        "PYTHONPATH": f"{tmp_path / 'guard'}:{ROOT}",
        "PYTHONDONTWRITEBYTECODE": "1",
        "LANG": "en_US.UTF-8",
    }


def run_om(env: dict[str, str], *args: str) -> tuple[int, dict]:
    result = subprocess.run(
        [str(ROOT / "om"), *args],
        cwd=ROOT,
        capture_output=True,
        text=True,
        env=env,
        timeout=30,
    )
    return result.returncode, json.loads(result.stdout)


def _iter_fenced_blocks(text: str, *, languages: frozenset[str] = frozenset({"bash", "sh"})) -> list[str]:
    """Line-by-line fenced block parser so non-shell blocks (e.g. ```json) never break extraction."""
    blocks: list[str] = []
    in_fence = False
    active_lang = ""
    buf: list[str] = []
    for raw_line in text.splitlines():
        stripped = raw_line.strip()
        if not in_fence:
            if stripped.startswith("```"):
                in_fence = True
                active_lang = stripped[3:].strip().lower()
                buf = []
        else:
            if stripped == "```":
                if active_lang in languages:
                    blocks.append("\n".join(buf))
                in_fence = False
                active_lang = ""
                buf = []
            else:
                buf.append(raw_line)
    return blocks


def _build_option_positions_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="om option-positions")
    parser.add_argument("--data-config", default=None)
    parser.add_argument("--runtime-root", default=None)
    sub = parser.add_subparsers(dest="cmd", required=True)
    option_positions._register_basic_ledger_parsers(sub)
    option_positions._register_projection_parsers(sub)
    option_positions._register_lifecycle_parsers(sub)
    option_positions._register_store_maintenance_parsers(sub)
    option_positions._register_combo_parsers(sub)
    option_positions._register_auto_close_parser(sub)
    cli_runtime.attach_global_flags_to_parser(parser)
    return parser


def _extract_skill_commands(text: str, *, include_inline: bool = True) -> tuple[list[list[str]], list[str]]:
    """Return (concrete_om_argvs, template_snippets) from fenced bash blocks and optional inline backticks."""
    concrete: list[list[str]] = []
    templates: list[str] = []

    def _consume_command_line(line: str) -> None:
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            return
        for segment in _split_shell_segments(stripped):
            seg = segment.strip()
            if not seg or seg.startswith("#"):
                continue
            # Handle ssh remote command strings containing `./om ...`.
            if seg.startswith("ssh "):
                tokens = shlex.split(seg)
                for tok in tokens:
                    if "./om " in tok or tok.startswith("om "):
                        _consume_command_line(tok)
                continue
            # Strip leading VAR=VALUE env assignments, optional sudo prefix, and output redirections (`2>`, `>`).
            seg = re.sub(r"^(?:[A-Z_][A-Z0-9_]*=\S+\s+)+", "", seg)
            seg = re.sub(r"^sudo\s+", "", seg)
            cleaned = re.split(r"\s+(?:2>|>\s)", seg, maxsplit=1)[0].strip()
            if not re.match(r"^(?:\./)?om(?:\s|$)", cleaned):
                continue
            if any(pattern.fullmatch(cleaned) for pattern in _DISCOVERY_TEMPLATE_PATTERNS):
                templates.append(cleaned)
                continue
            argv = shlex.split(cleaned)[1:]
            concrete.extend(_expand_choice_placeholders(argv))

    # 1. All fenced bash blocks (joining backslash line continuations).
    for block in _iter_fenced_blocks(text, languages=frozenset({"bash", "sh"})):
        joined = re.sub(r"\\\n\s*", " ", block)
        for line in joined.splitlines():
            _consume_command_line(line)

    # 2. All inline backtick commands starting with `./om ` or `om `.
    if include_inline:
        for snippet in re.findall(r"`([^`\n]+)`", text):
            candidate = snippet.strip()
            if re.match(r"^(?:\./)?om\s+", candidate):
                _consume_command_line(candidate)

    return concrete, templates


def _substitute_placeholders(argv: list[str]) -> list[str]:
    replacements = {
        "<version>": "4.6.113",
        "<before_sha256>": "a" * 64,
        "<expected-hash>": "a" * 64,
        "<hash>": "a" * 64,
        "<operation-id>": "op-1",
        "<id>": "op-1",
        "<logical_name>": "feishu.bot.app_secret",
        "<logical-name>": "feishu.bot.app_secret",
        "<run-id>": "synthetic",
        "<current-symlink>": "/opt/options-monitor/current",
        "<runtime-root>": "/var/lib/options-monitor",
        "<config_yaml>": "/var/lib/options-monitor/config.yaml",
        "<config.yaml>": "/var/lib/options-monitor/config.yaml",
        "<market>": "us",
        "<symbol>": "NVDA",
        "<label>": "lx",
        "<account>": "lx",
        "<stock-lot-id>": "lot-1",
        "<unix-ms>": "1787200000000",
        "<host>": "om-authorized-target",
    }
    substituted: list[str] = []
    for tok in argv:
        updated = tok
        for placeholder, value in replacements.items():
            if placeholder in updated:
                updated = updated.replace(placeholder, value)
        assert not _ANY_PLACEHOLDER_RE.search(updated), f"Unrecognized placeholder in concrete CLI command: {tok!r} in {argv}"
        substituted.append(updated)
    return substituted


def _assert_flags_and_enums_match_declaration(
    argv_tail: list[str],
    *,
    global_flags: set[str],
    global_bools: set[str],
    global_enums: dict[str, set[str]],
    declared_flags: set[str],
    declared_bools: set[str],
    declared_enums: dict[str, set[str]],
    full_argv: list[str],
    source_label: str,
) -> None:
    """Assert every option flag and enum value in `argv_tail` matches real CLI declarations."""
    allowed_flags = global_flags | declared_flags
    all_bools = global_bools | declared_bools
    merged_enums = {**global_enums, **declared_enums}
    for flag, value in _extract_option_pairs(argv_tail, boolean_flags=all_bools):
        assert flag in allowed_flags, (
            f"Undeclared flag {flag!r} for {source_label} in {full_argv}; allowed={sorted(allowed_flags)}"
        )
        if flag in merged_enums:
            assert value in merged_enums[flag], (
                f"Invalid enum value {value!r} for flag {flag!r} in {source_label} ({full_argv}); "
                f"allowed={sorted(merged_enums[flag])}"
            )


def _parse_concrete_cli_argv(
    raw_argv: list[str],
    *,
    root_schema: dict[str, Any],
    sym_parser: argparse.ArgumentParser,
    op_parser: argparse.ArgumentParser,
    require_schema_action: bool = True,
    strict_schema_enums: bool = True,
    schema_resolver: Callable[..., dict[str, Any]] | None = None,
) -> str:
    """Validate one concrete CLI invocation against real parsers, real `--schema` / hidden specs & secret registry."""
    resolve_fn = schema_resolver or schema_registry.resolve_schema
    argv = _substitute_placeholders(raw_argv)
    ctx = cli_runtime.parse_cli_invocation(argv)
    cli_runtime.validate_output_format_flags(ctx)

    global_flags, global_bools, global_enums = _global_flag_specs(root_schema)

    # Way 1: Root offline flags (--version / --schema).
    if ctx.version_flag:
        _assert_flags_and_enums_match_declaration(
            argv,
            global_flags=global_flags | {"--version", "-V"},
            global_bools=global_bools | {"--version", "-V"},
            global_enums=global_enums,
            declared_flags=set(),
            declared_bools=set(),
            declared_enums={},
            full_argv=argv,
            source_label="om --version",
        )
        return "version"
    if ctx.schema_mode:
        tokens = cli_runtime.extract_command_tokens(argv)
        _assert_flags_and_enums_match_declaration(
            argv,
            global_flags=global_flags,
            global_bools=global_bools,
            global_enums=global_enums,
            declared_flags=set(),
            declared_bools=set(),
            declared_enums={},
            full_argv=argv,
            source_label="om --schema",
        )
        resolved = resolve_fn(tokens, repo_root=ROOT)
        assert resolved["cli"] == "om"
        return "schema"

    stripped = cli_runtime.strip_leading_global_flags(argv)
    # Way 2: Special help dispatch (main.py exact branches).
    if stripped in (["help"], ["help", "all"], ["--help"], ["-h"]):
        return "help"

    assert stripped, f"unexpected empty command after stripping flags: {argv}"
    head = stripped[0]
    canonical_head = cli_registry.RESOURCE_ALIASES.get(head, head)
    assert head != "tools", f"retired `./om tools` command must not appear: {argv}"

    help_requested = any(tok in {"--help", "-h"} for tok in stripped[1:])

    # Way 3: Parse with real argparse parsers (zero side effects; allow SystemExit(0) only for explicit --help/-h).
    def _run_parser(parse_fn: Callable[[list[str]], Any], parse_argv: list[str]) -> Any:
        try:
            return parse_fn(parse_argv)
        except SystemExit as exc:
            if help_requested and exc.code == 0:
                return None
            raise

    if head == "symbols":
        _run_parser(sym_parser.parse_args, stripped[1:])
    elif head == "option-positions":
        _run_parser(op_parser.parse_args, stripped[1:])
    elif head == "wheel":
        _run_parser(wheel.parse_args, stripped[1:])
    else:
        ns = _run_parser(cli_main.parse_args, stripped)
        if ns is not None:
            assert ns.command == canonical_head
            if head == "secrets":
                store_action = getattr(ns, "store_action", None)
                if store_action in {"set", "rotate", "get", "delete", "unset"}:
                    logical_name = getattr(ns, "logical_name", None)
                    assert logical_name in CREDENTIAL_SPECS, f"unregistered secret logical name: {logical_name!r} in {argv}"
                elif store_action == "status":
                    for logical_name in getattr(ns, "logical_names", None) or ():
                        assert logical_name in CREDENTIAL_SPECS, f"unregistered secret logical name: {logical_name!r} in {argv}"

    # Way 4: Cross-check command, action, flags, and enums against real schema or hidden CommandGroupSpec.
    if canonical_head in root_schema["resources"]:
        resource_entry = root_schema["resources"][canonical_head]
        kind = resource_entry["kind"]
        rest = stripped[1:]
        if kind == "single_command":
            action_schema = resolve_fn([canonical_head], repo_root=ROOT)
            assert action_schema["resource"] == canonical_head
            action_tail = rest
            label = f"schema:{canonical_head}"
        elif kind == "hybrid":
            matched = _match_longest_action_tokens(rest, list(resource_entry["actions"]))
            if matched is not None:
                act_tokens, action_tail = matched
                action_schema = resolve_fn([canonical_head, *act_tokens], repo_root=ROOT)
                assert action_schema["resource"] == canonical_head
                label = f"schema:{canonical_head} {' '.join(act_tokens)}"
            else:
                group_schema = resolve_fn([canonical_head], repo_root=ROOT)
                action_schema = group_schema["direct_invocation"]
                action_tail = rest
                label = f"schema:{canonical_head}"
        else:
            if help_requested and rest in (["--help"], ["-h"]):
                return "schema_resource"
            matched = _match_longest_action_tokens(rest, list(resource_entry["actions"]))
            if matched is None:
                assert not require_schema_action, (
                    f"Action for schema resource {canonical_head!r} not declared in --schema: {argv}; "
                    f"declared actions={resource_entry['actions']}"
                )
                return "schema_resource"
            act_tokens, action_tail = matched
            action_schema = resolve_fn([canonical_head, *act_tokens], repo_root=ROOT)
            assert action_schema["resource"] == canonical_head
            label = f"schema:{canonical_head} {' '.join(act_tokens)}"

        declared_flags, declared_bools, declared_enums = _action_param_specs(action_schema.get("parameters", []))
        _assert_flags_and_enums_match_declaration(
            action_tail,
            global_flags=global_flags,
            global_bools=global_bools,
            global_enums=global_enums,
            declared_flags=declared_flags,
            declared_bools=declared_bools,
            declared_enums=declared_enums if strict_schema_enums else {},
            full_argv=argv,
            source_label=label,
        )
        # For preview_by_default JSON apply examples, enforce real schema apply_flags (e.g. optimistic lock).
        side_effects = action_schema.get("side_effects") or {}
        apply_flags = list(side_effects.get("apply_flags") or [])
        if (
            not help_requested
            and side_effects.get("default_write_behavior") == "preview_by_default"
            and apply_flags
        ):
            present_flags = {
                flag
                for flag, _ in _extract_option_pairs(argv, boolean_flags=global_bools | declared_bools)
            }
            if "--apply" in present_flags and (ctx.json_mode or ctx.explicit_format == "json"):
                confirm_pair = {"--confirm", "--yes"}
                has_confirm_pair = confirm_pair.issubset(set(apply_flags))
                for req_flag in apply_flags:
                    if has_confirm_pair and req_flag in confirm_pair:
                        assert present_flags & confirm_pair, (
                            f"Apply example missing confirmation flag ({sorted(confirm_pair)}) for {label}: {argv}"
                        )
                    else:
                        assert req_flag in present_flags, (
                            f"Apply example missing required schema apply_flag {req_flag!r} for {label}: {argv}"
                        )
        return "schema_resource"

    # Way 5: Operational subcommands outside root `--schema` (verified against real `_HIDDEN_SPEC_LOADERS`).
    assert head in cli_main._HIDDEN_SPEC_LOADERS, f"Undeclared non-schema CLI command: {head!r} in {argv}"
    assert head not in root_schema["resources"], f"Expected non-root-schema operational command, got schema resource: {head!r}"
    spec = _load_hidden_spec(head)
    if spec.kind == "single_command":
        assert spec.direct_action is not None
        declared_flags, declared_bools, declared_enums = _hidden_action_param_specs(spec, spec.direct_action)
        action_tail = stripped[1:]
        label = f"hidden:{head}"
    else:
        if help_requested and stripped[1:] in (["--help"], ["-h"]):
            return "ops_subcommand"
        action_map = {act.name: act for act in spec.actions}
        matched = _match_longest_action_tokens(stripped[1:], list(action_map.keys()))
        assert matched is not None, (
            f"Unknown subaction for operational command {head!r} in {argv}; declared={sorted(action_map)}"
        )
        act_tokens, action_tail = matched
        act_key = " ".join(act_tokens)
        declared_flags, declared_bools, declared_enums = _hidden_action_param_specs(spec, action_map[act_key])
        label = f"hidden:{head} {act_key}"
    _assert_flags_and_enums_match_declaration(
        action_tail,
        global_flags=global_flags,
        global_bools=global_bools,
        global_enums=global_enums,
        declared_flags=declared_flags,
        declared_bools=declared_bools,
        declared_enums=declared_enums,
        full_argv=argv,
        source_label=label,
    )
    return "ops_subcommand"


def _validate_cli_markdown(
    markdown_text: str,
    *,
    root_schema: dict[str, Any],
    sym_parser: argparse.ArgumentParser,
    op_parser: argparse.ArgumentParser,
    include_inline: bool = True,
    require_schema_action: bool = True,
    schema_resolver: Callable[..., dict[str, Any]] | None = None,
) -> tuple[list[list[str]], list[str], set[str]]:
    """Validate all `./om` commands in markdown text against real parsers and CLI declarations."""
    for block in _iter_fenced_blocks(markdown_text, languages=frozenset({"bash", "sh"})):
        assert "om-agent" not in block, f"retired om-agent found in executable bash block:\n{block}"
        assert "om tools" not in block, f"retired om tools found in executable bash block:\n{block}"

    concrete, templates = _extract_skill_commands(markdown_text, include_inline=include_inline)
    seen_ways: set[str] = set()
    for raw_argv in concrete:
        seen_ways.add(
            _parse_concrete_cli_argv(
                raw_argv,
                root_schema=root_schema,
                sym_parser=sym_parser,
                op_parser=op_parser,
                require_schema_action=require_schema_action,
                schema_resolver=schema_resolver,
            )
        )
    return concrete, templates, seen_ways


def test_skill_md_streamlined_contract_and_cli_schema_consistency() -> None:
    """Offline check: streamlined SKILL.md uses --schema discovery, preserves domain invariants, and matches real CLI."""
    text = SKILL_MD.read_text(encoding="utf-8")
    root_schema = schema_registry.build_root_schema(repo_root=ROOT)
    assert root_schema["legacy_compat_entries"] == []
    assert set(root_schema["excluded_internal_tools"]) == {"project_context", "project_files"}

    # 1. Cindy Skill frontmatter & structure hygiene.
    assert text.startswith("---\n"), "SKILL.md must begin with YAML frontmatter"
    assert "name: options-monitor" in text.split("---", 2)[1]
    assert "[TODO:" not in text

    # 2. Streamlined SKILL.md relies on layered --schema discovery instead of duplicating a full command table.
    assert "## 原生命令索引" not in text, "SKILL.md should not maintain a duplicated full command table"
    mentioned_resources = [res for res in root_schema["resources"] if f"`{res}`" in text]
    assert len(mentioned_resources) < len(root_schema["resources"]), (
        "SKILL.md should not enumerate every schema resource; rely on ./om --schema discovery"
    )

    # 3. Core domain invariants & non-root-schema operational entry boundary are preserved.
    representative_modes = {
        ("sell-put-cash",): "read_with_local_cache",
        ("position-advice", "evaluate"): "read_with_isolated_report",
        ("symbols", "add"): "local_write",
        ("scan",): "local_write",
        ("run", "tick-cron"): "external_side_effect",
        ("healthcheck",): "read_only",
    }
    for tokens, expected_mode in representative_modes.items():
        action_schema = schema_registry.resolve_schema(list(tokens), repo_root=ROOT)
        assert action_schema["side_effects"]["mode"] == expected_mode
        assert expected_mode in text, f"SKILL.md missing real side_effects.mode {expected_mode!r}"
    sched_direct_se = schema_registry.resolve_schema(["scheduler"], repo_root=ROOT)["direct_invocation"]["side_effects"]
    assert sched_direct_se["mode"] == "local_write"
    assert sched_direct_se["default_write_behavior"] == "read_only_unless_mark_flags"
    assert "preview_by_default" in text and "writes_unless_dry_run" in text and "read_only_unless_mark_flags" in text
    assert "run tick" in text and "run tick-cron" in text
    assert "notification_delivery_completed" in text and "已确认投递" in text

    perf_schema = schema_registry.resolve_schema(["option-performance", "report"], repo_root=ROOT)
    basis_param = next(p for p in perf_schema["parameters"] if p["name"] == "basis")
    for basis_val in basis_param["enum"]:
        assert f"--basis {basis_val}" in text, f"SKILL.md missing option-performance --basis {basis_val!r}"
    for flag in ("--contract-version", "--opening-start", "--opening-end", "--observation-date"):
        assert flag in text, f"SKILL.md missing option-performance v5 flag {flag!r}"

    sym_add_schema = schema_registry.resolve_schema(["symbols", "add"], repo_root=ROOT)
    assert sym_add_schema["side_effects"]["optimistic_lock"] == "config_source_sha256"
    assert "--expected-source-sha256" in text
    assert "om_envelope" in text and "native_json" in text

    # Operational subcommands outside root `--schema` must genuinely be outside root schema and noted in SKILL.md.
    for ops_cmd in ("update", "service", "secrets"):
        assert ops_cmd not in root_schema["resources"]
        assert ops_cmd in cli_main._HIDDEN_SPEC_LOADERS
        assert f"`{ops_cmd}`" in text, f"SKILL.md should note non-root-schema operational entry `{ops_cmd}`"

    # 4. Every concrete `./om` command in SKILL.md validates against real parsers + real `--schema`/hidden specs.
    sym_p = symbols_parser()
    cli_runtime.attach_global_flags_to_parser(sym_p)
    op_p = _build_option_positions_parser()

    concrete, templates, seen_ways = _validate_cli_markdown(
        text,
        root_schema=root_schema,
        sym_parser=sym_p,
        op_parser=op_p,
        include_inline=True,
        require_schema_action=True,
    )
    assert concrete, "SKILL.md must contain concrete ./om examples"
    assert any("./om <resource> --schema" in t for t in templates)
    assert any("./om <resource> <action> --schema" in t for t in templates)
    assert any("--help" in t for t in templates)
    assert {"version", "schema", "schema_resource", "ops_subcommand"} <= seen_ways

    # Concrete symbols add examples must include both preview (no --apply) and locked apply (--apply + lock).
    symbols_add_cmds = [argv for argv in concrete if cli_runtime.strip_leading_global_flags(argv)[:2] == ["symbols", "add"]]
    assert any("--apply" not in argv for argv in symbols_add_cmds), "SKILL.md must include a symbols add preview example"
    assert any("--apply" in argv and "--expected-source-sha256" in argv for argv in symbols_add_cmds), (
        "SKILL.md must include a symbols add locked apply example"
    )

    # 5. All local doc links in SKILL.md exist, have valid anchors, and are exported in release packages.
    links = _validate_markdown_doc_links(text, base_dir=ROOT, repo_root=ROOT, check_git_export=True)
    linked_paths = {rel for rel, _anchor in links}
    assert {"docs/INSTALL.md", "docs/SECRET_STORAGE.md", "docs/DEPLOY_LINUX_MAC.md", "RUNBOOK.md"} <= linked_paths


def test_linked_operational_docs_examples_match_real_cli_declarations() -> None:
    """Offline check: operational update/service/secrets examples referenced from SKILL.md match real CLI specs."""
    root_schema = schema_registry.build_root_schema(repo_root=ROOT)
    sym_p = symbols_parser()
    cli_runtime.attach_global_flags_to_parser(sym_p)
    op_p = _build_option_positions_parser()

    deploy_text = (ROOT / "docs" / "DEPLOY_LINUX_MAC.md").read_text(encoding="utf-8")
    deploy_concrete, _, deploy_ways = _validate_cli_markdown(
        deploy_text,
        root_schema=root_schema,
        sym_parser=sym_p,
        op_parser=op_p,
        include_inline=False,
        require_schema_action=False,
    )
    assert deploy_concrete
    assert "ops_subcommand" in deploy_ways
    # Verify moved update check/verify/apply/rollback & service status/drift/cleanup commands were validated.
    seen_ops = {tuple(argv[:2]) for argv in deploy_concrete if argv and argv[0] in {"update", "service"}}
    assert {
        ("update", "check"),
        ("update", "verify"),
        ("update", "apply"),
        ("update", "rollback"),
        ("service", "status"),
        ("service", "drift"),
        ("service", "cleanup"),
    } <= seen_ops

    secrets_text = (ROOT / "docs" / "SECRET_STORAGE.md").read_text(encoding="utf-8")
    secrets_concrete, _, secrets_ways = _validate_cli_markdown(
        secrets_text,
        root_schema=root_schema,
        sym_parser=sym_p,
        op_parser=op_p,
        include_inline=False,
        require_schema_action=False,
    )
    assert secrets_concrete
    assert "ops_subcommand" in secrets_ways
    seen_secrets = {tuple(argv[:2]) for argv in secrets_concrete if argv and argv[0] == "secrets"}
    assert {("secrets", "status"), ("secrets", "set"), ("secrets", "rotate"), ("secrets", "delete")} <= seen_secrets


@pytest.mark.parametrize(
    "stale_markdown",
    [
        # Retired command & retired binary
        "```bash\n./om tools run --tool healthcheck --json\n```",
        "```bash\n./om-agent spec\n```",
        # Nonexistent operational / schema subactions
        "```bash\n./om service upgrade --repo-root /opt/om/current --runtime-root /var/lib/om --confirm\n```",
        "```bash\n./om update deploy --repo-root /opt/om/current --runtime-root /var/lib/om\n```",
        "```bash\n./om symbols delete TSLA --config-yaml /tmp/config.yaml --json\n```",
        # Obsolete / nonexistent / misplaced flags
        "```bash\n./om symbols add TSLA --config-yaml /tmp/config.yaml --strategy csp --csp-max-strike 120 --expected-preview-sha256 abc --json\n```",
        "```bash\n./om notify perception --run-selector latest_notification --notification-date 2026-10-30 --json\n```",
        "```bash\n./om option-performance report --basis terminated --legacy-window 30d --json\n```",
        "```bash\n./om status --config-key us --account lx --view wheel_activation --json\n```",
        "```bash\n./om option-positions assigned-stock --config-key us --account lx --no-refresh-quotes --json\n```",
        # Invalid enum values & invalid expanded choice placeholders
        "```bash\n./om option-performance report --basis bogus --json\n```",
        "回读 `./om receipts read --type <trade|config> --json`",
        # Missing required operational arguments
        "```bash\n./om service status\n```",
        "```bash\n./om secrets set\n```",
        # Unregistered secret logical names (write and status positional args)
        "```bash\n./om secrets set feishu_app_secret\n```",
        "```bash\n./om secrets status feishu_app_secret\n```",
        "```bash\n./om secrets status feishu.bot.app_secret feishu_app_secret\n```",
        # Read-only ops check mistakenly given --confirm
        "```bash\n./om update check --repo-root /opt/om/current --runtime-root /var/lib/om --confirm\n```",
        "```bash\n./om service status --profile-path /var/lib/om/service.profile.json --confirm\n```",
        # Chained command hiding an expired command after && or ;
        "```bash\n./om --version && ./om service upgrade\n```",
        "```bash\n./om --version; ./om symbols delete TSLA --json\n```",
        # Unknown flag on --schema or --help or ellipsis-smuggled retired flag
        "```bash\n./om --schema --retired\n```",
        "```bash\n./om option-performance report --basis terminated --retired ...\n```",
        "```bash\n./om symbols add --retired --help\n```",
        "```bash\n./om symbols --retired --help\n```",
        "```bash\n./om symbols delete --help\n```",
        "```bash\n./om nonexistent --help\n```",
        # Unrecognized placeholder typo in concrete command
        "```bash\n./om symbols add TSLA --config-yaml /tmp/config.yaml --strategy csp --csp-max-strike 120 --apply --expected-source-sha256 <stale_sha> --json\n```",
    ],
)
def test_stale_or_invalid_doc_commands_are_intercepted(stale_markdown: str) -> None:
    """Negative counterexamples proving expired commands, renamed flags, bad enums, and missing args fail."""
    root_schema = schema_registry.build_root_schema(repo_root=ROOT)
    sym_p = symbols_parser()
    cli_runtime.attach_global_flags_to_parser(sym_p)
    op_p = _build_option_positions_parser()

    with pytest.raises((AssertionError, SystemExit)) as exc_info:
        _validate_cli_markdown(
            stale_markdown,
            root_schema=root_schema,
            sym_parser=sym_p,
            op_parser=op_p,
            include_inline=True,
            require_schema_action=True,
        )
    if isinstance(exc_info.value, SystemExit):
        assert exc_info.value.code != 0, f"SystemExit(0) must not be treated as rejection for: {stale_markdown}"


def test_schema_flag_drift_missing_apply_lock_and_unpackaged_links_are_intercepted() -> None:
    """Negative counterexamples proving schema-vs-doc flag drift, missing apply lock, valid --help, and link checks."""
    root_schema = schema_registry.build_root_schema(repo_root=ROOT)
    sym_p = symbols_parser()
    cli_runtime.attach_global_flags_to_parser(sym_p)
    op_p = _build_option_positions_parser()

    # 0. Positive sanity checks: group-level & action-level --help and valid secrets status pass cleanly.
    _validate_cli_markdown(
        "```bash\n"
        "./om symbols --help\n"
        "./om symbols add --help\n"
        "./om update --help\n"
        "./om service --help\n"
        "./om secrets --help\n"
        "./om secrets status\n"
        "./om secrets status feishu.bot.app_secret\n"
        "```",
        root_schema=root_schema,
        sym_parser=sym_p,
        op_parser=op_p,
    )

    # 1. Removing ONLY `--expected-source-sha256 <before_sha256>` from SKILL.md's commit example must fail.
    real_skill_text = SKILL_MD.read_text(encoding="utf-8")
    target_lock = "--apply --expected-source-sha256 <before_sha256> --json"
    assert target_lock in real_skill_text
    unlocked_skill_text = real_skill_text.replace(target_lock, "--apply --json", 1)
    with pytest.raises(AssertionError, match="--expected-source-sha256"):
        _validate_cli_markdown(
            unlocked_skill_text,
            root_schema=root_schema,
            sym_parser=sym_p,
            op_parser=op_p,
            include_inline=True,
            require_schema_action=True,
        )

    # 2. Even if argparse accepts a flag, removing it from the resolved `--schema` declaration must fail validation.
    def drifted_schema_resolver(tokens: list[str], *, repo_root: Path | None = None) -> dict[str, Any]:
        resolved = schema_registry.resolve_schema(tokens, repo_root=repo_root)
        if tokens == ["option-performance", "report"]:
            resolved = dict(resolved)
            resolved["parameters"] = [
                p for p in resolved["parameters"] if "--observation-date" not in (p.get("flags") or [])
            ]
        return resolved

    snippet = (
        "```bash\n"
        "./om option-performance report --config-key us --account lx "
        "--basis opening_cohort --contract-version v5 --period month --month 2026-12 "
        "--observation-date 2027-03-31 --json\n"
        "```"
    )
    # Passes against real schema...
    _validate_cli_markdown(snippet, root_schema=root_schema, sym_parser=sym_p, op_parser=op_p)
    # ...and fails immediately when `--observation-date` is dropped from the schema declaration.
    with pytest.raises(AssertionError, match="--observation-date"):
        _validate_cli_markdown(
            snippet,
            root_schema=root_schema,
            sym_parser=sym_p,
            op_parser=op_p,
            schema_resolver=drifted_schema_resolver,
        )

    # 3. Export-ignored docs, missing docs, broken anchors, and fenced-code comment anchors must all be rejected.
    with pytest.raises(AssertionError, match="export-ignore"):
        _validate_markdown_doc_links("[Release](docs/RELEASE_PROCESS.md)", base_dir=ROOT, repo_root=ROOT)
    with pytest.raises(AssertionError, match="Broken local markdown link"):
        _validate_markdown_doc_links("[Missing](docs/DOES_NOT_EXIST.md)", base_dir=ROOT, repo_root=ROOT)
    with pytest.raises(AssertionError, match="Broken markdown anchor"):
        _validate_markdown_doc_links("[BadAnchor](docs/DEPLOY_LINUX_MAC.md#不存在的章节)", base_dir=ROOT, repo_root=ROOT)
    with pytest.raises(AssertionError, match="Broken markdown anchor"):
        _validate_markdown_doc_links(
            "[CommentNotHeading](docs/DEPLOY_LINUX_MAC.md#核对-dry-run-后才执行)",
            base_dir=ROOT,
            repo_root=ROOT,
        )


def test_migrated_docs_examples_sell_put_cash_schema_and_active_links() -> None:
    """Offline check: migrated doc examples parse cleanly, sell-put-cash matches schema, active docs have no dead links."""
    root_schema = schema_registry.build_root_schema(repo_root=ROOT)
    sym_p = symbols_parser()
    cli_runtime.attach_global_flags_to_parser(sym_p)
    op_p = _build_option_positions_parser()

    # 1. Verify sell-put-cash schema classification matches doc side-effect wording.
    spc_schema = schema_registry.resolve_schema(["sell-put-cash"], repo_root=ROOT)
    assert spc_schema["side_effects"]["mode"] == "read_with_local_cache"
    assert "read_with_local_cache" in SKILL_MD.read_text(encoding="utf-8")
    agent_integration = (ROOT / "docs" / "AGENT_INTEGRATION.md").read_text(encoding="utf-8")
    tool_reference = (ROOT / "docs" / "TOOL_REFERENCE.md").read_text(encoding="utf-8")
    assert "read_with_local_cache" in agent_integration
    assert "不会为了查询而写本地 cache" not in agent_integration
    assert "read_with_local_cache" in tool_reference

    # 2. Validate every fenced bash example in migrated guide docs via real parsers & static secret registry.
    for rel in ("docs/AGENT_INTEGRATION.md", "docs/ASSIGNED_STOCK_RETURN_DESIGN.md"):
        doc_text = (ROOT / rel).read_text(encoding="utf-8")
        for block in _iter_fenced_blocks(doc_text, languages=frozenset({"bash", "sh"})):
            joined = re.sub(r"\\\n\s*", " ", block)
            for line in joined.splitlines():
                stripped = re.sub(r"^(?:[A-Z_][A-Z0-9_]*=\S+\s+)+", "", line.strip())
                if not stripped or stripped.startswith("#") or not re.match(r"^(?:\./)?om\s+", stripped):
                    continue
                argv = shlex.split(stripped)[1:]
                _parse_concrete_cli_argv(
                    argv,
                    root_schema=root_schema,
                    sym_parser=sym_p,
                    op_parser=op_p,
                    require_schema_action=False,
                    # Legacy AGENT_INTEGRATION.md uses `--side short` (parser alias in specs/operator.py; schema_enum is buy/sell).
                    strict_schema_enums=False,
                )

    # Also validate concrete accounts add inline example in AGENT_INTEGRATION.md.
    accounts_line = next(
        line for line in agent_integration.splitlines() if "./om accounts add " in line
    )
    accounts_cmd = re.search(r"`([^`]+)`", accounts_line)
    assert accounts_cmd is not None
    _parse_concrete_cli_argv(shlex.split(accounts_cmd.group(1))[1:], root_schema=root_schema, sym_parser=sym_p, op_parser=op_p)

    # 3. Verify withdrawals docs document real flags (not nonexistent --expected-preview-sha256).
    for rel in ("docs/TOOL_REFERENCE.md", "docs/WITHDRAWAL_RESERVES.md"):
        text = (ROOT / rel).read_text(encoding="utf-8")
        assert "--expected-preview-sha256" not in text, f"{rel} references nonexistent --expected-preview-sha256"
        assert "--expected-hash" in text and "--operation-id" in text

    # 4. Active operational/distributed docs must not point positively to retired om-agent / Tool Gateway.
    pm_readme = (ROOT / "plugins" / "portfolio-management" / "README.md").read_text(encoding="utf-8")
    assert "om-agent spec" not in pm_readme
    assert "om --schema" in pm_readme
    qm_operator = (ROOT / "docs" / "quality-monitoring" / "om-operator.md").read_text(encoding="utf-8")
    assert "Tool Gateway" not in qm_operator
    qm_readme = (ROOT / "docs" / "quality-monitoring" / "README.md").read_text(encoding="utf-8")
    assert "Tool Gateway" not in qm_readme
    assert "直接 Tool Gateway" not in tool_reference
    prod_arch = (ROOT / "docs" / "PRODUCT_ARCHITECTURE.md").read_text(encoding="utf-8")
    assert "CLI / Tool Gateway / Inbound" not in prod_arch
    assert "\n- Tool Gateway tools\n" not in prod_arch
    bot_design_line5 = (ROOT / "docs" / "BOT_DESIGN.md").read_text(encoding="utf-8").splitlines()[4]
    from src.application.agent_tool_registry import pure_read_tool_names, tool_names

    assert "Tool Gateway 共" not in bot_design_line5
    assert "外部 CLI Tool Gateway" in bot_design_line5 and "已退役" in bot_design_line5
    assert "src/application/agent_tool_registry.py" in bot_design_line5
    assert f"共 {len(tool_names())} 个内部工具、{len(pure_read_tool_names())} 个纯读工具" in bot_design_line5


@pytest.mark.parametrize("mode", ["success", "missing_config", "transport", "pollution"])
def test_documented_ssh_executes_only_bound_cli(tmp_path, cli_env, mode):
    from test_agent_plugin_smoke import _write_manage_symbols_generation

    _, config = _write_manage_symbols_generation(tmp_path)
    text = SKILL_MD.read_text(encoding="utf-8")
    script = text.split("<!-- agent-ssh-example:start -->")[1].split("```bash\n")[1].split("```")[0]
    command = (
        "cd /opt/options-monitor && "
        "./om --no-local-env-file --runtime-root /var/lib/options-monitor "
        "config validate --config-path /var/lib/options-monitor/config.us.json --json"
    )
    target_cfg = config if mode != "missing_config" else tmp_path / "absent.json"
    mapped = (
        command.replace("/opt/options-monitor", shlex.quote(str(ROOT)))
        .replace("/var/lib/options-monitor/config.us.json", shlex.quote(str(target_cfg)))
        .replace("/var/lib/options-monitor", shlex.quote(cli_env["OM_RUNTIME_ROOT"]))
    )
    fake_bin = tmp_path / "fake-bin"
    fake_bin.mkdir()
    fake = fake_bin / "ssh"
    fake.write_text(
        f"#!{sys.executable}\nimport sys, subprocess\n"
        f"assert sys.argv[1:] == {['-T', '-o', 'BatchMode=yes', '-o', 'StrictHostKeyChecking=yes', 'om-authorized-target', command]!r}\n"
        "with open('calls', 'a') as f: f.write('ssh\\n')\n"
        f"mode = {mode!r}\n"
        "print('synthetic transport stderr', file=sys.stderr)\n"
        "if mode == 'transport': sys.exit(255)\n"
        f"env = {cli_env!r}\n"
        f"r = subprocess.run(['/bin/bash', '-c', {mapped!r}], env=env, capture_output=True, text=True, timeout=30)\n"
        "if mode == 'pollution': print('banner')\n"
        "sys.stdout.write(r.stdout)\nsys.stderr.write(r.stderr)\nsys.exit(r.returncode)\n"
    )
    fake.chmod(0o700)
    result = subprocess.run(
        ["/bin/bash", "-c", script],
        cwd=tmp_path,
        env={**cli_env, "PATH": str(fake_bin)},
        capture_output=True,
        text=True,
        timeout=40,
    )
    assert result.returncode == 0, result.stderr
    assert (tmp_path / "calls").read_text() == "ssh\n"
    assert "synthetic transport stderr" in (tmp_path / "response.stderr").read_text()
    rc = int((tmp_path / "response.exit").read_text())
    stdout = (tmp_path / "response.json").read_text()
    if mode in ("transport", "pollution"):
        assert rc == (255 if mode == "transport" else 0)
        with pytest.raises(json.JSONDecodeError):
            json.loads(stdout)
    else:
        envelope = json.loads(stdout)
        assert rc == (0 if mode == "success" else 2)
        assert envelope["ok"] is (mode == "success")
        if mode == "missing_config":
            assert envelope["error"]["code"] == "CONFIG_ERROR"
        else:
            assert envelope["market"] == "us"
            assert Path(envelope["config_path"]).resolve() == config.resolve()
            assert envelope["freshness"]["ok"] is True
            assert envelope["schedule_contract"]["ok"] is True


def _seal_wheel_call_explanation_fixture(base: Path, *, old: bool = False, scenario: str | None = None, coverage_shares: int = 100, settlement_pending: bool = False):
    import pandas as pd
    from conftest import phase2_opening_row
    from test_wheel_scanning import AS_OF, _call_row, _converter, _read_model, _seal_dependencies
    from src.application.candidate_snapshot_manifest import publish_candidate_snapshot_manifest
    from src.application.strategy_scan_status import publish_strategy_scan_status, publish_strategy_scan_status_index
    from src.application.wheel.candidate_snapshot import seal_wheel_candidate_snapshot
    from src.application.wheel.capacity import finalize_wheel_capacity
    from src.application.wheel.scanning import run_wheel_call_scan

    model = _read_model()
    model["batches"].append({**model["batches"][0], "stock_lot_id": "skip", "wheel_branch_id": "skip", "monitoring_gate": "disabled"})
    rows = [
        phase2_opening_row(_call_row(option_type="call", strike=110, delta=0.3, contract_symbol="accepted")),
        phase2_opening_row(_call_row(option_type="call", strike=110, delta=0.4, contract_symbol="stage2")),
        phase2_opening_row(_call_row(option_type="call", strike=110, delta=0.3, contract_symbol="stage1", bid=0.4, ask=0.5, mid=0.45)),
        phase2_opening_row(_call_row(option_type="call", contract_symbol="missing-rv", term_matched_rv_status="missing")),
    ]
    if scenario == "all_skipped":
        for branch in model["batches"]:
            branch["monitoring_gate"] = "disabled"
    elif scenario == "no_candidate":
        rows = [rows[2]]
    elif scenario == "diagnostic":
        rows = [rows[3]]
    config = {"overrides": {"NVDA": {"call": {"min_volume": 0}}}}
    fees = {"exchange_rate_converter": _converter(), "stock_assignment_fee_fact_fn": lambda *_: {"basis": "estimated", "amount": 10}}
    scan = run_wheel_call_scan(model, config, {"frames": {"NVDA": pd.DataFrame(rows)}}, {}, fees, decision_time_ms=int(AS_OF.timestamp() * 1000))
    coverage_fact = {
        "account": "lx",
        "symbol": "NVDA",
        "status": "available",
        "shares_eligible": coverage_shares,
        "shares_locked": 0,
        "shares_reserved": 0,
        "capacity_identity_hash": "c" * 64,
    }
    if settlement_pending:
        coverage_fact.update({
            "status": "unavailable",
            "reason": "option_close_settlement_pending",
            "settlement_observation_eligible": True,
        })
    finalized = finalize_wheel_capacity(
        account="lx", wheel_read_model=model, wheel_scan=scan, opening_call_candidates=[], coverage_facts=[coverage_fact],
    )
    account_dir = base / "output_runs" / "synthetic" / "accounts" / "lx"
    scopes = finalized["scope_results"]
    for scope in scopes:
        publish_strategy_scan_status(
            report_dir=account_dir, run_id="synthetic", account="lx", market="US",
            symbol=scope["symbol"], strategy_family="wheel", direction="call",
            status=scope["status"], candidate_count=scope["candidate_count"], reason=scope.get("reason_code"),
        )
    expected = [{
        "market": "US", "symbol": "NVDA", "strategy_family": "wheel", "direction": "call",
        "strategy_mode": "wheel", "candidate_owner": "wheel", "account_config_sha256": "a" * 64,
    }]
    publish_strategy_scan_status_index(
        report_dir=account_dir, run_id="synthetic", account="lx",
        account_config_sha256="a" * 64, expected=expected, run_mode={"scan_mode": "standard", "executable": True},
    )
    if old:
        for batch in finalized["batches"]:
            batch.pop("effective_policy", None)
            batch.pop("policy_rejections", None)
    snapshot = seal_wheel_candidate_snapshot(
        base=base, run_id="synthetic", account="lx", market="us",
        account_config_sha256="a" * 64, strategy_policy_sha256="b" * 64,
        dependencies=_seal_dependencies(), scope_results=scopes,
        batches=finalized["batches"], capacity_allocations=finalized["allocations"],
        run_mode={"scan_mode": "standard", "executable": True}, sealed_at=AS_OF,
    )
    publish_candidate_snapshot_manifest(base=base, run_id="synthetic", account="lx", strategy_policy_sha256="b" * 64)
    return snapshot


@pytest.mark.parametrize(
    "scenario,old,shares,pending,rule,contracts",
    [
        (None, False, 100, False, "candidate_accepted", 1),
        ("all_skipped", False, 100, False, "wheel_disabled", 0),
        ("diagnostic", False, 100, False, "data_unavailable", 0),
        ("no_candidate", False, 100, False, "no_candidate", 0),
        ("no_candidate", True, 100, False, "no_candidate", 0),
        (None, False, 0, False, "share_capacity_insufficient", 0),
        (None, False, 100, True, "option_close_settlement_pending", 0),
    ],
)
def test_real_cli_wheel_branch_evidence(tmp_path, cli_env, scenario, old, shares, pending, rule, contracts):
    _seal_wheel_call_explanation_fixture(
        tmp_path, scenario=scenario, old=old, coverage_shares=shares, settlement_pending=pending
    )
    rc, envelope = run_om(
        cli_env,
        "--no-local-env-file",
        "--runtime-root",
        str(tmp_path),
        "candidates",
        "filter-explain",
        "--account",
        "lx",
        "--run-id",
        "synthetic",
        "--symbol",
        "NVDA",
        "--function",
        "wheel_call",
        "--limit",
        "40",
        "--json",
    )
    assert rc == 0 and envelope["ok"], envelope
    data = envelope["data"]
    assert data["account"] == data["scope"]["account"] == "lx"
    assert data["source_run_id"] == data["scope"]["run_id"] == "synthetic"
    assert data["symbol"] == data["scope"]["symbol"] == "NVDA"
    assert data["scope"]["function"] == "wheel_call"
    assert data["pagination"]["has_more"] is False
    assert len(data["functions"]) == 1
    assert data["functions"][0]["function"] == "wheel_call"
    events = data["functions"][0]["events"]
    assert {e["wheel_branch_id"] for e in events} == {"skip", "stock-1"}
    assert all((e["account"], e["run_id"]) == ("lx", "synthetic") for e in events)
    for branch, expected, grant in [("skip", "wheel_disabled", 0), ("stock-1", rule, contracts)]:
        matches = [e for e in events if e["wheel_branch_id"] == branch and e["rule"] == expected]
        assert len(matches) == 1
        assert matches[0]["reason_code"] == expected
        assert matches[0]["metric_value"]["granted_contracts"] == grant
        assert matches[0]["metric_value"]["has_final_candidate"] is (grant > 0)
    stock = [e for e in events if e["wheel_branch_id"] == "stock-1"]
    assert data["evidence_status"] == ("unavailable" if old else "available")
    assert data["conclusion_status"] == ("indeterminate" if old else "supported")
    if scenario == "no_candidate":
        rejected = [e for e in stock if e["rule"] == "return_annualized"]
        if old:
            assert not rejected and data["candidate_evidence_available"] is False
        else:
            assert len(rejected) == 1 and rejected[0]["is_rejection"] is True
            assert rejected[0]["metric_value"] < rejected[0]["threshold"]
    if scenario == "diagnostic":
        assert any(e.get("diagnostic", {}).get("reason_code") == "term_matched_rv_unavailable" for e in stock)
    if pending:
        assert next(e for e in stock if e["rule"] == rule)["metric_value"]["candidate_count"] == 1


def test_real_cli_symbols_preview_source_hash_guards_apply_and_readback(tmp_path, cli_env):
    from test_agent_plugin_smoke import _write_manage_symbols_generation

    source, config = _write_manage_symbols_generation(tmp_path)
    before_source = source.read_bytes()
    before_config = config.read_bytes()
    base_args = [
        "--no-local-env-file",
        "symbols",
        "add",
        "TSLA",
        "--config-yaml",
        str(source),
        "--strategy",
        "csp",
        "--csp-min-strike",
        "100",
        "--csp-max-strike",
        "120",
        "--sell-put-min-dte",
        "20",
        "--sell-put-max-dte",
        "45",
        "--json",
    ]
    # 1. Default preview returns native_json (top-level source_revision.before_sha256) and mutates neither file.
    rc, preview = run_om(cli_env, *base_args)
    assert rc == 0, preview
    assert "data" not in preview, "symbols add --json must return native_json, not om_envelope"
    assert preview["dry_run"] is True and preview["write_applied"] is False
    sha = preview["source_revision"]["before_sha256"]
    assert len(sha) == 64
    assert source.read_bytes() == before_source
    assert config.read_bytes() == before_config

    # 2. Missing --expected-source-sha256 is rejected without mutating either file.
    rc, missing_lock = run_om(cli_env, *base_args, "--apply")
    assert rc == 2 and missing_lock["ok"] is False
    assert missing_lock["error"]["code"] == "CONFIRMATION_REQUIRED"
    assert source.read_bytes() == before_source
    assert config.read_bytes() == before_config

    # 3. Stale --expected-source-sha256 is rejected without mutating either file.
    rc, stale_lock = run_om(cli_env, *base_args, "--apply", "--expected-source-sha256", "0" * 64)
    assert rc == 2 and stale_lock["ok"] is False
    assert stale_lock["error"]["code"] == "STALE_PREVIEW"
    assert source.read_bytes() == before_source
    assert config.read_bytes() == before_config

    # 4. Exact --expected-source-sha256 applies (native_json) and updates BOTH config.yaml and config.us.json.
    rc, applied = run_om(cli_env, *base_args, "--apply", "--expected-source-sha256", sha)
    assert rc == 0, applied
    assert "data" not in applied
    assert applied["dry_run"] is False and applied["write_applied"] is True
    assert source.read_bytes() != before_source
    assert config.read_bytes() != before_config

    # 5. Readback via native `symbols list` (native_json) and `symbols show` (om_envelope) verifies exact CSP bounds.
    rc, listed = run_om(cli_env, "--no-local-env-file", "symbols", "list", "--config-yaml", str(source), "--market", "us", "--json")
    assert rc == 0, listed
    assert "data" not in listed, "symbols list --json must return native_json"
    assert sorted(r["symbol"] if isinstance(r, dict) else r for r in listed["symbols"]) == ["NVDA", "TSLA"]

    rc, shown = run_om(cli_env, "--no-local-env-file", "symbols", "show", "TSLA", "--config-yaml", str(source), "--json")
    assert rc == 0, shown
    assert shown["ok"] is True
    show_data = shown["data"]
    assert show_data["found"] is True
    assert show_data["canonical_symbol"] == "TSLA"
    sell_put = show_data["strategies"]["sell_put"]
    assert sell_put["enabled"] is True
    assert sell_put["min_strike"] == 100.0
    assert sell_put["max_strike"] == 120.0
    assert sell_put["min_dte"] == 20
    assert sell_put["max_dte"] == 45
