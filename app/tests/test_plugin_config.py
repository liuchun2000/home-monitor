"""P1-1 插件配置命名空间验收：CAMWATCH_PLUGIN_<NAME>_<KEY> 的读取、类型转换与隔离。

运行：
    cd app && .venv/bin/python -m pytest tests/test_plugin_config.py -q
"""
from __future__ import annotations

import pytest

from camwatch.config import Settings
from camwatch.plugins import (
    PLUGIN_ENV_PREFIX,
    PluginConfig,
    plugin_config,
    plugin_env_key,
)


def test_env_key_normalization() -> None:
    assert PLUGIN_ENV_PREFIX == "CAMWATCH_PLUGIN_"
    assert plugin_env_key("acme", "out_path") == "CAMWATCH_PLUGIN_ACME_OUT_PATH"
    # 插件名与键名中的非字母数字字符统一转下划线并大写
    assert plugin_env_key("acme-vision", "max.retry") == "CAMWATCH_PLUGIN_ACME_VISION_MAX_RETRY"
    assert plugin_env_key(" Acme ", " key ") == "CAMWATCH_PLUGIN_ACME_KEY"


def test_empty_plugin_or_key_rejected() -> None:
    with pytest.raises(ValueError, match="插件名不能为空"):
        plugin_env_key("", "k")
    with pytest.raises(ValueError, match="配置键不能为空"):
        plugin_env_key("acme", "  ")
    with pytest.raises(ValueError, match="插件名不能为空"):
        PluginConfig("---")


def test_get_and_defaults() -> None:
    cfg = PluginConfig("acme", env={"CAMWATCH_PLUGIN_ACME_OUT_PATH": "/tmp/a.jsonl"})
    assert cfg.plugin == "ACME"
    assert cfg.get("out_path") == "/tmp/a.jsonl"
    assert cfg.get("missing", "fallback") == "fallback"
    # 大小写/连接符不敏感
    assert cfg.get("OUT-PATH") == "/tmp/a.jsonl"


def test_typed_getters() -> None:
    cfg = PluginConfig(
        "acme",
        env={
            "CAMWATCH_PLUGIN_ACME_PORT": "8080",
            "CAMWATCH_PLUGIN_ACME_RATIO": "0.25",
            "CAMWATCH_PLUGIN_ACME_ENABLED": "YES",
            "CAMWATCH_PLUGIN_ACME_DEBUG": "0",
            "CAMWATCH_PLUGIN_ACME_EMPTY": "  ",
        },
    )
    assert cfg.get_int("port") == 8080
    assert cfg.get_int("empty", 7) == 7
    assert cfg.get_int("absent", -1) == -1
    assert cfg.get_float("ratio") == pytest.approx(0.25)
    assert cfg.get_float("absent", 1.5) == pytest.approx(1.5)
    assert cfg.get_bool("enabled") is True
    assert cfg.get_bool("debug") is False
    assert cfg.get_bool("absent", True) is True


def test_invalid_values_name_full_env_key() -> None:
    cfg = PluginConfig(
        "acme",
        env={
            "CAMWATCH_PLUGIN_ACME_PORT": "not-a-number",
            "CAMWATCH_PLUGIN_ACME_RATIO": "high",
            "CAMWATCH_PLUGIN_ACME_ENABLED": "maybe",
        },
    )
    with pytest.raises(ValueError, match="CAMWATCH_PLUGIN_ACME_PORT"):
        cfg.get_int("port")
    with pytest.raises(ValueError, match="CAMWATCH_PLUGIN_ACME_RATIO"):
        cfg.get_float("ratio")
    with pytest.raises(ValueError, match="CAMWATCH_PLUGIN_ACME_ENABLED"):
        cfg.get_bool("enabled")


def test_keys_sorted_and_isolated() -> None:
    cfg = PluginConfig(
        "demo",
        env={
            "CAMWATCH_PLUGIN_DEMO_OUT": "/tmp/x",
            "CAMWATCH_PLUGIN_DEMO2_OUT": "/tmp/y",      # 其它插件（前缀不匹配）
            "CAMWATCH_PLUGIN_DEMO_ALPHA": "1",
            "CAMWATCH_PLUGIN_DEMO_": "空键名忽略",
            "CAMWATCH_DETECTOR_IMPL": "demo",           # 宿主配置不属于插件命名空间
        },
    )
    assert cfg.keys() == ["ALPHA", "OUT"]
    assert cfg.get("out") == "/tmp/x"
    assert "CAMWATCH_PLUGIN_DEMO2_OUT" not in [plugin_env_key("demo", k) for k in cfg.keys()]


def test_live_env_reads_without_cache(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CAMWATCH_PLUGIN_LIVE_TIMEOUT", "5")
    cfg = plugin_config("live")
    assert cfg.get_int("timeout") == 5
    monkeypatch.setenv("CAMWATCH_PLUGIN_LIVE_TIMEOUT", "9")
    # 每次读取实时查环境变量，无需重建配置对象（热更新语义）
    assert cfg.get_int("timeout") == 9
    monkeypatch.delenv("CAMWATCH_PLUGIN_LIVE_TIMEOUT")
    assert cfg.get_int("timeout", 3) == 3


def test_settings_plugin_shortcut(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CAMWATCH_PLUGIN_ACME_OUT", "/tmp/out.jsonl")
    s = Settings()
    cfg = s.plugin("acme")
    assert isinstance(cfg, PluginConfig)
    assert cfg.get("out") == "/tmp/out.jsonl"
    # 与模块级入口等价
    assert plugin_config("acme").get("out") == s.plugin("acme").get("out")
