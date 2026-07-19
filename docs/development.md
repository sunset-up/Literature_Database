# Development and release verification

## Environment

Create or update the Python 3.11 environment, then install the project in editable mode:

```powershell
conda env update -n literature_database -f environment.yml --prune
conda activate literature_database
python -m pip install -e ".[dev,marker]"
```

Marker is optional for normal development. Installing `.[dev]` is sufficient for unit,
integration, and fake end-to-end tests. Model downloads require explicit authorization:

```powershell
$env:LITERATURE_PIPELINE_ALLOW_MODEL_DOWNLOAD='1'
python -m pytest tests/marker -m marker -v
```

Do not set that variable in ordinary CI. Tests without the `marker` mark must not load Marker
or download model artifacts.

## Configuration and CLI

Configure paths through `.env`, environment variables, or the public command options. Keep
machine-specific paths out of committed files.

`LITERATURE_PIPELINE_STATE_ROOT`, `LITERATURE_PIPELINE_LOG_ROOT`, and
`LITERATURE_PIPELINE_TEMP_ROOT` optionally relocate pipeline-owned state, logs, and temporary
workdirs. Leave them unset for normal platform defaults; release automation should set all three
to dedicated disposable directories without redirecting the authorized Marker model cache.

The console and module entry points are equivalent:

```powershell
literature-pipeline convert --item-key ABCD2345 --vault "<test-vault>"
python -m literature_pipeline convert --item-key ABCD2345 --vault "<test-vault>"
```

Useful diagnostics are:

```powershell
literature-pipeline doctor --vault "<test-vault>"
literature-pipeline doctor --vault "<test-vault>" --full
literature-pipeline verify --item-key ABCD2345 --vault "<test-vault>"
literature-pipeline clean-temp --vault "<test-vault>"
```

Application logs use the platform application-state directory under `literature-pipeline/logs`.
CLI protocol data is written only to stdout; diagnostics and human-readable logs use stderr or
the rotating log file.

## Tests

Run the layers independently while developing:

```powershell
python -m pytest tests/unit -q
python -m pytest tests/integration -q
python -m pytest tests/e2e -m "not marker" -v
ruff check src tests
mypy src
```

The fake E2E entry point is repository-only and intentionally has no console script or production
flag. It may be invoked only as `python -m tests.support.fake_cli` from the repository root.

For the complete non-Marker Python gate and coverage policy:

```powershell
python -m pytest -m "not marker" --cov=src/literature_pipeline --cov-report=term-missing --cov-report=json --cov-fail-under=85
python scripts/check_coverage_thresholds.py coverage.json
```

Overall coverage must be at least 85%. `transaction.py`, `write_lock.py`, and `verifier.py` must
each be at least 90%.

## Obsidian plugin

```powershell
Set-Location obsidian-plugin
npm ci
npm test
npm run typecheck
npm run build
Set-Location ..
```

For a desktop smoke test, copy or link the built plugin directory into a disposable Vault's
`.obsidian/plugins/literature-pipeline/`, enable it in Community Plugins, and work through
`manual-test-checklist.md`. Never use a production research Vault for release testing.

## Fixture updates

- Update Zotero fixtures through `tests/fixtures/zotero/build_fixture.py`; do not commit a personal
  Zotero database.
- Generate PDF fixtures at test time with
  `tests/fixtures/marker/build_minimal_pdf.py`; do not commit model files or large PDFs.
- Update abstract Marker output fixtures only after inspecting a real conversion and preserving
  deterministic Markdown and PNG bytes.
- Build transaction, Vault, and lock states inside `tmp_path`; do not add stale machine-specific
  artifacts to the repository.

## Release gate

The real release E2E uses the production composition root, real Marker, OutputBuilder,
VaultExporter, and TransactionManager. It requires installed/cached models or explicit download
authorization:

```powershell
$env:LITERATURE_PIPELINE_ALLOW_MODEL_DOWNLOAD='1'
python -m pytest tests/e2e/test_release_pipeline.py -m "marker and release" -v
literature-pipeline doctor --vault "<test-vault>" --full --rehash-models
```

Record the exact command, platform, commit, result, and date in the manual checklist. If a gate is
skipped, it is not release evidence.
