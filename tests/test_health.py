from fastapi.testclient import TestClient

from kp_analyst.app import app


def test_health_ok() -> None:
    response = TestClient(app).get("/health")
    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "ok"
    assert body["provider"] == "deepseek"


def test_health_does_not_leak_key(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    fake = "sk-test-secret-value-1234567890"
    monkeypatch.setenv("DEEPSEEK_API_KEY", fake)
    response = TestClient(app).get("/health")
    assert response.json()["llm_key_present"] is True
    assert fake not in response.text
