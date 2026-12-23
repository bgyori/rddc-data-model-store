"""Tests of loading snapshots into sheets, and of release sets."""

import json

import pytest
from cirro_api_client.v1.errors import BadRequestException
from cirro_api_client.v1.models import Status

from rddc_dms import db
from rddc_dms.adapters import ADAPTERS
from rddc_dms.build import build
from rddc_dms.model import TABLES, tables_key
from rddc_dms.sheets import SheetsError, all_of, equals

HP = "hp/2026-09-01/1"
SNOMEDCT = "snomedct/2026-09-01/1"


def rows(sheets, table, snapshot=HP, where=None):
    """Return the rows of a snapshot in a sheet of the dms namespace."""
    of_snapshot = equals("snapshot", snapshot)
    return sheets.rows(
        db.sheet_ids(sheets)[table],
        of_snapshot if where is None else all_of(of_snapshot, where))


def all_rows(sheets, table):
    return sheets.rows(db.sheet_ids(sheets)[table])


def test_sheets_keep_three_years_of_history(empty, cirro):
    assert {record["history"] for record in cirro.records.values()
            } == {(10_000, 26_280)}


def test_init_schema_creates_the_sheets_that_do_not_exist(sheets):
    with pytest.raises(ValueError, match="rddc-dms init-db"):
        db.sheet_ids(sheets)
    db.init_schema(sheets)
    listing = sheets.listing()
    assert {(sheet.namespace_name, sheet.table_name) for sheet in listing
            } == {("dms", table) for table in [
                *TABLES, "snapshot", "release_set", "release_member"]}
    assert "DMS term" in {sheet.name for sheet in listing}
    ids = db.sheet_ids(sheets)
    db.init_schema(sheets)
    assert db.sheet_ids(sheets) == ids


def test_load_stores_the_rows_of_a_snapshot_with_the_snapshot(loaded):
    assert len(rows(loaded, "term")) == 4
    assert len(rows(loaded, "term", SNOMEDCT)) == 4
    assert len(all_rows(loaded, "term")) == 8
    assert rows(loaded, "term")[0].keys() == {
        "_row_id", "snapshot", *TABLES["term"]}
    record, = rows(loaded, "snapshot")
    assert (record["snapshot"], record["prefix"], record["version"],
            record["build"]) == (HP, "hp", "2026-09-01", 1)
    assert record["loaded_at"].endswith("Z")
    assert json.loads(record["tables"])["tables"]["term"]["rows"] == 4
    assert json.loads(record["manifest"])["version"] == "2026-09-01"
    assert db.loaded_snapshots(loaded, [HP, SNOMEDCT, "hp/2026-09-01/9"]
                               ) == {HP, SNOMEDCT}


def test_load_keeps_nulls_and_values(loaded):
    terms = rows(loaded, "term")
    # The rows of a snapshot are stored in the order of their CURIEs
    assert [term["curie"] for term in terms] == sorted(
        term["curie"] for term in terms)
    assert {"curie": "hp:0000001", "name": "obsolete abnormality",
            "definition": None, "obsolete": True}.items() <= terms[0].items()
    seizure = [term for term in terms if term["curie"] == "hp:0001250"][0]
    assert seizure["definition"] == (
        'An intermittent "abnormality" of nervous system physiology.')
    distances = {row["ancestor"]: row["distance"] for row in rows(
        loaded, "ancestor", where=equals("curie", "hp:0001250"))}
    assert distances == {"hp:0001250": 0, "hp:0012638": 1, "hp:0000118": 2}


def test_loading_a_snapshot_twice_fails(loaded, releases):
    with pytest.raises(ValueError, match=f"{HP} is loaded"):
        db.load(loaded, releases, HP)
    assert len(rows(loaded, "term")) == 4


def test_loads_of_a_snapshot_at_the_same_time_are_noticed(
        releases, empty, monkeypatch):
    snapshot = build(releases, "hp", "2026-09-01")["snapshot"]
    append = empty.append

    def append_after_another_load(files):
        # Another load runs after this one has checked that the snapshot is
        # not loaded and has deleted its rows
        monkeypatch.undo()
        db.load(empty, releases, snapshot)
        append(files)

    monkeypatch.setattr(empty, "append", append_after_another_load)
    with pytest.raises(ValueError, match="has 8 rows in term, not the 4"):
        db.load(empty, releases, snapshot)
    db.unload(empty, snapshot)
    db.load(empty, releases, snapshot)
    assert len(rows(empty, "term")) == 4


