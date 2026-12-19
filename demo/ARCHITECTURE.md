# Smart Document Extraction architecture

## 1. HTTP entry point and routing

`uvicorn main:app` starts the application's only HTTP entry point. The top-level `main.py` exposes the FastAPI application defined in `backend.unified.application`. Both `GET /` and `GET /index.html` serve `demo.html` from the application root. The public `GET /health` endpoint reports service status and whether the Learning center loaded successfully.

The shared routes call the appropriate parser in `backend/embedded/` through `main_excel`, `main_docx`, or `main_pdf`. The `excel_app`, `docx_app`, and `pdf_app` objects support internal compatibility and regression tests. They have no product home page, are not mounted on the shared application, and are not published as separate services.

The top-level module still exposes `excel_*`, `docx_*`, and `pdf_*` library functions. Existing imports such as `from main import excel_parse_llm_json` continue to work.

## 2. Model configuration and requests

`backend/llm_gateway.py` handles provider names, default models and endpoints, environment and local settings, per-request model references, and client creation. The shared application, table editor, and document parsers all use this gateway.

The configuration API uses `backend/local_config.py` to read and write `A23_llm_config.local.json`. Saved settings take precedence over initial environment values. The top-level `llm_gateway.py` re-exports symbols for compatibility. The gateway must be available at startup. The Learning center is optional.

`backend/llm_controller.py` splits documents into chunks, applies extraction rules, sends concurrent model requests using threads, and merges JSON results locally. By default, it runs the single chunk preparation task directly. Set `PARA_USE_PROCESS_POOL=1` to restore the previous process pool behavior.

### Shared model request limits

`backend/model_endpoint.py` routes synchronous SDK, LangChain, probe and table requests through one HTTP client implementation. `backend/model_limits.py` schedules each attempt in FIFO order across threads and ASGI loops in the same process. The parser limit counts documents and the request limit counts in-flight model calls, including response reads. The probe and AI editor run their blocking calls off the event loop.

* `A23_MODEL_MAX_CONCURRENCY` accepts 1 to 16, default 4. `A23_MODEL_MIN_INTERVAL_MS` accepts 0 to 60000, default 200. The interval applies between request starts, even when slots are free. Zero disables the interval.
* `A23_MODEL_MAX_RETRIES` accepts 0 to 3 additional attempts, default 2. Settings use unsigned decimal integers without padding. Invalid values fall back independently. SDK, LangChain and HTTP transport retries stay disabled.
* Only buffered requests are replayed. Eligible failures are HTTP 429 and transient connection, read, write, timeout or remote protocol failures. Backoff starts at 0.5 seconds and doubles with up to 0.25 seconds of jitter. A 429 sets a process-wide cooldown before releasing the slot. A valid `Retry-After` in seconds or HTTP date format can lengthen the wait. A requested delay above 30 seconds stops the retry and caps the shared cooldown at 30 seconds. Explicit quota and billing exhaustion responses stop retries too.
* Attempts release their slot during backoff and rejoin the queue. Waiters check stop signals and deadlines at intervals of at most 50 ms. The dispatcher also checks the stored task state before each attempt. In-flight calls may still finish. The chunk supervisor's deadline of `LLM_REQUEST_TIMEOUT` plus five seconds covers admission and retries. Expired or abandoned chunks cannot dispatch another call.
* Once model attempts are exhausted, a terminal error bypasses parser fallback and prevents a partial set of primary chunks from being merged as a complete response. An optional PDF completeness pass can keep an existing extraction and record why it stopped. Error responses omit upstream bodies.

### Usage accounting and daily admission

`backend/model_usage.py` updates three tables in the same transaction. `task_model_usage` links a task ID to its original batch when present. A manual retry gets a new ID and a fresh counter. Grouping by batch includes replaced attempts. `daily_model_usage` groups attempts by local dispatch date across all providers, including probes and AI edits without a parse task. `daily_model_breakdown` adds the requested model to the date key. It records attempts before the transport runs, including failures and retries. The tables exclude prompts, document contents, model responses and credentials.

