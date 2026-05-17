"""Tests for the FastAPI interface (app re-export)."""

import pytest
from fastapi.testclient import TestClient

from interfaces.api.app import app


@pytest.fixture
def client(monkeypatch: pytest.MonkeyPatch) -> TestClient:
    monkeypatch.setenv("API_KEY", "test-api-key")
    return TestClient(app)


def test_app_imports() -> None:
    assert app.title == "DevOps Agent"


def test_api_health_with_key(client: TestClient) -> None:
    response = client.get("/api/health", headers={"X-Api-Key": "test-api-key"})
    assert response.status_code == 200
    assert "status" in response.json()
