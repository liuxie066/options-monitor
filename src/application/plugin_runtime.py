"""Unified metadata, lazy loading, and read-only inspection for built-in OM capabilities.

This module is stdlib-only on import: importing it reads no plugin state and
imports no capability implementation or optional SDK. Built-in capabilities ship
with the OM release tree; optional SDKs (lark-oapi, longbridge) are installed
on demand per effective configuration and validated lazily.
"""
from __future__ import annotations

import importlib
import importlib.metadata
import importlib.util
from pathlib import Path
import re
import sys

# Versioned unified capability catalog (single source of truth).
# Schema 3 consolidates all seven official capabilities as in-tree built-ins
# with zero external wheel distribution.
PLUGIN_CATALOG_SCHEMA_VERSION = 3
SUPPORTED_PLUGIN_CATALOG_SCHEMAS = frozenset({1, 2, 3})

PLUGIN_CATALOG = {
    "schema_version": 3,
    "plugins": {
        "pm": {
            "distribution": "options-monitor",
            "module": "src.application.plugins.pm",
            "submodules": ("client",),
            "delivery": "builtin",
            "kind": "integration",
        },
        "position-advice": {
            "distribution": "options-monitor",
            "module": "domain.domain.position_advice",
            "delivery": "builtin",
            "kind": "strategy",
        },
        "feishu": {
            "distribution": "options-monitor",
            "module": "src.application.plugins.feishu",
            "submodules": ("bot", "ws_client"),
            "delivery": "builtin",
            "kind": "channel",
            "sdk_distribution": "lark-oapi",
            "sdk_import": "lark_oapi",
            "sdk_requirement": "requirements/feishu.txt",
            "sdk_constraints": "constraints/server.txt",
        },
        "wechat": {
            "distribution": "options-monitor",
            "module": "src.application.plugins.wechat",
            "submodules": ("ilink_client",),
            "delivery": "builtin",
            "kind": "channel",
        },
        "market-opend": {
            "distribution": "options-monitor",
            "module": "src.adapters.futu.market_opend",
            "submodules": ("upgrade",),
            "delivery": "builtin",
            "kind": "market",
        },
        "broker-futu": {
            "distribution": "options-monitor",
            "module": "src.adapters.futu.broker_futu",
            "delivery": "builtin",
            "kind": "broker",
        },
        "broker-longbridge": {
            "distribution": "options-monitor",
            "module": "src.adapters.longbridge",
            "submodules": ("gateway", "portfolio_context"),
            "delivery": "builtin",
            "kind": "broker",
            "runtime_requirements": "requirements/longbridge.txt",
            "sdk_distribution": "longbridge",
            "sdk_import": "longbridge",
            "sdk_requirement": "requirements/longbridge.txt",
        },
    },
}
PLUGINS = PLUGIN_CATALOG["plugins"]
OFFICIAL_BUILTIN_PLUGIN_IDS = tuple(PLUGINS.keys())
_OFFICIAL_BUILTIN_PLUGIN_ID_SET = frozenset(OFFICIAL_BUILTIN_PLUGIN_IDS)

RETIRED_EXTERNAL_DISTRIBUTIONS = (
    "om-pm-plugin",
    "om-position-advice-plugin",
    "om-feishu-channel-plugin",
    "om-wechat-channel-plugin",
    "om-market-opend-plugin",
    "om-broker-futu-plugin",
    "om-broker-longbridge-plugin",
)
_RETIRED_DISTRIBUTION_SET = frozenset(RETIRED_EXTERNAL_DISTRIBUTIONS)

# A running process must not rebind to another release when current is switched.
_CODE_ROOT = Path(__file__).resolve().parents[2]


def code_root() -> Path:
    return _CODE_ROOT


def _normalize_dist_name(name: str) -> str:
    return re.sub(r"[-_.]+", "-", str(name or "")).lower().strip("-")


def parse_release_plugin_catalog(path: Path) -> tuple[int, dict[str, dict]]:
    """Statically parse a release's plugin_runtime.py catalog (v1 legacy PLUGINS or v2/v3 PLUGIN_CATALOG)."""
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
        if type(schema_version) is not int or schema_version not in SUPPORTED_PLUGIN_CATALOG_SCHEMAS or schema_version < 2:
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


