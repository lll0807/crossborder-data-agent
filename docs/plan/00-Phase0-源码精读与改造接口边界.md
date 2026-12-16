# Phase 0：现有骨架源码精读与改造接口边界

本文档记录对现有基础骨架（源自 `shopkeeper-agent`）核心模块的源码走读结论，明确后续 **Phase 1 ~ Phase 4** 的直接复用点、已知缺陷与改造切入点。

---

## 一、 现有核心链路走读

| 模块 | 路径 | 当前职责 | 后续改造定位 |
| :--- | :--- | :--- | :--- |
| 图编排 | `app/agent/graph.py` | 线性+并行三路召回：`extract_keywords → (recall_column / recall_value / recall_metric) → merge_retrieved_info → (filter_table / filter_metric) → add_extra_context → generate_sql → validate_sql → correct_sql → run_sql` | **Phase 3**：抽离为 `app/agent/subgraphs/text2sql.py` 受限子图；顶层 `graph.py` 升级为双轨主图（`intent_router → MCP / Text2SQL / CaseRAG / ask_user → output_guardrail`） |
| 状态定义 | `app/agent/state.py` | `DataAgentState` 仅包含单轮 `query`、三路召回、表/指标/日期/DB 上下文、`sql`、`error` | **Phase 3 & 4**：扩展 `auth_context`、`route_type`、`mcp_results`、`sql_retry_count`、`sql_before_rewrite`、`retrieved_cases`、`guardrail_status` 与多轮 `messages` |
| SQL 校验与修正 | `app/agent/nodes/validate_sql.py` & `correct_sql.py` | `validate_sql` 通过 `EXPLAIN <sql>` 校验语法，失败写入 `state["error"]`；`correct_sql` 修正一次后直接连 `run_sql` | **Phase 3**：<br>1. **修复原骨架缺陷**：原图 `correct_sql → run_sql` 未二次校验且无重试上限，需改为 `correct_sql → sql_security_rewrite → validate_sql` 循环并限制 `sql_retry_count <= 3`；<br>2. 在 `generate_sql` / `correct_sql` 后强制插入确定性 `sql_security_rewrite`（`sqlglot` AST 只读、行权限、敏感列、LIMIT） |
| 元数据构建 | `app/scripts/build_meta_knowledge.py` & `app/services/meta_knowledge_service.py` | 读取 `conf/meta_config.yaml`，写入 `meta` MySQL，并同步字段/指标向量到 Qdrant、枚举值到 ES | **Phase 1**：沿用该分层，扩展跨境 6 张表元数据，并新增跨境术语库（Qdrant）与 SQL Few-shot 案例库（Qdrant），支持 Phase 3 五路召回 |
| 基础设施客户端 | `app/clients/*.py` & `app/api/lifespan.py` | 统一通过 `ClientManager.init()` / `close()` 在 FastAPI lifespan 中管理 MySQL(`meta`/`dw`)、Qdrant、ES、Embedding | **Phase 0 已完成扩展**：新增 `redis_client_manager.py` 并注册到 `lifespan.py`；升级 `embedding_client_manager.py` 同时支持 OpenAI 兼容远程 Embedding（如硅基流动 `BAAI/bge-large-zh-v1.5`）与本地 TEI 容器 |
| HTTP 入口 | `app/api/routers/query_router.py` | `POST /api/query` 通过 `StreamingResponse` 返回 SSE | **Phase 3 & 4**：增加鉴权依赖注入 `AuthContext`、支持 `POST /api/chat/resume`（LangGraph `interrupt` 恢复）与分级可信标签 SSE 事件 |

---

## 二、 原骨架需重点防范的 4 个安全与稳定性缺口

1. **无只读与行列权限控制**：`run_sql.py` 直接执行模型生成的 SQL，且未过滤跨店铺数据与成本敏感列（`purchase_cost_cny` / `first_leg_cost_cny`）→ Phase 3 通过 `sqlglot` AST 确定性改写彻底封堵。
2. **修正分支绕过校验**：`graph.py` 中 `correct_sql` 直接连接 `run_sql`，若修正后 SQL 仍有语法或安全问题会直接下发数据库 → Phase 3 必须回环经由 `sql_security_rewrite` 与 `validate_sql`。
3. **无确定性核心指标网关**：所有问题均走 Text2SQL，汇率折算、退单口径与多指标组合极易漂移 → Phase 2 通过 `mcp_metrics_gateway` 提供官方标准口径主干。
4. **无输出核验护栏与可观测性**：最终回复未对数字、币种、案例编号做确定性白名单核验 → Phase 4 落地 `output_guardrail` + Langfuse 全链路 Trace。