def test_load_checks_files_before_it_stores_rows(releases, empty):
    snapshot = build(releases, "hp", "2026-09-01")["snapshot"]
    path = releases.root / tables_key(snapshot, "subset.tsv.gz")
    path.write_bytes(path.read_bytes() + b"\n")
    with pytest.raises(ValueError, match="does not match tables.json"):
        db.load(empty, releases, snapshot)
    assert all(all_rows(empty, table) == [] for table in db.COLUMNS)


def test_failed_load_can_be_run_again(releases, empty, cirro, monkeypatch):
    snapshot = build(releases, "hp", "2026-09-01")["snapshot"]
    trigger = cirro.trigger_ingest

    def fail_at_mapping(project_id, sheet_id, request):
        job = trigger(project_id, sheet_id, request)
        if sheet_id.endswith("mapping"):
            cirro.records[sheet_id]["jobs"][-1].update(
                status=Status.FAILED, error="No space")
        return job

    monkeypatch.setattr(cirro, "trigger_ingest", fail_at_mapping)
    with pytest.raises(SheetsError, match="mapping.parquet: No space"):
        db.load(empty, releases, snapshot)
    monkeypatch.undo()
    assert len(rows(empty, "term")) == 4
    assert rows(empty, "mapping") == rows(empty, "snapshot") == []
    assert db.loaded_snapshots(empty, [snapshot]) == set()
    with pytest.raises(ValueError, match="is not loaded"):
        db.create_release_set(empty, "test-1", [snapshot])
    db.load(empty, releases, snapshot)
    assert len(rows(empty, "term")) == 4
    assert db.loaded_snapshots(empty, [snapshot]) == {snapshot}


def test_unload_deletes_the_rows_of_a_failed_load(releases, empty,
                                                  monkeypatch):
    snapshot = build(releases, "hp", "2026-09-01")["snapshot"]
    monkeypatch.setattr(empty, "insert", None)
    with pytest.raises(TypeError):
        db.load(empty, releases, snapshot)
    db.unload(empty, snapshot)
    assert all(all_rows(empty, table) == [] for table in db.COLUMNS)


def test_snapshots_of_one_release_are_kept_apart(loaded, releases):
    second = build(releases, "hp", "2026-09-01")["snapshot"]
    assert second == "hp/2026-09-01/2"
    db.load(loaded, releases, second)
    assert len(rows(loaded, "term")) == len(rows(loaded, "term", second)) == 4
    db.unload(loaded, second)
    assert rows(loaded, "term", second) == []
    assert len(rows(loaded, "term")) == 4


def test_release_set_rules(loaded):
    with pytest.raises(ValueError, match="test-1 exists"):
        db.create_release_set(loaded, "test-1", [HP])
    with pytest.raises(ValueError, match="hp/2026-09-01/9 is not loaded"):
        db.create_release_set(loaded, "test-2", ["hp/2026-09-01/9"])
    with pytest.raises(ValueError, match="two snapshots of hp"):
        db.create_release_set(loaded, "test-2", [HP, HP])
    with pytest.raises(ValueError, match="at least one snapshot"):
        db.create_release_set(loaded, "test-2", [])
    # A failed creation leaves no release set behind
    assert [r["name"] for r in db.list_release_sets(loaded)] == ["test-1"]
    release_set = db.get_release_set(loaded, "test-1")
    assert release_set["members"] == [
        {"prefix": "hp", "snapshot": HP},
        {"prefix": "snomedct", "snapshot": SNOMEDCT}]
    assert release_set["created_at"].endswith("Z")
    assert db.get_release_set(loaded, "test-2") is None


def test_release_set_and_member_rows(loaded):
    record, = all_rows(loaded, "release_set")
    assert record["name"] == "test-1"
    ids = db.sheet_ids(loaded)
    assert [(row["release_set"], row["prefix"], row["snapshot"],
             row["member"]) for row in all_rows(loaded, "release_member")
            ] == [("test-1", "hp", HP, "test-1/hp"),
                  ("test-1", "snomedct", SNOMEDCT, "test-1/snomedct")]
    # Sheets refuses a second release set of a name and a second snapshot
    # of a prefix in a release set, also from a request that this package
    # did not make
    with pytest.raises(BadRequestException, match="unique column 'name'"):
        loaded.insert(ids["release_set"], [
            {"name": "test-1", "created_at": "2026-12-01T00:00:00Z"}])
    with pytest.raises(BadRequestException, match="unique column 'member'"):
        loaded.insert(ids["release_member"], [
            {"release_set": "test-1", "prefix": "hp",
             "snapshot": "hp/2026-09-01/2", "member": "test-1/hp"}])
    assert len(all_rows(loaded, "release_member")) == 2


