"""Validate and resolve dataset configuration.

Version: 0.1.0
Source base commit: e20f2e00655d515b4c7f1f239f46a35a48826154
Issued: 2026-12-10T18:13:58+02:00
Changes: Strict JSON settings, recursive layout rules, and reproducible path overrides.
"""

from dataclasses import dataclass
import hashlib
import json
from pathlib import Path
import re


class ConfigError(ValueError):
    """A configuration cannot be used safely."""


def _object(value: object, name: str) -> dict[str, object]:
    if not isinstance(value, dict) or not all(isinstance(k, str) for k in value):
        raise ConfigError(f"{name} must be a JSON object.")
    return dict(value)


def _unique_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise ConfigError(f"Duplicate configuration key: {key}")
        result[key] = value
    return result


def _keys(data: dict[str, object], allowed: set[str], name: str) -> None:
    unexpected = set(data) - allowed
    if unexpected:
        raise ConfigError(f"Unknown settings in {name}: {', '.join(sorted(unexpected))}")


def _text(value: object, name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ConfigError(f"{name} must be configured as a non-empty string.")
    return value


def _boolean(value: object, name: str) -> bool:
    if not isinstance(value, bool):
        raise ConfigError(f"{name} must be true or false.")
    return value


def _integers(value: object, allowed: set[int], name: str) -> tuple[int, ...]:
    if not isinstance(value, list) or not value:
        raise ConfigError(f"{name} must be a non-empty list.")
    if any(type(item) is not int or item not in allowed for item in value):
        raise ConfigError(f"{name} must contain only {sorted(allowed)}.")
    if len(set(value)) != len(value):
        raise ConfigError(f"{name} contains duplicate values.")
    return tuple(value)


def _pattern(value: object, name: str, group: str | None = None) -> str:
    text = _text(value, name)
    try:
        compiled = re.compile(text, re.IGNORECASE)
    except re.error as exc:
        raise ConfigError(f"Invalid {name}: {exc}") from exc
    if group is not None and group not in compiled.groupindex:
        raise ConfigError(f"{name} must contain a named group '(?P<{group}>...)'.")
    return text


def _path(value: object, base: Path, name: str) -> Path:
    path = Path(_text(value, name)).expanduser()
    return (path if path.is_absolute() else base / path).resolve()


@dataclass(frozen=True)
class Config:
    config_path: Path
    input_sha256: str
    dataset_root: Path
    class_folders: dict[str, str]
    integration_time_pattern: str
    integration_time_unit: str
    sequence_path_pattern: str
    frame_pattern: str
    require_contiguous_frames: bool
    expected_size: tuple[int, int] | None
    allowed_bit_depths: tuple[int, ...]
    allowed_color_types: tuple[int, ...]
    hash_files: bool
    results_root: Path
    run_name: str

    def as_dict(self) -> dict[str, object]:
        return {
            "schema_version": 1,
            "dataset": {
                "root": str(self.dataset_root),
                "class_folders": dict(self.class_folders),
                "integration_time_pattern": self.integration_time_pattern,
                "integration_time_unit": self.integration_time_unit,
                "sequence_path_pattern": self.sequence_path_pattern,
                "frame_pattern": self.frame_pattern,
                "require_contiguous_frames": self.require_contiguous_frames,
                "expected_size": list(self.expected_size) if self.expected_size else None,
                "allowed_bit_depths": list(self.allowed_bit_depths),
                "allowed_color_types": list(self.allowed_color_types),
                "hash_files": self.hash_files,
            },
            "output": {"root": str(self.results_root), "run_name": self.run_name},
        }


def load_config(
    path: Path,
    dataset_root: str | None = None,
    results_root: str | None = None,
) -> Config:
    path = path.expanduser().resolve()
    raw = path.read_bytes()
    try:
        data = _object(
            json.loads(raw.decode("utf-8-sig"), object_pairs_hook=_unique_object),
            "configuration",
        )
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ConfigError(f"Cannot read JSON configuration {path}: {exc}") from exc
    _keys(data, {"schema_version", "metadata", "dataset", "output"}, "configuration")
    if type(data.get("schema_version")) is not int or data["schema_version"] != 1:
        raise ConfigError("schema_version must be 1.")
    if "metadata" in data:
        _object(data["metadata"], "metadata")
    dataset = _object(data.get("dataset"), "dataset")
    output = _object(data.get("output", {}), "output")
    _keys(
        dataset,
        {
            "root", "class_folders", "integration_time_pattern", "integration_time_unit",
            "sequence_path_pattern", "frame_pattern", "require_contiguous_frames",
            "expected_size", "allowed_bit_depths", "allowed_color_types", "hash_files",
        },
        "dataset",
    )
    _keys(output, {"root", "run_name"}, "output")
    root = _path(
        dataset_root if dataset_root is not None else dataset.get("root"),
        path.parent,
        "dataset.root",
    )
    destination = _path(
        results_root if results_root is not None else output.get("root", str(Path("..") / "results")),
        path.parent,
        "output.root",
    )
    if destination.is_relative_to(root):
        raise ConfigError("output.root must be outside dataset.root.")

    mapping = _object(dataset.get("class_folders", {"A": "A", "B": "B", "X": "X"}), "class_folders")
    classes: dict[str, str] = {}
    seen: set[str] = set()
    for folder, label in mapping.items():
        if not folder or folder in {".", ".."} or any(c in folder for c in "/\\"):
            raise ConfigError("class_folders keys must be single folder names.")
        if folder.casefold() in seen:
            raise ConfigError(f"Ambiguous case-insensitive class folder: {folder}")
        seen.add(folder.casefold())
        classes[folder] = _text(label, f"class_folders.{folder}")
    if not classes:
        raise ConfigError("class_folders cannot be empty.")

    size = dataset.get("expected_size")
    if size is not None and (
        not isinstance(size, list) or len(size) != 2
        or any(type(n) is not int or n <= 0 for n in size)
    ):
        raise ConfigError("expected_size must be null or [width, height] with positive integers.")
    expected_size = (size[0], size[1]) if isinstance(size, list) else None
    name = _text(output.get("run_name", "dataset-index"), "output.run_name")
    if re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}", name) is None:
        raise ConfigError("output.run_name must be a short name using letters, digits, '-' or '_'.")

    return Config(
        config_path=path,
        input_sha256=hashlib.sha256(raw).hexdigest(),
        dataset_root=root,
        class_folders=classes,
        integration_time_pattern=_pattern(
            dataset.get("integration_time_pattern"), "integration_time_pattern", "value"
        ),
        integration_time_unit=_text(dataset.get("integration_time_unit"), "integration_time_unit"),
        sequence_path_pattern=_pattern(dataset.get("sequence_path_pattern", ".*"), "sequence_path_pattern"),
        frame_pattern=_pattern(
            dataset.get("frame_pattern", r"^(?:frame[_-]?)?(?P<index>[0-9]+)\.png$"),
            "frame_pattern", "index",
        ),
        require_contiguous_frames=_boolean(
            dataset.get("require_contiguous_frames", True), "require_contiguous_frames"
        ),
        expected_size=expected_size,
        allowed_bit_depths=_integers(dataset.get("allowed_bit_depths", [8, 16]), {1, 2, 4, 8, 16}, "allowed_bit_depths"),
        allowed_color_types=_integers(dataset.get("allowed_color_types", [0]), {0, 2, 3, 4, 6}, "allowed_color_types"),
        hash_files=_boolean(dataset.get("hash_files", True), "hash_files"),
        results_root=destination,
        run_name=name,
    )