_MODERN_OR_PLUGIN_ERA_MARKERS: tuple[str, ...] = (
    "src/adapters",
    "src/application/plugins",
    "domain/domain/position_advice",
    "domain/domain/close_advice_contracts.py",
    "src/application/plugin_distribution.py",
    "src/application/plugin_release.py",
    "plugins",
)
_NON_LEGACY_CLOSE_ADVICE_MARKERS: tuple[str, ...] = (
    "plugin_runtime",
    "require_position_advice_plugin",
    "om_position_advice_plugin",
    "position_advice",
    "close_advice_contracts",
)


def _validate_catalog_entries(catalog: dict[str, dict], *, path: Path, schema_version: int) -> None:
    if not catalog:
        raise ValueError(f"empty schema-{schema_version} plugin catalog in {path}")
    for plugin_id, meta in catalog.items():
        dist = meta.get("distribution")
        mod = meta.get("module")
        if not isinstance(dist, str) or not dist.strip():
            raise ValueError(
                f"invalid schema-{schema_version} plugin {plugin_id!r} missing distribution in {path}"
            )
        if not isinstance(mod, str) or not mod.strip():
            raise ValueError(
                f"invalid schema-{schema_version} plugin {plugin_id!r} missing module in {path}"
            )


def classify_release_generation(
    release_dir: Path,
    *,
    allow_bare_previous: bool = False,
) -> tuple[str, int | None, dict[str, dict]]:
    """Strictly classify a materialized release's capability generation without executing it.

    Returns ``(generation, schema_version, catalog)`` where ``generation`` is one of:
    - ``"v3_builtin"``: schema 3 with exact 7 official built-in capabilities (all ``delivery == "builtin"``)
    - ``"v2_mixed"``: schema 2 with built-in ``position-advice`` and at least one market provider
    - ``"v1_external"``: non-empty schema 1 legacy ``PLUGINS`` catalog
    - ``"legacy_builtin"``: pre-plugin historical release with standalone ``domain/domain/close_advice.py``
      and zero plugin-era/modern capability markers

    Raises ``ValueError`` for corrupt, symlinked, unknown-schema, empty/incomplete v2/v1/v3 catalogs,
    modern releases missing ``plugin_runtime.py`` while retaining shared markers, or unrecognized targets
    (unless ``allow_bare_previous=True`` for a minimal pre-plugin upgrade source with zero modern markers).
    """
    root = Path(release_dir)
    path = root / "src/application/plugin_runtime.py"
    if path.is_symlink():
        raise ValueError(f"symlinked plugin_runtime.py is forbidden: {path}")
    if path.exists():
        if not path.is_file():
            raise ValueError(f"invalid non-file plugin_runtime.py: {path}")
        schema_version, catalog = parse_release_plugin_catalog(path)
        if schema_version == 3:
            missing = sorted(_OFFICIAL_BUILTIN_PLUGIN_ID_SET - set(catalog.keys()))
            unexpected = sorted(set(catalog.keys()) - _OFFICIAL_BUILTIN_PLUGIN_ID_SET)
            non_builtin = sorted(k for k, v in catalog.items() if v.get("delivery") != "builtin")
            if missing or unexpected or non_builtin:
                details = []
                if missing:
                    details.append("missing=" + ",".join(missing))
                if unexpected:
                    details.append("unexpected=" + ",".join(unexpected))
                if non_builtin:
                    details.append("non_builtin=" + ",".join(non_builtin))
                raise ValueError(
                    f"incomplete or invalid schema-3 PLUGIN_CATALOG in {path}: {'; '.join(details)}"
                )
            _validate_catalog_entries(catalog, path=path, schema_version=3)
            return "v3_builtin", 3, catalog
        if schema_version == 2:
            _validate_catalog_entries(catalog, path=path, schema_version=2)
            pa_meta = catalog.get("position-advice")
            if not isinstance(pa_meta, dict) or pa_meta.get("delivery") != "builtin":
                raise ValueError(
                    f"incomplete schema-2 PLUGIN_CATALOG in {path}: missing built-in position-advice entry"
                )
            has_market = any(v.get("kind") == "market" for v in catalog.values())
            if not has_market:
                raise ValueError(
                    f"incomplete schema-2 PLUGIN_CATALOG in {path}: missing market provider entry (kind='market')"
                )
            return "v2_mixed", 2, catalog
        if schema_version == 1:
            _validate_catalog_entries(catalog, path=path, schema_version=1)
            if (root / "plugins/market-opend").exists() and not any(
                v.get("kind") == "market" for v in catalog.values()
            ):
                raise ValueError(
                    f"incomplete schema-1 PLUGINS in {path}: plugins/market-opend present without market provider entry"
                )
            return "v1_external", 1, catalog
        raise ValueError(f"unsupported PLUGIN_CATALOG schema_version={schema_version!r} in {path}")

    modern_present = [
        rel
        for rel in _MODERN_OR_PLUGIN_ERA_MARKERS
        if (root / rel).exists() or (root / rel).is_symlink()
    ]
    if modern_present:
        if allow_bare_previous and (root / "plugins/position-advice/pyproject.toml").is_file():
            return "v1_external", 1, {}
        raise ValueError(
            f"missing src/application/plugin_runtime.py in release {root} containing "
            f"plugin-era/modern capability markers: {', '.join(modern_present)}"
        )

    close_advice_path = root / "domain/domain/close_advice.py"
    if close_advice_path.is_symlink():
        raise ValueError(f"symlinked domain/domain/close_advice.py is forbidden: {close_advice_path}")
    if close_advice_path.exists():
        if not close_advice_path.is_file():
            raise ValueError(f"invalid non-file domain/domain/close_advice.py: {close_advice_path}")
        text = close_advice_path.read_text(encoding="utf-8")
        found_modern_refs = [m for m in _NON_LEGACY_CLOSE_ADVICE_MARKERS if m in text]
        if found_modern_refs:
            raise ValueError(
                f"missing src/application/plugin_runtime.py in release {root} whose "
                f"domain/domain/close_advice.py references modern/plugin runtime symbols: {', '.join(found_modern_refs)}"
            )
        import ast

        try:
            tree = ast.parse(text, filename=str(close_advice_path))
        except (SyntaxError, ValueError) as exc:
            raise ValueError(
                f"corrupt or unparseable domain/domain/close_advice.py in release {root}: {exc}"
            ) from exc
        has_legacy_evaluator = any(
            isinstance(node, ast.FunctionDef) and node.name == "evaluate_close_advice"
            for node in tree.body
        )
        if not has_legacy_evaluator:
            raise ValueError(
                f"domain/domain/close_advice.py in release {root} lacks a top-level "
                "evaluate_close_advice function definition"
            )
        return "legacy_builtin", None, {}

    if allow_bare_previous:
        return "none", None, {}
    raise ValueError(
        f"cannot determine release generation in {root}: missing src/application/plugin_runtime.py "
        "and recognized pre-plugin historical evidence"
    )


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


