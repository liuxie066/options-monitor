"""Unified metadata and lazy loading for built-in and external official OM plugins.

This module is stdlib-only: registering the finder reads no plugin state and
imports no plugin or SDK. Installation/availability belongs to the code release;
business enablement and runtime readiness remain owned by each business module.
"""
from __future__ import annotations

from functools import lru_cache
import importlib
import os
from pathlib import Path
import sys

# Versioned unified capability catalog (single source of truth).
# Older release controllers (v1) statically ast.literal_eval PLUGINS directly;
# binding PLUGINS = PLUGIN_CATALOG["plugins"] keeps runtime PLUGINS identical
# while ensuring pre-v2 controllers fail closed before switching `current`.
PLUGIN_CATALOG_SCHEMA_VERSION = 2
PLUGIN_CATALOG = {
    "schema_version": 2,
    "plugins": {
        "pm": {
            "distribution": "om-pm-plugin",
            "module": "om_pm_plugin",
            "source": "portfolio-management",
            "delivery": "external",
            "kind": "integration",
        },
        "position-advice": {
            "distribution": "options-monitor",
            "module": "domain.domain.position_advice",
            "legacy_distribution": "om-position-advice-plugin",
            "legacy_module": "om_position_advice_plugin",
            "delivery": "builtin",
            "kind": "strategy",
        },
        "feishu": {
            "distribution": "om-feishu-channel-plugin",
            "module": "om_feishu_channel",
            "source": "feishu-channel",
            "delivery": "external",
            "kind": "channel",
            "dependencies": ("lark-oapi",),
        },
        "wechat": {
            "distribution": "om-wechat-channel-plugin",
            "module": "om_wechat_channel",
            "source": "wechat-channel",
            "delivery": "external",
            "kind": "channel",
        },
        "group-query-bot": {
            "distribution": "om-group-query-bot-plugin",
            "module": "om_group_query_bot",
            "source": "group-query-bot",
            "delivery": "external",
            "kind": "bot",
        },
        "market-opend": {
            "distribution": "om-market-opend-plugin",
            "module": "om_market_opend",
            "source": "market-opend",
            "delivery": "external",
            "kind": "market",
        },
        "broker-futu": {
            "distribution": "om-broker-futu-plugin",
            "module": "om_broker_futu",
            "source": "broker-futu",
            "delivery": "external",
            "kind": "broker",
        },
        "broker-longbridge": {
            "distribution": "om-broker-longbridge-plugin",
            "module": "om_broker_longbridge",
            "source": "broker-longbridge",
            "delivery": "external",
            "kind": "broker",
            "runtime_requirements": "requirements/longbridge.txt",
        },
    },
}
PLUGINS = PLUGIN_CATALOG["plugins"]

# A running process must not rebind to another release when current is switched.
_CODE_ROOT = Path(__file__).resolve().parents[2]


def code_root() -> Path:
    return _CODE_ROOT


def parse_release_plugin_catalog(path: Path) -> tuple[int, dict[str, dict]]:
    """Statically parse a release's plugin_runtime.py catalog (v1 legacy PLUGINS or v2 PLUGIN_CATALOG)."""
    import ast

    tree = ast.parse(path.read_text(encoding="utf-8"))
    assigns: dict[str, ast.expr] = {}
    for node in tree.body:
        if isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name) and target.id in {"PLUGIN_CATALOG", "PLUGINS"}:
                    assigns[target.id] = node.value
    if "PLUGIN_CATALOG" in assigns:
        raw = ast.literal_eval(assigns["PLUGIN_CATALOG"])
        if not isinstance(raw, dict):
            raise ValueError("PLUGIN_CATALOG must be a dict literal")
        schema_version = raw.get("schema_version")
        if type(schema_version) is not int or schema_version != PLUGIN_CATALOG_SCHEMA_VERSION:
            raise ValueError(f"unsupported PLUGIN_CATALOG schema_version: {schema_version!r}")
        plugins = raw.get("plugins")
        if not isinstance(plugins, dict) or not all(
            isinstance(k, str) and isinstance(v, dict) for k, v in plugins.items()
        ):
            raise ValueError("PLUGIN_CATALOG.plugins must be a dict of plugin metadata dicts")
        return schema_version, plugins
    if "PLUGINS" in assigns:
        raw = ast.literal_eval(assigns["PLUGINS"])
        if not isinstance(raw, dict) or not all(
            isinstance(k, str) and isinstance(v, dict) for k, v in raw.items()
        ):
            raise ValueError("legacy PLUGINS must be a dict of plugin metadata dicts")
        return 1, raw
    raise ValueError("plugin_runtime.py defines neither PLUGIN_CATALOG nor PLUGINS")


