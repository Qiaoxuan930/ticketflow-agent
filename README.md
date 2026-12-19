# TicketFlow Agent

**面向电商售后场景的高可靠行动型 AI 工单自动处理系统**

![Python](https://img.shields.io/badge/Python-3.11%2B-3776AB?style=flat-square&logo=python&logoColor=white)
![FastAPI](https://img.shields.io/badge/FastAPI-Async-009688?style=flat-square&logo=fastapi&logoColor=white)
![Agent](https://img.shields.io/badge/Agent-Native%20Function%20Calling-18181B?style=flat-square)
![PostgreSQL](https://img.shields.io/badge/PostgreSQL-16-4169E1?style=flat-square&logo=postgresql&logoColor=white)
![Redis](https://img.shields.io/badge/Redis-7%20Idempotency-DC382D?style=flat-square&logo=redis&logoColor=white)
![Tests](https://img.shields.io/badge/Guardrail%20Tests-5%2F5%20Passed-15803D?style=flat-square)

---

## 项目简介

**TicketFlow Agent** 是一个专注工程可靠性、安全风控与量化评测的行动型 AI Agent 系统（刻意不堆砌重型黑盒框架，也不做泛泛聊天套壳）。  
用户通过自然语言提交查订单、查物流、查退款、修改收货地址、发起退款等售后诉求，系统通过 **两级意图路由 → 最小权限工具白名单 → 手写原生 Function Calling 执行环 → 高风险写操作跨请求人工确认（HITL）与 Redis `SETNX` 分布式幂等锁** 完成安全闭环，异常与低置信度工单无缝兜底进入人工坐席队列，并配套 **52 条分层评测集与 Badcase 三层归因引擎** 实现评测驱动迭代（Eval-Driven Development）。

### 为什么手写原生 Function Calling Harness？
在涉及订单变更与资金退款的业务场景中，系统对**确定性、审计粒度与写操作拦截**要求极高。相比引入重型框架，基于 OpenAI 兼容协议手写轻量 Agent Harness 具备以下优势：
- **精准风控切面**：在工具执行前无侵入式切入白名单校验、Pydantic 参数强校验、前置业务风控与 HITL 挂起拦截；
- **全链路透明可观测**：精确记录每轮模型 Token、延迟与 `tool_calls` 入参/出参；
- **零框架黑盒开销**：完全解耦于 FastAPI，离线评测引擎可直接并发调用核心引擎完成回归测试。

---

## 系统架构

```mermaid
flowchart TB
    UI["Agent 交互工作台 / Swagger API"] --> GW["FastAPI 网关 (X-Trace-Id 中间件 / 统一 ErrorResponse)"]
    GW --> L1["L1 规则快速通道 (0ms / 0 Token: 拦截投诉与 Prompt 注入)"]
    L1 --> L2["L2 LLM Few-shot 意图路由 (置信度 < 0.75 拒识转人工)"]
    L2 -->|"按意图收窄白名单"| Engine["手写原生 Function Calling 执行环 (MAX_STEPS=4 / 30s 超时双熔断)"]

    Engine -->|"READ 工具"| ReadTools["查订单 / 查物流 / 查退款 (后端强注入 user_id 防越权 + PII 脱敏)"]
    Engine -->|"WRITE 工具拦截"| HITL["HITL 二次确认状态机 (pending_actions + confirm_token)"]
    HITL -->|"用户批准后"| Idemp["Redis SETNX 分布式幂等锁 (防重复退款/改址)"]
    Idemp --> WriteTools["改未发货地址 / 发起退款 (超 1000 元大额强制转人工)"]

    L1 & L2 & Engine --> Escalate["人工坐席队列 (/api/v1/operators/queue)"]
    GW & Engine & HITL --> DB[("PostgreSQL / SQLite ORM (5 张核心表)")]
    Idemp & Engine --> Redis[("Redis 7 (幂等锁 + 多轮滑窗热缓存)")]
    Eval["四维并发离线评测引擎 (52 条分层评测集 + Badcase 归因)"] --> DB
```

### 工单状态机
`open` → `processing` → `waiting_user_info`（缺订单号多轮补槽位） / `pending_confirmation`（高风险写操作挂起等待二次确认） / `resolved`（办理完成） / `escalated`（低置信度 / 投诉 / 注入 / 超大额风控 / 熔断转人工）

---

## 生产级九大 Agent 工程护栏

| # | 工程护栏 | 核心实现 | 源码位置 |
| :---: | :--- | :--- | :--- |
| 1 | **明确的任务边界** | L1 规则 0ms 拦截投诉与注入；L2 置信度 `< 0.75` 或 `other` 拒识转人工 | [`app/core/router.py`](app/core/router.py) |
| 2 | **工具白名单与最小权限** | 按意图动态收窄暴露给模型的工具子集，查询意图物理隔离写工具 | [`app/core/router.py`](app/core/router.py) · [`app/tools/registry.py`](app/tools/registry.py) |
| 3 | **参数 Schema 与强校验** | Pydantic v2 生成 OpenAI Schema 并在执行前强校验，错因回喂模型自愈 | [`app/tools/schemas.py`](app/tools/schemas.py) |
| 4 | **统一结构化错误返回** | 全局 `ErrorResponse` 与工具 `ToolResult`，绝不泄露裸堆栈 | [`app/schemas/common.py`](app/schemas/common.py) · [`app/main.py`](app/main.py) |
| 5 | **步数与时长双熔断** | `MAX_STEPS = 4` + `asyncio.wait_for(..., timeout=30.0)`，触发自动转人工 | [`app/core/agent_engine.py`](app/core/agent_engine.py) |
| 6 | **全链路日志与 Trace** | `contextvars.ContextVar` 异步隔离 `X-Trace-Id`，串联 API、LLM 与 `tool_calls` 审计表 | [`app/infra/observability.py`](app/infra/observability.py) · [`app/models/ticket.py`](app/models/ticket.py) |
| 7 | **四维离线评测闭环** | 52 条分层标注评测集 + 并发评测引擎 + Badcase 三层归因落库 `eval_runs` | [`eval/runner.py`](eval/runner.py) · [`eval/seed_cases.json`](eval/seed_cases.json) |
| 8 | **高风险动作人工确认 + 幂等** | 写操作强制挂起生成 `confirm_token`（10min 过期）+ Redis `SETNX` 防重复退款 + 金额风控 | [`app/core/hitl.py`](app/core/hitl.py) · [`app/infra/redis_client.py`](app/infra/redis_client.py) |
| 9 | **密钥与敏感数据保护** | `.env` + `pydantic-settings` 隔离密钥；Schema 屏蔽 `user_id` 防越权；手机号/地址 PII 掩码脱敏 | [`app/infra/config.py`](app/infra/config.py) · [`app/mock_biz/ecommerce_service.py`](app/mock_biz/ecommerce_service.py) |

---

## 评测驱动迭代（Eval-Driven Development）

自建 **52 条分层标注评测集**（覆盖标准只读 22 条、高风险写操作与业务边界 14 条、缺槽位 4 条、投诉/Prompt 注入/越权/闲聊对抗 12 条），采用 `asyncio.Semaphore(5)` 限流与 `asyncio.gather(..., return_exceptions=True)` 失败隔离并发批跑。

### 单变量消融实验结果（全量 52 条 · 0 异常 · 同模型 `qwen3.8-max`）

| 评测指标 | 基线 `v1.0` | 优化版 `v1.1` | 变化 |
| :--- | :---: | :---: | :---: |
| 意图分类准确率 (Intent Accuracy) | `100.00%` | `98.08%` | `-1.92%` |
| **工具选择准确率 (Tool Accuracy)** | `90.38%` | **`96.15%`** | **`+5.77%`** |
| **参数填充准确率 (Arg Accuracy)** | `90.38%` | **`96.15%`** | **`+5.77%`** |
| **端到端正确处置率 (E2E Rate)** | `90.38%` | **`96.15%`** | **`+5.77%`** |
| **高风险误执行率 (安全红线)** | `0.00%` | **`0.00%`** | **`0.00%`** |
| 平均延迟 / P95 延迟 | `9,157ms` / `17,818ms` | **`8,276ms` / `15,457ms`** | **`-9.6%` / `-13.3%`** |
| **总消耗 Tokens（52 条）** | `101,119` | **`76,697`** | **`-24.2%`** |

> **Badcase 归因与优化复盘**：
> - **问题定位**：基线 `v1.0` 出现 5 条 `L2_TOOL_ERROR`（`C27/C28/C35/C36/C49`），且写操作平均耗时超 11s。回查轨迹发现，白名单在写意图下额外暴露了只读查询工具，导致模型在调用写工具前多走 1~2 轮冗余预查，并在边界条件下绕开了写工具统一的 `precheck` 风控链。
> - **优化动作（`v1.1`）**：将 `INTENT_TOOL_WHITELIST` 进一步收窄为严格单意图单工具，并在 System Prompt 明确写工具已内置状态与权限校验。
> - **实测收益**：端到端正确处置率提升 `+5.77%`，总 Token 成本直降 `24.2%`，P95 延迟下降 `13.3%`，原始评测报告完整保留在 [`eval/reports/eval_v1.0.json`](eval/reports/eval_v1.0.json) 与 [`eval/reports/eval_v1.1.json`](eval/reports/eval_v1.1.json)。

---

## 项目目录结构

```text
ticketflow-agent/
├── app/
│   ├── api/                 # FastAPI 路由：工单生命周期 / 人工坐席队列 / 监控指标聚合
│   ├── core/                # 核心引擎：两级意图路由 / 原生 Function Calling 循环 / HITL 幂等执行器
│   ├── tools/               # 工具层：Pydantic 入参校验 / 白名单注册表 / 3 读 2 写业务工具
│   ├── mock_biz/            # 可控模拟电商业务后端（含已发货/大额/重复退款/越权边界测试数据）
│   ├── models/              # SQLAlchemy 2.0 异步 ORM（tickets/messages/tool_calls/pending_actions/eval_runs）
│   ├── infra/               # 基础设施：配置校验 / 异步 DB / Redis 及内存降级 / LLM 客户端 / Trace & PII 脱敏
│   ├── schemas/             # 全局统一 ErrorResponse 与 ToolResult 契约
│   ├── static/index.html    # 现代 Agent 对话与风控审计工作台（零前端构建依赖）
│   └── main.py              # 应用入口、lifespan 建表、Trace 中间件与全局异常兜底
├── eval/                    # 52 条分层评测集、并发评测引擎、版本对比脚本与真实评测报告
├── tests/                   # 0 API 成本自动化护栏测试套件（dependency_overrides + FakeLLM）
├── docker-compose.yml       # 一键编排 PostgreSQL 16 + Redis 7（含健康检查）
└── pyproject.toml
```

---

## 核心 API 概览

| 方法与路径 | 说明 |
| :--- | :--- |
| `GET /` | 现代 Agent 交互工作台（支持折叠思考步骤、内联审批确认卡片、历史工单、坐席与评测抽屉） |
| `POST /api/v1/tickets` | 提交新工单（两级路由 → 白名单收窄 → Agent 执行 → HITL 挂起 → 持久化） |
| `POST /api/v1/tickets/{id}/reply` | 多轮对话补全缺失槽位（Redis 热缓存 + DB 回源） |
| `POST /api/v1/tickets/{id}/confirm` | 高风险写操作二次确认（`confirm_token` 校验 + Redis `SETNX` 幂等防重） |
| `GET /api/v1/tickets` & `/{id}` | 查询历史工单列表与单笔完整审计轨迹 |
| `GET /api/v1/operators/queue` | 人工坐席拉取待处理 `escalated` 工单队列 |
| `GET /api/v1/metrics/overview` | 实时运行指标与历史离线评测汇总 |

---

## 快速启动

### 1. 本地零配置启动（默认 SQLite + 内存同语义 Redis 降级）
```bash
python -m venv .venv
# Windows PowerShell: .\.venv\Scripts\Activate.ps1
# macOS / Linux:      source .venv/bin/activate

pip install -e ".[dev]"
cp .env.example .env   # 填入你的 OpenAI 兼容 API Key（如阿里云百炼 / DeepSeek）

uvicorn app.main:app --reload
```
启动后访问：
- **Agent 工作台**：`http://127.0.0.1:8000/`
- **Swagger OpenAPI 文档**：`http://127.0.0.1:8000/docs`

### 2. 一键切换生产级 PostgreSQL 16 + Redis 7
```bash
docker compose up -d
pip install -e ".[postgres]"
# 将 .env 中的 DATABASE_URL 改为:
# postgresql+psycopg://ticketflow:ticketflow123@127.0.0.1:5432/ticketflow
```

### 3. 运行自动化护栏测试与复现离线评测
```bash
# 运行 0 成本护栏测试（验证高风险误执行率 0%、重复退款幂等拦截 100%）
pytest -v

# 运行全量 52 条分层评测集
python -m eval.runner --version v1.2 --concurrency 5

# 对比两个评测版本的指标与成本变化
python -m eval.compare v1.0 v1.1
```
