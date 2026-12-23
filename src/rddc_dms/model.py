"""Tables of a snapshot, the values allowed in them, and their storage keys."""

import hashlib
from functools import lru_cache
from pathlib import Path

import bioregistry

# Columns of each table, in file order
TABLES = {
    "term": ("curie", "name", "definition", "obsolete"),
    "synonym": ("curie", "text", "scope", "type", "origin"),
    "subset": ("curie", "subset"),
    "edge": ("subject", "predicate", "object"),
    "mapping": ("subject_id", "predicate_id", "object_id",
                "mapping_justification"),
    "replacement": ("curie", "relation", "target"),
    "ancestor": ("curie", "ancestor", "distance"),
}

# Columns that may be null. All other columns must be non-empty.
NULLABLE = {("term", "name"), ("term", "definition"), ("synonym", "type"),
            ("synonym", "origin")}

# Types of the columns that are not text
TYPES = {("term", "obsolete"): "BOOLEAN", ("ancestor", "distance"): "INTEGER"}

SUBCLASS_OF = "rdfs:subClassOf"
SCOPES = {"exact", "broad", "narrow", "related"}
RELATIONS = {"replaced_by", "merged_into", "consider"}
MAPPING_PREDICATES = {
    "skos:exactMatch", "skos:broadMatch", "skos:narrowMatch",
    "skos:closeMatch", "skos:relatedMatch", "oboinowl:hasDbXref",
}
# Prefixes defined by this store, not registered in Bioregistry
LOCAL_PREFIXES = {"rxnorm.rela"}


@lru_cache(maxsize=1_000_000)
def normalize_curie(curie: str) -> str | None:
    """Return a CURIE in Bioregistry's standard form, or None if invalid."""
    if curie.split(":", 1)[0] in LOCAL_PREFIXES:
        return curie
    try:
        return bioregistry.normalize_curie(curie)
    except ValueError:
        return None


def snapshot_id(prefix: str, version: str, build: int) -> str:
    """Return the identifier of a snapshot, e.g. mondo/2026-11-03/1."""
    return f"{prefix}/{version}/{build}"


def parse_snapshot(snapshot: str) -> tuple[str, str, int]:
    """Return the prefix, version and build of a snapshot identifier."""
    prefix, version, build = snapshot.split("/")
    return prefix, version, int(build)


def raw_key(prefix: str, version: str, name: str) -> str:
    """Return the store key of a file of a release."""
    return f"raw/{prefix}/{version}/{name}"


def tables_key(snapshot: str, name: str) -> str:
    """Return the store key of a file of a snapshot."""
    return f"tables/{snapshot}/{name}"


def sha256(path: Path) -> str:
    """Return the SHA-256 hex digest of a file."""
    digest = hashlib.sha256()
    with open(path, "rb") as file:
        while chunk := file.read(1 << 20):
            digest.update(chunk)
    return digest.hexdigest()
