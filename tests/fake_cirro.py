"""A stand-in for the Cirro API client, with sheets in a local DuckDB database.

It follows the rules of Cirro Sheets that this package depends on: sheet
names and tables are unique, requests have limits, inserted rows keep the
values of a unique column unique, and a file is ingested from the sheet's
staging path by a job that finishes later.
"""

import re
import shutil
from datetime import datetime, timezone
from pathlib import Path

import duckdb
from cirro_api_client.v1.errors import BadRequestException
from cirro_api_client.v1.models import (
    CreateResponse,
    FileType,
    FilterOperator,
    ProjectAccessType,
    QueryColumn,
    Sheet,
    SheetCreationMode,
    SheetDataUpdateResponse,
    SheetDetail,
    SheetJob,
    SheetJobType,
    SheetQueryResponse,
    SheetType,
    Status,
)
from cirro_api_client.v1.types import Unset

BUCKET = "s3://project-bucket"
IDENTIFIER = re.compile(r"[a-zA-Z_][a-zA-Z0-9_]{0,127}")
COMPARISONS = {
    FilterOperator.EQUALS: "=", FilterOperator.NOT_EQUALS: "!=",
    FilterOperator.GREATER_THAN: ">", FilterOperator.LESS_THAN: "<",
    FilterOperator.LIKE: "LIKE", FilterOperator.NOT_LIKE: "NOT LIKE",
}
NOW = datetime(2026, 12, 1, tzinfo=timezone.utc)


def bad_request(message: str) -> BadRequestException:
    return BadRequestException({"statusCode": 400, "errorCode": "BadRequest",
                                "errorDetail": message, "errors": []})


