"""The sheets of one Cirro project, read and written with the Cirro SDK."""

import time
from collections.abc import Iterable
from pathlib import Path

from cirro import CirroApi
from cirro.auth import ClientCredentialsAuth
from cirro.config import AppConfig
from cirro.models.file import FileAccessContext
from cirro_api_client.v1.models import (
    ColumnDef,
    FileDef,
    FileType,
    Filter,
    FilterOperator,
    LogicalOperator,
    ProjectAccessType,
    ProjectFileAccessRequest,
    RowInsert,
    RowInsertValues,
    RowKey,
    RowKeyValues,
    Sheet,
    SheetCreationMode,
    SheetDataRequest,
    SheetIngestRequest,
    SheetSort,
    SqlSortOrder,
    Status,
    TableSheetInput,
)
from cirro_api_client.v1.types import UNSET

from rddc_dms import config

# Rows read in one request. Sheets allows 10,000, but it also limits the size
# of a response, which a large page of long texts can exceed.
PAGE_SIZE = 5000
# Limits of Sheets on one request
MAX_IN_VALUES = 1000
MAX_INSERTED_ROWS = 1000
# The history that Sheets keeps of each sheet, one version per change: every
# version of the last three years, and always the latest 10,000
HISTORY_HOURS = 3 * 365 * 24
HISTORY_VERSIONS = 10_000


class SheetsError(RuntimeError):
    """A job of Sheets that failed or did not finish in time."""


def sign_in() -> CirroApi:
    """Return a Cirro API client.

    With CIRRO_CLIENT_ID and CIRRO_CLIENT_SECRET it signs in as that OAuth
    app, without a prompt. Otherwise it uses the configuration saved by
    `cirro configure`, and prompts for a login in a browser if there is none.
    """
    client_id = config.get("CIRRO_CLIENT_ID")
    client_secret = config.get("CIRRO_CLIENT_SECRET")
    if client_id and client_secret:
        return CirroApi(auth_info=ClientCredentialsAuth(
            client_id, client_secret,
            auth_endpoint=AppConfig().auth_endpoint))
    return CirroApi()


def open_sheets(project_id: str | None = None) -> "Sheets":
    """Return the sheets of a Cirro project, by default DMS_CIRRO_PROJECT."""
    project_id = project_id or config.get("DMS_CIRRO_PROJECT")
    if not project_id:
        raise ValueError("DMS_CIRRO_PROJECT is not set")
    return Sheets(project_id)


def equals(column: str, value) -> Filter:
    """Return a filter for the rows with a value in a column."""
    return Filter(column=column, operator=FilterOperator.EQUALS,
                  values=[value])


def is_in(column: str, values: Iterable) -> Filter:
    """Return a filter for the rows with one of up to 1000 values."""
    return Filter(column=column, operator=FilterOperator.IN,
                  values=list(values))


def literal(text: str) -> str:
    """Return a text as a SQL literal."""
    return "'" + text.replace("'", "''") + "'"


def any_of(*filters: Filter) -> Filter:
    """Return a filter for the rows that pass at least one filter."""
    return Filter(logical_operator=LogicalOperator.OR,
                  conditions=list(filters))


def all_of(*filters: Filter) -> Filter:
    """Return a filter for the rows that pass every filter."""
    return Filter(logical_operator=LogicalOperator.AND,
                  conditions=list(filters))


