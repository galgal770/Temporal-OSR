"""Persist independent indexing runs, receipts, and provenance.

Version: 0.1.0
Source base commit: e20f2e00655d515b4c7f1f239f46a35a48826154
Issued: 2026-12-10T18:13:58+02:00
Changes: Immutable run folders, resolved configuration receipts, explicit failure records, and Git/source fingerprints.
"""

from dataclasses import asdict, dataclass
from datetime import datetime, timezone
import json
import logging
from pathlib import Path
import platform
import subprocess
import sys
import time
from typing import TypedDict
from uuid import uuid4

import PIL

from . import SOURCE_BASE_COMMIT, __version__
from .config import Config
from .indexer import Inventory, Issue, json_fingerprint, scan_dataset, sha256_file


def _write_json(path: Path, value: object) -> None:
    temporary = path.with_name(path.name + ".tmp")
    with temporary.open("x", encoding="utf-8", newline="\n") as stream:
        json.dump(value, stream, indent=2, sort_keys=True, allow_nan=False)
        stream.write("\n")
    temporary.replace(path)


class SourceProvenance(TypedDict):
    source_base_commit: str
    source_file_sha256: dict[str, str]
    source_fingerprint: str
    git_commit: str | None
    git_dirty: bool | None
    git_status: str
    warnings: list[str]


def _source_provenance() -> SourceProvenance:
    source = Path(__file__).resolve().parent
    files = {path.name: sha256_file(path) for path in sorted(source.glob("*.py"))}
    project = source.parent / "pyproject.toml"
    if project.is_file():
        files["pyproject.toml"] = sha256_file(project)
    result: SourceProvenance = {
        "source_base_commit": SOURCE_BASE_COMMIT,
        "source_file_sha256": files,
        "source_fingerprint": json_fingerprint(files),
        "git_commit": None,
        "git_dirty": None,
        "git_status": "unavailable",
        "warnings": [],
    }
    try:
        commit = subprocess.run(
            ["git", "-C", str(source), "rev-parse", "HEAD"],
            capture_output=True, text=True, timeout=15, check=False,
        )
        if commit.returncode != 0:
            result["warnings"] = [f"Git revision unavailable: {commit.stderr.strip()}"]
            return result
        status = subprocess.run(
            ["git", "-C", str(source), "status", "--porcelain"],
            capture_output=True, text=True, timeout=15, check=False,
        )
        result["git_commit"] = commit.stdout.strip()
        if status.returncode != 0:
            result["warnings"] = [f"Git worktree status unavailable: {status.stderr.strip()}"]
        else:
            result["git_status"] = "available"
            result["git_dirty"] = bool(status.stdout.strip())
    except (FileNotFoundError, subprocess.TimeoutExpired) as exc:
        result["warnings"] = [f"Git provenance unavailable: {exc}"]
    return result


@dataclass(frozen=True)
class RunResult:
    directory: Path
    status: str
    sequences: int
    frames: int
    exit_code: int


