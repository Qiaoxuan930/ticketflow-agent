"""
FastAPI 应用主入口（app/main.py）

Day 3 完整版：
1. lifespan 自动初始化数据库表（5 张生产表）。
2. 全链路 trace_id 中间件 + 统一结构化异常处理器 ErrorResponse。
3. 挂载工单、人工坐席、监控大盘路由，以及零依赖轻量可视化工作台（GET /）。
"""

from contextlib import asynccontextmanager
from pathlib import Path
from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse
from loguru import logger
from pydantic import BaseModel, Field

from app.api.metrics import router as metrics_router
from app.api.operators import router as operators_router
from app.api.tickets import router as tickets_router
from app.infra.config import Settings, get_settings
from app.infra.database import init_db
from app.infra.llm_client import LLMClient, LLMResponse, get_llm_client
from app.infra.observability import generate_trace_id, get_trace_id, set_trace_id
from app.schemas.common import ErrorResponse

settings = get_settings()
STATIC_INDEX = Path(__file__).resolve().parent / "static" / "index.html"


@asynccontextmanager
async def lifespan(_: FastAPI):
    await init_db()
    logger.info("Database initialized successfully.")
    yield


app = FastAPI(
    title=settings.app_name,
    version="1.0.0",
    description="高可靠行动型 AI 工单自动处理系统（TicketFlow Agent）",
    lifespan=lifespan,
)


@app.middleware("http")
async def trace_id_middleware(request: Request, call_next):
    trace_id = request.headers.get("X-Trace-Id") or generate_trace_id()
    set_trace_id(trace_id)
    response = await call_next(request)
    response.headers["X-Trace-Id"] = trace_id
    return response


@app.exception_handler(Exception)
async def global_exception_handler(request: Request, exc: Exception) -> JSONResponse:
    trace_id = get_trace_id()
    logger.exception("[trace={}] Unhandled exception on {}", trace_id, request.url.path)
    payload = ErrorResponse(
        error_code="INTERNAL_SERVER_ERROR",
        message="服务内部处理异常，请联系管理员并提供 trace_id",
        trace_id=trace_id,
    )
    return JSONResponse(status_code=500, content=payload.model_dump())


app.include_router(tickets_router)
app.include_router(operators_router)
app.include_router(metrics_router)


@app.get("/", include_in_schema=False)
async def workbench_ui():
    """轻量级 AI 工单与护栏审计可视化工作台"""
    return FileResponse(STATIC_INDEX)


class PingRequest(BaseModel):
    prompt: str = Field(
        default="你好，请用一句话介绍你是谁",
        min_length=1,
        max_length=500,
        description="发送给大模型的测试文本",
    )
    temperature: float = Field(default=0.2, ge=0.0, le=1.5, description="采样温度")


@app.get("/health", tags=["system"])
async def health_check(
    cfg: Settings = Depends(get_settings),
) -> dict[str, str]:
    return {
        "status": "ok",
        "app": cfg.app_name,
        "env": cfg.app_env,
        "model": cfg.llm_model,
    }


@app.post("/api/v1/llm/ping", response_model=LLMResponse, tags=["debug"])
async def llm_ping(
    req: PingRequest,
    llm: LLMClient = Depends(get_llm_client),
) -> LLMResponse:
    messages = [
        {"role": "system", "content": "你是一个简洁、专业的电商售后工单助手。"},
        {"role": "user", "content": req.prompt},
    ]
    try:
        return await llm.chat_completion(messages=messages, temperature=req.temperature)
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"上游 LLM API 调用失败: {exc}") from exc
