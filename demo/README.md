# Smart Document Extraction

Smart Document Extraction runs locally and extracts structured data from Excel, Word, and PDF files. Process a single document or a batch, trace values back to their source, and review, edit, or save the results. You can also export to Excel or Word, fill in templates, and manage examples in the Learning center.

## Install and start on Windows

1. Double-click `Smart Document Extraction Setup.exe`. The first time you open the installer, Windows SmartScreen may flag it as an unrecognized app. If you trust the source, select **More info** and then **Run anyway**.
2. The default folder is `%LOCALAPPDATA%\Programs\Smart Document Extraction`. No administrator rights are required. To install elsewhere, choose a folder you can write to and avoid `Program Files`. Setup adds one **Smart Document Extraction** shortcut to the desktop and one to the Start menu.
3. Click the desktop or Start menu shortcut. When the service is ready, your browser automatically opens `http://127.0.0.1:8000/`. Use this address. Do not open `demo.html` with `file://`.

Keep the console window open while you work. Closing it stops the service. If port 8000 is in use, close the program using it and click the shortcut again. Do not change the port.

## First run and local data

On first launch, the model setup page opens. Test and save your model settings for extraction. If you already have a working configuration, the app opens the main screen directly. On the local computer you can also use **Offline PDF tools** before setting up a model.

The full app defaults to English. Use the language menu to switch between English and Chinese. The English setup page offers OpenAI (ChatGPT), Google Gemini and a custom provider. The Chinese setup page offers DeepSeek, Kimi and a custom provider. Switching languages keeps your edits and saved settings.

For OpenAI or Gemini, enter an API key from the selected provider. You can edit the suggested model ID. Choose **Test connection**, then **Save and continue**. In the workspace, choosing another provider opens its settings for review before you switch.

The app stores the access token (`.a23_token`), model settings (`A23_llm_config.local.json`), and database (`A23_data.db`) in the program folder next to `Smart Document Extraction.exe`. It does not store them elsewhere in AppData or write them to `.env`. Upgrading in the same folder preserves these files. Uninstalling also leaves your data in that folder by default.

## PDF tools

All 28 tools process files on the local computer. They work offline with the components described below. You can use them without a model, API key or external PDF service.