* `A23_DAILY_REQUEST_BUDGET` and `A23_DAILY_TOKEN_BUDGET` accept 1 through 999999999999 without padding, whitespace or signs. Empty, unset and `0` disable each limit independently. Invalid configuration and reached limits reject new attempts as `budget_exceeded`, including calls through SDK wrappers. This failure bypasses transport retries and parser fallback.
* Before each send the FIFO head reserves one request and checks the task state and daily limits in a short transaction. SQLite obtains the writer reservation before reading the counters. A local stop before dispatch rolls the reservation back or releases it. The client holds no database session during HTTP. A crash after the commit may leave a reserved attempt without a response. Database retries never replay a model request.
* `requests` includes errors and automatic retries. `retries` counts the additional attempts. Each response can supply `usage.total_tokens` or a complete pair of `prompt_tokens` and `completion_tokens` (also `input_tokens` and `output_tokens`). A reported zero is valid. Totals are null until reported. `reported_requests` and `unreported_requests` distinguish known totals from missing or pending ones. Input and output subtotals include independently reported components. A late response credits its original task and day even after cancellation.
* A token limit serializes sends within a process through the usage write. Only known totals count toward that threshold. The final call may cross it and separate processes can have overlapping calls. Use a request cap to bound attempts independently of token reporting.

### Trends, export and retention

* `A23_BUDGET_WARNING_PERCENT` accepts 1 to 99, default 80. Zero disables warnings. The daily response includes `warning_percent` and `warnings` for each enabled limit at or above the threshold. Integer comparison avoids rounding. A blocked status takes precedence. The threshold does not change admission.
* Authenticated `GET /usage/history?days=7` accepts 7 or 30 calendar days including today. A single joined read produces a summary, chronological daily rows including gaps, and totals by model. A missing day has zero requests and null tokens. The shared client only accepts short model identifiers and tags, rejects paths, formula prefixes, credential patterns and embedded request keys, and ignores upstream model labels. An empty key becomes a null model in the API. Days predating attribution are unclassified. The first write on an existing day preserves its earlier balance in this group.
* Authenticated `GET /usage/export?days=30&format=csv` accepts the same periods and either `csv` or `json`. JSON uses the report schema. CSV uses UTF-8 with a byte order mark and distinguishes summary, day and model rows by scope. Unavailable numbers are blank. Both downloads are built in memory from aggregate counters, with server-generated filenames and private, non-cacheable responses. No task identifiers, filenames, prompts or connection settings enter the report.
* `backend/usage_reports.py` runs retention at startup and every 24 hours while the service runs. `A23_USAGE_RETENTION_DAYS` accepts 30 through 3650, default 90. Invalid settings for warnings and retention use their defaults. Daily tables retain at least the reporting window. Task usage and processing metrics expire only after the creation, start and finish timestamps are old enough. Queued and processing tasks, owner claims and attempts linked to visible batch indexes stay protected. Cleanup leaves the original tasks, exports and recovery indexes intact. SQLite can reuse freed pages without an automatic vacuum.
* SQLite initialization serializes the additive `retry_of` column upgrade and index checks with a writer reservation. Indexes cover task status and creation time, error category, completion time and the reverse retry lookup. Existing counters survive repeated startup.

## 3. Local extraction rules

`GenericRegexRuleLibrary` compiles its default regular expressions once per process. Each instance keeps its own rule list, so `add_rule()` affects only that instance. `extract_candidates()` uses the matches from a single scan to build category summaries.

For matches near an anchor, the library still runs the rules separately in each anchor window. This preserves how earlier versions handled candidates at window boundaries.

### Browser-side result checks