class PluginUnavailableError(RuntimeError):
    code = "PLUGIN_UNAVAILABLE"


def expected_plugin_version(plugin_id: str, *, repo_root: Path | None = None) -> str:
    root = Path(repo_root).resolve() if repo_root is not None else code_root()
    catalog = release_plugin_catalog(root)
    item = catalog.get(plugin_id) or PLUGINS[plugin_id]
    if item.get("delivery") == "builtin":
        return (root / "VERSION").read_text(encoding="utf-8").strip()
    source = item.get("source")
    if source:
        project = root / "plugins" / source / "pyproject.toml"
        if project.is_file():
            import tomllib

            return tomllib.loads(project.read_text(encoding="utf-8"))["project"]["version"]
    return (root / "VERSION").read_text(encoding="utf-8").strip()


def _builtin_package_root(root: Path, module_name: str) -> Path:
    return root / Path(*module_name.split("."))


def builtin_plugin_available(plugin_id: str, *, repo_root: Path | None = None) -> bool:
    """Verify a built-in module and its submodules stay inside this release tree without importing them."""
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

    submodules = item.get("submodules") or ()
    for sub in submodules:
        sub_parts = [part for part in str(sub).split(".") if part]
        if not sub_parts:
            return False
        sub_dir = cur
        for part in sub_parts[:-1]:
            sub_dir = sub_dir / part
            if sub_dir.is_symlink() or not sub_dir.is_dir():
                return False
        sub_file = sub_dir / f"{sub_parts[-1]}.py"
        if sub_file.is_symlink() or not sub_file.is_file():
            return False
        if not sub_file.resolve().is_relative_to(package_root):
            return False

    if root == code_root():
        checked_names = [module_name, *(f"{module_name}.{sub}" for sub in submodules)]
        for name in checked_names:
            cached = sys.modules.get(name)
            if cached is not None:
                cached_file = getattr(cached, "__file__", None)
                if not cached_file or not Path(cached_file).resolve().is_relative_to(package_root):
                    return False
    return True


