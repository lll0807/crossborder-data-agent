# 跨境电商智能问数与经营分析 Agent 改造开发清单

> **设计定位**：以 [`didilili/shopkeeper-agent`](https://github.com/didilili/shopkeeper-agent) 的清晰 LangGraph 工程骨架为基础，结合真实跨境电商业务场景（多站点/多店铺/多币种/毛利成本/广告投放/库存周转），自研 **Metrics Gateway MCP（聚合数仓核心指标接口的统一入口）**，并定向借鉴 [`apconw/Aix-DB`](https://github.com/apconw/Aix-DB) 的企业级权限安全、反问澄清与知识检索能力，最终通过**30 题黄金离线评测 + Langfuse 可观测性**形成完整工程闭环。

---

## 一、 核心架构：为什么跨境电商需要“MCP 指标网关 + 受限 Text2SQL”双轨架构？

在真实跨境电商企业（Amazon / Shopify / TikTok Shop / 独立站）中，数据查询天然分为两类，**不能全靠纯 Text2SQL 硬扛**：

| 维度 | 纯 Text2SQL (`shopkeeper-agent` 原版) | 企业级双轨架构（本改造目标） |
| :--- | :--- | :--- |
| **核心财务/经营指标**<br/>（毛利、净销售额、ACoS、ROAS、库存周转） | LLM 现场拼复杂多表 Join SQL，极易漏扣头程/FBA 履约费/平台佣金/退款损失，或**跨站点直接 `SUM` 不同币种（USD/EUR/GBP/JPY）** | **走快车道（Metrics Gateway MCP）**：数仓团队已将核心指标固化为高可靠 HTTP/RPC 接口，由 **1 个统一 MCP 网关**收口，支持并行聚合调用，保证**口径 100% 准确、低延迟** |
| **长尾探索性问数**<br/>（临时下钻、未固化接口的 Ad-hoc 分析） | 灵活，但缺少权限隔离和重试上限 | **走慢车道（改造后 `shopkeeper-agent` 子图）**：五路混合召回 + **`sqlglot` 确定性 AST 权限注入 & 敏感列裁剪** + `EXPLAIN` 校验与有界自纠错（`max_retries=3`） |
| **经营异动诊断**<br/>（如美区毛利率突降归因） | 只能查数，无法结合业务复盘与运营动作 | **指标数据 + 历史异动复盘案例 RAG**，强制按 **“数据事实 / 候选归因假设 / 待核查运营动作”** 三段输出，配合**确定性输出核验护栏**防止编造数字或瞎下结论 |
| **企业级数据安全** | 无店铺行权限、无敏感列保护 | **行级隔离**（按授权 `store_id` / `marketplace` / `team_id`）+ **列级脱敏/裁剪**（普通运营不可查 `purchase_cost`、`net_margin` 等核心财务敏感字段） |

### 系统架构全景图

```mermaid
flowchart TD
    User["运营 / 店长 / 财务总监提问<br/>(后端鉴权注入: user_id, role, store_ids, marketplaces, can_view_cost)"] --> Router["意图与路由节点 intent_router"]

    Router -->|"① 核心指标查询<br/>(毛利/GMV/ACoS/ROAS/库存周转)"| MCP["Metrics Gateway MCP<br/>(统一入口聚合数仓核心 API)<br/>1. search_metric_catalog<br/>2. query_core_metrics (并行 Fan-out)"]
    Router -->|"② 长尾 Ad-hoc 探索问数<br/>(数仓无现成接口)"| NL2SQL["改造后 shopkeeper-agent 子图<br/>五路混合召回 → SQL生成 → sqlglot AST权限与列裁剪 → EXPLAIN校验 → 自纠错"]
    Router -->|"③ 经营异动归因 / 复盘参考"| CaseRAG["历史异动复盘 & 业务术语 RAG<br/>(仅检索已审核且在授权站点范围的案例)"]
    Router -->|"④ 币种/站点/口径歧义"| AskUser["Human-in-the-loop<br/>ask_user (LangGraph interrupt)"]

    MCP -->|"无现成指标自动兜底"| NL2SQL
    MCP --> Agg["证据汇总与口径归一化节点"]
    NL2SQL --> Agg
    CaseRAG --> Agg
    AskUser --> Router

    Agg --> Draft["结构化生成节点<br/>(核心结论 + 指标明细 + 归因假设 + 待核查项)"]
    Draft --> Guard["确定性输出核验护栏 output_guardrail<br/>复核数字/币种 + 校验 SKU/店铺/案例白名单 + 敏感列防泄露"]

    Guard -->|"校验通过"| Output["SSE 流式输出 + Langfuse Trace"]
    Guard -->|"数字冲突 / 越权 / 下游超时"| Fallback["安全降级: 屏蔽异常回答<br/>返回确定性接口数据 + 局部故障提示"]
```

---

## 二、 核心亮点设计：Metrics Gateway MCP（聚合数仓核心指标接口）

> **真实企业场景**：数仓/数据服务团队已经开发了多个核心指标查询接口（如 `/api/dw/gross-margin`、`/api/dw/gmv-net-sales`、`/api/dw/ad-performance`、`/api/dw/inventory-turnover`）。本模块构建一个统一的 **Metrics Gateway MCP Server**，将分散的数仓接口整合为一个面向 Agent 的标准化统一入口。

### 1. 为什么不直接暴露 20 个零散接口，也不用弱类型万能 `dict`？
采用 **“同 1 个 MCP Server 网关 + 渐进式双工具（Discovery + Execution）”** 模式：

- **Tool 1：`search_metric_catalog(keyword: str)`（指标发现与口径查询）**
  - 查询指标配置注册表，返回匹配指标的 `metric_id`、官方业务口径（如“毛利 = 净销售额 - 采购成本 - 头程运费 - FBA 履约费 - 平台佣金 - 广告费”）、支持的币种与分组维度、是否需要成本查看权限。
- **Tool 2：`query_core_metrics(...)`（强类型统一查询入口）**
  - 用 Pydantic + `Literal` 枚举约束核心参数，**支持单次请求传入多个 `metric_ids`**，由 MCP Server 内部并发转发并聚合结果：
    ```python
    @mcp.tool()
    async def query_core_metrics(
        metric_ids: list[Literal[
            "gmv", "net_sales", "gross_profit", "gross_margin_rate",
            "ad_spend", "acos", "roas", "tacos",
            "refund_rate", "inventory_turnover_days"
        ]],
        start_date: str,          # YYYY-MM-DD
        end_date: str,            # YYYY-MM-DD
        currency: Literal["USD", "CNY", "EUR", "GBP", "JPY"] = "USD",
        group_by: list[Literal["marketplace", "store_id", "sku", "asin", "category", "date"]] = [],
        filters: dict[str, list[str]] = {},   # 如 {"marketplace": ["US", "DE"], "sku": ["SKU-1001"]}
    ) -> dict:
        ...
    ```

### 2. MCP Gateway 内部 4 层工程架构（面试高分核心）

```text
mcp_metrics_gateway/
├── server.py               # FastMCP 入口：注册 search_metric_catalog / query_core_metrics
├── registry/
│   └── metrics.yaml        # 指标配置注册表：metric_id → 下游数仓 URL、入参映射、所需权限、官方口径
├── adapters/               # 异构接口适配层：把不同数仓接口杂乱的字段名/日期格式/小数百分比统一归一化
│   ├── finance_adapter.py  # 适配毛利 / 净销售额 / 费用拆分接口
│   ├── ads_adapter.py      # 适配广告花费 / ACoS / ROAS / TACoS 接口
│   └── supply_adapter.py   # 适配 FBA 库存 / 断货预警 / 周转天数接口
├── middleware/
│   ├── auth_enforcer.py    # 零信任鉴权：从 Request Header/Context 读取权限，强制覆写 filters 中的 store_id & 校验 can_view_cost
│   ├── cache_manager.py    # 离线 T+1 热点指标 Redis 短缓存（TTL 5~15min）
│   └── circuit_breaker.py  # 下游超时控制（单接口 5s）+ Partial Failure 部分降级聚合
└── schemas.py              # 统一标准输出协议（含分子、分母、币种、口径、数据截止时间、trace_id）
```

**四大关键工程机制**：
1. **并行 Fan-out 与维度合并**：当用户问“对比美区站点本周毛利率、ACoS 和退款率”，Agent 只调 1 次 `query_core_metrics(metric_ids=["gross_margin_rate", "acos", "refund_rate"], ...)`，MCP 内部用 `asyncio.gather` 并行调 3 个数仓接口并按 `group_by` 键合并结果，减少多轮 LLM 往返延迟。
2. **零信任鉴权覆写（不让模型传权限）**：`store_ids`、`marketplaces`、`can_view_cost` 绝不出现在 Tool 参数里，而是由 FastAPI 服务端透传至 MCP Context；若普通运营请求 `gross_profit` / `gross_margin_rate`，`auth_enforcer` 直接拦截返回标准无权提示；若请求未授权店铺，服务端强制与授权范围取交集。
3. **语义归一化与证据字段**：无论下游数仓接口返回 `0.285` 还是 `"28.5%"`，MCP 统一输出包含 `value`、`unit`、`currency`、`numerator`（分子）、`denominator`（分母）、`definition`（官方口径）、`data_as_of`（数仓产出时间）的标准 JSON，避免 LLM 误读单位或乱算环比。
4. **Partial Failure（部分降级）**：并行调用 3 个下游数仓接口时，若其中 1 个接口超时/500，网关不整体报错，而是返回成功的 2 个指标 + 明确标记失败项 `{"status": "timeout", "metric_id": "gross_margin_rate"}`，让 Agent 如实告知用户而非编造数值。

---

## 三、 复用 `shopkeeper-agent` 与借鉴 `Aix-DB` 清单

### 1. 从 `didilili/shopkeeper-agent` 保留与改造
- **直接复用骨架**：
  - `app/agent/graph.py`：`StateGraph` 编排与 `runtime.stream_writer` SSE 进度流推送；
  - `app/agent/nodes/`：三路并行召回（`recall_column` / `recall_metric` / `recall_value`）+ `merge_retrieved_info` + `filter_table` / `filter_metric` + `validate_sql`（`EXPLAIN`）+ `correct_sql`；
  - `app/api/` & `app/repositories/`：FastAPI DI、Lifespan 与仓储分层规范。
- **重点改造 5 处**：
  1. 新增 `intent_router` 节点，实现 **MCP 核心指标网关 ↔ 受限 Text2SQL ↔ 异动归因 RAG** 智能路由与兜底降级；
  2. `validate_sql` → `correct_sql` 循环新增 `sql_retry_count`（上限 3 次）熔断防死循环；
  3. 扩展 `DataAgentState`（加入 `auth_context`、`mcp_results`、`retrieved_cases`、`sql_retry_count`、`guardrail_errors`）；
  4. 将国内电商表升级为**跨境电商多站点、多币种、全链路成本数仓表**；
  5. 新增 `output_guardrail` 输出核验与降级节点。

### 2. 从 `apconw/Aix-DB` 定向借鉴 6 个核心模块（含 2 处主动安全升级）

| 编号 | 借鉴能力 | `Aix-DB` 源码参考路径 | 借鉴方式 | 我们的安全/工程升级点（面试加分项） |
| :--- | :--- | :--- | :--- | :--- |
| **B1** | **行级店铺隔离 & 敏感列裁剪** | `agent/text2sql/permission/row_permission.py`<br>`agent/text2sql/permission/filter_injector.py` | 借鉴权限表达式树转 SQL `WHERE` 条件，以及 `sqlglot` AST 裁剪禁止访问的列 | **关键安全升级**：`Aix-DB` 的行权限靠 LLM 改写 SQL，存在 Prompt Injection 绕过风险。我们升级为**纯确定性 `sqlglot` AST 改写**：强制注入 `store_id IN (...) AND marketplace IN (...)`、自动裁剪 `purchase_cost`/`net_profit` 敏感列，并执行**单条 `SELECT` 只读白名单拦截** |
| **B2** | **歧义反问澄清（Human-in-the-loop）** | `agent/common/tools/ask_user_tool.py` | 复用基于 `langgraph.types.interrupt({"question": ...})` 的挂起机制 + `/chat/resume` 恢复执行 | 专门用于跨境高频歧义场景：未指定**币种（原币/USD/CNY）**、未指定**站点（US/DE/UK/JP）**、未明确**“销售额”指 GMV 还是净销售额（扣退款）**时触发反问确认 |
| **B3** | **FastMCP 标准化封装** | `agent/mcp/query_qa_history_mcp.py` | 借鉴 `FastMCP` 装饰器快速暴露工具并自动生成 Schema | **关键安全升级**：修掉 `Aix-DB` 示例中的 f-string 拼 SQL 注入与硬编码密码问题，全面采用**配置化注册表 + HTTP 异步连接池 + 参数化查询 + Header 鉴权透传** |
| **B4** | **跨境术语库 + SQL Few-shot 混合检索** | `agent/text2sql/rag/terminology_retriever.py`<br>`agent/text2sql/rag/training_retriever.py` | 在 `shopkeeper-agent` 原有三路召回基础上，扩充为**五路混合召回**（新增术语召回 + 历史正确 SQL Few-shot 召回） | 沉淀跨境专属术语（`ACoS`/`ROAS`/`TACoS`/`FBA`/`头程`/`ASIN`/`毛利口径`/`汇率折算`）及经典多币种 Join SQL 示例，大幅降低复杂查询出错率 |
| **B5** | **多步探索 Deep Agent 与预算控制** | `agent/deepagent/deep_data_agent.py`<br>`agent/deepagent/tools/tool_call_manager.py` | 借鉴 `Phase` 分阶段 SSE 推流（思考规划 → 工具执行 → 结论）与工具调用预算控制 | 用于复合经营分析（如“先查美区毛利暴跌 → 下钻 Top5 亏损 SKU → 查对应广告 ACoS 与退款原因 → 检索历史复盘案例”），强制限制 `max_tool_calls <= 6`、`timeout <= 20s` |
| **B6** | **多轮对话上下文管理** | `agent/context/conversation_history_manager.py` | 借鉴多轮追问的指代消解与上下文滑动窗口摘要策略 | 支持连续分析：“看下美区 11 月毛利” → “拆解一下下降最多的前 3 个 SKU” → “看看第一个 SKU 的广告和退款明细”，同时控制 Token 成本 |

---

## 四、 跨境电商数据模型与模拟数仓设计（供本地完整跑通）

基于 MySQL 构建贴近真实跨境业务的 6 张核心表 + 模拟数仓 HTTP 服务（用 FastAPI 另起一个轻量 `mock_dw_api` 模拟数仓团队开发的 4 个核心指标接口，供你的 MCP Gateway 调用！）：

1. **`dim_store_sku`（店铺与商品维表）**：`store_id`、`marketplace`（US/DE/UK/JP）、`team_id`、`sku`、`asin`、`category`、`purchase_cost_cny`（**敏感列**）、`first_leg_cost_cny`（头程成本，**敏感列**）、`fulfillment_type`（FBA/FBM）。
2. **`dim_exchange_rate`（每日汇率表）**：`rate_date`、`from_currency`（USD/EUR/GBP/JPY）、`to_currency`（USD/CNY）、`rate`。
3. **`dwd_order_item`（跨境订单明细表）**：`order_id`、`order_date`、`store_id`、`marketplace`、`sku`、`asin`、`order_status`（PAID/SHIPPED/CANCELLED/REFUNDED）、`currency`、`item_price`、`discount_amount`、`platform_commission`、`fba_fee`、`refund_amount`、`refund_reason`。
4. **`dwd_ad_daily`（站内广告日汇总表）**：`stat_date`、`store_id`、`marketplace`、`sku`、`asin`、`campaign_type`（SP/SB/SD）、`impressions`、`clicks`、`ad_spend`、`ad_sales`、`ad_orders`、`currency`。
5. **`dws_inventory_daily`（FBA 库存与在途快照表）**：`snapshot_date`、`store_id`、`marketplace`、`sku`、`fba_available_qty`、`fba_inbound_qty`、`avg_daily_sales_30d`、`stockout_risk_flag`。
6. **`kb_anomaly_playbook`（历史经营异动复盘案例库，MySQL + Qdrant）**：`case_id`（如 `CB-01` Prime Day 折扣叠加导致毛利腰斩、`CB-02` FBA 尺寸分段变更运费暴涨、`CB-03` 差评潮导致高退货率）、`marketplace`、`metric_type`、`root_cause`、`verification_steps`、`audit_status`（APPROVED/DRAFT）。

---

## 五、 4 周分阶段开发清单（可执行 Checklist）

### Week 1：底座搭建、模拟跨境数仓与数仓指标 API
- [ ] **1.1 初始化工程骨架**：参考 `shopkeeper-agent` 搭建 `uv` + FastAPI + Docker Compose（MySQL + Qdrant + ES + Redis + Langfuse）。
- [ ] **1.2 生成跨境电商基准模拟数据**：构造 90 天、4 站点（US/DE/UK/JP）、6 个店铺、50 个 SKU 的订单/退款/广告/库存/汇率数据，并**刻意埋入 3 个典型业务异动剧本**（如：11 月第 3 周美区 `SKU-A01` 因 FBA 费率分段跳档 + 折扣叠加导致毛利率从 `28%` 骤降至 `14%`；德区 `SKU-B02` 广告 ACoS 飙升至 `55%`；英区某 SKU 断货风险）。
- [ ] **1.3 启动 `mock_dw_api`（模拟数仓团队接口）**：故意设计成**字段命名与返回格式略有不同的 4 个 REST 接口**（毛利接口、GMV/净销售接口、广告表现接口、库存周转接口），真实还原企业内“异构接口需靠 MCP 统一治理”的背景。
- [ ] **1.4 同步元数据与业务知识库**：将表结构、字段、指标、跨境术语、SQL Few-shot 示例和历史复盘案例导入 Qdrant 与 ES。

### Week 2：核心亮点开发 —— Metrics Gateway MCP + 改造 Text2SQL 与权限安全
- [ ] **2.1 开发 `mcp_metrics_gateway`（FastMCP）**：
  - 实现 `metrics.yaml` 配置注册表 + 3 个 Adapter 适配器（统一币种/百分比/分子分母/口径字段）；
  - 实现 `search_metric_catalog` 与 `query_core_metrics`（支持多指标 `asyncio.gather` 并行聚合）；
  - 实现 `auth_enforcer`（零信任 Header 透传店铺权限与 `can_view_cost` 成本权限拦截）、Redis 缓存与 `Partial Failure` 局部超时降级。
- [ ] **2.2 改造 `shopkeeper-agent` Text2SQL 子图**：
  - 扩展为**五路混合召回**（字段 + 指标 + 取值 + 跨境术语 + SQL Few-shot）；
  - 开发 **`sql_security_rewrite` 节点**（借鉴并升级 `Aix-DB`）：使用 `sqlglot` 纯确定性注入 `store_id / marketplace` 行级过滤、按角色裁剪 `purchase_cost / first_leg_cost` 敏感列、拦截非 `SELECT` 语句；
  - 给 `validate_sql → correct_sql` 增加 `max_retries = 3` 熔断限制。

### Week 3：双轨图编排、人机协同、输出核验护栏与可观测
- [ ] **3.1 完成主 LangGraph 双轨路由与兜底**：
  - 优先识别核心指标走 MCP Gateway；查无标准接口自动降级走受限 Text2SQL（并标注“动态口径”）；
  - 接入借鉴自 `Aix-DB` 的 `ask_user`（`interrupt`）与 Checkpointer，处理币种/站点/含不含退款等口径歧义，以及多轮追问上下文管理。
- [ ] **3.2 实现异动归因三段式输出与 `output_guardrail` 核验节点**：
  - 强制归因分析按 **数据事实（绑定接口/查询证据） / 候选假设（仅限已审核案例，零命中不编造） / 待核查运营动作** 结构化输出；
  - 服务端核验数字一致性、币种一致性、SKU/案例号白名单、敏感列泄露检查，异常或超过 `20s` 超时自动降级返回确定性指标表格。
- [ ] **3.3 接入 Langfuse 全链路可观测**：追踪意图路由准确率、MCP 单接口耗时、SQL 自纠错次数、护栏拦截率、单次 Token 成本与 P95 延迟。

### Week 4：离线评测闭环与对照实验（产出简历量化数据）
- [ ] **4.1 运行 30 题跨境电商黄金测试集**（详见配套文档 [02-跨境电商Agent离线评测方案与黄金测试集设计.md](./02-跨境电商Agent离线评测方案与黄金测试集设计.md)）。
- [ ] **4.2 跑通三组对照实验（Baseline vs 纯 `shopkeeper-agent` vs 完整双轨版）**，将实测数据沉淀到 `evals/reports/latest_eval_report.md` 并填入简历。

---

## 六、 简历项目 STAR 写法模板（贴合跨境电商背景）

> **项目名称**：跨境电商企业级智能问数与经营分析 Agent（LangGraph + FastMCP + Hybrid RAG）
>
> **项目背景**：针对跨境电商多站点（US/DE/UK/JP）、多币种及全链路成本核算场景下，运营与管理层跨报表取数慢、口径易混淆、传统 Text2SQL 易算错毛利与汇率及存在越权泄密风险等痛点，设计并落地“核心指标 MCP 网关 + 受限只读 Text2SQL + 异动归因 RAG”双轨智能分析系统。
>
> **核心架构与工程亮点**：
> 1. **自研 Metrics Gateway MCP（统一聚合数仓核心接口）**：基于 `FastMCP` 将数仓团队分散的毛利、净销售额、广告（ACoS/ROAS）、FBA 库存等异构 HTTP 接口收口为统一指标网关；采用“目录发现 + 强类型多指标聚合”双工具模式，内部通过 `asyncio.gather` 实现并行 Fan-out 与口径归一化（统一输出分子、分母、币种与数据截止时间），并实现零信任 Header 鉴权覆写、Redis 短缓存及下游单接口超时的 Partial Failure 降级。
> 2. **长尾问数编排与确定性 SQL 权限安全**：基于 LangGraph 搭建双轨路由引擎，长尾探索问题自动路由至五路混合召回（Qdrant 字段/指标/跨境术语/SQL Few-shot + ES 枚举值）与 `EXPLAIN` 有界自纠错（`max_retries=3`）子图；调研开源方案（`Aix-DB`）后规避其依赖 LLM 注入行权限的 Prompt Injection 隐患，基于 **`sqlglot` AST 改写**实现纯确定性的店铺/站点行级过滤注入、采购成本/毛利敏感列裁剪及只读白名单校验。
> 3. **人机协同与防幻觉输出护栏**：基于 LangGraph `interrupt` + Checkpointer 实现币种/站点/退款口径歧义的主动反问澄清与多轮指代追问；异动归因强制按“事实 / 假设 / 待核查动作”输出，并通过服务端 `output_guardrail` 对数字、币种、SKU/复盘案例白名单二次校验，超时或异常自动降级返回确定性数据。
> 4. **可观测与离线评测闭环**：接入 Langfuse 监控节点延迟与 Token 成本；构建覆盖 6 类跨境核心与对抗场景的 30 题黄金测试集，三组对照实验表明：相比裸 LLM Baseline，**核心财务/广告口径准确率达 100%，探索性 SQL 执行准确率由 X% 提升至 Y%，跨店铺越权与敏感成本列泄露率均降至 0%，伪造引用率降至 0%，高频多指标查询端到端延迟降低 Z%**。（*X/Y/Z 替换为第 4 周实测值*）
