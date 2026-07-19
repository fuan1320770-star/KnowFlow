import pytest

from config import _load_secret_key


def test_load_secret_key_uses_explicit_value(monkeypatch):
    monkeypatch.setenv("FLASK_ENV", "production")
    monkeypatch.setenv("SECRET_KEY", "configured-secret")

    assert _load_secret_key() == "configured-secret"


def test_load_secret_key_allows_dev_fallback(monkeypatch):
    monkeypatch.setenv("FLASK_ENV", "development")
    monkeypatch.delenv("SECRET_KEY", raising=False)

    assert _load_secret_key() == "dev-only-change-me"


def test_load_secret_key_requires_value_in_production(monkeypatch):
    monkeypatch.setenv("FLASK_ENV", "production")
    monkeypatch.delenv("SECRET_KEY", raising=False)

    with pytest.raises(RuntimeError, match="SECRET_KEY must be set"):
        _load_secret_key()