* `resultQuality` in `demo.html` projects successful single and batch results into rows with task-local schemas. Field-only results use a vertical field/value layout. Mixed batches contribute one row per field-only document. Template input and original task payloads are independent of this projection.
* The checker normalizes Unicode width and common header punctuation for matching. It recognizes English and Chinese core fields and explicit required markers. It checks signed and grouped numbers, currency values and calendar dates with the year first. A blank detail row generates one issue. Later equal rows refer to the first matching file and row, excluding source metadata. Repeated individual scalar values are allowed. These rules are separate from provenance assessment and make no model calls.
* `qualityReview` indexes results before materializing a large editor. A value edit reads the changed row and updates duplicate groups, dependent sums and the visible issue page. Changing headers, changing grouping boundaries or explicitly rechecking can require broader work. Filters affect display only. Per-cell undo avoids cloning the whole editor for ordinary typing. Structural or formatting operations still use full snapshots.
* Above 300 rows or 6,000 cells the editor mounts one page at a time. Pages contain at most 150 rows and target 4,500 cells, with at least one row. Each displayed row carries its absolute origin. Undo, review navigation and filtering reuse this index. Full records and check indexes remain in memory. Formatting, AI and structural operations require expanding the table. Downloads while paged use full server results.
* `businessRules` validates local version-1 JSON sets with exact field names. The types are `required`, `range`, `sum`, `subtotal`, `date` and `regex`. The sum index tracks field dependencies and subtotal buckets within each task. Comparisons use decimal arithmetic with an optional absolute tolerance. The pattern matcher supports literals, character classes, anchors and repetitions with bounded resources. It rejects groups, alternation and backreferences. Patterns are limited to 128 characters and tested values to 1,024 code points.
* The browser keeps named definitions and the explicitly enabled snapshot in `a23.business.rules.v1`. The server receives a rule identifier for checking review compatibility. The identifier has no authorization role. A different active set reopens confirmed rows. Rule import, saving a set and applying it are independent operations.

### Versioned results

* Authenticated `POST /results/revisions` accepts an `items` array. An item identifies a task, its expected `version` (initially 0), edits in `changes` with zero-based local `row`, `field` and `value`, and review indices in `confirmed` and `pending`. Vertical fields use their position in the original field list. The UI converts mixed-batch rows to task coordinates. A provided review list replaces that list. Only source value cells can be revised. Separate formatted files can retain layout edits.
* The editor tracks touched rows and modification counters across page changes. Saving compares these rows against their acknowledged values, skips unchanged tasks and preserves newer edits made during a request. With matching rule identifiers, subsequent saves can replace the full lists with a `review_delta` object. Its `confirmed`, `pending` and `cleared` arrays are disjoint. Changed rows default to pending unless explicitly confirmed or cleared. A change of rules on an existing review requires full review lists.
* `backend/result_revisions.py` writes the changed tasks in one transaction. SQLite reserves the writer before checking versions. A stale version returns HTTP 409 and rolls back every task in the request. `A23_REVISION_MAX_CHANGES` accepts 1 to 100000 per task, default 10000. The request limits are 16 MiB, 100 tasks and 100000 cell changes. Cell strings are limited to 32767 characters.
* `result_revisions` stores the first snapshot, current version, review state, rule identifier and 20 recent operation summaries per task, including up to five sample coordinates per operation. The current task result remains the input to downstream exports and both template engines. Values in source excerpts and search evidence are kept separate. Legacy saves preserve the first snapshot when overwriting existing results. After a versioned edit or restore, unversioned replacement is blocked.
* `GET /task/{task_id}/result` returns the latest values with separate revision metadata where available. Adding `?original=true` reads the first snapshot, falling back to the unmodified result before the first revision. `POST /results/restore` accepts task IDs and expected versions in `items`, reinstates the original and clears review decisions in a new version. These operations never rerun the model.
* `backend/revision_history.py` archives each outgoing revision in `result_revision_history` inside the save transaction. Independent compressed JSON deltas reference the immutable version 0. Each includes a baseline checksum, task and version checks, review state and rule identifier. Each uncompressed delta is limited to 128 MiB. `A23_REVISION_HISTORY_LIMIT` accepts 1 to 50 intermediate versions per task and defaults to 10. Reads apply this limit. Each successful write removes older versions of that task. The original and current versions are separate.
* `GET /task/{task_id}/versions` lists the current version, retained versions and original once each. Historical summaries alone cannot reconstruct a missing version. `POST /results/rollback` checks `task_id`, current `version` and older `target_version` in each item. The target values and reviews become a new version. A stale, expired or damaged version aborts the transaction.
* `backend/revision_diffs.py` compares saved values by field name and row position. `GET /task/{task_id}/diff` accepts `from_version`, `to_version`, `changed_only`, `offset` and `limit` (1 to 200 cells). The UI offers original to current and consecutive version numbers. Comparisons preserve value types and omit internal fields. Reviews alone do not change cell values.
* `GET /results/diff/export` accepts `format=csv` or `format=json` and comma-separated `task_ids` (up to 100 unique tasks). The single-file form accepts version parameters. Batches compare each original to the latest in one database snapshot. Records contain only one-based task order, zero-based row, field and before/after values. Recognizable paths and credentials are masked. CSV protects formula-like strings. Output above 1 MiB spills into managed temporary storage. The service validates the whole batch before streaming and closes the buffer even on disconnect. No changes returns HTTP 404.
* `GET /export/csv` and `GET /export/json` accept a single `task_id` or comma-separated `task_ids`. `backend/result_exports.py` streams projected values in batch column order after releasing the database session. CSV includes a UTF-8 BOM and guards formula-like text. JSON includes columns and typed rows with nulls for missing values. Internal revision data and source traces are excluded.

