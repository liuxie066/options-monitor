"""Lightweight declarative specification for `om version` (hybrid direct + update)."""
from __future__ import annotations

from src.interfaces.cli.command_spec import (
    ActionSpec,
    CommandGroupSpec,
    OutputFormatSpec,
    ParamSpec,
    SideEffectsSpec,
)


def get_spec() -> CommandGroupSpec:
    return CommandGroupSpec(
        name="version",
        kind="hybrid",
        description="Check remote released versions directly or manage local VERSION updates.",
        help="check latest released version from git tags or update local VERSION",
        subparser_dest="version_command",
        direct_invocation=ActionSpec(
            name="",
            command="om version",
            description="Check latest released version from remote git tags or GitHub release metadata.",
            stage1_tool="version_check",
            parameters=(
                ParamSpec("remote_name", ("--remote-name",), default="origin"),
            ),
            output_format=OutputFormatSpec(
                supported=("json",),
                default="json",
                envelope_kind="native_json",
                exit_codes={
                    "0": "checked_or_legacy_compat_output",
                    "2": "check_failed_in_json_mode_or_input_error",
                },
            ),
            side_effects=SideEffectsSpec(
                mode="read_only",
                network_dependencies=("git_remote_tags_read_only",),
                linkages=("Use `om --version` for strictly offline local VERSION read.",),
            ),
            examples=("om version --json", "om --version --json"),
        ),
        actions=(
            ActionSpec(
                name="update",
                command="om version update",
                description="Preview or update the local VERSION file (manual semver or --bump auto recommendation).",
                help="preview or update local VERSION",
                stage1_tool="version_update",
                parameters=(
                    ParamSpec("target_version", ("--target-version",), default=None, description="Explicit target semver."),
                    ParamSpec("bump", ("--bump",), enum=("major", "minor", "patch", "auto"), default=None, description="Bump strategy."),
                    ParamSpec("remote_name", ("--remote-name",), default="origin", description="Remote name used by --bump auto."),
                    ParamSpec("recommendation_digest", ("--recommendation-digest",), default=None, description="Required with --bump auto --apply."),
                    ParamSpec("expected_base_version", ("--expected-base-version",), default=None),
                    ParamSpec("expected_target_version", ("--expected-target-version",), default=None),
                    ParamSpec("allow_downgrade", ("--allow-downgrade",), "boolean", action="store_true", default=False),
                    ParamSpec("apply", ("--apply",), "boolean", action="store_true", default=False),
                    ParamSpec("confirm", ("--confirm",), "boolean", action="store_true", default=False),
                    ParamSpec("format", ("--format",), enum=("text", "json"), default="json", hidden=True),
                ),
                output_format=OutputFormatSpec(supported=("json",), default="json"),
                side_effects=SideEffectsSpec(
                    mode="local_write",
                    mutating=True,
                    network_dependencies=("git_remote_tags_read_only (only when --bump auto)",),
                    default_write_behavior="preview_by_default",
                    affects=("VERSION",),
                    linkages=("Writes local VERSION only; does not commit, tag, push, release, or upgrade services.",),
                    preview_supported=True,
                    apply_flags=("--apply", "--confirm"),
                    optimistic_lock="recommendation_digest",
                    additional_guards=("expected_base_version", "expected_target_version"),
                    readback_commands=("om --version --json",),
                ),
                examples=("om version update --bump patch --json", "om version update --bump auto --json"),
            ),
        ),
    )


__all__ = ["get_spec"]
