from __future__ import annotations

import os
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from uuid import uuid4

# The app reads its configuration from the environment through the cached
# `get_settings()`, and `app.core.db` builds its engine at import time, so the
# test configuration must be in the environment before any `app` import.
# Only TEST_DATABASE_URL / TEST_REDIS_URL are honoured, never DATABASE_URL:
# the suite drops every table when it finishes, so it must not be pointed at a
# development database by accident.
os.environ["ENV"] = "test"
os.environ["DATABASE_URL"] = os.environ.get(
    "TEST_DATABASE_URL", "postgresql+asyncpg://pingboard:pingboard@localhost:5433/pingboard_test"
)
os.environ["REDIS_URL"] = os.environ.get("TEST_REDIS_URL", "redis://localhost:6380/1")
os.environ.setdefault("JWT_SECRET", "test-secret-key-that-is-at-least-32-chars-long")
# Relaxed so the suite is not throttled by its own requests.
os.environ["AUTH_RATE_LIMIT"] = "100000"
os.environ["PUBLIC_RATE_LIMIT"] = "100000"
os.environ["WRITE_RATE_LIMIT"] = "100000"

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from app.core.config import Settings, get_settings
from app.core.db import Base
from app.core.models_registry import __all__ as _  # noqa: F401 - registers models
from app.main import create_app
from app.monitors.partitions import create_partitions

get_settings.cache_clear()

# `create_all` builds the partitioned parent but no children, and an insert with
# no matching partition is an error.
PARTITION_DAYS_BACK = 35
PARTITION_DAYS_AHEAD = 7


@pytest.fixture(scope="session")
def test_settings() -> Settings:
    """Return the settings the app runs with during tests."""
    return get_settings()


@pytest.fixture(scope="session")
async def test_engine(test_settings: Settings) -> AsyncIterator[AsyncEngine]:
    """Create a test database engine with schema."""
    engine = create_async_engine(
        test_settings.database_url_str,
        echo=False,
        pool_pre_ping=True,
    )

    # Create all tables
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    today = datetime.now(UTC).date()
    async with AsyncSession(engine) as session:
        await create_partitions(
            session,
            start=today - timedelta(days=PARTITION_DAYS_BACK),
            end=today + timedelta(days=PARTITION_DAYS_AHEAD),
        )
        await session.commit()

    yield engine

    # Clean up
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)
    await engine.dispose()


@pytest.fixture
async def scratch_url(test_settings: Settings) -> AsyncIterator[str]:
    """An empty database of its own, for tests that must really commit.

    Partition DDL, lock contention between connections and migrations cannot be
    tested inside the rolled-back transaction `db_session` provides.
    """
    url = make_url(test_settings.database_url_str)
    name = f"{url.database}_{uuid4().hex[:12]}"
    admin = create_async_engine(url, isolation_level="AUTOCOMMIT")
    async with admin.connect() as conn:
        await conn.execute(text(f'CREATE DATABASE "{name}"'))
    try:
        yield url.set(database=name).render_as_string(hide_password=False)
    finally:
        async with admin.connect() as conn:
            await conn.execute(text(f'DROP DATABASE "{name}" WITH (FORCE)'))
        await admin.dispose()


@pytest.fixture
async def scratch_sessions(scratch_url: str) -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    """Independent committing sessions on a scratch schema with no partitions."""
    engine = create_async_engine(scratch_url)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    yield async_sessionmaker(engine, expire_on_commit=False)
    await engine.dispose()


@pytest.fixture
async def db_session(test_engine: AsyncEngine) -> AsyncIterator[AsyncSession]:
    """Provide a transactional database session for a test.

    Each test gets a fresh transaction that is rolled back at the end,
    ensuring complete isolation between tests.
    """
    async with test_engine.connect() as conn:
        # Begin a transaction
        trans = await conn.begin()
        # Create a session bound to this connection
        session_maker = async_sessionmaker(bind=conn, class_=AsyncSession, expire_on_commit=False)
        async with session_maker() as session:
            yield session
        # Rollback the transaction, cleaning up all changes
        await trans.rollback()


@pytest.fixture
async def client(db_session: AsyncSession) -> AsyncIterator[AsyncClient]:
    """Create an async test client with the database session overridden."""

    def override_get_db() -> AsyncIterator[AsyncSession]:
        yield db_session

    app = create_app()
    # We need to override the db dependency - let's check how it's done in the app

    from app.core.db import get_db

    app.dependency_overrides[get_db] = override_get_db

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as ac:
        yield ac

    app.dependency_overrides.clear()


@pytest.fixture
async def client_without_db() -> AsyncIterator[AsyncClient]:
    """Create an async test client without database override (for health checks)."""
    app = create_app()
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as ac:
        yield ac


# Helper fixtures for common test data
@pytest.fixture
def test_org_id() -> str:
    """Generate a test organization ID."""
    return str(uuid4())


@pytest.fixture
def test_user_email() -> str:
    """Generate a unique test user email."""
    return f"test_{uuid4().hex[:8]}@example.com"


@pytest.fixture
def test_user_password() -> str:
    """Return a test password."""
    return "TestPass123!"
