"""CLI entry point for oc2hermes."""

import argparse
import sys

from oc2hermes import __version__
from oc2hermes.migrate import Migrator


def main():
    parser = argparse.ArgumentParser(
        prog="oc2hermes",
        description="Migrate from OpenClaw to Hermes Agent",
    )
    parser.add_argument("--version", action="version", version=f"oc2hermes {__version__}")
    parser.add_argument("--dry-run", action="store_true", help="Preview changes without writing")
    parser.add_argument("-v", "--verbose", action="store_true", help="Verbose output")
    parser.add_argument("-a", "--agent", metavar="ID", help="Migrate a specific agent by ID")
    parser.add_argument("--no-start", action="store_true", help="Don't start hermes gateway")
    parser.add_argument("--no-backup", action="store_true", help="Skip backup creation")
    parser.add_argument(
        "--tenant-env",
        metavar="PATH",
        help="Path to system tenant env file (default: /etc/openclaw-tenants/{user}.env)",
    )
    parser.add_argument(
        "--config",
        metavar="PATH",
        help="Path to oc2hermes config file (default: ~/.oc2hermes.yaml)",
    )

    args = parser.parse_args()

    migrator = Migrator(
        agent_id=args.agent,
        dry_run=args.dry_run,
        verbose=args.verbose,
        no_start=args.no_start,
        no_backup=args.no_backup,
        tenant_env_path=args.tenant_env,
        config_path=args.config,
    )

    success = migrator.run()
    sys.exit(0 if success else 1)


if __name__ == "__main__":
    main()