## 4. Learning center

The Learning center caches settings, sample JSON files, and the token features used to find matching samples. It checks each sample file's modification time and size to invalidate cached entries after external edits.

`build_provenance()` aligns field values with supporting evidence. For each evidence block, it precomputes normalized text, a more loosely normalized version, lowercase text, and numeric candidates. It also normalizes each field value once per row. This avoids repeating regular expression and string operations for every field and block pair while preserving the scoring formula.

## 5. Files and storage

The XLSX text converter uses `pd.ExcelFile` to parse one worksheet at a time. The previous `pd.read_excel(..., sheet_name=None)` approach loaded all worksheets at once. The current approach reduces peak memory use for workbooks with multiple sheets and preserves the text format.

The default SQLite path is relative to the application root. Starting the app from different working directories therefore uses the same `A23_data.db`. Set `A23_DATABASE_URL` to override the default.

`backend/file_storage.py` validates paths for uploads, history cleanup, and downloads. Exports and file history share `HISTORY_FILE_DIR`, which defaults to `test_files/` in the application root.

All three parsers use `backend.database.cancel_parse_task` to cancel tasks. `write_with_retry` commits the change. Each attempt checks the current database state and preserves existing results for records that have already been parsed, completed, or canceled.

## 6. Compatibility

The shared application continues to provide endpoints for uploads, extraction, export, template filling, the Learning center, source tracing, editing, and model configuration. In mixed batches, each file uses the same parser selection as a single upload. Upload validation is atomic. Once parsing starts, the UI retains completed tasks and retries failed files in their original positions. A failed status request is retried with the existing ID unless the server reports a missing task.

### Batch export feedback

Saved Excel batches take precedence only when their task IDs match and no selected task has a revision. After a revision, restore or retry with different task IDs, exports use the current individual results. When combining individual results, Excel, Word, CSV and JSON downloads return a JSON summary in the CORS-exposed `X-A23-Export-Summary` header. Batch template filling returns it as `export_summary` in the response body. The summary counts tasks, regardless of how many rows they contain.

```json
{"requested":3,"exported":2,"skipped":1,"reasons":{"missing":1},"items":[{"index":2,"reason":"missing"}]}
```

The server trims and deduplicates IDs in request order. Indexes start at 1 in that list. The first 50 skipped tasks are listed individually. Counts cover all skips, grouped by `missing`, `not_ready`, `failed`, `interrupted`, `timed_out`, `cancelled`, `invalid_result`, or `empty_result`. The UI resolves file names locally.

A partial download returns HTTP 200. If every task is skipped, the server returns HTTP 404 with `detail.summary` and creates no file. A preview-only result blocks the entire export with HTTP 409 so users can regenerate the full data.

### Template filling

