import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from utils.llm_client import LLMRouter


def _router():
    return LLMRouter(api_keys={"minimax": "test-key"})


def test_minimax_uses_official_endpoint_by_default(monkeypatch):
    monkeypatch.delenv("MINIMAX_API_BASE", raising=False)

    url, headers = _router()._get_auth_and_base("MiniMax-M2.7")

    assert url == "https://api.minimax.io/v1/chat/completions"
    assert headers["Authorization"] == "Bearer test-key"


def test_minimax_custom_endpoint_requires_explicit_override(monkeypatch):
    monkeypatch.setenv("MINIMAX_API_BASE", "http://127.0.0.1:8080/v1/")

    url, _ = _router()._get_auth_and_base("minimax-local")

    assert url == "http://127.0.0.1:8080/v1/chat/completions"


def test_general_glm_endpoint_honors_documented_override(monkeypatch):
    monkeypatch.setenv("LLM_API_BASE", "https://unit.example/v1/")
    router = LLMRouter(api_keys={"bigmodel.cn": "key-id.key-secret"})

    url, headers = router._get_auth_and_base("glm-5.1")

    assert url == "https://unit.example/v1/chat/completions"
    assert headers["Authorization"].startswith("Bearer ")
