"""Load snapshots into Cirro Sheets and manage release sets.

The dms namespace of a Cirro project has a sheet for each table of the data
model, in which every row has its snapshot. It also has a sheet of the
snapshots, a sheet of the release sets and a sheet of their members.

Sheets has no transaction over several sheets. A snapshot is loaded once it
has a row in the snapshot sheet, which is stored after all of its other rows.
"""

import json
import re
import tempfile
from collections.abc import Iterable
from pathlib import Path

from cirro_api_client.v1.errors import BadRequestException
from cirro_api_client.v1.models import ColumnDataType, ColumnDef

from rddc_dms import utc_now
from rddc_dms.model import (
    NULLABLE,
    TABLES,
    TYPES,
    parse_snapshot,
    raw_key,
    sha256,
    tables_key,
)
from rddc_dms.sheets import Sheets, equals
from rddc_dms.store import Store

NAMESPACE = "dms"
SNAPSHOT = "snapshot"
RELEASE_SET = "release_set"
RELEASE_MEMBER = "release_member"

# Columns of each sheet, in order
COLUMNS = {
    SNAPSHOT: ("snapshot", "prefix", "version", "build", "manifest", "tables",
               "loaded_at"),
    RELEASE_SET: ("name", "created_at"),
    # A release set has one snapshot of a prefix. Sheets keeps the values of
    # one column unique, not of several together, so the member column has
    # the release set and the prefix as one value, NAME/PREFIX.
    RELEASE_MEMBER: ("release_set", "prefix", "snapshot", "member"),
    **{table: ("snapshot", *columns) for table, columns in TABLES.items()},
}

_TYPES = {**TYPES, (SNAPSHOT, "build"): "INTEGER"}
# Columns in which Sheets refuses a value that the sheet already has
_UNIQUE = {(SNAPSHOT, "snapshot"), (RELEASE_SET, "name"),
           (RELEASE_MEMBER, "member")}


def init_schema(sheets: Sheets) -> None:
    """Create the sheets of the dms namespace that do not exist."""
    found = _found(sheets)
    for table in COLUMNS:
        if table not in found:
            sheets.create(
                f"DMS {table}", NAMESPACE, table, _columns(table),
                f"The {table} table of the RDDC Data Model Store. Written "
                f"by rddc-dms, do not edit.")


def sheet_ids(sheets: Sheets) -> dict[str, str]:
    """Return the IDs of the sheets of the dms namespace by table."""
    found = _found(sheets)
    if missing := [table for table in COLUMNS if table not in found]:
        raise ValueError(
            f"The project has no sheet {NAMESPACE}.{missing[0]}: create the "
            f"sheets with rddc-dms init-db")
    return found


def load(sheets: Sheets, store: Store, snapshot: str) -> None:
    """Load the tables of a snapshot from the store.

    A load that failed can be run again: it first deletes what was stored.
    """
    prefix, version, build = parse_snapshot(snapshot)
    info = store.get_json(tables_key(snapshot, "tables.json"))
    manifest = store.get_json(raw_key(prefix, version, "manifest.json"))
    ids = sheet_ids(sheets)
    if loaded_snapshots(sheets, [snapshot], ids):
        raise ValueError(f"{snapshot} is loaded")
    with tempfile.TemporaryDirectory() as tmp:
        # All files are written and checked before a row is stored
        files = _write_parquet(store, snapshot, info, Path(tmp))
        _delete_content(sheets, ids, snapshot)
        sheets.append({ids[table]: path for table, path in files.items()})
    # More rows are stored if the snapshot was loaded twice at the same time
    for table in TABLES:
        stored = sheets.count(ids[table], equals("snapshot", snapshot))
        if stored != info["tables"][table]["rows"]:
            raise ValueError(
                f"{snapshot} has {stored} rows in {table}, not the "
                f"{info['tables'][table]['rows']} of tables.json. Unload it "
                f"and load it again")
    sheets.insert(ids[SNAPSHOT], [{
        "snapshot": snapshot, "prefix": prefix, "version": version,
        "build": build, "manifest": json.dumps(manifest),
        "tables": json.dumps(info), "loaded_at": utc_now()}])


def unload(sheets: Sheets, snapshot: str) -> None:
    """Delete a snapshot's rows, unless a release set has the snapshot.

    It also deletes the rows of a load that did not finish.
    """
    ids = sheet_ids(sheets)
    members = sheets.rows(ids[RELEASE_MEMBER], equals("snapshot", snapshot))
    if members:
        names = sorted({row["release_set"] for row in members})
        raise ValueError(f"{snapshot} is in release set {', '.join(names)}")
    # The snapshot's own row goes first: it is not loaded from then on, and
    # an unload that is interrupted can be run again
    deleted = sheets.delete_with(ids[SNAPSHOT], "snapshot", snapshot)
    if not _delete_content(sheets, ids, snapshot) + deleted:
        raise ValueError(f"{snapshot} is not loaded")


def loaded_snapshots(sheets: Sheets, snapshots: Iterable[str],
                     ids: dict[str, str] | None = None) -> set[str]:
    """Return those of the given snapshots that are loaded."""
    ids = ids or sheet_ids(sheets)
    rows = sheets.rows_with(ids[SNAPSHOT], "snapshot", snapshots)
    return {row["snapshot"] for row in rows}


