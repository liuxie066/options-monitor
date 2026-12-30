"""Build and validate the fixed official plugin Release assets; never publish/install."""
from __future__ import annotations

import base64
import csv
from email.parser import BytesParser, Parser
import hashlib
import io
import json
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import tomllib
from zipfile import BadZipFile, ZipFile
import zlib

from src.application.plugin_runtime import PLUGINS, builtin_plugin_ids

REPOSITORY = "liuxie066/options-monitor"
CATALOG = "om-plugins.json"
NOTES = "om-plugins.md"
MAX_WHEEL_MEMBERS = 1000
MAX_WHEEL_BYTES = 20 * 1024 * 1024
OFFICIAL_PLUGINS = tuple(
    (key, item["distribution"], item["module"], item["source"])
    for key, item in PLUGINS.items()
    if item.get("delivery", "external") != "builtin"
)
_DEPENDENCIES = {
    key: list(item["dependencies"])
    for key, item in PLUGINS.items()
    if item.get("delivery", "external") != "builtin" and item.get("dependencies")
}


def _package_version(version: str) -> str:
    # OM uses SemVer; wheel metadata uses PEP 440 for supported prereleases.
    match = re.fullmatch(r"((?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*))(?:-(alpha|beta|rc)[.-]?([0-9]+))?", version)
    if not match:
        raise ValueError("plugin release requires a Python-compatible OM version")
    core, pre, number = match.groups()
    return core + ({"alpha": "a", "beta": "b", "rc": "rc"}[pre] + str(int(number)) if pre else "")


def _asset(distribution: str, version: str) -> str:
    return f"{distribution.replace('-', '_')}-{version}-py3-none-any.whl"


def _validate_entry(entry: dict, version: str) -> None:
    if not isinstance(entry, dict):
        raise ValueError("invalid plugin catalog entry")
    identity = (entry.get("id"), entry.get("distribution"), entry.get("module"))
    if identity not in [p[:3] for p in OFFICIAL_PLUGINS]:
        raise ValueError("unknown official plugin identity")
    if (not isinstance(version, str) or not re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+(?:(?:a|b|rc)[0-9]+)?", version)
            or entry.get("version") != version or entry.get("requires_python") != ">=3.12"
            or entry.get("asset") != _asset(entry["distribution"], version)
            or not isinstance(entry.get("sha256"), str)
            or not re.fullmatch(r"[0-9a-f]{64}", entry["sha256"])
            or type(entry.get("size")) is not int or entry["size"] <= 0):
        raise ValueError("invalid plugin version, compatibility or asset identity")


def validate_catalog(data, *, om_version: str, allow_additional: bool = False) -> dict:
    """Validate the official catalog against the exact host OM version, without I/O.

    ``allow_additional`` lets an older host accept a catalog published by a
    newer release that added official plugins it does not know yet. Known
    entries are still fully validated and must all be present; unknown entries
    are dropped from the returned catalog. Publication stays strict so a
    release cannot silently ship an unregistered plugin.
    """
    version = _package_version(om_version)
    if (not isinstance(data, dict) or type(data.get("schema_version")) is not int
            or data["schema_version"] != 1 or data.get("repository") != REPOSITORY
            or data.get("om_version") != om_version or data.get("tag") != f"v{om_version}"
            or not isinstance(data.get("commit"), str)
            or not re.fullmatch(r"[0-9a-f]{40}", data["commit"])):
        raise ValueError("invalid official plugin catalog identity or OM version mismatch")
    entries = data.get("plugins")
    if not isinstance(entries, list):
        raise ValueError("catalog must contain exactly the official plugins")
    filtered = False
    if allow_additional:
        if any(not isinstance(entry, dict) or not isinstance(entry.get("id"), str) for entry in entries):
            raise ValueError("invalid plugin catalog entry")
        ids = [entry["id"] for entry in entries]
        if len(set(ids)) != len(ids):
            raise ValueError("duplicate or missing official plugin")
        known = {p[0] for p in OFFICIAL_PLUGINS}
        if not known <= set(ids):
            raise ValueError("duplicate or missing official plugin")
        entries = [entry for entry in entries if entry["id"] in known]
        filtered = True
    elif len(entries) != len(OFFICIAL_PLUGINS):
        raise ValueError("catalog must contain exactly the official plugins")
    for entry in entries:
        _validate_entry(entry, version)
    if {e["id"] for e in entries} != {p[0] for p in OFFICIAL_PLUGINS}:
        raise ValueError("duplicate or missing official plugin")
    return {**data, "plugins": entries} if filtered else data