class Sheets:
    """The sheets of one Cirro project."""

    def __init__(self, project_id: str, cirro: CirroApi | None = None):
        """Use a Cirro API client, or sign in as sign_in does."""
        self.project_id = project_id
        self.cirro = cirro or sign_in()
        self.page_size = PAGE_SIZE
        # Seconds to wait for a job of the Sheets worker, and between checks
        self.timeout = 1800
        self.poll_interval = 5

    def listing(self) -> list[Sheet]:
        """Return the project's sheets, without their rows."""
        return self.cirro.sheets.list(self.project_id)

    def create(self, name: str, namespace: str, table: str,
               columns: list[ColumnDef], description: str) -> str:
        """Create an empty table sheet and return its ID.

        Sheets refuses a name, or a namespace and table, that the project
        already has.
        """
        response = self.cirro.sheets.create(self.project_id, TableSheetInput(
            sheet_type="TABLE", name=name, namespace_name=namespace,
            table_name=table, description=description, columns=columns,
            sheet_creation_mode=SheetCreationMode.STANDARD,
            min_snapshots_to_keep=HISTORY_VERSIONS,
            max_snapshot_age_hours=HISTORY_HOURS))
        return response.id

    def append(self, files: dict[str, Path]) -> None:
        """Add the rows of a Parquet file to each sheet, given by sheet ID.

        Each file is uploaded to its sheet's staging path, from where the
        Sheets worker ingests it in one transaction. The sheets are ingested
        at the same time. Returns when all rows are stored. If an ingest
        fails, the error is raised once the others have finished.
        """
        requests = {sheet_id: self._stage(sheet_id, path)
                    for sheet_id, path in files.items()}
        jobs = {}
        try:
            for sheet_id, request in requests.items():
                jobs[sheet_id] = self.cirro.sheets.trigger_ingest(
                    self.project_id, sheet_id, request).id
        finally:
            # Also the ingests that started before one was refused
            self._wait(jobs, files)

    def rows(self, sheet_id: str, where: Filter | None = None
             ) -> list[dict]:
        """Return the rows of a sheet that pass a filter, as dicts.

        All matching rows are read, page by page.
        """
        # Reading ends at a page that is not full, not at the row count of
        # the response: Sheets keeps the count of a whole sheet separately
        # from its rows, and can report an old one.
        rows, page = [], 1
        while True:
            response = self.cirro.sheets.query_data(
                self.project_id, sheet_id, SheetDataRequest(
                    limit=self.page_size, page=page,
                    # Pages are only stable in a fixed order, and _row_id is
                    # the order in which Sheets stores the rows
                    sort=SheetSort(order_by="_row_id",
                                   order=SqlSortOrder.ASC),
                    filter_=UNSET if where is None else where))
            names = [column.name for column in response.columns]
            for row in response.rows:
                # Columns that Sheets maintains, such as sys_created_at
                rows.append({name: value for name, value in zip(names, row)
                             if not name.startswith("sys_")})
            if len(response.rows) < self.page_size:
                return rows
            page += 1

    def rows_with(self, sheet_id: str, column: str, values: Iterable,
                  where: Filter | None = None) -> list[dict]:
        """Return the rows with one of any number of values in a column.

        With a filter, only the rows that also pass the filter.
        """
        distinct = list(dict.fromkeys(values))
        rows = []
        for start in range(0, len(distinct), MAX_IN_VALUES):
            chunk = is_in(column, distinct[start:start + MAX_IN_VALUES])
            rows += self.rows(
                sheet_id, chunk if where is None else all_of(where, chunk))
        return rows

    def insert(self, sheet_id: str, rows: list[dict]) -> None:
        """Add up to 1000 rows to a sheet, all of them or none."""
        if len(rows) > MAX_INSERTED_ROWS:
            raise ValueError(f"More than {MAX_INSERTED_ROWS} rows")
        self.cirro.sheets.insert_rows(
            self.project_id, sheet_id,
            [RowInsert(values=RowInsertValues.from_dict(row))
             for row in rows])

    def count(self, sheet_id: str, where: Filter) -> int:
        """Return the number of rows of a sheet that pass a filter."""
        return self.cirro.sheets.query_data(
            self.project_id, sheet_id,
            SheetDataRequest(limit=1, filter_=where)).total_row_count

    def query(self, sql: str, limit: int) -> list[dict]:
        """Return the first rows of a SQL query, such as of dms.term."""
        response = self.cirro.sheets.raw_query(self.project_id, sql, limit)
        names = [column.name for column in response.columns]
        return [dict(zip(names, row)) for row in response.rows]

    def delete_with(self, sheet_id: str, column: str, value) -> int:
        """Delete all rows with a value in a column, and return their number.

        One request deletes any number of rows, all of them or none.
        """
        return self.cirro.sheets.delete_rows_by_key(
            self.project_id, sheet_id, [column],
            [RowKey(values=RowKeyValues.from_dict({column: value}))]
        ).rows_affected

    def _stage(self, sheet_id: str, path: Path) -> SheetIngestRequest:
        """Upload a file for a sheet, and return the request to ingest it.

        The staging path is the sheet's, so a file needs a name that no
        other file for the sheet has.
        """
        staging = self.cirro.sheets.get(
            self.project_id, sheet_id).staging_upload_path
        access = FileAccessContext(
            ProjectFileAccessRequest(
                access_type=ProjectAccessType.SHEET_UPLOAD,
                sheet_id=sheet_id),
            project_id=self.project_id, base_url=staging)
        self.cirro.file.upload_files(access_context=access,
                                     directory=path.parent, files=[path],
                                     file_path_map={})
        return SheetIngestRequest(file_def=FileDef(
            file_type=FileType.PARQUET,
            storage_uri=f"{staging}/{path.name}"))

    def _wait(self, jobs: dict[str, str], files: dict[str, Path]) -> None:
        """Wait until the ingest job of each sheet has finished."""
        deadline = time.monotonic() + self.timeout
        errors = []
        while jobs:
            if time.monotonic() > deadline:
                errors += [f"{files[sheet_id].name}: Timed out"
                           for sheet_id in jobs]
                break
            # Before the first check too: a job that was just started can be
            # missing for a moment
            time.sleep(self.poll_interval)
            for sheet_id, job_id in list(jobs.items()):
                job = self.cirro.sheets.get_job(self.project_id, sheet_id,
                                                job_id)
                if job is None:
                    errors.append(f"{files[sheet_id].name}: Sheets has no "
                                  f"job {job_id}")
                elif job.status == Status.FAILED:
                    errors.append(f"{files[sheet_id].name}: "
                                  f"{job.error_message}")
                elif job.status != Status.COMPLETED:
                    continue
                del jobs[sheet_id]
        if errors:
            raise SheetsError(f"Ingests failed: {'; '.join(errors)}")
