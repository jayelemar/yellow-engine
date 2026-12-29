from unittest.mock import AsyncMock, Mock, patch

from app.main import app
from fastapi.testclient import TestClient
from sqlalchemy.exc import OperationalError

client = TestClient(app, base_url="http://127.0.0.1:8000")


def test_health_check() -> None:
    response = client.get("/health")

    assert response.status_code == 200
    assert response.json() == {"status": "ok"}


def test_readiness_check() -> None:
    response = client.get("/ready")

    assert response.status_code == 200
    assert response.json() == {"status": "ready"}


def test_readiness_check_when_database_is_unavailable() -> None:
    connection_context = Mock()
    connection_context.__aenter__ = AsyncMock(
        side_effect=OperationalError(
            "SELECT 1",
            {},
            Exception("Database unavailable"),
        )
    )
    connection_context.__aexit__ = AsyncMock(return_value=False)

    mock_engine = Mock()
    mock_engine.connect.return_value = connection_context

    with patch("app.api.health.engine", mock_engine):
        response = client.get("/ready")

    assert response.status_code == 503
    assert response.json() == {"status": "not ready"}