Both `/autofill` and `/autofill/batch` accept Excel and Word templates. The batch route processes tasks in request order and creates one output file. Both return a download URL and a `fill_summary`. The UI shows partial results when a record was skipped, a value was blocked, or some fields are missing.

* `written_rows` and `skipped_rows` count written and omitted records. Blank records between valid rows do not consume a template row. `incomplete_rows` counts written records with missing values. `missing_fields` lists template targets that received no value.
* `protected_cells` counts protected destinations. Word also reports `blocked_values` so an existing formula without an incoming value does not trigger a warning.
* `export_summary` still counts tasks. In a partial batch, `template_mismatch` identifies a task with no written records. If nothing matches the template, filling fails with HTTP 400 without producing a download.

`backend/template_matching.py` prefers literal matches, then normalized text, then known bilingual synonyms. Each stage requires a unique pair. It preserves units and grouped headings and leaves ambiguous fields unmapped. Conflicting values for a shared Excel placeholder require separate exports or a detail table.

Both upload panels send an Excel `template_file` to authenticated `POST /autofill/sheets` before extraction. It returns ordinary worksheet titles in `sheets` and the first title in `sheet_name`, without persisting the template or calling the model. The page waits for a valid selection and ignores replies for replaced templates. `POST /llm/parse` and `POST /llm/parse/batch` validate an optional exact `sheet_name` before queuing. The Excel, Word and PDF workers use the selected sheet's headers and placeholders for field hints. Omitting the selection defaults to the first worksheet.

Mapping preview starts on the extraction sheet, even when the workbook begins with a blank cover. Preview and both fill routes also accept `sheet_name`. A change during preview only affects filling. Header discovery searches the first 30 rows. Formula and style extension starts with the first detail row. The editor receives the selected sheet name and blocks dimension changes when saving a selected sheet in a multi-sheet workbook.

Before moving totals, `backend/excel_template.py` checks formulas and defined names against the original coordinates. It updates supported cross-sheet A1 references, print areas and direct absolute A1 names at workbook or sheet scope. Workbook names need an explicit sheet. A local name takes precedence over a workbook name of the same spelling. Unsafe shifts involving dynamic, relative, disjoint or 3-D references can block expansion. Reserve blank detail rows in advance for these layouts.

Word detects table headers within the first 60 rows and preserves run formatting and field codes. It limits input to 10,000 records and 200,000 cells, and applies separate 64 MiB limits to expanded template contents and new content. Batch filling tracks the original task for every record through filtering and table matching. Simple forms repeat the body with page breaks between written records.

Word preview and fill require a single section. The service checks all existing headers and footers, including first and even pages. Static content and `PAGE`, `NUMPAGES` and `SECTIONPAGES` fields are supported. Plain header placeholders are limited to a single form. Other dynamic fields in shared parts, competing layouts and unsafe repetition fail with HTTP 400. A detail row containing a bookmark, object or field can block copying when additional rows are needed.

### Mapping preview and batch recovery

`POST /autofill/preview` accepts a multipart `template_file` and either `task_id` or comma-separated `task_ids`. The UI sends `batch=true` for Word batches so a single surviving task can still produce multiple form pages. Preview uses the fill layout and returns field labels, match status, ambiguity candidates and the number of skipped tasks. It creates no download. The page waits for confirmation before filling. Both fill routes accept an optional `mapping` form field containing a JSON object such as `{"Recipient":"Customer","Notes":""}`. Each key is a template target. An empty source skips that target and omitted keys keep automatic matching.

Browser local storage groups named rules by template format and sorted target labels. Older unnamed rules load as the default. A portable JSON rule contains `version` (1), `format`, `targets`, `name`, and `choices` (target and source pairs). Import checks the 2 MiB size limit, schema, labels and duplicate bindings. Overwriting a different rule of the same name requires confirmation. Import and application are separate actions. No record values are saved in rules.

After all batch IDs are assigned or a single-file extraction finishes, the page keeps recovery metadata in tab session storage. After authentication it requests results by ID without resubmitting files or starting a download. Original files, instructions, credentials, review decisions and result data are excluded from this record. A restored template must be selected again. The source lookup renders a page at a time, while exports use all selected tasks.