def release_plugin_catalog(repo_root: Path | None = None) -> dict[str, dict]:
    """Read the static plugin catalog for a release directory without executing it."""
    if repo_root is None:
        return PLUGINS
    root = Path(repo_root).resolve()
    if root == code_root():
        return PLUGINS
    path = root / "src/application/plugin_runtime.py"
    if not path.is_file():
        return {}
    try:
        _version, catalog = parse_release_plugin_catalog(path)
    except (OSError, UnicodeError, SyntaxError, ValueError, TypeError):
        return {}
    return catalog


def is_builtin_plugin(plugin_id: str, *, repo_root: Path | None = None) -> bool:
    catalog = release_plugin_catalog(repo_root)
    if plugin_id not in catalog:
        if repo_root is None:
            raise ValueError("unknown official plugin")
        return False
    return catalog[plugin_id].get("delivery") == "builtin"


def external_plugin_ids(*, repo_root: Path | None = None) -> tuple[str, ...]:
    catalog = release_plugin_catalog(repo_root)
    return tuple(key for key, item in catalog.items() if item.get("delivery", "external") != "builtin")


def builtin_plugin_ids(*, repo_root: Path | None = None) -> tuple[str, ...]:
    catalog = release_plugin_catalog(repo_root)
    return tuple(key for key, item in catalog.items() if item.get("delivery") == "builtin")


def plugin_store(repo_root: Path) -> Path:
    import hashlib

    root = Path(repo_root).resolve()
    identity = hashlib.sha256(str(root).encode()).hexdigest()[:24]
    return root.parent / ".om-plugins" / identity


class PluginUnavailableError(RuntimeError):
    code = "PLUGIN_UNAVAILABLE"


def expected_plugin_version(plugin_id: str, *, repo_root: Path | None = None) -> str:
    root = Path(repo_root).resolve() if repo_root is not None else code_root()
    catalog = release_plugin_catalog(root)
    item = catalog.get(plugin_id) or PLUGINS[plugin_id]
    if item.get("delivery") == "builtin":
        return (root / "VERSION").read_text().strip()
    source = item.get("source")
    if source:
        project = root / "plugins" / source / "pyproject.toml"
        if project.is_file():
            import tomllib

            return tomllib.loads(project.read_text())["project"]["version"]
    return (root / "VERSION").read_text().strip()


def _environment_version_matches(plugin_id: str) -> bool:
    from importlib.metadata import version

    return version(PLUGINS[plugin_id]["distribution"]) == expected_plugin_version(plugin_id)


def _builtin_package_root(root: Path, module_name: str) -> Path:
    return root / Path(*module_name.split("."))


