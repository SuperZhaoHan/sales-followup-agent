from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from app.core.config import load_config
from app.core.errors import ConfigurationError
from app.main import create_app


def test_staging_fails_fast_when_required_secret_missing() -> None:
    settings = load_config("staging").model_copy(deep=True)
    settings.secrets.provider = "env"
    settings.secrets.required = ["missing/secret"]
    settings.redis.enabled = False
    # 密钥校验在建库之前：走到校验就该抛，库连不上也轮不到
    settings.llm.provider = "fake"
    settings.llm.allowed_models = ["fake-model"]
    settings.observability.otel_enabled = False
    app = create_app(settings)

    with pytest.raises(ConfigurationError), TestClient(app):
        pass
