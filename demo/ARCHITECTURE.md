# Smart Document Extraction architecture

## 1. HTTP entry point and routing

`uvicorn main:app` starts the application's only HTTP entry point. The top-level `main.py` exposes the FastAPI application defined in `backend.unified.application`. Both `GET /` and `GET /index.html` serve `demo.html` from the application root. The public `GET /health` endpoint reports service status and whether the Learning center loaded successfully.

The shared routes call the appropriate parser in `backend/embedded/` through `main_excel`, `main_docx`, or `main_pdf`. The `excel_app`, `docx_app`, and `pdf_app` objects support internal compatibility and regression tests. They have no product home page, are not mounted on the shared application, and are not published as separate services.

The top-level module still exposes `excel_*`, `docx_*`, and `pdf_*` library functions. Existing imports such as `from main import excel_parse_llm_json` continue to work.

## 2. Model configuration and requests

`backend/llm_gateway.py` handles provider names, default models and endpoints, environment and local settings, per-request model references, and client creation. The shared application, table editor, and document parsers all use this gateway.

The configuration API uses `backend/local_config.py` to read and write `A23_llm_config.local.json`. Saved settings take precedence over initial environment values. The top-level `llm_gateway.py` re-exports symbols for compatibility. The gateway must be available at startup. The Learning center is optional.

`backend/llm_controller.py` splits documents into chunks, applies extraction rules, sends concurrent model requests using threads, and merges JSON results locally. By default, it runs the single chunk preparation task directly. Set `PARA_USE_PROCESS_POOL=1` to restore the previous process pool behavior.

## 3. Local extraction rules

`GenericRegexRuleLibrary` compiles its default regular expressions once per process. Each instance keeps its own rule list, so `add_rule()` affects only that instance. `extract_candidates()` uses the matches from a single scan to build category summaries.

For matches near an anchor, the library still runs the rules separately in each anchor window. This preserves how earlier versions handled candidates at window boundaries.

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

Saved Excel batches take precedence over the individual tasks. When combining individual results, Excel and Word downloads return a JSON summary in the CORS-exposed `X-A23-Export-Summary` header. Batch template filling returns it as `export_summary` in the response body. The summary counts tasks, regardless of how many rows they contain.

```json
{"requested":3,"exported":2,"skipped":1,"reasons":{"missing":1},"items":[{"index":2,"reason":"missing"}]}
```

The server trims and deduplicates IDs in request order. Indexes start at 1 in that list. The first 50 skipped tasks are listed individually. Counts cover all skips, grouped by `missing`, `not_ready`, `failed`, `cancelled`, `invalid_result`, or `empty_result`. The UI resolves file names locally.

A partial download returns HTTP 200. If every task is skipped, the server returns HTTP 404 with `detail.summary` and creates no file. A preview-only result blocks the entire export with HTTP 409 so users can regenerate the full data.