def create_release_set(sheets: Sheets, name: str,
                       snapshots: list[str]) -> None:
    """Create a release set of loaded snapshots, at most one per prefix."""
    if not snapshots:
        raise ValueError("A release set needs at least one snapshot")
    members = {}
    for snapshot in snapshots:
        prefix = parse_snapshot(snapshot)[0]
        if prefix in members:
            raise ValueError(f"{name} would have two snapshots of {prefix}")
        members[prefix] = snapshot
    ids = sheet_ids(sheets)
    found = loaded_snapshots(sheets, snapshots, ids)
    for snapshot in snapshots:
        if snapshot not in found:
            raise ValueError(f"{snapshot} is not loaded")
    where = equals("name", name)
    if sheets.rows(ids[RELEASE_SET], where):
        raise ValueError(f"Release set {name} exists")
    # Sheets keeps the name unique: of two release sets of one name that
    # are created at the same moment, it refuses one here
    try:
        sheets.insert(ids[RELEASE_SET],
                      [{"name": name, "created_at": utc_now()}])
    except BadRequestException as error:
        if sheets.rows(ids[RELEASE_SET], where):
            raise ValueError(f"Release set {name} exists") from error
        raise
    try:
        # One request, so all members are stored or none. A prefix has no
        # slash, so no two members have the same value.
        sheets.insert(ids[RELEASE_MEMBER], [
            {"release_set": name, "prefix": prefix, "snapshot": snapshot,
             "member": f"{name}/{prefix}"}
            for prefix, snapshot in members.items()])
    except Exception:
        # The release set is not left without members
        sheets.delete_with(ids[RELEASE_SET], "name", name)
        raise


def delete_release_set(sheets: Sheets, name: str) -> None:
    """Delete a release set."""
    ids = sheet_ids(sheets)
    if not sheets.rows(ids[RELEASE_SET], equals("name", name)):
        raise ValueError(f"No release set {name}")
    # The members go first, so no member is left without its release set
    sheets.delete_with(ids[RELEASE_MEMBER], "release_set", name)
    sheets.delete_with(ids[RELEASE_SET], "name", name)


def get_release_set(sheets: Sheets, name: str,
                    ids: dict[str, str] | None = None) -> dict | None:
    """Return a release set with its members, or None if there is none."""
    ids = ids or sheet_ids(sheets)
    found = sheets.rows(ids[RELEASE_SET], equals("name", name))
    if not found:
        return None
    members = sheets.rows(ids[RELEASE_MEMBER], equals("release_set", name))
    return _release_sets(found, members)[0]


def list_release_sets(sheets: Sheets) -> list[dict]:
    """Return all release sets with their members."""
    ids = sheet_ids(sheets)
    return _release_sets(sheets.rows(ids[RELEASE_SET]),
                         sheets.rows(ids[RELEASE_MEMBER]))


def _found(sheets: Sheets) -> dict[str, str]:
    """Return the IDs of the sheets that the dms namespace has, by table."""
    return {sheet.table_name: sheet.id for sheet in sheets.listing()
            if sheet.namespace_name == NAMESPACE}


def _columns(table: str) -> list[ColumnDef]:
    """Return the column definitions of a sheet."""
    return [ColumnDef(
        name=column,
        data_type=ColumnDataType(_TYPES.get((table, column), "STRING")),
        required=(table, column) not in NULLABLE,
        unique=(table, column) in _UNIQUE)
        for column in COLUMNS[table]]


def _delete_content(sheets: Sheets, ids: dict[str, str], snapshot: str
                    ) -> int:
    """Delete a snapshot's rows of all tables, and return their number."""
    return sum(sheets.delete_with(ids[table], "snapshot", snapshot)
               for table in TABLES)


def _release_sets(rows: list[dict], members: list[dict]) -> list[dict]:
    """Return release sets with their members, from rows of the sheets."""
    release_sets = {row["name"]: {
        "name": row["name"], "created_at": row["created_at"], "members": []}
        for row in sorted(rows, key=lambda row: row["name"])}
    for row in sorted(members, key=lambda row: row["prefix"]):
        if row["release_set"] in release_sets:
            release_sets[row["release_set"]]["members"].append(
                {"prefix": row["prefix"], "snapshot": row["snapshot"]})
    return list(release_sets.values())


def _write_parquet(store: Store, snapshot: str, info: dict,
                   out: Path) -> dict[str, Path]:
    """Write a Parquet file of a snapshot's rows for each table.

    The files have the columns and column types of the sheets, so Sheets
    does not guess them. Rows are sorted by their columns in order, which
    puts the rows of a CURIE next to each other.
    """
    import duckdb

    # The files of a sheet are staged in one place, also those of another
    # snapshot that is loaded at the same time
    stem = re.sub(r"[^A-Za-z0-9.-]+", "_", snapshot)
    files = {}
    with duckdb.connect(str(out / "sort.duckdb")) as conn:
        for table, columns in TABLES.items():
            path = store.get(tables_key(snapshot, f"{table}.tsv.gz"))
            if sha256(path) != info["tables"][table]["sha256"]:
                raise ValueError(f"{path} does not match tables.json")
            types = ", ".join(
                f"'{column}': '{_TYPES.get((table, column), 'STRING')}'"
                for column in columns)
            files[table] = out / f"{stem}.{table}.parquet"
            target = str(files[table]).replace("'", "''")
            # The dialect that build writes, with empty values as nulls
            conn.execute(
                f"COPY (SELECT ? AS snapshot, * FROM read_csv(?, "
                f"columns = {{{types}}}, header = true, delim = '\t', "
                f"quote = '\"', escape = '\"', nullstr = '') ORDER BY ALL) "
                f"TO '{target}' (FORMAT parquet, COMPRESSION zstd)",
                [snapshot, str(path)])
    return files
