# Inspects and restores the restic repository on sirius.
# Use as:
#   uv run scripts/restore-tools.py status
#   uv run scripts/restore-tools.py restore <target-dir>
#   uv run scripts/restore-tools.py restore <target-dir> --tag <tag> --subfolder <path>

import getpass
import os
import subprocess
import sys
from datetime import date, datetime, timedelta
from pathlib import Path, PurePosixPath
from typing import Annotated

import typer
import yaml
from pydantic import BaseModel, ConfigDict, TypeAdapter

REPO_DIR = Path(__file__).resolve().parent.parent


class Model(BaseModel):
    # The files contain many more keys, only the ones used here are declared.
    model_config = ConfigDict(extra="ignore", strict=True, frozen=True)


class PolarisVars(Model):
    backup_repository: str


class PolarisVault(Model):
    vault_restic_sirius_password: str


class SharedVault(Model):
    vault_sirius_rest_server_polaris_login: str


class Snapshot(Model):
    id: str
    time: datetime
    paths: list[str]
    tags: list[str] = []


class Stats(Model):
    total_size: int


app = typer.Typer(no_args_is_help=True)


@app.command()
def status() -> None:
    """Show the latest snapshot and size of each tag, and how the repository grew."""
    env = restic_env()
    snapshots = load_snapshots(env)
    # The size is the deduplicated data referenced by all snapshots of a tag. Data shared
    # between tags is counted for each of them.
    print("Tags:")
    for tag, snapshot in sorted(latest_by_tag(snapshots).items()):
        size = raw_data_size(env, [s.id for s in snapshots if tag in s.tags])
        print(f"  {tag:<20} {snapshot.time:%Y-%m-%d %H:%M}  {format_size(size):>10}", flush=True)

    # Size of the deduplicated data referenced by all snapshots up to the end of each period.
    # Periods are days for the last week and weeks before that. Data of snapshots that have
    # been removed already is not included.
    print("Repository size:")
    first_daily = date.today() - timedelta(days=6)
    periods: dict[str, list[str]] = {}
    ids: list[str] = []
    for snapshot in snapshots:
        ids.append(snapshot.id)
        day = snapshot.time.date()
        if day >= first_daily:
            label = f"{day}"
        else:
            label = f"week of {day - timedelta(days=day.weekday())}"
        periods[label] = list(ids)
    previous_size = 0
    for label, period_ids in periods.items():
        size = raw_data_size(env, period_ids)
        growth = format_size(size - previous_size)
        print(f"  {label:<20} {format_size(size):>10}  (+{growth})", flush=True)
        previous_size = size


@app.command()
def restore(
    target: Path,
    tag: Annotated[
        str | None, typer.Option(help="Only restore the latest snapshot of this tag.")
    ] = None,
    subfolder: Annotated[
        str | None,
        typer.Option(help="Only restore this folder, relative to the backed up directory."),
    ] = None,
) -> None:
    """Restore the latest snapshot of each tag into the target directory."""
    if subfolder is not None and tag is None:
        raise typer.BadParameter("--subfolder requires --tag")
    env = restic_env()
    latest = latest_by_tag(load_snapshots(env))
    if tag is not None:
        if tag not in latest:
            raise typer.BadParameter(f"unknown tag {tag!r}, available: {', '.join(sorted(latest))}")
        latest = {tag: latest[tag]}
    for snapshot_tag, snapshot in sorted(latest.items()):
        print(f"Restoring {snapshot_tag} from {snapshot.time}", flush=True)
        # Restores the content of the backed up directory without its full path.
        source_path = PurePosixPath(snapshot.paths[0])
        target_dir = target / snapshot_tag
        if subfolder is not None:
            # The subfolder keeps its relative path below the tag directory.
            relative = PurePosixPath(subfolder.strip("/"))
            source_path /= relative
            target_dir /= relative
        source = f"{snapshot.id}:{source_path}"
        subprocess.run(
            ["restic", "restore", source, "--target", target_dir, "--verify"],
            env=env,
            check=True,
        )


def restic_env() -> dict[str, str]:
    password = getpass.getpass("Vault password: ")
    polaris_vars = PolarisVars.model_validate(
        yaml.safe_load((REPO_DIR / "host_vars/polaris/vars.yml").read_text())
    )
    polaris_vault = PolarisVault.model_validate(
        read_vault(REPO_DIR / "host_vars/polaris/vault.yml", password)
    )
    shared_vault = SharedVault.model_validate(
        read_vault(REPO_DIR / "group_vars/all/vault.yml", password)
    )
    return dict(os.environ) | {
        "RESTIC_REPOSITORY": polaris_vars.backup_repository,
        "RESTIC_REST_USERNAME": "polaris",
        "RESTIC_REST_PASSWORD": shared_vault.vault_sirius_rest_server_polaris_login,
        "RESTIC_PASSWORD": polaris_vault.vault_restic_sirius_password,
    }


def load_snapshots(env: dict[str, str]) -> list[Snapshot]:
    # Sorted by time, oldest first.
    result = subprocess.run(
        ["restic", "snapshots", "--json"], env=env, stdout=subprocess.PIPE, text=True, check=True
    )
    snapshots = TypeAdapter(list[Snapshot]).validate_json(result.stdout)
    return sorted(snapshots, key=lambda s: s.time)


def latest_by_tag(snapshots: list[Snapshot]) -> dict[str, Snapshot]:
    # Expects snapshots sorted by time, later snapshots replace earlier ones with the same tag.
    latest: dict[str, Snapshot] = {}
    for snapshot in snapshots:
        for tag in snapshot.tags:
            latest[tag] = snapshot
    return latest


def raw_data_size(env: dict[str, str], snapshot_ids: list[str]) -> int:
    result = subprocess.run(
        ["restic", "stats", "--mode", "raw-data", "--json", *snapshot_ids],
        env=env,
        stdout=subprocess.PIPE,
        text=True,
        check=True,
    )
    return Stats.model_validate_json(result.stdout).total_size


def format_size(size: int) -> str:
    value = float(size)
    for unit in ["B", "KiB", "MiB", "GiB"]:
        if value < 1024:
            return f"{value:.1f} {unit}"
        value /= 1024
    return f"{value:.1f} TiB"


def read_vault(path: Path, password: str) -> object:
    result = subprocess.run(
        ["ansible-vault", "view", "--vault-password-file", "/dev/stdin", path],
        input=password,
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode != 0:
        if "Decryption failed" in result.stderr:
            print("Wrong vault password.", file=sys.stderr)
        else:
            print(result.stderr, file=sys.stderr)
        raise typer.Exit(1)
    return yaml.safe_load(result.stdout)


if __name__ == "__main__":
    app()
