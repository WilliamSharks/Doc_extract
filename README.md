# 文档智能提取

文档智能提取 (Intelligent Document Extraction) is a structured document-parsing tool that runs on your own machine. It supports structured extraction and batch parsing for Excel, Word, and PDF. You can review, edit, and save the results, export them as Excel or Word, trace data back to its source, fill a template automatically, or use the learning center.

> This repository is the standalone local product and its source code. To use it directly in Codex, without installing this program first, go to the separate skill repository [WilliamSharks/Doc-extract-skill](https://github.com/WilliamSharks/Doc-extract-skill).

## Windows installation and startup

The Windows packages are provided in [Release v1.0.0](https://github.com/WilliamSharks/Doc_extract/releases/tag/v1.0.0) and are not distributed in this source repository. The installer is already attached to the current Release. The portable zip has not been uploaded as an attachment yet.

1. Download `文档智能提取-安装程序.exe` (the installer) from Release `v1.0.0` and double-click it. The first time you open the installer, Windows SmartScreen may say the app is unrecognized. Choose "Run anyway" (仍要运行).
2. The default install directory is `%LOCALAPPDATA%\Programs\文档智能提取`. Administrator permission is not required. To install somewhere else, choose a directory you can write to, and avoid `Program Files`. After installation, the desktop and the Start menu each gain exactly one 「文档智能提取」 icon.
3. Click the 「文档智能提取」 icon on the desktop or in the Start menu. When the service is ready, the browser opens `http://127.0.0.1:8000/` automatically. Use that address. Do not open `demo.html` with `file://`.
4. The first launch opens the model configuration page. Test and save a model configuration, and you can start using the app. If a working configuration is already in place, startup goes straight to the main screen.

Leave the console window open while you use the app. Closing the window stops the service. If you see a message that port 8000 is in use, quit the program that is using the port, then click the icon to start again. Do not change the port.

## Windows portable edition

1. Extract `文档智能提取.zip` (the portable zip) completely into a directory you can write to, such as the desktop, Documents, or a folder on drive D:. Keep `runtime` and the launcher in their relative positions.
2. Double-click `文档智能提取.exe` in the extracted directory. The browser opens the same local address, `http://127.0.0.1:8000/`.

Configuration and data are stored in the extracted directory. Double-clicking again opens the service that is already running.

## Tokens, configuration, and business data

The access token `.a23_token`, the model configuration `A23_llm_config.local.json`, and the business database `A23_data.db` are all stored in the program directory, next to `文档智能提取.exe`. The program does not write this data to any other AppData location, and it does not write it into `.env`.

Upgrades keep these files. Uninstall leaves this user data in place by default. To change the model settings, click 「重新配置大模型」 (reconfigure the model) on the main screen to open the configuration page again.

---

## Linux and development startup

1. Install the dependencies and start the local service:

```bash
pip install -r requirements.txt
uvicorn main:app --host 127.0.0.1 --port 8000
```

2. Open `http://127.0.0.1:8000/` or `http://localhost:8000/` in a browser on this machine. The home page creates an HttpOnly cookie session automatically.
3. If a model configuration is available, you go straight to the main screen. On first use, test and save a model on the configuration page. 「重新配置大模型」 (reconfigure the model) on the main screen opens that page again.

### Tokens and access control

A browser on the local network must enter the service access token by hand. A token typed into the page applies only to that page. The token comes from the startup environment variable `A23_API_TOKEN`. When that variable is not set, the service creates `.a23_token` in the project root and reuses it.

An API client can send the token as a Bearer token in the `Authorization` header, or in the `X-A23-Token` header. API documentation is off by default.

### Model configuration, network allowlist, and storage

The model configuration page saves settings to `A23_llm_config.local.json` in the project root. After the configuration in that file is removed, the service uses the initial configuration from the process environment.

Cloud model addresses are matched by exact hostname. The hosts allowed by default are `api.deepseek.com`, `api.moonshot.cn`, `api.moonshot.ai`, and `api.openai.com`. A local service may use `127.0.0.1`, `localhost`, or `[::1]`. Model requests use HTTP or HTTPS, and redirects are disabled.

`A23_LLM_ALLOWED_HOSTS` adds further cloud hostnames, and `A23_CORS_ORIGINS` adds further frontend origins. Separate multiple values with commas. The two default frontend origins are HTTP port 8000 on local `127.0.0.1` and `localhost`.

Uploads, exports, and history files are kept in `test_files/` under the project root by default. `HISTORY_FILE_DIR` accepts an absolute path, or a subdirectory relative to the project root. The default limit is 20 MiB per file, and a batch allows at most 20 source files. Change those limits with `A23_MAX_UPLOAD_BYTES` and `A23_MAX_BATCH_FILES`.

The database is written to `A23_data.db` in the project root by default. To override that location, set:

```bash
A23_DATABASE_URL=sqlite:///./your_data.db
```

Model configuration still accepts the older DeepSeek / Kimi calling style, and it also supports Ollama, LM Studio, vLLM, Xinference, and other OpenAI-compatible services. The shared implementation is `backend/llm_gateway.py`. The root `llm_gateway.py` is only a compatibility layer for the old import path.

## Current architecture

```text
main.py                         # sole HTTP entry; forwards the unified app and legacy library functions
backend/
  unified/application.py        # product routes, project-root frontend, health check, and document routing
  embedded/                     # three internal parser modules, only for library calls and compatibility tests
    excel_backend.py            # Excel-specific backend
    docx_backend.py             # Word-specific backend
    pdf_backend.py              # PDF-specific backend
  llm_controller.py             # document chunking, rule pre-extraction, LLM concurrency, and result merging
  llm_gateway.py                # the only gateway for model configuration and clients
  parser.py                     # TXT / DOCX / XLSX to text
  generic_regex_rule_library.py # general local rule library
  learning/                     # standard samples, evidence alignment, and few-shot learning
  database.py                   # SQLAlchemy data layer
```

Routes such as `/upload`, `/llm/parse`, `/llm/parse/batch`, `/task/{task_id}/result`, `/save`, `/batch/save`, export, automatic form fill, editing, the learning center, and LLM configuration accept a valid access token or an established local session. Compatibility proxies are still kept for the older attribute access `main.excel_* / main.docx_* / main.pdf_*`.

## Regression tests and offline benchmark

```bash
python -m unittest discover -s tests -v
python tools/benchmark_core.py
```

The tests do not call a real language model. The full LLM path needs the dependencies in `requirements.txt` and a configured API or local model service.

For the module split, the algorithm notes, and the compatibility details, see `ARCHITECTURE.md` and `OPTIMIZATION_NOTES.md`.
