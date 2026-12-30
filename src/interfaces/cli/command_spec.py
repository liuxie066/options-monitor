"""Declarative CLI command specification: single source for argparse parsers and offline schema."""
from __future__ import annotations

import argparse
from copy import deepcopy
from dataclasses import dataclass, field
from typing import Any


class _Sentinel:
    def __init__(self, name: str) -> None:
        self._name = name

    def __repr__(self) -> str:
        return self._name


UNSET = _Sentinel("UNSET")
OMIT = _Sentinel("OMIT")

SCHEMA_VERSION = "1.0"
APPROVAL_MODEL = "external"
APPROVAL_NOTE = (
    "OM does not implement an internal approval workflow. Side-effect metadata, "
    "preview flags, optimistic-lock fields, and readback commands are factual "
    "contract descriptors; confirmation policy is outside OM."
)

GLOBAL_FLAGS: list[dict[str, Any]] = [
    {
        "name": "json",
        "flags": ["--json"],
        "type": "boolean",
        "default": False,
        "description": "Emit a single JSON document on stdout and route logs/diagnostics to stderr.",
    },
    {
        "name": "format",
        "flags": ["--format"],
        "type": "string",
        "enum": ["text", "json"],
        "description": "Legacy output format option; --json conflicts with --format text.",
    },
    {
        "name": "schema",
        "flags": ["--schema"],
        "type": "boolean",
        "default": False,
        "description": "Emit machine-readable schema JSON offline without loading .env or runtime discovery.",
    },
    {
        "name": "no_local_env_file",
        "flags": ["--no-local-env-file"],
        "type": "boolean",
        "default": False,
        "description": "Disable automatic .env, options-monitor.env, and user runtime-root record discovery.",
    },
    {
        "name": "runtime_root",
        "flags": ["--runtime-root"],
        "type": "string",
        "description": "Explicit runtime root directory for state, reports, runs, logs, and rebuild targets.",
    },
    {
        "name": "config",
        "flags": ["--config", "--config-yaml", "--config-path"],
        "type": "string",
        "description": "Explicit authoring YAML or generated runtime JSON config file path.",
    },
    {
        "name": "env_file",
        "flags": ["--env-file"],
        "type": "string",
        "description": "Explicit env file path.",
    },
]

WRITE_CONTRACT_FIELDS: tuple[str, ...] = (
    "dry_run",
    "write_applied",
    "audit_id",
    "before_summary",
    "after_summary",
    "backup_path",
    "rollback_hint",
)


@dataclass(frozen=True)
class ParamSpec:
    """Single-source parameter definition for both argparse and --schema."""

    name: str
    flags: tuple[str, ...]
    param_type: str = "string"
    required: bool = False
    default: Any = None
    enum: tuple[Any, ...] | None = None
    description: str = ""
    help: str | None = None
    dest: str | None = None
    action: str | None = None
    nargs: int | str | None = None
    metavar: str | None = None
    mutex_group: str | None = None
    parser_type: Any = None
    hidden: bool = False
    schema_only: bool = False
    parser_default: Any = UNSET
    # Explicit compatibility overrides when baseline schema display differs from parser runtime behavior.
    schema_default: Any = UNSET
    schema_enum: Any = UNSET
    schema_flags: tuple[str, ...] | None = None
    schema_required: bool | None = None

    @property
    def is_positional(self) -> bool:
        return bool(self.flags) and not self.flags[0].startswith("-")

    def effective_schema_flags(self) -> list[str]:
        return list(self.schema_flags if self.schema_flags is not None else self.flags)

    def to_schema_dict(self) -> dict[str, Any]:
        req = self.required if self.schema_required is None else self.schema_required
        spec: dict[str, Any] = {
            "name": self.name,
            "flags": self.effective_schema_flags(),
            "type": self.param_type,
            "required": bool(req),
            "description": self.description,
        }
        if self.schema_default is OMIT:
            pass
        elif self.schema_default is not UNSET:
            if self.schema_default is not None:
                spec["default"] = self.schema_default
        else:
            if self.default is not None and self.default is not argparse.SUPPRESS:
                spec["default"] = self.default
            elif (
                self.action == "store_true"
                or (self.action is None and self.parser_type is None and self.param_type == "boolean")
            ):
                spec["default"] = False

        if self.schema_enum is OMIT:
            pass
        elif self.schema_enum is not UNSET:
            if self.schema_enum is not None:
                spec["enum"] = list(self.schema_enum)
        elif self.enum is not None:
            spec["enum"] = list(self.enum)
        return spec