class FakeCirro:
    """The sheets and file services of the Cirro API client, for a project."""

    def __init__(self, directory: Path):
        self.sheets = self.file = self
        self.directory = directory
        self.db = duckdb.connect()
        self.db.execute("CREATE SEQUENCE row_ids")
        self.records = {}
        # Times a job is seen unfinished before it finishes
        self.polls = 1
        # Row query requests made, by sheet ID
        self.queries = []
        # Sheets stores the row count of a sheet apart from its rows, and
        # reports it for a query without a filter. Set to report an old one.
        self.stored_row_count = None

    def create(self, project_id, sheet):
        if sheet.sheet_type != "TABLE":
            raise bad_request("sheetType must be TABLE")
        if len(sheet.name) > 100:
            raise bad_request("name is longer than 100 characters")
        for identifier in [sheet.namespace_name, sheet.table_name,
                           *(column.name for column in sheet.columns)]:
            if not IDENTIFIER.fullmatch(identifier):
                raise bad_request(f"{identifier} is not an identifier")
        for record in self.records.values():
            if record["name"].lower() == sheet.name.lower():
                raise bad_request(
                    f"A sheet with the name '{sheet.name}' already exists")
            if (record["namespace"], record["table"]) == (
                    sheet.namespace_name, sheet.table_name):
                raise bad_request(
                    f"A sheet with table '{sheet.namespace_name}."
                    f"{sheet.table_name}' already exists")
        sheet_id = f"sheet-{len(self.records) + 1}-{sheet.table_name}"
        columns = ", ".join(
            f'"{column.name}" {column.data_type.value}'
            f'{" NOT NULL" if column.required else ""}'
            for column in sheet.columns)
        self.db.execute(
            f'CREATE TABLE "{sheet_id}" ("_row_id" BIGINT DEFAULT '
            f"nextval('row_ids'), {columns}, "
            f'"sys_created_at" TIMESTAMP DEFAULT TIMESTAMP \'2026-12-01\', '
            f'"sys_updated_at" TIMESTAMP)')
        self.db.execute(f'CREATE SCHEMA IF NOT EXISTS {sheet.namespace_name}')
        self.db.execute(f'CREATE VIEW {sheet.namespace_name}.'
                        f'"{sheet.table_name}" AS SELECT * FROM "{sheet_id}"')
        self.records[sheet_id] = {
            "name": sheet.name, "namespace": sheet.namespace_name,
            "table": sheet.table_name, "description": sheet.description,
            "columns": {column.name: column for column in sheet.columns},
            "status": Status.COMPLETED,
            "history": (sheet.min_snapshots_to_keep,
                        sheet.max_snapshot_age_hours),
            "jobs": [{"id": f"{sheet_id}-job-1",
                      "type": SheetJobType.CREATE_TABLE,
                      "status": Status.COMPLETED, "error": None}]}
        return CreateResponse(id=sheet_id, message="created")

    def list(self, project_id):
        listed = []
        for sheet_id, record in self.records.items():
            listed.append(Sheet(
                id=sheet_id, name=record["name"],
                namespace_name=record["namespace"],
                table_name=record["table"],
                description=record["description"], project_id=project_id,
                sheet_type=SheetType.TABLE,
                sheet_creation_mode=SheetCreationMode.STANDARD,
                virtual=False, status=record["status"], created_by="test",
                created_at=NOW, updated_at=NOW, tags=[],
                column_relationships=[], mapping_targets=[]))
        return listed

    def get(self, project_id, sheet_id):
        record = self.records[sheet_id]
        return SheetDetail(
            id=sheet_id, name=record["name"],
            description=record["description"], project_id=project_id,
            namespace_name=record["namespace"], table_name=record["table"],
            sheet_type=SheetType.TABLE, status=record["status"],
            created_by="test", created_at=NOW, updated_at=NOW, tags=[],
            mapping_targets=[], staging_upload_path=self._staging(sheet_id))

    def upload_files(self, access_context, directory, files, file_path_map):
        request = access_context.file_access_request
        assert request.access_type == ProjectAccessType.SHEET_UPLOAD
        # Upload credentials are for the staging path of one sheet
        assert access_context.base_url == self._staging(request.sheet_id)
        for file in files:
            target = self._staged(f"{access_context.base_url}/{file.name}")
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy(Path(directory) / file.name, target)

    def trigger_ingest(self, project_id, sheet_id, request):
        uri = request.file_def.storage_uri
        if not uri.startswith(self._staging(sheet_id) + "/"):
            raise bad_request("Storage URI must be under the sheet's staging "
                              "path")
        if request.file_def.file_type != FileType.PARQUET:
            raise bad_request("This stand-in only ingests Parquet files")
        jobs = self.records[sheet_id]["jobs"]
        job_id = f"{sheet_id}-job-{len(jobs) + 1}"
        jobs.append({"id": job_id, "type": SheetJobType.INGEST,
                     "status": Status.PENDING, "error": None, "polls": 0,
                     "uri": uri})
        return CreateResponse(id=job_id, message=None)

    def get_job(self, project_id, sheet_id, job_id):
        record = self.records[sheet_id]
        for job in record["jobs"]:
            if job["status"] != Status.PENDING:
                continue
            if job["polls"] < self.polls:
                job["polls"] += 1
                continue
            columns = ", ".join(f'"{name}"' for name in record["columns"])
            try:
                # One statement, so a failed ingest stores no rows
                self.db.execute(
                    f'INSERT INTO "{sheet_id}" ({columns}) SELECT {columns} '
                    f"FROM read_parquet(?)", [str(self._staged(job["uri"]))])
                job["status"] = Status.COMPLETED
            except duckdb.Error as error:
                job["status"] = Status.FAILED
                job["error"] = str(error)
        for job in record["jobs"]:
            if job["id"] == job_id:
                return SheetJob(id=job_id, sheet_id=sheet_id,
                                job_type=job["type"], status=job["status"],
                                created_at=NOW, updated_at=NOW,
                                error_message=job["error"])
        return None

    def query_data(self, project_id, sheet_id, request):
        self.queries.append(sheet_id)
        if not 1 <= request.limit <= 10_000:
            raise bad_request("limit must be between 1 and 10000")
        params = []
        query = f'SELECT * FROM "{sheet_id}"'
        if not isinstance(request.filter_, Unset):
            query += " WHERE " + self._condition(request.filter_, params, 0)
        total = self.db.execute(f"SELECT count(*) FROM ({query})",
                                params).fetchone()[0]
        if isinstance(request.filter_, Unset) and (
                self.stored_row_count is not None):
            total = self.stored_row_count
        if not isinstance(request.sort, Unset) and request.sort.order_by:
            query += (f' ORDER BY "{request.sort.order_by}" '
                      f"{request.sort.order.value}")
        offset = (request.page - 1) * request.limit
        result = self.db.execute(
            f"{query} LIMIT {request.limit} OFFSET {offset}", params)
        columns = [QueryColumn(name=name, data_type=str(data_type))
                   for name, data_type, *_ in result.description]
        rows = [[value.isoformat() if isinstance(value, datetime) else value
                 for value in row] for row in result.fetchall()]
        return SheetQueryResponse(columns=columns, rows=rows,
                                  total_row_count=total)

    def raw_query(self, project_id, query, limit=1000, page=1):
        self.queries.append(query)
        if not 1 <= limit <= 10_000:
            raise bad_request("limit must be between 1 and 10000")
        # Sheets counts the rows of the whole query too
        total = self.db.execute(
            f"SELECT count(*) FROM ({query})").fetchone()[0]
        result = self.db.execute(f"SELECT * FROM ({query}) LIMIT {limit} "
                                 f"OFFSET {(page - 1) * limit}")
        return SheetQueryResponse(
            columns=[QueryColumn(name=name, data_type=str(data_type))
                     for name, data_type, *_ in result.description],
            rows=[list(row) for row in result.fetchall()],
            total_row_count=total)

    def insert_rows(self, project_id, sheet_id, rows):
        if len(rows) > 1000:
            raise bad_request("At most 1000 rows can be inserted")
        columns = self.records[sheet_id]["columns"]
        values = [row.values.to_dict() for row in rows]
        for row in values:
            if unknown := set(row) - set(columns):
                raise bad_request(f"Unknown columns: {sorted(unknown)}")
            if missing := [name for name, column in columns.items()
                           if column.required and row.get(name) is None]:
                raise bad_request(f"Missing required columns: {missing}")
        # A value of a unique column is refused if the sheet or another row
        # of the request has it, and then no row of the request is stored
        for name, column in columns.items():
            new = [row[name] for row in values if row.get(name) is not None]
            if column.unique and new and (len(set(new)) < len(new) or (
                    self.db.execute(
                        f'SELECT count(*) FROM "{sheet_id}" WHERE "{name}" '
                        f"IN ({', '.join('?' for _ in new)})",
                        new).fetchone()[0])):
                raise bad_request(
                    f"Duplicate values for unique column '{name}'")
        names = ", ".join(f'"{name}"' for name in columns)
        marks = ", ".join("?" for _ in columns)
        for row in values:
            self.db.execute(
                f'INSERT INTO "{sheet_id}" ({names}) VALUES ({marks})',
                [row.get(name) for name in columns])
        return SheetDataUpdateResponse(rows_affected=len(rows))

    def delete_rows_by_key(self, project_id, sheet_id, columns, keys):
        if not 1 <= len(columns) <= 10 or len(set(columns)) < len(columns):
            raise bad_request("Between 1 and 10 key columns can be named")
        if not 1 <= len(keys) <= 10_000:
            raise bad_request("Between 1 and 10000 keys can be deleted")
        if unknown := set(columns) - set(self.records[sheet_id]["columns"]):
            raise bad_request(f"Unknown columns: {sorted(unknown)}")
        deleted = 0
        for key in keys:
            values = key.values.to_dict()
            if set(values) != set(columns) or None in values.values():
                raise bad_request("A key needs a value for each key column")
            condition = " AND ".join(f'"{name}" = ?' for name in columns)
            deleted += self.db.execute(
                f'DELETE FROM "{sheet_id}" WHERE {condition}',
                [values[name] for name in columns]).fetchone()[0]
        return SheetDataUpdateResponse(rows_affected=deleted)

    def _staging(self, sheet_id):
        return f"{BUCKET}/sheets/staging/{sheet_id}"

    def _staged(self, uri):
        return self.directory / uri.removeprefix(BUCKET + "/")

    def _condition(self, node, params, depth):
        """Return the SQL of a filter, adding its values to params."""
        if depth > 10:
            raise bad_request("Filter nesting exceeds maximum depth of 10")
        if not isinstance(node.conditions, Unset):
            operator = f" {node.logical_operator.value} "
            return "(" + operator.join(
                self._condition(child, params, depth + 1)
                for child in node.conditions) + ")"
        if not IDENTIFIER.fullmatch(node.column):
            raise bad_request(f"{node.column} is not an identifier")
        if node.operator in (FilterOperator.IN, FilterOperator.NOT_IN):
            if not 1 <= len(node.values) <= 1000:
                raise bad_request("IN/NOT_IN filter exceeds maximum of 1000 "
                                  "values")
            params += node.values
            marks = ", ".join("?" for _ in node.values)
            negation = "NOT " if node.operator == FilterOperator.NOT_IN else ""
            return f'"{node.column}" {negation}IN ({marks})'
        if len(node.values) != 1:
            raise bad_request("The operator requires exactly one value")
        params.append(node.values[0])
        return f'"{node.column}" {COMPARISONS[node.operator]} ?'