def builtin_plugin_available(plugin_id: str, *, repo_root: Path | None = None) -> bool:
    """Verify a built-in module exists inside this release tree without importing it."""
    root = Path(repo_root).resolve() if repo_root is not None else code_root()
    catalog = release_plugin_catalog(root)
    item = catalog.get(plugin_id)
    if not item or item.get("delivery") != "builtin":
        return False
    module_name = item["module"]
    parts = [part for part in module_name.split(".") if part]
    if not parts:
        return False
    # Check every relative directory component BEFORE resolving so symlinks escaping `root`
    # are rejected while a symlinked release root (e.g. `current -> releases/1.0.1`) stays valid.
    cur = root
    for part in parts:
        cur = cur / part
        if cur.is_symlink() or not cur.is_dir():
            return False
    package_root = cur.resolve()
    if not package_root.is_relative_to(root):
        return False
    init_file = cur / "__init__.py"
    if init_file.is_symlink() or not init_file.is_file():
        return False
    if not init_file.resolve().is_relative_to(package_root):
        return False
    if root == code_root():
        cached = sys.modules.get(module_name)
        if cached is not None:
            cached_file = getattr(cached, "__file__", None)
            if not cached_file or not Path(cached_file).resolve().is_relative_to(package_root):
                return False
    return True


def plugin_installed(plugin_id: str) -> bool:
    """Inspect installation identity without importing the package or any SDK."""
    item = PLUGINS[plugin_id]
    root = code_root()
    if item.get("delivery") == "builtin":
        try:
            return builtin_plugin_available(plugin_id, repo_root=root)
        except (OSError, ValueError, KeyError):
            return False
    try:
        if read_managed_plugin(root, plugin_id) is not None:
            cached = sys.modules.get(item["module"])
            selected = plugin_store(root) / plugin_id / "site" / item["module"] / "__init__.py"
            # A cached pip owner must not silently impersonate a managed selection.
            return cached is None or getattr(cached, "__file__", None) == str(selected)
        if read_source_plugin(root, plugin_id) is not None:
            cached = sys.modules.get(item["module"])
            selected = source_plugin_store(root) / plugin_id / "site" / item["module"] / "__init__.py"
            return cached is None or getattr(cached, "__file__", None) == str(selected)
        import importlib.util

        return _environment_version_matches(plugin_id) and importlib.util.find_spec(item["module"]) is not None
    except (OSError, ValueError, ImportError, KeyError):
        return False


def require_plugin(plugin_id: str):
    """Load a built-in or installed capability lazily; never fall back to external sources."""
    if plugin_id not in PLUGINS:
        raise PluginUnavailableError(f"Unknown official plugin: {plugin_id}")
    if is_builtin_plugin(plugin_id):
        if plugin_installed(plugin_id):
            try:
                return importlib.import_module(PLUGINS[plugin_id]["module"])
            except (ImportError, OSError, RuntimeError) as exc:
                raise PluginUnavailableError(
                    f"Built-in capability {plugin_id} cannot load from this OM release"
                ) from exc
        raise PluginUnavailableError(f"Built-in capability {plugin_id} is unavailable in this OM release")
    if plugin_installed(plugin_id):
        try:
            return importlib.import_module(PLUGINS[plugin_id]["module"])
        except (ImportError, OSError, RuntimeError) as exc:
            raise PluginUnavailableError(
                f"Plugin {plugin_id} cannot load; check om plugins list and use om plugins install {plugin_id} --confirm"
            ) from exc
    raise PluginUnavailableError(
        f"Plugin {plugin_id} is unavailable; use om plugins install {plugin_id} --confirm"
    )


def _validate_inventory(site: Path, files: dict, *, dependency_tree: bool = False) -> None:
    import re

    if site.is_symlink() or not site.is_dir() or not isinstance(files, dict) or not files:
        raise ValueError("plugin package directory or inventory missing")
    for name, digest in files.items():
        if (not isinstance(name, str) or "\\" in name or name.startswith("/")
                or any(part in {"", ".", ".."} for part in name.split("/"))
                or not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest)):
            raise ValueError("plugin file inventory mismatch")
    _validate_inventory_files(site, files)


