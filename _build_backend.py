"""In-tree PEP 517 backend for Vardnox's pure-Python package.

The base install uses only the standard library, so installing from a checkout must
not require downloading build tools. This backend declares no build requirements.
"""

from __future__ import annotations

import base64
import hashlib
import tomllib
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent

WHEEL_METADATA = (
    "Wheel-Version: 1.0\n"
    "Generator: vardnox-build-backend\n"
    "Root-Is-Purelib: true\n"
    "Tag: py3-none-any\n"
).encode("utf-8")


def _load_project() -> dict:
    data = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    return data["project"]


def _normalized_name(name: str) -> str:
    return name.replace("-", "_").replace(".", "_")


def _dist_info(project: dict) -> str:
    return f"{_normalized_name(project['name'])}-{project['version']}.dist-info"


def _license_file(project: dict) -> Path | None:
    spec = project.get("license")
    if isinstance(spec, dict) and isinstance(spec.get("file"), str):
        path = ROOT / spec["file"]
        if path.is_file():
            return path
    return None


def _metadata(project: dict) -> bytes:
    lines = [
        "Metadata-Version: 2.1",
        f"Name: {project['name']}",
        f"Version: {project['version']}",
        f"Summary: {project['description']}",
        f"Requires-Python: {project['requires-python']}",
    ]
    for extra, requirements in project.get("optional-dependencies", {}).items():
        lines.append(f"Provides-Extra: {extra}")
        for requirement in requirements:
            lines.append(f'Requires-Dist: {requirement}; extra == "{extra}"')
    license_path = _license_file(project)
    if license_path is not None:
        first_line = next(
            (line.strip() for line in license_path.read_text(encoding="utf-8").splitlines() if line.strip()),
            "",
        )
        if first_line:
            lines.append(f"License: {first_line}")
    lines.append("Description-Content-Type: text/markdown")
    lines.append("")
    readme = project.get("readme")
    if isinstance(readme, str) and (ROOT / readme).is_file():
        lines.append((ROOT / readme).read_text(encoding="utf-8"))
    return ("\n".join(lines) + "\n").encode("utf-8")


def _entry_points(project: dict) -> bytes | None:
    scripts = project.get("scripts") or {}
    if not scripts:
        return None
    lines = ["[console_scripts]"]
    lines.extend(f"{name} = {target}" for name, target in sorted(scripts.items()))
    return ("\n".join(lines) + "\n").encode("utf-8")


def _dist_info_files(project: dict) -> dict[str, bytes]:
    dist_info = _dist_info(project)
    files = {
        f"{dist_info}/METADATA": _metadata(project),
        f"{dist_info}/WHEEL": WHEEL_METADATA,
    }
    entry_points = _entry_points(project)
    if entry_points is not None:
        files[f"{dist_info}/entry_points.txt"] = entry_points
    license_path = _license_file(project)
    if license_path is not None:
        files[f"{dist_info}/LICENSE"] = license_path.read_bytes()
    return files


def _package_files() -> dict[str, bytes]:
    files = {}
    for path in sorted((ROOT / "vardnox").rglob("*")):
        if not path.is_file():
            continue
        relative = path.relative_to(ROOT)
        if "__pycache__" in relative.parts or path.suffix in (".pyc", ".pyo"):
            continue
        files[relative.as_posix()] = path.read_bytes()
    return files


def _zip_info(path: str) -> zipfile.ZipInfo:
    info = zipfile.ZipInfo(path, date_time=(1980, 1, 1, 0, 0, 0))
    info.compress_type = zipfile.ZIP_DEFLATED
    info.external_attr = 0o644 << 16
    return info


def _record_line(path: str, data: bytes) -> str:
    digest = base64.urlsafe_b64encode(hashlib.sha256(data).digest()).rstrip(b"=").decode("ascii")
    return f"{path},sha256={digest},{len(data)}"


def _write_wheel(wheel_directory: str, files: dict[str, bytes]) -> str:
    project = _load_project()
    filename = f"{_normalized_name(project['name'])}-{project['version']}-py3-none-any.whl"
    record_path = f"{_dist_info(project)}/RECORD"
    records = []
    with zipfile.ZipFile(Path(wheel_directory) / filename, "w", zipfile.ZIP_DEFLATED) as archive:
        for path, data in sorted(files.items()):
            archive.writestr(_zip_info(path), data)
            records.append(_record_line(path, data))
        records.append(f"{record_path},,")
        archive.writestr(_zip_info(record_path), ("\n".join(records) + "\n").encode("utf-8"))
    return filename


def get_requires_for_build_wheel(config_settings=None) -> list[str]:
    return []


def get_requires_for_build_editable(config_settings=None) -> list[str]:
    return []


def prepare_metadata_for_build_wheel(metadata_directory: str, config_settings=None) -> str:
    project = _load_project()
    for path, data in _dist_info_files(project).items():
        destination = Path(metadata_directory) / path
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_bytes(data)
    return _dist_info(project)


def build_wheel(wheel_directory: str, config_settings=None, metadata_directory=None) -> str:
    project = _load_project()
    files = _package_files()
    if (config_settings or {}).get("edition") == "dot":
        core = {"__init__", "errors", "governance", "memory", "outbox", "policy",
                "schedule", "service_state", "state"}
        keep = {"vardnox/" + name + ".py" for name in (
            "__init__", "__main__", "home", "slack", "editions/__init__", "editions/app_server")}
        keep.update("vardnox/core/" + name + ".py" for name in core)
        files = {k: v for k, v in files.items() if k in keep or k.startswith("vardnox/dot/")}
        # Reuse the entrypoint and handlers without shipping legacy CLI commands.
        files["vardnox/core/gateway.py"] = b"from ..dot.cli import cli\n"
    files.update(_dist_info_files(project))
    return _write_wheel(wheel_directory, files)


def prepare_metadata_for_build_editable(metadata_directory: str, config_settings=None) -> str:
    return prepare_metadata_for_build_wheel(metadata_directory, config_settings)


def build_editable(wheel_directory: str, config_settings=None, metadata_directory=None) -> str:
    project = _load_project()
    files = {"vardnox.pth": (str(ROOT) + "\n").encode("utf-8")}
    files.update(_dist_info_files(project))
    return _write_wheel(wheel_directory, files)
