#!/usr/bin/env bash
set -euo pipefail

REPO_URL="https://github.com/liuxie066/options-monitor.git"
PREFIX="${HOME}/apps/options-monitor"
VERSION=""
PYTHON_BIN="${PYTHON:-}"
EXPLICIT_PYTHON=""
UV_BIN="${UV_BIN:-}"
UV_EXPLICIT=0
UV_FLAG_SET=0
NO_BOOTSTRAP_UV=0
ASSET_DIR=""
EXPECTED_ARCHIVE_SHA256=""
RESOLVED_ARCHIVE_SHA256=""
OFFLINE_INSTALL=0
SOURCE_INSTALL=0
WITH_SERVER=0
WITH_DEV=0
WITH_POSITION_ADVICE=0
WITH_FEISHU=0
WITH_WECHAT=0
WITH_BROKER_FUTU=0
WITH_BROKER_LONGBRIDGE=0
FORCE=0
INSTALL_CLI=1
BIN_DIR="${HOME}/.local/bin"
FORCE_CLI_WRAPPER=0
OS_NAME="$(uname -s 2>/dev/null || printf 'unknown')"

PINNED_PYTHON_VERSION="3.12"
UV_VERSION="0.14.0"
UV_SHA256_DARWIN_ARM64="9f29a3f22aff771cb5695eb5e3f77e359177e6d09ea0278b0aa3928ec6b63fb1"
UV_SHA256_DARWIN_X86_64="07fdb9ee2c47f75a690aa112499a47795d16f4d4c6003e1fb039d129a7f75f45"
UV_SHA256_LINUX_X86_64="5ef099434875a9c9178db4c6d058b829f9b0619aaf9258ee38dec848acc216b9"

CHECKSUM_TOOL=""
UV_PLATFORM=""

usage() {
  cat <<'EOF'
Usage:
  install.sh [--version latest] [--prefix "$HOME/apps/options-monitor"]

Installs the latest GitHub release, or one pinned options-monitor release, into:
  <prefix>/releases/<version>
  <prefix>/current -> <prefix>/releases/<version>

The default installer uses uv with locked Python 3.12 and the universal
cross-platform GitHub Release source archive + official plugin wheels
(shared by macOS arm64, macOS x86_64 and Linux x86_64). It verifies SHA-256
checksums and release identity, creates a relocatable .venv, validates the
runtime, updates current, and by default creates a user-level om wrapper.
It does not write runtime config, write env secrets, start services, create
timers, connect to OpenD, send Feishu messages, or touch SQLite state.

Options:
  --version VERSION     Release tag to install, for example v1.2.118.
                        Default: latest published GitHub release, never main.
  --prefix PATH         Install root. Default: $HOME/apps/options-monitor.
  --repo-url URL        Git repository URL.
  --source              Explicit Git + system Python source installation; requires Git and Python >=3.12.
  --python PATH         Python executable (or spec in uv mode). Default: 3.12 in uv mode; python3.12 then python3 in --source mode.
  --uv PATH             Explicit uv executable path (default uv mode only).
  --no-bootstrap-uv     Fail instead of downloading pinned uv when uv is not installed (default uv mode only).
  --asset-dir PATH      Local release asset directory containing options-monitor-<tag>.tar.gz and optional wheels/ or om-plugins.json (default uv mode only).
  --sha256 HEX          Expected 64-hex SHA-256 of options-monitor-<tag>.tar.gz (requires --asset-dir).
  --offline             Zero-network installation using --asset-dir, local uv, local Python 3.12, and prebuilt wheels/ (default uv mode only).
  --install-cli         Create user-level om wrapper. Default.
  --no-install-cli      Do not create user-level CLI wrappers.
  --bin-dir PATH        Wrapper directory. Default: $HOME/.local/bin.
  --force-cli-wrapper   Overwrite existing non-options-monitor wrapper files.
  --with-server         Also install requirements/server.txt.
  --with-dev            Also install requirements/dev.txt (source mode only).
  --with-position-advice Compatibility no-op (Position Advice is now built into OM; does not enable close_advice.enabled).
  --with-feishu         Install the optional Feishu message package (source mode only; does not enable it).
  --with-wechat         Install the optional WeChat message package (source mode only; does not enable it).
  --with-broker-futu    Install the optional Futu broker package (source mode only; does not enable account access).
  --with-broker-longbridge Install the pinned Longbridge SDK and broker package (source mode only).
  --force               Recreate an inactive target release directory if it exists.
  -h, --help            Show this help.
EOF
}

die() {
  printf 'install.sh: %s\n' "$*" >&2
  exit 1
}

missing_git_message() {
  case "$OS_NAME" in
    Darwin)
      printf 'git is required. On macOS run: xcode-select --install, or install Homebrew git with: brew install git'
      ;;
    Linux)
      printf 'git is required. Install it with your package manager, for example: sudo apt-get install git'
      ;;
    *)
      printf 'git is required'
      ;;
  esac
}

missing_python_message() {
  case "$OS_NAME" in
    Darwin)
      printf 'python executable not found: %s. On macOS install Python 3.12 with: brew install python@3.12' "$PYTHON_BIN"
      ;;
    Linux)
      printf 'python executable not found: %s. Install Python 3.12 and venv support, for example: sudo apt-get install python3.12 python3.12-venv' "$PYTHON_BIN"
      ;;
    *)
      printf 'python executable not found: %s' "$PYTHON_BIN"
      ;;
  esac
}

missing_curl_message() {
  case "$OS_NAME" in
    Darwin)
      printf 'curl is required to resolve the latest release. On macOS install it with system tools or Homebrew, or pass --version vX.Y.Z.'
      ;;
    Linux)
      printf 'curl is required to resolve the latest release. Install it with your package manager, or pass --version vX.Y.Z.'
      ;;
    *)
      printf 'curl is required to resolve the latest release, or pass --version vX.Y.Z.'
      ;;
  esac
}

missing_uv_message() {
  case "$OS_NAME" in
    Darwin)
      printf 'uv is required for default installation and was not found. Install uv with: brew install uv (or see https://docs.astral.sh/uv/getting-started/installation/), or pass --uv PATH.'
      ;;
    Linux)
      printf 'uv is required for default installation and was not found. Install uv (see https://docs.astral.sh/uv/getting-started/installation/) or pass --uv PATH.'
      ;;
    *)
      printf 'uv is required for default installation and was not found. Install uv or pass --uv PATH.'
      ;;
  esac
}

check_python_runtime() {
  runtime_version=""
  if runtime_version="$("$PYTHON_BIN" -c 'import sys; print(".".join(str(part) for part in sys.version_info[:3])); raise SystemExit(0 if sys.version_info >= (3, 12) else 42)' 2>&1)"; then
    :
  else
    status=$?
    if [ "$status" -eq 42 ]; then
      die "Python >= 3.12 is required; executable=$PYTHON_BIN; observed=${runtime_version:-unknown}. Install Python 3.12 or pass --python PATH."
    fi
    die "Python >= 3.12 runtime check failed; executable=$PYTHON_BIN; observed=${runtime_version:-unusable}. Install Python 3.12 or pass --python PATH."
  fi

  "$PYTHON_BIN" -c 'import importlib.util; raise SystemExit(0 if importlib.util.find_spec("venv") is not None else 43)' \
    || die "Python venv module is required; executable=$PYTHON_BIN; observed=$runtime_version. Install the Python 3.12 venv package."
}

run_bot_smoke() {
  release_dir="$1"
  if [ -e "$release_dir/om.runtime.json" ] || [ -e "$release_dir/runtime" ]; then
    PYTHON_BIN="$release_dir/runtime/python/bin/python3"
    [ -x "$PYTHON_BIN" ] || die "declared bundled Python is missing: $PYTHON_BIN"
    (cd "$release_dir" && PYTHONDONTWRITEBYTECODE=1 "$PYTHON_BIN" -c 'import sys; from pathlib import Path; from src.application.runtime_bundle import load_manifest, current_platform, validate_runtime; load_manifest(Path.cwd(), expected_tag=sys.argv[1], expected_platform=current_platform(), verify_files=True); validate_runtime(Path.cwd())' "$TAG")
  else
    [ -x "$release_dir/.venv/bin/python" ] || die "release virtualenv Python is missing: $release_dir/.venv/bin/python"
    (cd "$release_dir" && PYTHONDONTWRITEBYTECODE=1 "$release_dir/.venv/bin/python" -c 'import src.application.bot.host_store; import src.application.bot.runtime')
    if [ "$SOURCE_INSTALL" -eq 1 ]; then
      validate_feishu="$WITH_FEISHU"
      validate_wechat="$WITH_WECHAT"
      if [ "$WITH_DEV" -eq 1 ]; then
        if [ -f "$release_dir/plugins/feishu-channel/pyproject.toml" ]; then validate_feishu=1; fi
        if [ -f "$release_dir/plugins/wechat-channel/pyproject.toml" ]; then validate_wechat=1; fi
      fi
      if [ "$validate_feishu" -eq 1 ] || [ "$validate_wechat" -eq 1 ]; then
        (cd "$release_dir" && PYTHONDONTWRITEBYTECODE=1 "$release_dir/.venv/bin/python" -c 'import subprocess,sys; from pathlib import Path; from src.application.service_upgrade import _validate_message_runtime; _validate_message_runtime(target_dir=Path.cwd(), include_feishu=sys.argv[1]=="1", include_wechat=sys.argv[2]=="1", run_cmd=subprocess.run, operations=[])' "$validate_feishu" "$validate_wechat")
      fi
    fi
  fi
}

