# 文档智能提取

文档智能提取是在本机运行的智能文档结构化解析工具，支持 Excel、Word、PDF 的结构化抽取和批量解析。你可以查看、编辑和保存结果，导出为 Excel 或 Word，也可以定位数据来源、自动填充模板或使用学习中心。

> 本仓库是本机独立运行的产品程序与源码。如果你希望直接在 Codex 中使用（无需先安装本程序），请前往独立技能仓库 [WilliamSharks/Doc-extract-skill](https://github.com/WilliamSharks/Doc-extract-skill)。

## Windows 安装与启动

Windows 安装包在 [Release v1.0.0](https://github.com/WilliamSharks/Doc_extract/releases/tag/v1.0.0) 中提供，不在代码仓库中分发。当前 Release 已附安装程序；便携版 zip 尚未作为附件上传。

1. 从 Release `v1.0.0` 下载 `文档智能提取-安装程序.exe` 并双击运行。首次打开安装程序时，Windows SmartScreen 可能提示未知应用，选择「仍要运行」即可。
2. 默认安装目录是 `%LOCALAPPDATA%\Programs\文档智能提取`，不需要管理员权限。若要更改位置，请选择自己可写的目录，避开 `Program Files`。安装完成后，桌面和开始菜单各只新增一个「文档智能提取」图标。
3. 点击桌面或开始菜单的「文档智能提取」图标。服务就绪后，浏览器会自动打开 `http://127.0.0.1:8000/`。请通过这个地址访问，不要用 `file://` 打开 `demo.html`。
4. 首次启动会进入模型配置页，测试并保存模型配置后即可使用；已有可用配置时，启动后直接进入主界面。

使用期间请保持控制台窗口打开，关闭窗口即停止服务。如果提示 8000 端口被占用，请先结束占用程序，再点击图标重新启动。请勿更改端口。

## Windows 便携版

1. 将 `文档智能提取.zip` 完整解压到桌面、文档或 D 盘上自己可写的目录，保留 `runtime` 与启动器的相对位置。
2. 双击解压目录中的 `文档智能提取.exe`，浏览器会打开同一本机地址 `http://127.0.0.1:8000/`。

配置和数据直接保存在解压目录中。重复双击会打开正在运行的服务。

## 令牌、配置与业务数据

访问令牌 `.a23_token`、模型配置 `A23_llm_config.local.json` 和业务库 `A23_data.db` 都保存在程序所在目录，与 `文档智能提取.exe` 同级。程序不会把这些数据写到其他 AppData 位置，也不会写入 `.env`。

升级时会保留这些文件，卸载默认保留这些用户数据。如需修改模型设置，可在主界面点击「重新配置大模型」重新打开配置页。

---

## Linux 与开发环境启动

1. 安装依赖并启动本机服务：

```bash
pip install -r requirements.txt
uvicorn main:app --host 127.0.0.1 --port 8000
```

2. 在本机浏览器打开 `http://127.0.0.1:8000/` 或 `http://localhost:8000/`。首页会自动建立 HttpOnly Cookie 会话。
3. 模型配置可用时直接进入主界面，首次使用时在配置页测试并保存模型。主界面的「重新配置大模型」可以重新打开配置页。

### 令牌与访问控制

局域网浏览器需要手工输入服务访问令牌，手填令牌仅用于当前页面。令牌来自启动环境变量 `A23_API_TOKEN`，未设置时由服务在项目根目录生成并复用 `.a23_token`。

API 客户端可使用 `Authorization` 请求头的 Bearer 方式，或通过 `X-A23-Token` 请求头传递令牌。接口文档默认关闭。

### 模型配置、网络白名单与存储选项

模型配置页将设置保存到项目根目录的 `A23_llm_config.local.json`。删除该文件中的配置后，服务使用进程环境变量中的初始配置。

云端模型地址按主机名精确匹配，默认允许 `api.deepseek.com`、`api.moonshot.cn`、`api.moonshot.ai` 和 `api.openai.com`。本地服务可使用 `127.0.0.1`、`localhost` 或 `[::1]`。模型请求使用 HTTP 或 HTTPS，关闭重定向。

可用 `A23_LLM_ALLOWED_HOSTS` 追加云端主机名，用 `A23_CORS_ORIGINS` 追加前端来源，多个值以逗号分隔。两个默认前端来源是本机 `127.0.0.1` 和 `localhost` 的 HTTP 8000 端口。

上传、导出和历史文件默认位于项目根目录的 `test_files/`。`HISTORY_FILE_DIR` 支持绝对路径，或相对于项目根目录的子目录。单文件默认上限为 20 MiB，批量默认最多 20 份源文件，可分别通过 `A23_MAX_UPLOAD_BYTES` 和 `A23_MAX_BATCH_FILES` 调整。

数据库默认写入项目根目录 `A23_data.db`。如需覆盖，可设置：

```bash
A23_DATABASE_URL=sqlite:///./your_data.db
```

模型配置仍兼容 DeepSeek / Kimi 旧调用方式，同时支持 Ollama、LM Studio、vLLM、Xinference 和其他 OpenAI-compatible 服务。统一实现位于 `backend/llm_gateway.py`；根目录 `llm_gateway.py` 仅作为旧导入路径兼容层。

## 当前架构

```text
main.py                         # 唯一 HTTP 入口，转发统一应用和历史库函数
backend/
  unified/application.py        # 产品路由、项目根前端、健康检查及文档分流
  embedded/                     # 三套内部解析模块，仅用于库调用和兼容测试
    excel_backend.py            # Excel 专用后端
    docx_backend.py             # Word 专用后端
    pdf_backend.py              # PDF 专用后端
  llm_controller.py             # 文档分块、规则预抽取、LLM 并发、结果合并
  llm_gateway.py                # 唯一的大模型配置/客户端网关
  parser.py                     # TXT / DOCX / XLSX 文本化
  generic_regex_rule_library.py # 通用本地规则库
  learning/                     # 标准样本、证据对齐、Few-shot 学习
  database.py                   # SQLAlchemy 数据层
```

`/upload`、`/llm/parse`、`/llm/parse/batch`、`/task/{task_id}/result`、`/save`、`/batch/save`、导出、自动填表、编辑、学习中心和 LLM 配置等路由接受有效访问令牌或已建立的本机会话。`main.excel_* / main.docx_* / main.pdf_*` 的旧属性访问也保留了兼容代理。

## 回归测试与离线基准

```bash
python -m unittest discover -s tests -v
python tools/benchmark_core.py
```

测试不调用真实大模型。完整 LLM 链路需要按 `requirements.txt` 安装依赖并配置对应 API 或本地模型服务。

更详细的拆分原则、算法优化和兼容说明见 `ARCHITECTURE.md` 与 `OPTIMIZATION_NOTES.md`。
