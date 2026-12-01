from fastapi.testclient import TestClient

from main import app

# TestClient calls the app directly in-process: no server needs to be running.
client = TestClient(app)


def test_health_returns_ok() -> None:
    response = client.get("/api/health")
    assert response.status_code == 200
    assert response.json() == {"ok": True}


def test_home_renders_html() -> None:
    response = client.get("/")
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/html")
    assert "Lead Triage" in response.text