quote() {
  printf "'"
  printf '%s' "$1" | sed "s/'/'\\\\''/g"
  printf "'"
}

normalize_dir_path() {
  raw="$1"
  parent="$(dirname "$raw")"
  mkdir -p "$parent"
  printf '%s/%s' "$(cd "$parent" && pwd)" "$(basename "$raw")"
}

github_repo_slug_from_url() {
  raw="$1"
  case "$raw" in
    https://github.com/*)
      slug="${raw#https://github.com/}"
      ;;
    http://github.com/*)
      slug="${raw#http://github.com/}"
      ;;
    git@github.com:*)
      slug="${raw#git@github.com:}"
      ;;
    ssh://git@github.com/*)
      slug="${raw#ssh://git@github.com/}"
      ;;
    *)
      return 1
      ;;
  esac
  slug="${slug%%\?*}"
  slug="${slug%%#*}"
  slug="${slug%/}"
  owner="${slug%%/*}"
  rest="${slug#*/}"
  repo="${rest%%/*}"
  repo="${repo%.git}"
  if [ "$owner" = "$slug" ] || [ -z "$owner" ] || [ -z "$repo" ]; then
    return 1
  fi
  case "${owner}/${repo}" in
    *[!A-Za-z0-9._/-]*|*//*|/*|*/)
      return 1
      ;;
  esac
  printf '%s/%s\n' "$owner" "$repo"
}

latest_release_api_url() {
  slug="$(github_repo_slug_from_url "$REPO_URL")" || return 1
  printf 'https://api.github.com/repos/%s/releases/latest\n' "$slug"
}

normalize_tag() {
  raw="$1"
  case "$raw" in
    v*) printf '%s\n' "$raw" ;;
    *) printf 'v%s\n' "$raw" ;;
  esac
}

validate_tag() {
  tag="$1"
  case "$tag" in
    *[!A-Za-z0-9._-]*|.*|*..*)
      die "unsupported version tag: $tag"
      ;;
  esac
}

validate_sha256_hex() {
  value="$1"
  label="$2"
  case "$value" in
    *[!0-9a-f]*)
      die "invalid ${label} SHA256 digest: expected 64 lowercase hex characters"
      ;;
  esac
  [ "${#value}" -eq 64 ] || die "invalid ${label} SHA256 digest: expected 64 lowercase hex characters"
}

compute_sha256() {
  if [ "$CHECKSUM_TOOL" = sha256sum ]; then
    sha256sum "$1" | awk '{print $1}'
  else
    shasum -a 256 "$1" | awk '{print $1}'
  fi
}