@dataclass(frozen=True)
class MutexGroupSpec:
    name: str
    required: bool = False


@dataclass(frozen=True)
class SideEffectsSpec:
    mode: str = "read_only"
    mutating: bool = False
    network_dependencies: tuple[str, ...] = ()
    default_write_behavior: str = "read_only"
    affects: tuple[str, ...] = ()
    linkages: tuple[str, ...] = ()
    preview_supported: bool = False
    preview_flags: tuple[str, ...] = ()
    apply_flags: tuple[str, ...] = ()
    optimistic_lock: str = "none"
    additional_guards: tuple[str, ...] = ()
    readback_commands: tuple[str, ...] = ()
    write_contract_fields: tuple[str, ...] | None = None

    def to_schema_dict(self, *, infer_write_contract_fields: bool = True) -> dict[str, Any]:
        fields = (
            list(self.write_contract_fields)
            if self.write_contract_fields is not None
            else (list(WRITE_CONTRACT_FIELDS) if (self.mutating and infer_write_contract_fields) else [])
        )
        return {
            "mode": self.mode,
            "mutating": bool(self.mutating),
            "network_dependencies": list(self.network_dependencies),
            "default_write_behavior": self.default_write_behavior,
            "affects": list(self.affects),
            "linkages": list(self.linkages),
            "preview_supported": bool(self.preview_supported),
            "preview_flags": list(self.preview_flags),
            "apply_flags": list(self.apply_flags),
            "optimistic_lock": self.optimistic_lock,
            "additional_guards": list(self.additional_guards),
            "readback_commands": list(self.readback_commands),
            "write_contract_fields": fields,
        }


@dataclass(frozen=True)
class OutputFormatSpec:
    supported: tuple[str, ...] = ("json",)
    default: str = "json"
    envelope_kind: str = "om_envelope"
    response_fields: tuple[str, ...] | None = None
    exit_codes: dict[str, str] = field(
        default_factory=lambda: {"0": "success", "2": "input_config_or_validation_error"}
    )
    modes: dict[str, Any] | None = None

    def to_schema_dict(self, *, infer_envelope_fields: bool = True) -> dict[str, Any]:
        if self.response_fields is not None:
            resolved_fields = list(self.response_fields)
        elif infer_envelope_fields or self.envelope_kind == "om_envelope":
            resolved_fields = [
                "schema_version",
                "tool_name",
                "ok",
                "data",
                "warnings",
                "error",
                "meta",
            ]
        else:
            resolved_fields = []
        out: dict[str, Any] = {
            "supported": list(self.supported),
            "default": self.default,
            "json_flag": "--json",
            "envelope_kind": self.envelope_kind,
            "response_fields": resolved_fields,
            "exit_codes": dict(self.exit_codes),
        }
        if self.modes is not None:
            out["modes"] = deepcopy(self.modes)
        return out