def run_index(config: Config, overrides: dict[str, str] | None = None) -> RunResult:
    started = datetime.now(timezone.utc)
    run_id = f"{started:%Y%m%dT%H%M%S%fZ}_{config.run_name}_{uuid4().hex[:8]}"
    directory = config.results_root / run_id
    directory.mkdir(parents=True, exist_ok=False)
    source = _source_provenance()
    settings = config.as_dict()
    config_hash = json_fingerprint(settings)

    def metadata(description: str) -> dict[str, object]:
        return {
            "version": __version__,
            "run_id": run_id,
            "source_base_commit": SOURCE_BASE_COMMIT,
            "source_git_commit": source["git_commit"],
            "source_git_dirty": source["git_dirty"],
            "source_fingerprint": source["source_fingerprint"],
            "issued_at": started.isoformat(),
            "changes": description,
        }

    receipt = {**settings, "metadata": metadata("Resolved indexing configuration, including defaults and overrides.")}
    _write_json(directory / "config.resolved.json", receipt)
    provenance: dict[str, object] = {
        "metadata": metadata("Version 0.1.0 dataset indexing run provenance."),
        "status": "running",
        "started_at": started.isoformat(),
        "config_sha256": config_hash,
        "input_config_path": str(config.config_path),
        "input_config_sha256": config.input_sha256,
        "overrides": overrides or {},
        "source": source,
        "runtime": {"python": sys.version, "pillow": PIL.__version__, "platform": platform.platform()},
    }
    _write_json(directory / "provenance.json", provenance)
    log_path = directory / "run.log"
    with log_path.open("x", encoding="utf-8") as stream:
        stream.write(json.dumps(metadata("Indexing progress and validation diagnostics."), sort_keys=True) + "\n")
    logger = logging.getLogger(f"temporal_osr.{run_id}")
    logger.setLevel(logging.INFO)
    logger.propagate = False
    handler = logging.FileHandler(log_path, encoding="utf-8")
    formatter = logging.Formatter("%(asctime)sZ %(levelname)s %(message)s")
    formatter.converter = time.gmtime
    handler.setFormatter(formatter)
    logger.addHandler(handler)
    inventory = Inventory()
    interrupted = False
    try:
        for warning in source["warnings"]:
            logger.warning("%s", warning)
            print(f"Warning: {warning}", file=sys.stderr)
        try:
            inventory = scan_dataset(config, logger)
        except OSError as exc:
            logger.exception("Indexing failed with a filesystem error.")
            inventory.issues.append(Issue("error", "FILESYSTEM_ERROR", str(config.dataset_root), str(exc)))
        except KeyboardInterrupt:
            interrupted = True
            logger.warning("Indexing interrupted.")
            inventory.issues.append(Issue("error", "INTERRUPTED", str(config.dataset_root), "Indexing interrupted by the user."))
        sequence_count = len(inventory.sequences)
        frame_count = sum(len(sequence.frames) for sequence in inventory.sequences)
        errors = sum(issue.severity == "error" for issue in inventory.issues)
        warnings_count = sum(issue.severity == "warning" for issue in inventory.issues)
        status = "interrupted" if interrupted else ("failed" if errors else "completed")
        summary = {
            "valid_sequences": sequence_count,
            "valid_frames": frame_count,
            "examined_frames": inventory.examined_frames,
            "selected_directories": inventory.selected_directories,
            "excluded_png_directories": inventory.excluded_directories,
            "errors": errors,
            "warnings": warnings_count,
        }
        _write_json(directory / "validation_report.json", {
            "metadata": metadata("Sequence metadata, ordering, and PNG integrity validation results."),
            "status": status, "summary": summary,
            "issues": [asdict(issue) for issue in inventory.issues],
        })
        if status == "completed":
            fingerprint = inventory.fingerprint(config.hash_files)
            counts = {
                label: sum(sequence.label == label for sequence in inventory.sequences)
                for label in sorted(set(config.class_folders.values()))
            }
            _write_json(directory / "manifest.json", {
                "schema_version": 1,
                "metadata": metadata("Validated PNG sequence inventory; no train/test splits or model training."),
                "dataset_fingerprint": fingerprint,
                "fingerprint_kind": "content" if config.hash_files else "inventory",
                "dataset_root_at_indexing": str(config.dataset_root),
                "relative_path_separator": "\\",
                "config_sha256": config_hash,
                "summary": {**summary, "sequences_per_class": counts},
                "sequences": [asdict(sequence) for sequence in inventory.sequences],
            })
            provenance["dataset_fingerprint"] = fingerprint
        provenance.update({
            "status": status,
            "finished_at": datetime.now(timezone.utc).isoformat(),
            "summary": summary,
        })
        _write_json(directory / "provenance.json", provenance)
        logger.info("Run %s: %s", status, summary)
        for issue in inventory.issues[:20]:
            print(f"{issue.severity.upper()} {issue.code}: {issue.path}: {issue.message}", file=sys.stderr)
        if len(inventory.issues) > 20:
            print("Additional issues are recorded in validation_report.json.", file=sys.stderr)
        return RunResult(directory, status, sequence_count, frame_count, 130 if interrupted else (1 if errors else 0))
    finally:
        handler.close()
        logger.removeHandler(handler)