resolve_latest_release_tag() {
  api_url="$(latest_release_api_url)" || die "cannot resolve latest GitHub release from repo URL: $REPO_URL; pass --version vX.Y.Z"
  command -v curl >/dev/null 2>&1 || die "$(missing_curl_message)"
  latest_json="$(curl --proto '=https' --tlsv1.2 -fsSL "$api_url")" || die "failed to resolve latest GitHub release from $api_url; pass --version vX.Y.Z"
  latest_tag="$(printf '%s\n' "$latest_json" | sed -n 's/.*"tag_name"[[:space:]]*:[[:space:]]*"\([^"]*\)".*/\1/p' | head -n 1)"
  [ -n "$latest_tag" ] || die "latest GitHub release response did not include tag_name; pass --version vX.Y.Z"
  normalize_tag "$latest_tag"
}

install_optional_requirements() {
  release_dir="$1"
  legacy_position_advice=0
  if [ "$WITH_POSITION_ADVICE" -eq 1 ] && [ -f "$release_dir/plugins/position-advice/pyproject.toml" ]; then
    legacy_position_advice=1
  fi
  if [ "$WITH_SERVER" -ne 1 ] && [ "$WITH_DEV" -ne 1 ] && [ "$legacy_position_advice" -ne 1 ] && [ "$WITH_FEISHU" -ne 1 ] && [ "$WITH_WECHAT" -ne 1 ] && [ "$WITH_BROKER_FUTU" -ne 1 ] && [ "$WITH_BROKER_LONGBRIDGE" -ne 1 ]; then
    return 0
  fi
  pip_bin="${release_dir}/.venv/bin/pip"
  [ -x "$pip_bin" ] || die "cannot install optional requirements; pip is missing: $pip_bin"
  (cd "$release_dir"
  if [ "$WITH_BROKER_LONGBRIDGE" -eq 1 ]; then
    "$pip_bin" install -r "$release_dir/requirements/longbridge.txt"
  fi
  if [ "$WITH_SERVER" -eq 1 ]; then
    "$pip_bin" install -r "$release_dir/requirements/server.txt" -c "$release_dir/constraints/server.txt"
  fi
  if [ "$WITH_DEV" -eq 1 ]; then
    "$pip_bin" install -r "$release_dir/requirements/dev.txt" -c "$release_dir/constraints/dev.txt"
  else
    if [ "$legacy_position_advice" -eq 1 ]; then
      "$pip_bin" install ./plugins/position-advice
    fi
    if [ "$WITH_FEISHU" -eq 1 ]; then
      "$pip_bin" install ./plugins/feishu-channel
    fi
    if [ "$WITH_WECHAT" -eq 1 ]; then
      "$pip_bin" install ./plugins/wechat-channel
    fi
    if [ "$WITH_BROKER_FUTU" -eq 1 ]; then
      "$pip_bin" install ./plugins/broker-futu
    fi
    if [ "$WITH_BROKER_LONGBRIDGE" -eq 1 ]; then
      "$pip_bin" install ./plugins/broker-longbridge
    fi
  fi
  )
}

check_default_market_asset_dir_support() {
  release_dir="$1"
  [ "$OFFLINE_INSTALL" -eq 0 ] || return 0
  [ -n "$ASSET_DIR" ] && [ -f "$ASSET_DIR/om-plugins.json" ] || return 0
  [ -f "$release_dir/src/application/plugin_runtime.py" ] || return 0
  if [ -f "$release_dir/om.runtime.json" ]; then
    market_python="$release_dir/runtime/python/bin/python3"
  else
    market_python="$release_dir/.venv/bin/python"
  fi
  (cd "$release_dir" && PYTHONDONTWRITEBYTECODE=1 "$market_python" -c '
import importlib.metadata as m
import inspect
import sys
from src.application import plugin_runtime as pr
if "market-opend" not in pr.PLUGINS:
    sys.exit(0)
if hasattr(pr, "plugin_installed"):
    already_installed = pr.plugin_installed("market-opend")
else:
    try:
        m.distribution(pr.PLUGINS["market-opend"]["distribution"])
        already_installed = True
    except m.PackageNotFoundError:
        already_installed = False
if already_installed:
    sys.exit(0)
from src.application.plugin_distribution import install_plugin
sig = inspect.signature(install_plugin)
accepts_asset_dir = (
    "asset_dir" in sig.parameters
    or any(p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values())
)
if not accepts_asset_dir:
    raise SystemExit(
        f"install.sh: release {sys.argv[1]} does not support local plugin assets (--asset-dir with om-plugins.json); "
        "remove om-plugins.json from --asset-dir to let the release download market-opend online, "
        "or provide a full --offline asset bundle"
    )
' "$TAG")
}

install_default_market() {
  release_dir="$1"
  # Historical releases have no provider packages; their builtin contract stays intact.
  [ -f "$release_dir/src/application/plugin_runtime.py" ] || return 0
  if [ -f "$release_dir/om.runtime.json" ]; then
    market_python="$release_dir/runtime/python/bin/python3"
  else
    market_python="$release_dir/.venv/bin/python"
  fi
  market_asset_dir=""
  if [ -n "$ASSET_DIR" ] && [ -f "$ASSET_DIR/om-plugins.json" ]; then
    market_asset_dir="$ASSET_DIR"
  fi
  (cd "$release_dir" && PYTHONDONTWRITEBYTECODE=1 "$market_python" -c '
import importlib.metadata as m
import inspect
from pathlib import Path
import sys
from src.application import plugin_runtime as pr
if "market-opend" not in pr.PLUGINS:
    sys.exit(0)
from src.application.plugin_distribution import install_plugin
offline_mode = sys.argv[4] == "1"
asset_dir = Path(sys.argv[3]) if sys.argv[3] else None
if hasattr(pr, "plugin_installed"):
    already_installed = pr.plugin_installed("market-opend")
else:
    try:
        m.distribution(pr.PLUGINS["market-opend"]["distribution"])
        already_installed = True
    except m.PackageNotFoundError:
        already_installed = False
if not already_installed:
    if offline_mode:
        raise SystemExit("install.sh: offline installation requires market-opend to be staged before publication")
    install_kwargs = {
        "repo_root": Path.cwd(),
        "confirm": True,
        "python_executable": Path(sys.executable),
    }
    if asset_dir is not None:
        sig = inspect.signature(install_plugin)
        accepts_asset_dir = (
            "asset_dir" in sig.parameters
            or any(p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values())
        )
        if not accepts_asset_dir:
            raise SystemExit(
                f"install.sh: release {sys.argv[5]} does not support local plugin assets (--asset-dir with om-plugins.json); "
                "remove om-plugins.json from --asset-dir to let the release download market-opend online, "
                "or provide a full --offline asset bundle"
            )
        install_kwargs["asset_dir"] = asset_dir
    install_plugin("market-opend", **install_kwargs)
pr.require_plugin("market-opend")
pr.validate_plugin_import("market-opend")
for selected, plugin in ((sys.argv[1], "broker-futu"), (sys.argv[2], "broker-longbridge")):
    if selected == "1":
        pr.validate_plugin_import(plugin)
' "$WITH_BROKER_FUTU" "$WITH_BROKER_LONGBRIDGE" "$market_asset_dir" "$OFFLINE_INSTALL" "$TAG")
}


guard_managed_instance() {
  [ -L "$CURRENT_LINK" ] || return 0
  "$PYTHON_BIN" - "$PREFIX" "$CURRENT_LINK" "$OS_NAME" <<'PYGUARD'
import json, os, sys
from pathlib import Path
prefix, current = Path(sys.argv[1]).resolve(), Path(sys.argv[2]).resolve()
home = Path.home()
roots = [prefix / 'shared', prefix / 'runtime', current]
if sys.argv[3] == 'Darwin':
    roots.append(home / 'Library/Application Support/options-monitor')
else:
    roots.append(Path('/var/lib/options-monitor'))
if os.environ.get('OM_RUNTIME_ROOT'):
    roots.append(Path(os.environ['OM_RUNTIME_ROOT']))
record = home / '.config/options-monitor/runtime-root'
if record.exists():
    value = record.read_text().strip()
    if not value or not Path(value).is_absolute():
        raise SystemExit('install.sh: cannot bind runtime-root record; preserve current and inspect the record')
    roots.append(Path(value))
for root in roots:
    profile = root / 'service.profile.json'
    if not profile.exists():
        continue
    try:
        data = json.loads(profile.read_text())
        owner = Path(data['repo_root']).resolve()
    except (OSError, ValueError, KeyError, TypeError):
        raise SystemExit(f'install.sh: cannot bind service profile: {profile}; preserving current')
    if owner == current or owner.is_relative_to(prefix / 'releases') or owner == prefix / 'current':
        raise SystemExit(f'install.sh: managed instance detected: {profile}; use om update apply')
PYGUARD
}

guard_cross_boundary_upgrade() {
  staged_target="$1"
  [ -L "$CURRENT_LINK" ] || return 0
  "$PYTHON_BIN" - "$CURRENT_LINK" "$staged_target" "${TAG#v}" <<'PYCROSS'
import ast, hashlib, shlex, sys
from pathlib import Path

current_link = Path(sys.argv[1])
current_dir = current_link.resolve()
target_dir = Path(sys.argv[2]).resolve()
target_version = sys.argv[3]

def _parse_catalog(runtime_path: Path):
    tree = ast.parse(runtime_path.read_text(encoding="utf-8"))
    assigns = {}
    for node in tree.body:
        if isinstance(node, ast.Assign):
            for t in node.targets:
                if isinstance(t, ast.Name) and t.id in {"PLUGIN_CATALOG", "PLUGINS"}:
                    assigns[t.id] = node.value
    if "PLUGIN_CATALOG" in assigns:
        raw = ast.literal_eval(assigns["PLUGIN_CATALOG"])
        if isinstance(raw, dict) and isinstance(raw.get("plugins"), dict):
            return raw.get("schema_version"), raw["plugins"]
    if "PLUGINS" in assigns:
        raw = ast.literal_eval(assigns["PLUGINS"])
        if isinstance(raw, dict):
            return 1, raw
    return None, None

target_runtime = target_dir / "src/application/plugin_runtime.py"
if not target_runtime.is_file():
    raise SystemExit(0)
try:
    t_ver, t_cat = _parse_catalog(target_runtime)
except Exception:
    raise SystemExit(0)
if t_ver != 2 or not isinstance(t_cat, dict) or (t_cat.get("position-advice") or {}).get("delivery") != "builtin":
    raise SystemExit(0)

# Guard legacy group-query-bot plugin residue on the active release before switch.
identity = hashlib.sha256(str(current_dir).encode()).hexdigest()[:24]
for legacy_gq in (
    current_dir.parent / ".om-plugins" / identity / "group-query-bot",
    current_dir / ".om-source-plugins" / "group-query-bot",
):
    if legacy_gq.exists() or legacy_gq.is_symlink():
        raise SystemExit(
            f"install.sh: group_query_manual_review_required: legacy group-query-bot plugin detected under {legacy_gq}; "
            "preserving current release"
        )

cur_runtime = current_dir / "src/application/plugin_runtime.py"
is_pre_builtin = False
if (current_dir / "plugins/position-advice/pyproject.toml").is_file():
    is_pre_builtin = True
elif cur_runtime.is_file():
    try:
        c_ver, c_cat = _parse_catalog(cur_runtime)
    except Exception:
        raise SystemExit(
            f"install.sh: cannot determine plugin catalog of existing release {current_dir}; "
            "preserving current release; use om update apply for cross-boundary migration"
        )
    if not isinstance(c_cat, dict):
        is_pre_builtin = True
    else:
        pa = c_cat.get("position-advice")
        if isinstance(pa, dict) and pa.get("delivery") != "builtin":
            is_pre_builtin = True
elif (current_dir / "domain/domain/close_advice.py").is_file():
    is_pre_builtin = True

if is_pre_builtin:
    raise SystemExit(
        "install.sh: cross-boundary upgrade from pre-builtin position-advice release cannot switch current directly; "
        f"preserving {current_link} -> {current_dir} and existing wrappers/configs. "
        "Because existing `om` still points to the old release and `./om` resolves `src` from cwd, "
        "first `cd` into the verified NEW release directory, then run `./om update apply` with absolute paths "
        "(requires source/Git upgrade cache prerequisites): "
        f"cd <abs-new-release-dir> && ./om update apply --repo-root {shlex.quote(str(current_link))} --runtime-root <abs-runtime-root> "
        f"--target-version {target_version} (preview first without switching current or business configs, then --confirm). "
        "For pure uv personal installs without Git upgrade cache, install into a separate --prefix <abs-new-prefix> "
        "WITH --no-install-cli (so $HOME/.local/bin/om is not replaced), then run "
        "`cd <abs-new-prefix>/current && OM_RUNTIME_ROOT=<abs-isolated-runtime-root> ./om` "
        "(never invoke from the old directory or share the old runtime root until close_advice.enabled is reviewed)."
    )
PYCROSS
}

write_cli_wrapper() {
  name="$1"
  target="$2"
  wrapper_path="${BIN_DIR}/${name}"
  tmp_wrapper="${wrapper_path}.tmp.$$"

  if [ ! -x "$target" ]; then
    die "cannot install CLI wrapper; target is not executable: $target"
  fi

  mkdir -p "$BIN_DIR"
  check_cli_wrapper_path "$name"

  cat > "$tmp_wrapper" <<EOF
#!/usr/bin/env bash
# options-monitor managed wrapper
# target-prefix: $PREFIX
exec $(quote "$target") "\$@"
EOF
  chmod +x "$tmp_wrapper"
  mv "$tmp_wrapper" "$wrapper_path"
  printf '[install] cli wrapper: %s -> %s\n' "$wrapper_path" "$target"
}

stage_cli_wrapper() {
  name="$1"
  target="$2"
  validation_target="$3"
  staged_path="$4"

  [ -x "$validation_target" ] \
    || die "cannot install CLI wrapper; target is not executable: $validation_target"
  check_cli_wrapper_path "$name"
  cat > "$staged_path" <<EOF
#!/usr/bin/env bash
# options-monitor managed wrapper
# target-prefix: $PREFIX
exec $(quote "$target") "\$@"
EOF
  chmod +x "$staged_path"
}

backup_cli_wrapper() {
  wrapper_path="$1"
  backup_path="$2"
  if [ -e "$wrapper_path" ] || [ -L "$wrapper_path" ]; then
    cp -pP "$wrapper_path" "$backup_path" \
      || die "failed to back up CLI wrapper: $wrapper_path"
    return 0
  fi
  return 1
}

restore_cli_wrapper() {
  wrapper_path="$1"
  backup_path="$2"
  existed="$3"
  if [ "$existed" -eq 1 ]; then
    mv -f "$backup_path" "$wrapper_path"
  else
    rm -f "$wrapper_path"
  fi
}

cleanup_install_transaction() {
  local cleanup_status=$?
  local cleanup_failed=0 cleanup_state=indeterminate cleanup_current
  local cleanup_name cleanup_wrapper cleanup_backup cleanup_existed cleanup_armed
  trap - EXIT INT TERM

  if [ -L "$CURRENT_LINK" ]; then
    if cleanup_current="$(readlink "$CURRENT_LINK")"; then
      if [ "$cleanup_current" = "$TARGET_DIR" ]; then
        cleanup_state=committed
      elif [ "$initial_current_existed" -eq 1 ] && [ "$cleanup_current" = "$initial_current_target" ]; then
        cleanup_state=uncommitted
      fi
    fi
  elif [ "$initial_current_existed" -eq 0 ] && [ ! -e "$CURRENT_LINK" ]; then
    cleanup_state=uncommitted
  fi
  if [ "$cleanup_state" = indeterminate ]; then
    printf 'install.sh: cannot determine current commit state; preserving CLI backups: %s\n' "$CURRENT_LINK" >&2
    cleanup_failed=1
  fi

  if [ "$INSTALL_CLI" -eq 1 ]; then
    for cleanup_name in om om-agent; do
      cleanup_wrapper="${BIN_DIR}/${cleanup_name}"
      if [ "$cleanup_name" = om ]; then
        cleanup_backup="$backup_om_wrapper"
        cleanup_existed="$om_wrapper_existed"
        cleanup_armed="$om_rollback_armed"
      else
        cleanup_backup="$backup_agent_wrapper"
        cleanup_existed="$agent_wrapper_existed"
        cleanup_armed="$agent_rollback_armed"
      fi
      if [ "$cleanup_state" = indeterminate ]; then
        if [ -e "$cleanup_backup" ] || [ -L "$cleanup_backup" ]; then
          printf 'install.sh: retained CLI backup: %s -> %s\n' "$cleanup_backup" "$cleanup_wrapper" >&2
        fi
      elif [ "$cleanup_state" = uncommitted ] && [ "$cleanup_armed" -eq 1 ]; then
        if restore_cli_wrapper "$cleanup_wrapper" "$cleanup_backup" "$cleanup_existed"; then
          if [ "$cleanup_name" = om ]; then om_rollback_armed=0; else agent_rollback_armed=0; fi
        else
          printf 'install.sh: failed to restore CLI wrapper: %s; backup retained if present: %s\n' "$cleanup_wrapper" "$cleanup_backup" >&2
          cleanup_failed=1
        fi
      elif ! rm -f "$cleanup_backup"; then
        printf 'install.sh: failed to remove CLI backup: %s\n' "$cleanup_backup" >&2
        cleanup_failed=1
      fi
    done
    if ! rm -f "$staged_om_wrapper"; then
      printf 'install.sh: failed to remove staged CLI wrapper: %s\n' "$staged_om_wrapper" >&2
      cleanup_failed=1
    fi
  fi
  if ! rm -rf "$tmp_dir"; then
    printf 'install.sh: failed to remove staged release: %s\n' "$tmp_dir" >&2
    cleanup_failed=1
  fi
  if ! rm -f "${CURRENT_LINK}.tmp.$$"; then
    printf 'install.sh: failed to remove staged current link: %s\n' "${CURRENT_LINK}.tmp.$$" >&2
    cleanup_failed=1
  fi
  if [ "$cleanup_status" -eq 0 ] && [ "$cleanup_failed" -ne 0 ]; then cleanup_status=1; fi
  exit "$cleanup_status"
}

replace_current_link() {
  staged_link="${CURRENT_LINK}.tmp.$$"
  rm -f "$staged_link"
  ln -s "$TARGET_DIR" "$staged_link"
  "$PYTHON_BIN" -c 'import os, sys; os.replace(sys.argv[1], sys.argv[2])' "$staged_link" "$CURRENT_LINK"
}

check_cli_wrapper_path() {
  name="$1"
  wrapper_path="${BIN_DIR}/${name}"
  if [ -e "$wrapper_path" ] || [ -L "$wrapper_path" ]; then
    if [ -d "$wrapper_path" ]; then
      die "cannot install CLI wrapper; path is a directory: $wrapper_path"
    fi
    if [ "$FORCE_CLI_WRAPPER" -ne 1 ] && ! grep -F "options-monitor managed wrapper" "$wrapper_path" >/dev/null 2>&1; then
      die "refusing to overwrite existing non-options-monitor command: $wrapper_path (pass --force-cli-wrapper)"
    fi
  fi
}

is_managed_om_agent_for_prefix() {
  wrapper_path="${BIN_DIR}/om-agent"
  if [ -d "$wrapper_path" ] || { [ ! -e "$wrapper_path" ] && [ ! -L "$wrapper_path" ]; }; then
    return 1
  fi
  grep -Fx "# options-monitor managed wrapper" "$wrapper_path" >/dev/null 2>&1 || return 1
  if grep -Fx "# target-prefix: ${PREFIX}" "$wrapper_path" >/dev/null 2>&1; then
    return 0
  fi
  expected_exec="exec $(quote "${CURRENT_LINK}/om-agent") \"\$@\""
  grep -Fx "$expected_exec" "$wrapper_path" >/dev/null 2>&1
}

preflight_cli_wrappers() {
  mkdir -p "$BIN_DIR"
  check_cli_wrapper_path "om"
}

bin_dir_in_path() {
  case ":${PATH:-}:" in
    *":${BIN_DIR}:"*) return 0 ;;
    *) return 1 ;;
  esac
}

print_next_steps() {
  printf '\nOM %s 已安装，程序检查通过。\n' "$TAG"
  printf '下一步：运行 OM（首次配置或继续使用）。\n  '
  if [ "$INSTALL_CLI" -eq 1 ]; then
    printf '%s\n' "$(quote "${BIN_DIR}/om")"
    printf '任务帮助：om help；机器自描述：om --schema（详见 SKILL.md）；内置 Bot：om bot --help。\n'
  else
    printf 'cd %s && export OM_RUNTIME_ROOT=%s && ./om\n' "$(quote "${CURRENT_LINK}")" "$(quote "${PREFIX}/runtime")"
    printf '任务帮助（切到上述新版目录并设置独立运行根后）：./om help；机器自描述：./om --schema（详见 SKILL.md）；内置 Bot：./om bot --help。\n'
  fi
}

uv_platform() {
  case "${OS_NAME}-$(uname -m)" in
    Darwin-arm64|Darwin-aarch64) printf 'macos-arm64' ;;
    Darwin-x86_64) printf 'macos-x86_64' ;;
    Linux-x86_64) printf 'linux-x86_64' ;;
    *) die "unsupported runtime platform: ${OS_NAME}-$(uname -m); no source fallback (use --source explicitly)" ;;
  esac
}

