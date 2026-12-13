"""make_engine: the pool settings for Neon (pre-ping, recycle) and the URL query kept.

No database is needed: ``create_engine`` does not connect. The URL is synthetic.
"""

from __future__ import annotations

from app.db.engine import POOL_RECYCLE_SECONDS, make_engine
from app.settings import load_settings

NEON_URL = (
    "postgresql://esim:synthetic-password@ep-example-123456.eu-central-1.aws.neon.invalid"
    "/neondb?sslmode=require&channel_binding=require"
)


def _neon_engine_url() -> str:
    settings = load_settings({"DATABASE_URL": NEON_URL})
    assert settings.database_url is not None
    return settings.database_url.reveal()


def test_neon_url_reaches_the_driver_with_its_query() -> None:
    engine = make_engine(_neon_engine_url())
    try:
        assert engine.url.drivername == "postgresql+psycopg"
        assert dict(engine.url.query) == {"sslmode": "require", "channel_binding": "require"}
        _, connect_kwargs = engine.dialect.create_connect_args(engine.url)
        assert connect_kwargs["sslmode"] == "require"
        assert connect_kwargs["channel_binding"] == "require"
    finally:
        engine.dispose()


def test_pool_pings_and_recycles_connections() -> None:
    """Neon suspends idle compute, so pooled connections can be dead when taken."""
    assert POOL_RECYCLE_SECONDS == 300
    engine = make_engine(_neon_engine_url())
    try:
        assert engine.pool._pre_ping is True
        assert engine.pool._recycle == POOL_RECYCLE_SECONDS
    finally:
        engine.dispose()


def test_defaults_can_be_overridden() -> None:
    """migrations/env.py passes pool_pre_ping=False (one fresh connection per run)."""
    engine = make_engine(_neon_engine_url(), pool_pre_ping=False)
    try:
        assert engine.pool._pre_ping is False
        assert engine.pool._recycle == POOL_RECYCLE_SECONDS
    finally:
        engine.dispose()
