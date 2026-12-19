"""
数据库异步连接与会话管理（app/infra/database.py）

架构亮点（依赖倒置）：
- 使用 SQLAlchemy 2.0 AsyncEngine，业务代码完全与底层数据库解耦。
- 默认 SQLite (aiosqlite) 零配置秒启；改一行 .env 的 DATABASE_URL 即可无缝切 PostgreSQL 16。
"""

from collections.abc import AsyncGenerator
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.orm import DeclarativeBase

from app.infra.config import get_settings


class Base(DeclarativeBase):
    """所有 ORM 表模型的基类"""


_settings = get_settings()
engine = create_async_engine(
    _settings.database_url,
    echo=False,
    pool_pre_ping=True,
)
AsyncSessionLocal = async_sessionmaker(
    bind=engine,
    class_=AsyncSession,
    expire_on_commit=False,
)


async def init_db() -> None:
    """应用启动时自动建表（生产环境后续可用 Alembic 管理迁移）"""
    # 确保所有模型已注册到 Base.metadata
    from app.models import ticket  # noqa: F401

    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)


async def get_db_session() -> AsyncGenerator[AsyncSession, None]:
    """FastAPI 带 yield 的依赖注入：请求结束自动归还/关闭连接，绝不泄露"""
    async with AsyncSessionLocal() as session:
        yield session