def _listed_source_bytecode_temp(path: Path, files: dict) -> bool:
    """Match CPython's atomic bytecode write temp file (__pycache__/<stem>.*.pyc.<id>)."""
    if path.parent.name != "__pycache__":
        return False
    suffixes = path.suffixes
    if (len(suffixes) < 2 or suffixes[-2] != ".pyc"
            or not (len(suffixes[-1]) > 1 and suffixes[-1][0] == "." and suffixes[-1][1:].isascii() and suffixes[-1][1:].isdigit())):
        return False
    stem = path.name.split(".", 1)[0]
    if not stem:
        return False
    source = path.parent.parent / f"{stem}.py"
    return source.as_posix() in files


def is_listed_source_bytecode(path: Path, files: dict) -> bool:
    """Return True only for bytecode (or in-flight atomic temp bytecode) of a listed .py file."""
    if path.parent.name != "__pycache__":
        return False
    stem = path.name.split(".", 1)[0]
    if not stem:
        return False
    source = path.parent.parent / f"{stem}.py"
    if source.as_posix() not in files:
        return False
    if path.suffix == ".pyc":
        return True
    return _listed_source_bytecode_temp(path, files)


_listed_source_bytecode = is_listed_source_bytecode


def _file_identity(info: os.stat_result) -> tuple[int, int, int, int, int]:
    return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)


@lru_cache(maxsize=32)
def _inventory_cache(site: Path) -> dict[str, dict]:
    return {}


def _walk_error(error: OSError) -> None:
    raise error


def _validate_inventory_files(site: Path, files: dict) -> None:
    import hashlib
    import stat

    cache = _inventory_cache(site)
    previous = cache.get("verified", {})
    verified = {}
    # Revisit the entire tree to catch links and unlisted files. Rehash only
    # files whose identity, metadata or expected digest has changed.
    for directory, dirs, filenames, dir_fd in os.fwalk(site, onerror=_walk_error, follow_symlinks=False):
        relative_dir = os.path.relpath(directory, site)
        for name in dirs:
            mode = os.stat(name, dir_fd=dir_fd, follow_symlinks=False).st_mode
            if stat.S_ISLNK(mode):
                raise ValueError("plugin links are forbidden")
        for name in filenames:
            relative_name = name if relative_dir == "." else f"{relative_dir}/{name}"
            try:
                info = os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
            except FileNotFoundError:
                # Concurrent Python imports write __pycache__/*.pyc.<id> atomically
                # and rename them away between scandir() and stat().
                if _listed_source_bytecode_temp(Path(relative_name), files):
                    continue
                raise
            if stat.S_ISLNK(info.st_mode):
                raise ValueError("plugin links are forbidden")
            if not stat.S_ISREG(info.st_mode):
                continue
            digest = files.get(relative_name)
            if digest is not None:
                entry = (digest, _file_identity(info))
                if previous.get(relative_name) != entry:
                    fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW, dir_fd=dir_fd)
                    with os.fdopen(fd, "rb") as stream:
                        if (hashlib.file_digest(stream, "sha256").hexdigest() != digest
                                or _file_identity(os.fstat(stream.fileno())) != entry[1]):
                            raise ValueError("plugin file inventory mismatch")
                verified[relative_name] = entry
                continue
            if not is_listed_source_bytecode(Path(relative_name), files):
                raise ValueError("unlisted plugin file")
    if len(verified) != len(files):
        raise ValueError("plugin file inventory mismatch")
    cache["verified"] = verified


@lru_cache(maxsize=32)
def _read_receipt(path: Path, identity: tuple[int, ...]) -> dict:
    import json

    with path.open() as stream:
        receipt = json.load(stream)
        if _file_identity(os.fstat(stream.fileno())) != identity:
            raise ValueError("plugin receipt changed during verification")
    return receipt


