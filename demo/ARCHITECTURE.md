# A23 架构说明

## 1. 分层

产品唯一的 HTTP 入口是 `uvicorn main:app`。项目根目录的 `main.py` 转发 `backend.unified.application` 定义的 FastAPI 应用。`GET /` 和 `GET /index.html` 提供项目根目录的 `demo.html`。`GET /health` 允许匿名访问，返回统一入口的运行状态和学习中心是否成功加载。

统一路由通过 `main_excel`、`main_docx`、`main_pdf` 调用 `backend/embedded/` 下对应的解析函数。`excel_app`、`docx_app`、`pdf_app` 仅供内部兼容和回归使用，不作为独立发布面。这三个应用没有产品首页，也没有挂载到统一入口。根目录门面继续提供 `excel_*`、`docx_*`、`pdf_*` 库函数，例如 `from main import excel_parse_llm_json`。

## 2. LLM 层

`backend/llm_gateway.py` 统一处理供应商名称、默认模型与地址、环境配置、本地配置、请求级模型引用和客户端创建。统一入口、表格编辑和文档解析都使用该网关。模型配置接口通过 `backend/local_config.py` 读写本地 `A23_llm_config.local.json`，本地设置优先于环境初始值。根目录的 `llm_gateway.py` 只转发兼容符号。统一入口启动时必须能导入网关，学习中心仍可选。

`backend/llm_controller.py` 保留原有分块、规则预抽取、线程并发请求、本地 JSON 合并。原先“只提交一个任务却创建进程池”的分块预处理改为默认直接执行；如确实需要旧进程池路径，可以设置 `PARA_USE_PROCESS_POOL=1`。

## 3. 本地规则层

`GenericRegexRuleLibrary` 的默认正则模板在进程内只编译一次，每个实例仍持有独立的规则列表，因此 `add_rule()` 的实例级行为不变。`extract_candidates()` 复用同一次扫描结果构造分类汇总，避免对同一文本重复执行全规则集。

锚点近邻抽取的默认行为没有改动，仍按每个锚点窗口单独执行规则匹配，以保留旧版本在窗口边界上的候选语义。

## 4. 学习中心

学习中心增加了三类缓存：settings 文件缓存、样本 JSON 的 mtime/size 感知缓存、样本检索 token 特征缓存。外部直接修改样本文件时，缓存会依据文件版本自动失效。

证据对齐 `build_provenance()` 不改变打分公式，而是把证据块的规范化文本、宽松文本、lowercase 和数字候选预计算一次；同一行的规范化字段值也只计算一次。这样消除了“每个字段 × 每个证据块”里的大量重复正则和字符串归一操作。

## 5. IO 与数据层

XLSX 文本化由 `pd.read_excel(..., sheet_name=None)` 改成 `pd.ExcelFile` 后逐工作表解析，降低多 Sheet 工作簿的峰值内存占用，输出文本格式保持一致。

SQLite 默认路径锚定项目根目录，避免从不同工作目录启动时误创建多个 `A23_data.db`。仍可通过 `A23_DATABASE_URL` 覆盖。

`backend/file_storage.py` 统一校验上传、历史清理和下载路径。导出与历史文件共用 `HISTORY_FILE_DIR`，默认是项目根目录的 `test_files/`。三个格式的任务取消共用 `backend.database.cancel_parse_task`，由 `write_with_retry` 提交。每次尝试都在数据库中检查当前状态，已经解析、完成或取消的记录保留原结果。

## 6. 兼容边界

统一入口继续提供上传、提取、导出、模板填充、学习中心、来源定位、编辑和模型配置接口。Excel、Word 和 PDF 各自保留原有解析流水线。
