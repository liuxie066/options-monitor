"""Render release asset verification status and update only an existing Release body."""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import subprocess
import sys

import release_checks as checks

START = "<!-- om-runtime-bundles:start -->"
END = "<!-- om-runtime-bundles:end -->"


def status_block(tag, sha, state, run_url):
    lines = [
        START,
        "### Release artifacts",
        "",
        f"Status: **{state}**",
        "",
        f"Tag: `{tag}` · Commit: `{sha}`",
        "",
        "Distribution: universal cross-platform source archive + official wheels (`uv` + Python 3.12).",
    ]
    if state == "building":
        lines += [
            "",
            "核心产物发布与远端回读进行中；请在状态更新为 ready 后安装。",
            "支持通过 `scripts/install.sh`（默认 `uv` + Python 3.12 通用安装）、显式源码安装（`install.sh --source`）或受控升级（`om update apply`）消费本版本。",
        ]
    elif state == "failed":
        lines += [
            "",
            "核心产物发布、远端回读或状态收尾失败（含取消），本次未确认 Release 已就绪。",
            "请查看 Actions 失败步骤；在原 run 选择 Re-run all jobs，仍作用于同一个 Release。",
            "请重跑整次 run，以便重新标记 building；仅 Re-run failed jobs 不会重置上次的 failed 状态。",
        ]
    elif state == "ready":
        core_assets, _ = checks.core_publication_assets(tag)
        plugin_count = len(checks.OFFICIAL_PLUGINS)
        lines += [
            "",
            f"核心 Release 的 {len(core_assets)} 项通用资产（源码归档、`VERSION`、`om-schema.json`、{plugin_count} 个官方插件 wheel 及 `om-plugins.json` / `om-plugins.md`）已完成远端大小与 SHA-256 回读核对。",
            "支持 macOS arm64 / macOS x86_64 / Linux x86_64 共用本套资产：默认使用 `scripts/install.sh`（`uv` + Python 3.12），受管长期服务继续使用 `install.sh --source` 与 `om update apply`。",
        ]
    else:
        raise checks.EvidenceError("invalid release artifact status")
    lines += ["", f"[发布与回读日志]({run_url})", END]
    return "\n".join(lines)


def render_status(body, block):
    if START not in body and END not in body:
        return body.rstrip() + "\n\n" + block + "\n"
    if body.count(START) != 1 or body.count(END) != 1 or body.index(START) >= body.index(END):
        raise checks.EvidenceError("invalid release status markers")
    start, end = body.index(START), body.index(END) + len(END)
    return body[:start] + block + body[end:]


def update_status(api, tag, sha, state, run_url, *, run=subprocess.run):
    if state == "ready":
        release = checks.readback_core(api, tag, sha)
    else:
        release = checks.existing_release(api, tag, sha)
    body = render_status(release.get("body") or "", status_block(tag, sha, state, run_url))
    run(
        ["gh", "api", "--method", "PATCH", f"repos/{checks.REPOSITORY}/releases/{release['id']}", "--input", "-"],
        input=json.dumps({"body": body}),
        text=True,
        check=True,
        stdout=subprocess.DEVNULL,
        timeout=60,
    )
    if checks.existing_release(api, tag, sha).get("body") != body:
        raise checks.EvidenceError("release status readback mismatch")
    print(f"[RUNTIME_RELEASE_STATUS] tag={tag} state={state}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=("prepare-notes", "update"))
    parser.add_argument("--notes", type=Path)
    parser.add_argument("--state", choices=("ready", "failed"))
    args = parser.parse_args()
    try:
        tag, sha = (os.environ.get(k, "") for k in ("RELEASE_TAG", "GITHUB_SHA"))
        head = subprocess.check_output(["git", "rev-parse", "HEAD"], text=True, timeout=10).strip()
        checks.source_identity(
            repo=os.environ.get("GITHUB_REPOSITORY", ""),
            sha=sha,
            head=head,
            version=Path("VERSION").read_text().strip(),
            tag=tag,
        )
        run_url = f"https://github.com/{checks.REPOSITORY}/actions/runs/{os.environ['GITHUB_RUN_ID']}"
        if args.mode == "prepare-notes":
            if args.notes is None:
                parser.error("prepare-notes requires --notes")
            body = render_status(args.notes.read_text(), status_block(tag, sha, "building", run_url))
            args.notes.write_text(body)
        else:
            if args.state is None:
                parser.error("update requires --state")
            update_status(
                checks.GitHubReads(os.environ.get("GH_TOKEN", "")),
                tag,
                sha,
                args.state,
                run_url,
            )
        return 0
    except (checks.EvidenceError, OSError, ValueError, subprocess.SubprocessError) as exc:
        print(f"[RUNTIME_RELEASE_ERROR] {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