def validate_feishu_sdk() -> None:
    """Check the SDK's actual consumer APIs and effective dependencies, without connecting."""
    from importlib.metadata import distribution
    import re

    import lark_oapi as lark
    from lark_oapi.core.enum import LogLevel
    from packaging.requirements import Requirement

    if not (callable(lark.ws.Client) and callable(lark.EventDispatcherHandler.builder)
            and hasattr(LogLevel, "INFO")):
        raise ImportError("Feishu SDK APIs are unavailable")
    pending, checked = ["lark-oapi"], set()
    while pending:
        name = pending.pop()
        normalized = re.sub(r"[-_.]+", "-", name).lower()
        if normalized in checked:
            continue
        checked.add(normalized)
        dist = distribution(name)
        for declared in dist.requires or []:
            req = Requirement(declared)
            if req.marker and not req.marker.evaluate({"extra": ""}):
                continue
            dependency = distribution(req.name)
            if req.url or not req.specifier.contains(dependency.version, prereleases=True):
                raise ImportError(f"Feishu SDK dependency mismatch: {req.name}")
            pending.append(req.name)


def validate_plugin_import(plugin_id: str) -> None:
    """Exercise the same package exports as consumers, with no network or service effects."""
    module = PLUGINS[plugin_id]["module"]
    plugin = importlib.import_module(module)
    if plugin_id == "pm":
        assert callable(plugin.PortfolioManagementClient)
    elif plugin_id == "position-advice":
        assert callable(plugin.evaluate_close_advice) and callable(plugin.format_close_advice_reason)
        package_root = _builtin_package_root(code_root(), module)
        loaded_file = getattr(plugin, "__file__", None)
        assert loaded_file and Path(loaded_file).resolve().is_relative_to(package_root)
    elif plugin_id == "feishu":
        assert callable(importlib.import_module(module + ".bot").send_message)
        assert callable(importlib.import_module(module + ".ws_client").start_feishu_ws_client)
        validate_feishu_sdk()
    elif plugin_id == "group-query-bot":
        assert callable(importlib.import_module(module + ".cli").run_preflight)
    elif plugin_id == "wechat":
        assert callable(importlib.import_module(module + ".ilink_client").WechatClawbotClient)
    elif plugin_id == "market-opend":
        assert callable(plugin.OpenDMarketDataProvider)
    elif plugin_id == "broker-futu":
        assert callable(plugin.resolve_portfolio_provider) and callable(plugin.build_ready_broker_gateway)
    elif plugin_id == "broker-longbridge":
        assert callable(plugin.LongbridgeGateway) and callable(plugin.resolve_portfolio_provider)
        try:
            from importlib.metadata import version
            from longbridge.openapi import Config, TradeContext
            requirement = (code_root() / "requirements/longbridge.txt").read_text()
            pin = next(line.strip().split("==", 1)[1] for line in requirement.splitlines()
                       if line.strip().startswith("longbridge=="))
            if version("longbridge") != pin or not (callable(Config) and callable(TradeContext)):
                raise ImportError("incompatible Longbridge SDK")
        except (ImportError, OSError, StopIteration) as exc:
            raise ImportError("Longbridge SDK unavailable or incompatible; install requirements/longbridge.txt in the source runtime; immutable bundles are not modified") from exc


