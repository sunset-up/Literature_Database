# Phase 1 manual and design acceptance checklist

Use only disposable Zotero and Vault fixtures. For every checked row, record the commit, platform,
command or interaction, date, and result. An unchecked row has no accepted evidence.

## Automated release gate record

- 2026-07-19, Windows, branch `phase1-implementation`: `pytest tests/e2e/test_release_pipeline.py
  -m "marker and release"` passed with the real CLI and Marker; the first run produced article,
  assets, and manifest, and the second run skipped without changing the article hash.
- 2026-07-19, Windows, branch `phase1-implementation`: `pytest tests/marker -m marker` passed
  all four Marker smoke/cache checks.
- 2026-07-19, Windows, branch `phase1-implementation`: `literature-pipeline doctor --full
  --rehash-models` returned `ok: true`; all eleven checks passed and real model content was rehashed.
- 2026-07-19, Windows, branch `phase1-implementation`: the non-Marker coverage gate passed 786
  tests (11 platform skips, 5 marker deselections) at 89.31% total coverage; transaction, write-lock,
  and verifier file thresholds all passed.

## Manual release checks

- [ ] Windows: first conversion and second-run skip; evidence: _not recorded_.
- [ ] macOS: first conversion and second-run skip; evidence: _not recorded_.
- [ ] Linux: first conversion and second-run skip; evidence: _not recorded_.
- [ ] Chinese and space-containing Zotero/Vault paths; evidence: automated fake E2E exists, desktop
  confirmation _not recorded_.
- [ ] Real Zotero database remains byte-for-byte unchanged/read-only; evidence: _not recorded_.
- [x] First real Marker conversion produces article, assets, and manifest; evidence: automated
  Windows release gate recorded above.
- [ ] Sequential batch continues after one item fails; evidence: desktop execution _not recorded_.
- [x] Matching input skips without changing the article hash; evidence: automated Windows release
  gate recorded above.
- [ ] `--force` performs a full conversion; evidence: _not recorded_.
- [ ] Metadata refresh changes frontmatter only; evidence: _not recorded_.
- [ ] Force, refresh, verify, and ordinary reconversion preserve `notes.md`; evidence: _not recorded_.
- [ ] Two simultaneous writes to one Vault: exactly one obtains the lock; evidence: _not recorded_.
- [ ] Terminal and Obsidian simultaneous writes: exactly one obtains the lock; evidence: _not recorded_.
- [ ] Stale lock clears only after PID/start-time verification; evidence: _not recorded_.
- [ ] Recovery exercises every journal state: `staging_created`, `staging_validated`,
  `backup_move_pending`, `backup_moved`, `promotion_pending`, `promoted`,
  `backup_cleanup_pending`, `completed`, `rollback_pending`, `rollback_completed`, and
  `rollback_failed`; evidence: automated matrix exists, manual crash exercise _not recorded_.
- [ ] Completed-invalid output preserves journal/evidence and follows source availability rules;
  evidence: _not recorded_.
- [ ] Repair never adopts a user-edited body by rewriting manifest hashes; evidence: _not recorded_.
- [ ] `clean-temp` conservatively deletes only owned stale data; evidence: _not recorded_.
- [x] Model cache is reused by cache-first Marker smoke and the second CLI launch; evidence:
  automated Windows Marker/release gates recorded above.
- [x] `doctor --full --rehash-models` reads and validates model content; evidence: automated Windows
  doctor gate recorded above.
- [ ] Tables, formulas, and images render in Obsidian; evidence: _not recorded_.
- [ ] Plugin exits running state after malformed JSONL and unexpected child-process exit; evidence:
  _not recorded_.

## Design section 22 evidence matrix

Statuses are `automated`, `release gate prepared`, or `manual pending`. File-level references mean
all named cases in that focused suite; representative test names are included where they clarify
the evidence.

### Frontmatter and metadata fingerprint

| Criterion | Evidence | Status |
| --- | --- | --- |
| All metadata fields are serialized and fingerprinted | `tests/unit/vault/test_frontmatter.py::test_frontmatter_and_fingerprint_share_one_field_mapping` | automated |
| Missing DOI and zero/one/many authors | `tests/unit/vault/test_frontmatter.py` schema matrix | automated |
| Chinese, quotes, colons, and newlines remain valid YAML | `tests/unit/vault/test_frontmatter.py` special-character cases | automated |
| Optional omission, order, UTF-8, and LF are stable | `tests/unit/vault/test_frontmatter.py` serialization cases | automated |
| Exact serializer/assembler LF ownership | `tests/unit/vault/test_frontmatter.py` newline matrix | automated |
| Refresh matches current Zotero metadata | `tests/integration/conversion/test_conversion_flow.py::test_real_full_skip_and_metadata_refresh_flow` | automated |

