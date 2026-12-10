"""Focused tests for the dataset foundation.

Version: 0.1.1
Source base commit: b880138928a3172d9325ddc2f6329045c2ff577f
Issued: 2026-12-10T18:46:17+02:00
Changes: Check real Windows junction rejection on Python 3.11 as well as newer runtimes.
"""

from contextlib import redirect_stderr, redirect_stdout
from dataclasses import replace
import io
import json
import logging
import os
from pathlib import Path
import struct
import subprocess
import sys
import tempfile
import unittest

from PIL import Image

from temporal_osr.config import ConfigError, load_config
from temporal_osr.indexer import scan_dataset, sha256_file
from temporal_osr.runs import run_index


class IndexerTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix="temporal-osr-test-")
        self.base = Path(self.temporary.name)
        self.data = self.base / "data"
        self.data.mkdir()
        self.config_path = self.base / "config.json"
        self.settings = {
            "schema_version": 1,
            "dataset": {
                "root": str(self.data),
                "class_folders": {"A": "A", "B": "B", "X": "X"},
                "integration_time_pattern": r"^exposure-(?P<value>[0-9.]+)$",
                "integration_time_unit": "ms",
            },
            "output": {"root": str(self.base / "results")},
        }
        self.logger = logging.getLogger(f"indexer-test.{self.id()}")
        self.logger.propagate = False
        self.handler = logging.NullHandler()
        self.logger.addHandler(self.handler)

    def tearDown(self):
        self.logger.removeHandler(self.handler)
        self.handler.close()
        self.temporary.cleanup()

    def config(self, **overrides):
        self.config_path.write_text(json.dumps(self.settings), encoding="utf-8")
        return load_config(self.config_path, **overrides)

    def sequence(self, label="A", name="seq01"):
        directory = self.data / "batch" / label / "extra" / "exposure-0.5" / "render" / name / "frames"
        directory.mkdir(parents=True, exist_ok=True)
        return directory

    def png(self, directory, name="frame_1.png", depth=8, size=(2, 2)):
        path = directory / name
        if depth == 16:
            samples = [0, 255, 256, 65535] * ((size[0] * size[1] + 3) // 4)
            samples = samples[:size[0] * size[1]]
            image = Image.frombytes("I;16", size, struct.pack(f"<{len(samples)}H", *samples))
        else:
            image = Image.new("L", size, color=100)
        image.save(path)
        image.close()
        return path

    def quiet_run(self, config, **kwargs):
        with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            return run_index(config, **kwargs)

    def test_nested_layout_numeric_order_and_16_bit_preservation(self):
        sequence = self.sequence()
        for index in (10, 2, 1):
            self.png(sequence, f"frame_{index}.png", depth=16)
        self.settings["dataset"]["require_contiguous_frames"] = False
        before = sha256_file(sequence / "frame_1.png")
        result = scan_dataset(self.config(), self.logger)
        self.assertFalse(result.has_errors)
        self.assertEqual(len(result.sequences), 1)
        record = result.sequences[0]
        self.assertEqual(record.label, "A")
        self.assertEqual(record.integration_time_value, "0.5")
        self.assertEqual(record.integration_time_unit, "ms")
        self.assertEqual([frame.index for frame in record.frames], [1, 2, 10])
        self.assertTrue(all(frame.bit_depth == 16 and frame.color_type == 0 for frame in record.frames))
        self.assertEqual(sha256_file(sequence / "frame_1.png"), before)
        self.assertIn("extra\\exposure-0.5\\render", record.directory)
        self.assertIn("FRAME_GAP", {issue.code for issue in result.issues})

    def test_same_leaf_name_does_not_merge_sequences(self):
        self.png(self.sequence("A"))
        self.png(self.sequence("B"))
        result = scan_dataset(self.config(), self.logger)
        self.assertEqual(len({sequence.sequence_id for sequence in result.sequences}), 2)
        self.assertEqual({sequence.label for sequence in result.sequences}, {"A", "B"})

    def test_ambiguous_metadata_is_an_error(self):
        for extra in ("B", "exposure-2"):
            with self.subTest(extra=extra):
                directory = self.sequence(name=extra) / extra
                directory.mkdir()
                self.png(directory)
                result = scan_dataset(self.config(), self.logger)
                self.assertTrue(result.has_errors)
                self.assertIn("SEQUENCE_METADATA", {issue.code for issue in result.issues})

    def test_missing_metadata_is_an_error(self):
        directory = self.data / "A" / "unknown-exposure" / "seq"
        directory.mkdir(parents=True)
        self.png(directory)
        result = scan_dataset(self.config(), self.logger)
        self.assertTrue(result.has_errors)
        self.assertIn("SEQUENCE_METADATA", {issue.code for issue in result.issues})

    def test_missing_indices_fail_by_default(self):
        directory = self.sequence()
        self.png(directory, "frame_1.png")
        self.png(directory, "frame_3.png")
        result = scan_dataset(self.config(), self.logger)
        self.assertTrue(result.has_errors)
        self.assertIn("FRAME_GAP", {issue.code for issue in result.issues})

    def test_duplicate_numeric_indices_and_unmatched_names_fail(self):
        directory = self.sequence()
        for name in ("frame_1.png", "frame_01.png", "unindexed.png"):
            self.png(directory, name)
        result = scan_dataset(self.config(), self.logger)
        self.assertTrue(result.has_errors)
        self.assertTrue({"DUPLICATE_INDEX", "FRAME_NAME"} <= {issue.code for issue in result.issues})

    def test_corrupt_png_blocks_manifest_but_preserves_receipt(self):
        directory = self.sequence()
        good = self.png(directory)
        broken = directory / "frame_2.png"
        broken.write_bytes(good.read_bytes()[:33])
        run = self.quiet_run(self.config())
        self.assertEqual(run.exit_code, 1)
        self.assertEqual(run.status, "failed")
        self.assertFalse((run.directory / "manifest.json").exists())
        self.assertTrue((run.directory / "config.resolved.json").exists())
        report = json.loads((run.directory / "validation_report.json").read_text())
        self.assertIn("PNG_VALIDATION", {issue["code"] for issue in report["issues"]})
        provenance = json.loads((run.directory / "provenance.json").read_text())
        self.assertEqual(provenance["status"], "failed")

    def test_frame_properties_are_checked(self):
        directory = self.sequence()
        self.png(directory, "frame_1.png", size=(2, 2))
        self.png(directory, "frame_2.png", size=(3, 2))
        result = scan_dataset(self.config(), self.logger)
        self.assertIn("INCONSISTENT_FRAMES", {issue.code for issue in result.issues})
        self.settings["dataset"]["expected_size"] = [2, 2]
        result = scan_dataset(self.config(), self.logger)
        self.assertIn("PNG_VALIDATION", {issue.code for issue in result.issues})

    def test_rgb_requires_explicit_permission(self):
        directory = self.sequence()
        with Image.new("RGB", (2, 2)) as image:
            image.save(directory / "frame_1.png")
        result = scan_dataset(self.config(), self.logger)
        self.assertTrue(result.has_errors)
        self.settings["dataset"]["allowed_color_types"] = [2]
        result = scan_dataset(self.config(), self.logger)
        self.assertFalse(result.has_errors)

    def test_content_fingerprint_ignores_mtime_but_detects_content_change(self):
        path = self.png(self.sequence())
        config = self.config()
        first = scan_dataset(config, self.logger).fingerprint(True)
        original_time = path.stat().st_mtime_ns
        os.utime(path, ns=(original_time, original_time + 2_000_000_000))
        second = scan_dataset(config, self.logger).fingerprint(True)
        self.assertEqual(first, second)
        with Image.new("L", (2, 2), 101) as image:
            image.save(path)
        third = scan_dataset(config, self.logger).fingerprint(True)
        self.assertNotEqual(first, third)

    def test_directory_filter_excludes_other_png_directories_explicitly(self):
        self.png(self.sequence("A"))
        self.png(self.sequence("B"))
        self.settings["dataset"]["sequence_path_pattern"] = r"batch\\A\\.*"
        result = scan_dataset(self.config(), self.logger)
        self.assertFalse(result.has_errors)
        self.assertEqual(result.excluded_directories, 1)
        self.assertEqual([sequence.label for sequence in result.sequences], ["A"])

    def test_no_hash_mode_is_explicit(self):
        self.png(self.sequence())
        self.settings["dataset"]["hash_files"] = False
        run = self.quiet_run(self.config())
        self.assertEqual(run.exit_code, 0)
        manifest = json.loads((run.directory / "manifest.json").read_text())
        self.assertEqual(manifest["fingerprint_kind"], "inventory")
        self.assertIsNone(manifest["sequences"][0]["frames"][0]["sha256"])
        self.assertGreater(manifest["summary"]["warnings"], 0)

    def test_resolved_receipt_contains_overrides_defaults_and_can_be_reloaded(self):
        self.png(self.sequence())
        self.settings["dataset"]["root"] = None
        config = self.config(dataset_root=str(self.data), results_root=str(self.base / "override-results"))
        overrides = {"dataset.root": str(self.data), "output.root": str(config.results_root)}
        first = self.quiet_run(config, overrides=overrides)
        second = self.quiet_run(config, overrides=overrides)
        self.assertEqual(first.exit_code, 0)
        self.assertNotEqual(first.directory, second.directory)
        receipt_path = first.directory / "config.resolved.json"
        receipt = json.loads(receipt_path.read_text())
        self.assertEqual(receipt["dataset"]["root"], str(self.data))
        self.assertEqual(receipt["output"]["root"], str(config.results_root))
        self.assertTrue(receipt["dataset"]["hash_files"])
        self.assertEqual(load_config(receipt_path).as_dict(), config.as_dict())
        provenance = json.loads((first.directory / "provenance.json").read_text())
        self.assertEqual(provenance["overrides"], overrides)
        self.assertEqual(provenance["status"], "completed")
        self.assertTrue(provenance["source"]["source_file_sha256"])
        for name in ("manifest.json", "config.resolved.json", "provenance.json", "validation_report.json"):
            metadata = json.loads((first.directory / name).read_text())["metadata"]
            self.assertTrue({"version", "source_base_commit", "source_git_commit", "issued_at", "changes"} <= metadata.keys())

    def test_unknown_settings_duplicate_keys_and_missing_units_are_rejected(self):
        self.settings["dataset"]["hash_fiels"] = True
        with self.assertRaisesRegex(ConfigError, "Unknown settings"):
            self.config()
        del self.settings["dataset"]["hash_fiels"]
        self.settings["dataset"]["integration_time_unit"] = None
        with self.assertRaisesRegex(ConfigError, "integration_time_unit"):
            self.config()
        self.config_path.write_text('{"schema_version": 1, "schema_version": 1}', encoding="utf-8")
        with self.assertRaisesRegex(ConfigError, "Duplicate"):
            load_config(self.config_path)

    def test_paths_resolve_from_config_directory_and_nested_output_is_rejected(self):
        self.settings["dataset"]["root"] = "data"
        self.settings["output"]["root"] = "results"
        self.assertEqual(self.config().dataset_root, self.data)
        self.settings["output"]["root"] = str(self.data / "results")
        with self.assertRaisesRegex(ConfigError, "outside dataset"):
            self.config()

    def test_missing_root_produces_failed_run(self):
        run = self.quiet_run(replace(self.config(), dataset_root=self.base / "missing"))
        self.assertEqual(run.exit_code, 1)
        self.assertFalse((run.directory / "manifest.json").exists())
        self.assertTrue((run.directory / "config.resolved.json").exists())

    @unittest.skipUnless(os.name == "nt", "Windows junction behavior")
    def test_junction_is_rejected_without_traversing_its_target(self):
        self.png(self.sequence())
        target = self.base / "junction-target"
        target.mkdir()
        sentinel = self.png(target)
        link = self.data / "linked-directory"
        link_text = str(link).replace("'", "''")
        target_text = str(target).replace("'", "''")
        created = subprocess.run(
            [
                "powershell.exe", "-NoProfile", "-NonInteractive", "-Command",
                f"$ErrorActionPreference = 'Stop'; New-Item -ItemType Junction -Path '{link_text}' -Target '{target_text}' | Out-Null",
            ],
            capture_output=True, text=True, check=False,
        )
        self.assertEqual(created.returncode, 0, created.stderr)
        try:
            result = scan_dataset(self.config(), self.logger)
            self.assertTrue(result.has_errors)
            self.assertIn("LINKED_DIRECTORY", {issue.code for issue in result.issues})
            self.assertEqual(result.examined_frames, 1)
            self.assertTrue(sentinel.exists())
        finally:
            link.rmdir()

    def test_cli_success_and_configuration_failure(self):
        self.png(self.sequence())
        self.config()
        project = Path(__file__).resolve().parents[1]
        command = [sys.executable, "-m", "temporal_osr", "index", "--config", str(self.config_path)]
        success = subprocess.run(command, cwd=project, capture_output=True, text=True, check=False)
        self.assertEqual(success.returncode, 0, success.stderr)
        self.assertIn("COMPLETED", success.stdout)
        self.settings["dataset"]["root"] = None
        self.config_path.write_text(json.dumps(self.settings), encoding="utf-8")
        failure = subprocess.run(command, cwd=project, capture_output=True, text=True, check=False)
        self.assertEqual(failure.returncode, 2)
        self.assertIn("Configuration error", failure.stderr)


if __name__ == "__main__":
    unittest.main()
