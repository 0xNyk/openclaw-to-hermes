"""Tests for migration logic."""

import json
from pathlib import Path
from unittest.mock import patch

import pytest

from oc2hermes.discovery import AgentInfo, ChannelInfo, CredentialInfo
from oc2hermes.migrate import Migrator


@pytest.fixture
def hermes_dir(tmp_path):
    """Create a temporary hermes directory."""
    hdir = tmp_path / ".hermes"
    hdir.mkdir()
    (hdir / "memories").mkdir()
    (hdir / "cron").mkdir()
    return hdir


@pytest.fixture
def migrator():
    return Migrator(dry_run=True, verbose=True)


# ── Model Migration ─────────────────────────────────────────────────


class TestModelMigration:
    def test_strips_provider_prefix(self, migrator):
        agent = AgentInfo(
            id="test", name="Test", workspace=Path("/tmp"),
            model_primary="openai-codex/gpt-5.3-codex",
            model_fallbacks=["ollama/qwen3:4b"],
        )
        config = {}
        migrator._migrate_model(agent, config)
        assert config["model"]["default"] == "gpt-5.3-codex"
        assert config["model"]["fallbacks"] == ["qwen3:4b"]

    def test_keeps_openrouter_prefix(self, migrator):
        agent = AgentInfo(
            id="test", name="Test", workspace=Path("/tmp"),
            model_primary="openrouter/auto",
            model_fallbacks=[],
        )
        config = {}
        migrator._migrate_model(agent, config)
        assert config["model"]["default"] == "openrouter/auto"

    def test_applies_model_map(self, migrator):
        migrator.user_config = {"model_map": {"ollama/qwen3:4b": "qwen/qwen3-4b"}}
        agent = AgentInfo(
            id="test", name="Test", workspace=Path("/tmp"),
            model_primary="ollama/qwen3:4b",
            model_fallbacks=[],
        )
        config = {}
        migrator._migrate_model(agent, config)
        assert config["model"]["default"] == "qwen/qwen3-4b"

    def test_warns_on_unsupported(self, migrator):
        agent = AgentInfo(
            id="test", name="Test", workspace=Path("/tmp"),
            model_primary="anthropic/claude-3-opus",
            model_fallbacks=[],
        )
        config = {}
        migrator._migrate_model(agent, config)
        assert any("Anthropic" in w for w in migrator.warnings)


# ── Channel Migration ────────────────────────────────────────────────


class TestChannelMigration:
    def test_maps_telegram(self, migrator):
        channels = [
            ChannelInfo(
                name="telegram", enabled=True,
                config={"allowFrom": [123], "dmPolicy": "allowlist"},
                binding_agent_id="quant",
            )
        ]
        config = {}
        migrator._migrate_channels(channels, config)
        assert "telegram" in config["platforms"]
        assert config["platforms"]["telegram"]["allow_from"] == [123]
        assert config["platforms"]["telegram"]["dm_policy"] == "allowlist"


# ── Credential Migration ────────────────────────────────────────────


class TestCredentialMigration:
    def test_oauth_writes_nested_format(self, migrator, hermes_dir):
        """Verify auth.json uses the correct nested providers.tokens format."""
        creds = [
            CredentialInfo(
                source="auth-profiles",
                provider="openai-codex",
                key_name="openai-codex_oauth",
                value="",
                credential_type="oauth",
                extra={
                    "access_token": "test-access",
                    "refresh_token": "test-refresh",
                    "account_id": "test-account",
                },
            )
        ]

        # Run non-dry-run with patched HERMES_DIR
        migrator.dry_run = False
        with patch("oc2hermes.migrate.HERMES_DIR", hermes_dir):
            migrator._migrate_credentials(creds)

        auth_path = hermes_dir / "auth.json"
        assert auth_path.exists()

        auth = json.loads(auth_path.read_text())
        assert auth["version"] == 1
        assert "openai-codex" in auth["providers"]

        codex = auth["providers"]["openai-codex"]
        assert "tokens" in codex
        assert codex["tokens"]["access_token"] == "test-access"
        assert codex["tokens"]["refresh_token"] == "test-refresh"
        assert codex["source"] == "oc2hermes"

    def test_env_vars_appended(self, migrator, hermes_dir):
        """API keys and tokens go to .env."""
        env_path = hermes_dir / ".env"
        env_path.write_text("EXISTING_KEY=value\n")

        creds = [
            CredentialInfo(
                source="tenant-env",
                provider="telegram",
                key_name="TELEGRAM_BOT_TOKEN",
                value="123:ABC",
                credential_type="token",
            )
        ]

        migrator.dry_run = False
        with patch("oc2hermes.migrate.HERMES_DIR", hermes_dir):
            migrator._migrate_credentials(creds)

        content = env_path.read_text()
        assert "EXISTING_KEY=value" in content
        assert "TELEGRAM_BOT_TOKEN=123:ABC" in content

    def test_no_duplicate_env_keys(self, migrator, hermes_dir):
        """Don't duplicate keys that already exist in .env."""
        env_path = hermes_dir / ".env"
        env_path.write_text("TELEGRAM_BOT_TOKEN=old-value\n")

        creds = [
            CredentialInfo(
                source="tenant-env",
                provider="telegram",
                key_name="TELEGRAM_BOT_TOKEN",
                value="new-value",
                credential_type="token",
            )
        ]

        migrator.dry_run = False
        with patch("oc2hermes.migrate.HERMES_DIR", hermes_dir):
            migrator._migrate_credentials(creds)

        content = env_path.read_text()
        assert content.count("TELEGRAM_BOT_TOKEN") == 1


# ── Workspace Migration ─────────────────────────────────────────────


class TestWorkspaceMigration:
    def test_copies_soul_to_root(self, migrator, hermes_dir, tmp_path):
        soul = tmp_path / "SOUL.md"
        soul.write_text("# I am quant")
        memory = tmp_path / "MEMORY.md"
        memory.write_text("# Memories")

        files = {"SOUL.md": soul, "MEMORY.md": memory}
        migrator.dry_run = False

        with patch("oc2hermes.migrate.HERMES_DIR", hermes_dir):
            migrator._migrate_workspace(files)

        assert (hermes_dir / "SOUL.md").read_text() == "# I am quant"
        assert (hermes_dir / "memories" / "MEMORY.md").read_text() == "# Memories"

    def test_copies_memory_dir_to_archive(self, migrator, hermes_dir, tmp_path):
        mem_dir = tmp_path / "memory"
        mem_dir.mkdir()
        (mem_dir / "daily.md").write_text("# Day 1")

        files = {"memory/": mem_dir}
        migrator.dry_run = False

        with patch("oc2hermes.migrate.HERMES_DIR", hermes_dir):
            migrator._migrate_workspace(files)

        assert (hermes_dir / "memories" / "openclaw_archive" / "daily.md").exists()