def read_managed_plugin(repo_root: Path, plugin_id: str) -> dict | None:
    if plugin_id not in PLUGINS:
        raise ValueError("unknown official plugin")
    root = Path(repo_root).resolve()
    catalog = release_plugin_catalog(root) if (root / "src/application/plugin_runtime.py").is_file() else PLUGINS
    item = catalog.get(plugin_id)
    if item is None:
        return None
    if item.get("delivery") == "builtin":
        # Built-in capabilities never load from the external managed plugin store.
        return None
    store = plugin_store(root)
    target = store / plugin_id
    if not target.exists() and not target.is_symlink():
        return None
    from copy import deepcopy
    import json
    import re
    try:
        if store.parent.is_symlink() or store.is_symlink() or target.is_symlink() or not target.is_dir():
            raise ValueError("plugin directory must not be a symlink")
        if (target / "receipt.json").is_symlink():
            raise ValueError("plugin receipt must not be a symlink")
        receipt_path = target / "receipt.json"
        receipt = _read_receipt(receipt_path, _file_identity(receipt_path.stat()))
        if (receipt.get("schema_version") != 1 or receipt.get("plugin_id") != plugin_id
                or receipt.get("repo_root") != str(root)
                or receipt.get("om_version") != (root / "VERSION").read_text().strip()
                or receipt.get("version") != receipt.get("om_version")
                or receipt.get("distribution") != item["distribution"]
                or receipt.get("module") != item["module"]
                or not isinstance(receipt.get("version"), str)
                or not re.fullmatch(r"[0-9a-f]{64}", receipt.get("wheel_sha256", ""))):
            raise ValueError("plugin receipt identity or OM version mismatch")
        files = receipt.get("files")
        module = item["module"]
        if not isinstance(files, dict) or f"{module}/__init__.py" not in files:
            raise ValueError("plugin file inventory missing")
        _validate_inventory(target / "site", files)
        dependencies = receipt.get("dependency_files", {})
        if dependencies:
            if plugin_id != "feishu":
                raise ValueError("only Feishu has managed dependencies")
            _validate_inventory(target / "dependencies", dependencies, dependency_tree=True)
        elif (target / "dependencies").exists() or (target / "dependencies").is_symlink():
            raise ValueError("unlisted plugin dependencies")
        return deepcopy(receipt)
    except (OSError, TypeError, KeyError, AttributeError, json.JSONDecodeError) as exc:
        raise ValueError("invalid managed plugin installation") from exc


class _BuiltinLegacyAliasLoader:
    """Bind a retired external module name to its canonical built-in module.

    Prevents stale residual packages in reused venvs or plugin stores from
    hijacking legacy imports while keeping cold start lazy.
    """

    def __init__(self, target_name: str) -> None:
        self._target_name = target_name

    def create_module(self, spec):
        return None

    def exec_module(self, module) -> None:
        target = importlib.import_module(self._target_name)
        for key, value in target.__dict__.items():
            if key in {"__name__", "__spec__", "__loader__", "__package__"}:
                continue
            module.__dict__[key] = value
        module.__file__ = getattr(target, "__file__", None)
        if hasattr(target, "__path__"):
            module.__path__ = list(target.__path__)


def _legacy_builtin_target(fullname: str) -> str | None:
    for item in PLUGINS.values():
        if item.get("delivery") != "builtin":
            continue
        legacy = item.get("legacy_module")
        if not legacy:
            continue
        if fullname == legacy:
            return item["module"]
        prefix = legacy + "."
        if fullname.startswith(prefix):
            return item["module"] + "." + fullname[len(prefix):]
    return None


