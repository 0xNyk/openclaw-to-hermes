"""Discover OpenClaw installation, agents, workspaces, and credentials."""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

OPENCLAW_DIR = Path.home() / ".openclaw"
OPENCLAW_CONFIG = OPENCLAW_DIR / "openclaw.json"
TENANT_ENV_DIR = Path("/etc/openclaw-tenants")


@dataclass
class AgentInfo:
    id: str
    name: str
    workspace: Path
    model_primary: str
    model_fallbacks: list[str]
    is_default: bool = False


@dataclass
class ChannelInfo:
    name: str
    enabled: bool
    config: dict[str, Any]
    binding_agent_id: str | None = None
    binding_peer_id: str | None = None


@dataclass
class CredentialInfo:
    source: str  # "auth-profiles", "tenant-env", "openclaw-env"
    provider: str
    key_name: str
    value: str
    credential_type: str  # "api_key", "oauth", "token"
    extra: dict[str, Any] = field(default_factory=dict)


@dataclass
class DiscoveryResult:
    config: dict[str, Any]
    agents: list[AgentInfo]
    channels: list[ChannelInfo]
    credentials: list[CredentialInfo]
    workspace_files: dict[str, Path]  # filename -> path
    errors: list[str]
    warnings: list[str]


def load_openclaw_config() -> dict[str, Any] | None:
    """Load and return the OpenClaw config, or None if not found."""
    if not OPENCLAW_CONFIG.exists():
        return None
    try:
        return json.loads(OPENCLAW_CONFIG.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return None


def discover_agents(config: dict[str, Any]) -> list[AgentInfo]:
    """Extract agent definitions from OpenClaw config."""
    agents = []
    defaults = config.get("agents", {}).get("defaults", {})
    default_workspace = defaults.get("workspace", str(Path.home() / "clawd"))
    default_model = defaults.get("model", {})

    # Parse default model config
    if isinstance(default_model, str):
        default_primary = default_model
        default_fallbacks = []
    elif isinstance(default_model, dict):
        default_primary = default_model.get("primary", "")
        default_fallbacks = default_model.get("fallbacks", [])
    else:
        default_primary = ""
        default_fallbacks = []

    agent_list = config.get("agents", {}).get("list", [])
    for agent in agent_list:
        raw_model = agent.get("model", "")

        if isinstance(raw_model, dict):
            primary = raw_model.get("primary", default_primary)
            fallbacks = raw_model.get("fallbacks", default_fallbacks)
        elif isinstance(raw_model, str) and raw_model:
            primary = raw_model
            fallbacks = default_fallbacks
        else:
            primary = default_primary
            fallbacks = default_fallbacks

        agents.append(
            AgentInfo(
                id=agent.get("id", "unknown"),
                name=agent.get("name", agent.get("id", "unknown")),
                workspace=Path(agent.get("workspace", default_workspace)),
                model_primary=primary,
                model_fallbacks=fallbacks,
                is_default=agent.get("default", False),
            )
        )

    # If no agents defined, create one from defaults
    if not agents and default_primary:
        agents.append(
            AgentInfo(
                id="default",
                name="Default Agent",
                workspace=Path(default_workspace),
                model_primary=default_primary,
                model_fallbacks=default_fallbacks,
                is_default=True,
            )
        )

    return agents


def discover_channels(config: dict[str, Any]) -> list[ChannelInfo]:
    """Extract channel configurations and bindings."""
    channels = []
    channel_configs = config.get("channels", {})
    bindings = config.get("bindings", [])

    for name, chan_config in channel_configs.items():
        if not isinstance(chan_config, dict):
            continue

        # Find binding for this channel
        binding_agent = None
        binding_peer = None
        for binding in bindings:
            match = binding.get("match", {})
            if match.get("channel") == name:
                binding_agent = binding.get("agentId")
                peer = match.get("peer", {})
                binding_peer = str(peer.get("id", "")) if peer else None
                break

        channels.append(
            ChannelInfo(
                name=name,
                enabled=chan_config.get("enabled", True),
                config=chan_config,
                binding_agent_id=binding_agent,
                binding_peer_id=binding_peer,
            )
        )

    return channels


def discover_credentials(
    config: dict[str, Any],
    agent_id: str | None = None,
    tenant_env_path: str | None = None,
) -> list[CredentialInfo]:
    """Find all credentials from auth profiles, tenant env, and config."""
    creds: list[CredentialInfo] = []

    # 1. Auth profiles from state dir
    if agent_id:
        search_ids = [agent_id]
    else:
        search_ids = [a.get("id", "") for a in config.get("agents", {}).get("list", [])]
        if not search_ids:
            search_ids = ["main", "default"]

    for aid in search_ids:
        auth_path = OPENCLAW_DIR / "state" / "agents" / aid / "agent" / "auth-profiles.json"
        if not auth_path.exists():
            continue

        try:
            auth_data = json.loads(auth_path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            continue

        profiles = auth_data.get("profiles", {})
        for profile_key, profile in profiles.items():
            if not isinstance(profile, dict):
                continue

            provider = profile.get("provider", profile_key.split(":")[0])

            if "key" in profile:
                creds.append(
                    CredentialInfo(
                        source="auth-profiles",
                        provider=provider,
                        key_name=f"{provider.upper()}_API_KEY",
                        value=profile["key"],
                        credential_type="api_key",
                    )
                )
            elif "access" in profile and "refresh" in profile:
                creds.append(
                    CredentialInfo(
                        source="auth-profiles",
                        provider=provider,
                        key_name=f"{provider}_oauth",
                        value="",  # OAuth tokens stored in extra
                        credential_type="oauth",
                        extra={
                            "access_token": profile["access"],
                            "refresh_token": profile["refresh"],
                            "expires": profile.get("expires"),
                            "account_id": profile.get("accountId"),
                        },
                    )
                )
            elif "token" in profile:
                creds.append(
                    CredentialInfo(
                        source="auth-profiles",
                        provider=provider,
                        key_name=f"{provider.upper()}_TOKEN",
                        value=profile["token"],
                        credential_type="token",
                    )
                )

    # 2. System tenant env file
    user = os.environ.get("USER", "")
    if tenant_env_path:
        env_path = Path(tenant_env_path)
    else:
        env_path = TENANT_ENV_DIR / f"{user}.env"

    if env_path.exists():
        try:
            for line in env_path.read_text(encoding="utf-8").splitlines():
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                key, _, value = line.partition("=")
                key = key.strip()
                value = value.strip()
                if not value or key in ("TENANT_USER", "OPENCLAW_HOME", "OPENCLAW_STATE_DIR",
                                        "OPENCLAW_CONFIG_PATH"):
                    continue
                creds.append(
                    CredentialInfo(
                        source="tenant-env",
                        provider=_infer_provider_from_key(key),
                        key_name=key,
                        value=value,
                        credential_type="token" if "TOKEN" in key else "api_key",
                    )
                )
        except OSError:
            pass

    # 3. OpenClaw .env file
    oc_env = OPENCLAW_DIR / ".env"
    if oc_env.exists():
        try:
            for line in oc_env.read_text(encoding="utf-8").splitlines():
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                key, _, value = line.partition("=")
                key = key.strip()
                value = value.strip()
                if not value:
                    continue
                # Skip if already found from tenant env
                if any(c.key_name == key for c in creds):
                    continue
                creds.append(
                    CredentialInfo(
                        source="openclaw-env",
                        provider=_infer_provider_from_key(key),
                        key_name=key,
                        value=value,
                        credential_type="token" if "TOKEN" in key else "api_key",
                    )
                )
        except OSError:
            pass

    return creds


def discover_workspace_files(workspace: Path) -> dict[str, Path]:
    """Find all important files in the agent workspace."""
    files: dict[str, Path] = {}

    # Top-level markdown files
    important_files = [
        "SOUL.md", "MEMORY.md", "USER.md", "IDENTITY.md",
        "AGENTS.md", "TOOLS.md", "HEARTBEAT.md",
    ]
    for name in important_files:
        path = workspace / name
        if path.exists():
            files[name] = path

    # Memory directory
    memory_dir = workspace / "memory"
    if memory_dir.is_dir():
        files["memory/"] = memory_dir

    # Skills directory
    skills_dir = workspace / "skills"
    if skills_dir.is_dir():
        files["skills/"] = skills_dir

    return files


def run_discovery(
    agent_id: str | None = None,
    tenant_env_path: str | None = None,
) -> DiscoveryResult:
    """Run full discovery of OpenClaw installation."""
    errors: list[str] = []
    warnings: list[str] = []

    config = load_openclaw_config()
    if config is None:
        return DiscoveryResult(
            config={},
            agents=[],
            channels=[],
            credentials=[],
            workspace_files={},
            errors=["OpenClaw config not found at ~/.openclaw/openclaw.json"],
            warnings=[],
        )

    agents = discover_agents(config)
    channels = discover_channels(config)
    credentials = discover_credentials(config, agent_id, tenant_env_path)

    # Find the target agent's workspace
    target_agent = None
    if agent_id:
        target_agent = next((a for a in agents if a.id == agent_id), None)
        if not target_agent:
            warnings.append(f"Agent '{agent_id}' not found in config, using defaults")
    if not target_agent and agents:
        target_agent = next((a for a in agents if a.is_default), agents[0])

    workspace_files: dict[str, Path] = {}
    if target_agent:
        workspace_files = discover_workspace_files(target_agent.workspace)
        if not workspace_files:
            warnings.append(f"No workspace files found at {target_agent.workspace}")

    return DiscoveryResult(
        config=config,
        agents=agents,
        channels=channels,
        credentials=credentials,
        workspace_files=workspace_files,
        errors=errors,
        warnings=warnings,
    )


def _infer_provider_from_key(key: str) -> str:
    """Guess the provider from an env var name."""
    key_upper = key.upper()
    if "TELEGRAM" in key_upper:
        return "telegram"
    if "OPENROUTER" in key_upper:
        return "openrouter"
    if "ANTHROPIC" in key_upper:
        return "anthropic"
    if "OPENAI" in key_upper:
        return "openai"
    if "OLLAMA" in key_upper:
        return "ollama"
    if "OPENCLAW" in key_upper:
        return "openclaw"
    return "unknown"
