# Smart Document Extraction

Smart Document Extraction runs locally and extracts structured data from Excel, Word, and PDF files. Process a single document or a batch, trace values back to their source, and review, edit, or save the results. You can also export to Excel or Word, fill in templates, and manage examples in the Learning center.

## Install and start on Windows

1. Double-click `Smart Document Extraction Setup.exe`. The first time you open the installer, Windows SmartScreen may flag it as an unrecognized app. If you trust the source, select **More info** and then **Run anyway**.
2. The default folder is `%LOCALAPPDATA%\Programs\Smart Document Extraction`. No administrator rights are required. To install elsewhere, choose a folder you can write to and avoid `Program Files`. Setup adds one **Smart Document Extraction** shortcut to the desktop and one to the Start menu.
3. Click the desktop or Start menu shortcut. When the service is ready, your browser automatically opens `http://127.0.0.1:8000/`. Use this address. Do not open `demo.html` with `file://`.

Keep the console window open while you work. Closing it stops the service. If port 8000 is in use, close the program using it and click the shortcut again. Do not change the port.

## First run and local data

On first launch, the model setup page opens. Test and save your model settings. If you already have a working configuration, the app opens the main screen directly.

The interface defaults to English. Use the **Language** menu on the model setup page or in the main toolbar to switch between English and Chinese. Your browser remembers the selection for this site when local storage is available.

The app stores the access token (`.a23_token`), model settings (`A23_llm_config.local.json`), and database (`A23_data.db`) in the program folder next to `Smart Document Extraction.exe`. It does not store them elsewhere in AppData or write them to `.env`. Upgrading in the same folder preserves these files. Uninstalling also leaves your data in that folder by default.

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

### Access and model settings

Browsers connecting over a local network require a service access token. A token entered manually applies only to the current page. The service reads `A23_API_TOKEN` at startup. If it is unset, the service generates and reuses `.a23_token` in the application root (the directory containing `main.py`). API clients can use the `Bearer` scheme in the `Authorization` header or send the token in `X-A23-Token`. Interactive API documentation is disabled by default.

The model setup page saves settings to `A23_llm_config.local.json` in the application root. Clearing the saved configuration restores the initial settings from the process environment.

- Cloud model hosts must match exactly. The defaults are `api.deepseek.com`, `api.moonshot.cn`, `api.moonshot.ai`, and `api.openai.com`. Use `A23_LLM_ALLOWED_HOSTS` to add hosts.
- Local services can use `127.0.0.1`, `localhost`, or `[::1]`. Model requests use HTTP or HTTPS with redirects disabled.
- The default browser origins are `http://127.0.0.1:8000` and `http://localhost:8000`. Use `A23_CORS_ORIGINS` to add origins. Separate multiple values in either setting with commas.

Existing DeepSeek and Kimi configurations remain supported. You can also use Ollama, LM Studio, vLLM, Xinference, and other OpenAI-compatible services. `backend/llm_gateway.py` implements the shared gateway. The top-level `llm_gateway.py` preserves older import paths.

### Files and database

Uploads, exports, and file history default to `test_files/` in the application root. `HISTORY_FILE_DIR` accepts an absolute path or a subdirectory relative to that root. The default limits are 20 MiB per file and 20 source files per batch. Use `A23_MAX_UPLOAD_BYTES` and `A23_MAX_BATCH_FILES` to adjust the respective limits.

The default SQLite database is `A23_data.db` in the application root. To use a different database, set `A23_DATABASE_URL` before starting the service.

```bash
export A23_DATABASE_URL=sqlite:///./your_data.db
```

## Extract, review, and export

- Select one or more `.xlsx`, `.docx`, `.pdf`, `.txt`, `.md`, `.csv`, `.json`, `.html`, or `.htm` files. Empty or unsupported selections are reported before submission. The service validates a batch before queuing any files. Damaged documents and PDFs without readable text require a new copy or a text layer.
- During extraction, filter by file name or status to find failed items. When processing finishes, retry them or explicitly export the successful subset. Source lookup pages large result tables. Searching can locate a row on a different page. Exports use the full selected results.
- Check partial export notices for skipped files and their reasons. Template fills also report omitted records, missing fields, and protected values. If an export fails, correct the mapping or template and retry the export from the completed results.

