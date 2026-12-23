"""Tests of reading and writing sheets through the Cirro SDK."""

import duckdb
import pytest
from cirro_api_client.v1.errors import BadRequestException
from cirro_api_client.v1.models import (
    ColumnDataType,
    ColumnDef,
    SheetJobType,
    Status,
)

from rddc_dms.sheets import (
    Sheets,
    SheetsError,
    all_of,
    any_of,
    equals,
    is_in,
    literal,
    open_sheets,
)

COLUMNS = [ColumnDef(name="curie", data_type=ColumnDataType.STRING,
                     required=True),
           ColumnDef(name="name", data_type=ColumnDataType.STRING),
           ColumnDef(name="distance", data_type=ColumnDataType.INTEGER)]


@pytest.fixture
def sheet(sheets) -> str:
    """Return the ID of a sheet with ten rows, a:0 to a:9."""
    sheet_id = sheets.create("Terms", "test", "term", COLUMNS, "For tests")
    sheets.insert(sheet_id, [{"curie": f"a:{i}", "name": f"Name {i}",
                              "distance": i} for i in range(10)])
    return sheet_id


def parquet(tmp_path, rows: str, name: str = "rows.parquet"):
    """Write a Parquet file of (curie, name, distance) rows, given as SQL."""
    path = tmp_path / name
    duckdb.execute(
        f"COPY (SELECT * FROM (VALUES {rows}) t(curie, name, distance)) "
        f"TO '{path}' (FORMAT parquet)")
    return path


def test_rows_are_read_page_by_page_in_stored_order(sheets, sheet, cirro):
    sheets.page_size = 3
    rows = sheets.rows(sheet)
    assert [row["curie"] for row in rows] == [f"a:{i}" for i in range(10)]
    assert len(cirro.queries) == 4
    assert rows[0].keys() == {"_row_id", "curie", "name", "distance"}
    assert sheets.rows(sheet, equals("curie", "b:1")) == []
    # The row count that Sheets reports for a whole sheet can be an old one
    cirro.stored_row_count = 0
    assert len(sheets.rows(sheet)) == 10


def test_filters(sheets, sheet):
    def curies(where):
        return [row["curie"] for row in sheets.rows(sheet, where)]

    assert curies(equals("distance", 3)) == ["a:3"]
    assert curies(is_in("curie", ["a:1", "a:8", "b:1"])) == ["a:1", "a:8"]
    assert curies(any_of(equals("curie", "a:2"), equals("name", "Name 5"))
                  ) == ["a:2", "a:5"]
    assert curies(all_of(is_in("curie", ["a:5", "a:6"]),
                         equals("distance", 6))) == ["a:6"]
    assert sheets.count(sheet, is_in("curie", ["a:1", "a:8"])) == 2


def test_query_and_literal(sheets, sheet):
    text = "it's 100% \\N; -- '' \"x\""
    sheets.insert(sheet, [{"curie": "q:1", "name": text}])
    assert sheets.query("SELECT curie, name FROM test.term WHERE name = "
                        + literal(text), 5) == [{"curie": "q:1",
                                                 "name": text}]


def test_rows_with_any_number_of_values(sheets, sheet, cirro):
    with pytest.raises(BadRequestException, match="maximum of 1000"):
        sheets.rows(sheet, is_in("curie", [f"a:{i}" for i in range(1001)]))
    requests = len(cirro.queries)
    values = [f"a:{i}" for i in range(5, 2400)] + ["a:5"]
    assert [row["curie"] for row in sheets.rows_with(sheet, "curie", values)
            ] == ["a:5", "a:6", "a:7", "a:8", "a:9"]
    assert len(cirro.queries) - requests == 3
    assert sheets.rows_with(sheet, "curie", []) == []


def test_append_waits_for_the_ingest(sheets, sheet, cirro, tmp_path):
    cirro.polls = 3
    path = parquet(tmp_path, "('b:1', NULL, 1), ('b:0', 'B', 2)")
    sheets.append({sheet: path})
    assert [row["curie"] for row in sheets.rows(sheet)][-2:] == ["b:1", "b:0"]
    # A second file is a second ingest job of the sheet
    path = parquet(tmp_path, "('c:1', 'C', 1)", "more.parquet")
    sheets.append({sheet: path})
    assert len(sheets.rows(sheet)) == 13


def test_failed_ingest_stores_no_rows(sheets, sheet, tmp_path):
    path = parquet(tmp_path, "('b:1', 'B', 1), (NULL, 'No CURIE', 2)")
    with pytest.raises(SheetsError, match="Ingests failed: rows.parquet: "):
        sheets.append({sheet: path})
    assert len(sheets.rows(sheet)) == 10