run_uv() {
  env -u VIRTUAL_ENV -u PYTHONPATH -u PYTHONHOME \
      -u UV_PYTHON -u UV_SYSTEM_PYTHON -u UV_PROJECT_ENVIRONMENT \
      -u UV_VENV_SEED -u UV_VENV_RELOCATABLE -u UV_NO_SYNC -u UV_NO_PROJECT \
      -u UV_OFFLINE -u UV_NO_INDEX -u UV_FIND_LINKS -u UV_REQUIRE_HASHES \
      -u PIP_REQUIRE_HASHES -u PIP_TARGET -u PIP_PREFIX -u PIP_USER \
      UV_NO_MODIFY_PATH=1 "$UV_BIN" --no-config "$@"
}

preflight_uv_tools() {
  [ "$WITH_DEV" -eq 0 ] || die "--with-dev requires explicit --source mode"
  [ "$WITH_FEISHU" -eq 0 ] || die "--with-feishu requires explicit --source mode"
  [ "$WITH_WECHAT" -eq 0 ] || die "--with-wechat requires explicit --source mode"
  [ "$WITH_BROKER_FUTU" -eq 0 ] || die "--with-broker-futu requires explicit --source mode"
  [ "$WITH_BROKER_LONGBRIDGE" -eq 0 ] || die "--with-broker-longbridge requires explicit --source mode"
  if [ -n "$EXPECTED_ARCHIVE_SHA256" ] && [ -z "$ASSET_DIR" ]; then
    die "--sha256 requires --asset-dir"
  fi
  if [ -n "$EXPECTED_ARCHIVE_SHA256" ]; then
    validate_sha256_hex "$EXPECTED_ARCHIVE_SHA256" "--sha256"
  fi
  if [ "$OFFLINE_INSTALL" -eq 1 ] && [ -z "$ASSET_DIR" ]; then
    die "--offline requires --asset-dir"
  fi
  slug="$(github_repo_slug_from_url "$REPO_URL")" \
    || die "default installation requires the official GitHub repository URL; use --source for custom repositories"
  [ "$slug" = liuxie066/options-monitor ] \
    || die "unsupported release repository: $slug; use --source for custom repositories"
  UV_PLATFORM="$(uv_platform)"
  missing=""
  for tool in tar awk sed; do
    command -v "$tool" >/dev/null 2>&1 || missing="$missing $tool"
  done
  if [ "$OFFLINE_INSTALL" -eq 0 ] && { [ -z "$ASSET_DIR" ] || [ -z "$VERSION" ] || [ "$VERSION" = latest ]; }; then
    command -v curl >/dev/null 2>&1 || missing="$missing curl"
  fi
  if command -v sha256sum >/dev/null 2>&1; then
    CHECKSUM_TOOL=sha256sum
  elif command -v shasum >/dev/null 2>&1; then
    CHECKSUM_TOOL=shasum
  else
    missing="$missing sha256sum-or-shasum"
  fi
  [ -z "$missing" ] || die "missing installation tools:$missing"
  if [ -n "$ASSET_DIR" ]; then
    if [ -z "$VERSION" ] || [ "$VERSION" = latest ]; then
      die "--asset-dir requires an explicit --version vX.Y.Z"
    fi
    [ -d "$ASSET_DIR" ] || die "asset directory not found: $ASSET_DIR"
    ASSET_DIR="$(cd "$ASSET_DIR" && pwd -P)"
  fi
}

