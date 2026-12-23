# RecallHub Development Instructions

Last reviewed: 2026-10-10

`AGENTS.md` and `CLAUDE.md` must stay functionally identical. Update both in the same change.

## What This Repo Is Now

RecallHub is no longer just the original `examples/` RAG prototype. The active product is:

- `backend/`: production FastAPI API, orchestration, providers, services, auth, backups, cloud sync, search, and admin endpoints.
- `frontend/`: production React 19 + TypeScript + Vite 8 (Tailwind CSS 4, Vitest 5) UI with tenant-aware branding and feature gating.
- `backend/workers/ingestion_worker.py`: background ingestion worker that keeps the API responsive.
- `src/`: still important shared Python code for ingestion, profiles, CLI tooling, and settings integration used by the worker and some backend flows.
- `docker-compose.yml`: the main multi-tenant dev/runtime stack.
- `backend/providers/` and `backend/routers/cloud_sources/`: Google Drive, Dropbox, WebDAV, email, Airbyte-backed sources, OAuth, sync, and cache flows.
- `backend/agent/`: orchestrator-worker agent system with the legacy strategies registry and federated search.
- `backend/agent/strategy/`: **Strategy OS** — config-driven DAG runtime, business context resolver, exploration modes, spec/state stores. The active strategy subsystem.
- `backend/scheduler/`, `backend/evaluation/`, `backend/cli/`: Strategy OS overnight exploration scheduler, evaluation/judging system, and `quellexctl` CLI.

Treat these as supporting or reference material unless the task explicitly targets them:

- `examples/`
- `.claude/reference/`
- older screenshots, generated assets, and exploratory scripts
- `README.md` when it disagrees with the production code

If docs and code disagree, trust the current code first, then fix the docs.

## Architecture Map

