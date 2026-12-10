"""Command-line entry point.

Version: 0.1.0
Source base commit: e20f2e00655d515b4c7f1f239f46a35a48826154
Issued: 2026-12-10T18:13:58+02:00
Changes: Index command with explicit configuration and dataset/output overrides.
"""

import argparse
from pathlib import Path
import sys

from . import __version__
from .config import ConfigError, load_config
from .runs import run_index


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Temporal OSR dataset foundation.")
    parser.add_argument("--version", action="version", version=__version__)
    commands = parser.add_subparsers(dest="command", required=True)
    index = commands.add_parser("index", help="Validate PNG sequences and create a manifest with run receipts.")
    index.add_argument("--config", type=Path, required=True, help="JSON configuration file.")
    index.add_argument("--dataset-root", help="Override dataset.root; saved in the resolved receipt.")
    index.add_argument("--results-root", help="Override output.root; saved in the resolved receipt.")
    arguments = parser.parse_args(argv)
    try:
        config = load_config(arguments.config, arguments.dataset_root, arguments.results_root)
    except (ConfigError, OSError) as exc:
        print(f"Configuration error: {exc}", file=sys.stderr)
        return 2
    overrides = {}
    if arguments.dataset_root is not None:
        overrides["dataset.root"] = arguments.dataset_root
    if arguments.results_root is not None:
        overrides["output.root"] = arguments.results_root
    try:
        result = run_index(config, overrides)
    except OSError as exc:
        print(f"Cannot complete the indexing run: {exc}", file=sys.stderr)
        return 1
    print(f"{result.status.upper()}: {result.sequences} valid sequences, {result.frames} valid frames.")
    print(f"Results: {result.directory}")
    if result.exit_code:
        print("No usable manifest was issued. See the validation report.", file=sys.stderr)
    return result.exit_code


if __name__ == "__main__":
    raise SystemExit(main())
