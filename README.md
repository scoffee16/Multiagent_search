<p align="center">
  <h1 align="center">MultiAgent-Search</h1>
  <p align="center"><b>面向电商运营分析的多智能体协作系统 · 个人项目</b></p>
  <p align="center">
    <img src="https://img.shields.io/badge/Python-3.12+-blue.svg" alt="Python">
    <img src="https://img.shields.io/badge/FastAPI-0.129-green.svg" alt="FastAPI">
    <img src="https://img.shields.io/badge/LangGraph-1.0-orange.svg" alt="LangGraph">
    <img src="https://img.shields.io/badge/deepagents-0.4-purple.svg" alt="deepagents">
    <img src="https://img.shields.io/badge/License-MIT-yellow.svg" alt="License">
  </p>
</p>

---

## 项目简介

MultiAgent-Search 是我个人开发并维护的一个**多智能体协作分析与 B2B 经营异动闭环系统**。在原有「查数据库、查内部资料、查外部信息」ChatBI 对话分析底子上，进一步升级为**「确定性规则引擎 + 多 Agent 容错协同 + HITL 审批闭环」**双模架构：

- **主智能体**：理解需求、拆解任务、调度 4 个子智能体完成取证或汇总成 Markdown 报告；
- **数据分析子智能体**：结合 YAML 指标语义层，对多源业务表（OMS 订单、财务结算、SKU 映射、WMS 物流）执行受限只读 SQL 排查与异常分级自愈；
- **客诉分析子智能体**：直连客服工单表，对非结构化售后反馈做主题聚类与证据订单号提取；
- **知识库子智能体**：在 RAGFlow 中检索内部 SOP、数据字典等文档；
- **市场情报子智能体**：通过 Tavily 抓取外部平台规则与行业动态；
- **确定性前置与容错闭环**：健康检查（区分真 0 单与 ETL 延迟/Schema 漂移）→ 清洗去重 → 异常才唤醒 Agent → 工具熔断与反幻觉核验 → 持久化状态机与带 `idempotency_key` 幂等的人工审批写回（驳回理由可反哺长期记忆）。

> 在 P0/P1 与 B2B 工程化改造迭代里，系统不仅具备 **性能埋点**、**分层意图路由**、**长期记忆子系统**、**流式输出与上下文预算**，还补齐了 **多源脏数据治理、分级熔断自愈、持久化审批状态机、40 场景故障注入消融评测**。每项设计取舍记录在 [`docs/design-decisions.md`](docs/design-decisions.md) 与 [`docs/requirements-p0-p1.md`](docs/requirements-p0-p1.md)。

> 项目定位：个人工具型项目，不是生产级 SaaS。优先保证链路完整、行为可观测、结果可复现，方便按需裁剪与继续扩展。

---

## 主要能力

