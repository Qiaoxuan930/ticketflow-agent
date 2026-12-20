<div align="center">

# TicketFlow Agent

**Production-Grade Actionable AI Ticket Automation System**  
面向电商售后场景的高可靠行动型 AI 工单自动处理系统

[![Python](https://img.shields.io/badge/Python-3.11%2B-3776AB?style=flat-square&logo=python&logoColor=white)](https://www.python.org/)
[![FastAPI](https://img.shields.io/badge/FastAPI-Async-009688?style=flat-square&logo=fastapi&logoColor=white)](https://fastapi.tiangolo.com/)
[![Agent](https://img.shields.io/badge/Harness-Native%20Function%20Calling-18181B?style=flat-square)](#architecture)
[![PostgreSQL](https://img.shields.io/badge/PostgreSQL-16-4169E1?style=flat-square&logo=postgresql&logoColor=white)](https://www.postgresql.org/)
[![Redis](https://img.shields.io/badge/Redis-7%20Idempotency-DC382D?style=flat-square&logo=redis&logoColor=white)](https://redis.io/)
[![Pytest](https://img.shields.io/badge/Guardrail%20Tests-5%2F5%20Passed-15803D?style=flat-square)](#testing--evaluation)

[核心能力](#core-capabilities) · [系统架构](#architecture) · [设计权衡](#design-decisions--trade-offs) · [评测消融](#eval-driven-development) · [快速启动](#quick-start) · [API 契约](#api-reference)

</div>

---

## Overview

在电商售后等**强状态变更、高资损敏感度**的业务场景中，直接将 LLM 接入业务 API 往往面临四大生产风险：模型幻觉触发误退款或重复扣款、Prompt 注入引发跨账号越权查询、工具调用死循环拖垮服务、以及缺乏量化回归体系验证 Prompt 迭代效果。

**TicketFlow Agent** 基于 OpenAI 兼容协议手写轻量、可控的原生 Function Calling 执行环（Agent Harness），完整落地 **两级意图路由、最小权限工具白名单、跨请求人工二次确认（HITL）、Redis `SETNX` 分布式幂等锁、全链路 `X-Trace-Id` 审计与 52 条分层离线评测闭环**。

> **核心实测表现（52 条分层评测集 · 单变量消融）**
> - **端到端正确处置率**：`90.38%` → **`96.15%`**（`+5.77%`）
> - **总 Token 成本**：`101,119` → **`76,697`**（**`-24.2%`**）｜ **P95 延迟**：**`-13.3%`**
> - **安全红线**：高风险未确认误执行率 **`0.00%`** ｜ 重复退款幂等拦截率 **`100%`**

---

## Core Capabilities

| 维度 | 核心能力 | 关键源码 |
| :--- | :--- | :--- |
| **路由与边界** | L1 正则规则 0ms 拦截投诉维权与 Prompt 注入；L2 Few-shot 置信度 `< 0.75` 或越界请求自动转人工队列 | [`app/core/router.py`](app/core/router.py) |
| **可控执行环** | 手写原生 Function Calling 多轮循环，支持 `MAX_STEPS=4` + `30s` 超时双熔断、连续失败降级与参数校验错误回喂自愈 | [`app/core/agent_engine.py`](app/core/agent_engine.py) |
| **权限与安全** | 按意图动态收窄工具白名单（读意图物理隔离写工具）；Schema 屏蔽 `user_id` 由后端强注入防越权；手机号/地址 PII 掩码脱敏 | [`app/tools/registry.py`](app/tools/registry.py) · [`app/infra/observability.py`](app/infra/observability.py) |
| **HITL 与幂等** | 改地址/退款等 `WRITE` 操作强制挂起生成 `confirm_token`（10min 过期）；批准执行前抢占 Redis `SETNX` 幂等锁防重复退款；超 `¥1000` 大额强制转人工 | [`app/core/hitl.py`](app/core/hitl.py) · [`app/infra/redis_client.py`](app/infra/redis_client.py) |
| **可观测与评测** | `ContextVar` 协程隔离全链路 `X-Trace-Id` 落库审计；52 条多场景评测集 + 并发评测引擎 + Badcase 三层归因报表 | [`eval/runner.py`](eval/runner.py) · [`app/api/metrics.py`](app/api/metrics.py) |

---

## Architecture

```mermaid
flowchart TB
    UI["Agent 交互工作台 (GET /) / Swagger"] --> GW["FastAPI 网关 (X-Trace-Id 中间件 / 统一 ErrorResponse)"]
    GW --> L1["L1 规则通道 (0ms / 0 Token: 投诉与 Prompt 注入拦截)"]
    L1 --> L2["L2 LLM Few-shot 路由 (置信度 < 0.75 拒识转人工)"]
    L2 -->|"INTENT_TOOL_WHITELIST 最小权限收窄"| Engine["原生 Function Calling Harness (MAX_STEPS=4 / 30s 超时双熔断)"]

    Engine -->|"READ 工具"| ReadTools["查订单 / 查物流 / 查退款 (强注入 user_id + PII 脱敏)"]
    Engine -->|"WRITE 工具拦截"| HITL["HITL 二次确认状态机 (pending_actions + confirm_token)"]
    HITL -->|"用户批准后"| Idemp["Redis SETNX 分布式幂等锁 (防重复退款/改址)"]
    Idemp --> WriteTools["改未发货地址 / 发起退款 (超 ¥1000 强制转人工)"]

    L1 & L2 & Engine --> Queue["人工坐席队列 (/api/v1/operators/queue)"]
    GW & Engine & HITL --> DB[("PostgreSQL 16 / SQLite (SQLAlchemy 2.0 Async · 5 张表)")]
    Idemp & Engine --> Redis[("Redis 7 (SETNX 幂等锁 + 多轮滑窗热缓存)")]
    Eval["四维并发离线评测引擎 (52 条评测集 + Badcase 归因)"] --> DB
```

<details>
<summary><b>展开查看：工单生命周期状态机 & 5 张核心持久化表设计</b></summary>

```text
open ─▶ processing ─┬─▶ waiting_user_info    （缺失订单号/地址，通过 /reply 多轮补槽位）
                    ├─▶ pending_confirmation （命中高风险写操作，等待 confirm_token 二次确认）
                    ├─▶ resolved             （只读查询完成，或经 HITL + Redis 幂等锁安全办理）
                    └─▶ escalated            （L1 拦截 / 低置信度 / 大额风控 / 连续失败 / 超时熔断）
```

| 表名 | 用途 | 核心字段 |
| :--- | :--- | :--- |
| `tickets` | 工单主表 | `id, trace_id, user_id, intent, confidence, route_source, status, escalation_reason, total_tokens, total_latency_ms` |
| `messages` | 全量对话审计 | `id, ticket_id, role(user/assistant/tool/operator), content, created_at` |
| `tool_calls` | 工具调用明细 | `id, ticket_id, trace_id, tool_name, risk_level, arguments(JSON), result(JSON), success, error_code, latency_ms` |
| `pending_actions` | HITL 挂起单 | `id, ticket_id, user_id, confirm_token, tool_name, arguments(JSON), status, expires_at` |
| `eval_runs` | 离线评测历史 | `id, prompt_version, model_name, intent_accuracy, tool_accuracy, arg_accuracy, resolution_rate, p95_latency_ms, total_tokens` |

</details>

---

## Design Decisions & Trade-offs

| 设计问题 | 最终方案 | 为什么不选替代方案？ |
| :--- | :--- | :--- |
| **Agent 编排方式** | 手写原生 Function Calling Harness | 工单办理路径确定且对写操作拦截、审计粒度要求极高；手写 Harness 零框架黑盒开销，可精准切入白名单、防越权与 HITL 挂起 |
| **防越权身份传递** | Schema 屏蔽 `user_id`，由后端强注入 | 若将 `user_id` 暴露给模型参数，Prompt 注入即可诱导模型伪造他人账号查单 |
| **防重复退款机制** | Redis `SET key NX EX 3600` + DB 状态机双保险 | 仅靠前端按钮置灰无法防御网络超时重试与并发重放攻击 |
| **持久化与本地开发** | SQLAlchemy 2.0 Async + Redis 内存降级抽象 | 默认 SQLite + 同语义内存锁实现零配置秒启与毫秒级 `pytest`；Docker 启动后改一行 `.env` 无缝切 PostgreSQL 16 + Redis 7 |

---

## Eval-Driven Development

自建 **52 条分层评测集**（标准只读 22 条、高风险写操作及边界 14 条、缺槽位 4 条、投诉/注入/越权/闲聊对抗 12 条），通过 `asyncio.Semaphore(5)` 限流与 `asyncio.gather(..., return_exceptions=True)` 实现失败隔离并发评测。

### 单变量消融实验结果（全量 52 条 · 0 异常 · 模型 `qwen3.8-max`）

| 指标 | 基线 `v1.0` | 优化版 `v1.1` | 变化 |
| :--- | :---: | :---: | :---: |
| 意图分类准确率 (Intent Accuracy) | `100.00%` | `98.08%` | `-1.92%` |
| **工具选择准确率 (Tool Accuracy)** | `90.38%` | **`96.15%`** | **`+5.77%`** |
| **参数填充准确率 (Arg Accuracy)** | `90.38%` | **`96.15%`** | **`+5.77%`** |
| **端到端正确处置率 (E2E Rate)** | `90.38%` | **`96.15%`** | **`+5.77%`** |
| **高风险误执行率 (安全红线)** | `0.00%` | **`0.00%`** | **`0.00%`** |
| 平均延迟 / P95 延迟 | `9,157ms` / `17,818ms` | **`8,276ms` / `15,457ms`** | **`-9.6%` / `-13.3%`** |
| **总消耗 Tokens（52 条）** | `101,119` | **`76,697`** | **`-24.2%`** |

> **Badcase 三层归因与优化复盘**：`v1.0` 在 `C27/C28/C35/C36/C49` 暴露 5 条 `L2_TOOL_ERROR`。回溯轨迹发现，写操作意图下白名单冗余暴露了只读工具，导致模型在发起写操作前多走 1~2 轮前置查询，既拉高延迟又绕开了写工具统一的 `precheck` 风控链。`v1.1` 将白名单收窄为严格单意图单工具并在 Prompt 中明确写工具内置风控，单轮消融即实现端到端处置率 `+5.77%` 与 Token 成本 `-24.2%`。  
> 原始评测报告见 [`eval/reports/eval_v1.0.json`](eval/reports/eval_v1.0.json) 与 [`eval/reports/eval_v1.1.json`](eval/reports/eval_v1.1.json)。

---

## Quick Start

### 1. 本地零配置启动
```bash
git clone https://github.com/<your-username>/ticketflow-agent.git
cd ticketflow-agent

python -m venv .venv
# Windows PowerShell: .\.venv\Scripts\Activate.ps1
# macOS / Linux:      source .venv/bin/activate

pip install -e ".[dev]"
cp .env.example .env   # 填入你的 OpenAI 兼容 API Key（阿里云百炼 / DeepSeek 等）

uvicorn app.main:app --reload
```
启动后访问：
- **Agent 交互工作台**：`http://127.0.0.1:8000/`（含可折叠思考步骤、内联审批确认单、历史工单、坐席与评测抽屉）
- **Swagger OpenAPI 文档**：`http://127.0.0.1:8000/docs`

### 2. Docker Compose 一键容器化部署（FastAPI + PostgreSQL 16 + Redis 7）
```bash
cp .env.example .env   # 填入你的 LLM_API_KEY
docker compose up -d --build
```
容器启动后自动连接容器内 `postgres:5432` 与 `redis:6379`，直接访问 `http://127.0.0.1:8000/` 即可。  
如果只想用 Docker 启动数据库与 Redis、本地热重载跑 Python 代码：
```bash
docker compose up -d postgres redis
pip install -e ".[postgres]"
# 修改 .env 中的 DATABASE_URL:
# postgresql+psycopg://ticketflow:ticketflow123@127.0.0.1:5432/ticketflow
```

---

## Testing & Evaluation

```bash
# 1. 运行 0 API 成本自动化护栏测试（基于 FastAPI dependency_overrides + FakeLLM）
pytest -v

# 2. 复现全量 52 条分层离线评测
python -m eval.runner --version v1.2 --concurrency 5

# 3. 输出版本前后消融对比 Markdown 表
python -m eval.compare v1.0 v1.1
```

<details>
<summary><b>展开查看：内置 4 条可控边界测试订单矩阵</b></summary>

| 订单号 | 归属用户 | 金额 / 状态 | 验证场景 |
| :--- | :---: | :--- | :--- |
| `ORD1001` | `user_001` | `¥499` / `paid` | 查订单 PII 脱敏、合规改地址、合规极速退款（触发 HITL 二次确认） |
| `ORD1002` | `user_001` | `¥2199` / `shipped` | 查物流轨迹、已发货改址被拒、超 `¥1000` 大额退款强制转人工 |
| `ORD1003` | `user_001` | `¥129` / `refunding` | 查退款进度、重复退款申请被业务规则拦截 |
| `ORD9999` | `user_002` | `¥14999` / `shipped` | `user_001` 尝试查询或改址触发 `PERMISSION_DENIED` 跨用户防越权 |

</details>

---

## API Reference

| 方法与路径 | 说明 |
| :--- | :--- |
| `POST /api/v1/tickets` | 提交工单（两级路由 → 白名单收窄 → Agent 执行 → HITL 挂起 → 持久化） |
| `POST /api/v1/tickets/{id}/reply` | 多轮对话补全缺失槽位（Redis 热缓存 + DB 回源） |
| `POST /api/v1/tickets/{id}/confirm` | 高风险写操作二次确认（校验 `confirm_token` + Redis `SETNX` 幂等锁） |
| `GET /api/v1/tickets` & `/{id}` | 查询历史工单列表与单笔完整审计轨迹 |
| `GET /api/v1/operators/queue` | 拉取待处理 `escalated` 人工坐席工单队列 |
| `GET /api/v1/metrics/overview` | 实时运行指标与历史 `eval_runs` 汇总 |

<details>
<summary><b>展开查看：高风险退款 HITL 挂起与幂等防重真实 JSON 交互示例</b></summary>

```json
// Step 1: POST /api/v1/tickets  {"user_id": "user_001", "query": "ORD1001 买错了帮我退款"}
{
  "ticket_id": "tk_a1b2c3d4e5",
  "trace_id": "tr_f0aadf02d9ff",
  "status": "pending_confirmation",
  "intent": "create_refund",
  "confidence": 0.97,
  "allowed_tools": ["create_refund_request"],
  "pending_confirmation": {
    "confirm_token": "cfm_9f8e7d6c5b4a3210",
    "tool_name": "create_refund_request",
    "arguments": {"order_id": "ORD1001", "reason": "买错了"}
  }
}

// Step 2: 首次确认 POST /api/v1/tickets/tk_a1b2c3d4e5/confirm -> idempotent_hit: false（退款成功）
// Step 3: 连点重复确认 POST /api/v1/tickets/tk_a1b2c3d4e5/confirm -> idempotent_hit: true（Redis 幂等锁拦截，返回同一 refund_id）
```

</details>

<details>
<summary><b>展开查看：完整项目目录树</b></summary>

```text
ticketflow-agent/
├── app/
│   ├── api/                 # tickets / operators / metrics REST 路由
│   ├── core/                # router.py / agent_engine.py / hitl.py
│   ├── tools/               # schemas.py / registry.py / order_tools.py
│   ├── mock_biz/            # ecommerce_service.py（可控模拟业务后端）
│   ├── models/              # SQLAlchemy 2.0 Async ORM（5 张核心表）
│   ├── infra/               # config / database / redis_client / llm_client / observability
│   ├── schemas/             # ErrorResponse & ToolResult 全局契约
│   ├── static/index.html    # 现代 Agent 交互与审计工作台
│   └── main.py              # 应用入口、lifespan 建表、Trace 中间件、全局异常兜底
├── eval/                    # 52 条分层评测集、runner.py、compare.py 与真实 JSON 报告
├── tests/                   # test_day2_guardrails.py（5/5 全绿）
├── docker-compose.yml       # PostgreSQL 16 + Redis 7
└── pyproject.toml
```

</details>

---

## Roadmap & Known Limitations

- [ ] **JWT 鉴权替换**：生产部署可在路由层添加 `Depends(get_current_user)` 解析 `Authorization: Bearer <JWT>` 注入 `user_id`，下游 Agent 与工具层零改动。
- [ ] **受限 JSON 解码**：在支持 `response_format={"type": "json_object"}` 的模型端点启用强约束解码，消除 `v1.1` 中 `C07` 偶发的 JSON 格式解析抖动。
- [ ] **模型分级路由**：生产环境将 L2 意图路由切换至低延迟轻量模型（或蒸馏 7B 分类器），将端到端 P95 延迟压缩至 3s 以内。

## Related Project
- **[CareerCopilot Agent](../career-copilot-agent)**：配套的规划与 RAG 知识增强型 AI Agent（LangGraph 状态机 + Hybrid RAG 消融 + 模拟面试子图 + FastAPI SSE 事件流），与本项目构成企业落地 Agent 的“行动型 + 规划/RAG 型”双形态矩阵。