### Zotero and attachments

| Criterion | Evidence | Status |
| --- | --- | --- |
| Personal items, metadata, and collection keys | `tests/integration/zotero/test_repository.py::test_get_item_returns_full_metadata_and_hierarchical_collections` | automated |
| Missing/unreadable/unsupported DB and missing item | `tests/integration/zotero/test_repository.py` error cases | automated |
| Stored success; missing record/file and linked failure | `tests/unit/zotero/test_attachments.py` resolver error matrix | automated |
| Deterministic primary choice for multiple PDFs | `test_discovery_is_deterministically_sorted_by_frozen_ranking` | automated |
| Inspect returns candidates and selection reason | `tests/unit/cli/test_query_commands.py` inspect cases | automated |
| Explicit attachment override and ownership/linked rejection | `test_explicit_override_reason_is_carried_by_resolved_attachment`, `test_override_must_belong_to_expected_parent`, `test_linked_override_is_unsupported` | automated |
| Key/path/symlink/junction escapes rejected | `tests/unit/zotero/test_attachments.py` escape cases | automated |
| PDF magic accepted with metadata mismatch warning | `test_pdf_metadata_warning_matrix_for_discovered_candidates` | automated |
| Invalid PDF magic rejected | `test_rejects_non_pdf_magic` | automated |

### Conversion

| Criterion | Evidence | Status |
| --- | --- | --- |
| First single and sequential batch conversion | `tests/e2e/test_pipeline.py`; `test_real_cli_marker_pipeline_converts_then_skips` | automated / release gate passed |
| Marker failure preserves old output and batch continues | `test_marker_failure_preserves_real_existing_generated_and_has_no_journal`; `test_batch_continues_and_counts_all_five_categories` | automated |
| Pre-write failures create no journal/staging | `test_marker_failure_preserves_real_existing_generated_and_has_no_journal`, OutputBuilder failure unit cases | automated |
| Force reconverts and batch reuses model factory | `tests/unit/conversion/test_orchestrator.py` force case; `test_fake_batch_reuses_factory_and_isolates_workdirs` | automated |
| Explicit isolated item workdirs | `test_marker_owner_schema_and_item_directories`; fake batch E2E | automated |
| Marker 1.10.2 compatibility | `test_marker_1102_public_api_and_cache_first_conversion` | release gate passed |

### Manifest and incremental decisions

| Criterion | Evidence | Status |
| --- | --- | --- |
| Unchanged source/output skips | fake E2E convert-then-skip; real release E2E | automated / release gate passed |
| Changed content reconverts, including same size/mtime | `tests/unit/conversion/test_orchestrator.py` source-change cases | automated |
| Package/model/options changes reconvert | converter fingerprint parameter matrix in orchestrator/model fingerprint tests | automated |
| Normalizer/frontmatter/output schema changes reconvert | converter identity field matrix | automated |
| Stable canonical converter JSON and any-field sensitivity | `tests/unit/conversion/test_model_fingerprint.py`, manifest fingerprint tests | automated |
| Unknown model identity blocks skip/commit | `tests/unit/conversion/test_marker_adapter.py` identity failures | automated |
| First use hashes and atomically caches models | `tests/unit/conversion/test_model_fingerprint.py` cold-cache cases | automated |
| Unchanged startup reuses cache without content reads | model fingerprint warm-cache cases | automated |
| Only changed file is rehashed; add/delete invalidates | model fingerprint incremental cases | automated |
| Corrupt/incompatible/inconsistent cache is rebuilt safely | model fingerprint corruption cases | automated |
| Metadata mutation during hash retries then fails | model fingerprint stability cases | automated |
| Full rehash ignores cache and is deterministic | doctor/model fingerprint full-rehash cases; real doctor gate | automated / release gate passed |
| Metadata-only change selects refresh | `test_real_full_skip_and_metadata_refresh_flow` | automated |

### Transactions and recovery