| 能力 | 实现位置 | 说明 |
| --- | --- | --- |
| 多智能体编排 | `agent/main_agent.py` | 主智能体按需求调度 4 个子智能体，双流式执行并带 `recursion_limit` 硬限制 |
| 规则前置与语义层 | `engine/precheck.py` / `config/*.yaml` | 区分真 0 单与 ETL 延迟、Schema 漂移、去重清洗，正常时段零 LLM 跳过 |
| 分级容错与熔断 | `agent/guard.py` / `agent/tool_observer.py` | 单任务步数、同参重复死循环拦截、超时熔断与 SQL 错误分类 3 次自愈降级 |
| 交叉核验与反幻觉 | `engine/auditor.py` | 强 Schema 解析、数据库反查单号/SKU 真实性、子结论冲突强制落 `NEEDS_HUMAN_REVIEW` |
| 状态机与幂等审批 | `engine/store.py` / `engine/actions.py` | `data/anomalies.db` 持久化状态机、`idempotency_key` 并发防重、审计日志与 Webhook 钩子 |
| 故障注入模拟 | `sim/fault_injector.py` | 支持正常、真 0 单、ETL 延迟、脏数据、SKU 映射缺失、错发客诉、刷单脉冲 7 类剧本 |
| 客诉聚类分析 | `tools/ticket_tools.py` | 直连 `service_tickets` 表完成售后原声检索与主题聚类 |
| 分层意图路由 | `agent/intent_router.py` | L1 关键词规则 → L2 字符 n-gram 朴素贝叶斯 → L3 LLM few-shot 兜底 → L4 反问澄清；离线准确率 95%、macro F1 0.9495 |
| 长期记忆 | `agent/memory.py` | 跨会话记忆：任务后 LLM 抽取候选 → 去重入库 → 余弦 × 置信度 × 时间衰减召回 top-5（计算类任务强制注入最近约束）→ 注入 `### 已知背景`；跨会话评测 5/5 |
| 性能埋点 | `agent/timing.py` / `agent/tool_observer.py` | 检索 / 首字 / LLM / 工具 / 子智能体各阶段耗时写入 SQLite，提供 P50/P95 聚合与 `/api/metrics` |
| 上下文预算 | `agent/context_manager.py` | 记忆 / 槽位 / 历史 token 预算与工具输出裁剪，控制长上下文 |
| 流式输出 | `api/monitor.py` + 前端 | WebSocket `token` 事件逐字增量渲染；首字延迟单独埋点 |
| 实时进度推送 | `api/monitor.py` | WebSocket 事件总线，前端逐条看到「意图 / 工具调用 / 工具输出 / token / 耗时 / 记忆」 |
| 协程级会话隔离 | `api/context.py` | ContextVar 隔离并发请求的上下文，多会话互不串台 |
| 异步后台任务 | `api/server.py` | `POST /api/task` 立即返回 thread_id，任务用 `asyncio.create_task` 在后台执行 |
| NL2SQL + 只读守卫 | `tools/db_tools.py` | 自然语言查库；写操作、多语句、注释绕过都会被拦截 |
| 知识库检索 | `tools/ragflow_tools.py` | 封装 RAGFlow SDK，检索内部文档并返回引用 |
| 联网搜索 | `tools/tavily_tool.py` | Tavily 搜索，带超时重试与指数退避 |
| 文件读写安全 | `utils/path_utils.py` | 覆盖 12 类路径场景，拦截 `..` 越界与虚拟前缀 |
| 报告输出 | `tools/markdown_tools.py` / `tools/pdf_tools.py` | 生成 Markdown，可转 PDF（Windows 走 Word COM，Linux/容器可切 WeasyPrint） |
| 端到端评测 | `evals/run_eval.py` | 20 题、四类场景、确定性判分，结果可复现 |
| 持续集成 | `.github/workflows/ci.yml` | lint / syntax / test 三关并行，全绿后构建 Docker 镜像 |

---

## 架构

### 整体架构图

![MultiAgent-Search 系统架构](docs/images/architecture.png)

请求从调试前端进入，FastAPI 服务把任务交给主智能体；主智能体按需调度网络搜索、数据库查询、知识库三个子智能体，最后把结果汇总成 Markdown / PDF 报告，执行过程中的思考、工具调用与结果通过 WebSocket 实时回推前端。

### 一次请求的执行流程

```mermaid
sequenceDiagram
    participant U as 用户
    participant S as Server (FastAPI)
    participant M as Monitor (WebSocket)
    participant A as 主智能体
    participant T1 as 子智能体 (搜索)
    participant T2 as 子智能体 (数据库)

    U->>S: POST /api/task {query}
    S->>S: 生成 thread_id
    S-->>U: {status:"started", thread_id}
    S->>A: asyncio.create_task(agent)

    U->>M: WebSocket 连接 /ws/{thread_id}

    A->>M: "正在分析需求..."
    M-->>U: 实时推送

    A->>T1: "搜索最新 AI 动态"
    T1->>M: "调用网络搜索工具..."
    M-->>U: 实时推送
    T1-->>A: 搜索结果

    A->>T2: "查询历史数据"
    T2->>M: "执行 SQL 查询..."
    M-->>U: 实时推送
    T2-->>A: 查询结果

    A->>M: "正在生成 Markdown 报告..."
    M-->>U: 实时推送
    A-->>S: 任务完成
    M-->>U: "报告已生成"
```

### 数据流