@dataclass(frozen=True)
class ActionSpec:
    name: str
    command: str
    description: str
    parameters: tuple[ParamSpec, ...] = ()
    mutex_groups: tuple[MutexGroupSpec, ...] = ()
    output_format: OutputFormatSpec | None = None
    side_effects: SideEffectsSpec | None = None
    examples: tuple[str, ...] = ()
    stage1_tool: str | None = None
    required_one_of: tuple[tuple[str, ...], ...] = ()
    help: str | None = None
    parser_description: str | None = None
    epilog: str | None = None
    public: bool = True
    handler: str | None = None
    parser_aliases: tuple[str, ...] = ()
    defaults: dict[str, Any] = field(default_factory=dict)
    allow_abbrev: bool = True

    def __post_init__(self) -> None:
        if not self.public and (self.output_format is not None or self.side_effects is not None):
            raise ValueError(
                f"hidden parser-only action {self.command!r} must not declare public schema output_format/side_effects"
            )


@dataclass(frozen=True)
class CommandGroupSpec:
    name: str
    kind: str  # "single_command" | "resource_group" | "hybrid"
    description: str
    help: str | None = None
    subparser_dest: str | None = None
    subparser_required: bool = True
    nested_subparser_dests: dict[str, str] = field(default_factory=dict)
    nested_helps: dict[str, str] = field(default_factory=dict)
    nested_defaults: dict[str, dict[str, Any]] = field(default_factory=dict)
    direct_invocation: ActionSpec | None = None
    root_parameters: tuple[ParamSpec, ...] = ()
    actions: tuple[ActionSpec, ...] = ()
    public: bool = True
    handler: str | None = None


def compile_action_schema(action: ActionSpec) -> dict[str, Any]:
    """Compile a public ActionSpec into the exact --schema detail payload."""
    if not action.public:
        raise ValueError(f"hidden parser-only action cannot be compiled into public --schema: {action.command}")
    params = [param.to_schema_dict() for param in action.parameters if not param.hidden]
    all_param_flags = {flag for p in params for flag in (p.get("flags") or ())}
    has_format_param = "--format" in all_param_flags
    has_config_param = bool(all_param_flags & {"--config", "--config-path", "--config-yaml"})
    applicable_globals = [
        item["name"]
        for item in GLOBAL_FLAGS
        if (item["name"] != "format" or has_format_param)
        and (item["name"] != "config" or has_config_param)
    ]
    out_spec = action.output_format or OutputFormatSpec()
    se_spec = action.side_effects or SideEffectsSpec()
    out_fmt = out_spec.to_schema_dict(infer_envelope_fields=True)
    spec: dict[str, Any] = {
        "command": action.command,
        "description": action.description,
        "parameters": params,
        "global_flags": applicable_globals,
        "output_format": out_fmt,
        "side_effects": se_spec.to_schema_dict(infer_write_contract_fields=True),
        "exit_codes": dict(out_fmt["exit_codes"]),
        "examples": list(action.examples),
    }
    if action.required_one_of:
        spec["required_one_of"] = [list(group) for group in action.required_one_of]
    if action.stage1_tool:
        spec["stage1_tool"] = action.stage1_tool
    return spec


def compile_group_schema_entry(group: CommandGroupSpec) -> dict[str, Any]:
    """Compile a CommandGroupSpec into the registry entry shape consumed by resolve_schema."""
    if group.kind == "single_command":
        if group.direct_invocation is None:
            raise ValueError(f"single_command {group.name!r} missing direct_invocation")
        return {
            "kind": "single_command",
            "detail": compile_action_schema(group.direct_invocation),
        }
    public_actions = {
        act.name: compile_action_schema(act)
        for act in group.actions
        if act.public
    }
    if group.kind == "hybrid":
        if group.direct_invocation is None:
            raise ValueError(f"hybrid {group.name!r} missing direct_invocation")
        return {
            "kind": "hybrid",
            "description": group.description,
            "direct_invocation": compile_action_schema(group.direct_invocation),
            "actions": public_actions,
        }
    return {
        "kind": "resource_group",
        "description": group.description,
        "actions": public_actions,
    }


def _resolve_parser_type(param: ParamSpec) -> Any:
    if param.parser_type is not None:
        return param.parser_type
    if param.param_type == "integer":
        return int
    if param.param_type == "number":
        return float
    return None


