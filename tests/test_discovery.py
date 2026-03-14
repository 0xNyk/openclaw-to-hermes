"""Tests for OpenClaw discovery logic."""



from oc2hermes.discovery import (
    discover_agents,
    discover_channels,
    discover_workspace_files,
)

# ── Agent Discovery ──────────────────────────────────────────────────


def test_discover_agents_string_model():
    """Agent with model as a plain string."""
    config = {
        "agents": {
            "defaults": {"workspace": "/home/test/clawd", "model": {"primary": "fallback/model"}},
            "list": [
                {
                    "id": "test",
                    "name": "Test Agent",
                    "model": "openai/gpt-4o",
                    "default": True,
                }
            ],
        }
    }
    agents = discover_agents(config)
    assert len(agents) == 1
    assert agents[0].id == "test"
    assert agents[0].model_primary == "openai/gpt-4o"
    assert agents[0].is_default is True


def test_discover_agents_dict_model():
    """Agent with model as a dict with primary/fallbacks — the bug that crashes hermes-migrate."""
    config = {
        "agents": {
            "defaults": {"workspace": "/home/test/clawd"},
            "list": [
                {
                    "id": "quant",
                    "name": "Quant",
                    "model": {
                        "primary": "openai-codex/gpt-5.3-codex",
                        "fallbacks": ["ollama/qwen3.5:9b", "ollama/deepseek-r1:14b"],
                    },
                    "default": True,
                }
            ],
        }
    }
    agents = discover_agents(config)
    assert len(agents) == 1
    assert agents[0].model_primary == "openai-codex/gpt-5.3-codex"
    assert agents[0].model_fallbacks == ["ollama/qwen3.5:9b", "ollama/deepseek-r1:14b"]


def test_discover_agents_no_model_uses_defaults():
    """Agent with no model falls back to defaults."""
    config = {
        "agents": {
            "defaults": {
                "workspace": "/home/test/clawd",
                "model": {
                    "primary": "default/model",
                    "fallbacks": ["default/fallback"],
                },
            },
            "list": [{"id": "bare", "name": "Bare"}],
        }
    }
    agents = discover_agents(config)
    assert agents[0].model_primary == "default/model"
    assert agents[0].model_fallbacks == ["default/fallback"]


def test_discover_agents_empty_list_creates_default():
    """No agent list creates one from defaults."""
    config = {
        "agents": {
            "defaults": {
                "workspace": "/home/test/clawd",
                "model": {"primary": "auto/model"},
            },
            "list": [],
        }
    }
    agents = discover_agents(config)
    assert len(agents) == 1
    assert agents[0].id == "default"
    assert agents[0].model_primary == "auto/model"


# ── Channel Discovery ────────────────────────────────────────────────


def test_discover_channels_with_bindings():
    config = {
        "channels": {
            "telegram": {
                "enabled": True,
                "dmPolicy": "allowlist",
                "allowFrom": [328940762],
            }
        },
        "bindings": [
            {
                "agentId": "quant",
                "match": {"channel": "telegram", "peer": {"kind": "dm", "id": "328940762"}},
            }
        ],
    }
    channels = discover_channels(config)
    assert len(channels) == 1
    assert channels[0].name == "telegram"
    assert channels[0].enabled is True
    assert channels[0].binding_agent_id == "quant"
    assert channels[0].binding_peer_id == "328940762"


def test_discover_channels_disabled():
    config = {
        "channels": {"telegram": {"enabled": False}},
        "bindings": [],
    }
    channels = discover_channels(config)
    assert channels[0].enabled is False


# ── Workspace Discovery ──────────────────────────────────────────────


def test_discover_workspace_files(tmp_path):
    """Find workspace files in a temp directory."""
    (tmp_path / "SOUL.md").write_text("# Soul")
    (tmp_path / "MEMORY.md").write_text("# Memory")
    (tmp_path / "random.txt").write_text("ignored")
    memory_dir = tmp_path / "memory"
    memory_dir.mkdir()
    (memory_dir / "2026-03-06.md").write_text("# Daily")

    files = discover_workspace_files(tmp_path)
    assert "SOUL.md" in files
    assert "MEMORY.md" in files
    assert "memory/" in files
    assert "random.txt" not in files


def test_discover_workspace_empty(tmp_path):
    """Empty workspace returns nothing."""
    files = discover_workspace_files(tmp_path)
    assert len(files) == 0