1. 用户 `POST /api/task` 发自然语言请求；
2. 主智能体分析需求，决定调用哪些子智能体；
3. 子智能体各司其职 — 搜网络 / 查数据库 / 翻知识库；
4. 主智能体汇总信息，生成 Markdown 报告（可转 PDF）；
5. 全过程经 WebSocket 实时推送前端。

---

## 快速开始

### 环境要求

- **Python 3.12+**（依赖里的 `ragflow-sdk==0.23.1` 要求 ≥ 3.12，本地在 3.13 上验证）
- 一个 OpenAI 兼容的 LLM API Key（DeepSeek / 通义千问 / OpenAI 均可）
- Tavily API Key（[免费注册](https://tavily.com)，每月 1000 次额度）
- 可选：MySQL 8（订单数据）、RAGFlow（内部知识库）

> 数据库和 RAGFlow 是可选的，不配也能跑 — 主智能体会自动跳过没有的服务。

### 1. 克隆并安装

```bash
git clone https://github.com/scoffee16/Multiagent_search.git
cd Multiagent_search
pip install -r requirements.txt
```

### 2. 配置环境变量

```bash
cp .env.example .env
```

编辑 `.env`，最少填 4 个：

```env
OPENAI_BASE_URL=https://api.deepseek.com/v1
OPENAI_API_KEY=sk-xxxxxxxxxxxxxxxx
LLM_QWEN_MAX=deepseek-chat
TAVILY_API_KEY=tvly-xxxxxxxxxxxxxxxx
```

### 3. 启动与接口说明

```bash
python api/server.py
```

- 前端调试页面源码：[api/static/index.html](https://github.com/scoffee16/Multiagent_search/blob/main/api/static/index.html)（支持多会话标签页）
- FastAPI 路由与接口定义：[api/server.py](https://github.com/scoffee16/Multiagent_search/blob/main/api/server.py)
- 项目完整仓库地址：<https://github.com/scoffee16/Multiagent_search>

### 4. 接口调用说明

- 任务提交接口实现（`POST /api/task`）：[api/server.py#L82](https://github.com/scoffee16/Multiagent_search/blob/main/api/server.py#L82)
- WebSocket 实时进度推送实现（`WS /ws/{thread_id}`）：[api/monitor.py](https://github.com/scoffee16/Multiagent_search/blob/main/api/monitor.py)

### HTTP 接口一览

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/` | 内置调试页面 |
| POST | `/api/task` | 提交任务（JSON: `{"query": "..."}`），返回 `thread_id` |
| POST | `/api/upload` | 上传文件到指定会话，供 Agent 读取 |
| GET | `/api/files` | 列出会话上传/生成的文件 |
| GET | `/api/download` | 下载生成的文件（Markdown / PDF） |
| WS | `/ws/{thread_id}` | 实时事件推送（意图、工具调用、工具输出、token、耗时、记忆、结果、完成） |
| GET | `/api/task/{thread_id}/timings` | 单次任务的阶段耗时（检索 / 首字 / LLM / 工具 / 子智能体） |
| GET | `/api/metrics` | 全部任务耗时聚合（P50/P95、意图分布、路由层分布） |
| GET | `/api/memory` | 长期记忆列表（支持 `thread_id` / `limit` 过滤） |
| GET | `/api/memory/stats` | 记忆数量、类型与线程分布 |
| DELETE | `/api/memory/{memory_id}` | 删除一条长期记忆 |

### Docker 部署（可选）

```bash
cp .env.example .env        # 先填好配置
docker compose up -d        # 同时启动 MySQL 与应用
```

- `Dockerfile` 基于 `python:3.12-slim`，`docker-compose.yml` 里 MySQL 与应用各一个服务；
- Word COM（`pywin32`）仅在 Windows 可用，容器内 PDF 转换需改用 WeasyPrint；
- MySQL 容器把宿主 3307 映射到容器 3306（本机 3306 常被已有 MySQL 服务占用），初始化脚本为 `sql/init.sql`。

---

## 项目结构

```
Multiagent_search/
│
├── agent/                          # 智能体层（核心）
│   ├── llm.py                      # 模型初始化
│   ├── prompts.py                  # YAML 提示词加载器
│   ├── main_agent.py               # 主智能体 + 双流式执行引擎（token / updates）
│   ├── intent_router.py            # 分层意图路由（L1 规则 → L2 贝叶斯 → L3 LLM → L4 澄清）
│   ├── memory.py                   # 长期记忆：写入 / 去重 / 召回 / 注入 / 维护
│   ├── timing.py                   # 阶段耗时计时器 + SQLite 指标聚合
│   ├── context_manager.py          # 上下文预算、槽位抽取、历史摘要与工具输出裁剪
│   ├── tool_observer.py            # 工具埋点包装（耗时 + 输出预览）
│   └── subagents/
│       ├── network_search_agent.py # 网络搜索子智能体
│       ├── database_query_agent.py # 数据库查询子智能体
│       └── knowledge_base_agent.py # 知识库子智能体
│
├── api/                            # Web 接口层
│   ├── server.py                   # FastAPI 入口 + 路由
│   ├── context.py                  # ContextVar 协程隔离
│   ├── monitor.py                  # WebSocket 连接池 + 埋点监控
│   └── static/index.html           # 前端调试页面
│
├── tools/                          # 工具函数（8 个 @tool）
│   ├── tavily_tool.py              # 网络搜索（含超时重试）
│   ├── db_tools.py                 # 数据库查询三件套
│   ├── ragflow_tools.py            # RAGFlow 知识库检索
│   ├── markdown_tools.py           # 生成 Markdown
│   ├── pdf_tools.py                # Markdown → PDF
│   └── upload_file_read_tool.py    # 读取上传文件
│
├── utils/                          # 工具层
│   ├── path_utils.py               # 路径安全解析
│   ├── retry.py                    # 指数退避重试装饰器
│   └── word_converter.py           # Word COM 引擎
│
├── prompt/prompts.yml              # 提示词配置
│
├── docs/
│   ├── kb/                         # 知识库示例文档（电商运营场景）
│   │   ├── 订单分析口径SOP.md       # GMV/订单数/客单价等指标口径
│   │   └── orders数据字典.md       # orders 表结构与枚举定义
│   ├── design-decisions.md         # 设计取舍：MySQL vs RAGFlow、FC vs MCP、意图分层、流式、字段与记忆
│   ├── memory-design.md            # 长期记忆子系统设计（表结构 / 写入 / 召回 / 注入 / 维护 / 评测）
│   ├── context-management.md       # 上下文管理：裁剪 / 摘要 / 检索注入 / 槽位 / 预算
│   ├── requirements-p0-p1.md       # P0/P1 需求 → 实现 → 验证 映射清单
│   └── images/architecture.png     # 架构图
│
├── evals/                          # 端到端评测
│   ├── dataset.json                # 20 题评测集（四类场景，含 intent / expected_subagents 标注）
│   ├── run_eval.py                 # 评测脚本（HTTP + WebSocket 真实链路，含路由与引用统计）
│   ├── intent_dataset.json         # 意图路由标注集（72 条 / 4 类）
│   ├── intent_eval.py              # 离线意图评测（混淆矩阵 + 每类 P/R/F1 + 分层命中）
│   ├── memory_eval.py              # 跨会话记忆评测（5 组多轮用例）
│   └── report*.md / report*.json   # 评测报告（首轮 / 最新一轮 / 意图 / 记忆）
│
├── tests/                          # 单元测试
│   ├── test_monitor_events.py
│   ├── test_path_utils.py
│   ├── test_sql_guard.py
│   ├── test_intent_router.py
│   ├── test_memory.py
│   ├── test_timing.py
│   └── test_context_manager.py
│
├── scripts/                        # 运维 / 工具脚本
│   ├── ragflow_provision_demo.py   # RAGFlow 知识库初始化
│   ├── ragflow_upload_kb_docs.py   # 上传 docs/kb 文档
│   ├── ragflow_selfcheck_fill.py   # 知识库自检与补文档
│   ├── e2e_frontend_check.py       # 前端端到端自检
│   └── setup_ragflow_v0231.ps1     # RAGFlow 0.23.1 环境安装（Windows）
│
├── rawflow/                        # RAGFlow 原生 API 调用示例
├── sql/init.sql                    # MySQL 初始化（建表 + 演示数据）
│
├── .github/workflows/ci.yml        # CI：lint / syntax / test / docker
├── Dockerfile
├── docker-compose.yml
├── requirements.txt                # 依赖清单（版本锁定）
├── pyproject.toml                  # ruff 配置
├── pytest.ini
├── .env.example                    # 环境变量模板
└── LICENSE                         # MIT License
```

---

## 技术栈

| 层级 | 技术 | 说明 |
| --- | --- | --- |
| Agent 框架 | deepagents (LangChain 官方) | 多智能体编排 |
| 图编排 | LangGraph + AsyncSqliteSaver | 状态图 + 异步对话持久化 |
| LLM 接入 | LangChain + OpenAI 兼容协议 | 一套代码适配多种模型 |
| Web 框架 | FastAPI + Uvicorn | 异步 HTTP + 原生 WebSocket |
| 搜索引擎 | Tavily API | AI 专用搜索，免费额度 |
| 知识库 | RAGFlow | 开源 RAG 引擎 |
| 数据库 | MySQL | Agent 自动写 SQL（带只读守卫） |
| 文档生成 | Markdown + Word COM / WeasyPrint | MD 生成 + PDF 转换（Windows 走 Word） |
| 部署 | Docker / Docker Compose | 镜像构建 + 本地一键起服务 |

---

## 评测与测试

### 故障注入与消融对比评测（40 场景）

`evals/fault_dataset.json` 构造了 40 个覆盖 B2B 常见生产异常的回归场景（正常流量、真 0 单、脏数据清洗、ETL 延迟/Schema 漂移、SKU 映射缺失、仓库错发客诉、刷单脉冲、SQL 自愈超限/幻觉单号/子结论冲突），通过 `evals/fault_eval.py` 对比改造前后表现：

```bash
python evals/fault_eval.py --mode offline   # 离线确定性评测（0 API 费用，写入 evals/fault_report.md）
python evals/fault_eval.py --mode live      # 连接真实大模型端到端对比（需配置 .env）
```

| 评测维度 | 改造前（Baseline） | 改造后（Hybrid + 容错闭环） |
| --- | --- | --- |
| 估算总 Token 消耗（离线基线口径） | 74,000 | **27,000**（节省 **63.5%**，20/40 由前置规则直接拦截） |
| 异常判定与路由准确率 | 55.0% | **100.0%** |
| 故障场景无崩溃降级率 | 92.5% | **100.0%** |
| 并发审批幂等零重放率 | - | **100.0%**（17 组并发 3 次重试零重复执行） |
| 离线平均单窗排查耗时 | - | **28.25 ms** |

> 口径说明：上述数据来自 `python evals/fault_eval.py --mode offline` 确定性评测报告 [`evals/fault_report.md`](evals/fault_report.md)，其中 Token 为按调用频次的基线估算值，真实在线 Token 耗量以 `--mode live` 实测为准。

### 端到端评测（20 题 / 4 类）

`evals/dataset.json` 是 20 道题的评测集，覆盖查库、查文档、联网、综合四类；
`evals/run_eval.py` 走真实链路（HTTP 提交 + WebSocket 收事件）跑完打分，
判分用确定性关键词组，不引入 LLM 裁判，结果可复现、不额外花钱。

| 指标 | 结果 |
| --- | --- |
| 通过率 | **20/20（100%）**，查库/查文档/联网/综合各 5/5 |
| 端到端延迟 | P50 **14.2s**，P95 32.6s，最大 62.8s |
| 首字延迟 | P50 **8.6s**，P95 21.5s（20 题均走流式） |
| 阶段耗时 | retrieve P50 0ms / P95 1ms；LLM P50 2.6s / P95 4.5s；tool P50 3.3s / P95 14.9s |
| 路由准确率 | 完全匹配 **15/20（75%）**，平均召回率 85% |
| 引用覆盖率 | **83%（114/130 个数值句可回溯来源）** |
| 工具调用 | 平均 **4.5 次/题**，最多 14 次 |
| 输出规模 | 平均 747 字（≈498 tokens，按中文 1.5 字/token 估算） |

> 与 2026-10-26 基线（非流式，P50 8.3s / P95 28.2s，无首字/阶段/路由/引用指标）对比：
> 本轮端到端更慢，但新增的前置检索（意图路由 + 记忆召回 + 槽位组装）只占 0–1ms，
> 慢在模型服务 TTFT 波动与流式首字口径 —— 基线没有首字指标，无法逐项对齐。
> 复现命令见下方；报告里同时给出每题的 token 数、工具调用数、路由与引用明细。

复现方式：

```bash
python api/server.py                 # 另开一个窗口把服务起起来
python evals/run_eval.py             # 全量 20 题
python evals/run_eval.py --category 查库 --limit 3   # 只跑一部分
```

报告写入 `evals/report.md` / `evals/report.json`；首轮（18/20，查文档类因题集与智能体业务边界不匹配而失分）保存在 `evals/report-round1.md`，可与新报告对比。

> 已知局限：联网类 5 题模型直接凭参数化知识作答、没有触发 Tavily 工具（`tool_calls=0`），
> 因此该类别证明的是「答得对」，不代表「联网链路被验证过」。
>
> 报告中的**路由准确率**（`expected_subagents` 与实际 `assistant_call` 是否一致）与**引用覆盖率**
> （数值结论是否带来源标记或可回溯到工具输出）来自 P1 §3.9 的评测升级，同一份 `report.md` 里可见。

### 意图路由离线评测（无需服务）

`evals/intent_dataset.json` 是 72 条标注 query（4 类各 18 条，与 20 题评测集零重叠），
`evals/intent_eval.py` 跑「规则 → 字符 n-gram 朴素贝叶斯 → LLM 兜底 → 澄清」的分层路由：

```bash
python evals/intent_eval.py        # 写 evals/intent_report.md / .json
```

| 指标 | 结果 |
| --- | --- |
| 准确率 | **95.0%（19/20）** |
| macro F1 | **0.9495** |
| 分层命中 | L1 规则 17 题 / L2 分类器 3 题 / L3 LLM 0 / L4 澄清 0 |
| 离线决策耗时 | 平均 **0.03ms** / 最大 0.12ms |

报告含混淆矩阵与每类 P/R/F1；唯一误判 `mix-04` 是约定标 `mixed` 的边界样本（L1 判为 `database`），
已在报告里注明。

### 长期记忆跨会话评测（需服务）

`evals/memory_eval.py` 用 5 组跨会话用例验证记忆链路：会话 A 陈述偏好/约束 → 轮询 `/api/memory`
确认写入 → 会话 B 换全新 `thread_id` 提问，检查回答是否用上记忆。

| 指标 | 结果 |
| --- | --- |
| 通过率 | **5/5（100%）**（修复前 4/5，详见 [docs/memory-design.md](https://github.com/scoffee16/Multiagent_search/blob/main/docs/memory-design.md) §9） |
| 记忆写入 | **5/5** 组可在会话 A 后通过 `/api/memory` 查到 |
| 耗时 | 会话 A 平均 9.6s，会话 B 平均 39.7s |

### 单元测试

```bash
pytest -q      # 173 passed
```

| 测试文件 | 覆盖内容 |
| --- | --- |
| `tests/test_monitor_events.py` | 事件总线 9 类事件的 payload、时间戳、token 只走 WS、超长工具输出裁剪 |
| `tests/test_timing.py` | 计时器 / 百分位 / 指标库 upsert / 聚合 / 重置 |
| `tests/test_intent_router.py` | 规则层、朴素贝叶斯、置信度降级、L4 澄清、混淆矩阵与指标 |
| `tests/test_memory.py` | 哈希 embedding、去重、检索衰减、最近记忆类型过滤、候选校验、维护 |
| `tests/test_context_manager.py` | token 估算、头尾裁剪、槽位抽取、分节预算、摘要降级 |
| `tests/test_path_utils.py` | 虚拟前缀清洗、session 嵌套防护、updated/ 重定向、`..` 越界拦截 |
| `tests/test_sql_guard.py` | SQL 只读守卫：写操作、多语句、关键字出现在字面量里的误判 |
| `tests/test_precheck.py` | SQLite/MySQL 双后端表校验、真 0 单 vs ETL 延迟、Schema 漂移与脏数据清洗 |
| `tests/test_fault_guard.py` | 工具重复/步数/超时熔断、SQL 3 次自愈降级、客诉聚类与 Auditor 反幻觉路由 |
| `tests/test_hitl_idempotency.py` | 持久化状态机非法流转拦截、6 线程并发 `idempotency_key` 幂等与驳回记忆反哺 |
| `tests/test_fault_eval.py` | 40 场景故障注入评测集完整性与离线消融评测报告生成 |

### CI

`.github/workflows/ci.yml` 三个检查关（lint / syntax / test）并行跑，全绿后才构建 Docker 镜像。
lint 分两道闸：全仓只拦 E9/F63/F7/F82 这类真错误，新代码（`tests/`、`evals/`）按全量规则 + 格式化严格执行。

---

## Roadmap

- [x] 多智能体主链路（主智能体 + 4 个子智能体）与 WebSocket 实时进度
- [x] B2B 多源异构表（SQLite/MySQL 双后端）+ YAML 指标语义层 + 确定性前置规则引擎
- [x] 工具层步数/重复死循环熔断、SQL 错误分级自愈与交叉核验反幻觉路由
- [x] 持久化审批状态机（`data/anomalies.db`）、`idempotency_key` 幂等写回、审计日志与前端工作台
- [x] 40 场景故障注入消融对比评测（`evals/fault_eval.py`）
- [x] 20 题端到端评测集与确定性判分脚本
- [x] SQL 只读守卫、路径越界防护、单元测试与 CI 四关
- [x] Dockerfile / docker-compose 本地一键部署
- [x] 分层意图路由（L1–L4）与离线评测（准确率 95%、macro F1 0.9495）
- [x] 长期记忆子系统（写入 / 召回 / 注入 / 维护 / HITL 纠偏反哺）与跨会话评测
- [x] 流式 token 输出与阶段耗时埋点（首字延迟、P50/P95、`/api/metrics`）
- [x] 上下文预算管理（记忆 / 槽位 / 历史 / 工具输出分别限流）
- [x] 设计决策文档与需求映射清单（[docs/design-decisions.md](https://github.com/scoffee16/Multiagent_search/blob/main/docs/design-decisions.md)、[docs/requirements-p0-p1.md](https://github.com/scoffee16/Multiagent_search/blob/main/docs/requirements-p0-p1.md)）
- [ ] JWT 登录与多用户配额
- [ ] 报告归档与会话历史管理
- [ ] 前端从单文件调试页重构为独立应用
- [ ] 全平台 PDF 转换（去掉 Word COM 依赖）

---

## 已知限制

- 联网类评测中模型可能凭参数化知识直接作答，`tool_calls=0`，该类别不能证明联网链路被验证过；
- PDF 转换在 Windows 下依赖 Word COM，容器内需要 WeasyPrint 替代；
- 当前没有鉴权与多租户配额，默认按单机单用户使用设计；
- 评测集 20 题，用于回归验收，不等同于全面质量评估；
- 首字延迟 `first_token_ms` 从任务开始计时，包含意图路由/记忆检索/工具调用阶段，不等于「模型首次吐字」；
- 记忆的 `embed_text` 是字符 n-gram 哈希向量（本地、零依赖、零 API 费用），不是语义 embedding，
  同义改写召回弱；接口已收敛到 `embed_text` 一处，可平滑替换为真实 embedding 模型；
- 20 题评测串行执行，延迟数字受模型服务 TTFT 波动影响较大，横向对比时需看同批数据。

---

## License

MIT License — 随意使用、修改、分发。

作者：scoffee16 ｜ 仓库：[scoffee16/Multiagent_search](https://github.com/scoffee16/Multiagent_search) ｜ 欢迎 Issue / PR。
