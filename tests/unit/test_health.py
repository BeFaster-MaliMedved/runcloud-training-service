from __future__ import annotations

from collections.abc import Callable

from fastapi.testclient import TestClient

from app.core.config import Settings
from app.main import create_app

SettingsFactory = Callable[..., Settings]


def test_liveness_succeeds_without_database(client: TestClient) -> None:
    response = client.get("/health/live")

    assert response.status_code == 200
    assert response.json() == {"status": "ok", "service": "training-service"}


def test_readiness_reports_unavailable_database(client: TestClient) -> None:
    response = client.get("/health/ready")

    assert response.status_code == 503
    body = response.json()
    assert body["status"] == "unavailable"
    assert body["service"] == "training-service"
    assert body["checks"]["database"]["status"] == "down"
    assert body["checks"]["database"]["error"] == "database connection failed"


def test_service_info(client: TestClient) -> None:
    response = client.get("/")

    assert response.status_code == 200
    assert response.json() == {
        "service": "training-service",
        "name": "Training Plan Service",
        "version": "0.1.0",
        "environment": "test",
        "docs_url": "/docs",
    }


def test_openapi_docs_are_served(client: TestClient) -> None:
    assert client.get("/docs").status_code == 200
    schema = client.get("/openapi.json").json()
    assert {"/", "/health/live", "/health/ready"} <= set(schema["paths"])


def test_gateway_prefix_works_directly_and_through_the_prefix(
    make_settings: SettingsFactory,
) -> None:
    # Simulates uvicorn started with UVICORN_ROOT_PATH=/api/training behind Kong.
    with TestClient(create_app(make_settings()), root_path="/api/training") as client:
        # Kong strips the prefix before forwarding, so routes are matched without it.
        assert client.get("/health/live").status_code == 200
        # The docs page references the prefixed OpenAPI URL, which must also resolve.
        assert "/api/training/openapi.json" in client.get("/docs").text
        assert client.get("/openapi.json").json()["servers"] == [{"url": "/api/training"}]
        assert client.get("/").json()["docs_url"] == "/api/training/docs"