preflight_uv_asset_dir() {
  [ -n "$ASSET_DIR" ] || return 0
  archive_name="options-monitor-${TAG}.tar.gz"
  archive_file="${ASSET_DIR}/${archive_name}"
  [ -f "$archive_file" ] && [ ! -L "$archive_file" ] \
    || die "local release archive missing or invalid: $archive_file"
  sidecar_file="${archive_file}.sha256"
  sidecar_sha=""
  if [ -e "$sidecar_file" ] || [ -L "$sidecar_file" ]; then
    [ -f "$sidecar_file" ] && [ ! -L "$sidecar_file" ] \
      || die "local release checksum sidecar is not a regular file: $sidecar_file"
    sidecar_sha="$(awk -v name="$archive_name" 'NF == 2 && ($2 == name || $2 == "*" name) && length($1) == 64 && $1 !~ /[^0-9a-f]/ { print $1 }' "$sidecar_file")"
    [ "${#sidecar_sha}" -eq 64 ] || die "invalid local release checksum sidecar: $sidecar_file"
  fi
  if [ -n "$EXPECTED_ARCHIVE_SHA256" ] && [ -n "$sidecar_sha" ] && [ "$EXPECTED_ARCHIVE_SHA256" != "$sidecar_sha" ]; then
    die "--sha256 disagrees with checksum sidecar: $sidecar_file"
  fi
  RESOLVED_ARCHIVE_SHA256="${EXPECTED_ARCHIVE_SHA256:-$sidecar_sha}"
  if [ "$OFFLINE_INSTALL" -eq 1 ] && [ -z "$RESOLVED_ARCHIVE_SHA256" ]; then
    die "--offline requires a verified archive SHA-256 via --sha256 or ${archive_name}.sha256"
  fi
}

resolve_executable_path() {
  raw="$1"
  resolved=""
  case "$raw" in
    */*)
      parent="$(dirname "$raw")"
      [ -d "$parent" ] || return 1
      resolved="$(cd "$parent" 2>/dev/null && pwd -P)/$(basename "$raw")"
      ;;
    *)
      found="$(command -v "$raw" 2>/dev/null || true)"
      case "$found" in
        */*)
          parent="$(dirname "$found")"
          [ -d "$parent" ] || return 1
          resolved="$(cd "$parent" 2>/dev/null && pwd -P)/$(basename "$found")"
          ;;
        *)
          return 1
          ;;
      esac
      ;;
  esac
  [ -x "$resolved" ] && [ ! -d "$resolved" ] || return 1
  printf '%s\n' "$resolved"
}

ensure_uv() {
  if [ "$UV_EXPLICIT" -eq 1 ]; then
    if resolved_uv="$(resolve_executable_path "$UV_BIN")"; then
      UV_BIN="$resolved_uv"
      return 0
    fi
    die "explicit uv executable not found or not executable: $UV_BIN"
  fi

  if resolved_uv="$(resolve_executable_path uv)"; then
    UV_BIN="$resolved_uv"
    return 0
  fi
  for candidate in "${PREFIX}/tools/uv/uv" "${HOME}/.local/bin/uv" "${HOME}/.cargo/bin/uv"; do
    if resolved_uv="$(resolve_executable_path "$candidate")"; then
      UV_BIN="$resolved_uv"
      return 0
    fi
  done

  if [ "$NO_BOOTSTRAP_UV" -eq 1 ] || [ "$OFFLINE_INSTALL" -eq 1 ] || [ -n "$ASSET_DIR" ]; then
    die "$(missing_uv_message)"
  fi

  command -v curl >/dev/null 2>&1 || die "curl is required to bootstrap uv. $(missing_uv_message)"
  case "$UV_PLATFORM" in
    macos-arm64)
      uv_triple="aarch64-apple-darwin"
      uv_expected_sha="$UV_SHA256_DARWIN_ARM64"
      ;;
    macos-x86_64)
      uv_triple="x86_64-apple-darwin"
      uv_expected_sha="$UV_SHA256_DARWIN_X86_64"
      ;;
    linux-x86_64)
      uv_triple="x86_64-unknown-linux-gnu"
      uv_expected_sha="$UV_SHA256_LINUX_X86_64"
      ;;
    *)
      die "unsupported uv bootstrap platform: $UV_PLATFORM"
      ;;
  esac

  uv_archive="$tmp_dir/.uv.tar.gz"
  uv_unpack="$tmp_dir/.uv-unpack"
  uv_url="https://github.com/astral-sh/uv/releases/download/${UV_VERSION}/uv-${uv_triple}.tar.gz"
  printf '[install] bootstrapping pinned uv %s (%s)\n' "$UV_VERSION" "$uv_triple"
  curl --proto '=https' --tlsv1.2 -fsSL --retry 2 "$uv_url" -o "$uv_archive" \
    || die "failed to download pinned uv ${UV_VERSION} from ${uv_url}. $(missing_uv_message)"
  uv_actual_sha="$(compute_sha256 "$uv_archive")"
  [ "$uv_actual_sha" = "$uv_expected_sha" ] \
    || die "pinned uv ${UV_VERSION} SHA256 mismatch (expected=${uv_expected_sha}; observed=${uv_actual_sha}). $(missing_uv_message)"
  tar -tzf "$uv_archive" > "$tmp_dir/.uv-paths" || die "invalid uv bootstrap archive"
  awk '
    $0 !~ /^[A-Za-z0-9_.\/+-]+$/ || /^\// { exit 1 }
    { n=split($0,p,"/"); for(i=1;i<=n;i++) if(p[i]==".." || p[i]==".") exit 1; if(seen[$0]++) exit 1 }
  ' "$tmp_dir/.uv-paths" || die "unsafe uv bootstrap archive path"
  tar -tvzf "$uv_archive" > "$tmp_dir/.uv-types" || die "invalid uv bootstrap archive"
  awk 'substr($0,1,1)!="-" && substr($0,1,1)!="d" { exit 1 }' "$tmp_dir/.uv-types" \
    || die "uv bootstrap archive links/special files are forbidden"
  rm -rf "$uv_unpack"
  mkdir -p "$uv_unpack"
  tar -xzf "$uv_archive" -C "$uv_unpack" || die "failed to extract pinned uv bootstrap archive"
  uv_extracted="${uv_unpack}/uv-${uv_triple}/uv"
  [ -f "$uv_extracted" ] && [ ! -L "$uv_extracted" ] \
    || die "pinned uv binary missing in bootstrap archive: uv-${uv_triple}/uv"
  mkdir -p "${PREFIX}/tools/uv"
  uv_staged="${PREFIX}/tools/uv/.uv.tmp.$$"
  cp "$uv_extracted" "$uv_staged"
  chmod 0755 "$uv_staged"
  mv -f "$uv_staged" "${PREFIX}/tools/uv/uv"
  rm -rf "$uv_unpack" "$uv_archive" "$tmp_dir/.uv-paths" "$tmp_dir/.uv-types"
  UV_BIN="${PREFIX}/tools/uv/uv"
}

