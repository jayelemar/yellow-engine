from app.core.logging import redact_sensitive_data


def test_redacts_sensitive_fields() -> None:
    event_dict = {
        "event": "API request",
        "password": "super-secret",
        "api_key": "my-api-key",
        "authorization": "Bearer token-value",
        "user_id": "123",
    }

    result = redact_sensitive_data(None, "info", event_dict)

    assert result["password"] == "[REDACTED]"
    assert result["api_key"] == "[REDACTED]"
    assert result["authorization"] == "[REDACTED]"
    assert result["user_id"] == "123"


def test_redacts_sensitive_values_inside_messages() -> None:
    event_dict = {
        "event": "Connection failed: password=my-secret database unavailable",
    }

    result = redact_sensitive_data(None, "error", event_dict)

    assert "my-secret" not in result["event"]
    assert "password=[REDACTED]" in result["event"]


def test_preserves_non_sensitive_fields() -> None:
    event_dict = {
        "event": "Application started",
        "environment": "development",
    }

    result = redact_sensitive_data(None, "info", event_dict)

    assert result["event"] == "Application started"
    assert result["environment"] == "development"