def test_release_sets_created_at_the_same_moment_do_not_merge(
        loaded, monkeypatch):
    insert = loaded.insert

    def insert_after_another(sheet_id, new):
        # Another creation of the release set finishes after this one has
        # checked that there is no release set of the name
        monkeypatch.undo()
        db.create_release_set(loaded, "test-2", [HP])
        insert(sheet_id, new)

    monkeypatch.setattr(loaded, "insert", insert_after_another)
    with pytest.raises(ValueError, match="test-2 exists"):
        db.create_release_set(loaded, "test-2", [SNOMEDCT])
    assert db.get_release_set(loaded, "test-2")["members"] == [
        {"prefix": "hp", "snapshot": HP}]


def test_release_set_is_not_left_without_members(loaded, monkeypatch):
    insert = loaded.insert

    def fail_at_members(sheet_id, new):
        if sheet_id == db.sheet_ids(loaded)["release_member"]:
            raise SheetsError("The members were not stored")
        insert(sheet_id, new)

    monkeypatch.setattr(loaded, "insert", fail_at_members)
    with pytest.raises(SheetsError):
        db.create_release_set(loaded, "test-2", [HP])
    assert [r["name"] for r in db.list_release_sets(loaded)] == ["test-1"]


def test_release_sets_before_any_is_created(empty):
    assert db.list_release_sets(empty) == []
    assert db.get_release_set(empty, "test-1") is None
    with pytest.raises(ValueError, match="No release set"):
        db.delete_release_set(empty, "test-1")


def test_unload(loaded):
    with pytest.raises(ValueError, match="is in release set test-1"):
        db.unload(loaded, HP)
    db.delete_release_set(loaded, "test-1")
    assert all_rows(loaded, "release_member") == []
    db.unload(loaded, HP)
    assert all(rows(loaded, table) == [] for table in db.COLUMNS
               if table not in ("release_set", "release_member"))
    assert len(rows(loaded, "term", SNOMEDCT)) == 4
    assert db.loaded_snapshots(loaded, [HP, SNOMEDCT]) == {SNOMEDCT}
    with pytest.raises(ValueError, match="not loaded"):
        db.unload(loaded, HP)
    with pytest.raises(ValueError, match="No release set"):
        db.delete_release_set(loaded, "test-1")


def test_interrupted_unload_can_be_run_again(loaded, monkeypatch):
    db.delete_release_set(loaded, "test-1")
    delete_with = loaded.delete_with

    def fail_at_mapping(sheet_id, column, value):
        if sheet_id == db.sheet_ids(loaded)["mapping"]:
            raise SheetsError("The mappings were not deleted")
        return delete_with(sheet_id, column, value)

    monkeypatch.setattr(loaded, "delete_with", fail_at_mapping)
    with pytest.raises(SheetsError):
        db.unload(loaded, HP)
    monkeypatch.undo()
    # The snapshot is not loaded once some of its rows are deleted
    assert rows(loaded, "term") == []
    assert len(rows(loaded, "mapping")) == 3
    assert db.loaded_snapshots(loaded, [HP]) == set()
    db.unload(loaded, HP)
    assert rows(loaded, "mapping") == rows(loaded, "snapshot") == []


def test_load_keeps_texts_with_special_characters(releases, empty,
                                                  monkeypatch):
    definition = ('Tab\there, "quoted", a line\nbreak and\r\nanother, '
                  "it's 100% \\N \\t, ünïcode ")
    texts = ["007", "true", "NULL", " padded ", "a\tb", '"', "1e5", "NA"]

    class Adapter:
        __name__ = "test"

        @staticmethod
        def read(paths, prefix):
            yield "term", ("hp:1", "A name", definition, False)
            for text in texts:
                yield "synonym", ("hp:1", text, "exact", None, None)

    monkeypatch.setitem(ADAPTERS, "hp", Adapter)
    snapshot = build(releases, "hp", "2026-09-01")["snapshot"]
    db.load(empty, releases, snapshot)
    term, = rows(empty, "term")
    assert term["definition"] == definition
    synonyms = rows(empty, "synonym")
    assert sorted(row["text"] for row in synonyms) == sorted(texts)
    assert {row["type"] for row in synonyms} == {None}