- API entrypoint: `backend/main.py`
- Main settings surface: `backend/core/config.py`
- Security middleware and auth rules: `backend/core/security.py`, `backend/routers/auth.py`
- DB manager: `backend/core/database.py`
- Search endpoints: `backend/routers/search.py` (query embeddings go through `backend/services/query_embedding.py`, which applies the model family's query prefix, e.g. for EmbeddingGemma; `EMBEDDING_QUERY_PREFIX` overrides or disables it; they are retried with backoff and can use a second embedder through `QUERY_EMBEDDING_URL`, compose profile `embedder-query` on port 11091). Queries naming an Austrian legal identifier (`FN 404945h`, `EZ 52` + `KG 11029`, `13 U 39/16v`) take the identifier path of `backend/services/identifier_search.py` in both `hybrid_search` and `FederatedSearch._search_database`: wider candidate windows, one exact phrase query on `text_index` plus a regex match on the documents' `source`/`title` (the number of a Firmenbuchauszug survives only in its file name), both pinned ahead of the RRF list, copies collapsed by `(content_hash, chunk_index)` into `metadata.locations`; a statute citation or statute name with a year (`§ 1 TKG 2021`, `Art 6 EMRK`, `TKG 2021`) additionally replaces the fuzzy text stage with phrase clauses without pure-number tokens (`plan_text_stage`), matches the cited section in documents named after the statute, and guarantees the vector top-3 a place in the window (`semantic_guarantee`, F34); ordinary queries are untouched (`docs/04-EMBEDDING_AND_QUERY_SYSTEM.md`, "Identifier Queries"). Every text stage (search router, chat `perform_search`, `FederatedSearch`) builds its `text` operator with `backend/services/text_query.py`: fuzzy `maxEdits 2, prefixLength 3, maxExpansions 20` on the first 15 distinct terms, at most 60 terms, one retry without fuzziness when Atlas answers `maxClauseCount`, then 400 instead of 500 (F56, `docs/04`, "Long queries and the clause limit")
- Chat/session APIs: `backend/routers/chat.py`, `backend/routers/sessions.py`
- Fleet Ask history (Quellex only, read-only): `fleet_history` in `backend/routers/sessions.py` shows the signed-in owner's Fleet Ask turns as chat sessions. The turns are written by the separate FleetAsk tool (not part of this repo) into `rag_fleet_historian_6552.fleet_ask_turns`; `GET /api/v1/sessions?folder_id=fleet-ask` lists the threads, `GET /api/v1/sessions/fleet-…` returns one with its messages and quoted sources, and every non-GET request on a `fleet-` session id gets 403 (`protect_fleet_history`, a router-level dependency). It answers 404 unless the tenant is `quellex`, `REQUIRE_AUTH` is on and the user is active. The database, collection and profile names (`fleet-historian-6552`) are literals in the router for now. UI: `frontend/src/components/FleetHistory.tsx` (sidebar group in `Layout.tsx`, transcript instead of the chat input in `ChatPageNew.tsx`); tests `backend/tests/test_fleet_history.py`, `frontend/src/components/FleetHistory.test.tsx`
- Federated/orchestrated agent (legacy): `backend/agent/orchestrator.py`, `backend/agent/strategies/` (plural, legacy `BaseStrategy` registry)
- Strategy OS runtime: `backend/agent/strategy/` (singular), `backend/agent/strategy/nodes/`, `backend/agent/strategy/strategy_runner.py`, `backend/agent/strategy/spec_store.py`
- Strategy OS routers: `backend/routers/strategy_specs.py`, `backend/routers/evaluation.py`, `backend/routers/scheduler.py`
- Strategy OS configs: `backend/config/strategy_specs/`, `backend/config/capabilities/`, `backend/config/answer_contracts/`, `backend/config/tenant_strategy_policies/`
- Strategy OS scheduler & evaluation: `backend/scheduler/scheduler_daemon.py`, `backend/evaluation/runner.py`, `backend/evaluation/composite_scorer.py`
- Synthetic Austrian law-firm test corpus generator: `backend/evaluation/synthetic_corpus/` (`python -m backend.evaluation.synthetic_corpus` or `quellexctl synth`; areas, case seeds, prompts and fee tables are JSON/Jinja data under `data/`), documented in `docs/20-SYNTHETIC_CORPUS.md`; its benchmark telemetry sampler is `resources.py` (GPU, host, containers, Ollama) and the one-page HTML telemetry report is `telemetry_html.py` (`quellexctl synth bench-telemetry`)
- Strategy OS observability: `backend/services/runtime_profiler.py`, `backend/services/activity_tracker.py`, `backend/services/resource_snapshot.py`
- Host telemetry history (superadmin): Windows host agent `installer/host-agent` (.NET 8 service; tests `installer/host-agent.Tests`; install `installer/scripts/Install-HostAgent.ps1`, optional PawnIO driver for CPU temperatures) writing `host_samples`; the agent also runs the embedder watchdog `installer/host-agent/EmbedderWatchdog.cs` (agent 1.2.0: a timed embedding probe of `rag-embedder-gpu`/`rag-embedder` on 11090 and `rag-embedder-query` on 11091 every minute, container restart through the Docker Engine API after 5 slow probes ≥ 5 s over ≥ 4 min with the container's mean CPU ≥ 0.5 cores, 5 min warm-up, one restart per 30 min, `Agent:EmbedderWatchdog` options; report in `host_control` `_id: "embedder_watchdog"`, read by `backend/services/embedder_watchdog.py` for `GET /api/v1/system/embedder-watchdog` and the Configuration page's Embedding Settings line; `docs/12-TELEMETRY_SYSTEM.md`, "Embedder watchdog"); activity events from `backend/services/activity_events.py` and the pipeline hooks `src/ingestion/telemetry_hooks.py`; store/analysis `backend/services/telemetry_store.py`, `telemetry_analysis.py`, `telemetry_report_html.py`; MongoDB statistics sampler `backend/services/db_stats.py` (`db_samples` every `DB_STATS_INTERVAL_MINUTES`, one process per host via the `telemetry_leases` lease; database/liveness anomaly rules in `telemetry_analysis.py`) and the widget's overview `backend/services/telemetry_overview.py`; API `backend/routers/telemetry_history.py` (`/history`, `/anomalies`, `/db-stats`, `/overview`) and `GET /api/v1/system/host-stats` (widget `frontend/src/components/HostStatsWidget.tsx`); page `frontend/src/pages/TelemetryHistoryPage.tsx` with `frontend/src/components/telemetry/DbStatsSection.tsx`; `quellexctl telemetry` (incl. `db`); documented in `docs/12-TELEMETRY_SYSTEM.md`
- `quellexctl` CLI: `backend/cli/main.py`, `backend/cli/strategy_commands.py`, `backend/cli/eval_commands.py`, `backend/cli/phase6_commands.py`, `backend/cli/bench_commands.py`
- Embedding benchmark & validation checks: `backend/services/embedding_benchmark.py`, `backend/services/embedding_checks.py`, `backend/routers/embedding_benchmark.py`, `quellexctl bench embeddings`, `scripts/benchmark-embeddings.ps1`
- GPU thermal / mixed-placement stress test: `backend/services/gpu_stress.py`, `backend/cli/stress_commands.py`, `backend/config/gpu_stress/`, `quellexctl bench gpu-stress`, `scripts/gpu-stress.ps1`
- Ingestion API: `backend/routers/ingestion.py` (UI-started jobs are queued for the ingestion worker when one is alive, `INGESTION_UI_JOB_RUNNER` auto|worker|api via `backend/services/worker_liveness.py`; the pause/resume/stop endpoints reach a worker job through its `control_command`; the status, the `/events/stream` metrics and the machine-stats widget share the per-extension ETA of `backend/services/ingestion_eta.py`, fed by `queue_by_extension` / `processed_by_extension` on the job)
- Ingestion worker: `backend/workers/ingestion_worker.py`
- Ingestion pipeline and chunking: `src/ingestion/` (chunker budget `CHUNK_MAX_TOKENS`, default 1024, embedder limit `EMBEDDING_MAX_TOKENS` 2048, in `src/ingestion/chunker.py`; a resumed job skips its own `failed_documents` unless a `retry_*` flag asks for that error type (`failed_paths_of_job`; a file with records of several types is judged by its newest record, and a new failure closes the file's open rows of other types); reader placeholders `[Error: …]` raise `UnreadableFileError` and are never stored, existing ones are purged with `quellexctl ingest purge-placeholders` (`backend/services/placeholder_purge.py`); pure scans are recorded as `image_only_pdf` / `image_only_pdf: true` in the stats; Tesseract orientation detection runs once per page in `src/ingestion/ocr_tesseract.py`; `SUPPORTED_INGESTION_EXTENSIONS` is the canonical file filter, also behind the API's glob patterns via `_supported_file_patterns()`; readers for the law-firm legacy formats `.rtf` (striprtf), `.dot`/`.dotx`, legacy `.xls` (xlrd), `.mht`, multi-page TIFF, the DOS-era text files `LEGACY_TEXT_EXTENSIONS`, `.wvb`/`.mtt` sniffing, and the `._` AppleDouble skip are documented in `docs/26-FORMAT_EDGE_AUDIT.md`; PowerPoint (2026-11-19, `docs/26`, "PowerPoint"): legacy `.ppt` decks are read from their record stream by `ppt_binary_text` in `src/ingestion/office_fallbacks.py` (`_read_ppt_file`; a photo deck without text has its `Pictures` stream OCRed through `ppt_binary_pictures`), picture-only `.pptx` decks go through the same picture OCR as picture-only `.docx` files (`_ocr_picture_blobs`), and a `.pptx`/`.docx` package cut off by an interrupted copy is salvaged from its local file headers (`truncated_ooxml_text`, `_salvage_truncated_package`, recorded as `ooxml_repair: truncated`)); the Docling models it needs are baked into `backend/Dockerfile.base` under `DOCLING_ARTIFACTS_PATH` (add new docling models there, no runtime download fallback; the Whisper checkpoint `large-v3-turbo.pt` for media transcription too, `WHISPER_MODELS` build arg; `docs/15-DOCKER_BUILD_GUIDE.md`)
- Image-only (pure scan) PDFs are OCRed in both ingestion loops; the concurrent loop's pre-check that skipped them is opt-in via `INGEST_SKIP_IMAGE_ONLY_PDF` (`skip_image_only_pdf_enabled` in `src/ingestion/ingest.py`, default off); audited in `docs/26-FORMAT_EDGE_AUDIT.md`. Scanned pages whose OCR text Docling 2.142 attaches to a `PictureItem` (so the chunker sees nothing), or returns empty, get their text back after the conversion through `src/ingestion/scan_text_fallback.py` (`_recover_scan_text` in the PDF branch of `_read_document`; only pages without body text; `picture_children` copies the picture's text children into the body, `full_page` runs one Tesseract pass on the pypdfium2 render; recorded as `ocr_fallback` in `ingestion_stats`, carried from the conversion worker through `note_conversion` / `ConversionHandle.notes`); F35 in `docs/26-FORMAT_EDGE_AUDIT.md`. Since the `no_chunks` audit of 2026-11-19 (the same doc) headings do not count as body text and a page below 50 body characters gets the picture children and, for a scan, the full-page pass at falling scales; images get the same recovery (`recover_image_text`, `_recover_image_text` in the image branch); a file read without any text is the `image_no_text` / `empty_file` outcome (`IngestionResult.no_text`, `NO_TEXT_OUTCOMES`: success stats counted in `images_without_text` / `empty_files`, no `failed_documents` row, never retried), and `no_chunks` means text was extracted but no chunk resulted (the chunker falls back to the Markdown for headings-only documents)
- Media transcription (2026-11-07): audio files and the audio track of videos (ffmpeg) are transcribed with Whisper through Docling's ASR pipeline under the performance config's `media` section (`backend/services/media_config.py`; defaults `INGEST_MEDIA_*` / `ingest_media_*` in `src/settings.py`; `MediaConfig` / `resolve_media_config` in `src/ingestion/ingest.py`): `max_concurrent` media slots (default 2, taken before a file slot, so transcriptions never occupy every slot; under process isolation that many dedicated media worker processes keep the Whisper model loaded, `WorkerInit.media_worker` / `enable_media_model_cache`), `threads` per transcription (`torch_thread_limit`), `device` auto|cpu|cuda (CUDA via `docker-compose.media-gpu.yml`: a GPU for the ingestion worker only, with `INGEST_DOCLING_DEVICE=cpu` keeping the Docling models off it; a GPU failure retries on the CPU), `model` (baked into the image, a missing checkpoint is an error, never a download), `language` (default detect), `defer` (record as `media_deferred` for a later run), duration-based budget (`media_budget_seconds`, ffprobe). The media run `retry_media` (`IngestionStartRequest`, queue/schedule requests, Ingestion page filter "Transcribe Media", the Configuration page's "Media Transcription" block, `quellexctl ingest queue-media` via `backend/services/media_run.py`) processes only audio/video files (`media_only`) and retries `media_deferred` records; job counter `media_deferred_files`. Documented in `docs/04-EMBEDDING_AND_QUERY_SYSTEM.md`, "Media transcription"
- Tiny raster images (2026-11-19): a `.gif`/`.png`/`.jpg`/`.bmp`/`.webp`/`.tif` file below the performance config's `images.min_pixels` (default 10,000 = 100 x 100, from the file header) or `images.min_bytes` (default 1,024) is recorded as `tiny_image` without a Docling conversion (`ImagePolicy` / `resolve_image_policy` / `tiny_image_reason` in `src/ingestion/ingest.py`, applied in both loops before hashing; typed section `backend/services/image_policy.py`; defaults `INGEST_IMAGE_MIN_PIXELS` / `INGEST_IMAGE_MIN_BYTES`, `ingest_image_*` in `src/settings.py`; job counter `tiny_images`, `FileClassification.TINY_IMAGE`, not part of `failed_files`; a run with `retry_tiny_images` converts the records). An animated GIF is OCRed as its first frame only (`prepare_image_for_docling`), and a non-image under an image name (CSS saved as `site.gif`) is an unreadable file (`NotARasterImageError`), not a CSV table. Documented in `docs/26-FORMAT_EDGE_AUDIT.md`, "Tiny raster images", and `docs/04`, "Tiny raster images"
- Email (.msg/.eml) attachment extraction: off by default; `MSG_EXTRACT_ATTACHMENTS` (+ `MSG_ATTACHMENT_MAX_MB`, `MSG_ATTACHMENT_MAX_COUNT`) opens attachments and appends their extracted text (`resolve_msg_attachment_config` / `extract_email_attachment_text` in `src/ingestion/ingest.py`); audited in `docs/26-FORMAT_EDGE_AUDIT.md`
- Ingestion throughput: every run converts on one shared thread pool sized from the Configuration page's performance config (`ingestion_config.performance_config`: `thread_pool_workers`, never below `max_concurrent_files`, max 32; `DocumentIngestionPipeline.configure_executor` / `resolve_thread_pool_workers` in `src/ingestion/ingest.py`); CPU threads per Docling model (`docling_num_threads`) and per Tesseract process (`OCR_OMP_THREAD_LIMIT`, applied through the wrapper from `tesseract_command()` in `src/ingestion/ocr_tesseract.py`) are shared across the pool; Docling accelerator options always come from `docling_accelerator_options()` (a dict there broke every conversion on a GPU); UI-started jobs run inside the API process, not the worker. Measurements and tuning in `docs/04-EMBEDDING_AND_QUERY_SYSTEM.md`, "Parallel conversions"
- Ingestion load profiles (2026-10-28): the performance config's `load_profile` is `server_room` (the full `max_concurrent_files` around the clock) or `office` (`office_hours.max_concurrent_files` files at once on the office days between `office_hours.start` and `office_hours.end` in `office_hours.timezone`, default `INGESTION_OFFICE_TIMEZONE`; the full number at night and over the weekend) or `office_lite` (the same hours with `office_hours.lite_max_concurrent_files`, default 4). `backend/services/ingestion_schedule.py` resolves it (`effective_limits`, `ConcurrencyController`); the concurrent file loop takes the limit from `ConcurrencyController.current` before every file (`SlotLimiter` in `src/ingestion/ingest.py`, the `slot_limit` argument of `ingest_documents`) and the API runner and the worker re-read the stored config every minute, so a profile switch on the Configuration page reaches a running job; the thread pool and the conversion worker processes stay sized for the maximum. The job status carries `load_period` and `concurrency_slots`. `office_hours.cap_cpu_boost` additionally asks the host agent to cap the CPU clock during office hours (Windows power plan 99 % / boost off, lifted afterwards): the API publishes the desire into `recallhub_telemetry.host_control` (`backend/services/power_plan_control.py`, `GET /api/v1/system/power-plan`), `installer/host-agent/PowerPlanControl.cs` applies it with `powercfg`; `scripts/Set-CpuBoostCap.ps1` does it by hand. Measured 2026-10-28: cool (28-35 W, 55 °C) but about a tenth of the indexing pace. Documented in `docs/04-EMBEDDING_AND_QUERY_SYSTEM.md`, "Load profiles" / "Clock cap", and `docs/12-TELEMETRY_SYSTEM.md`, "Power plan control"
- Timed-out conversions, per-file stats and same-run copies (2026-10-24; F1/F2/F4 of `docs/system-validation/INGESTION_PROMPT_TEST_LOG_2026-10-24.md`): with the performance config's `process_isolation_enabled` (default on; `INGEST_PROCESS_ISOLATION` for CLI runs) the concurrent loop converts in killable worker processes (`src/ingestion/conversion_workers.py`, one per file slot, `spawn`), a timed-out file's worker is killed and its slot freed; on the thread pool a timed-out conversion keeps its slot until the thread ends. The conversion budget starts when the conversion starts, stops when it returns and scales with the CPU share of one conversion (`conversion_budget_factor`); since 2026-10-28 (F43/F44) chunking + embedding + storing have their own work-derived budget (`indexing_budget`, `INGEST_EMBED_BUDGET_FLOOR_SECONDS`/`_MARGIN`/`_MAX_SECONDS`), a document whose embedding runs late is stored with the chunks embedded so far (`error_type: partial`, `metadata.chunks_pending`) and finished from the run's embedding backlog after the round, a conversion timeout is recorded on the first attempt (`retry_count`, later attempts replace the record), and a retry lifts the budget cap per attempt (the last retry of a PDF drops the table-structure stage, `retry_conversion_options`). Since 2026-11-03 the OCR repair and the chunking of a converted document run on a two-thread pool off the event loop under `INGEST_CHUNK_BUDGET_SECONDS` (600 s from the end of the conversion; `_run_post_conversion`), a file still chunking after that is recorded as `error_type: timeout` (`ChunkingTimeoutError`, not retried within the run) while the chunker's `DeadlineTokenizer` stops the thread at the same deadline, and tables above `TABLE_PRESPLIT_FACTOR` x `CHUNK_MAX_TOKENS` tokens are cut into row windows before the HybridChunker (`presplit_large_tables`): its column split re-tokenized a 2,670 x 32 sheet for hours on the loop thread and froze the API (`docs/04`, "Chunking off the event loop"). Per-file stats reach `ingestion_stats`/`failed_documents` during the run (`IngestionStatsRecorder`; `INGEST_STATS_FLUSH_FILES`/`INGEST_STATS_FLUSH_SECONDS`, 25 files / 60 s) and the job counters follow them (`backend/services/ingestion_counters.py`); a copy of a file still in flight is deferred and then skipped as a duplicate. Details in `docs/04-EMBEDDING_AND_QUERY_SYSTEM.md`, "Timed-out conversions"
- Post-ingestion validation and improvement cycle 1 (2026-11-11, `docs/27-POST_INGESTION_VALIDATION.md`): reader placeholders (`src/ingestion/placeholders.py`: `[Error:`/`[Skipped:` = failed read; `[Document:`, `[Empty email:`, `[Image:`, `[Audio:`, `[Video:` = no text) are never stored, and `quellexctl ingest purge-placeholders` removes the stored ones; discovery skips `~$` Office owner files next to `._` forks (`is_sidecar_file`); readers go by content (`.doc` that is a `.docx` container, RTF or text; `.eml` that is an Outlook container; Office packages with backslash member names; small Word 6/95 files `antiword` rejects; picture-only `.docx` files are OCRed: `src/ingestion/office_fallbacks.py`) and a failed read names its cause (`read_error_cause`, `pdf_open_problem`); `documents.content` is capped at `INGEST_MAX_DOCUMENT_CONTENT_MB` (default 8) while all chunks are stored, the new version of a document is saved before the old one is deleted, and a document without an embedded chunk is a failed file (`EmbeddingFailedError`; chunks the embedder rejects go to the embedding backlog); the ordinary MongoDB indexes are created when a run starts (`src/ingestion/indexes.py`; add new query fields there); an indexed file resolves its open `failed_documents` rows, a repeated failure updates its row and a failure of another type closes the older rows; a job document keeps at most `JOB_DOCUMENT_LOG_LINES` log lines (`backend/core/ingestion_jobs.py`: it is rewritten on every progress update); every search pipeline joins title, source and content hash of the parent document only (`document_lookup_stage`), and ordinary hybrid queries collapse copies into `metadata.locations` and drop stored placeholders, and on a tie in the fusion the text hit precedes a vector-only hit (`fused_order`, used by the search endpoint and the chat path's fusions; `backend/services/search_results.py`). `quellexctl ingest tidy-failures` resolves failure records of indexed files and merges repeated ones, across error types since 2026-11-19 (`backend/services/failed_documents_tidy.py`). Retrieval and chat benchmarks built from a live index (known-item probes per file type, variants, identifiers, negatives, multi-document questions): `scripts/retrieval-benchmark/`
- Word files by content (2026-11-19, `docs/26-FORMAT_EDGE_AUDIT.md`, "Follow-up 2026-11-19"): every `.doc`/`.docx`/`.dot`/`.dotx`/`.wbk` is sniffed first (`sniff_container` / `_read_word_file_by_content` in `src/ingestion/ingest.py`): PDFs and pictures under Word names go to their readers through a renamed copy, OLE2 and Word 2 files named `.docx` to the `.doc` reader, which tells the container apart with `ole_container_kind` (`src/ingestion/office_fallbacks.py`: Word, Outlook `.msg`, Excel, `EncryptedPackage`, damaged, other) before `antiword` runs; `antiword` output is decoded with replacement; a Word binary without body text gets its text-box story (`word_binary_text`) and the OCR of its embedded pictures (`ole_embedded_images`); Word 2.x files use `word2_binary_text`; a package Docling rejects falls back to `docx_plain_text`; a template package is recognised by its content type (`ooxml_main_part_kind`) whatever its name; zero-byte files and owner files without `~$` are empty documents. A password-protected file (`password-protected` in the cause, `placeholder_error_type`) is recorded with `error_type: "encrypted"` (`UnreadableFileError.error_type`), counted under the job's `error_files` and never retried by a `retry_*` flag. Tests: `backend/tests/test_word_content_dispatch.py`
- Pre-ingestion estimator: `backend/services/ingestion_estimator.py`, `GET /api/v1/profiles/{key}/ingest/estimate` (in `backend/routers/profiles.py`), `quellexctl ingest estimate` (`backend/cli/ingest_commands.py`), the estimate line in `frontend/src/pages/IngestionManagementPage.tsx` (`ingestionApi.estimate`); documented in `docs/22-DOCUMENT_FOLDERS_AND_SHARES.md`
- Profiles and tenant-aware model selection: `backend/routers/profiles.py`, `profiles.yaml`, `src/profile.py`
- Profile document folders and network shares: `backend/services/document_folders.py` (`DOCUMENT_ROOTS` validation + browsing), `GET /api/v1/profiles/folders/browse`, `frontend/src/components/ServerFolderPicker.tsx`, the whole `./mounts` folder mounted at `/app/mounts` in `docker-compose.yml`, `docker-compose.shares.example.yml` + `installer/scripts/Add-NetworkShare.ps1` (CIFS volumes, loaded by `Start-Services.ps1`/`Stop-Services.ps1`/tray `ServiceManager.cs`); documented in `docs/22-DOCUMENT_FOLDERS_AND_SHARES.md`
- Cloud source providers and registry: `backend/providers/`, `backend/providers/registry.py`
- Backups: `backend/services/backup_service.py`, `backend/routers/backup.py`
- Network access / login enforcement: `backend/core/auth_middleware.py` (`REQUIRE_AUTH`), `gateway/Caddyfile.template` + the `gateway`/`gateway-quellex` Compose services (TLS edge, `BIND_ADDRESS`), `frontend/src/components/StartPage.tsx` + `RequireAuth.tsx` (tenant `startPage` / `requireAuth`), `installer/tray-app/LanNameAdvertiser.cs` + `Branding.cs`, `installer/scripts/Configure-LanAccess.ps1`, `Configure-Uplinks.ps1` (two adapters: metrics, routes, firewall scope), `Switch-DefaultUplink.ps1` (which uplink carries the default route: the customer LAN normally, since AnyDesk/Tailscale cannot be bound to an adapter; the separate Internet uplink only for the duration of a big Ollama/docker pull, `-Via Internet` / `-Via Lan`), `Export-LanCertificate.ps1`, `Write-TrayConfig.ps1`; documented in `docs/21-LAN_ACCESS.md`
- Frontend API client: `frontend/src/api/client.ts`
- Frontend tenants: `frontend/src/tenants/configs/`
- Frontend tests and MSW setup: `frontend/src/test/`
- Documentation: top-level master spec `01-SYSTEM_BLUEPRINT.md`; numbered blueprint set in `docs/` (`02-SYSTEM_BLUEPRINTS.md` … `27-POST_INGESTION_VALIDATION.md`). Strategy OS deep-dive is `docs/07-STRATEGY_OS_OVERVIEW.md` through `docs/11-EXPLORATION_AND_SCHEDULER.md`. Non-scan format/edge-case ingestion audit is `docs/26-FORMAT_EDGE_AUDIT.md`. The validation of the completed law-firm index, its benchmark and improvement cycle 1 are `docs/27-POST_INGESTION_VALIDATION.md`.

## Non-Negotiable Rules

1. Prefer production paths over prototype paths.
   If a feature exists in both `backend/` and `src/` or `examples/`, modify the production path unless the task explicitly says otherwise.

2. Keep `AGENTS.md` and `CLAUDE.md` in sync.
   Drift between them creates bad automation behavior.

3. Do not introduce new `motor` usage.
   This repo already has mixed Mongo async clients. For new code, prefer `pymongo.AsyncMongoClient`. MongoDB officially deprecated Motor on May 14, 2025 in favor of PyMongo Async.

4. Do not put secrets in code, committed config, or Vite-exposed env vars.
   `VITE_*` values are bundled client-side. Never store tokens, passwords, or private URLs there.

5. Keep ingestion off the request path.
   Heavy document conversion, embedding generation, and file traversal belong in the ingestion worker or dedicated async/background flows, not synchronous API handlers.

6. Preserve tenant-aware behavior.
   This repo runs RecallHub and Quellex variants. Do not hardcode branding, routes, or feature flags in the frontend when tenant config already exists.

7. Extend typed contracts instead of bypassing them.
   Use Pydantic models for Python request/response boundaries and typed TS interfaces in the frontend API layer.

## Current Development Workflow

### Python environment

Prefer `uv`:

```powershell
uv sync
uv run pytest backend/tests -v
```

Use `uv run` for project commands. `uv` automatically keeps the environment aligned with the lockfile and project metadata.

### Frontend environment

```powershell
npm --prefix frontend install
npm --prefix frontend run dev
npm --prefix frontend run lint
npm --prefix frontend run test:run
npm --prefix frontend run build
```

`frontend/package.json` defines the canonical scripts. `build` also type-checks via `tsc && vite build`. Since 2026-10-23 `tsc` is the native TypeScript 7 compiler (`@typescript/native`, an npm alias of `typescript@7`), while the `typescript` package is an alias of `@typescript/typescript6`: TypeScript 7 ships no JavaScript API yet, and typescript-eslint, the editor and other tooling need the 6.x API. Drop the alias once typescript-eslint supports TypeScript 7.1+. `tsconfig.json` has no `baseUrl` (removed in TS 7).

### Docker dev stack

Main profiles from `docker-compose.yml`:

```powershell
docker compose --profile recallhub up -d
docker compose --profile quellex up -d
docker compose --profile recallhub --profile quellex up -d
docker compose --profile recallhub --profile embedder up -d      # + local llama.cpp embedding server (CPU)
docker compose --profile recallhub --profile embedder-gpu up -d  # + NVIDIA variant (needs NVIDIA Container Toolkit)
```

The Compose project name is pinned (`name: recallhub`) and every service has an explicit `image:` (`recallhub-backend`, `recallhub-ingestion-worker`, `recallhub-frontend`, `recallhub-frontend-quellex`), so container, network and image names do not depend on the checkout folder. Only one folder per machine can own the stack; both tenants are profiles of that one stack. The offline installer (`scripts/INSTALL.ps1`, `scripts/full-backup.ps1`, `installer/scripts/*.ps1`) relies on these names - see `docs/14-OFFLINE_DEPLOYMENT.md` and `docs/19-INSTALL_TEST_POSTMORTEM.md`.

The llama.cpp embedder (`embedder` / `embedder-gpu` profiles) is opt-in in offline packages: `scripts/full-backup.ps1 -IncludeEmbedder [-EmbedderVariant cpu|gpu|both]` exports the server image(s) and the `embedder_models` volume (`scripts/export-embedder-models.ps1`), `INSTALL.ps1` / `full-restore.ps1 -Embedder auto|none|cpu|gpu` seed the volume through `installer/scripts/Import-EmbedderModels.ps1`, and the hardened installer takes `"embedder": { "enabled": true }` in `installer/config.json` (`installer/build.ps1 -IncludeEmbedder`). Details in `docs/04-EMBEDDING_AND_QUERY_SYSTEM.md`, section "Local Embedding Server".

Default local ports:

- MongoDB Atlas Local: `11017`
- RecallHub backend/frontend: `11000` / `11080`
- Quellex backend/frontend: `11001` / `11081`
- Airbyte web/API/builder when enabled: `11020` / `11021` / `11022`
- llama.cpp embedding server when enabled: `11090`
- LAN gateway (Caddy TLS edge, the only ports meant for other computers): Quellex `443` / `80` (`https://quellex.local`), RecallHub `11443` / `11480`

All other ports bind to `BIND_ADDRESS` (default `127.0.0.1`); set `BIND_ADDRESS=0.0.0.0` in `.env` only on dev boxes that need raw-port access (e.g. over Tailscale). The Quellex backend runs with `REQUIRE_AUTH=true`: guests get 401 outside health, tenant config, login and register.

## CRITICAL: Backend Docker Build Commands

For Python code-only changes, use the fast path:

```powershell
.\build-backend.ps1 -All
```

Or:

```powershell
.\build-backend.ps1 -Fast
.\build-backend.ps1 -Worker
```

Only rebuild the shared base image when dependency layers change:

```powershell
.\build-backend.ps1 -Base
.\build-backend.ps1 -Check
```

Do not use `docker compose build --no-cache backend` for normal code changes. It defeats the repo's layered build strategy and is dramatically slower.

For frontend-only Docker changes, rebuild the correct tenant service instead:

```powershell
docker compose --profile recallhub build frontend
docker compose --profile quellex build frontend-quellex
```

## Current Standard Procedures

### 1. Backend feature work

- Add or update Pydantic models first.
- Keep route logic in routers thin; move reusable logic into `backend/services/`, `backend/core/`, or `backend/agent/`.
- Use FastAPI `APIRouter` modules and `include_router` patterns. Do not bloat `backend/main.py`.
- Use `HTTPException` for expected client-facing errors and centralized exception handlers for validation/unexpected server failures.
- For startup/shutdown work, extend the FastAPI lifespan flow in `backend/main.py`; do not add new deprecated startup/shutdown event patterns.

### 2. MongoDB and retrieval work

- Prefer `pymongo.AsyncMongoClient` for new async DB access.
- Keep vector dimensions aligned with the active embedding model and index definition.
- Keep `$vectorSearch` as the first stage when using it.
- Project only the fields you need; do not send embeddings back to clients unless a task explicitly requires it.
- Use metadata pre-filters when the request already scopes the search.
- For ANN vector search, start with `numCandidates >= 20 * limit` and tune from there. The current code often under-requests candidates.
- Keep hybrid search explainable and measurable. The current repo standard is manual Reciprocal Rank Fusion in `backend/routers/search.py`; only replace it with a MongoDB-native alternative after compatibility and recall/latency checks.

### 3. Ingestion work

- Convert documents with Docling first and chunk native `DoclingDocument` objects.
- Prefer Docling native chunkers over ad hoc markdown splitting.
- For embeddings, use the contextualized chunk text, not raw fragment text when richer context is available.
- Batch embedding requests whenever possible.
- Preserve incremental/idempotent ingestion behavior and file-registry semantics.
- Keep long-running file processing in the worker and emit progress/log updates through the existing job collections and streaming endpoints.

### 4. Agent/orchestration work

- Put multi-step reasoning changes in `backend/agent/`, not ad hoc per-route prompt logic.
- Add new domain behavior through strategies and registry wiring, not copy-pasted prompt branches.
- Respect configured timeouts, worker fan-out, and total request budgets from `backend/core/config.py`.
- Prefer provider abstractions and shared configuration over direct vendor-specific calls scattered across routers.
- If you touch prompts, check both database-backed prompt flows and default fallback behavior.

### 5. Frontend work

- Prefer `frontend/src/api/client.ts` for new API calls. Do not spread new raw `fetch()` calls across pages.
- When touching old pages that still use direct fetch logic, prefer migrating toward the central client instead of adding more one-off calls.
- Keep tenant behavior in `frontend/src/tenants/configs/`, `TenantContext`, and feature guards.
- Do not hardcode API base URLs in components when proxy/client helpers already exist.
- Keep auth, retry, timeout, and error behavior consistent with the central API client.
- Any request that bypasses the axios instance (raw `fetch`, `EventSource`, `window.open`, iframe/img/media `src`) must carry the session token itself: use `getAuthHeaders()` from `frontend/src/api/client.ts`, or `?token=` only for SSE endpoints the middleware allows, and hand the browser blob URLs for embeds and downloads. The Quellex backend runs with login enforcement, so anonymous calls get 401.
- Never place secrets in `VITE_*` variables.

### 6. Testing work

- New backend tests belong in `backend/tests/`.
- New frontend tests belong next to the component/page or in `frontend/src/test/` support files.
- Use Vitest + Testing Library + MSW patterns for frontend request mocking.
- Clear or restore mocks between tests.
- Prefer focused tests for the changed surface, then broader regression checks if the change affects shared infrastructure.

## Quality Bar For New Code

### Python

- Type annotations on all public functions and important locals.
- Pydantic models at API and persistence boundaries.
- Google-style docstrings for non-trivial public functions, classes, and modules.
- Avoid `Any` unless unavoidable and justified.
- Prefer small composable functions over giant route handlers.
- Log with actionable context, but never log secrets or full credentials.
- Do not silently swallow exceptions. Translate, log, or re-raise intentionally.

### FastAPI

- Follow the existing lifespan-based resource initialization model.
- Use dependency injection where it reduces duplication or improves testability.
- Keep route responses explicit with `response_model` where appropriate.
- Return 4xx for client mistakes and reserve 5xx for actual server faults.

### MongoDB

- Keep document schema and index assumptions explicit.
- If changing embedding model or dimensions, update all of:
  - `.env.example`
  - `src/settings.py`
  - `backend/core/config.py`
  - index setup flows/scripts
  - profile defaults
  - docs and migration notes
- Do not introduce hidden collection names or index names in random modules; flow them through settings/profile config.

### Frontend

- Keep TypeScript strict and explicit.
- Reuse context/providers/hooks before adding duplicate state containers.
- Prefer stable UI states over optimistic hacks for auth, sessions, sync jobs, and ingestion telemetry.
- When API contracts change, update the frontend types and the backend schema together.

## Repo-Specific Gotchas

- `src/` is not dead code. The ingestion worker imports `src.ingestion.ingest` and `src.profile`.
- Job statuses in `ingestion_jobs` are the lower-case values of the API schema, written by the API and the worker alike (`JOB_*` in `backend/core/ingestion_jobs.py`); only `INTERRUPTED` is upper case. Filter with `status_spellings(...)` / `ACTIVE_JOB_STATUSES` and compare with `normalize_status(...)`, because documents of builds before 2026-11-11 carry the worker's former upper-case spelling (which also kept the worker from ever claiming a job the API queued for it).
- `backend/` and `src/` settings overlap. If you change env/config behavior, inspect both `backend/core/config.py` and `src/settings.py`.
- The repo currently mixes PyMongo Async and Motor. New code should move toward PyMongo Async, not deepen the split.
- `backend/providers/registry.py` tries to load some optional providers dynamically. Missing imports can be expected; do not "fix" them by removing extensibility.
- `backend/routers/chat.py` and `backend/routers/sessions.py` both participate in chat behavior. Verify which path the UI actually uses before changing chat flows.
- User roles are two flags on the `users` document: `is_admin` (superadmin) and `is_org_admin` (organisation admin). Guard system configuration with `require_admin`; use `require_org_admin` only for user management, profile access, the team API-key listing and profile edits (`PUT /api/v1/profiles/{key}`: own profiles, name/description/folders only, folders validated against `DOCUMENT_ROOTS`), and keep organisation admins away from superadmin accounts (see `assert_can_manage_target` in `backend/routers/auth.py`).
- Profile folders are container paths. `./mounts` is mounted whole at `/app/mounts` in the backends and the worker, and network shares are attached below `/app/mounts` through `docker-compose.shares.yml`; the backend and the worker must see the same paths or the document viewer falls back to plain text. Ingestion jobs call `ProfileManager.reload()` first, so folder edits need no restart.
- `frontend/src/api/client.ts` is the real frontend contract hub. If you change backend payloads and skip it, the UI will drift.
- `openapi.json` is generated output. Do not hand-edit it.
- Never run `tsc -p frontend/tsconfig.node.json` on its own: that config is `composite` without `noEmit`, so it writes `vite.config.js`, `vite.config.d.ts` and `tsconfig.node.tsbuildinfo` next to `vite.config.ts`, and Vite then loads the stale `.js` first. Delete those files if they appear. `npm run build` only type-checks `tsconfig.json`.
- There is historical config in the repo that uses embedded defaults for secret-like values. Do not repeat that pattern.

## Delivery Checklist

For every non-trivial change:

1. Identify the active production path.
2. Update typed models/contracts first.
3. Implement the feature in the correct layer.
4. Add or update tests near the changed surface.
5. Run the smallest meaningful verification set.
6. If behavior, config, or operations changed, update docs in the same PR.

Minimum verification guidance:

- Backend logic/API: `uv run pytest backend/tests -v`
- Frontend logic/UI: `npm --prefix frontend run test:run`
- Frontend build/type safety: `npm --prefix frontend run build`
- Backend/worker container behavior: `.\build-backend.ps1 -All`

If local tooling is blocked by machine-specific cache/permission issues, document the exact blocker in your final note instead of pretending verification passed.

## External Standards This File Applies

These instructions were aligned to the current official docs for the stack:

- FastAPI lifespan and app structure:
  - https://fastapi.tiangolo.com/advanced/events/
  - https://fastapi.tiangolo.com/tutorial/bigger-applications/
  - https://fastapi.tiangolo.com/tutorial/handling-errors/
- MongoDB vector search and async driver guidance:
  - https://www.mongodb.com/docs/atlas/atlas-vector-search/vector-search-stage/
  - https://www.mongodb.com/docs/atlas/atlas-search/operators-collectors/vectorSearch/
  - https://www.mongodb.com/docs/drivers/motor/
  - https://www.mongodb.com/docs/languages/python/pymongo-driver/current/reference/migration/
- Pydantic Settings:
  - https://docs.pydantic.dev/latest/api/pydantic_settings/
  - https://docs.pydantic.dev/2.4/concepts/pydantic_settings/
- Docling chunking:
  - https://docling-project.github.io/docling/concepts/chunking/
  - https://docling-project.github.io/docling/examples/hybrid_chunking/
- uv workflow:
  - https://docs.astral.sh/uv/concepts/projects/sync/
  - https://docs.astral.sh/uv/concepts/projects/run/
- Vite env handling:
  - https://vite.dev/guide/env-and-mode/
- Vitest mocking/network testing:
  - https://vitest.dev/guide/mocking/requests.html
  - https://vitest.dev/guide/mocking

