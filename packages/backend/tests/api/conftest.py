"""Fixtures that run the real API against an in-memory MongoDB."""

from collections.abc import AsyncIterator

import pytest
from beanie import PydanticObjectId, init_beanie
from httpx import ASGITransport, AsyncClient
from mongomock_motor import AsyncMongoMockClient

from pipelineiq.auth.tokens import create_session_token
from pipelineiq.config import get_settings
from pipelineiq.database import database_state
from pipelineiq.main import app
from pipelineiq.models import DOCUMENT_MODELS, User


@pytest.fixture
async def db() -> AsyncIterator[None]:
    client = AsyncMongoMockClient()
    await init_beanie(database=client["pipelineiq_test"], document_models=DOCUMENT_MODELS)
    database_state.ready = True
    yield
    database_state.ready = False


async def make_user(login: str = "octocat", github_id: int = 1) -> User:
    return await User(github_id=github_id, username=login, github_access_token="x").insert()


def client_for(user_id: PydanticObjectId | None) -> AsyncClient:
    cookies = {}
    if user_id is not None:
        cookies[get_settings().SESSION_COOKIE_NAME] = create_session_token(
            str(user_id), get_settings()
        )
    return AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test", cookies=cookies
    )