### Server batch history

Multi-file submissions to `POST /llm/parse/batch` register a `parse_batches` row in the same transaction as the tasks. It stores mode, template name, the optional worksheet choice in the first job, ordered IDs and original upload references. The retry instructions are kept separately from model credentials and cleared from the batch record once all tasks succeed. Task results and user-saved Excel aggregates have independent lifetimes.

* Authenticated `GET /batches?limit=20&offset=0` lists batches newest first. `GET /batches/{batch_id}` returns the current tasks, file names, status, retry availability, `sheet_name` and `can_remove`. The responses exclude prompts, paths, model settings and result bodies. The page reads each result from `/task/{task_id}/result`. Verifiable legacy aggregates can be reopened read-only.
* `POST /batches/{batch_id}/retry` accepts `task_ids` in the `error`, `interrupted`, `timed_out` or `cancelled` state and, when required, the original `template_file`. The stored worksheet is reused. A changed selection or missing sheet fails before replacing IDs. The service validates retained files against their upload slots, uses current server model settings, and atomically replaces only selected IDs. Concurrent claims against stale IDs fail. File names and paths supplied by the client cannot select a server source.
* History is shared by authenticated clients. `DELETE /batches/{batch_id}` removes a modern batch's recovery index after rechecking the current IDs and states. Active batches and legacy aggregates return HTTP 409. An exclusion marker remains if an existing saved aggregate would otherwise reappear as a legacy entry.
* Startup and batch completion enforce `A23_BATCH_HISTORY_LIMIT` (positive integer, default 100). Only modern batches whose tasks are all parsed or completed count toward the limit, newest by creation time first. Neither manual nor automatic index cleanup deletes source files, task results or saved aggregates.

### Queue, timeouts and cancellation

`backend/file_storage.py` shares a FIFO queue across single submissions, batches and retries within one service process. Each batch offers one reader at a time in source order. Waiting readers suspend asynchronously and periodically check for cancellation, without holding a thread or database connection between checks. `A23_MAX_CONCURRENT_TASKS` limits active document parsers per process (1 to 16, default and fallback 4). Multiple service processes have separate limits. Within a document, `PARA_REQUEST_WORKERS` still controls chunk requests.

Submissions register tasks as `queued`. When a slot opens, a conditional database update changes only a still-queued task to `processing`. This starts the monotonic deadline using `A23_TASK_TIMEOUT_SECONDS` (default 1800, finite positive seconds). The UI polls both states, counts them separately and caches only terminal results. A timeout marks the task `timed_out` and lets the monitor advance to the next file. Replaying an entire task always requires a manual retry.

### Task observations

Task result and batch history responses include optional metadata. The page keeps these fields out of extracted data and resets them on retry.

* `queue_scope=process` provides a one-based `queue_position` snapshot among ready readers on this process. Cancelled readers are excluded. A later batch file may have only `queue_scope=batch` and its original one-based `batch_position`. Other processes cannot report a local queue rank. When neither value is known, the scope is `unknown`.
* The additive `parse_task_metrics` table records the batch position, UTC start and finish times and failure category in the same transactions as task changes. `elapsed_seconds` excludes the document queue and includes time spent waiting for model requests. Saving an edit preserves the original duration. Interrupted and older tasks with no reliable interval omit it.
* `error_category` is one of `budget_exceeded`, `rate_limit`, `network`, `file_format`, `template_mismatch`, `model`, `cancelled`, `timeout`, `interrupted` or `unknown`. History uses compact metadata and reads at most 2048 characters for legacy failure classification. It never returns the diagnostic body in the list.
* Authenticated `GET /tasks?limit=20&offset=0` lists submitted tasks with active work first, newest first within each group. The page size is 1 to 100. Optional `status` and `error_category` filters apply together before pagination. The `failed` status groups errors, cancellations, timeouts and interruptions. Each row includes current batch membership when available, retry eligibility, `usage` and `batch_usage`. The task result and batch history routes also return available usage. Legacy records may have no counters.
* The optional `q` filter accepts up to 128 characters and matches visible filenames, task IDs or current batch IDs before pagination. Matching ignores case and treats wildcard characters literally. Manual batch retry writes `retry_of` in the same transaction that replaces the selected IDs. Each task can expose its immediate `retry_of` and `retried_as` neighbours while that batch remains visible. Old attempts remain read-only. The service never infers past links from filenames.
* `GET /usage/today` returns the same authenticated snapshot as `daily_usage` in the task page, with the date, counters, limits, warning details, `blocked` and `blocked_by` (requests, tokens, configuration or null). Both routes disable caching. The task page reports global `has_active` independently of its filters. The open center refreshes every five seconds during active work, pauses for selection and review, ignores stale responses and stops when idle or closed. Trend reports refresh separately on demand. The page verifies selected IDs against the current batch before restoring the review screen. Only explicit retry submits IDs through the existing batch checks.

