from typing import Annotated
from unittest.mock import AsyncMock

from fastapi import Depends
from fastapi import FastAPI
from httpx import ASGITransport
from httpx import AsyncClient

from src.database.repository import BookingRepository
from src.services.booking import BookingService


async def test_shared_transaction_is_committed_before_http_response(monkeypatch):
    session = AsyncMock()
    context = AsyncMock()
    context.__aenter__.return_value = session
    monkeypatch.setattr('src.database.connection.AsyncSessionLocal', lambda: context)
    app = FastAPI()
    app.state.redis = AsyncMock()

    @app.get('/probe')
    async def probe(repository: Annotated[BookingRepository, Depends()], service: Annotated[BookingService, Depends()]):
        assert repository._session is service._session is session  # noqa: SLF001
        return {'ok': True}

    async def checked_app(scope, receive, send):
        async def checked_send(message):
            if message['type'] == 'http.response.start' and message['status'] < 400:
                session.commit.assert_awaited_once()
            await send(message)

        await app(scope, receive, checked_send)

    async with AsyncClient(transport=ASGITransport(app=checked_app), base_url='http://test') as client:
        response = await client.get('/probe')
    assert response.status_code == 200
    session.close.assert_awaited_once()