def _add_parameters_to_parser(
    parser: argparse.ArgumentParser,
    parameters: tuple[ParamSpec, ...],
    mutex_groups: tuple[MutexGroupSpec, ...] = (),
) -> None:
    """Register parameters and mutex groups onto an ArgumentParser."""
    groups: dict[str, Any] = {}
    for mg in mutex_groups:
        groups[mg.name] = parser.add_mutually_exclusive_group(required=mg.required)

    for param in parameters:
        if param.schema_only:
            continue
        if param.mutex_group:
            if param.mutex_group not in groups:
                groups[param.mutex_group] = parser.add_mutually_exclusive_group()
            target = groups[param.mutex_group]
        else:
            target = parser

        kwargs: dict[str, Any] = {}
        effective_action = param.action
        if (
            effective_action is None
            and param.parser_type is None
            and param.param_type == "boolean"
            and not param.is_positional
        ):
            effective_action = "store_true"

        if effective_action is not None:
            kwargs["action"] = effective_action

        if effective_action in {"store_true", "store_false"}:
            if param.parser_default is not UNSET:
                kwargs["default"] = param.parser_default
            elif param.default not in (None, False) and effective_action == "store_true":
                kwargs["default"] = param.default
            elif param.default not in (None, True) and effective_action == "store_false":
                kwargs["default"] = param.default
        else:
            if param.parser_default is not UNSET:
                default_val = param.parser_default
            elif not param.is_positional:
                default_val = param.default
            elif param.default is not None:
                default_val = param.default
            else:
                default_val = UNSET
            if default_val is not UNSET:
                if effective_action == "append" and isinstance(default_val, (tuple, list)):
                    kwargs["default"] = list(default_val)
                else:
                    kwargs["default"] = default_val
            if param.enum is not None:
                kwargs["choices"] = list(param.enum)
            ptype = _resolve_parser_type(param)
            if ptype is not None:
                kwargs["type"] = ptype
            if param.nargs is not None:
                kwargs["nargs"] = param.nargs
            if param.metavar is not None:
                kwargs["metavar"] = param.metavar

        if not param.is_positional:
            if param.required:
                kwargs["required"] = True
            if param.dest is not None:
                kwargs["dest"] = param.dest

        help_text = param.help if param.help is not None else (param.description or None)
        if help_text is not None:
            kwargs["help"] = help_text

        target.add_argument(*param.flags, **kwargs)


def add_action_arguments(parser: argparse.ArgumentParser, action: ActionSpec) -> None:
    """Register all argparse arguments and mutex groups declared on an ActionSpec."""
    _add_parameters_to_parser(parser, action.parameters, action.mutex_groups)
    if action.epilog is not None:
        parser.epilog = action.epilog
    if action.defaults:
        parser.set_defaults(**action.defaults)