| Criterion | Evidence | Status |
| --- | --- | --- |
| First promotion creates no backup | `test_promotion_replaces_existing_generated_and_preserves_notes_and_derived` first-import case | automated |
| Safe item-root creation and all begin failures | `tests/unit/vault/test_transaction_begin.py` | automated |
| Exporter rejects incomplete/mismatched handles | `tests/unit/vault/test_exporter.py` handle matrix | automated |
| First-import crash recovery uses no previous generated | `test_recovery_matrix` first-import cases | automated |
| Reconversion backup restores on invalid generated | `test_invalid_promoted_output_rolls_back_previous_generated` | automated |
| Every journal state | `test_recovery_matrix` and `test_journal_v2_has_timestamps_and_pending_applied_states` | automated |
| Pending/before/after/applied crash boundaries | `test_pre_promotion_crash_boundaries_are_restartable`, `test_crash_at_directory_rename_preserves_pending_journal` | automated |
| Generated/backup presence and first/reconversion matrix | `test_recovery_matrix` | automated |
| Corrupt/mismatched/ambiguous evidence stops | `test_recovery_rejects_ambiguous_or_corrupt_evidence` | automated |
| Rollback failure preserves scene | `test_rollback_failed_preserves_entire_scene` | automated |
| Interrupted/truncated atomic journal stays valid | `test_truncated_tmp_does_not_override_formal_journal`, transaction begin atomic-write cases | automated |
| Completed cleanup requires valid generated | cleaner and completed-invalid transaction cases | automated |
| Completed invalid article/assets preserve evidence/hash | `test_completed_invalid_two_phase_source_matrix_and_evidence_lifecycle` | automated |
| Completed-invalid repair depends on safe source/state | completed-invalid conversion and verifier integration cases | automated |
| Recovery source context combinations and error priority | orchestrator recovery-source unit cases | automated |

### Locks

| Criterion | Evidence | Status |
| --- | --- | --- |
| Double-click conversion admits one writer | `test_second_writer_cannot_acquire_same_vault` | automated |
| Plugin and terminal contention | plugin process tests plus desktop confirmation | manual pending |
| Different Vault hashes and aliases | `test_different_vaults_and_real_path_aliases_are_keyed_correctly` | automated |
| Live PID refuses stale clear | write-lock inspect/clear cases | automated |
| Dead PID stale clear is Vault-safe | `test_clear_stale_clears_only_verified_stale_lock` | automated |
| Double-read identity change stops delete | `test_clear_stale_double_reads_and_never_deletes_changed_lock` | automated |
| PID/start time distinguishes active and reuse | `test_inspect_detects_pid_reuse_and_uncertain_identity` | automated |
| Unavailable process identity is conservative | same inspect case | automated |
| Corrupt lock returns stable code | `test_release_preserves_corrupt_lock_and_maps_unlink_failure` and doctor cases | automated |
| Owner releases on normal/failure/exception paths | CLI task command release cases | automated |
| Metadata/file identity mismatch blocks non-owner | `test_release_requires_metadata_and_file_identity_owner` | automated |
| Replacement survives old-owner release | `test_release_swap_at_identity_conditioned_delete_preserves_replacement` | automated |
| Missing lock is warning | `test_release_missing_lock_is_structured_warning` | automated |

### Metadata body preservation and notes

| Criterion | Evidence | Status |
| --- | --- | --- |
| Refresh preserves body SHA and trailing newlines | `test_metadata_refresh_never_initializes_notes_and_preserves_owned_bytes` | automated |
| Article SHA changes while converted_at remains | metadata synchronizer unit/integration cases | automated |
| Damaged frontmatter: explicit stop, automatic full conversion | metadata synchronizer/orchestrator corruption cases | automated |
| Missing generated explicit refresh error | orchestrator refresh error case | automated |
| First success creates notes | notes unit tests and metadata transaction integration | automated |
| Force/refresh/verify preserve notes | notes, transaction, verifier integration cases | automated |
| Ordinary conversion does not recreate deleted notes | `tests/unit/vault/test_notes.py` deletion case | automated |
| Explicit init-notes recreates | notes unit and CLI task cases | automated |

### Markdown and paths