`POST /task/{task_id}/cancel` can change an uploaded, queued or processing task to `cancelled`. The optional `?queued_only=true` requires the task to still be queued at write time. If cancellation wins, the reader skips the parser and all model requests. If processing wins, this option leaves the worker running and returns its current state. The UI rechecks unfinished IDs after cancellation. Pausing and stopping tracking affect the browser only. Individual retry uploads the file under a fresh ID. Submitting an already processed ID to `/llm/parse` returns HTTP 409.

Parser checkpoints and model chunk scheduling check cancellation and the deadline. Terminal changes clear the task's ownership record. Conditional database writes prevent late workers from replacing terminal results. Manual `/save` accepts only uploaded, parsed or completed tasks. A blocked third-party operation may still run and incur charges. Its parser retains its slot until it exits. When all slots are busy, new work remains queued and cancellable.

### Interrupted workers

Closing a browser leaves work running. With local file-based SQLite, the service records the process owner in `parse_task_owners` in the same transaction that queues a task. The owner stays in place across the transition to processing. Each service process holds a byte-range lock on its slot in `<database>-workers.lock`. The OS releases the lock when the process exits. Task completion, failure or cancellation removes the ownership row.

The unified FastAPI lifespan probes these locks at startup. It holds abandoned slots through commit, rechecks task state and marks abandoned work `interrupted`. A live process protects even long-running tasks. Legacy tasks without an ownership row are eligible only after 24 hours from creation. Unsupported database configurations and unavailable locks disable automatic detection. Recovery never calls the model. The user initiates any retry from history.

### Resource lifetime

The request owns its temporary parse template until its queue finishes, including cancellations and exceptions. A late reader can retry releasing a template that was still locked. Workbook filling reads the upload stream directly. Individual-task Excel aggregation writes one worksheet row at a time and releases temporary XML on failure. Saved Excel batches retain their existing formatting path.

### Storage inventory and cleanup

* Authenticated `GET /storage/preview` returns counts and bytes for uploads, temporary files, history outputs, other files and local databases. It lists eligible basenames and sizes and issues a single-use token. The process keeps at most 32 previews for up to five minutes. A restart, another worker process, expiration, a change to retention settings or database locations, or reuse can invalidate a token.
* `usage.database` counts distinct SQLite files and their existing WAL, shared memory, rollback journal, worker and maintenance lock files. These are reserved even inside the history directory. They cannot become cleanup candidates. In-memory and non-SQLite connections have no local database usage to report.
* `backend/storage_cleanup.py` examines only the configured history directory and its private `.a23-temp` directory. Learning center uploads use that directory, register active paths and remove them on exit. The inventory skips links, reparse points and files with multiple hard links. It never walks the system temporary directory. Unknown files are excluded from preview cleanup.
* `A23_TEMP_RETENTION_HOURS` sets the minimum age for orphaned temporary files (1 to 8760 hours, default 24). `A23_STORAGE_RETENTION_DAYS` sets the minimum for other recognized, unreferenced files (1 to 3650 days, default 30). The service accepts decimal integers without signs, spaces or leading zeros. Invalid settings use their defaults and appear in `retention_fallbacks`. For unsubmitted or unsuccessful tasks the source and task must both meet the configured age. Queued and processing tasks, worker claims, batch indexes, saved aggregates and legacy Word summary references take precedence over age. The check follows replacement task IDs to the original upload. Unreadable reference indexes block cleanup.
* `POST /storage/cleanup` accepts only `{"token":"…"}`. It rechecks the directory, current references, age, identity, size and timestamps before unlinking. The SQLite write reservation serializes this check with task registration. The response includes `deleted`, `bytes`, `skipped` and `failed`. A stale token returns HTTP 409. No path supplied by a client is used for preview cleanup.
* Explicit single-file deletion and the legacy history clear routes retain their separate semantics and apply reference checks. A protected single file returns HTTP 409. An unsubmitted, standalone upload can be discarded explicitly. Successful standalone parses can release unreferenced uploads immediately. Reading a result preserves sources still referenced by a batch or summary.