def _digest(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def _validate_wheel_and_metadata(path: Path, entry: dict):
    """Validate wheel integrity and return parsed UTF-8 METADATA message."""
    _validate_entry(entry, entry.get("version") if isinstance(entry, dict) else None)
    if sys.version_info < (3, 12):
        raise ValueError("official plugins require Python >=3.12")
    if (path.name != entry["asset"] or path.is_symlink() or not path.is_file()
            or path.stat().st_size != entry["size"] or _digest(path) != entry["sha256"]):
        raise ValueError("plugin wheel asset, size or sha256 mismatch")
    module = entry["module"]
    dist_info = f"{entry['distribution'].replace('-', '_')}-{entry['version']}.dist-info"
    try:
        with ZipFile(path) as wheel:
            members = wheel.infolist()
            if (len(members) > MAX_WHEEL_MEMBERS
                    or sum(m.file_size for m in members) > MAX_WHEEL_BYTES):
                raise ValueError("plugin wheel exceeds member or uncompressed size limit")
            files = {}
            seen = set()
            for member in members:
                name = member.filename
                parts = PurePosixPath(name).parts
                mode = member.external_attr >> 16
                if (name in seen or not parts or "\\" in name or name.startswith("/")
                        or any(p in {"", ".", ".."} for p in name.rstrip("/").split("/"))
                        or not re.fullmatch(r"[A-Za-z0-9_./+-]+", name)
                        or stat.S_IFMT(mode) not in {0, stat.S_IFREG, stat.S_IFDIR}
                        or (stat.S_ISDIR(mode) and not member.is_dir())
                        or member.flag_bits & 1):
                    raise ValueError("unsafe or duplicate plugin wheel member")
                seen.add(name)
                if parts[0] not in {module, dist_info}:
                    raise ValueError("plugin wheel member outside its package")
                if member.is_dir():
                    continue
                if parts[0] == module:
                    if (not name.endswith(".py") or "__pycache__" in parts
                            or any(not p.isidentifier() for p in parts[1:-1])
                            or not PurePosixPath(name).stem.isidentifier()):
                        raise ValueError("plugin wheel must contain only Python package code")
                elif (parts[1:] not in [("METADATA",), ("WHEEL",), ("RECORD",), ("top_level.txt",)]
                      and not (len(parts) >= 3 and parts[1] == "licenses")):
                    raise ValueError("unsupported plugin wheel metadata member")
                files[name] = wheel.read(member)
            if f"{module}/__init__.py" not in files:
                raise ValueError("plugin wheel package is missing")
            metadata = Parser().parsestr(files[f"{dist_info}/METADATA"].decode("utf-8"))
            headers = BytesParser().parsebytes(files[f"{dist_info}/WHEEL"])
            normalized_name = re.sub(r"[-_.]+", "-", metadata.get("Name", "")).lower()
            if (len(metadata.get_all("Name", [])) != 1 or normalized_name != entry["distribution"]
                    or metadata.get_all("Version") != [entry["version"]]
                    or metadata.get_all("Requires-Python") != [entry["requires_python"]]
                    or metadata.get_all("Requires-Dist", []) != _DEPENDENCIES.get(entry["id"], [])
                    or metadata.get_all("Provides-Extra")):
                raise ValueError("plugin wheel metadata or dependency mismatch")
            content_types = metadata.get_all("Description-Content-Type", [])
            if len(content_types) > 1:
                raise ValueError("plugin wheel metadata has duplicate Description-Content-Type")
            if content_types:
                payload = metadata.get_payload()
                if not isinstance(payload, str) or not payload.strip():
                    raise ValueError("plugin wheel metadata description body is empty")
            if (headers.get_all("Wheel-Version") != ["1.0"]
                    or headers.get_all("Root-Is-Purelib") != ["true"]
                    or headers.get_all("Tag") != ["py3-none-any"]):
                raise ValueError("plugin wheel must be purelib py3-none-any")
            record_name = f"{dist_info}/RECORD"
            records = list(csv.reader(io.StringIO(files[record_name].decode("utf-8"))))
            if any(len(r) != 3 for r in records) or len({r[0] for r in records}) != len(records):
                raise ValueError("invalid plugin wheel RECORD")
            if {r[0] for r in records} != set(files):
                raise ValueError("plugin wheel RECORD inventory mismatch")
            for name, digest, size in records:
                if name == record_name:
                    expected = ("", "")
                else:
                    encoded = base64.urlsafe_b64encode(hashlib.sha256(files[name]).digest()).rstrip(b"=").decode()
                    expected = ("sha256=" + encoded, str(len(files[name])))
                if (digest, size) != expected:
                    raise ValueError("plugin wheel RECORD digest mismatch")
            return metadata
    except (BadZipFile, KeyError, UnicodeError, csv.Error, OSError, EOFError, NotImplementedError, zlib.error) as exc:
        raise ValueError("invalid plugin wheel content") from exc


def validate_wheel(path: Path, entry: dict) -> None:
    """Validate bytes, metadata, purelib and safe package members without extracting/importing."""
    _validate_wheel_and_metadata(path, entry)


def compatibility_notes(catalog: dict) -> str:
    count = len(catalog["plugins"])
    builtin_names = ", ".join(f"`{name}`" for name in builtin_plugin_ids())
    builtin_note = (
        f"Built-in capabilities ({builtin_names}) ship directly with OM and publish no separate wheel.\n\n"
        if builtin_names
        else ""
    )
    return (f"# Official plugins for options-monitor {catalog['om_version']}\n\n"
            f"Requires exactly OM {catalog['om_version']} (tag `{catalog['tag']}`, "
            f"commit `{catalog['commit']}`) and Python >=3.12.\n"
            f"{count} pure Python wheels (`py3-none-any`). Feishu declares `lark-oapi`; "
            "the other packages declare no dependencies. Provider packages reuse the runtime Futu SDK; "
            "broker-longbridge requires the separately installed SDK from requirements/longbridge.txt. "
            "Install only with the matching OM release; other OM versions are incompatible.\n\n"
            + builtin_note
            + "Official Release wheel versions follow OM VERSION. Source/pip packages may retain "
            "their own project version (currently 0.1.0); that source version is distinct from "
            "these official Release wheels and is not their compatibility identity.\n\n"
            + "\n".join(f"- `{e['id']}`: `{e['asset']}` (SHA-256 `{e['sha256']}`)" for e in catalog["plugins"])
            + "\n")


def verify_publication(directory: Path, *, tag: str, commit: str | None = None) -> dict:
    """Read back a local publication set; verify catalog, wheels and compatibility notes."""
    if not isinstance(tag, str) or not tag.startswith("v"):
        raise ValueError("invalid plugin publication tag")
    try:
        catalog = validate_catalog(json.loads((directory / CATALOG).read_text()), om_version=tag[1:])
        if commit is not None and catalog["commit"] != commit:
            raise ValueError("plugin publication commit mismatch")
        if {p.name for p in directory.glob("*.whl")} != {e["asset"] for e in catalog["plugins"]}:
            raise ValueError("plugin publication must contain exactly the official wheels")
        for entry in catalog["plugins"]:
            validate_wheel(directory / entry["asset"], entry)
        if (directory / NOTES).read_text() != compatibility_notes(catalog):
            raise ValueError("plugin compatibility notes mismatch")
        return catalog
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise ValueError("plugin publication missing or unreadable") from exc


def _resolve_readme_file(plugin_root: Path, raw_path: object) -> tuple[Path, str]:
    if (not isinstance(raw_path, str) or not raw_path or raw_path != raw_path.strip()
            or "\x00" in raw_path or "\\" in raw_path or raw_path.startswith("/")):
        raise ValueError("plugin readme path must be a relative path inside plugin source")
    parts = raw_path.split("/")
    if any(part in {"", ".", ".."} for part in parts) or parts == ["pyproject.toml"]:
        raise ValueError("plugin readme path must stay inside plugin source")
    rel = Path(*parts)
    if rel.is_absolute() or rel.drive or plugin_root.is_symlink() or not plugin_root.is_dir():
        raise ValueError("plugin readme path must stay inside plugin source")
    root = plugin_root.resolve()
    current = root
    for idx, part in enumerate(parts):
        current = current / part
        if current.is_symlink():
            raise ValueError("plugin readme path must not traverse or target a symlink")
        if idx < len(parts) - 1:
            if not current.is_dir():
                raise ValueError("plugin readme directory is missing")
        elif not current.is_file():
            raise ValueError("plugin readme file is missing")
    resolved = current.resolve()
    if resolved == root or not resolved.is_relative_to(root):
        raise ValueError("plugin readme path escapes plugin source directory")
    try:
        text = resolved.read_text(encoding="utf-8")
    except (OSError, UnicodeError) as exc:
        raise ValueError("plugin readme must be readable UTF-8") from exc
    if not text.strip():
        raise ValueError("plugin readme file must be non-empty")
    return rel, text


def _resolve_plugin_readme(plugin_root: Path, readme: object) -> tuple[Path | None, str, str | None, bool] | None:
    if readme is None:
        return None
    if isinstance(readme, str):
        rel, text = _resolve_readme_file(plugin_root, readme)
        media_type = {".md": "text/markdown", ".rst": "text/x-rst"}.get(rel.suffix.lower())
        return rel, text, media_type, False
    if isinstance(readme, dict):
        has_file, has_text = "file" in readme, "text" in readme
        if has_file == has_text:
            raise ValueError("plugin project.readme table must declare exactly one of file or text")
        raw_ct = readme.get("content-type")
        if has_file:
            rel, text = _resolve_readme_file(plugin_root, readme["file"])
            if raw_ct is None:
                if rel.suffix.lower() == ".md":
                    return rel, text, "text/markdown", True
                raise ValueError("plugin project.readme table requires content-type for non-markdown files")
            if not isinstance(raw_ct, str) or not raw_ct.strip():
                raise ValueError("plugin project.readme table requires content-type")
            return rel, text, raw_ct.split(";", 1)[0].strip().lower(), False
        if not isinstance(raw_ct, str) or not raw_ct.strip():
            raise ValueError("plugin project.readme table requires content-type")
        inline_text = readme["text"]
        if not isinstance(inline_text, str) or not inline_text.strip():
            raise ValueError("plugin project.readme text must be non-empty")
        return None, inline_text, raw_ct.split(";", 1)[0].strip().lower(), False
    raise ValueError("plugin project.readme must be a string path or table")


def _stage_markdown_readme_content_type(pyproject_text: str, rel: Path) -> str:
    orig_doc = tomllib.loads(pyproject_text)
    expected_doc = dict(orig_doc)
    expected_project = dict(orig_doc["project"])
    expected_project["readme"] = {**orig_doc["project"]["readme"], "content-type": "text/markdown"}
    expected_doc["project"] = expected_project

    lines = pyproject_text.splitlines(keepends=True)
    candidates: list[str] = []
    for idx, line in enumerate(lines):
        newline = "\r\n" if line.endswith("\r\n") else "\n"
        if re.match(r'^\s*(?:["\']?project["\']?\s*\.\s*)?["\']?readme["\']?\s*=\s*\{', line):
            open_idx = line.find("{")
            for pos in range(open_idx + 1, len(line)):
                if line[pos] == "}":
                    before = line[:pos].rstrip()
                    patched = f'{before}, content-type = "text/markdown" {line[pos:]}'
                    candidates.append("".join([*lines[:idx], patched, *lines[idx + 1:]]))
        elif re.match(r'^\s*\[\s*["\']?project["\']?\s*\.\s*["\']?readme["\']?\s*\]', line):
            head_line = line if line.endswith(("\n", "\r")) else line + newline
            inserted = head_line + f'content-type = "text/markdown"{newline}'
            candidates.append("".join([*lines[:idx], inserted, *lines[idx + 1:]]))
        else:
            dotted = re.match(
                r'^(\s*(?:["\']?project["\']?\s*\.\s*)?["\']?readme["\']?)\s*\.\s*["\']?file["\']?\s*=',
                line,
            )
            if dotted is not None:
                file_line = line if line.endswith(("\n", "\r")) else line + newline
                inserted = file_line + f'{dotted.group(1)}.content-type = "text/markdown"{newline}'
                candidates.append("".join([*lines[:idx], inserted, *lines[idx + 1:]]))

    accepted: list[str] = []
    for candidate in candidates:
        try:
            staged_doc = tomllib.loads(candidate)
        except tomllib.TOMLDecodeError:
            continue
        if staged_doc == expected_doc and staged_doc["project"]["readme"].get("file") == rel.as_posix():
            accepted.append(candidate)
    if len(accepted) != 1:
        raise ValueError("plugin project.readme table could not be staged with markdown content-type")
    return accepted[0]


def _validate_built_wheel_readme(metadata, *, expected_media_type: str | None, expected_text: str) -> None:
    content_types = metadata.get_all("Description-Content-Type", [])
    if len(content_types) != 1:
        raise ValueError("plugin wheel metadata missing Description-Content-Type for declared readme")
    actual_media_type = content_types[0].split(";", 1)[0].strip().lower()
    if expected_media_type is not None and actual_media_type != expected_media_type:
        raise ValueError("plugin wheel metadata Description-Content-Type mismatch")
    payload = metadata.get_payload()
    if not isinstance(payload, str) or not payload.strip():
        raise ValueError("plugin wheel metadata description body is empty")
    if payload.replace("\r\n", "\n").strip() != expected_text.replace("\r\n", "\n").strip():
        raise ValueError("plugin wheel metadata description body does not match declared readme")


def build(*, source: Path, output: Path) -> dict:
    """Build in disposable source copies with pip's default build isolation."""
    om_version = (source / "VERSION").read_text().strip()
    version = _package_version(om_version)
    commit = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=source, text=True, timeout=30).strip()
    catalog = {"schema_version": 1, "repository": REPOSITORY, "om_version": om_version,
               "tag": f"v{om_version}", "commit": commit, "plugins": []}
    if output.exists() and any(output.iterdir()):
        raise ValueError("plugin output directory must be empty")
    source_root = source.resolve()
    plugins_root = source_root / "plugins"
    if plugins_root.is_symlink() or not plugins_root.is_dir():
        raise ValueError("plugin source directory must not be a symlink")
    with tempfile.TemporaryDirectory(prefix="om-plugin-build-") as temporary:
        staging = Path(temporary)
        wheels = staging / "wheels"
        wheels.mkdir()
        env = dict(os.environ, PIP_DISABLE_PIP_VERSION_CHECK="1", PYTHONNOUSERSITE="1",
                   PYTHONDONTWRITEBYTECODE="1", PIP_CACHE_DIR=str(staging / "pip-cache"),
                   TMPDIR=str(staging))
        for key in ("PYTHONPATH", "PYTHONHOME", "PIP_TARGET", "PIP_PREFIX", "PIP_USER", "PIP_NO_BUILD_ISOLATION"):
            env.pop(key, None)
        for plugin_id, distribution, module, folder in OFFICIAL_PLUGINS:
            original = plugins_root
            for part in Path(folder).parts:
                original = original / part
                if original.is_symlink() or not original.is_dir():
                    raise ValueError("plugin source directory must not be a symlink")
            if not original.resolve().is_relative_to(source_root):
                raise ValueError("plugin source directory escapes source root")
            pyproject_path = original / "pyproject.toml"
            if pyproject_path.is_symlink() or not pyproject_path.is_file():
                raise ValueError("plugin pyproject.toml must not be a symlink")
            package = staging / folder
            package.mkdir()
            text = pyproject_path.read_text()
            project = tomllib.loads(text)["project"]
            if (project["name"] != distribution or project["requires-python"] != ">=3.12"
                    or project.get("dependencies") != _DEPENDENCIES.get(plugin_id, [])
                    or project.get("optional-dependencies")):
                raise ValueError("plugin source metadata differs from official contract")
            readme_spec = _resolve_plugin_readme(original, project.get("readme"))
            text, count = re.subn(r'(?m)^version\s*=\s*"[^"]+"\s*$', f'version = "{version}"', text)
            if count != 1 or tomllib.loads(text)["project"]["version"] != version:
                raise ValueError("plugin source must have one static project version")
            if readme_spec is not None and readme_spec[3] and readme_spec[0] is not None:
                text = _stage_markdown_readme_content_type(text, readme_spec[0])
            (package / "pyproject.toml").write_text(text)
            shutil.copytree(original / "src", package / "src", ignore=shutil.ignore_patterns("__pycache__", "*.pyc", "*.egg-info"))
            if readme_spec is not None and readme_spec[0] is not None:
                staged_readme = package / readme_spec[0]
                staged_readme.parent.mkdir(parents=True, exist_ok=True)
                staged_readme.write_text(readme_spec[1], encoding="utf-8")
            subprocess.run([sys.executable, "-m", "pip", "wheel", "--no-deps", "--wheel-dir", str(wheels), str(package)],
                           check=True, cwd=staging, env=env, timeout=300)
            path = wheels / _asset(distribution, version)
            entry = dict(id=plugin_id, distribution=distribution, module=module, version=version,
                         requires_python=">=3.12", asset=path.name, sha256=_digest(path), size=path.stat().st_size)
            metadata = _validate_wheel_and_metadata(path, entry)
            if readme_spec is not None:
                _validate_built_wheel_readme(
                    metadata,
                    expected_media_type=readme_spec[2],
                    expected_text=readme_spec[1],
                )
            catalog["plugins"].append(entry)
        validate_catalog(catalog, om_version=om_version)
        (wheels / CATALOG).write_text(json.dumps(catalog, indent=2) + "\n")
        (wheels / NOTES).write_text(compatibility_notes(catalog))
        verify_publication(wheels, tag=catalog["tag"], commit=commit)
        output.mkdir(parents=True, exist_ok=True)
        for path in wheels.iterdir():
            shutil.copy2(path, output / path.name)
    return verify_publication(output, tag=catalog["tag"], commit=commit)
