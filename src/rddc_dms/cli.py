"""Command-line interface: rddc-dms COMMAND --help for details."""

import json
import logging
import re
from collections import defaultdict
from pathlib import Path

import click
from cirro_api_client.v1.errors import CirroException

from rddc_dms import db
from rddc_dms.adapters import ADAPTERS
from rddc_dms.build import build as build_snapshot
from rddc_dms.fetch import fetch as fetch_release
from rddc_dms.fetch import upload
from rddc_dms.registry import load_registry
from rddc_dms.sheets import SheetsError, open_sheets
from rddc_dms.store import open_store

logger = logging.getLogger(__name__)


@click.group()
def main():
    """Fetch, build and load versioned ontologies and terminologies.

    Settings are read from environment variables: DMS_HOME (local files,
    by default ~/.data/rddc_dms), DMS_STORE (a directory or s3:// URL),
    DMS_CIRRO_PROJECT (the Cirro project to load into), DMS_REGISTRY and
    UMLS_API_KEY. Cirro is signed in to as `cirro configure` saved it, or
    as the OAuth app in CIRRO_CLIENT_ID and CIRRO_CLIENT_SECRET.
    """
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    # urllib3 logs request URLs, which can contain the UMLS API key
    logging.getLogger("urllib3").setLevel(logging.WARNING)


@main.command()
@click.argument("prefixes", nargs=-1)
@click.option("--version", help="Release to fetch instead of the latest.")
@click.option("--all", "fetch_all", is_flag=True,
              help="Fetch every prefix that has an adapter.")
def fetch(prefixes, version, fetch_all):
    """Download the latest releases of resources into the store."""
    registry = load_registry()
    store = open_store()
    failed = []
    for prefix in sorted(ADAPTERS) if fetch_all else prefixes:
        try:
            manifest = fetch_release(store, _entry(registry, prefix), version)
        except Exception as error:
            logger.error("%s: %s", prefix, error)
            failed.append(prefix)
            continue
        if manifest:
            click.echo(f"Fetched {prefix} {manifest['version']}")
    if failed:
        raise click.ClickException(f"Failed: {', '.join(failed)}")


@main.command()
@click.argument("prefix")
@click.argument("version")
@click.argument("files", nargs=-1, required=True,
                type=click.Path(exists=True, dir_okay=False, path_type=Path))
@click.option("--source-url", required=True,
              help="Where the files were obtained.")
def register(prefix, version, files, source_url):
    """Upload release files obtained by hand."""
    entry = _entry(load_registry(), prefix)
    upload(open_store(), entry, version, list(files), "MANUAL", [source_url])
    click.echo(f"Registered {prefix} {version}")


@main.command()
@click.argument("prefix")
@click.argument("version")
def build(prefix, version):
    """Build a new snapshot of a release in the store."""
    info = build_snapshot(open_store(), prefix, version)
    click.echo(f"Built {info['snapshot']}")


@main.command(name="list")
def list_store():
    """List the releases in the store and their snapshot builds."""
    releases = defaultdict(list)
    for key in open_store().keys(""):
        if match := re.fullmatch(r"raw/([^/]+)/([^/]+)/manifest\.json", key):
            releases.setdefault(match.groups(), [])
        elif match := re.fullmatch(
                r"tables/([^/]+)/([^/]+)/(\d+)/tables\.json", key):
            releases[match.groups()[:2]].append(int(match.group(3)))
    for (prefix, version), builds in sorted(releases.items()):
        built = ", ".join(map(str, sorted(builds))) or "none"
        click.echo(f"{prefix}\t{version}\tbuilds: {built}")


@main.command(name="init-db")
def init_db():
    """Create the sheets of the dms namespace in the Cirro project."""
    _run(db.init_schema, _run(open_sheets))
    click.echo("Created the sheets of dms")


@main.command()
@click.argument("snapshots", nargs=-1, required=True)
def load(snapshots):
    """Load snapshots from the store into the sheets."""
    store = open_store()
    sheets = _run(open_sheets)
    for snapshot in snapshots:
        _run(db.load, sheets, store, snapshot)
        click.echo(f"Loaded {snapshot}")


@main.command()
@click.argument("snapshot")
def unload(snapshot):
    """Delete a snapshot's rows. The snapshot stays in the store."""
    _run(db.unload, _run(open_sheets), snapshot)
    click.echo(f"Unloaded {snapshot}")


@main.group()
def release():
    """Manage release sets: named sets of snapshots that consumers pin."""


@release.command(name="create")
@click.argument("name")
@click.argument("snapshots", nargs=-1, required=True)
def release_create(name, snapshots):
    """Create a release set of loaded snapshots."""
    _run(db.create_release_set, _run(open_sheets), name, list(snapshots))
    click.echo(f"Created {name}")


@release.command(name="delete")
@click.argument("name")
def release_delete(name):
    """Delete a release set. Its snapshots stay loaded."""
    _run(db.delete_release_set, _run(open_sheets), name)
    click.echo(f"Deleted {name}")


@release.command(name="list")
def release_list():
    """List release sets and their members."""
    release_sets = _run(db.list_release_sets, _run(open_sheets))
    click.echo(json.dumps(release_sets, indent=2))


def _entry(registry: dict, prefix: str) -> dict:
    if prefix not in registry:
        raise click.ClickException(f"{prefix} is not in the registry")
    return registry[prefix]


def _run(function, *args):
    """Call a function, showing data and Sheets errors as an error message."""
    try:
        return function(*args)
    except (ValueError, SheetsError, CirroException) as error:
        raise click.ClickException(str(error)) from None