def test_ingest_that_does_not_finish(sheets, sheet, cirro, tmp_path):
    cirro.polls = 10 ** 9
    sheets.timeout = 0
    with pytest.raises(SheetsError, match="Timed out"):
        sheets.append({sheet: parquet(tmp_path, "('b:1', 'B', 1)")})


def test_create_refuses_an_existing_name_or_table(sheets, sheet):
    with pytest.raises(BadRequestException, match="name 'terms'"):
        sheets.create("terms", "test", "other", COLUMNS, "")
    with pytest.raises(BadRequestException, match="table 'test.term'"):
        sheets.create("Other", "test", "term", COLUMNS, "")


def test_insert_refuses_rows(sheets, sheet):
    with pytest.raises(ValueError, match="More than 1000 rows"):
        sheets.insert(sheet, [{"curie": "b:1"}] * 1001)
    with pytest.raises(BadRequestException, match="Missing required"):
        sheets.insert(sheet, [{"curie": "b:1"}, {"name": "No CURIE"}])
    assert len(sheets.rows(sheet)) == 10


def test_delete_with_deletes_all_rows_with_a_value(sheets, sheet):
    sheets.insert(sheet, [{"curie": "a:3", "name": "Another row"}])
    sheets.delete_with(sheet, "curie", "a:3")
    assert [row["curie"] for row in sheets.rows(sheet)] == [
        f"a:{i}" for i in range(10) if i != 3]
    # A value that no row has is not an error
    sheets.delete_with(sheet, "curie", "a:3")
    assert len(sheets.rows(sheet)) == 9


def test_append_waits_for_its_own_ingest(sheets, sheet, cirro, tmp_path):
    # Another file can be ingested into the sheet at the same time
    trigger = cirro.trigger_ingest

    def trigger_with_another(project_id, sheet_id, request):
        response = trigger(project_id, sheet_id, request)
        cirro.records[sheet_id]["jobs"].append({
            "id": "another", "type": SheetJobType.INGEST,
            "status": Status.FAILED, "error": "Failed"})
        return response

    cirro.trigger_ingest = trigger_with_another
    sheets.append({sheet: parquet(tmp_path, "('b:1', 'B', 1)")})
    assert len(sheets.rows(sheet)) == 11


def test_append_whose_job_is_gone(sheets, sheet, cirro, tmp_path):
    cirro.get_job = lambda project_id, sheet_id, job_id: None
    with pytest.raises(SheetsError, match="rows.parquet: Sheets has no job"):
        sheets.append({sheet: parquet(tmp_path, "('b:1', 'B', 1)")})


def test_open_sheets_needs_a_project(monkeypatch, cirro):
    monkeypatch.delenv("DMS_CIRRO_PROJECT", raising=False)
    with pytest.raises(ValueError, match="DMS_CIRRO_PROJECT is not set"):
        open_sheets()
    monkeypatch.setenv("DMS_CIRRO_PROJECT", "project-1")
    monkeypatch.setattr("rddc_dms.sheets.sign_in", lambda: cirro)
    sheets = open_sheets()
    assert isinstance(sheets, Sheets)
    assert (sheets.project_id, sheets.cirro) == ("project-1", cirro)


def test_append_waits_for_started_ingests_when_one_is_refused(
        sheets, sheet, cirro, tmp_path):
    other = sheets.create("Other", "test", "other", COLUMNS, "")
    trigger = cirro.trigger_ingest

    def refuse_other(project_id, sheet_id, request):
        if sheet_id == other:
            raise ValueError("Refused")
        return trigger(project_id, sheet_id, request)

    cirro.trigger_ingest = refuse_other
    path = parquet(tmp_path, "('b:1', 'B', 1)")
    with pytest.raises(ValueError, match="Refused"):
        sheets.append({sheet: path, other: path})
    assert len(sheets.rows(sheet)) == 11
    assert sheets.rows(other) == []


def test_append_waits_for_all_sheets_when_one_fails(sheets, sheet, tmp_path):
    other = sheets.create("Other", "test", "other", COLUMNS, "")
    with pytest.raises(SheetsError, match="failed: bad.parquet: ") as raised:
        sheets.append({
            sheet: parquet(tmp_path, "(NULL, 'No CURIE', 2)", "bad.parquet"),
            other: parquet(tmp_path, "('b:1', 'B', 1)", "good.parquet")})
    assert "good.parquet" not in str(raised.value)
    # No ingest is running any more
    assert len(sheets.rows(other)) == 1