stage_uv_release() {
  mkdir -p "$tmp_dir"
  archive_name="options-monitor-${TAG}.tar.gz"
  release_json=""

  if [ -z "$ASSET_DIR" ] || [ -z "$RESOLVED_ARCHIVE_SHA256" ]; then
    command -v curl >/dev/null 2>&1 || die "$(missing_curl_message)"
    release_json="$tmp_dir/.release.json"
    release_api_url="https://api.github.com/repos/liuxie066/options-monitor/releases/tags/${TAG}"
    curl --proto '=https' --tlsv1.2 -fsSL --retry 2 "$release_api_url" -o "$release_json" \
      || die "published release metadata unavailable for ${TAG}; no source fallback"
  fi

  ensure_uv

  uv_python_spec="${EXPLICIT_PYTHON:-$PINNED_PYTHON_VERSION}"
  venv_args=(venv --no-project --relocatable --python "$uv_python_spec")
  if [ "$OFFLINE_INSTALL" -eq 1 ]; then
    venv_args+=(--no-python-downloads)
  else
    venv_args+=(--seed)
  fi
  printf '[install] creating Python %s virtualenv with uv\n' "$uv_python_spec"
  run_uv "${venv_args[@]}" "$tmp_dir/.venv"

  PYTHON_BIN="$tmp_dir/.venv/bin/python"
  [ -x "$PYTHON_BIN" ] || die "uv failed to create virtualenv python: $PYTHON_BIN"
  installed_python_version=""
  if [ -z "$EXPLICIT_PYTHON" ]; then
    installed_python_version="$("$PYTHON_BIN" -c 'import sys; print(".".join(str(p) for p in sys.version_info[:3])); raise SystemExit(0 if sys.version_info[:2] == (3, 12) else 42)' 2>&1)" \
      || die "default uv install requires Python 3.12; observed=${installed_python_version:-unusable}"
  else
    installed_python_version="$("$PYTHON_BIN" -c 'import sys; print(".".join(str(p) for p in sys.version_info[:3])); raise SystemExit(0 if sys.version_info >= (3, 12) else 42)' 2>&1)" \
      || die "Python >= 3.12 is required; executable=$PYTHON_BIN; observed=${installed_python_version:-unusable}"
  fi

  expected_sha=""
  expected_size=""
  download_url=""
  if [ -n "$release_json" ]; then
    meta_out="$("$PYTHON_BIN" - "$release_json" "$TAG" "$archive_name" <<'PYMETA'
import json, re, sys
from pathlib import Path

release_path, tag, asset_name = Path(sys.argv[1]), sys.argv[2], sys.argv[3]
try:
    data = json.loads(release_path.read_text(encoding="utf-8"))
except (OSError, ValueError) as exc:
    raise SystemExit(f"install.sh: invalid release metadata JSON: {exc}")
if (
    not isinstance(data, dict)
    or data.get("tag_name") != tag
    or data.get("draft") is not False
    or data.get("prerelease") is not False
):
    raise SystemExit(f"install.sh: release {tag} is not a published stable release")
assets = data.get("assets")
if not isinstance(assets, list):
    raise SystemExit(f"install.sh: release {tag} metadata missing assets list")
matches = [
    item for item in assets
    if isinstance(item, dict) and item.get("name") == asset_name
]
if len(matches) != 1:
    raise SystemExit(f"install.sh: published release asset unavailable: {asset_name}")
asset = matches[0]
expected_url = f"https://github.com/liuxie066/options-monitor/releases/download/{tag}/{asset_name}"
digest = asset.get("digest", "")
size = asset.get("size")
if (
    asset.get("state") != "uploaded"
    or asset.get("browser_download_url") != expected_url
    or type(size) is not int or size <= 0
    or not isinstance(digest, str)
    or not re.fullmatch(r"sha256:[0-9a-f]{64}", digest)
):
    raise SystemExit(f"install.sh: published release asset identity or digest invalid: {asset_name}")
print(f"{digest[7:]}\t{size}\t{expected_url}")
PYMETA
)" || exit 1
    expected_sha="$(printf '%s\n' "$meta_out" | awk -F'\t' '{print $1}')"
    expected_size="$(printf '%s\n' "$meta_out" | awk -F'\t' '{print $2}')"
    download_url="$(printf '%s\n' "$meta_out" | awk -F'\t' '{print $3}')"
  fi

  if [ -z "$ASSET_DIR" ]; then
    archive_path="$tmp_dir/.source.tar.gz"
    printf '[install] downloading %s\n' "$archive_name"
    curl --proto '=https' --tlsv1.2 -fsSL --retry 2 "$download_url" -o "$archive_path" \
      || die "release archive download failed: $archive_name"
  else
    archive_path="${ASSET_DIR}/${archive_name}"
    if [ -n "$RESOLVED_ARCHIVE_SHA256" ] && [ -n "$expected_sha" ] && [ "$RESOLVED_ARCHIVE_SHA256" != "$expected_sha" ]; then
      die "local SHA-256 disagrees with published release metadata for $archive_name"
    fi
    expected_sha="${RESOLVED_ARCHIVE_SHA256:-$expected_sha}"
  fi
  [ -n "$expected_sha" ] || die "cannot verify release archive without SHA-256 digest: $archive_name"

  "$PYTHON_BIN" - "$archive_path" "$tmp_dir" "$expected_sha" "$expected_size" "${TAG#v}" <<'PYEXTRACT'
import hashlib, os, stat, sys, tarfile
from pathlib import Path

archive = Path(sys.argv[1])
dest = Path(sys.argv[2])
expected_sha = sys.argv[3]
expected_size = int(sys.argv[4]) if sys.argv[4] else None
expected_version = sys.argv[5]

if not archive.is_file() or archive.is_symlink():
    raise SystemExit(f"install.sh: release archive missing or invalid: {archive}")
actual_size = archive.stat().st_size
if expected_size is not None and actual_size != expected_size:
    raise SystemExit(f"install.sh: release archive size mismatch (expected={expected_size}; observed={actual_size})")
with archive.open("rb") as stream:
    actual_sha = hashlib.file_digest(stream, "sha256").hexdigest()
if actual_sha != expected_sha:
    raise SystemExit(f"install.sh: release archive SHA256 mismatch (expected={expected_sha}; observed={actual_sha})")

reserved_roots = {
    ".venv",
    ".release.json",
    ".source.tar.gz",
    ".uv.tar.gz",
    ".uv-unpack",
    ".uv-paths",
    ".uv-types",
    ".offline-market-wheel",
    "om.install.json",
    "om.runtime.json",
    "runtime",
}

def _valid_relative(name: str) -> bool:
    if not name or name.startswith("/") or "\\" in name:
        return False
    if any(ord(ch) < 32 for ch in name):
        return False
    parts = name.split("/")
    if any(part in ("", ".", "..") for part in parts):
        return False
    if parts[0] in reserved_roots or parts[0].startswith((".venv", ".om.")):
        return False
    return True

try:
    with tarfile.open(archive, "r:gz") as tar:
        members = tar.getmembers()
        if not members:
            raise SystemExit("install.sh: release archive is empty")
        seen = set()
        safe_members = []
        for member in members:
            raw_name = member.name
            if raw_name in ("", ".", "./") and member.isdir():
                continue
            normalized = raw_name[2:] if raw_name.startswith("./") else raw_name
            normalized = normalized.rstrip("/")
            if not _valid_relative(normalized) or normalized in seen:
                raise SystemExit(f"install.sh: unsafe or duplicate release archive path: {raw_name}")
            if not (member.isfile() or member.isdir()):
                raise SystemExit(f"install.sh: release archive links/special files are forbidden: {raw_name}")
            seen.add(normalized)
            if {"AGENTS.md", "CLAUDE.md", ".agents"}.intersection(normalized.split("/")):
                continue
            safe_members.append(member)
        if not safe_members:
            raise SystemExit("install.sh: release archive contains no extractable files")
        tar.extractall(dest, members=safe_members, filter="data")
except tarfile.TarError as exc:
    raise SystemExit(f"install.sh: invalid release archive: {exc}")

version_file = dest / "VERSION"
if not version_file.is_file():
    raise SystemExit("install.sh: release archive missing VERSION")
observed_version = version_file.read_text(encoding="utf-8").splitlines()[0].strip() if version_file.read_text(encoding="utf-8").splitlines() else ""
if observed_version != expected_version:
    raise SystemExit(f"install.sh: release archive VERSION mismatch; expected={expected_version}; observed={observed_version or 'missing'}")
om_bin = dest / "om"
if not om_bin.is_file() or not os.access(om_bin, os.X_OK):
    raise SystemExit("install.sh: release archive missing executable om entrypoint")
if not (dest / "requirements.txt").is_file():
    raise SystemExit("install.sh: release archive missing requirements.txt")
