"""Shared pytest fixtures for backend suite isolation."""

import pytest

from app.core.rate_limit import rate_limiter


@pytest.fixture(autouse=True)
def reset_in_memory_rate_limiter():
    """Ensure accumulated HTTP requests from one test never trip rate limits in another."""
    rate_limiter.reset()
    yield
    rate_limiter.reset()
