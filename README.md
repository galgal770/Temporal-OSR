# Temporal OSR - dataset foundation

- Version: **0.1.1**
- Source base commit: `b880138928a3172d9325ddc2f6329045c2ff577f`
- Issued: `2026-12-10T18:46:17+02:00`

Changes: Python 3.11 compatibility while retaining junction protection, current
release identification in run records, and offline wheel installation guidance.

## What this version does

- Indexes sequences without moving or modifying the source images.
- Supports extra directory layers between class, integration time, and frames.
- Orders frames numerically, checks PNG integrity, and preserves recorded bit depth.
- Writes a manifest only when all selected data passes validation.
- Saves the effective configuration directly in every run's results folder,
  including failed validation runs.

There is **no model training, train/test splitting, or OpenMax/MetaMax fitting yet**.
The inventory includes all discovered classes; later stages will select A/B or
A/B/X explicitly. It does not infer that every frame of an X sequence is anomalous.

## Install

Python 3.11 or newer is required. Run these commands in the repository using PowerShell:

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -e .
Copy-Item .\configs\dataset.example.json .\configs\dataset.local.json
```

Edit [configs/dataset.local.json](configs/dataset.local.json) before indexing.
The local copy is ignored by Git; the versioned template is
[configs/dataset.example.json](configs/dataset.example.json).
You must set `dataset.root` and `dataset.integration_time_unit`. Their initial
`null` values deliberately prevent an accidental run with guessed settings.

```powershell
.\.venv\Scripts\python.exe -m temporal_osr index --config .\configs\dataset.local.json
```

Optional overrides are captured in the receipt and provenance:

```powershell
.\.venv\Scripts\python.exe -m temporal_osr index --config .\configs\dataset.local.json --dataset-root 'D:\MyDataset' --results-root 'D:\OSRResults'
```

All relative paths, including overrides, resolve from the configuration file's
directory, not the current shell directory. No environment-variable substitution
or implicit path guessing is performed. Results must be outside the dataset root.

### Offline Windows x64 installation with Python 3.11.5

Use a regular application wheel plus a Pillow wheel for `cp311` / `win_amd64`.
Do not copy an editable installation or a virtual environment from another
station. The wheel avoids needing setuptools or a compiler on the offline machine.

With the wheels in a `wheels` subdirectory of the transferred bundle:

```powershell
python --version
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install --no-index --disable-pip-version-check --find-links .\wheels temporal-osr==0.1.1
.\.venv\Scripts\python.exe -m temporal_osr --version
.\.venv\Scripts\python.exe -m temporal_osr index --config .\dataset.json
```

Confirm that the first command selects the intended Python 3.11.5 x64
installation. Edit the bundle's configuration before indexing. Python and the
PNG dataset are not included in the wheel bundle.

Carry the bundle's release receipt with its artifact hashes and source revision.
Git is optional at runtime; without repository history, run provenance explicitly
records Git information as unavailable and still records source-file hashes.
An uncommitted compatibility build is identified as such rather than assigned a
fictitious release commit.

## How discovery handles your folders

Each directory containing PNG files is treated as one sequence. The complete
dataset-relative directory is its unique ID, so repeated names such as `seq001`
under different ancestors are not merged.

For example, both layouts work with the template rules:

```text
data\A\t_int_0.5\seq001\frame_1.png
data\batch_01\A\extra\t_int_0.5\rendered\seq001\frames\frame_1.png
```

The indexer searches the directory's ancestor names, at any depth, for:

1. Exactly one name from `class_folders`, which maps physical folder names to labels.
2. Exactly one name matching `integration_time_pattern`.

These matches are case-insensitive. Missing or ambiguous metadata is an error,
not a reason to guess a label or silently skip a sequence.

The integration-time expression must have a named group `value`; its value must
be a positive decimal number. Units are explicitly supplied by you and recorded
unchanged. Integration time is **not** interpreted as frame cadence.

Useful configuration fields:

| Field under `dataset` | Behavior |
|---|---|
| `class_folders` | Map your ancestor names to labels, e.g. `{"normal_1": "A", "normal_2": "B", "anomaly": "X"}`. |
| `integration_time_pattern` | Full-match regex for an ancestor name, e.g. `^t_int_(?P<value>[0-9]+(?:\.[0-9]+)?)$`. Escape backslashes in JSON. |
| `integration_time_unit` | Required explicit unit such as `ms`, `us`, or `s`; no conversion is assumed. |
| `sequence_path_pattern` | Full-match regex against the dataset-relative directory, with backslash separators. Default `.*` selects every PNG directory. Exclusions are counted. |
| `frame_pattern` | Full-match regex for PNG filenames with a named integer group `index`. The template accepts `1.png`, `frame1.png`, `frame_1.png`, and `frame-1.png`. |
| `require_contiguous_frames` | Gaps are errors by default. When false, gaps remain visible as warnings. Any non-negative starting index is allowed. |
| `expected_size` | Optional `[width, height]`. Regardless of this setting, properties must remain consistent within a sequence. |
| `allowed_bit_depths` | Defaults to `[8, 16]`; checked from the PNG header, not guessed from a converted image. |
| `allowed_color_types` | Defaults to `[0]`, grayscale without alpha. PNG types 2, 3, 4, and 6 can be explicitly allowed; no conversion is performed. |
| `hash_files` | Defaults to true: SHA-256 for each original PNG. Disabling it produces an inventory-only fingerprint and a warning. |

Unknown settings, duplicate JSON keys, invalid expressions, and invalid settings
types are rejected before scanning. `metadata` is informational; it does not
change indexing behavior.

### Boundaries and validation

- Frames must be directly in their sequence directory. A video spread over several
  directories is not automatically merged.
- Numeric frame indices must be unique. For example, `1.png` and `01.png` collide.
- PNG checks include checksum verification and image decoding, one frame at a time.
  Dimensions, bit depth, and color type must be consistent within a sequence.
- Unreadable files/directories and linked directories or images produce errors;
  links and junctions are not followed.
- Empty/non-PNG leaf directories are reported as warnings. Without an explicit
  sequence marker, the indexer cannot know whether such a directory was intended
  as an empty video.
- Missing configured classes produce warnings. This allows indexing a deliberately
  normal-only subset without inventing X examples.
- All selected sequences must pass. Failed runs never issue a partial usable manifest.

## Each results folder is a run record

```text
results\<UTC timestamp>_<run name>_<unique suffix>\
  config.resolved.json
  provenance.json
  validation_report.json
  run.log
  manifest.json                 # successful runs only
