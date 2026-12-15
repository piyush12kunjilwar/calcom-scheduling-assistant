import importlib.util

import pytest

from app import config


@pytest.fixture
def env(monkeypatch):
    monkeypatch.delenv("LLM_BACKEND", raising=False)
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    return monkeypatch


def test_explicit_backend_wins(env):
    env.setenv("ANTHROPIC_API_KEY", "sk-test")
    env.setenv("LLM_BACKEND", "claude-code")
    assert config._backend() == "claude-code"


def test_api_key_selects_api(env):
    env.setenv("ANTHROPIC_API_KEY", "sk-test")
    assert config._backend() == "api"


def test_no_key_uses_claude_code_when_installed(env):
    env.setattr(importlib.util, "find_spec", lambda name: object())
    assert config._backend() == "claude-code"


def test_no_key_and_no_sdk_falls_back_to_api(env):
    env.setattr(importlib.util, "find_spec", lambda name: None)
    assert config._backend() == "api"