**In Smart Document Extraction**, choose **Offline PDF tools** on the setup screen or in the workspace, or open [the local toolbox](http://127.0.0.1:8000/#pdf-tools). Remote extraction sessions cannot open it. Closing the tools preserves your source list, template, instructions and model settings. Toolbox jobs stay out of extraction history.

**For the standalone Windows edition**, extract the complete offline PDF toolbox ZIP from `windows-pack/dist/` to a writable local folder. Keep the `LibreOffice` folder beside the toolbox executable. The executable includes its own runtime and RapidOCR models. Double-click it, keep the console open and use the temporary `127.0.0.1` address shown there if the browser does not open. Choose **Exit** after saving your results. This edition has no extraction workspace.

### Process and save files

1. Drop files on a tool in the catalog or choose a tool and add files in its workspace. Click a filename to switch documents. To reorder, drag a file to the insertion line, click its number to set the position, or focus its row and press Alt + ↑ or ↓. For insertion, the first PDF is pinned as the destination. Enter `0` to insert at the beginning.
2. In Organize, Extract, Rotate and Delete, click thumbnails to toggle selections. Shift-click the other end of a range to select or deselect it. Use the eye icon to preview without changing your selection. Extract and Rotate start with all pages selected. Use Clear before choosing individual pages in output order, or type a range such as `1,3-5`. For a manual split, `1-2,3-5` creates two files.
3. Choose **Process files** for the current tool or **Add to queue** to continue working. With independent tasks, a failure in one file leaves other results available. Operations that combine files run together. Open **Tasks** to view progress and conversion notes, cancel a job or retry with the original settings. Running work stops at the next cancellation check.
4. Compare a single unprotected PDF output with the original in the preview, then choose **Download**. Multiple outputs from one request download together in `PDF-tools.zip`. From **Tasks**, preview supported files, download successful results together or continue with another compatible tool. Local previews of Office documents can differ from the application used to open a download.
5. In the full app, use **Process files** and then **Add to extraction** from an idle workspace to append one unprotected PDF, DOCX or XLSX. Only **Start extraction** submits the files using the configured provider. Cloud extraction still requires a network connection.

The current tab holds up to 30 batches and 100 tasks, including finished work. Save results before clearing tasks, reloading or closing the toolbox. Uploads and conversions may use temporary files on the computer. The browser checks for 384 MiB of retained files before accepting more work. Download and clear finished tasks if prompted.

**Save result session** downloads a local `.pdftasks` file. **Restore local session** appends the completed outputs to Tasks without rerunning conversions. Sessions exclude inputs, passwords, unfinished work, original files returned unchanged by compression and tool settings. Store the file privately. The session format adds no encryption and may contain unprotected output. The browser can prompt before closing a tab with running jobs or unsaved results.

#### Review results before printing

* Merge shows the output range of each source. Split shows color-coded groups. Extract lists the page order and destination names. Insert blank pages using either adjacent sheet or a standard paper size.
* Compare original and compressed detail at up to 8×. If a rewrite cannot save space, the result notes explain why. Check first and last imposed sheets, empty cells, cut lines and long-page scaling. Invoice printing includes 12 A4 layouts.
* Set paper orientation and margins in the image binding preview. For multi-frame TIFF files, select frames in the preview or type a frame range. Selected frames retain their original order and rotate together.
* Place up to eight stamps, hold Alt to suspend snapping, and set tiled watermark spacing or alternating page positions. Five local style slots exclude text and file data. Export styles to reuse them when the standalone port changes. Check first, last, odd and even page numbers together.

| Goal | Options and output |
| --- | --- |
| Organize pages | Select odd, even or individual pages, or invert a selection. Drag a selected page to move the group, or choose **Move to…** to enter its new starting position. Undo or redo changes. Use **Find blanks** on a single PDF and review suggested pages before deleting. |
| Crop, divide or resize | Draw the crop box or enter its dimensions and margins in millimeters. Divide pages evenly or drag custom cut lines. Edit one page at a time or copy its settings to specified pages. Match the width of a reference page or enter a target width. |
| Prepare for printing | Place pages or invoices on A2, A3, A4, A5 or actual-size sheets with optional dashed guides. Grids support 1 to 6 rows and columns. Join pages edge to edge in a horizontal or vertical strip. Long strips scale down proportionally if either side exceeds 14,400 points. |
| Reduce file size | Lossless compression keeps original image pixels. Balanced and strong settings can reduce image detail. If rewriting would increase the file size, the tool returns the input PDF. |
| Add marks | Place a stamp on individual pages or copy the position to other pages. Drag single watermarks, adjust angle and opacity, or tile a watermark. Check font substitutions and exact placement in the preview. |
| Number pages | Choose single pages, mirrored positions for duplex printing or two numbers per spread. Set a starting number, minimum digits and an optional cover skip. `{page}` advances over selected pages. `{total}` counts the full document, excludes a skipped cover and doubles for spreads. |
| Work with images | Combine individual images and TIFF frames into a PDF, render selected pages as PNG or JPEG at 72 to 300 DPI, or extract embedded pictures as PNG. High-resolution pages render in groups. Limits still apply to each image (25 million pixels), rendered pages per request (960 million pixels) and total output size. |

### Convert Office files and scans

**Office to PDF.** Auto prefers local LibreOffice, which is required for legacy DOC, XLS and PPT. DOCX, XLSX and PPTX can use the built-in renderer. For Excel, keep print settings, fit to page width or fit each sheet to one page. Save current formula results first. Compare output with the source. Font checks sample the first eight output pages at most. Estimated Excel scaling, declared fonts missing from the sample and page-count changes are review hints. A declared font may simply be unused. Files with macros or external connections may be rejected.

**PDF to Office.** **Smart** balances layout and editability. **Prefer editable content** favors flowing text, compact rows and native objects. **Preserve appearance** uses a full-page picture and skips OCR. Conversion follows visible page boundaries, including rotated, cropped and divided pages. Word can distinguish aligned prose columns from tables. PowerPoint can recreate simple filled rectangles as movable shapes. Complex graphics may remain pictures. Check slide notes and conversion messages.

**Excel output.** By default each selected page gets a sheet. Optional type detection converts unambiguous amounts, percentages and dates while keeping codes, leading zeros, long numbers and formula-like strings as text. Merge consecutive pages when each contains one table with the same column headings. Verify values and header alignment before calculating totals.

**Scanned pages.** Local OCR is enabled by default for recognition. It reads image-only pages and large scans mixed with native text. Existing page numbers and other native text are retained. Blank pages keep their place. When OCR fails, the page keeps its image and the converter reports the affected page. Small images, uncommon layouts and faint scans can still lose text. Review decimal points, identifiers and table columns.

**Other installations.** The standalone offline ZIP includes LibreOffice and OCR. For the full app or a source installation, place `LibreOffice/program/` beside the application executable or under `demo/`, use a standard local LibreOffice installation, or set `PDF_TOOLS_SOFFICE` to the absolute path of the local LibreOffice executable. OCR needs RapidOCR with compatible local models or Tesseract on `PATH` with at least one of `eng`, `chi_sim` or `chi_tra`. Restart the service after changing components. You can check Tesseract languages with `tesseract --list-langs`.

**Passwords and originals.** Use a protected PDF only with its known owner password. Group files with different passwords into separate runs. Passwords may contain up to 127 UTF-8 bytes. Only **Protect PDF** writes a password-protected output. Keep signed originals because rewriting can invalidate digital signatures. A stamp adds a visible mark only. Cropping and tiling can leave hidden content recoverable. Use a dedicated redaction tool for confidential information.

**Batch limits.** Defaults are 20 MiB per file and 20 files per request. Each request allows at most 100 files, 64 MiB of input and 1,000 PDF pages. Outputs must fit within 128 MiB and 1,000 files. Office conversions allow 50 MiB of output, 200 selected pages per PDF and 30 OCR pages per request. Reduce the range or DPI if necessary.

For developers, run `python -B -X utf8 windows-pack/offline_pdf/regression_samples.py` from the repository root with the synthetic test archive in `qa-a23/ppddff-review/`. Append `--source` for the Python launcher. The seven checks cover visible content, mixed scans, blank pages, layout, Excel values, independent tasks and image rendering.

## Portable version for Windows

Extract all of `Smart Document Extraction.zip` to a writable location, such as your Desktop, Documents folder, or a folder on drive D. Open the `Smart Document Extraction` folder and double-click `Smart Document Extraction.exe`. Keep the `runtime` folder next to the launcher.

The browser opens `http://127.0.0.1:8000/`. The app stores settings and data in the extracted folder. Double-clicking the launcher again opens the running service.

## Linux and development setup

Run these commands from the directory containing `main.py` (`demo/` in the source tree).

```bash
pip install -r requirements.txt
uvicorn main:app --host 127.0.0.1 --port 8000
```

Open `http://127.0.0.1:8000/` or `http://localhost:8000/` on the same computer. The home page establishes a session using an HttpOnly cookie. After the initial setup, select **Reconfigure model** on the main screen to reopen the settings page.

In model setup, **Tab** and **Shift+Tab** cycle through available controls. The dialog scrolls to keep keyboard focus visible, including on a scaled display. When you reopen settings, choose **Back to workspace** or press **Esc** to discard unsaved changes and return to the button that opened it. A valid session and a working model configuration are required to enter the extraction workspace. The PDF tools require only the session.

In Windows high contrast mode, keyboard focus has a solid outline. Selected model buttons are underlined. Dashed edges mark unsaved cells, differences and pending reviews. A double line marks confirmed reviews.

### Access and model settings

Browsers connecting over a local network require a service access token. A token entered manually applies only to the current page. The service reads `A23_API_TOKEN` at startup. If it is unset, the service generates and reuses `.a23_token` in the application root (the directory containing `main.py`). API clients can use the `Bearer` scheme in the `Authorization` header or send the token in `X-A23-Token`. Interactive API documentation is disabled by default.

The model setup page saves settings to `A23_llm_config.local.json` in the application root. Clearing the saved configuration restores the initial settings from the process environment.

The optional cloud credentials are `DEEPSEEK_API_KEY`, `KIMI_API_KEY` and `OPENAI_API_KEY`. Keep the public `.env.example` template blank. Never put real credentials in source control or a support report.

- Cloud model hosts must match exactly. The defaults are `api.deepseek.com`, `api.moonshot.cn`, `api.moonshot.ai`, `api.openai.com`, and `generativelanguage.googleapis.com`. Use `A23_LLM_ALLOWED_HOSTS` to add hosts.
- Local services can use `127.0.0.1`, `localhost`, or `[::1]`. Model requests use HTTP or HTTPS with redirects disabled.
- The default browser origins are `http://127.0.0.1:8000` and `http://localhost:8000`. Use `A23_CORS_ORIGINS` to add origins. Separate multiple values in either setting with commas.

Existing DeepSeek and Kimi configurations remain supported. You can also use Ollama, LM Studio, vLLM, Xinference, and other OpenAI-compatible services. `backend/llm_gateway.py` implements the shared gateway. The top-level `llm_gateway.py` preserves older import paths.

### Model request limits

Each running service process shares one request queue across documents, chunks, PDF follow-up calls, AI table edits and connection tests. Set these environment variables before startup. Use decimal integers without spaces, signs or leading zeros. Missing or invalid values use the defaults.

| Setting | Default | Accepted range | Meaning |
| --- | ---: | ---: | --- |
| `A23_MODEL_MAX_CONCURRENCY` | 4 | 1 to 16 | Maximum simultaneous model requests |
| `A23_MODEL_MIN_INTERVAL_MS` | 200 | 0 to 60000 | Minimum milliseconds between starts, including retries. Zero disables spacing |
| `A23_MODEL_MAX_RETRIES` | 2 | 0 to 3 | Extra attempts per request. Zero disables automatic retries |
| `A23_MODEL_KEEPALIVE` | 1 | 0 or 1 | Allow cloud extraction to reuse an idle HTTPS connection for matching provider settings |

For built-in cloud hosts on the standard HTTPS port, the service keeps up to eight idle connections per process for reuse within 15 seconds. Each connection has a single borrower. The SDK client, cookies and headers are separate for each lease. The pool rotates healthy connections and avoids near-expiry sockets when fresher ones are available. TCP and TLS each have an eight-second timeout. The first attempt for a parallel chunk uses three seconds per stage when retries are available and no daily budget is configured. A smaller configured timeout always takes precedence. Reading the model response keeps the normal timeout. Set `A23_MODEL_KEEPALIVE=0` to restore fresh transports and the original connection timeout. Local models and connection tests keep their own connections.

If the provider returns HTTP 429 or a temporary network error, the service waits before trying that request again. With the defaults, a request gets at most three attempts including the first. A 429 also delays other requests in the same process. An explicit quota exhaustion response or a requested delay above 30 seconds ends the retry sequence. Check your quota before resubmitting. If a connection drops after the provider receives a request, another attempt can incur another charge.

### Model usage and daily budgets

Open **Task center & usage** to see today's requests, automatic retries, reported tokens and budget status. The day follows the server's local calendar. Counts persist across restarts and cover all models, connection tests and AI edits used through this service.

Open **Usage trends and export** and choose the last 7 or 30 days, including today. The summary, daily trend and totals by requested model use one snapshot. **Refresh statistics** updates this view. **Export CSV** and **Export JSON** download a fresh report for the selected period. Exports contain only dates, reporting dimensions and counters. Missing token counts are blank in CSV and null in JSON. Older usage without a model, path-like names and unsafe identifiers appear under **Unclassified**.

Set either limit before starting the service. Leave it empty or set it to `0` for unlimited use, the default. A positive limit must contain 1 to 12 decimal digits without spaces, signs or leading zeros. An invalid setting blocks new model requests until corrected.

| Setting | What it limits |
| --- | --- |
| `A23_DAILY_REQUEST_BUDGET` | Model attempts per day, including automatic retries, HTTP errors and failed connections |
| `A23_DAILY_TOKEN_BUDGET` | Reported total tokens per day, checked before each new attempt |

The service counts an upstream total or the exact sum of a complete input and output pair. Missing totals are marked as unreported. A partial total covers only requests with known totals. Use a request limit as a safeguard when the provider omits usage. With a token limit enabled, each service process sends one request at a time. The last request can exceed the limit because its cost arrives with the reply. Separate processes may have requests in flight together.

Once a limit is reached, new model calls stop. Check the daily status before retrying manually. Reopening results and local exports remain available. A manual retry creates new task IDs and the batch retains the usage of earlier attempts. The retries counter includes only automatic attempts after the first.

Set `A23_BUDGET_WARNING_PERCENT` to an integer from 1 to 99 for an early warning when a configured daily limit reaches that percentage. The default is 80. Set it to 0 to turn warnings off. A warning allows requests to continue until a limit is reached.

Set `A23_USAGE_RETENTION_DAYS` to 30 through 3650 days (default 90). At startup and every 24 hours the service expires old daily and per-model counters and eligible task usage and timing records. Active work and attempts linked to retained batches keep their task statistics. This cleanup leaves task results, saved exports and files in place. Invalid warning and retention values use their defaults.

### Files and database

Uploads, exports, and file history default to `test_files/` in the application root. `HISTORY_FILE_DIR` accepts an absolute path or a subdirectory relative to that root. The default limits are 20 MiB per file and 20 source files per batch. Use `A23_MAX_UPLOAD_BYTES` and `A23_MAX_BATCH_FILES` to adjust the respective limits.

Use a dedicated history directory without links or Windows junctions. Upload limits accept positive integers up to 512 MiB per file and 1,000 files. Office uploads also have a limit of 4,096 archive entries, 128 MiB per expanded part and 256 MiB expanded in total. Remove encryption or split a larger document before uploading. The table editor and reference results allow up to 1,000,000 cells when expanding a table.

`A23_MAX_JSON_BYTES` limits non-multipart request bodies to 32 MiB by default. It accepts 1,024 through 67,108,864 bytes. Empty or invalid limits use the defaults. JSON requests may contain up to 64 nested objects or arrays. Smaller limits for revisions and duplicate checks still apply.

Excel exports and edits write incoming formula-like text as text. Existing formulas in trusted workbooks can still run when you open them. Use templates from a trusted source. Editing a document retains supported text and table formatting and removes active HTML and external resources.

The default SQLite database is `A23_data.db` in the application root. To use a different database, set `A23_DATABASE_URL` before starting the service. `A23_SQLITE_TIMEOUT` controls the normal SQLite lock wait in seconds. Leave it blank for 30 seconds or set a finite positive number.

```bash
export A23_DATABASE_URL=sqlite:///./your_data.db
```

### Back up or restore a local SQLite database

Before upgrading or compacting, stop the service and choose a private folder with enough free space. In a source checkout, run the following commands from `demo/` using Python. Substitute the actual database path if you changed it. The first command creates a backup. Use the second only when you need a restored copy.

```powershell
python -B -m backend.sqlite_recovery A23_data.db A23_backup.db
python -B -m backend.sqlite_recovery A23_backup.db A23_restored.db
```

Both commands require a new destination name. Keep the original database and its companion files together. The tool copies committed SQLite data, including committed changes in the write-ahead log, and checks the copy before making it available. If the destination or one of its SQLite companion files exists, choose a different name. To use the restored copy, point `A23_DATABASE_URL` at it before starting the service and verify the results and review history. Keep your backup until you have checked the restored data.

This database-only copy contains sensitive task records. Use a data snapshot to include retained documents and the learning library as well.

If saving or exporting fails, free disk space, check write permissions or close other programs holding the file, then retry. The app writes Office exports to a temporary file and replaces the destination only after a successful write. If storage cannot record a background failure, refresh the task list after restoring write access. The service retries saving the failure status without repeating the model request.

### Create and restore an offline data snapshot

Finish pending work and stop the service. From `demo/` in a source checkout, choose a private folder on a local disk. Allow space for the database copy, archive and restored data. The following PowerShell commands use a folder excluded from Git. Use a new name for every archive and restore.

```powershell
New-Item -ItemType Directory -Force .a23-snapshots
python -B -m backend.data_snapshot create . .a23-snapshots/backup.zip
python -B -m backend.data_snapshot restore .a23-snapshots/backup.zip .a23-snapshots/restored --dry-run
python -B -m backend.data_snapshot restore .a23-snapshots/backup.zip .a23-snapshots/restored
```

- The default sources are `A23_data.db` and `test_files/` under the first argument to `create`. For custom locations, pass `--database` and `--history` with the actual paths. The snapshot includes committed SQLite changes in the WAL, retained uploads and outputs, batch summaries, learning samples and their files. Active work or a detected change during backup stops publication.
- Keep the ZIP private. It is unencrypted and contains original documents and saved financial rule snapshots. Provider settings, access credentials, raw debug files and the original `.env` are excluded. A check for common credential patterns cannot sanitize arbitrary documents. Browser drafts and named sets stay in the browser. Export named rules separately.
- Restore only a trusted archive. SHA256 checks detect corruption but cannot authenticate the sender. Keep the original ZIP intact. The tool accepts a single uncompressed archive under 2 GiB with up to 20,000 data files. It checks paths, links and hashes, verifies the staged data and refuses any existing destination, including an empty directory.
- Run `--dry-run` first. It verifies the archive without creating the destination and prints a JSON summary by category, omitting file names. Compare `required_bytes` with `free_bytes` on the destination disk. The estimate rounds each file up to at least one 4 KiB block and adds 1 MiB. Insufficient space returns exit code 1. Allow extra room for migration and other disk activity. The preview reserves no space.
- Proceed without `--dry-run` only after reviewing the report. Restore checks space again before staging, then runs the full SQLite integrity check. The new directory contains data only. With the service stopped, use it as the data folder of a clean compatible application copy. Keep `A23_data.db`, `test_files/`, `learning_data/` and any `batch_summaries/` together. On first start the service migrates supported older schemas. Reconfigure the provider and check history, a source file and a sample before retiring the old copy. `configuration.json` lists selected numeric settings for reference only.
- If the process stopped mid-restore, retry the same verified snapshot and destination. Before allocating space, the tool removes only recognized, unlocked staging directories whose contents still match the archive. It reports the count and checks free space again. Preview leaves all staging files alone. Keep unmarked or altered folders for manual inspection. After a disk-full error free space before retrying. If the database is damaged, use another verified backup.

### Review storage and clean up old files

In Professional mode open **File history**. The page shows counts and sizes for uploads, temporary files, history outputs and other files in the managed history folder and its private `.a23-temp` folder. A separate row includes local SQLite files and their companion files in the total. They are always excluded from cleanup. The system temp directory, separate debug logs and learning library are outside the inventory.

1. Choose **Refresh cleanup preview** to see the eligible file names, sizes and total reclaimable space. Viewing the list makes no deletions.
2. Check the list and choose **Clean up listed files**. Confirm only if you no longer need the files. The service checks the references and file identities again, then reports how many files it deleted, skipped or could not remove.
3. Refresh the preview if it expires or if the service restarts. Each preview is valid once for five minutes on the process that created it.

Set these environment variables before starting the service. Use whole numbers in the ranges shown. Invalid values fall back to the defaults and the preview identifies the affected settings. Refresh the preview after changing a setting.

| Preview cleanup category | Environment variable | Default | Accepted range |
| --- | --- | --- | --- |
| Orphaned temporary files | `A23_TEMP_RETENTION_HOURS` | 24 hours | 1 to 8760 hours |
| Unreferenced uploads and outputs | `A23_STORAGE_RETENTION_DAYS` | 30 days | 1 to 3650 days |

These ages determine eligibility for manual cleanup. For unsubmitted uploads and failed, cancelled, interrupted or timed-out jobs, both the source and the task record must be old enough. Queued and processing tasks, retained batches and saved summaries protect their files. Unknown files and links are excluded from preview cleanup. Removing a recovery entry can make its files eligible later.

**Recent cleanups** shows the five latest manual operations with local time, deleted, skipped and failed counts, and bytes freed. The database keeps the latest 50 summaries without file names or paths. An active cleanup remains protected until it finishes. Automatic removal of temporary files and successful standalone uploads is excluded. A running cleanup shows provisional progress and prevents a second cleanup. If the process exits, startup or the next preview checks the interrupted segment against the same directory. Recovery only updates counts. Review the fresh list and confirm to continue. Unvisited or unverifiable items count as skipped. External changes to the same files can affect the counts. Locked files can be retried after unlocking. A fresh preview checks for new references and never reuses an earlier approval. A preview opened during a cleanup is for inspection only. If another operation records a newer audit, refresh the preview and confirm again (HTTP 409). If the recovery scan cannot finish because the disk is full (507) or a file is busy (423), the service retains the pending record. Free space or release the lock, then refresh storage usage before confirming a new cleanup.

### Compact a local SQLite database

In **File history**, refresh the preview to see the main database page count, page size and free pages. SQLite already reuses free pages. The estimate multiplies free pages by page size. Disk usage includes companion files and can change by a different amount.

Back up the database, allow extra disk space for rebuilding it and choose a quiet period. Choose **Review database compaction**, then **Compact database** and confirm. This is independent of file cleanup. The service refuses compaction while tasks are queued, processing or still held by a worker. Wait for those tasks to finish before trying again. New submissions can also be rejected while maintenance runs.

Recent operations include successful, blocked and failed compactions. The reported saving is the reduction in main database pages. Readers can delay disk space recovery. A read-only database or an external write lock can prevent even a blocked attempt from being logged.

## Extract, review, and export

- Select one or more `.xlsx`, `.docx`, `.pdf`, `.txt`, `.md`, `.csv`, `.json`, `.html`, or `.htm` files. Empty or unsupported selections are reported before submission. The service validates a batch before queuing any files. Damaged documents and PDFs without readable text require a new copy or a text layer.
- **Queued** files are waiting for their turn. **Processing** files have started. Each batch runs in file order. Single files, batches and manual retries share a limit of four active documents per service process. Set `A23_MAX_CONCURRENT_TASKS` to an integer from 1 to 16 before startup to change it. Invalid values use 4. This limit counts documents. A document may use multiple model requests for its text chunks.
- A queue position of 1 means the file is next in this process. Later files in a batch show their original file number until they join the queue. Processing time starts when a file leaves the document queue and includes any waits for model capacity or retries. Older tasks may lack timing information.
- Filter a batch by name or status. **Cancel queued tasks only** cancels files that are still waiting without calling the model. Files that have already started continue. **Cancel unfinished tasks** also stops tracking active work on the server and prevents late results from replacing cancellation. An in-flight model call may still incur charges and occupies a processing slot until its parser exits. Completed results remain available. **Pause** and **Stop tracking** only affect the browser.
- Each file has a processing timeout of 1,800 seconds by default, starting when its worker begins. Set `A23_TASK_TIMEOUT_SECONDS` to a finite positive number of seconds to change it. Cancelled and timed-out tasks are never retried automatically. For a single file, **Upload again and retry** starts a fresh task. For batches, review the unsuccessful files before retrying or explicitly exporting just the successful subset.
- Review the failure category and suggested action for each file. Filters distinguish daily budgets, provider rate limits, network failures, file format issues, template mismatches, model errors, cancellations, timeouts, interruptions and other errors. After filtering a batch, use **Retry matches only** for the visible eligible files or **Retry all available** for the entire batch.
- Source lookup pages large result tables. Searching can locate a row on a different page. Exports use the full selected results.
- Check partial export notices for skipped files and their reasons. Template fills also report omitted records, missing fields, and protected values. If an export fails, correct the mapping or template and retry the export from the completed results.

### How extraction and filters work

The source file selects the reader in both modes. Excel reads worksheet rows locally. A regular comma-separated table or a flat JSON array with consistent keys can also be read locally for direct extraction, column selection and supported filters. A JSON object with one array named `rows`, `data`, `records`, `items` or `result` is supported. Ambiguous files, semantic requests and learned examples use the configured model. The structured reader enforces limits of 20 MiB, 100,000 rows, 256 columns, 500,000 cells and 131,072 characters per value. Split larger files if prompted.

Word, PDF and other text inputs use the configured model. A mixed batch reuses the template field names. Long inputs are processed in sections and joined in source order. Distinct source rows can have identical values. Review duplicates before removing them.

- **Fill a template from CSV or JSON.** For a regular table and an unambiguous match for every template field, simple requests such as `Please fill the template` and `Populate the form` or their supported Chinese equivalents use local extraction. The original columns and row order remain available for review. Instructions that require interpretation, conflicting columns and learned examples still use the model.
- **Check a Word match.** Numeric checks and source links reuse paragraph matches within a document. A change in the compared values or fields triggers a new match. Ambiguous paragraphs still require review.
- **Review single-column PDF reports.** For simple cloud form filling, the reader can combine complete records from a long report with repeated measures. On a short, single-page report it can label the numbers and verify the model's choices against the source. If those choices fail verification, extraction restarts from the original page text. Tables and uncertain layouts keep the ordinary PDF workflow.

- **Use an exact status or a period.** A status filter uses the designated status field. Ask for a substring explicitly when needed. A year, month or quarter selects that entire period. In a list of provinces, any listed province qualifies. An additional numeric threshold must also be met.
- **Review PDF evidence.** The service reuses one pass over the PDF for text, tables, source coordinates and checks. Verified table pages can skip the second model pass. A clearly matched physical row can restore a missing record in place. A conflicting value without a unique match is flagged for review.
- **Specify the record and fields.** For example, enter `One row per invoice line. Include ID, date, amount and currency.` Excel worksheet labels and Word form placeholders or detail headers guide extraction. The service keeps extra columns needed for filtering and mapping. Confirm the mapping before filling.
- **Use explicit conditions.** `Date between 2025-01-01 and 2025-01-31` includes both dates and the intervening days. `Province is Guangdong and GDP > 5000` combines province and numeric filters. `Notes contain purchase, exclude cancelled` searches for terms in record values. Use complete dates and name the measurement column. An explicit unit in a value, its column heading or a separate unit field helps compare values at different scales.
- **Check reading notices.** The same filters run after extraction and any PDF supplement. In instructions for several tables, put the city and its timestamp together in each section. Repeating the same timestamp is supported. Ambiguous groups, unavailable columns or incompatible units can leave records for manual review. A province filter needs a province or region value in the input. The service does not infer a province from a city name.
- **Verify coverage.** Check the result against the source when the service flags an unmatched template field, a blank cell, a repeated record, an unverified PDF passage or a difference from an explicitly requested row count. Repeated source rows are retained. An empty optional cell may be intentional. Business checks remain a separate review step.
- **Cloud extraction.** With a suitable template the model can return column names once and a sequence of value arrays. The service validates each array against the headers and restores the original row dictionaries before filtering and tracing. A malformed compact reply triggers one correction in object format. Set `A23_COMPACT_ROWS=0` to use the object format throughout.
- **Automatic form filling.** For a simple fill request, the service can ask the cloud model to map lettered values to template columns or read a shared sentence layout once. It checks the selected amounts and record order against the source. If a check fails, it sends the original text through ordinary extraction, which costs extra requests. Custom instructions and filters keep the full prompt. Pure paragraph HTML and HTM can omit markup in cloud requests while keeping the original source for review.
- **Result caching.** The cache is off by default. To opt in, set `A23_EXTRACTION_CACHE=1` before starting the service. Eligible results with complete source evidence may then be reused in the same authenticated browser scope while the service runs. Set `A23_EXTRACTION_CACHE=0` for live timing tests. API clients can bypass reuse for one request with `X-A23-Cache-Scope: off`. This setting controls the project's own result cache. A provider may independently reuse input prefixes.
  An enabled cache holds up to 64 results for 900 seconds, with a 32 MiB payload budget per process. Override these limits with `A23_EXTRACTION_CACHE_MAX_ENTRIES`, `A23_EXTRACTION_CACHE_TTL_SECONDS` and `A23_EXTRACTION_CACHE_MIB`. Change `A23_EXTRACTION_CACHE_VERSION` to invalidate existing entries.
- **Check long documents.** A primary section that fails or returns invalid or truncated JSON after the correction attempt fails the task. A failed optional PDF supplement leaves the primary result available with a notice. More sections can mean more model calls. Check the source before relying on the result, especially for image-only pages and very long single lines.

### Check what was read

**Document reading notices** groups issues by filename after extraction. The notices stay with the saved task, including paged previews. They do not add columns to exports or supply values for template fields.

- **Word** reads nested tables up to eight levels including the outer table. It skips deeper tables with a warning. Merged cells contribute their nested content once. The reader keeps inserted and moved-in text and excludes deleted and moved-out text, comments and comment authors. Check the final text when revision marks are present. The original file stays unchanged.
- **Word headers and notes** are checked before extraction. A page break alone adds no rows. Matching copies of explicitly marked table headers are skipped in the extracted text and kept in the source preview. Footnote and endnote bodies and recognizable reference marks are excluded. Check ambiguous marks against the original.
- **Excel** reads visible worksheets by default. Click **Choose source worksheet** under an Excel file in either mode to list the sheets and select just one, including a hidden or very hidden sheet. You can return to **All visible worksheets**. The choice applies to that file and is preserved on batch retry. Template selection is separate.
- **Large Excel sources** can be read in sections. When the initial preview is limited, choose **Browse Excel source in segments**, select a file and worksheet and enter a one-based physical row number. Each request shows up to 200 rows from the original selection. Hidden and empty rows count toward the row number. Wide or very long rows may be clipped. The original stays available after parsing until removed by an eligible cleanup or manual deletion. Saved results remain available independently. Split the workbook if the app reports a safety limit.
- **Excel formulas** use the last value saved by the spreadsheet application. Missing cached values stay empty. The notice includes a count and up to five cell addresses per affected sheet. Recalculate in Excel, save and upload again. The service cannot check whether a saved value is current.
- **Excel values** use ISO dates and retain time components. Common formats preserve leading zeros, thousands separators, decimal places, percentages and short quoted labels. Currency and accounting formats include ¥, $, € and parenthesized negatives. Supported formats can have separate sections for positive, negative, zero and text values. Accounting dashes for numeric zero become an explicit zero. Extra stored digits are kept. Conditional formats and conflicting units fall back to the stored value.
- **Financial checks** accept common currency signs and accounting negatives. Percentage ranges use fractions. For example, set a maximum of `0.125` for `12.50%`. For invoices, set a sum rule for **Net Amount** plus **Tax Amount** against **Gross Amount**. Sum and subtotal rules on recognized monetary fields flag conflicting explicit currencies even when the figures add up. Keep separate totals for each currency. The app does not convert currencies.
- **PDF** keeps pages with readable text or tables. A page containing images without readable text or tables may need OCR. Check the listed pages against the original. Blank pages and page reading errors are reported separately. Each group lists up to 60 page numbers and its full count. Extraction does not run OCR automatically. For scans, use **Offline PDF tools** to convert the pages to Word or Excel with local OCR, review the output and submit the converted file.
- **Tables spanning PDF pages** can reuse the previous page's headers when adjacent ruled tables have matching column positions, compatible data types and evidence of continuity. A repeated heading is excluded from structured data. The source preview retains the original page and row positions. If column counts differ or continuity is unclear, the tables stay separate. Check the indicated pages against the original, especially the first data row. Blank and image-only pages interrupt continuation.
- **PDF margins** are checked on documents with at least three pages. The reader omits recurring, isolated headers, footers and matching page counters from extraction text. It checks physical position and preserves matching body text and table cells. The original page preview remains available for comparison. Unusual margins, rotated pages and uncertain counters may still appear.
- **PDF layout warnings** identify possible borderless columns or a record split across a page break. Check column alignment in the source. For a split, compare the indicated page's first row with the previous page's last row. The reader keeps the fragments separate and leaves unruled text available for review.
- **Two-column PDF text** is read down the left column and then down the right when the two blocks are distinct and every line can be verified. Large headings spanning both columns stay in place above or between sections. If the boundaries are unclear, the reader keeps the original order. The source preview keeps the physical layout.
- **Figure captions and table notes** stay in the text. The reader flags likely captions and notes by page. Check which figure or table each belongs to, especially when units are given in a note.
- **Merged PDF headers** can form two or three levels in ruled tables. A field such as `Sales / Tax` keeps its parent label. Matching repeated tiers are excluded from the data. If only the last tier repeats on the next page, the reader needs unique labels, aligned columns, consecutive identifiers and compatible values to reuse the parent labels. Ambiguous hierarchies retain the original grid for review.
- **Changes to PDF headers** can start a separate table even when flattened column names look identical. Check the indicated pages for changes in column count, tier structure, grouping or field names. Automatic template supplementation uses matching full field names after a detected change.
- **Vertically merged PDF cells** can supply a text label such as a region or department to multiple records in the same group. The source link points to the starting cell. If the span touches a recognized Chinese or English subtotal, total or summary, the reader leaves its blanks unfilled. Check the indicated pages for amounts, identifiers and uncertain spans.
- **Rotation and dense tables** have separate page notices. A rotated grid is available for comparison but cannot supply inferred headers to the next page. Check text orientation and the rows at page breaks, especially in compact tables containing Chinese and English.

### Preview and edit large results

For results over 300 rows or fields, 6,000 cells or 1 MiB of saved JSON, the browser requests a read-only first page. Select a file, jump to a page or move across wide tables in groups of 20 columns. **Compare saved versions** loads differences on demand. **Export full results**, template mapping and template downloads use complete saved results even when only one page is visible.

Set `A23_RESULT_PAGE_SIZE` to 10–200 rows or fields before starting the service. The default is 100, including when the setting is invalid.

1. Choose **Edit by page** and click a value, or press **Enter** on that button to focus the first editable cell. **Tab** moves between cells, **Enter** moves down within the page and **Shift+Enter** inserts a line break. **Esc** restores the value and review decision from when the cell received focus. Orange highlights show unsaved edits. Changing pages or files keeps the edits in memory. Extra columns marked with an asterisk remain outside the declared export columns.
2. Choose **Review by page** to check the selected file. **Only show rows needing review** starts enabled. Filter by issue type or page through matching rows. **Locate** opens the matching cell, including its column group. **Locate first match** shows the earlier occurrence of a duplicate.
3. Correct a value and choose **Recheck**. With an installment rule active, the open review panel also rechecks automatically after you pause typing. The service checks this file with your unsaved edits, without saving or calling a model. Choose **Confirm review** to accept a row. Clear the pending filter to see confirmed rows and use **Reopen** to cancel a confirmation. Editing a confirmed row reopens it.
4. Choose **Save changes across pages** to submit changed cells and review decisions across the batch. If another editor saved changes, compare and merge your edits. When you have no edits to that file, choose **Load latest version**.
5. In a paged batch, choose **Check across files** to compare saved results. Select a row or its first occurrence to see that page. Save outstanding edits and run the check again to include them. A changed version prompts a reload or merge. This check never confirms or deletes rows.
6. Choose **Load full results** to replace an existing review rule set, change the layout or use AI editing. The browser asks to save outstanding edits first. Source lookup and opening a filled template for editing also load complete results for all files. Allow extra time and memory for this step.

In the full editor, **Tab** and **Shift+Tab** move forward and back through visible editable cells. **Enter** moves down in the same column, skipping filtered rows and stopping at the last visible row of the current section. **Shift+Enter** inserts a line break. **Esc** cancels this visit to the cell and restores its previous value and review state. Earlier edits remain available to **Ctrl+Z** or **⌘+Z**. These keys work both before and after expanding a large table.

While a Chinese input method is composing text, **Enter**, **Tab** and **Esc** leave the current editor and dialog open. Table drafts and review decisions update when the text is committed. After composition ends, **Esc** can close the draft manager, comparison or original view and return focus to its opener. Inline panels also let you tab back to the rest of the workspace.

Cross-file summaries accept 2–100 results with at most 1,000,000 detail rows in total. They skip field-only files, empty rows, source metadata and rows with complex cell values. Columns may be reordered. Names are compared without case distinctions. Values retain case after trimming and Unicode normalization. Each matching row in a later file counts once, even if several earlier rows match. The full editor also counts cross-file matches during local checks.

`A23_QUALITY_CACHE_MIB` sets the shared SQLite review index budget per service process. The default is 16 MiB. Set an integer from 1 to 128, or 0 to disable caching. Changing pages or filters can reuse the index for the same snapshot, rules and edits. Saving, restoring, rolling back, changing rules or switching database connections can require a new scan. Large indexes fall back to scanning without dropping findings.

`A23_QUALITY_PAGE_SIZE` sets the number of matching rows per review page (5–50, default 10). The file totals include all pending and confirmed rows. The filtered count and navigation apply to the current selection. If a row has more than 20 reasons, the list flags the omission and includes a reason matching the filter.

### Compare and mark duplicate groups

1. In a full or paged batch preview with at least two tables, open **Review duplicate groups**. It compares saved versions only. Save any edits you want to include first.
2. Start with **Entire row** or choose **Shared fields**, add 1–8 business columns and select **Apply and recheck**. Each selected name must identify exactly one column in every table. Only rows with a nonempty scalar value in every selected column qualify. A zero or false value counts as present.
   For scheduled payments, include **Contract No**, **Installment** and **Gross Amount**. If the key includes a recognized amount, the app also checks currency columns such as **Currency** or **CCY**. It skips rows with blank or conflicting currency evidence in these columns. An amount in a table without a currency column cannot match one with a currency column. Two tables with no currency column still use the selected values. Keep the sign of refunds. Selecting just a contract number groups all its installments and currencies.

   After upgrading, reopen the same files in the same order with the same key fields. The app recovers earlier decisions only when it can verify the original results and every member of the group. Recheck pending groups, including any split by currency. An explicit reset takes precedence over older decisions.
3. Open a group to compare its members against the first row. Highlighted cells differ from that reference. Each group spans at least two files and includes all matching rows, including repeats in the first file. The comparison can mask sensitive data and shows up to 64 columns and 512 characters per cell. Check the source if a warning appears.
4. Choose **Keep**, **Ignore** or **Reset** on a member. The server saves each marker immediately. These markers leave the extraction, quality confirmations, ordinary exports and filled templates unchanged. Reopen the same saved results in the same order with the same matching rule to recover decisions. Changing the files, their revisions or the field combination starts a separate review. If another reviewer changes a marker, recheck before saving again.
5. Download all groups as CSV or JSON. Reports contain totals, normalized matching field names and each member's group, file number, row and status (`pending`, `keep` or `ignore`). Numbers start at 1. File numbers include skipped results in the original selection. Reports omit filenames, task IDs and document values. CSV protects formula-like field names.

The browser remembers up to 16 field selections as column positions and fingerprints. Set `A23_DUPLICATE_EXPORT_MAX_ROWS` to 1–1,000,000 to limit report size by member count. The default and invalid-value fallback are 1,000,000. An oversized report is rejected in full.

SQLite keeps the latest review for each ordered file selection and matching rule. Saving a decision on a newer result starts the older review's retention period. Set `A23_DUPLICATE_RETENTION_DAYS` to 30–3650 days (default 90, also used for invalid values). At startup and every 24 hours the service can remove up to 500 expired reviews and their markers. It preserves records associated with retained batches or saved summaries and skips uncertain links. Older databases upgrade automatically. Reviews saved before task associations were recorded remain protected until a later decision on that exact snapshot establishes the link. This cleanup leaves documents and result history intact.

### Review extracted results

1. Choose **Review extracted results** after a single extraction or batch. The page checks the available results locally, without model requests or confidence scores. Open **Only show rows needing review** to focus on flagged rows.
2. Check the reason and select **Locate** to edit the cell. Orange outlines indicate pending review. A corrected row stays on the list until you choose **Confirm review**. Green outlines indicate confirmed rows. Turn the filter off to reopen a row or use table-wide tools.
3. Choose **Save revisions and reviews** to save changed values and confirmations across the current files together. Wait for the server confirmation. If another editor has changed a task, the service rejects the whole save and the page offers a comparison.
4. Choose a file to see its version and recent changes. **View original** opens a read-only copy of the extraction before its first revision. **Restore original** asks for confirmation, restores the selected file and clears its review decisions. Previously downloaded files are unchanged.
5. Use the **Excel**, **CSV** or **JSON** buttons in the review panel for all saved results. Normal Excel and Word template fills also read the latest saved values. The review filter never limits the export. Pending rows are included. The CSV uses UTF-8 with a BOM and protects formula-like strings with a leading apostrophe. The JSON file contains `columns` and `rows`, preserving unedited value types.

Revisions address existing value cells. Edits to a cell are stored as text. To keep formatting, change the table layout or edit a filled workbook, use **Save and download**. For ordinary value edits this saves revisions first. A separate file can preserve layout changes that cannot be written back to the original fields. Review markers are excluded from downloads.

The full editor displays large results in pages of up to 150 rows. Edit values on any page, jump to a row from the review list or undo a value edit across pages. Saves include edited cells and review decisions across all pages, including hidden rows. The browser skips unchanged files. Changing the review rules can require a fresh list of review decisions. Choose **Expand full table** before using formatting, structural tools or AI adjustments. Expansion uses more memory.

The service accepts up to 10,000 changed cells per task by default. Set `A23_REVISION_MAX_CHANGES` to a whole number from 1 to 100,000 to adjust this limit. Invalid settings use the default. A single save accepts at most 100 tasks, 100,000 changes and 16 MiB of JSON.

Checks flag empty detail rows, later copies of an identical row, missing core values and unrecognized amount, number or date formats. They use recognized English and Chinese headers, including names, IDs, amounts, quantities and dates, plus explicit required markers. Each file supplies its own headers. Dates should use a year-first format such as `2024-02-29`. Unusual formats and legitimate repeated rows may need manual confirmation. A clean check cannot establish that a value agrees with its source.

### Restore local drafts and resolve conflicts

The editor automatically saves changed values and review decisions in this browser after a short pause. Drafts are separate for each service, task, base version and editing session. On reopening the task, choose **Restore draft** to inspect unsaved edits or **Discard draft** to remove the selected copy. A matching draft stays local until you save. A successful save clears that copy and keeps newer edits made during the request. Edits in other tabs remain separate.

On a large result, choose **Edit by page** to recover changed values and individual review decisions across pages. Use **Load full results** for drafts that replace complete review lists or use incompatible rules. Layout changes, formatting, AI changes to table structure and filled templates require a separate file. Local drafts do not affect downloads.

**Manage local drafts** shows the task ID, base version, last update, expiry and size of each draft for this service in the current browser. You can delete the selected draft, expired drafts or all drafts for this service. Each action requires confirmation. Deleting a draft leaves current page edits and server results intact. Further edits can create a new draft.

* `A23_DRAFT_RETENTION_DAYS` sets the number of days without updates before a draft is marked expired (1–365, default 30). Expired drafts remain recoverable until deleted.
* `A23_DRAFT_CAPACITY_KIB` sets a per-service limit (256–4096 KiB, default 4096). Usage counts UTF-16 keys and values, including expired and damaged entries. At 80% the editor recommends cleanup. A write over the limit leaves existing copies intact. Invalid settings use the defaults.

Drafts can contain sensitive business values in plain text. Use a trusted browser profile and delete unneeded drafts. Clearing site data deletes local drafts. Browser quotas can be lower than the configured limit. If storage is unavailable or full, save to the server before leaving the page.

If the server has a newer version, the service compares your edits with the saved base and current values. Cells edited differently by both sides require a choice. Select **Keep local** or **Use server** for each cell, or set all choices together and adjust exceptions. **Merge and save choices** keeps independent changes and checks versions again. An intervening save requires another comparison. Review any affected rows. An expired base or incompatible layout prevents a safe merge and leaves the draft available.

### Compare, download and recover saved changes

1. Save outstanding edits, select a file and open **Compare and roll back**. Compare the original with the latest saved result or choose two consecutive retained versions. Clear **Changes only** to include unchanged cells. A review decision alone can create a version with no cell differences.
2. Choose **File CSV** or **File JSON** for the selected pair. **Batch CSV** and **Batch JSON** compare each listed file’s original with its latest saved values in one download, for up to 100 files. Missing or unreadable results stop the download. An empty comparison displays a message.
3. To recover values and reviews, select a retained version and confirm **Roll back to selected version**. This creates a new version of that file. If someone else has saved since you loaded the results, reload before retrying. Review decisions can reopen if the active business rules differ.

Difference downloads contain only changed cells. The five fields are `task` (file order starting at 1), `row` (starting at 0), `field`, `before` and `after`. For a field list the row is the field position. JSON puts these records in `changes`. CSV protects spreadsheet formulas. Source metadata, paths and credentials are excluded from the export schema. Recognizable paths and key patterns in business text are masked. Review business data for sensitive information before sharing.

The service keeps the original and current versions plus up to 10 intermediate versions per task. Set `A23_REVISION_HISTORY_LIMIT` to an integer from 1 to 50. An empty or invalid value uses 10. A lower limit restricts the list immediately after restart and removes excess history on the next write to that task. Older activity summaries without saved values cannot be recovered.

### Business rules

Open **Business rules** in the full table preview. Name your set and add rules using exact column names. **Save set** keeps the definitions in this browser. **Apply and check** enables a set for the current and future results until you disable it. Using different rules reopens previous confirmations for review.

The full editor checks rules in the browser. **Review by page** asks before sending active rules to the configured service. Neither mode calls a model. If the active rules differ from those of saved reviews, use the full editor to change them.

Saving edits or confirmations stores the applied tax, discount, refund and installment rules, the default review date, the calculation engine version and a SHA256 fingerprint with each affected revision. On a paged result, run the check for that file first. The name of the set and other rule definitions stay out of revision storage. Keep sensitive data out of field labels.

You can require fields, set inclusive numeric bounds, check sums across fields, validate subtotals and totals per file, require a calendar format or match a full value against a restricted regular expression. A custom date format such as `DD/MM/YYYY` takes precedence over the default year-first check on that column. Add a required rule for optional fields that must have values. Totals use decimal arithmetic and an absolute tolerance, default zero. Set a label column and matching marker text to identify subtotal and total rows. Detail groups restart after a subtotal. Keep all amounts in the same units.

For financial checks, choose the result column and two source columns. Supply a currency for each row in **Currency** or **CCY**, or identify the currency on each amount or its header. Missing or conflicting currencies trigger review. There is no exchange-rate conversion. Each rule accepts an absolute tolerance in the currency of the row, inclusive and zero by default.

| Check | What to enter | How to interpret a finding |
| --- | --- | --- |
| Tax amount | Tax, pre-tax amount and rate (`13%` or `0.13`) | Multiply and round once. Outside tolerance, a difference up to one minor currency unit is flagged as possible rounding. A larger difference gets a separate warning. |
| Discount | Net amount, original amount and discount | Deduct a nonnegative amount or a percentage such as `10%`. Round the net only when the discount is a percentage. |
| Refund | Net amount, original amount and refund | Both `12.50` and `(12.50)` reduce 100 to 87.50. A discount or refund larger than the original triggers review. |
| Installment payments | Contract total, contract ID and payment for this row | In each file, sum signed payments by exact contract ID and currency, including interleaved rows. Negative payments reduce the sum. Supply the total at least once per group. Repeated declarations must agree. Check the last row of the group for discrepancies. |

For tax and percentage discounts, choose **Half up** (default `HALF_UP`, ties away from zero) or **Half even** (`HALF_EVEN`, ties to an even last digit). JPY and KRW use zero decimal places, KWD and BHD use three, and all others use two. For example, 10% of JPY 125 gives 13 or 12 respectively. Specify JPY explicitly when using the yen symbol. A bare `¥` defaults to CNY.

To set decimal places for a tax, discount or targeted installment rule, enter `USD=4, JPY=1` in **Currency precision overrides**. In rule JSON this is `"precision":{"JPY":1,"USD":4}`. Use up to 32 unique three-letter codes and whole numbers from 0 to 4. Codes are case-insensitive and RMB counts as CNY. Other currencies keep their defaults. The setting does not change the amounts in your document.

Use a complete ledger for installments. With no schedule, the rule compares signed payments with the total. For a schedule, enter **Due date**, **Payment status** and **Planned amount** column names as available. Blank bindings detect common headings automatically. Set **As of** to reproduce a historical check or leave it blank for today.

- With a planned amount, enter actual payments separately. For example, 60 paid against 100 leaves 40 outstanding. **Grace period in days** (`grace_days`) accepts 0–365 whole days. With the default of 0 the warning starts on the due date, even on weekends. Otherwise counting starts the next day. The balance is flagged on the last day of grace and still counts toward the contract total.
- **Calendar days** is the default. **Business days** skips Saturdays, Sundays and up to 366 unique holiday dates entered as `YYYY-MM-DD`. For example, with two business days of grace after Friday July 3, 2026 and Monday July 6 listed as a holiday, warnings start on Wednesday July 8. Rule JSON uses `"grace_mode":"business","grace_days":2,"holidays":["2026-07-06"]`. No external holiday calendar is used.
- Enter **Make-up workdays** to count selected weekends as working days. The optional `workdays` and `holidays` lists each allow up to 366 distinct dates and cannot overlap. Adding `"workdays":["2026-07-04"]` to the example above moves the warning to Tuesday July 7.
- With one amount column, use **Paid** for settled installments, **Upcoming** for future installments or **Overdue** for amounts already due. A future date indicates a plan unless marked paid. An undated **Pending** status alone does not establish lateness. For partial payments use a plan, actual payment and due date.
- The rule also recognizes phrases such as **Paid in full**, **Not due yet**, **Awaiting payment**, **Part paid** and **In arrears**. An explicit overdue status without a date still triggers a warning. Check unknown statuses, conflicting dates and ambiguous headings manually. The rule does not remove duplicate payments. The other three financial checks also work on a single document's field list.

**Check each row** is the default payment allocation. For advance or partial payments across installments, select **Earliest due first** (`"allocation":"fifo"`) and specify the planned amount and due date columns. Give each positive plan a due date. Enter each receipt once, on a plan row or on a separate row with no due date or plan amount. A paid status alone contributes no money.

- Explicitly select **Payment or refund date column** (`payment_date`) to require an actual date for each transaction. Include transactions through the review date, using the date printed on the document. Future receipts and refunds have no effect on that balance. A plan on the same row still counts.
- Selecting that column, **Refund amount column** (`refund`) or the ID pair below enables net payments. Record each reversal once as a negative receipt or a separate refund amount. Either sign in the refund column reduces the balance. Enter transactions on different dates on separate rows. Review duplicate deductions, missing dates and refunds exceeding receipts. Without any of these bindings the rule expects nonnegative payments through the review date.
- **Targeted refunds** are optional. In **Earliest due first**, set **Payment ID column** (`payment_id`) and **Refund reference column** (`refund_ref`) together. Use text columns to preserve leading zeros. Every positive receipt needs a unique ID within its file, contract and currency. For each refund or negative payment, list 1–16 posted receipt IDs in the order to debit, separated by commas or semicolons (English or Chinese). Leave the reference blank on rows without a refund. Matching trims surrounding whitespace and preserves case. The limit is 128 UTF-16 units per ID and 2,048 per reference cell. If the entire value matches an existing ID in the group, it takes priority, including punctuation. With a date binding the earlier day wins, with file order breaking ties. Otherwise use file order. A receipt and its refund can share a row.
- For example, with A at 80 and B at 60, a refund of 75 against `B, A` takes 60 from B and 15 from A, leaving 0 and 65. Each subsequent refund uses the remaining balances. Every listed ID must be valid, even if the first one covers the refund. Empty, repeated, ambiguous, unknown, later or out-of-group references and excess amounts block the whole refund, regardless of tolerance. Correct the flagged rows to see the group totals and enable export. Leave both ID bindings blank to keep automatic matching.
- **Specify the amount per receipt** when a refund must be split exactly. For a refund of 150, use `PAY-1:100, PAY-2:50` or `PAY-1=100; PAY-2=50`. Each item is checked as a literal ID before interpreting its last `:` or `=`. Use either amounts on every item or IDs only. If an ID could also be read as an instruction, verify the original payment rows in the audit before saving.
- Use positive amounts of up to 128 characters with digits and an optional decimal point. No signs, thousands separators or exponents. Trailing fractional zeros count toward the limit. JPY and KRW allow 0 decimal places, KWD and BHD allow 3, and other currencies allow 2 unless you override the precision. The rule never rounds a specified debit. The amounts must total the refund exactly and each must fit that payment’s remaining balance. An invalid item blocks the entire split.

Within one file, contract and currency, a payment of 90 against two installments of 60 covers the earlier installment and leaves 30 on the next. Ties follow source row order. The check leaves original amounts unchanged. Supply a ledger as of the date you are checking. The app cannot reconstruct historical receipts from today's totals.

Open **Installment breakdown** in full or paged row review. With a rule active you can also choose **Breakdown** beside a finding. Select the file, version, rule source, installment rule and file row, starting at 1. The service checks that row’s contract and currency. The full editor asks before sending a current rule and edits. Paged review uses its existing consent. This read-only calculation uses no model.

**Data version** selects the original (v0), a retained revision or the latest data. Switching versions leaves edits and saved results intact. Change **Rule source** to compare calculations on the same saved data.

- **Replay saved rule snapshot** uses saved cells, financial rules and the original review date, even if the local rule set is gone. A rule’s explicit **As of** takes priority. Expand **Full financial snapshot fingerprint** to inspect the saved digest and default date. The panel shows both the snapshot engine and the installed engine used for replay. **Not recorded** identifies older snapshots with no engine label. A missing or damaged snapshot cannot be replayed.
- **Recalculate with current rules** uses the active rule and its current cutoff. Choose this explicitly for v0 or older revisions without snapshots. Only the current data option can include draft edits. With an active rule, the panel opens in this mode.
- **Compare financial rules** sends the active financial definitions to compare with the selected saved snapshot. It excludes record values and draft edits. Review the before and after columns for engine, cutoff, grace period, calendar exceptions, rounding and currency precision. Rule numbers start at 1 within each financial subset. A changed binding is flagged without displaying the column names. Ambiguous matches appear as removed and added rules. Comparing does not change the audit selected for download.

- **Transactions and plans** shows gross receipts, refunds, net paid, the amount due and balances before and after the grace deadline. Expand **Calendar details** to see holidays and make-up workdays that affected counting. A dash means the amount or date could not be established. A future transaction is marked as excluded.
- To change a targeted refund in a full or paged result, open **Installment breakdown** for the current result with current rules. Under **Transactions and plans**, choose **Edit split** on the refund. For an invalid reference, select the refund row and use **Edit refund split for selected row**. Resolve errors on other transactions first.
- The editor lists eligible payments from the same file, contract and currency, 50 at a time. It adds back this refund and reserves amounts used by other refunds, including later ones through the review date. Masked IDs and IDs containing list separators are unavailable. Select up to 16 payments across pages and enter the amounts. Check each remaining balance and bring the difference to zero.
- **Search payment ID** matches part of the ID across all pages, ignoring case. Clear **Refundable balance only** to inspect exhausted payments. You cannot select those payments. Changing the filter keeps your selections, including amounts outside the visible list.
- **Auto-fill** replaces the entire proposed split using the matching payments in original row order. It uses only whole minor units at the configured currency precision. If the first 16 usable payments cannot cover the refund, your previous proposal stays intact. Adjust amounts before applying.
- **Apply split** verifies the draft on the server and writes a reference such as `PAY-1:100, PAY-2:50` in payment row order. Save the revision separately. Escape cancels the dialog. Historical versions and snapshot replays are read-only.
- If another writer saves first, compare revisions and choose the values to merge. Even changes in different cells can conflict financially. When the new balance cannot cover the split, the service rejects the entire save. The editor keeps your choices as a draft against the new version. Open the affected refund, check the recalculated balances, reallocate and save again.
- **Payment allocations** shows payment and plan rows and the amount applied. With **Earliest due first** and no ID bindings, engine `1.3.0` processes receipts and refunds in posting order, using file order for ties or when no date column is selected. Each refund reduces its own receipt first, then the newest funds available at that time. Any excess carries forward. The surviving receipts cover plans in due-date order. For example, after a payment of 120 is fully reversed, a replacement payment of 120 supplies the new allocation. The reversed receipt has no remaining allocation. Use these links to check the arithmetic. They cannot establish actual bank references.
- **Export audit JSON** and **Export audit CSV** download the complete group across both views. Reports include the version, draft flag, rule source, cutoff, effective rule SHA256 and `engine_version` used to calculate the report. Replay also includes the full snapshot digest, default review date and `snapshot_engine_version` (JSON `null` or a blank CSV cell for older snapshots). Targeted reports include the payment ID and refund reference. JSON `refund_splits` lists each actual deduction, original payment row and balance before and after. CSV shows the same amounts on the transaction for a single ID or on separate `refund_split` rows for a list. The effective decimal limit is `refund_precision`. Explicit splits show the requested amount in JSON `requested` and CSV `requested_amount` alongside the actual debit. Count a refund only once. Protect these identifiers along with the amounts. Reports omit contract IDs, file names and unrelated cells. Recognized credentials and local paths in IDs are masked. Row and rule indexes start at 0. CSV includes a summary, transactions and allocations. Potential formula prefixes, including negative amount strings, receive a leading apostrophe. Use JSON for exact decimal strings.
- An incomplete ledger can block export. The group limit is 100,000 rows. Intermediate data and the finished report each have a 64 MiB limit. If the saved version changes, refresh before exporting again.

Older rule sets keep their defaults. For a ledger open overnight, recheck it to update date-based findings. Existing confirmations stay attached to unchanged data. Review any new warnings even on confirmed rows.

**Export JSON** and **Import JSON** transfer rule definitions. Imported rules require explicit application. Do not include sensitive data in rule definitions. A browser can keep up to 20 named sets with 32 rules each. Imports are limited to 64 KiB. This example requires an invoice number and checks its format and the total.

```json
{
  "version": 1,
  "name": "Invoices",
  "rules": [
    {"type": "required", "column": "Invoice"},
    {"type": "regex", "column": "Invoice", "pattern": "^[A-Z]{2}[0-9]{4}$"},
    {"type": "range", "column": "Amount", "min": 0},
    {"type": "sum", "column": "Amount", "parts": ["Net", "Tax"], "tolerance": 0.01}
  ]
}
```

### Templates and reusable rules

Choose an Excel or Word template before starting a single file or a batch. Review the source and target labels before filling. The app distinguishes exact matches, normalized spelling, bilingual synonyms, sources that vary by row, ambiguous choices, and unmatched fields. Pick a source, skip a field, or restore automatic matching. Confirm with **Fill and download**. Professional mode also offers **Fill and preview**.

- **Excel** lists worksheets as soon as you select the template in either mode. The first visible worksheet is selected by default. You can explicitly choose a hidden or very hidden sheet. The same sheet opens in mapping preview. Changing it there affects only the fill and discards unsaved mappings. Start a new extraction if you need different field hints.
- Formula templates use each destination cell's number format. Matching currency amounts and percentages can be written as numbers. For example, `(12.50%)` becomes `-0.125` in a percent cell. If a separate currency column conflicts with the target currency format, filling stops. For mixed currencies, include a currency column, use plain numeric amounts and total each currency separately. Padded identifiers, unmatched inline currency symbols and amounts over 15 significant digits stay as text. Check these before relying on a total because Excel can skip text in a sum.
- When Excel totals move down, the app adjusts supported cross-sheet A1 references, fixed named ranges and print areas. A summary on another sheet can also grow with an entire detail range on a sheet without a footer. Use absolute addresses and include the sheet name for workbook-wide names. Use a range such as `Data!$B$2:$B$2` for a one-row detail area. A name pointing to a single cell can also be used as a scalar, so the app blocks unsafe expansion. Reserve blank rows above totals and keep array formulas outside the write area. Open the saved file in Excel to recalculate it.
- **Word** fills a detail table in source order or repeats a simple body form on a new page per usable batch record. Set up one sample detail row with the borders and styles to copy. Placeholders can span differently styled runs in a paragraph. Replacement text follows the first character's style and keeps line breaks and tabs. Long entries may expand a fixed-height row. Check the final page layout in Word.
- Use a single section. A single form can use plain placeholders in default, first-page and even-page headers and footers. Keep record fields in the body for repeated forms and detail tables. Standard page numbers are supported. Multiple sections, unsafe dynamic fields, ambiguous layouts or rows that cannot be copied safely block the fill. For rows containing objects or bookmarks, try reserving matching detail rows in the template.
- **Save local rule** stores your manual choices under a name for the same template type and target labels. A blank name selects the default rule. Use **Export rule** to transfer the selected rule as JSON. In the other browser, preview a compatible template, choose **Import rule**, then **Apply local rule** and review the result. The file includes field names and your rule name, so check them before sharing. It contains no record values or credentials.

### Recover a batch

Refreshing a tab can recover a completed single-file task or resume a batch once the service has assigned task IDs. After closing the browser, reopen the app, select **Batch history**, choose a batch, then select **Restore batch**. Restoration reads saved values and review decisions without starting a new extraction or download. History is shared by authenticated clients of the same service. Clearing a tab record leaves the server history intact.

On startup, a service using a local SQLite file checks queued and processing tasks left by processes that exited. It marks those tasks **Interrupted**. Older tasks without a process record have a 24-hour grace period. Automatic detection requires local file locking.

**Task center & usage** lists queued and processing work first, followed by recent tasks. While open, the list refreshes every five seconds when work is active. Selecting files pauses automatic refresh. It stops when the service is idle or the panel closes. Use **Refresh tasks and usage** to check for new work from another browser.

Search by filename, task ID or current batch ID and combine the search with status and failure filters. Follow a previous or next attempt ID to inspect a manual retry. Links are available for retries recorded since this feature was added while their batches remain in history.

Select retryable files from one batch on the current page. Choose **Restore and review** to reopen that batch. Check the selected files, choose **Retry matches only** and confirm the scope. Successful files and unselected failures keep their place. Restoration alone never resubmits a file. For a standalone file, use the original extraction screen to upload and retry. Replaced attempts are read-only. Check the latest results before uploading the same file again.

Retry uses retained originals, saved extraction instructions and current model settings. Reselect the original template when prompted, including the original sheet for Excel. If a source was deleted or a legacy batch has no retry metadata, start a new extraction for the named files and supply your instructions again. Older saved batches with verifiable task references are read-only.

The service keeps the newest 100 fully successful batch entries by default. Set `A23_BATCH_HISTORY_LIMIT` to a positive integer to change this limit. Batches with pending or unsuccessful tasks remain recoverable. **Remove from history** clears a non-running batch's recovery and retry information for everyone using the service after confirmation. Index cleanup keeps files, task results and saved exports. Use the separate storage preview to reclaim disk space.

## Application structure

| Path | Responsibility |
| --- | --- |
| `main.py` | Single HTTP entry point and compatibility layer for library functions |
| `backend/unified/application.py` | Product routes, web interface, health check, and document routing |
| `backend/embedded/` | Internal Excel, Word, and PDF parsers in `excel_backend.py`, `docx_backend.py`, and `pdf_backend.py` |
| `backend/extraction.py`, `backend/requirement_filters.py` | Common extraction, final conditions and result diagnostics |
| `backend/template_hints.py` | Template field hints for model requests |
| `backend/structured_input.py`, `backend/pdf_review.py` | Local CSV and JSON extraction, PDF coverage and source order |
| `backend/pdf_prose.py`, `backend/template_normalization.py` | Sentence-level evidence checks, targeted review of missing records and template-specific scalar values |
| `backend/pdf_text_flow.py`, `backend/extraction_cache.py` | Safe layout padding removal for the model and optional scoped result reuse |
| `backend/llm_controller.py` | Document chunking, rule-based extraction, concurrent model requests, and result merging |
| `backend/llm_gateway.py` | Shared model configuration and client creation |
| `backend/parser.py` | Text conversion for TXT, DOCX, and XLSX files |
| `backend/layout.py`, `backend/excel_layout.py` | Per-file reading notices, source worksheet selection and formula cache checks |
| `backend/excel_segments.py` | Bounded worksheet row offsets for XLSX source previews |
| `pdf-tools.html`, `backend/pdf_tools.py`, `backend/pdf_tool_common.py` | In-memory task queue, authenticated requests, progress, cancellation and downloads |
| `backend/pdf_pages.py`, `backend/pdf_marks.py` | Page editing, print layouts, overlays and images |
| `backend/pdf_office.py`, `backend/pdf_office_import.py` | Editable Office output, local OCR, built-in rendering and LibreOffice conversion |
| `backend/pdf_tables.py` | PDF table continuity, repeated and merged headers and exact source row matching |
| `backend/pdf_margins.py` | Repeated PDF margins and page counters |
| `backend/pdf_layout.py` | Two-column reading order, spanning headings, captions, rotation, unruled columns and dense bilingual tables |
| `backend/generic_regex_rule_library.py` | Local pattern matching rules |
| `backend/learning/` | Reference examples, evidence alignment, and few-shot learning |
| `backend/database.py`, `backend/database_maintenance.py` | SQLAlchemy data layer, SQLite health counters and guarded manual compaction |
| `backend/sqlite_recovery.py`, `backend/storage_errors.py` | Verified SQLite copies, offline restore and safe storage diagnostics |
| `backend/data_snapshot.py`, `backend/snapshot_archive.py` | Offline archives, restore checks, interrupted stage recovery and safe publication |
| `backend/result_revisions.py`, `backend/result_exports.py` | Versioned edits, original snapshots, review history and CSV and JSON downloads including installment audits |
| `backend/revision_history.py`, `backend/revision_diffs.py` | Retained versions, rollback, cell comparisons and change downloads |
| `backend/result_pages.py`, `backend/revision_merge.py` | Version-checked preview pages and three-way merge planning |
| `backend/result_quality.py`, `backend/quality_rules.py` | File-level quality checks, filtered review pages and business rules |
| `backend/finance.py` | Currency checks, installment schedules, payment allocations and review calculations |
| `backend/quality_index.py`, `backend/batch_duplicates.py` | Bounded SQLite review indexes and paged cross-file matches |
| `backend/duplicate_review.py` | Group comparisons, versioned member decisions and safe duplicate reports |
| `backend/duplicate_retention.py` | SQLite retention checks for superseded reviews and protected batch references |
| `backend/editor_html.py` | Passive document markup and table expansion limits |
| `backend/revision_windows.py` | SQLite updates and historical reads for sparse edits to large row tables |
| `backend/editor_settings.py` | Validated browser draft retention and capacity settings |
| `backend/model_endpoint.py`, `backend/model_limits.py` | Model transport, request concurrency, spacing and bounded retries |
| `backend/model_usage.py`, `backend/usage_reports.py` | Usage counters, budgets, warnings, trends, exports and retention |
| `backend/batch_history.py` | Ordered batch records, retention, recovery, and retry checks |
| `backend/file_storage.py`, `backend/storage_cleanup.py` | Uploads, task queue, timeouts, storage inventory, reference checks and cleanup audit |
| `backend/template_matching.py`, `backend/excel_template.py`, `backend/word_template.py` | Field mapping and safe template filling |

A valid access token or an established local session is required for `/pdf-tools` and its operations, `/upload`, `/llm/parse`, `/llm/parse/batch`, `/tasks`, `/usage/today`, `/usage/history`, `/usage/export`, `/task/{task_id}/result`, `/save`, `/batch/save`, and the export, template filling, editing, Learning center, and model configuration routes. Older code can still access `main.excel_*`, `main.docx_*`, and `main.pdf_*`.

## Regression tests and offline benchmarks

Run these commands from `demo/` in the source tree. The portable package omits the test suite and benchmark tools.

```bash
python -B -W default -m unittest discover -s tests -v
python -B -W default -m unittest tests.test_offline_acceptance tests.test_business_benchmark -v
python -B -W default -m tests.test_batch_soak -v
python -B -W default -m tests.test_business_scale -v
node tests/local_autoconfig_ui.cjs
node tests/extraction_cache_ui.cjs
node tests/extraction_cache_ui.cjs
python tools/benchmark_core.py
```

With Node.js installed, the suite also starts a temporary HTTP server on a random loopback port and runs the served page's scripts to check uploads, queueing, cancellation, result checks, cleanup records and database compaction. This test uses an isolated database and temporary files. It does not render a browser or call a live model. The suite also checks the Windows file list, pinned dependencies and runtime checksum list offline without creating a package. To exercise the full model workflow, install the dependencies in `requirements.txt` and configure a cloud API or a local model service.

The Python and Node suites run the same versioned financial cases in `tests/finance_cases.json`. The fixtures include interleaved contracts, consecutive partial refunds and JPY/KWD rounding boundaries. A nine-row ledger tracks a full reversal, replacement receipts and partial refunds across dates, then checks three edits and a rollback. A second ledger checks targeted refunds and 14 independent edits across contracts, currencies and posting dates. A third checks ordered splits, before and after balances and 15 independent edits. A fourth checks explicit amounts and 19 edits, including changes to earlier receipts that invalidate later refunds. The suites check the calculation engine version, exact monetary results and findings against reviewed SHA256 fingerprints. Changes to the calculation policy require a new engine version and a reviewed baseline. The Edge audit scenario also checks the displayed amounts, language switch and downloaded reports.

From the repository root, run `python -B -W default windows-pack/verify.py --offline` to check the source allowlist, matching README bytes, Windows dependency metadata, runtime pins and selected tests for authentication, safe exports, financial calculations, snapshots and parsers. This one-command check covers 6 stages and 35 named tests without building or inspecting release artifacts. See the offline test matrix in `demo/ARCHITECTURE.md` for coverage. Run the full suites separately.

To save a local acceptance report, choose a new JSON file in an existing directory. Keep each run in its own folder under `qa-a23/`, which Git ignores.

```powershell
python -B -W default windows-pack/verify.py --offline --report-json acceptance.json
```

The schema 3 report includes a SHA256 fingerprint of the checked inputs (`baseline_sha256`), overall status, individual outcomes, timings and fixed failure reasons. Compare fingerprints only when `baseline_complete` is true. Absolute paths, credentials and raw logs are excluded. Failed checks still produce a report when the target is writable and return a nonzero exit code. An existing file, linked destination or write error also blocks the command.

For a resource comparison, generate both files on unchanged sources. The report records the expected `workload` and `workload_sha256`. This declaration does not run the workload. The default is `--mixed-minutes 15`. Match `--mixed-minutes N` (1–60) to `--mixed --minutes N`, or `--mixed-rounds N` (3–100) to `--mixed --rounds N`. A short rehearsal uses three rounds in both commands. The source fingerprint covers the measured scripts as well as the product and selected gate inputs. The sampler rechecks it after measurement.

To compare a later run against a successful baseline, keep both files and run these commands from the repository root.

```powershell
python -B -W default windows-pack/verify.py --offline --report-json current.json
python -B -W default windows-pack/verify.py --compare-reports acceptance.json current.json
```

To reduce timing noise, supply 1–16 distinct passing baselines with the same input fingerprint, manifest and check set. Place the current report last. The comparison uses a separate median for the total and for each check.

```powershell
python -B -W default windows-pack/verify.py --compare-reports base1.json base2.json base3.json current.json
python -B -W default windows-pack/verify.py --compare-trends trend1.json trend2.json latest-trend.json
```

Use different files for baseline and current. With `--compare-trends` or paired `--verify-evidence`, all supplied files must use schema 3 and match on both fingerprints. Combining both comparison options applies that condition to every report and trend. Regenerate older trends before comparison. Use `--compare-reports` alone when reviewing source changes. The comparison only reads local reports. It lists source and dependency changes, added or missing checks, status changes and significant slowdowns. A changed file or a new passing check is informational. A missing check, unsuccessful run or slowdown of at least 50% **and** at least 500 ms overall or on the same check returns a nonzero exit code. Use comparable machines and workloads when interpreting timings. Older schema 1 reports support aggregate fingerprints and check comparisons only. They have no per-file manifest.

**Reproduce and check a local evidence set** from the repository root in PowerShell. The following block stops on failure. Allow an uninterrupted 15 minutes after warm-up for the optional endurance step. Keep the output directory outside the application data tree.

```powershell
$parent = New-Item -ItemType Directory -Force -Path qa-a23
$run = (New-Item -ItemType Directory -Path (Join-Path $parent.FullName ([guid]::NewGuid().ToString('N')))).FullName
$acceptance = Join-Path $run 'acceptance.json'
$trend = Join-Path $run 'trend.json'
python -B -W default windows-pack/verify.py --offline --report-json $acceptance
if ($LASTEXITCODE) { throw 'Offline checks failed' }
Push-Location demo
try {
    python -B -W default -m tests.test_batch_soak -v --mixed --minutes 15 --report-json $trend
    if ($LASTEXITCODE) { throw 'Mixed workload failed' }
} finally { Pop-Location }
python -B -W default windows-pack/verify.py --verify-evidence $acceptance $trend
if ($LASTEXITCODE) { throw 'Evidence check failed' }
```

Use `--verify-evidence acceptance.json` for the fast check alone. Use the matching verifier, `demo/requirements.txt`, Windows dependency lock and runtime manifest. Archive only the verified JSON files. Record the printed file SHA256 values independently in a trusted location and compare them on retrieval. A matching pair confirms declared inputs and limits. It cannot authenticate the author or prove the files came from the same run. Standalone verification accepts complete schema 2 and 3 acceptance reports. Exclude raw logs, databases, uploads, credentials and local configuration.

The `tests.test_offline_acceptance` and `tests.test_business_benchmark` command reruns the generated-document tests included in discovery. They start a real loopback server and replace the model transport with fixed responses. They cover mixed uploads and retry, budget enforcement, paged review, conflict resolution, rollback, duplicate decisions, downloads, cleanup and SQLite maintenance. The business benchmark follows six lines from a synthetic XLSX purchase order, DOCX contract and PDF invoice. It verifies the fields after a correction in CSV, JSON, Excel and both template formats.

A second batch contains ten installment and credit entries in CNY, USD and EUR. It checks a one-cent tax discrepancy, duplicate group membership, corrected downloads and separate per-currency formulas. The Word tests reopen generated documents to compare text, borders, styles and page fields.

The separate `tests.test_business_scale` command prints stage timings, sampled peak RSS and native Windows handle counts for a warmed-up 384-row run. Append `--large` for 1,200 rows. It uploads two generated workbooks, verifies duplicate decisions and checks both filled templates and four batch export formats over loopback HTTP. The desktop applications stay closed.

For the separate Excel tracing benchmark, run `python -B -W default -m tests.test_business_scale -v --trace-10k` from `demo/`. It checks 35,000 source links across two sheets after filtering 10,000 rows. Only this fixture raises the preview limits. The command reports native and JSON lookup times and sampled memory separately.

Run `python -B -W default -m tests.test_business_scale -v --trace-50k` separately for a generated 50,000-row workbook. It checks all 251 windows (200 rows each, including the header and a short final window), then 24 jumps across four concurrent readers. It reports cold and warm timings, sampled process memory and Windows handles where available. A bounded offset cache skips earlier cell parsing on eligible sheets. Segmented reads limit XML read-ahead to 1 KiB to reduce queued data when the preview stops early. ZIP data before the window still needs decompression. A clipped preview or ambiguous match may leave an automatic source link blank.

For cache eviction under load run `python -B -W default -m tests.test_business_scale -v --trace-lru` separately. It generates ten local workbooks with four sheets of 50,000 rows each and checks five rounds of concurrent reads. The test verifies the 32-sheet cache limit, one rebuild for concurrent requests for the same evicted sheet, row coordinates, values, memory and handles.

For complex sheets use `python -B -W default -m tests.test_business_scale -v --trace-complex` from `demo/`. Twelve rounds alternate across 40 sheets in ten workbooks, with up to 40 readers. The checks cover merged anchors, cached formulas, formatted values, RSS and Windows handles. No spreadsheet application or recalculation is needed.

For a retained-history test, run `python -B -W default -m tests.test_business_scale -v --trace-history` in `demo/`. It uses a temporary SQLite WAL database with 3,000 batches, 6,000 tasks, 6,000 revisions and 36 physical files. It checks final pages, version lookup, cleanup, compaction, sampled RSS, lock errors and database integrity. Ordinary discovery uses 24 batches.

For physical cleanup run `python -B -W default -m tests.test_business_scale -v --trace-disk` in `demo/`. This creates 3,000 expired candidates and six protected files in an isolated directory. It checks a Windows file lock, a simulated interruption, a new reference and a second cleanup after preview. Ordinary discovery uses 24 candidates. The normal suite also terminates isolated cleanup subprocesses after a real file deletion, both before the first count update and partway through a later segment. It also races three processes, reconciles two consecutive forced exits and checks that a failed audit update rolls back recovery. A combined failure test holds a Windows file open across two terminations, limits the test SQLite database to trigger a full-disk error and injects a failed audit commit. It checks lock release, pending evidence, protected files and final counts.

The third command prints samples for one warm-up and three measured rounds, with two concurrent batches per round. Append `--long` for twelve measured rounds or `--rounds 50` for a longer run (3–100). Each round checks downloads, cleanup, SQLite locks, pooled connections, Python allocations, open files and empty temporary directories. It creates reclaimable test pages in a disposable database, checks file sizes before and after compaction and verifies the write-ahead log is empty. Retained records take space. Windows reports the process working set (RSS) and native handle count. Linux reads RSS from `/proc` when available. Unsupported counters show as unavailable. Samples taken between rounds can miss short peaks and slow leaks.

For a longer mixed workload run this command from `demo/`. Its corresponding offline report needs `--mixed-minutes 5`. Omit `--report-json` for console output only. For two independent samples, generate `acceptance.json` with `--offline --mixed-minutes 5 --report-json acceptance.json` from the repository root. Run the sampler twice on unchanged inputs, writing `../trend1.json` and `../trend2.json` from `demo/`. At the root use `windows-pack/verify.py` with `--verify-evidence acceptance.json trend1.json` and again with `trend2.json`, then `--compare-trends trend1.json trend2.json`.

```powershell
python -B -W default -m tests.test_batch_soak -v --mixed --minutes 5 --report-json trend.json
```

Choose 1–60 minutes or use `--mixed --rounds 12` for a fixed count. The timer excludes warm-up and stops after a complete round, with at least three measured rounds. Generated Excel, Word and PDF inputs pass through a local service with simulated model responses. The run combines financial review, revisions, rollback, concurrent Excel reads, downloads, cleanup and database compaction. Allow space for retained uploads and history in the temporary test directory.

The summary shows baseline, peak and final RSS and Windows handles, the drop from peak, second-half RSS slope in MiB/min, SQLite sizes before and after compaction, WAL and temporary file counts. Unavailable measurements appear as `null`. Choose a new local JSON filename in an existing directory. Compare these files with `--compare-trends` alone or alongside `--compare-reports`. Each option takes its own list of files, with the newest last. Resource comparisons show medians and deltas. A residual WAL or temporary entry, excess sheet cache, or RSS or handle limit violation blocks the check. Slope and retained database growth are informational. Compare runs with similar duration and load.

Trend schema 3 retains schema 2 RSS measurements for the early, middle and late thirds of measured time. Each section uses round-end samples after garbage collection. The late section needs at least 12 valid samples spanning at least 180 seconds and 80% of that third. `rss_plateau` is `true` when the absolute slope is at most 0.25 MiB/min and the range is at most 4 MiB. It is `false` outside those limits and `null` for insufficient coverage. This observation does not change the existing resource checks. Prior unbound trends are for manual reference only.

For diagnostics, run `python -B -W default -m tests.test_batch_soak -v --mixed --minutes 5 --profile` separately. It starts `tracemalloc` before warm-up and prints per-round Python allocations, tracked object counts, cache sizes and SQLite allocator usage where available. Tracing changes RSS and throughput, so this mode cannot write timing reports.

Discovery includes golden tests with explicit expected values for nested Word tables with merges and revisions, Excel sheets with hidden tabs, grouped headers and missing formula caches, and PDF tables spanning pages. They check missing, repeated and reordered PDF headers, ambiguous grids, source locations, repeated margins, identical body text, page counters and page-specific warnings for scans, blank pages, split rows and borderless layouts.

On Windows, run `python -B -W default tests/browser_smoke.py` from `demo/` separately. It uses an installed Edge or Chrome, disposable profiles and a loopback server. To rerun individual scenarios, append one or more names from the list below. The tests use DOM file inputs and skip the native picker. They need no browser automation package or live model.

- `export`, `draft`, `conflict` and `batch` check language switching, sheet selection, paged editing, recovery and discard, merge choices and queued cancellation with selective retries. The downloaded XLSX must preserve all 305 row IDs and store the formula-like edit as text.
- `quality` filters exceptions, corrects and confirms a record on page 24, then checks the saved review after reload.
- `duplicates` compares two fields across files, saves keep and ignore decisions, reloads and reads both reports from disk. Checks cover CSV formula protection and the exact public fields in JSON.
- `finance` applies financial rules to two workbooks, checks bilingual findings for currency conflicts, installment balances, tax rounding and refunds, then verifies that only the intended same-currency payment matches across files.
- `finance-pages` checks an unsaved payment in the breakdown, restores a draft, resolves a concurrent revision and checks that the remaining future installment reconciles after saving and reloading.
- `finance-targeted` checks explicit same-day receipt links, bilingual findings, cross-currency draft rejection, blocked exports and both downloaded reports including CSV quoting and formula protection.
- `finance-split` checks the ordered debits and running balances in both languages, the JSON and CSV downloads, and rejection of invalid lists.
- `finance-exact` checks requested amounts, precision, bilingual findings, blocked invalid refunds and both downloaded reports.
- `finance-editor` checks keyboard focus, IME, language switching, live balances, errors at zero difference, draft application, revision saving and recalculation. It covers search, filtering, auto-fill and manual adjustments.
- `finance-conflict` uses a second same-origin HTTP writer to reduce a payment during editing. It checks version rejection, rejection of the overdrawn merge, recalculated balances, a repaired split and the prior version.
- `finance-reversal` checks the replacement payment after a full reversal, two later refunds, a top-up, moving a receipt past the cutoff and rolling back. It compares the displayed amounts and exact payment-to-plan links for the saved and replayed versions.
- `finance-audit` checks the bilingual ledger, calendars, refunds, allocations and currency isolation. It simulates an earlier engine identifier on the first save and changes financial settings on the second. The browser compares rules on v1, checks replay and recalculation, verifies the v0 missing-snapshot notice and reads back JSON and CSV including engine labels and fingerprints. The current v2 stays unchanged.
- `template` selects the target sheet, corrects a mapping, saves and reapplies a named rule, then verifies the downloaded workbook's values and cross-sheet formula.
- `usability` checks uploads and result controls at 1024 × 768 and 390 × 844 CSS pixels, including long filenames and horizontal scrolling inside the table. It uses real browser key events to navigate, edit and cancel changes, then verifies the saved values in the test database. It requires an installed browser that supports the Chromium debugging pipe. No debugging port is opened.
- `keyboard` uses the same private pipe to check focus, forward and reverse navigation, multiline edits and cancellation in the full editor. It checks the review filter and reads saved values back from SQLite.
- `ime` drives Chromium's text composition and keyboard events in the editors, task search and model settings. It checks committed Chinese text, focus return, Tab order and accessibility attributes. The test does not interact with the operating system's candidate window or a screen reader.
- `dpi` emulates 125%, 150%, 175% and 200% scaling in a 1366 × 768 content area. It repeats the two largest scales with forced colors active. Checks cover long model names, scrolling, button hit targets, visible focus, dialog boundaries and focus return. The `usability` scenario also checks paged editing at 200% with forced colors. Windows display settings stay unchanged.

See `ARCHITECTURE.md` and `OPTIMIZATION_NOTES.md` beside `main.py` for implementation details, performance measurements, and compatibility information.