def plugin_installed(plugin_id: str) -> bool:
    """Inspect built-in availability without importing the capability or any SDK."""
    if plugin_id not in PLUGINS:
        return False
    try:
        return builtin_plugin_available(plugin_id, repo_root=code_root())
    except (OSError, ValueError, KeyError):
        return False


def require_plugin(plugin_id: str):
    """Load a built-in capability lazily from this release tree; never fall back externally."""
    if plugin_id not in PLUGINS:
        raise PluginUnavailableError(f"Unknown official plugin: {plugin_id}")
    if plugin_installed(plugin_id):
        try:
            module_name = PLUGINS[plugin_id]["module"]
            loaded = importlib.import_module(module_name)
            package_root = _builtin_package_root(code_root(), module_name).resolve()
            loaded_file = getattr(loaded, "__file__", None)
            if not loaded_file or not Path(loaded_file).resolve().is_relative_to(package_root):
                raise PluginUnavailableError(
                    f"Built-in capability {plugin_id} resolved outside this OM release"
                )
            return loaded
        except PluginUnavailableError:
            raise
        except (ImportError, OSError, RuntimeError) as exc:
            raise PluginUnavailableError(
                f"Built-in capability {plugin_id} cannot load from this OM release"
            ) from exc
    raise PluginUnavailableError(f"Built-in capability {plugin_id} is unavailable in this OM release")


def detect_retired_plugin_distributions(*, search_path: list[str] | None = None) -> list[dict[str, str]]:
    """Detect residual retired om-*-plugin distributions via importlib.metadata without importing them."""
    found: dict[str, str] = {}
    kwargs = {"path": search_path} if search_path is not None else {}
    for dist in importlib.metadata.distributions(**kwargs):
        raw_name = dist.metadata.get("Name") if dist.metadata is not None else None
        norm = _normalize_dist_name(raw_name or "")
        if norm in _RETIRED_DISTRIBUTION_SET and norm not in found:
            found[norm] = str(dist.version or "")
    return [{"distribution": name, "version": found[name]} for name in sorted(found)]


def expected_longbridge_sdk_version(*, repo_root: Path | None = None) -> str:
    root = Path(repo_root).resolve() if repo_root is not None else code_root()
    requirement = (root / "requirements/longbridge.txt").read_text(encoding="utf-8")
    try:
        return next(
            line.strip().split("==", 1)[1]
            for line in requirement.splitlines()
            if line.strip().startswith("longbridge==")
        )
    except StopIteration as exc:
        raise ImportError("requirements/longbridge.txt does not pin longbridge==<version>") from exc


def validate_feishu_sdk() -> None:
    """Check the Feishu SDK's actual consumer APIs and effective dependencies, without connecting."""
    from packaging.requirements import Requirement

    try:
        import lark_oapi as lark
        from lark_oapi.core.enum import LogLevel
    except ImportError as exc:
        raise ImportError(
            "Feishu SDK (lark-oapi) is unavailable; install requirements/feishu.txt -c constraints/server.txt"
        ) from exc

    if not (
        callable(lark.ws.Client)
        and callable(lark.EventDispatcherHandler.builder)
        and hasattr(LogLevel, "INFO")
    ):
        raise ImportError(
            "Feishu SDK APIs are unavailable; install requirements/feishu.txt -c constraints/server.txt"
        )
    pending, checked = ["lark-oapi"], set()
    while pending:
        name = pending.pop()
        normalized = _normalize_dist_name(name)
        if normalized in checked:
            continue
        checked.add(normalized)
        try:
            dist = importlib.metadata.distribution(name)
        except importlib.metadata.PackageNotFoundError as exc:
            raise ImportError(
                f"Feishu SDK distribution missing: {name}; install requirements/feishu.txt -c constraints/server.txt"
            ) from exc
        for declared in dist.requires or []:
            req = Requirement(declared)
            if req.marker and not req.marker.evaluate({"extra": ""}):
                continue
            try:
                dependency = importlib.metadata.distribution(req.name)
            except importlib.metadata.PackageNotFoundError as exc:
                raise ImportError(
                    f"Feishu SDK dependency missing: {req.name}; install requirements/feishu.txt -c constraints/server.txt"
                ) from exc
            if req.url or not req.specifier.contains(dependency.version, prereleases=True):
                raise ImportError(
                    f"Feishu SDK dependency mismatch: {req.name}; install requirements/feishu.txt -c constraints/server.txt"
                )
            pending.append(req.name)


