"""生产配置启动护栏：闭测部署缺硬配置时必须 fail fast。"""
import pytest
from cryptography.fernet import Fernet

from config import env_bool, get_config


@pytest.mark.parametrize(("raw", "expected"), [
    (None, False),
    ("1", True),
    ("true", True),
    ("yes", True),
    ("on", True),
    ("false", False),
    ("0", False),
    ("off", False),
    ("not-a-bool", False),
])
def test_env_bool_is_fail_safe(monkeypatch, raw, expected):
    if raw is None:
        monkeypatch.delenv("OPEN_REGISTRATION_ENABLED", raising=False)
    else:
        monkeypatch.setenv("OPEN_REGISTRATION_ENABLED", raw)

    assert env_bool("OPEN_REGISTRATION_ENABLED") is expected


def _set_production_env(monkeypatch):
    monkeypatch.setenv("SECRET_KEY", "s" * 64)
    monkeypatch.setenv("DATA_ENCRYPTION_KEY", Fernet.generate_key().decode())
    monkeypatch.setenv("DATABASE_URL", "postgresql://app@example.com/db")
    monkeypatch.setenv("MIGRATE_DATABASE_URL", "postgresql://owner@example.com/db")
    monkeypatch.setenv("DISPATCH_DATABASE_URL", "postgresql://dispatch@example.com/db")
    monkeypatch.setenv("DEEPSEEK_API_KEY", "sk-test")


def test_production_config_accepts_complete_env(monkeypatch):
    _set_production_env(monkeypatch)

    cfg = get_config("production")

    assert cfg.SECRET_KEY == "s" * 64
    assert cfg.DATA_ENCRYPTION_KEY
    assert cfg.SQLALCHEMY_DATABASE_URI == "postgresql://app@example.com/db"
    assert cfg.MIGRATE_DATABASE_URL == "postgresql://owner@example.com/db"
    assert cfg.DISPATCH_DATABASE_URL == "postgresql://dispatch@example.com/db"
    assert cfg.DEEPSEEK_API_KEY == "sk-test"


@pytest.mark.parametrize(("raw", "expected"), [
    (None, False),
    ("false", False),
    ("true", True),
])
def test_production_practice_gate_is_explicit_and_fail_safe(
        monkeypatch, raw, expected):
    _set_production_env(monkeypatch)
    if raw is None:
        monkeypatch.delenv("PRACTICE_ENABLED", raising=False)
    else:
        monkeypatch.setenv("PRACTICE_ENABLED", raw)

    cfg = get_config("production")

    assert cfg.PRACTICE_ENABLED is expected


@pytest.mark.parametrize("name", [
    "SECRET_KEY",
    "DATA_ENCRYPTION_KEY",
    "DATABASE_URL",
    "MIGRATE_DATABASE_URL",
    "DISPATCH_DATABASE_URL",
])
def test_production_config_rejects_missing_required_env(monkeypatch, name):
    _set_production_env(monkeypatch)
    monkeypatch.delenv(name)

    with pytest.raises(RuntimeError, match=name):
        get_config("production")


def test_production_config_accepts_openai_compatible_llm(monkeypatch):
    _set_production_env(monkeypatch)
    monkeypatch.delenv("DEEPSEEK_API_KEY")
    monkeypatch.setenv("OPENAI_API_KEY", "sk-opencode")
    monkeypatch.setenv("OPENAI_BASE_URL", "http://127.0.0.1:11434/v1")
    monkeypatch.setenv("OPENAI_MODEL", "deepseek-chat")

    cfg = get_config("production")

    assert cfg.DEEPSEEK_API_KEY is None
    assert cfg.OPENAI_API_KEY == "sk-opencode"
    assert cfg.OPENAI_BASE_URL == "http://127.0.0.1:11434/v1"
    assert cfg.OPENAI_MODEL == "deepseek-chat"


def test_production_config_rejects_missing_all_llm_keys(monkeypatch):
    _set_production_env(monkeypatch)
    monkeypatch.delenv("DEEPSEEK_API_KEY")
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)

    with pytest.raises(RuntimeError, match="DEEPSEEK_API_KEY 或 OPENAI_API_KEY"):
        get_config("production")


def test_production_config_rejects_invalid_data_encryption_key(monkeypatch):
    _set_production_env(monkeypatch)
    monkeypatch.setenv("DATA_ENCRYPTION_KEY", "not-a-fernet-key")

    with pytest.raises(RuntimeError, match="DATA_ENCRYPTION_KEY"):
        get_config("production")


def test_production_config_rejects_development_secret(monkeypatch):
    from config import INSECURE_SECRET_DEFAULT

    _set_production_env(monkeypatch)
    monkeypatch.setenv("SECRET_KEY", INSECURE_SECRET_DEFAULT)

    with pytest.raises(RuntimeError, match="SECRET_KEY"):
        get_config("production")


def test_production_config_rejects_short_secret(monkeypatch):
    _set_production_env(monkeypatch)
    monkeypatch.setenv("SECRET_KEY", "too-short")

    with pytest.raises(RuntimeError, match="SECRET_KEY"):
        get_config("production")


def test_production_config_allows_omitted_or_placeholder_mcp_config(monkeypatch):
    _set_production_env(monkeypatch)
    monkeypatch.delenv("MCP_API_TOKEN", raising=False)
    monkeypatch.delenv("MCP_USER_EMAIL", raising=False)
    monkeypatch.delenv("MCP_USER_ID", raising=False)

    cfg = get_config("production")

    assert cfg.MCP_API_TOKEN is None
    assert cfg.MCP_USER_EMAIL is None
    assert cfg.MCP_USER_ID is None

    monkeypatch.setenv("MCP_API_TOKEN", "CHANGE_ME")
    cfg_placeholder = get_config("production")
    assert cfg_placeholder.MCP_API_TOKEN is None


def test_production_config_accepts_strong_mcp_token_and_user(monkeypatch):
    _set_production_env(monkeypatch)
    token = "m" * 32
    monkeypatch.setenv("MCP_API_TOKEN", token)
    monkeypatch.setenv("MCP_USER_EMAIL", "owner@example.com")
    monkeypatch.setenv("MCP_USER_ID", "7")

    cfg = get_config("production")

    assert cfg.MCP_API_TOKEN == token
    assert cfg.MCP_USER_EMAIL == "owner@example.com"
    assert cfg.MCP_USER_ID == "7"


def test_production_config_rejects_short_mcp_token(monkeypatch):
    _set_production_env(monkeypatch)
    monkeypatch.setenv("MCP_API_TOKEN", "too-short-token")

    with pytest.raises(RuntimeError, match="MCP_API_TOKEN"):
        get_config("production")


@pytest.mark.parametrize("env_name", ["development", "testing"])
def test_non_production_configs_expose_mcp_attributes(env_name):
    cfg = get_config(env_name)

    assert cfg.MCP_API_TOKEN is None
    assert cfg.MCP_USER_EMAIL is None
    assert cfg.MCP_USER_ID is None