### Templates and reusable rules

Choose an Excel or Word template before starting a single file or a batch. Review the source and target labels before filling. The app distinguishes exact matches, normalized spelling, bilingual synonyms, sources that vary by row, ambiguous choices, and unmatched fields. Pick a source, skip a field, or restore automatic matching. Confirm with **Fill and download**. Professional mode also offers **Fill and preview**.

- **Excel** uses the first worksheet by default. Select another worksheet in the mapping panel to refresh the preview before filling. Switching worksheets discards unsaved mappings. Extraction hints still use the first sheet, so include any additional fields in your instructions. Supported cross-sheet references are adjusted when totals move. If a formula cannot be safely adjusted, reserve blank detail rows in the template.
- **Word** can fill a detail table in source order or repeat a simple form on a new page for each usable record in a batch. Use a single-section form with body placeholders for repeated pages. Complex layouts with embedded objects, variable headers or footers, or competing tables may need a simpler template.
- **Save local rule** stores your manual choices under a name for the same template type and target labels. A blank name selects the default rule. Use **Export rule** to transfer the selected rule as JSON. In the other browser, preview a compatible template, choose **Import rule**, then **Apply local rule** and review the result. The file includes field names and your rule name, so check them before sharing. It contains no record values or credentials.

### Recover a batch

Refreshing a tab can resume tracking once the service has assigned task IDs. After closing the browser, reopen the app, select **Batch history**, choose a batch, then select **Restore batch**. Restoration reads existing task results without starting a new extraction or download. History is shared by authenticated clients of the same service. Clearing a tab record leaves the server history intact.

The service keeps a batch index in its database. It retains extraction instructions for retry while failures remain. Retry uses retained originals, the saved instructions, and the current model settings. Reselect the original template when prompted. If a source was deleted or a legacy batch has no retry metadata, start a new extraction for the named files and supply your instructions again. Older saved batches can be listed when their task references are available. A service restart does not restart interrupted background work.

## Application structure

| Path | Responsibility |
| --- | --- |
| `main.py` | Single HTTP entry point and compatibility layer for library functions |
| `backend/unified/application.py` | Product routes, web interface, health check, and document routing |
| `backend/embedded/` | Internal Excel, Word, and PDF parsers in `excel_backend.py`, `docx_backend.py`, and `pdf_backend.py` |
| `backend/llm_controller.py` | Document chunking, rule-based extraction, concurrent model requests, and result merging |
| `backend/llm_gateway.py` | Shared model configuration and client creation |
| `backend/parser.py` | Text conversion for TXT, DOCX, and XLSX files |
| `backend/generic_regex_rule_library.py` | Local pattern matching rules |
| `backend/learning/` | Reference examples, evidence alignment, and few-shot learning |
| `backend/database.py` | SQLAlchemy data layer |
| `backend/batch_history.py` | Ordered batch records, recovery, and retry checks |
| `backend/template_matching.py`, `backend/excel_template.py`, `backend/word_template.py` | Field mapping and safe template filling |

A valid access token or an established local session is required for `/upload`, `/llm/parse`, `/llm/parse/batch`, `/task/{task_id}/result`, `/save`, `/batch/save`, and the export, template filling, editing, Learning center, and model configuration routes. Older code can still access `main.excel_*`, `main.docx_*`, and `main.pdf_*`.

## Regression tests and offline benchmarks

Run these commands from `demo/` in the source tree. The portable package omits the test suite and benchmark tools.

```bash
python -B -W default -m unittest discover -s tests -v
node tests/local_autoconfig_ui.cjs
python tools/benchmark_core.py
```

The tests do not call a live model. To exercise the full model workflow, install the dependencies in `requirements.txt` and configure a cloud API or a local model service.

See `ARCHITECTURE.md` and `OPTIMIZATION_NOTES.md` beside `main.py` for implementation details, performance measurements, and compatibility information.
