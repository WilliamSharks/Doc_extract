# 优化记录

以下数据来自本次离线合成基准，同一运行环境下分别执行原项目与优化版本；它们用于观察热点变化，不代表线上真实 LLM 总耗时。

| 场景 | 原版本 | 优化后 | 约提升 |
|---|---:|---:|---:|
| 正则候选提取 20 次（80 行文本） | 1.80 s | 0.85 s | 2.1× |
| 学习证据对齐（120 证据块、25 行×4 字段） | 0.600 s | 0.098 s | 6.1× |
| 学习样本匹配（120 样本，重复 60 次） | 0.272 s | 0.186 s | 1.5× |

主要变化：

- 根目录 `main.py` 从约 1.15 万行降至 32 行；统一路由实现迁入 `backend/unified/application.py`，Excel/Word/PDF 后端分离到 `backend/embedded/`。
- 默认规则正则只编译一次，`extract_candidates()` 由两次全文扫描降为一次。
- 证据对齐把块级/行级规范化和数字解析提升到循环外，打分公式不变。
- 学习样本避免每次检索都重读 JSON 并重新生成 token 集。
- LLM 分块默认不再为单个 CPU 任务启动独立进程池。
- XLSX 按 Sheet 逐个解析，降低峰值内存。
- LLM gateway 去重并补齐统一入口实际需要的 encode/decode API。

回归验证包括：公开路由集合对照、三套 backend adapter 行为、Regex candidates、nearby candidates、provenance 完整 JSON、LLM 配置编解码和 XLSX 文本化输出。需要真实云端/本地模型的网络调用没有在离线环境执行。

## 2026-09-12 模块拆分回归修复

- 修复 Word 解析路由在拆分后仍引用未迁移的 `_a23_resolve_backend_engine`，导致 `/llm/parse` 抛出 `NameError`。
- 同时修复 Word 后台异常分支遗漏的 `_decode_llm_config` 依赖。
- 三套 embedded backend 改为显式引用统一 LLM gateway 中的模型解析能力，不再依赖 `main.py` 的隐式全局变量。
- 新增静态未定义全局符号回归检查；Excel/Word/PDF 三套后端扫描均为 0 个未解析全局符号。
- 对 `.docx` 的 `/upload` -> `/llm/parse` 调用链做了实际 TestClient 冒烟测试（屏蔽真实 LLM 后台调用），返回 HTTP 200。