class _OfficialPluginFinder:
    def find_spec(self, fullname, path=None, target=None):
        builtin_target = _legacy_builtin_target(fullname)
        if builtin_target is not None:
            import importlib.machinery
            import importlib.util

            target_spec = importlib.util.find_spec(builtin_target)
            if target_spec is None:
                return None
            locations = list(target_spec.submodule_search_locations or ())
            spec = importlib.machinery.ModuleSpec(
                fullname,
                _BuiltinLegacyAliasLoader(builtin_target),
                origin=target_spec.origin,
                is_package=bool(locations),
            )
            if locations:
                spec.submodule_search_locations = locations
            return spec

        match = next(
            (
                key
                for key, item in PLUGINS.items()
                if item.get("delivery", "external") != "builtin" and item["module"] == fullname
            ),
            None,
        )
        if match is None:
            return None
        import importlib.util

        root = code_root()
        try:
            receipt = read_managed_plugin(root, match)
            if receipt is None and read_source_plugin(root, match) is not None:
                package = source_plugin_store(root) / match / "site" / fullname
                return importlib.util.spec_from_file_location(fullname, package / "__init__.py",
                                                              submodule_search_locations=[str(package)])
        except (ValueError, OSError) as exc:
            raise ImportError(f"Official plugin {match} is invalid; use om plugins list") from exc
        if receipt is None:
            # Ask the remaining importers, preserving absent and editable-package discovery.
            spec = None
            for finder in sys.meta_path:
                if isinstance(finder, _OfficialPluginFinder):
                    continue
                spec = finder.find_spec(fullname, path, target)
                if spec is not None:
                    break
            if spec is None:
                return None
            try:
                if not _environment_version_matches(match):
                    raise ValueError("plugin version mismatch")
            except (OSError, ValueError, ImportError, KeyError) as exc:
                raise ImportError(f"Official plugin {match} is incompatible; use om plugins list") from exc
            return spec
        if receipt.get("dependency_files"):
            dependencies = str(plugin_store(root) / match / "dependencies")
            if dependencies not in sys.path:
                sys.path.append(dependencies)
        package = plugin_store(root) / match / "site" / fullname
        return importlib.util.spec_from_file_location(fullname, package / "__init__.py",
                                                      submodule_search_locations=[str(package)])


def source_plugin_store(repo_root: Path) -> Path:
    return Path(repo_root) / ".om-source-plugins"


def read_source_plugin(repo_root: Path, plugin_id: str) -> dict | None:
    """Validate an upgrade-installed source package independently of shared dependencies."""
    root = Path(repo_root).resolve()
    catalog = release_plugin_catalog(root) if (root / "src/application/plugin_runtime.py").is_file() else PLUGINS
    item = catalog.get(plugin_id)
    if item is None or item.get("delivery") == "builtin":
        return None
    target = source_plugin_store(root) / plugin_id
    if not target.exists():
        return None
    from copy import deepcopy
    import re

    receipt_path = target / "receipt.json"
    receipt = _read_receipt(receipt_path, _file_identity(receipt_path.stat()))
    if (source_plugin_store(root).is_symlink() or target.is_symlink()
            or not isinstance(receipt, dict) or receipt.get("schema_version") != 1
            or receipt.get("plugin_id") != plugin_id
            or receipt.get("distribution") != item["distribution"]
            or receipt.get("version") != expected_plugin_version(plugin_id, repo_root=root)
            or not isinstance(receipt.get("source_sha256"), str)
            or not re.fullmatch(r"[0-9a-f]{64}", receipt["source_sha256"])):
        raise ValueError("source plugin receipt identity mismatch")
    files = receipt.get("files")
    if not isinstance(files, dict) or f"{item['module']}/__init__.py" not in files:
        raise ValueError("source plugin file inventory missing")
    _validate_inventory(target / "site", files)
    from importlib.metadata import distributions

    installed = list(distributions(path=[str(target / "site")]))
    if (len(installed) != 1 or installed[0].metadata["Name"] != item["distribution"]
            or installed[0].version != receipt["version"]):
        raise ValueError("source plugin installed distribution mismatch")
    return deepcopy(receipt)


def register_plugin_finder() -> None:
    # Each release owns its external plugin code; shared venvs contain only dependencies.
    # Built-in capabilities live directly in OM and never register external source stores.
    for plugin_id in external_plugin_ids():
        try:
            receipt = read_source_plugin(code_root(), plugin_id)
        except (OSError, ValueError, KeyError):
            # Keep core commands usable to inspect/repair an invalid add-on.
            # The finder and plugin_installed still reject it on actual use.
            continue
        if receipt is not None:
            site = str(source_plugin_store(code_root()) / plugin_id / "site")
            if site not in sys.path:
                sys.path.insert(0, site)
    if not any(isinstance(finder, _OfficialPluginFinder) for finder in sys.meta_path):
        sys.meta_path.insert(0, _OfficialPluginFinder())