def validate_longbridge_sdk(*, repo_root: Path | None = None) -> str:
    """Check pinned Longbridge SDK version and consumer APIs without connecting."""
    try:
        from longbridge.openapi import Config, TradeContext

        pin = expected_longbridge_sdk_version(repo_root=repo_root)
        installed_version = importlib.metadata.version("longbridge")
        if installed_version != pin or not (callable(Config) and callable(TradeContext)):
            raise ImportError(f"incompatible Longbridge SDK (expected {pin}, got {installed_version})")
        return installed_version
    except (ImportError, OSError, importlib.metadata.PackageNotFoundError) as exc:
        raise ImportError(
            "Longbridge SDK unavailable or incompatible; install requirements/longbridge.txt"
        ) from exc


def _inspect_optional_sdk_metadata(plugin_id: str, *, repo_root: Path) -> dict[str, object]:
    """Read-only, zero-import optional SDK readiness inspection for `om plugins list`."""
    item = PLUGINS[plugin_id]
    sdk_req = item.get("sdk_requirement")
    sdk_dist = item.get("sdk_distribution")
    sdk_import = item.get("sdk_import")
    sdk_constraints = item.get("sdk_constraints")
    if not sdk_req or not sdk_dist:
        return {
            "sdk_requirement": None,
            "sdk_constraints": None,
            "sdk_distribution": None,
            "sdk_ready": True,
            "sdk_status": "included",
            "sdk_version": None,
        }
    try:
        installed_version = importlib.metadata.version(sdk_dist)
    except importlib.metadata.PackageNotFoundError:
        installed_version = None
    spec_found = importlib.util.find_spec(sdk_import) is not None if sdk_import else False
    if installed_version is None or not spec_found:
        install_cmd = f"-r {sdk_req}" + (f" -c {sdk_constraints}" if sdk_constraints else "")
        return {
            "sdk_requirement": sdk_req,
            "sdk_constraints": sdk_constraints,
            "sdk_distribution": sdk_dist,
            "sdk_ready": False,
            "sdk_status": "not_installed",
            "sdk_version": installed_version,
            "sdk_hint": f"按需安装可选 SDK：pip install {install_cmd}",
        }
    if plugin_id == "broker-longbridge":
        try:
            expected_pin = expected_longbridge_sdk_version(repo_root=repo_root)
        except (ImportError, OSError):
            expected_pin = None
        if expected_pin is not None and installed_version != expected_pin:
            return {
                "sdk_requirement": sdk_req,
                "sdk_constraints": sdk_constraints,
                "sdk_distribution": sdk_dist,
                "sdk_ready": False,
                "sdk_status": "incompatible",
                "sdk_version": installed_version,
                "sdk_hint": f"需要 longbridge=={expected_pin}，请按 {sdk_req} 安装",
            }
    return {
        "sdk_requirement": sdk_req,
        "sdk_constraints": sdk_constraints,
        "sdk_distribution": sdk_dist,
        "sdk_ready": True,
        "sdk_status": "ready",
        "sdk_version": installed_version,
    }