```

`config.resolved.json` is the configuration **receipt**: absolute paths, defaults,
and overrides as actually used. It is saved before dataset scanning. It can itself
be passed to `--config` to reproduce the settings; each invocation still creates
a new results folder rather than overwriting the old run.

The manifest records labels, explicit integration times, complete frame order,
PNG properties, file sizes, modification times, and optional per-file SHA-256s.
Paths are relative to the dataset root and use backslashes. No image pixels are
copied into the manifest or held for an entire video.

The content fingerprint covers the selected relative paths, metadata, and PNG
hashes. It excludes the root location and modification timestamps, so relocating
unchanged data does not alter its content identity. With hashing disabled,
timestamps and sizes contribute only to an inventory identity; this cannot prove
that PNG contents are unchanged.

Treat source datasets as immutable versions. If data or discovery rules change,
create a new run. The indexer detects ordinary file changes during each file's
inspection, but is not a filesystem-wide atomic snapshot or a replacement for
dataset versioning.

Every generated JSON record includes version, Git/source provenance, timestamp
with timezone, run ID, and a description. The log starts with equivalent metadata
and uses UTC timestamps. Provenance also includes:

- Input and effective configuration fingerprints.
- Actual Git commit and dirty-worktree status, when Git is available.
- SHA-256s of the executing package source files and project manifest.
- Python, Pillow, and platform versions.
- Running/completed/failed/interrupted status and completion time.

Source-file headers state the **base commit**, not a fabricated final commit.
Generated records capture the actual source revision at execution. A dirty
worktree is identified explicitly; source hashes detect local differences but
do not reconstruct uncommitted code. Commit reviewed source/config changes when
you want a permanently reproducible release. This tool never commits or pushes.

Large datasets, checkpoints, and generated results should be archived/versioned
as artifacts rather than added indiscriminately to Git.

### Failure behavior

- Exit `0`: successful manifest, possibly with reported warnings.
- Exit `1`: failed validation or filesystem operation; no usable manifest.
- Exit `2`: invalid/unreadable configuration; no scan is started.
- Exit `130`: interrupted scan.

After a valid configuration is accepted, validation failures retain the receipt,
provenance, report, and log. If the results location itself cannot be written,
the command reports that failure explicitly. An abruptly terminated process can
leave provenance marked `running`; do not treat that run as complete.

## Verification

The tests generate their own tiny datasets and do not require your real PNGs:

```powershell
.\.venv\Scripts\python.exe -m unittest discover -s tests -v
```

Next phases can add scenario grouping/splits, feature extraction, and model
training on this inventory. In particular, related scenarios rendered at several
integration times must be grouped before train/test splitting; this version
does not guess that relationship from folder names.
