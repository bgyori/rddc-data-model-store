"""Python client of the Data Model Store, bound to one release set.

Lookups are filtered row queries on the sheets of the dms namespace, and a
search is a SQL query, for the snapshots of the release set. Both are made
with the Cirro SDK.
"""

import bioregistry
from cirro import CirroApi

from rddc_dms import db
from rddc_dms.model import TABLES, normalize_curie
from rddc_dms.sheets import Sheets, all_of, any_of, equals, is_in, literal

# Lists in a term record: their table and its CURIE column, the columns of an
# item or the one column that is the item, and the columns that order them
_RECORD_LISTS = {
    "synonyms": ("synonym", "curie", ("text", "scope", "type", "origin"),
                 ("text", "scope", "type", "origin")),
    "subsets": ("subset", "curie", "subset", ("subset",)),
    "edges": ("edge", "subject", ("predicate", "object"),
              ("predicate", "object")),
    "mappings": ("mapping", "subject_id",
                 ("predicate_id", "object_id", "mapping_justification"),
                 ("object_id", "predicate_id", "mapping_justification")),
}
_REPLACEMENT = ("relation", "target")

# Each concept once, with its best matching name or synonym, best first. A
# name comes before a synonym with the same score, as it does in the alphabet.
_SEARCH = """
    WITH label AS (
        SELECT snapshot, curie, name, name AS "text", 'name' AS field
        FROM dms.term WHERE NOT obsolete
        UNION ALL
        SELECT s.snapshot, s.curie, t.name, s."text", 'synonym'
        FROM dms.synonym s JOIN dms.term t USING (snapshot, curie)
        WHERE NOT t.obsolete
    ), match AS (
        SELECT *, least(1.0, {length} / length("text")) AS score
        FROM label WHERE snapshot IN ({snapshots}) AND {words}
    ), best AS (
        SELECT *, row_number() OVER (
            PARTITION BY snapshot, curie
            ORDER BY score DESC, field, "text") AS place
        FROM match
    )
    SELECT curie, name, "text" AS matched_text, field AS matched_field,
        CAST(score AS DOUBLE) AS score, snapshot
    FROM best WHERE place = 1
    ORDER BY score DESC, field, curie, snapshot LIMIT {limit}
"""


class DmsError(Exception):
    """A lookup that has no answer, as {"error": code, "message": ...}."""

    def __init__(self, code: str, message: str, **details):
        super().__init__(f"{code}: {message}")
        self.code = code
        self.body = {"error": code, "message": message, **details}


