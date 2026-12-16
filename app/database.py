"""
数据库连接模块
SQLite 异步连接配置和会话管理
"""
from sqlalchemy import event, text
from sqlalchemy.ext.asyncio import create_async_engine, AsyncSession, async_sessionmaker
from sqlalchemy.orm import declarative_base
from anyio import CancelScope
import hashlib
import logging
import time
from app.config import settings

# Keep a reusable idle pool, but do not cap concurrently checked-out
# connections. Transaction lifetimes and write serialization still matter.
_is_sqlite = settings.database_url.startswith("sqlite")

if _is_sqlite:
    _engine_kwargs = dict(
        connect_args={"timeout": 60},
        pool_size=5,
        max_overflow=-1,
        pool_recycle=3600,
        pool_pre_ping=True,
    )
else:
    _engine_kwargs = dict(
        pool_size=50,
        max_overflow=-1,
        pool_recycle=3600,
        pool_pre_ping=True,
    )

# 创建异步引擎
engine = create_async_engine(
    settings.database_url,
    echo=settings.database_echo,  # 控制是否打印 SQL
    future=True,
    **_engine_kwargs,
)


@event.listens_for(engine.sync_engine, "before_cursor_execute")
def _sql_started(_conn, _cursor, _statement, _parameters, context, _executemany):
    context._performance_started = time.perf_counter()


@event.listens_for(engine.sync_engine, "after_cursor_execute")
def _sql_finished(_conn, _cursor, statement, _parameters, context, _executemany):
    elapsed_ms = (time.perf_counter() - context._performance_started) * 1000
    if elapsed_ms >= 250:
        # Never log SQL text or parameters: both may contain card codes or PII.
        query_id = hashlib.sha256(statement.encode("utf-8")).hexdigest()[:16]
        logging.getLogger("app.performance").warning(
            "slow_sql query_id=%s duration_ms=%.1f", query_id, elapsed_ms)


if _is_sqlite:
    @event.listens_for(engine.sync_engine, "connect")
    def _configure_sqlite_connection(dbapi_connection, _connection_record):
        cursor = dbapi_connection.cursor()
        try:
            cursor.execute("PRAGMA foreign_keys=ON")
            cursor.execute("PRAGMA busy_timeout=60000")
        finally:
            cursor.close()

# 创建异步会话工厂
AsyncSessionLocal = async_sessionmaker(
    engine,
    class_=AsyncSession,
    expire_on_commit=False,
    autocommit=False,
    autoflush=False
)

# 创建 Base 类
Base = declarative_base()


async def get_db() -> AsyncSession:
    """
    获取数据库会话
    用于 FastAPI 依赖注入
    """
    session = AsyncSessionLocal()
    try:
        yield session
    finally:
        # Client disconnects can cancel the entire ASGI scope. Finish releasing
        # its connection once instead of interrupting rollback/close midway.
        with CancelScope(shield=True):
            await session.close()


async def init_db():
    """
    初始化数据库
    创建所有表
    """
    async with engine.begin() as conn:
        await conn.execute(text("PRAGMA journal_mode=WAL"))
        await conn.run_sync(Base.metadata.create_all)


async def close_db():
    """
    关闭数据库连接
    """
    await engine.dispose()