def validate_plugin_import(plugin_id: str, *, require_optional_sdk: bool = True) -> None:
    """Exercise the same package exports as consumers, with no network or service effects."""
    if not builtin_plugin_available(plugin_id, repo_root=code_root()):
        raise ImportError(f"built-in capability {plugin_id} is unavailable in {code_root()}")
    module = PLUGINS[plugin_id]["module"]
    plugin = importlib.import_module(module)
    package_root = _builtin_package_root(code_root(), module).resolve()
    loaded_file = getattr(plugin, "__file__", None)
    assert loaded_file and Path(loaded_file).resolve().is_relative_to(package_root)
    if plugin_id == "pm":
        assert callable(plugin.PortfolioManagementClient)
    elif plugin_id == "position-advice":
        assert callable(plugin.evaluate_close_advice) and callable(plugin.format_close_advice_reason)
    elif plugin_id == "feishu":
        bot_mod = importlib.import_module(module + ".bot")
        ws_mod = importlib.import_module(module + ".ws_client")
        assert callable(bot_mod.send_message)
        assert callable(ws_mod.start_feishu_ws_client)
        assert Path(bot_mod.__file__).resolve().is_relative_to(package_root)
        assert Path(ws_mod.__file__).resolve().is_relative_to(package_root)
        if require_optional_sdk:
            validate_feishu_sdk()
    elif plugin_id == "wechat":
        ilink_mod = importlib.import_module(module + ".ilink_client")
        assert callable(ilink_mod.WechatClawbotClient)
        assert Path(ilink_mod.__file__).resolve().is_relative_to(package_root)
    elif plugin_id == "market-opend":
        assert callable(plugin.OpenDMarketDataProvider)
        assert callable(plugin.OpenDMarketQuoteAdapter)
        assert callable(plugin.OpenDOptionChainAdapter)
        upgrade_mod = importlib.import_module(module + ".upgrade")
        assert callable(upgrade_mod.run_upgrade)
        assert Path(upgrade_mod.__file__).resolve().is_relative_to(package_root)
    elif plugin_id == "broker-futu":
        assert callable(plugin.resolve_portfolio_provider) and callable(plugin.build_ready_broker_gateway)
    elif plugin_id == "broker-longbridge":
        assert callable(plugin.LongbridgeGateway) and callable(plugin.resolve_portfolio_provider)
        gw_mod = importlib.import_module(module + ".gateway")
        pc_mod = importlib.import_module(module + ".portfolio_context")
        assert callable(gw_mod.LongbridgeGateway) and callable(pc_mod.fetch_longbridge_portfolio_context)
        assert Path(gw_mod.__file__).resolve().is_relative_to(package_root)
        assert Path(pc_mod.__file__).resolve().is_relative_to(package_root)
        if require_optional_sdk:
            validate_longbridge_sdk()


def list_plugins(*, repo_root: Path | None = None) -> dict:
    """Read-only inspection of built-in capabilities, optional SDK readiness, and residual distributions."""
    root = Path(repo_root or code_root()).resolve()
    version_path = root / "VERSION"
    om_version = version_path.read_text(encoding="utf-8").strip()
    catalog = release_plugin_catalog(root) or PLUGINS
    rows = []
    for key, item in catalog.items():
        available = builtin_plugin_available(key, repo_root=root)
        sdk_info = _inspect_optional_sdk_metadata(key, repo_root=root) if key in PLUGINS else {}
        row = {
            "id": key,
            "delivery": "builtin",
            "builtin": True,
            "kind": item.get("kind"),
            "distribution": item["distribution"],
            "module": item["module"],
            "installable": False,
            "installed": available,
            "version": om_version if available else None,
            "compatible": available,
            "available": available,
            "source": "builtin" if available else None,
            "status": "builtin" if available else "invalid",
            **sdk_info,
        }
        if not available:
            row["reason"] = f"built-in capability {key} is missing or escaped from {root}"
        rows.append(row)

    retired = detect_retired_plugin_distributions()
    warnings: list[str] = []
    if retired:
        names = ", ".join(f"{entry['distribution']}=={entry['version']}" for entry in retired)
        warnings.append(
            f"检测到已退役的外置插件残留分发：{names}。请在新环境中卸载旧包或重建 .venv，避免干扰诊断。"
        )

    return {
        "ok": all(row["status"] != "invalid" for row in rows),
        "om_version": om_version,
        "repo_root": str(root),
        "plugins": rows,
        "retired_distributions": retired,
        "warnings": warnings,
        "note": "全部官方能力均已内置随 OM 安装升级，无需独立安装/卸载；可选 SDK（飞书长连接 lark-oapi、长桥 longbridge）按有效配置按需安装，未安装不影响内置能力状态，功能启用由各业务模块配置独立控制",
    }