PYEXTRACT

  rm -f "$tmp_dir/.source.tar.gz" "$tmp_dir/.release.json"

  # Defense-in-depth for historical tags that predate export-ignore rules.
  (cd "$tmp_dir" && find . -path ./.venv -prune -o \
    \( -name AGENTS.md -o -name CLAUDE.md -o -name .agents \) -prune -exec rm -rf {} +)

  pip_args=(pip install --python "$tmp_dir/.venv/bin/python")
  if [ "$OFFLINE_INSTALL" -eq 1 ]; then
    wheelhouse_dir="$ASSET_DIR"
    if [ -d "$ASSET_DIR/wheels" ]; then
      wheelhouse_dir="$ASSET_DIR/wheels"
    fi
    pip_args+=(--offline --no-index --find-links "$wheelhouse_dir")
  elif [ -n "$ASSET_DIR" ] && [ -d "$ASSET_DIR/wheels" ]; then
    pip_args+=(--offline --no-index --find-links "$ASSET_DIR/wheels")
  fi

  printf '[install] installing runtime dependencies with uv\n'
  (cd "$tmp_dir" && run_uv "${pip_args[@]}" -r requirements.txt -c constraints.txt)
  if [ "$WITH_SERVER" -eq 1 ]; then
    (cd "$tmp_dir" && run_uv "${pip_args[@]}" -r requirements/server.txt -c constraints/server.txt)
  fi

  if [ "$OFFLINE_INSTALL" -eq 1 ] && [ -f "$tmp_dir/src/application/plugin_runtime.py" ]; then
    offline_wheel_dir="$tmp_dir/.offline-market-wheel"
    offline_wheel_path="$("$PYTHON_BIN" - "$tmp_dir" "$offline_wheel_dir" <<'PYMARKET'
import base64, hashlib, sys, tomllib
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZipFile

root = Path(sys.argv[1])
out_dir = Path(sys.argv[2])
sys.path.insert(0, str(root))
from src.application.plugin_runtime import PLUGINS

if "market-opend" not in PLUGINS:
    print("")
    raise SystemExit(0)

plugin_root = root / "plugins" / "market-opend"
pyproject_path = plugin_root / "pyproject.toml"
pkg_root = plugin_root / "src" / "om_market_opend"
if not pyproject_path.is_file() or pyproject_path.is_symlink() or not (pkg_root / "__init__.py").is_file():
    raise SystemExit("install.sh: offline installation requires plugins/market-opend in the verified release archive")

project = tomllib.loads(pyproject_path.read_text(encoding="utf-8")).get("project") or {}
dist_name = project.get("name")
version = project.get("version")
requires_python = project.get("requires-python", ">=3.12")
deps = project.get("dependencies", [])
if dist_name != "om-market-opend-plugin" or not isinstance(version, str) or not version or deps:
    raise SystemExit("install.sh: offline market-opend plugin metadata does not match pure-Python contract")

norm_dist = dist_name.replace("-", "_")
dist_info = f"{norm_dist}-{version}.dist-info"
out_dir.mkdir(parents=True, exist_ok=True)
wheel_path = out_dir / f"{norm_dist}-{version}-py3-none-any.whl"
records = []

def _write_member(zf: ZipFile, arcname: str, data: bytes) -> None:
    zf.writestr(arcname, data)
    digest = base64.urlsafe_b64encode(hashlib.sha256(data).digest()).rstrip(b"=").decode("ascii")
    records.append(f"{arcname},sha256={digest},{len(data)}")

with ZipFile(wheel_path, "w", compression=ZIP_DEFLATED) as zf:
    for path in sorted(pkg_root.rglob("*")):
        if path.is_symlink():
            raise SystemExit(f"install.sh: symlink forbidden in offline market-opend source: {path}")
        if path.is_file() and path.suffix == ".py" and "__pycache__" not in path.parts:
            rel = path.relative_to(pkg_root.parent).as_posix()
            _write_member(zf, rel, path.read_bytes())
    metadata = (
        "Metadata-Version: 2.1\n"
        f"Name: {dist_name}\n"
        f"Version: {version}\n"
        f"Requires-Python: {requires_python}\n"
    ).encode("utf-8")
    wheel_meta = (
        "Wheel-Version: 1.0\n"
        "Generator: om-install-offline\n"
        "Root-Is-Purelib: true\n"
        "Tag: py3-none-any\n"
    ).encode("utf-8")
    _write_member(zf, f"{dist_info}/METADATA", metadata)
    _write_member(zf, f"{dist_info}/WHEEL", wheel_meta)
    _write_member(zf, f"{dist_info}/top_level.txt", b"om_market_opend\n")
    records.append(f"{dist_info}/RECORD,,")
    zf.writestr(f"{dist_info}/RECORD", ("\n".join(records) + "\n").encode("utf-8"))

print(str(wheel_path))
PYMARKET
)" || exit 1
    if [ -n "$offline_wheel_path" ]; then
      run_uv pip install --python "$tmp_dir/.venv/bin/python" --offline --no-index --no-deps "$offline_wheel_path"
      rm -rf "$offline_wheel_dir"
    fi
  fi

  "$PYTHON_BIN" - "$tmp_dir/om.install.json" "$TAG" "$installed_python_version" "$archive_name" "$expected_sha" <<'PYPROVENANCE'
import json, sys
from pathlib import Path

out_path, tag, py_ver, archive_name, digest = sys.argv[1:6]
payload = {
    "schema_version": 1,
    "installer": "uv-release",
    "repository": "liuxie066/options-monitor",
    "tag": tag,
    "version": tag[1:],
    "python_version": py_ver,
    "archive": archive_name,
    "archive_sha256": digest,
}
Path(out_path).write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
PYPROVENANCE
}

while [ "$#" -gt 0 ]; do
  case "$1" in
    --source)
      SOURCE_INSTALL=1
      shift
      ;;
    --version)
      [ "$#" -ge 2 ] || die "--version requires a value"
      VERSION="$2"
      shift 2
      ;;
    --prefix)
      [ "$#" -ge 2 ] || die "--prefix requires a value"
      PREFIX="$2"
      shift 2
      ;;
    --repo-url)
      [ "$#" -ge 2 ] || die "--repo-url requires a value"
      REPO_URL="$2"
      shift 2
      ;;
    --python)
      [ "$#" -ge 2 ] || die "--python requires a value"
      PYTHON_BIN="$2"
      EXPLICIT_PYTHON="$2"
      shift 2
      ;;
    --uv)
      [ "$#" -ge 2 ] && [ -n "$2" ] || die "--uv requires a non-empty value"
      UV_BIN="$2"
      UV_EXPLICIT=1
      UV_FLAG_SET=1
      shift 2
      ;;
    --no-bootstrap-uv)
      NO_BOOTSTRAP_UV=1
      shift
      ;;
    --asset-dir)
      [ "$#" -ge 2 ] && [ -n "$2" ] || die "--asset-dir requires a non-empty value"
      ASSET_DIR="$2"
      shift 2
      ;;
    --sha256)
      [ "$#" -ge 2 ] && [ -n "$2" ] || die "--sha256 requires a non-empty value"
      EXPECTED_ARCHIVE_SHA256="$2"
      shift 2
      ;;
    --offline)
      OFFLINE_INSTALL=1
      NO_BOOTSTRAP_UV=1
      shift
      ;;
    --install-cli)
      INSTALL_CLI=1
      shift
      ;;
    --no-install-cli)
      INSTALL_CLI=0
      shift
      ;;
    --bin-dir)
      [ "$#" -ge 2 ] || die "--bin-dir requires a value"
      BIN_DIR="$2"
      shift 2
      ;;
    --force-cli-wrapper)
      FORCE_CLI_WRAPPER=1
      shift
      ;;
    --with-server)
      WITH_SERVER=1
      shift
      ;;
    --with-position-advice)
      WITH_POSITION_ADVICE=1
      shift
      ;;
    --with-feishu)
      WITH_FEISHU=1
      shift
      ;;
    --with-wechat)
      WITH_WECHAT=1
      shift
      ;;
    --with-broker-futu)
      WITH_BROKER_FUTU=1
      shift
      ;;
    --with-broker-longbridge)
      WITH_BROKER_LONGBRIDGE=1
      shift
      ;;
    --with-dev)
      WITH_DEV=1
      shift
      ;;
    --force)
      FORCE=1
      shift
      ;;
    -h|--help)
      usage
      exit 0
      ;;
    *)
      die "unknown argument: $1"
      ;;
  esac
done

if [ "$SOURCE_INSTALL" -eq 0 ] && [ -n "$UV_BIN" ]; then
  UV_EXPLICIT=1
fi

if [ "$SOURCE_INSTALL" -eq 1 ]; then
  [ "$OFFLINE_INSTALL" -eq 0 ] || die "--offline is not supported with --source"
  [ "$UV_FLAG_SET" -eq 0 ] || die "--uv is not supported with --source"
  [ "$NO_BOOTSTRAP_UV" -eq 0 ] || die "--no-bootstrap-uv is not supported with --source"
  [ -z "$ASSET_DIR" ] || die "--asset-dir is not supported with --source"
  [ -z "$EXPECTED_ARCHIVE_SHA256" ] || die "--sha256 is not supported with --source"
  if [ -z "$PYTHON_BIN" ]; then
    if command -v python3.12 >/dev/null 2>&1; then PYTHON_BIN="python3.12"; else PYTHON_BIN="python3"; fi
  fi
  command -v git >/dev/null 2>&1 || die "$(missing_git_message)"
  command -v "$PYTHON_BIN" >/dev/null 2>&1 || die "$(missing_python_message)"
  check_python_runtime