| Criterion | Evidence | Status |
| --- | --- | --- |
| YAML and local assets are safe and present | output builder/generated validator suites | automated |
| Traversal/absolute/file/query local references fail immediately | `tests/unit/conversion/test_markdown.py` unsafe matrix | automated |
| HTTP policy and orphan warning | Markdown normalizer policy cases | automated |
| Markdown/HTML/spaces/percent decoding | Markdown parser cases | automated |
| Code blocks ignored; embeds normalized | Markdown parser cases | automated |
| No temporary/absolute source paths | real Marker smoke and normalizer cases | release gate passed |
| Chinese and Windows-space paths | fake E2E plus attachment path cases | automated |
| Tables/formulas/images display in Obsidian | desktop rendering check | manual pending |
| Real-path output containment | paths/exporter/directory-handle suites | automated |

### Protocol

| Criterion | Evidence | Status |
| --- | --- | --- |
| Queries emit one JSON document | CLI query and ProtocolOutput tests | automated |
| Tasks emit clean JSONL and stderr isolation | `test_protocol_isolation_for_query_and_jsonl_success` | automated |
| UTF-8 LF on Windows/POSIX | ProtocolOutput/writer newline tests | automated |
| run_cli/console/module error parity | `tests/integration/cli/test_entrypoints.py` | automated |
| TaskProtocolSession lifecycle and single INTERNAL_ERROR | `tests/unit/protocol/test_session.py`, CLI run tests | automated |
| Run/item failure semantics | protocol event/session tests | automated |
| One terminal per started item and accurate batch | CLI task command cases | automated |
| Success/skip warnings always arrays | outcome reporting/protocol tests | automated |
| Four skip warning shapes | outcome reporting tests | automated |
| All warning sources propagate | outcome reporting, notes, transaction, attachment tests | automated |
| Five exclusive summary counts match events | `test_summary_uses_five_mutually_exclusive_counts`, batch integration | automated |
| Plugin does not remain running after process failure | plugin child-process state tests; desktop confirmation | automated / manual pending |
| Plugin rejects invalid run/sequence/lifecycle | plugin protocol state-machine tests | automated |

### Doctor and clean-temp

| Criterion | Evidence | Status |
| --- | --- | --- |
| Default doctor does not load/download Marker | `tests/unit/diagnostics/test_doctor.py` | automated |
| Full doctor loads and converts when cached | doctor unit plus real Marker gate | release gate prepared |
| Missing models returns download-required without stdin | doctor unit cases | automated |
| Download requires full plus explicit flag; failure stable | doctor unit cases | automated |
| Full reuses cache; rehash forces full read | doctor/dependency/model fingerprint cases | automated |
| Rehash neither downloads nor works without full | doctor CLI cases | automated |
| Transaction residue and stale lock are reported | doctor tests | automated |
| Safe old transaction and Marker temp cleanup | `tests/integration/diagnostics/test_cleaner.py` | automated |
| Active/uncertain/rollback_failed retained | cleaner integration cases | automated |
| Generated/derived/notes never deleted | cleaner and transaction ownership cases | automated |
| clean-temp JSONL with run_completed summary | `test_clean_temp_result_uses_distinct_protocol_terminal` | automated |

### Verify repair

| Criterion | Evidence | Status |
| --- | --- | --- |
| Deterministic recovery/migration/refresh/full conversion | verifier integration suite and production callbacks tests | automated |
| Hashes verify/report but never adopt unknown body | `test_repair_never_adopts_modified_body_when_source_unavailable` | automated |
| Body mismatch source-available full conversion; unavailable report | verifier decision matrix | automated |
| Frontmatter-only article difference refreshes; otherwise full | `test_article_hash_change_with_same_body_uses_metadata_refresh` and decision cases | automated |
| Edited/missing/unsafe output repaired only with determinate source/state | verifier integration cases | automated |
| Notes and derived remain unchanged | `test_repair_does_not_modify_notes_or_derived` | automated |
| Ambiguous/corrupt/unknown source is report-only | `test_invalid_journal_and_multiple_backups_are_report_only` | automated |
| Zotero DB untouched and paths contained | repository query-only and verifier containment cases | automated |

### Pagination

| Criterion | Evidence | Status |
| --- | --- | --- |
| Equal timestamps sort by item key | `test_keyset_cursor_orders_equal_timestamps_by_item_key` | automated |
| Cursor version/base64/field validation | repository cursor validation cases | automated |
| SQL keyset matches date DESC/key ASC | repository pagination integration cases | automated |
| Concurrent additions/modifications have stable tie-breaker | repository pagination mutation cases | automated |