* Manual preview cleanup, file deletion, history clearing and retention of successful files write summary rows to `storage_cleanup_audit`. The service starts the audit before deleting files, records UTC time, operation, deleted, skipped and failed counts and released bytes, and keeps the newest 50 rows. `recent_cleanups` returns the newest five without names or paths. An audit write failure reports HTTP 503. A database rollback cannot undo file deletions, so refresh the inventory after a commit failure.

### Manual SQLite maintenance

* `backend/database_maintenance.py` derives the main database path from the connection. `database_health` in the storage preview reports `page_size`, `page_count`, `freelist_count`, their free-byte estimate and an availability reason. The preview performs no compaction or integrity scan.
* Authenticated `POST /storage/vacuum` takes no options. It requires a writable local SQLite file and checks queued tasks, processing tasks and worker ownership before and after acquiring an exclusive maintenance lock and a SQLite write reservation. Task registration holds a shared OS lock through transaction completion across service processes. The exclusive lock spans the commit required before `VACUUM main`, the rebuild and final audit. Task or lock conflicts return HTTP 409. No maintenance runs automatically.
* Parser threads hold a shared lock while the reader is running, without keeping a database connection open. A cancelled or timed-out task can still occupy its processing slot and block maintenance until its model call returns.
* The service commits a conservative failure audit before compaction and records success only after the operation. Busy or blocked attempts count as skipped when a write is possible. Read-only or externally locked databases may prevent audit writes. A dedicated connection caps individual SQLite lock waits at 200 ms and restores the original timeout. `A23_SQLITE_TIMEOUT` sets the normal timeout in finite positive seconds, default 30 when absent or blank.
* The response includes a refreshed preview and `vacuum` totals measured by main database page count times page size. Savings are clamped at zero. The bounded WAL checkpoint can leave space in companion files if readers remain active.

### Interface language and regression checks

The UI resolves stable backend messages and dynamic labels in English or Chinese. It retains original filenames, extracted values and user text. `tests/test_i18n.py` checks static controls, reversible translation pairs and backend message literals. Node tests exercise language changes, in-flight requests, task navigation, warnings and report downloads.

The regression suite includes a real HTTP smoke test using Uvicorn on an ephemeral loopback port and the served page's scripts in Node. It checks cancellation under load, cleanup audit, task search, selective retry and lineage, budget warnings and rejection, trends, both export formats, result checks and guarded compaction with an isolated database and no live model. `tests/test_model_pressure.py` runs overlapping batches against a simulated model transport and checks peak concurrency, retry counts, cancellation, timeouts, SQLite connections and temporary templates.

`tests/test_pack_consistency.py` compares the Windows product allowlist with all backend Python modules, checks private data exclusions, confirms installer and launcher names and verifies the two README copies. It checks direct requirements against the Windows wheel lock and validates the runtime checksum list without creating a package. Only the source baselines for `.gitignore` and `requirements.txt` normalize CRLF to LF. Binary, archive and wheel integrity checks remain byte-exact. The build rejects a stale shipped lock before resolving dependencies.