def populate_subparsers_from_actions(
    top_sub: argparse._SubParsersAction[Any],
    group: CommandGroupSpec,
    actions: tuple[ActionSpec, ...],
    *,
    selected_action: str | None = None,
) -> None:
    """Mount a sequence of ActionSpecs onto an existing top-level subparsers action."""
    nested_subparsers: dict[str, argparse._SubParsersAction[Any]] = {"": top_sub}

    for act in actions:
        parts = act.name.split()
        if not parts:
            raise ValueError(f"empty action name in group {group.name!r}")
        for depth in range(1, len(parts)):
            prefix = " ".join(parts[:depth])
            if prefix not in nested_subparsers:
                parent_prefix = " ".join(parts[: depth - 1])
                segment = parts[depth - 1]
                parent_kwargs: dict[str, Any] = {}
                if prefix in group.nested_helps:
                    parent_kwargs["help"] = group.nested_helps[prefix]
                parent_parser = nested_subparsers[parent_prefix].add_parser(segment, **parent_kwargs)
                if prefix in group.nested_defaults:
                    parent_parser.set_defaults(**group.nested_defaults[prefix])
                nested_dest = group.nested_subparser_dests.get(
                    prefix, f"{segment.replace('-', '_')}_command"
                )
                nested_subparsers[prefix] = parent_parser.add_subparsers(
                    dest=nested_dest,
                    required=True,
                )

        parent_prefix = " ".join(parts[:-1])
        leaf_name = parts[-1]
        leaf_kwargs: dict[str, Any] = {}
        act_help = act.help if act.help is not None else act.description
        if act_help:
            leaf_kwargs["help"] = act_help
        if act.parser_description is not None:
            leaf_kwargs["description"] = act.parser_description
        if act.parser_aliases:
            leaf_kwargs["aliases"] = list(act.parser_aliases)
        if not act.allow_abbrev:
            leaf_kwargs["allow_abbrev"] = False
        leaf_parser = nested_subparsers[parent_prefix].add_parser(leaf_name, **leaf_kwargs)
        if (
            selected_action is None
            or selected_action == act.name
            or selected_action == parts[0]
            or selected_action in act.parser_aliases
        ):
            add_action_arguments(leaf_parser, act)


def _populate_group_actions(
    root: argparse.ArgumentParser,
    group: CommandGroupSpec,
    *,
    selected_action: str | None = None,
    subcommand_mode: bool = False,
) -> None:
    if group.root_parameters:
        _add_parameters_to_parser(root, group.root_parameters)

    if group.kind == "single_command":
        if group.direct_invocation is not None:
            add_action_arguments(root, group.direct_invocation)
        return

    if group.kind == "hybrid" and not subcommand_mode:
        if group.direct_invocation is not None:
            add_action_arguments(root, group.direct_invocation)
        return

    if not group.actions:
        if group.direct_invocation is not None:
            add_action_arguments(root, group.direct_invocation)
        return

    top_sub = root.add_subparsers(
        dest=group.subparser_dest or f"{group.name.replace('-', '_')}_command",
        required=group.subparser_required,
    )
    populate_subparsers_from_actions(top_sub, group, group.actions, selected_action=selected_action)


def build_group_subparser(
    subparsers: argparse._SubParsersAction[Any],
    group: CommandGroupSpec,
    *,
    selected_action: str | None = None,
    subcommand_mode: bool = False,
) -> argparse.ArgumentParser:
    """Mount a CommandGroupSpec onto an existing parent subparsers action."""
    kwargs: dict[str, Any] = {}
    root_help = group.help if group.help is not None else group.description
    if root_help:
        kwargs["help"] = root_help
    root = subparsers.add_parser(group.name, **kwargs)
    _populate_group_actions(
        root,
        group,
        selected_action=selected_action,
        subcommand_mode=subcommand_mode,
    )
    return root


def build_standalone_parser(
    group: CommandGroupSpec,
    *,
    prog: str | None = None,
    description: str | None = None,
    selected_action: str | None = None,
) -> argparse.ArgumentParser:
    """Build a standalone ArgumentParser for a CommandGroupSpec."""
    parser = argparse.ArgumentParser(
        prog=prog,
        description=description if description is not None else group.description,
    )
    _populate_group_actions(parser, group, selected_action=selected_action)
    return parser


__all__ = [
    "APPROVAL_MODEL",
    "APPROVAL_NOTE",
    "ActionSpec",
    "CommandGroupSpec",
    "GLOBAL_FLAGS",
    "MutexGroupSpec",
    "OMIT",
    "OutputFormatSpec",
    "ParamSpec",
    "SCHEMA_VERSION",
    "SideEffectsSpec",
    "UNSET",
    "WRITE_CONTRACT_FIELDS",
    "add_action_arguments",
    "build_group_subparser",
    "build_standalone_parser",
    "compile_action_schema",
    "compile_group_schema_entry",
    "populate_subparsers_from_actions",
]