else
  preflight_uv_tools
fi
if [ -z "$VERSION" ] || [ "$VERSION" = latest ]; then
  TAG="$(resolve_latest_release_tag)"
  printf '[install] resolved latest release: %s\n' "$TAG"
else
  TAG="$(normalize_tag "$VERSION")"
fi
validate_tag "$TAG"
if [ "$SOURCE_INSTALL" -eq 0 ]; then
  case "$TAG" in *-*) die "default installation requires a published stable version" ;; esac
  preflight_uv_asset_dir
fi

PREFIX_PARENT="$(dirname "$PREFIX")"
mkdir -p "$PREFIX_PARENT"
PREFIX="$(cd "$PREFIX_PARENT" && pwd)/$(basename "$PREFIX")"
RELEASES_DIR="${PREFIX}/releases"
TARGET_DIR="${RELEASES_DIR}/${TAG}"
CURRENT_LINK="${PREFIX}/current"
if [ "$INSTALL_CLI" -eq 1 ]; then
  BIN_DIR="$(normalize_dir_path "$BIN_DIR")"
  preflight_cli_wrappers
fi

mkdir -p "$RELEASES_DIR"
if { [ -e "$CURRENT_LINK" ] || [ -L "$CURRENT_LINK" ]; } && [ ! -L "$CURRENT_LINK" ]; then
  die "current path exists and is not a symlink: $CURRENT_LINK"
fi


ALREADY_INSTALLED=0
REPLACE_INACTIVE_TARGET=0
TARGET_EXISTS=0
if [ -e "$TARGET_DIR" ] || [ -L "$TARGET_DIR" ]; then
  TARGET_EXISTS=1
fi
if [ "$TARGET_EXISTS" -eq 1 ]; then
  TARGET_IS_ACTIVE=0
  if [ -L "$CURRENT_LINK" ]; then
    current_target="$(readlink "$CURRENT_LINK")"
    case "$current_target" in
      /*) ;;
      *) current_target="$(dirname "$CURRENT_LINK")/$current_target" ;;
    esac
    current_resolved="$(cd "$current_target" 2>/dev/null && pwd -P)" \
      || die "current symlink target is missing or unreadable: $CURRENT_LINK"
    target_resolved="$(cd "$TARGET_DIR" 2>/dev/null && pwd -P)" \
      || die "target release is unreadable: $TARGET_DIR"
    if [ "$current_resolved" = "$target_resolved" ]; then
      TARGET_IS_ACTIVE=1
    fi
  fi
  if [ "$TARGET_IS_ACTIVE" -eq 1 ]; then
    if [ "$FORCE" -eq 1 ]; then
      die "refusing --force for the active current release: $TARGET_DIR"
    fi
    ALREADY_INSTALLED=1
  elif [ "$FORCE" -eq 1 ]; then
    REPLACE_INACTIVE_TARGET=1
  else
    die "target release already exists but is not the active current release: $TARGET_DIR (pass --force to recreate it)"
  fi
fi


if [ "$ALREADY_INSTALLED" -eq 1 ]; then
  printf '[install] options-monitor %s is already installed\n' "$TAG"
  installed_version="$(sed -n '1p' "$TARGET_DIR/VERSION" 2>/dev/null || true)"
  [ "$installed_version" = "${TAG#v}" ] \
    || die "active release VERSION mismatch; expected=${TAG#v}; observed=${installed_version:-missing}"
  run_bot_smoke "$TARGET_DIR"
  install_default_market "$TARGET_DIR"
else
  initial_current_existed=0
  initial_current_target=""
  if [ -L "$CURRENT_LINK" ]; then
    initial_current_target="$(readlink "$CURRENT_LINK")" \
      || die "cannot read initial current symlink: $CURRENT_LINK"
    initial_current_existed=1
    [ "$initial_current_target" != "$TARGET_DIR" ] \
      || die "initial current already points to target on new publication path: $CURRENT_LINK -> $TARGET_DIR"
  fi
  tmp_dir="${RELEASES_DIR}/.${TAG}.tmp.$$"
  staged_om_wrapper="${BIN_DIR}/.om.tmp.$$"
  backup_om_wrapper="${BIN_DIR}/.om.backup.$$"
  backup_agent_wrapper="${BIN_DIR}/.om-agent.backup.$$"
  om_wrapper_existed=0
  agent_wrapper_existed=0
  om_rollback_armed=0
  agent_rollback_armed=0
  retire_managed_om_agent=0
  trap cleanup_install_transaction EXIT
  trap 'exit 130' INT
  trap 'exit 143' TERM
  rm -rf "$tmp_dir"

  if [ "$SOURCE_INSTALL" -eq 1 ]; then
    printf '[install] cloning %s at %s\n' "$REPO_URL" "$TAG"
    git clone --depth 1 --branch "$TAG" "$REPO_URL" "$tmp_dir"
    source_tag_commit="$(git -C "$tmp_dir" rev-parse --verify "refs/tags/${TAG}^{commit}" 2>/dev/null)" \
      || die "source release tag missing or invalid: $TAG"
    source_checkout_commit="$(git -C "$tmp_dir" rev-parse HEAD)" \
      || die "cannot establish source checkout identity: $TAG"
    [ "$source_tag_commit" = "$source_checkout_commit" ] \
      || die "source checkout does not match requested release tag: $TAG"
    source_version="$(cat "$tmp_dir/VERSION" 2>/dev/null || true)"
    [ "$source_version" = "${TAG#v}" ] \
      || die "source release VERSION mismatch; expected=${TAG#v}; observed=${source_version:-missing}"
    # Clone does not honor export-ignore; also protect installs of older tags.
    find "$tmp_dir" -name .git -prune -o \
      \( -name AGENTS.md -o -name CLAUDE.md -o -name .agents \) -prune -exec rm -rf {} +
    printf '[install] creating virtualenv\n'
    "$PYTHON_BIN" -m venv "$tmp_dir/.venv"
    "$tmp_dir/.venv/bin/pip" install -U pip
    "$tmp_dir/.venv/bin/pip" install -r "$tmp_dir/requirements.txt" -c "$tmp_dir/constraints.txt"
    install_optional_requirements "$tmp_dir"
  else
    stage_uv_release
  fi

  run_bot_smoke "$tmp_dir"
  guard_managed_instance
  guard_cross_boundary_upgrade "$tmp_dir"
  check_default_market_asset_dir_support "$tmp_dir"

  if [ "$INSTALL_CLI" -eq 1 ]; then
    stage_cli_wrapper "om" "${CURRENT_LINK}/om" "$tmp_dir/om" "$staged_om_wrapper"
    if backup_cli_wrapper "${BIN_DIR}/om" "$backup_om_wrapper"; then
      om_wrapper_existed=1
    fi
    om_rollback_armed=1
    if [ ! -e "$tmp_dir/om-agent" ] && is_managed_om_agent_for_prefix; then
      retire_managed_om_agent=1
      if backup_cli_wrapper "${BIN_DIR}/om-agent" "$backup_agent_wrapper"; then
        agent_wrapper_existed=1
      fi
      agent_rollback_armed=1
    fi
  fi

  if [ "$REPLACE_INACTIVE_TARGET" -eq 1 ]; then
    rm -rf "$TARGET_DIR"
  fi
  mv "$tmp_dir" "$TARGET_DIR"
  if [ "$SOURCE_INSTALL" -eq 0 ]; then
    PYTHON_BIN="$TARGET_DIR/.venv/bin/python"
  fi
  install_default_market "$TARGET_DIR"

  if [ "$INSTALL_CLI" -eq 1 ]; then
    if ! mv -f "$staged_om_wrapper" "${BIN_DIR}/om"; then
      die "failed to publish CLI wrapper: ${BIN_DIR}/om"
    fi
    if [ "$retire_managed_om_agent" -eq 1 ]; then
      rm -f "${BIN_DIR}/om-agent" || die "failed to remove retired CLI wrapper: ${BIN_DIR}/om-agent"
    fi
  fi

  if ! replace_current_link; then
    die "failed to atomically switch current release: $CURRENT_LINK"
  fi
fi

if [ "$INSTALL_CLI" -eq 1 ] && [ "$ALREADY_INSTALLED" -eq 1 ]; then
  write_cli_wrapper "om" "${CURRENT_LINK}/om"
  if [ ! -e "$TARGET_DIR/om-agent" ] && is_managed_om_agent_for_prefix; then
    rm -f "${BIN_DIR}/om-agent" || die "failed to remove retired CLI wrapper: ${BIN_DIR}/om-agent"
  fi
fi

print_next_steps
