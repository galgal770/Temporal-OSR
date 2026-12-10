"""Discover and validate PNG sequences without assuming fixed directory depth.

Version: 0.1.1
Source base commit: b880138928a3172d9325ddc2f6329045c2ff577f
Issued: 2026-12-10T18:46:17+02:00
Changes: Preserve symlink/junction rejection without Python 3.12-only pathlib APIs.
"""

from dataclasses import asdict, dataclass, field
from decimal import Decimal, InvalidOperation
import hashlib
import json
import logging
import os
from pathlib import Path
import re
import stat
import struct
from typing import Literal
import warnings

from PIL import Image, UnidentifiedImageError

from .config import Config


def sha256_file(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def json_fingerprint(value: object) -> str:
    encoded = json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


@dataclass(frozen=True)
class Issue:
    severity: Literal["error", "warning"]
    code: str
    path: str
    message: str


@dataclass(frozen=True)
class Frame:
    index: int
    path: str
    width: int
    height: int
    bit_depth: int
    color_type: int
    size_bytes: int
    mtime_ns: int
    sha256: str | None


@dataclass(frozen=True)
class Sequence:
    sequence_id: str
    directory: str
    label: str
    integration_time_value: str
    integration_time_unit: str
    integration_time_folder: str
    frames: list[Frame]


@dataclass
class Inventory:
    sequences: list[Sequence] = field(default_factory=list)
    issues: list[Issue] = field(default_factory=list)
    selected_directories: int = 0
    excluded_directories: int = 0
    examined_frames: int = 0

    @property
    def has_errors(self) -> bool:
        return any(issue.severity == "error" for issue in self.issues)

    def fingerprint(self, content_hashed: bool) -> str:
        records = [asdict(sequence) for sequence in self.sequences]
        if content_hashed:
            for record in records:
                for frame in record["frames"]:
                    del frame["mtime_ns"]
        return json_fingerprint(records)


def _relative(path: Path, root: Path) -> str:
    return "\\".join(path.relative_to(root).parts)


def _metadata(directory: Path, config: Config) -> tuple[str, str, str]:
    ancestors = directory.relative_to(config.dataset_root).parts
    mapping = {folder.casefold(): label for folder, label in config.class_folders.items()}
    labels = [mapping[name.casefold()] for name in ancestors if name.casefold() in mapping]
    if len(labels) != 1:
        raise ValueError(f"Expected exactly one class-folder ancestor; found {len(labels)}.")
    pattern = re.compile(config.integration_time_pattern, re.IGNORECASE)
    matches = [(name, match) for name in ancestors if (match := pattern.fullmatch(name))]
    if len(matches) != 1:
        raise ValueError(f"Expected exactly one integration-time folder; found {len(matches)}.")
    folder, match = matches[0]
    text = match.group("value")
    if text is None:
        raise ValueError("Integration-time pattern matched without a value.")
    try:
        value = Decimal(text)
    except InvalidOperation as exc:
        raise ValueError(f"Integration time is not a decimal number: {text}") from exc
    if not value.is_finite() or value <= 0:
        raise ValueError("Integration time must be finite and positive.")
    return labels[0], format(value, "f"), folder


def _is_link_or_junction(path: Path) -> bool:
    entry = path.lstat()
    return stat.S_ISLNK(entry.st_mode) or (
        os.name == "nt" and entry.st_reparse_tag == stat.IO_REPARSE_TAG_MOUNT_POINT
    )


def _inspect_png(path: Path, index: int, config: Config) -> Frame:
    if _is_link_or_junction(path):
        raise ValueError("Linked image files are not followed.")
    before = path.stat()
    with path.open("rb") as stream:
        header = stream.read(33)
    if (
        len(header) != 33 or header[:8] != b"\x89PNG\r\n\x1a\n"
        or header[8:16] != b"\x00\x00\x00\rIHDR"
    ):
        raise ValueError("Invalid PNG signature or IHDR header.")
    width, height, depth, color, _, _, _ = struct.unpack(">IIBBBBB", header[16:29])
    if depth not in config.allowed_bit_depths:
        raise ValueError(f"PNG bit depth {depth} is not allowed.")
    if color not in config.allowed_color_types:
        raise ValueError(f"PNG color type {color} is not allowed; default 0 means grayscale without alpha.")
    if config.expected_size is not None and (width, height) != config.expected_size:
        raise ValueError(f"Image size {(width, height)} differs from expected {config.expected_size}.")
    with warnings.catch_warnings():
        warnings.simplefilter("error", Image.DecompressionBombWarning)
        with Image.open(path) as image:
            image.verify()
        with Image.open(path) as image:
            image.load()
            if image.size != (width, height):
                raise ValueError("Decoded dimensions disagree with PNG header.")
    digest = sha256_file(path) if config.hash_files else None
    after = path.stat()
    if (before.st_size, before.st_mtime_ns) != (after.st_size, after.st_mtime_ns):
        raise ValueError("File changed during indexing; rerun against a stable dataset.")
    return Frame(
        index=index, path=_relative(path, config.dataset_root),
        width=width, height=height, bit_depth=depth, color_type=color,
        size_bytes=before.st_size, mtime_ns=before.st_mtime_ns, sha256=digest,
    )


def scan_dataset(config: Config, logger: logging.Logger) -> Inventory:
    inventory = Inventory()

    def report(severity: Literal["error", "warning"], code: str, path: str, message: str) -> None:
        inventory.issues.append(Issue(severity, code, path, message))
        logger.log(logging.ERROR if severity == "error" else logging.WARNING, "%s [%s]: %s", path, code, message)

    if not config.dataset_root.is_dir():
        report("error", "DATASET_ROOT", str(config.dataset_root), "Dataset root does not exist or is not a directory.")
        return inventory
    if not config.hash_files:
        report("warning", "HASHING_DISABLED", str(config.dataset_root), "Fingerprint identifies the inventory, not image contents.")

    def walk_error(exc: OSError) -> None:
        report("error", "DIRECTORY_READ", str(exc.filename), str(exc))

    sequence_pattern = re.compile(config.sequence_path_pattern, re.IGNORECASE)
    frame_pattern = re.compile(config.frame_pattern, re.IGNORECASE)
    for current, directories, filenames in os.walk(config.dataset_root, onerror=walk_error, followlinks=False):
        directory = Path(current)
        retained = []
        for name in sorted(directories, key=str.casefold):
            child = directory / name
            if _is_link_or_junction(child):
                report("error", "LINKED_DIRECTORY", _relative(child, config.dataset_root), "Linked directories are not followed.")
            else:
                retained.append(name)
        directories[:] = retained
        pngs = sorted((name for name in filenames if Path(name).suffix.casefold() == ".png"), key=str.casefold)
        relative = _relative(directory, config.dataset_root)
        selected = sequence_pattern.fullmatch(relative) is not None
        if not pngs:
            if not directories and selected:
                report("warning", "NO_PNG_LEAF", relative, "Leaf directory has no PNG frames; cannot infer whether it was intended as a sequence.")
            continue
        if not selected:
            inventory.excluded_directories += 1
            continue
        inventory.selected_directories += 1
        errors_before = sum(issue.severity == "error" for issue in inventory.issues)
        try:
            label, integration_value, integration_folder = _metadata(directory, config)
        except ValueError as exc:
            report("error", "SEQUENCE_METADATA", relative, str(exc))
            continue
        frames: list[Frame] = []
        indices: set[int] = set()
        for name in pngs:
            path = directory / name
            inventory.examined_frames += 1
            match = frame_pattern.fullmatch(name)
            if match is None or match.group("index") is None:
                report("error", "FRAME_NAME", _relative(path, config.dataset_root), "Filename does not match frame_pattern with an index.")
                continue
            try:
                index = int(match.group("index"))
                if index < 0:
                    raise ValueError("Frame indices must be non-negative.")
            except ValueError as exc:
                report("error", "FRAME_INDEX", _relative(path, config.dataset_root), str(exc))
                continue
            if index in indices:
                report("error", "DUPLICATE_INDEX", relative, f"More than one PNG has frame index {index}.")
            indices.add(index)
            try:
                frames.append(_inspect_png(path, index, config))
            except (
                OSError, ValueError, SyntaxError, UnidentifiedImageError,
                Image.DecompressionBombError, Image.DecompressionBombWarning,
            ) as exc:
                report("error", "PNG_VALIDATION", _relative(path, config.dataset_root), str(exc))
        frames.sort(key=lambda frame: frame.index)
        ordered_indices = sorted(indices)
        for previous, following in zip(ordered_indices, ordered_indices[1:]):
            if following != previous + 1:
                report(
                    "error" if config.require_contiguous_frames else "warning",
                    "FRAME_GAP", relative, f"Missing indices between {previous} and {following}.",
                )
        properties = {(f.width, f.height, f.bit_depth, f.color_type) for f in frames}
        if len(properties) > 1:
            report("error", "INCONSISTENT_FRAMES", relative, "Dimensions, bit depth, or color type change within this sequence.")
        errors_after = sum(issue.severity == "error" for issue in inventory.issues)
        if frames and errors_after == errors_before:
            inventory.sequences.append(Sequence(
                sequence_id=relative, directory=relative, label=label,
                integration_time_value=integration_value,
                integration_time_unit=config.integration_time_unit,
                integration_time_folder=integration_folder, frames=frames,
            ))
            logger.info("Validated %s (%d frames)", relative, len(frames))

    inventory.sequences.sort(key=lambda sequence: sequence.sequence_id.casefold())
    if not inventory.sequences:
        report("error", "NO_VALID_SEQUENCES", str(config.dataset_root), "No valid sequences matched the configured discovery rules.")
    for label in sorted(set(config.class_folders.values())):
        if not any(sequence.label == label for sequence in inventory.sequences):
            report("warning", "MISSING_CLASS", label, "No valid sequences found for this configured class.")
    return inventory
