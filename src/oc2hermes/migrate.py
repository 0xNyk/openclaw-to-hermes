"""Core migration logic — OpenClaw to Hermes Agent."""

from __future__ import annotations

import json
import os
import shutil
import stat
import subprocess
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import yaml
from rich.console import Console
from rich.panel import Panel
from rich.table import Table

from oc2hermes.discovery import (
    AgentInfo,
    ChannelInfo,
    CredentialInfo,
    DiscoveryResult,
    run_discovery,
)

HERMES_DIR = Path.home() / ".hermes"

# OpenClaw model prefixes that won't work directly on Hermes
# (need OpenRouter or equivalent)
UNSUPPORTED_PREFIXES = {
    "anthropic/": "Anthropic (use via OpenRouter)",
    "ollama/": "Ollama (set OPENAI_BASE_URL=http://127.0.0.1:11434/v1)",
}

# OpenClaw compaction modes → Hermes compression
COMPACTION_MAP = {
    "safeguard": True,
    "aggressive": True,
    "none": False,
    "disabled": False,
}

console = Console()


class Migrator:
    def __init__(
        self,
        agent_id: str | None = None,
        dry_run: bool = False,
        verbose: bool = False,
        no_start: bool = False,
        no_backup: bool = False,
        tenant_env_path: str | None = None,
        config_path: str | None = None,
    ):
        self.agent_id = agent_id
        self.dry_run = dry_run
        self.verbose = verbose
        self.no_start = no_start
        self.no_backup = no_backup
        self.tenant_env_path = tenant_env_path
        self.user_config = self._load_user_config(config_path)
        self.migrated: list[str] = []
        self.warnings: list[str] = []
        self.errors: list[str] = []

    def run(self) -> bool:
        """Execute the full migration pipeline."""
        console.print(Panel("OpenClaw → Hermes Migration", style="cyan bold"))

        # 1. Discovery
        console.print("\n[bold]Phase 1: Discovery[/bold]")
        discovery = run_discovery(self.agent_id, self.tenant_env_path)

        if discovery.errors:
            for err in discovery.errors:
                console.print(f"  [red]ERROR[/red] {err}")
            return False

        self.warnings.extend(discovery.warnings)
        self._print_discovery(discovery)

        # Resolve target agent
        target = self._resolve_target_agent(discovery)
        if not target:
            console.print("[red]No agent found to migrate.[/red]")
            return False

        console.print(f"\n  Migrating agent: [cyan]{target.name}[/cyan] ({target.id})")

        # 2. Check hermes is installed
        if not self._check_hermes_installed():
            console.print("[red]Hermes Agent not found. Install it first:[/red]")
            console.print(
                "  curl -fsSL https://raw.githubusercontent.com/"
                "NousResearch/hermes-agent/main/scripts/install.sh | bash"
            )
            return False

        # 3. Backup
        if not self.no_backup:
            console.print("\n[bold]Phase 2: Backup[/bold]")
            self._create_backup()

        # 4. Stop OpenClaw
        console.print("\n[bold]Phase 3: Stop OpenClaw[/bold]")
        self._stop_openclaw()

        # 5. Migrate config
        hermes_config = self._load_or_init_hermes_config()

        console.print("\n[bold]Phase 4: Migrate Configuration[/bold]")
        self._migrate_model(target, hermes_config)
        self._migrate_channels(discovery.channels, hermes_config)
        self._migrate_advanced(discovery.config, hermes_config)

        # 6. Migrate workspace files
        console.print("\n[bold]Phase 5: Migrate Workspace[/bold]")
        self._migrate_workspace(discovery.workspace_files)

        # 7. Migrate credentials
        console.print("\n[bold]Phase 6: Migrate Credentials[/bold]")
        self._migrate_credentials(discovery.credentials)

        # 8. Save config
        if not self.dry_run:
            self._save_hermes_config(hermes_config)
            console.print("  [green]✓[/green] Saved config.yaml")

        # 9. Gateway setup
        if not self.no_start and not self.dry_run:
            console.print("\n[bold]Phase 7: Gateway Setup[/bold]")
            self._setup_gateway()

        # Summary
        self._print_summary()

        if self.dry_run:
            console.print("\n[yellow]DRY RUN — no files were modified.[/yellow]")

        return len(self.errors) == 0

    def _load_user_config(self, config_path: str | None) -> dict[str, Any]:
        """Load user config from ~/.oc2hermes.yaml."""
        if config_path:
            path = Path(config_path)
        else:
            path = Path.home() / ".oc2hermes.yaml"

        if not path.exists():
            return {}
        try:
            return yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        except (yaml.YAMLError, OSError):
            return {}

    def _resolve_target_agent(self, discovery: DiscoveryResult) -> AgentInfo | None:
        """Pick the agent to migrate."""
        if self.agent_id:
            agent = next((a for a in discovery.agents if a.id == self.agent_id), None)
            if agent:
                return agent
            self.warnings.append(f"Agent '{self.agent_id}' not in config, using first available")

        if discovery.agents:
            default = next((a for a in discovery.agents if a.is_default), None)
            return default or discovery.agents[0]
        return None

    def _check_hermes_installed(self) -> bool:
        """Check if hermes CLI is available."""
        hermes_dir = HERMES_DIR / "hermes-agent"
        hermes_bin = Path.home() / ".local" / "bin" / "hermes"
        return hermes_dir.is_dir() or hermes_bin.exists()

    def _create_backup(self):
        """Archive ~/.openclaw/ before migration."""
        from oc2hermes.discovery import OPENCLAW_DIR

        if not OPENCLAW_DIR.exists():
            console.print("  [dim]No ~/.openclaw/ to backup[/dim]")
            return

        timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        archive_name = f"openclaw-backup-{timestamp}.tar.gz"
        archive_path = Path.home() / archive_name

        if self.dry_run:
            console.print(f"  [dim]Would create backup: {archive_path}[/dim]")
            return

        try:
            import tarfile

            with tarfile.open(archive_path, "w:gz") as tar:
                tar.add(OPENCLAW_DIR, arcname=".openclaw")
            size_mb = archive_path.stat().st_size / (1024 * 1024)
            console.print(f"  [green]✓[/green] Backup: {archive_path} ({size_mb:.1f}MB)")
            self.migrated.append(f"backup: {archive_path}")
        except OSError as exc:
            self.warnings.append(f"Backup failed: {exc}")
            console.print(f"  [yellow]⚠[/yellow] Backup failed: {exc}")

    def _stop_openclaw(self):
        """Attempt to stop OpenClaw gateway processes."""
        # Try user-level systemd
        try:
            result = subprocess.run(
                ["systemctl", "--user", "list-units", "openclaw*", "--no-pager"],
                capture_output=True,
                text=True,
                timeout=10,
            )
            if "active" in result.stdout and not self.dry_run:
                subprocess.run(
                    ["systemctl", "--user", "stop", "openclaw-gateway@*.service"],
                    capture_output=True,
                    timeout=10,
                )
                console.print("  [green]✓[/green] Stopped user-level OpenClaw services")
                self.migrated.append("stopped user-level openclaw")
                return
        except (subprocess.TimeoutExpired, FileNotFoundError):
            pass

        # Check system-level (needs sudo)
        try:
            result = subprocess.run(
                ["systemctl", "list-units", "openclaw*", "--no-pager"],
                capture_output=True,
                text=True,
                timeout=10,
            )
            if "active" in result.stdout:
                user = os.environ.get("USER", "")
                # Find services matching this user
                for line in result.stdout.splitlines():
                    if user in line and "active" in line:
                        unit = line.split()[0]
                        if self.dry_run:
                            console.print(f"  [dim]Would stop: {unit}[/dim]")
                        else:
                            subprocess.run(
                                ["sudo", "systemctl", "stop", unit],
                                capture_output=True,
                                timeout=10,
                            )
                            console.print(f"  [green]✓[/green] Stopped {unit}")
                            self.migrated.append(f"stopped {unit}")
        except (subprocess.TimeoutExpired, FileNotFoundError):
            pass

        if not self.migrated or not any("stopped" in m for m in self.migrated):
            console.print("  [dim]No running OpenClaw services found[/dim]")

    def _load_or_init_hermes_config(self) -> dict[str, Any]:
        """Load existing hermes config or return defaults."""
        config_path = HERMES_DIR / "config.yaml"
        if config_path.exists():
            try:
                return yaml.safe_load(config_path.read_text(encoding="utf-8")) or {}
            except (yaml.YAMLError, OSError):
                pass
        return {}

    def _save_hermes_config(self, config: dict[str, Any]):
        """Write hermes config.yaml."""
        config_path = HERMES_DIR / "config.yaml"
        config_path.parent.mkdir(parents=True, exist_ok=True)
        config_path.write_text(yaml.dump(config, default_flow_style=False, sort_keys=False))

    # ── Model Migration ─────────────────────────────────────────────

    def _migrate_model(self, agent: AgentInfo, hermes_config: dict[str, Any]):
        """Map OpenClaw model config to Hermes."""
        primary = agent.model_primary
        fallbacks = list(agent.model_fallbacks)

        if not primary:
            console.print("  [yellow]⚠[/yellow] No model configured")
            self.warnings.append("No model found in OpenClaw config")
            return

        # Check user config for model mapping
        model_map = self.user_config.get("model_map", {})
        was_mapped = False
        if primary in model_map:
            mapped = model_map[primary]
            console.print(f"  Mapped {primary} → {mapped} (via config)")
            primary = mapped
            was_mapped = True

        # Check for unsupported providers (skip if user explicitly mapped)
        if not was_mapped:
            for prefix, note in UNSUPPORTED_PREFIXES.items():
                if primary.startswith(prefix):
                    self.warnings.append(f"Model '{primary}' — {note}")
                    console.print(f"  [yellow]⚠[/yellow] {primary} — {note}")
                    break

        # Strip provider prefix for hermes (provider routing is via env vars)
        # Skip stripping if user explicitly mapped or if it's an OpenRouter model ID
        display_primary = primary
        if not was_mapped and "/" in primary and not primary.startswith("openrouter/"):
            primary = primary.split("/", 1)[1]

        # Check user config for default provider override
        provider = self.user_config.get("provider", "openrouter")
        openrouter_model = self.user_config.get("openrouter_model")
        if openrouter_model:
            primary = openrouter_model
            provider = "openrouter"

        if "model" not in hermes_config:
            hermes_config["model"] = {}

        hermes_config["model"]["provider"] = provider
        hermes_config["model"]["default"] = primary

        # Filter and map fallbacks
        mapped_fallbacks = []
        for fb in fallbacks:
            if fb in model_map:
                mapped_fallbacks.append(model_map[fb])
            elif "/" in fb and not fb.startswith("openrouter/"):
                mapped_fallbacks.append(fb.split("/", 1)[1])
            else:
                mapped_fallbacks.append(fb)

        if mapped_fallbacks:
            hermes_config["model"]["fallbacks"] = mapped_fallbacks

        console.print(f"  [green]✓[/green] Model: {display_primary} → {primary} (via {provider})")
        if mapped_fallbacks:
            console.print(f"    Fallbacks: {', '.join(mapped_fallbacks)}")
        self.migrated.append(f"model: {primary}")

    # ── Channel Migration ────────────────────────────────────────────

    def _migrate_channels(
        self, channels: list[ChannelInfo], hermes_config: dict[str, Any]
    ):
        """Map OpenClaw channels to Hermes platform config."""
        if not channels:
            console.print("  [dim]No channels to migrate[/dim]")
            return

        if "platforms" not in hermes_config:
            hermes_config["platforms"] = {}

        platform_toolsets = hermes_config.get("platform_toolsets", {})

        for channel in channels:
            platform_config: dict[str, Any] = {"enabled": channel.enabled}

            # Map channel-specific settings
            if "allowFrom" in channel.config:
                platform_config["allow_from"] = channel.config["allowFrom"]
            if "dmPolicy" in channel.config:
                platform_config["dm_policy"] = channel.config["dmPolicy"]
            if "groupPolicy" in channel.config:
                platform_config["group_policy"] = channel.config["groupPolicy"]

            hermes_config["platforms"][channel.name] = platform_config

            # Set up toolset
            toolset_key = f"hermes-{channel.name}"
            if channel.name not in platform_toolsets:
                platform_toolsets[channel.name] = [toolset_key]

            status = "[green]enabled[/green]" if channel.enabled else "[dim]disabled[/dim]"
            console.print(f"  [green]✓[/green] Channel: {channel.name} ({status})")
            if channel.binding_agent_id:
                console.print(f"    Bound to agent: {channel.binding_agent_id}")
            self.migrated.append(f"channel: {channel.name}")

        hermes_config["platform_toolsets"] = platform_toolsets

    # ── Advanced Config ──────────────────────────────────────────────

    def _migrate_advanced(self, oc_config: dict[str, Any], hermes_config: dict[str, Any]):
        """Map OpenClaw advanced settings to Hermes."""
        defaults = oc_config.get("agents", {}).get("defaults", {})
        mapped = []

        # Compaction → Compression
        compaction = defaults.get("compaction", {})
        mode = compaction.get("mode", "")
        if mode:
            if "compression" not in hermes_config:
                hermes_config["compression"] = {}
            hermes_config["compression"]["enabled"] = COMPACTION_MAP.get(mode, True)
            mapped.append(f"compression (from compaction.{mode})")

        # Context pruning
        pruning = defaults.get("contextPruning", {})
        if pruning:
            ttl = pruning.get("ttl", "")
            if ttl:
                mapped.append(f"context pruning (ttl: {ttl})")

        # Max concurrent → code_execution limits
        max_concurrent = defaults.get("maxConcurrent")
        if max_concurrent:
            if "code_execution" not in hermes_config:
                hermes_config["code_execution"] = {}
            hermes_config["code_execution"]["max_tool_calls"] = max_concurrent * 10
            mapped.append(f"code_execution.max_tool_calls={max_concurrent * 10}")

        # Subagents
        subagents = defaults.get("subagents", {})
        max_sub = subagents.get("maxConcurrent")
        if max_sub:
            if "delegation" not in hermes_config:
                hermes_config["delegation"] = {}
            hermes_config["delegation"]["max_iterations"] = max_sub * 6
            mapped.append(f"delegation.max_iterations={max_sub * 6}")

        # Heartbeat (note: no direct Hermes equivalent)
        heartbeat = defaults.get("heartbeat", {})
        if heartbeat.get("every"):
            self.warnings.append(
                f"heartbeat.every='{heartbeat['every']}' has no direct Hermes equivalent"
            )

        # Session scope
        session = oc_config.get("session", {})
        dm_scope = session.get("dmScope")
        if dm_scope:
            self.warnings.append(
                f"session.dmScope='{dm_scope}' has no direct Hermes equivalent"
            )

        if mapped:
            console.print(f"  [green]✓[/green] Advanced: {', '.join(mapped)}")
            self.migrated.append(f"advanced config: {len(mapped)} settings")
        else:
            console.print("  [dim]No advanced settings to migrate[/dim]")

    # ── Workspace Migration ──────────────────────────────────────────

    def _migrate_workspace(self, workspace_files: dict[str, Path]):
        """Copy workspace files to Hermes directories."""
        if not workspace_files:
            console.print("  [yellow]⚠[/yellow] No workspace files found")
            self.warnings.append("No workspace files (SOUL.md, MEMORY.md, etc.) found")
            return

        memories_dir = HERMES_DIR / "memories"

        for name, path in workspace_files.items():
            if name == "SOUL.md":
                dest = HERMES_DIR / "SOUL.md"
            elif name.endswith("/"):
                # Directory — copy to memories/openclaw_archive/ or openclaw_skills/
                if name == "memory/":
                    dest = memories_dir / "openclaw_archive"
                elif name == "skills/":
                    dest = memories_dir / "openclaw_skills"
                else:
                    dest = memories_dir / name.rstrip("/")
            else:
                dest = memories_dir / name

            if self.dry_run:
                console.print(f"  [dim]Would copy: {name} → {dest}[/dim]")
                continue

            dest.parent.mkdir(parents=True, exist_ok=True)
            if path.is_dir():
                if dest.exists():
                    shutil.rmtree(dest)
                shutil.copytree(path, dest)
            else:
                shutil.copy2(path, dest)

            console.print(f"  [green]✓[/green] {name} → {dest.relative_to(HERMES_DIR)}")
            self.migrated.append(f"workspace: {name}")

    # ── Credential Migration ─────────────────────────────────────────

    def _migrate_credentials(self, credentials: list[CredentialInfo]):
        """Write credentials to ~/.hermes/.env and auth.json."""
        if not credentials:
            console.print("  [dim]No credentials found[/dim]")
            return

        env_lines: list[str] = []
        auth_store: dict[str, Any] = {
            "version": 1,
            "updated_at": datetime.now(timezone.utc).isoformat(),
            "providers": {},
        }

        for cred in credentials:
            if cred.credential_type == "oauth" and cred.provider == "openai-codex":
                # Write OAuth to auth.json in correct nested format
                auth_store["providers"]["openai-codex"] = {
                    "tokens": {
                        "access_token": cred.extra.get("access_token", ""),
                        "refresh_token": cred.extra.get("refresh_token", ""),
                    },
                    "last_refresh": datetime.now(timezone.utc).isoformat(),
                    "auth_mode": "migrated",
                    "source": "oc2hermes",
                    "account_id": cred.extra.get("account_id"),
                }
                auth_store["active_provider"] = "openai-codex"
                console.print(
                    f"  [green]✓[/green] OAuth: {cred.provider} → auth.json"
                    " [yellow](may need re-auth if expired)[/yellow]"
                )
                self.warnings.append(
                    "OAuth tokens may be expired. Run 'hermes model' to re-authenticate."
                )
                self.migrated.append(f"credential: {cred.provider} oauth")
            elif cred.credential_type in ("api_key", "token"):
                env_lines.append(f"{cred.key_name}={cred.value}")
                # Redact for display
                display_val = cred.value[:8] + "..." if len(cred.value) > 12 else "***"
                console.print(
                    f"  [green]✓[/green] {cred.key_name}={display_val}"
                    f" (from {cred.source})"
                )
                self.migrated.append(f"credential: {cred.key_name}")

        if self.dry_run:
            console.print(f"  [dim]Would write {len(env_lines)} env vars and auth.json[/dim]")
            return

        # Write .env (append, don't overwrite)
        if env_lines:
            env_path = HERMES_DIR / ".env"
            existing = ""
            if env_path.exists():
                existing = env_path.read_text(encoding="utf-8")

            new_lines = []
            for line in env_lines:
                key = line.split("=", 1)[0]
                if key not in existing:
                    new_lines.append(line)

            if new_lines:
                with open(env_path, "a", encoding="utf-8") as f:
                    f.write("\n# Migrated from OpenClaw\n")
                    for line in new_lines:
                        f.write(f"{line}\n")
                env_path.chmod(stat.S_IRUSR | stat.S_IWUSR)

        # Write auth.json
        if auth_store["providers"]:
            auth_path = HERMES_DIR / "auth.json"
            # Merge with existing
            if auth_path.exists():
                try:
                    existing_auth = json.loads(auth_path.read_text(encoding="utf-8"))
                    if isinstance(existing_auth.get("providers"), dict):
                        existing_auth["providers"].update(auth_store["providers"])
                        auth_store = existing_auth
                except (json.JSONDecodeError, OSError):
                    pass

            auth_path.write_text(json.dumps(auth_store, indent=2) + "\n", encoding="utf-8")
            auth_path.chmod(stat.S_IRUSR | stat.S_IWUSR)

    # ── Gateway Setup ────────────────────────────────────────────────

    def _setup_gateway(self):
        """Install and start hermes gateway service."""
        hermes_bin = Path.home() / ".local" / "bin" / "hermes"
        if not hermes_bin.exists():
            console.print("  [yellow]⚠[/yellow] hermes CLI not in PATH, skipping gateway setup")
            self.warnings.append("hermes CLI not found — run 'hermes gateway install' manually")
            return

        env = os.environ.copy()
        env["PATH"] = f"{hermes_bin.parent}:{env.get('PATH', '')}"

        # Install service
        try:
            subprocess.run(
                [str(hermes_bin), "gateway", "install"],
                capture_output=True,
                text=True,
                timeout=15,
                env=env,
            )
            console.print("  [green]✓[/green] Gateway service installed")
        except (subprocess.TimeoutExpired, FileNotFoundError) as exc:
            self.warnings.append(f"Gateway install failed: {exc}")
            return

        # Enable lingering
        user = os.environ.get("USER", "")
        if user:
            try:
                subprocess.run(
                    ["sudo", "loginctl", "enable-linger", user],
                    capture_output=True,
                    timeout=10,
                )
                console.print(f"  [green]✓[/green] Lingering enabled for {user}")
            except (subprocess.TimeoutExpired, FileNotFoundError):
                self.warnings.append(
                    f"Could not enable lingering. Run: sudo loginctl enable-linger {user}"
                )

        # Start gateway (use systemctl directly — hermes gateway restart can hang)
        try:
            subprocess.run(
                ["systemctl", "--user", "start", "hermes-gateway.service"],
                capture_output=True,
                timeout=10,
            )
            console.print("  [green]✓[/green] Gateway started")
            self.migrated.append("gateway: started")
        except (subprocess.TimeoutExpired, FileNotFoundError):
            self.warnings.append(
                "Gateway start failed — run: systemctl --user start hermes-gateway"
            )

    # ── Display ──────────────────────────────────────────────────────

    def _print_discovery(self, discovery: DiscoveryResult):
        """Print discovery results."""
        table = Table(show_header=False, box=None, padding=(0, 2))
        table.add_column("Key", style="dim")
        table.add_column("Value")

        table.add_row("Agents", ", ".join(a.id for a in discovery.agents) or "none")
        table.add_row("Channels", ", ".join(c.name for c in discovery.channels) or "none")
        table.add_row(
            "Credentials",
            f"{len(discovery.credentials)} found"
            if discovery.credentials
            else "none",
        )
        table.add_row(
            "Workspace files",
            ", ".join(discovery.workspace_files.keys()) or "none",
        )

        console.print(table)

        for w in discovery.warnings:
            console.print(f"  [yellow]⚠[/yellow] {w}")

    def _print_summary(self):
        """Print final migration summary."""
        console.print()
        console.print(Panel("Migration Summary", style="cyan bold"))

        if self.migrated:
            for item in self.migrated:
                console.print(f"  [green]✓[/green] {item}")

        if self.warnings:
            console.print()
            console.print("[yellow]Warnings:[/yellow]")
            for w in self.warnings:
                console.print(f"  [yellow]⚠[/yellow] {w}")

        if self.errors:
            console.print()
            console.print("[red]Errors:[/red]")
            for e in self.errors:
                console.print(f"  [red]✗[/red] {e}")

        console.print()
        console.print("[bold]Next steps:[/bold]")
        console.print("  1. Verify: hermes status")
        console.print("  2. Re-auth if needed: hermes model")
        console.print("  3. Send a test message via Telegram")
        console.print("  4. Approve pairing: hermes pairing approve telegram <CODE>")
        console.print("  5. Set home channel: /sethome in Telegram")
        console.print("  6. Check config: cat ~/.hermes/config.yaml")