class Client:
    """Look up concepts in one release set.

    Example::

        client = Client(project_id, release_set)
        client.term(curie)["name"]
        client.search(text, prefix=[prefix])
    """

    def __init__(self, project_id: str, release_set: str,
                 cirro: CirroApi | None = None):
        """Read the members of a release set in a Cirro project.

        Without a Cirro API client, it signs in as rddc_dms.sheets.sign_in
        does.
        """
        self.release_set = release_set
        self._sheets = Sheets(project_id, cirro)
        # The sheet ID of each table
        self._ids = db.sheet_ids(self._sheets)
        found = db.get_release_set(self._sheets, release_set, self._ids)
        if found is None:
            raise DmsError("release_set_not_found",
                           f"No release set {release_set}")
        # The snapshot of each prefix
        self._snapshots = {member["prefix"]: member["snapshot"]
                           for member in found["members"]}
        loaded = db.loaded_snapshots(self._sheets, self._snapshots.values(),
                                     self._ids)
        for snapshot in self._snapshots.values():
            if snapshot not in loaded:
                raise DmsError("snapshot_not_loaded",
                               f"{snapshot} of {release_set} is not loaded")

    def term(self, curie: str) -> dict:
        """Return a concept with its synonyms, subsets, edges and mappings."""
        curie = _normalize(curie)
        snapshot = self._snapshot(_prefix(curie))
        records, replacements = self._records(snapshot, [curie])
        if curie not in records:
            raise _term_not_found(curie, snapshot, replacements)
        return records[curie]

    def terms(self, curies: list[str]) -> dict:
        """Return records of concepts, and errors for CURIEs without one."""
        by_snapshot, errors = {}, []
        for raw in curies:
            try:
                curie = _normalize(raw)
                snapshot = self._snapshot(_prefix(curie))
            except DmsError as error:
                errors.append({"curie": raw, **error.body})
                continue
            by_snapshot.setdefault(snapshot, []).append(curie)
        terms = []
        for snapshot, normalized in by_snapshot.items():
            records, replacements = self._records(snapshot, normalized)
            for curie in normalized:
                if curie in records:
                    terms.append(records[curie])
                else:
                    error = _term_not_found(curie, snapshot, replacements)
                    errors.append({"curie": curie, **error.body})
        return {"release_set": self.release_set, "terms": terms,
                "errors": errors}

    def ancestors(self, curie: str) -> list[dict]:
        """Return the ancestors of a concept, nearest first."""
        return self._relatives(curie, "curie", "ancestor")

    def descendants(self, curie: str) -> list[dict]:
        """Return the descendants of a concept, nearest first."""
        return self._relatives(curie, "ancestor", "curie")

    def mappings(self, curie: str) -> list[dict]:
        """Return mappings of a concept in all snapshots of the release set.

        The concept can be the subject or the object of a mapping.
        """
        curie = _normalize(curie)
        rows = self._sheets.rows(self._ids["mapping"], all_of(
            is_in("snapshot", self._snapshots.values()),
            any_of(equals("subject_id", curie), equals("object_id", curie))))
        results = [_pick(row, ("snapshot", *TABLES["mapping"]))
                   for row in rows]
        return sorted(results, key=lambda r: (
            r["snapshot"], r["subject_id"], r["object_id"], r["predicate_id"]))

    def search(self, q: str, prefix: list[str] | None = None,
               limit: int = 20) -> list[dict]:
        """Return non-obsolete concepts whose name or a synonym has a text.

        A name or synonym matches if it contains every word of the text,
        ignoring case. The score is the share of the name or synonym that the
        text covers, and 1 if they are equal. Concepts are listed once, with
        their best matching name or synonym, best first.
        """
        if not 1 <= limit <= 1000:
            raise ValueError("limit must be between 1 and 1000")
        words = q.lower().split()
        prefixes = ([_normalize_prefix(p) for p in prefix] if prefix
                    else self._snapshots)
        snapshots = {self._snapshot(p) for p in prefixes}
        if not words:
            return []
        return self._sheets.query(_SEARCH.format(
            length=len(" ".join(words)), limit=limit,
            snapshots=", ".join(map(literal, sorted(snapshots))),
            words=" AND ".join(f'contains(lower("text"), {literal(word)})'
                               for word in words)), limit)

    def _snapshot(self, prefix: str) -> str:
        """Return the snapshot of the release set for a prefix."""
        if prefix not in self._snapshots:
            raise DmsError("prefix_not_in_release_set",
                           f"The release set has no snapshot for {prefix}")
        return self._snapshots[prefix]

    def _rows(self, table: str, snapshot: str, where) -> list[dict]:
        """Return the rows of a snapshot in a table that pass a filter."""
        return self._sheets.rows(
            self._ids[table], all_of(equals("snapshot", snapshot), where))

    def _rows_with(self, table: str, snapshot: str, column: str,
                   values) -> list[dict]:
        """Return the rows of a snapshot with one of the values in a column."""
        return self._sheets.rows_with(self._ids[table], column, values,
                                      equals("snapshot", snapshot))

    def _records(self, snapshot: str, curies: list[str]
                 ) -> tuple[dict, dict]:
        """Return concept records, and replacements of all CURIEs by CURIE."""
        records = {}
        for row in self._rows_with("term", snapshot, "curie", curies):
            records[row["curie"]] = {
                "curie": row["curie"], "snapshot": snapshot,
                "name": row["name"], "definition": row["definition"],
                "obsolete": row["obsolete"], "synonyms": [], "subsets": [],
                "edges": [], "mappings": [], "replacements": []}
        for key, (table, curie_column, columns, order) in (
                _RECORD_LISTS.items()):
            rows = self._rows_with(table, snapshot, curie_column, records)
            for row in _sorted(rows, order):
                item = (row[columns] if isinstance(columns, str)
                        else _pick(row, columns))
                records[row[curie_column]][key].append(item)
        replacements = {}
        rows = self._rows_with("replacement", snapshot, "curie", curies)
        for row in _sorted(rows, _REPLACEMENT):
            replacements.setdefault(row["curie"], []).append(
                _pick(row, _REPLACEMENT))
        for curie, record in records.items():
            record["replacements"] = replacements.get(curie, [])
        return records, replacements

    def _relatives(self, curie: str, start: str, other: str) -> list[dict]:
        """Return the concepts in one column of a concept's ancestor rows."""
        curie = _normalize(curie)
        snapshot = self._snapshot(_prefix(curie))
        if not self._rows("term", snapshot, equals("curie", curie)):
            rows = self._rows("replacement", snapshot,
                              equals("curie", curie))
            raise _term_not_found(curie, snapshot, {curie: [
                _pick(row, _REPLACEMENT)
                for row in _sorted(rows, _REPLACEMENT)]})
        # A concept is its own ancestor at distance 0
        rows = [row for row in self._rows("ancestor", snapshot,
                                          equals(start, curie))
                if row["distance"] > 0]
        names = {row["curie"]: row["name"] for row in self._rows_with(
            "term", snapshot, "curie", [row[other] for row in rows])}
        results = [{"curie": row[other], "name": names.get(row[other]),
                    "distance": row["distance"]} for row in rows]
        return sorted(results, key=lambda r: (r["distance"], r["curie"]))


def _prefix(curie: str) -> str:
    return curie.split(":", 1)[0]


def _normalize_prefix(prefix: str) -> str:
    return bioregistry.normalize_prefix(prefix) or prefix


def _normalize(curie: str) -> str:
    normalized = normalize_curie(curie)
    if normalized is None:
        raise DmsError("invalid_curie",
                       f"{curie} is not a CURIE that Bioregistry normalizes")
    return normalized


def _term_not_found(curie: str, snapshot: str, replacements: dict
                    ) -> DmsError:
    return DmsError("term_not_found", f"No {curie} in {snapshot}",
                    snapshot=snapshot,
                    replacements=replacements.get(curie, []))


def _pick(row: dict, columns: tuple) -> dict:
    """Return the given columns of a row, in order."""
    return {column: row[column] for column in columns}


def _sorted(rows: list[dict], columns: tuple) -> list[dict]:
    """Return rows ordered by columns, whose values can be None."""
    return sorted(rows, key=lambda row: [row[c] or "" for c in columns])
