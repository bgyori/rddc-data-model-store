# rddc-data-model-store

Versioned storage of ontologies and terminologies for the RDDC Data Model
Store, loaded into [Cirro Sheets](https://docs.cirro.bio/features/sheets/)
for looking up concepts in a fixed set of versions.

## Concepts

- **Resource**: an ontology or terminology, identified by its Bioregistry
  prefix. The resources and where to obtain them are read from the RDDC
  standards registry (`standards_registry.yaml` in rddc-model).
- **Release**: one version of a resource as its source distributes it. Its
  files are stored as downloaded and never changed, with a manifest of their
  source, retrieval time, license and checksums.
- **Snapshot**: the tables built from one release by its source adapter:
  terms, synonyms, subsets, edges, mappings, replacements and the subclass
  closure. A snapshot is identified as `PREFIX/VERSION/BUILD`, and
  rebuilding a release creates a new snapshot rather than changing one.
- **Release set**: a named set of loaded snapshots, at most one per resource,
  fixed when it is created. Consumers pin a release set, so their results can
  be reproduced, and a new release is adopted by creating a new release set.

Terms are identified by CURIEs in Bioregistry's standard form.

## Installation

The package has optional dependency groups, so that each deployment installs
only what it uses:

| Group | For |
|---|---|
| `pipeline` | the `rddc-dms` command: fetching, building and loading |
| `s3` | a store in S3 |
| `client` | the Python client |
| `tests` | all of the above, and pytest |

For example, `pip install "rddc-dms[client]"` to look up concepts, or
`pip install -e ".[tests]"` for development. There is no server to run:
loaded snapshots are served by Cirro.

## Configuration

`DMS_HOME` contains the default store, the downloaded registry, and the
local copies of files read from an S3 store.

| Variable | Content |
|---|---|
| `DMS_HOME` | directory of local files, by default `~/.data/rddc_dms` |
| `DMS_STORE` | local directory or `s3://bucket/prefix` for releases and snapshots, by default `$DMS_HOME/store` |
| `DMS_CIRRO_PROJECT` | ID of the Cirro project that snapshots are loaded into |
| `CIRRO_CLIENT_ID`, `CIRRO_CLIENT_SECRET` | a Cirro OAuth app to sign in as, for running without a person |
| `DMS_REGISTRY` | URL or path of the standards registry, by default at a fixed rddc-model commit |
| `UMLS_API_KEY` | UTS API key, for resources distributed by the NLM |

Cirro is reached with the [Cirro SDK](https://github.com/CirroBio/Cirro-SDK-Python).
Without an OAuth app, the SDK uses the instance and login that
`cirro configure` saved, or `CIRRO_BASE_URL` and a login in the browser.

What a user can do follows from their role in the Cirro project:

| Role | Can |
|---|---|
| Collaborator | look up concepts |
| Contributor | create the sheets, load and unload snapshots, create and delete release sets |

## Usage

```
rddc-dms fetch PREFIX...                  # download the latest releases
rddc-dms list                             # releases in the store and builds
rddc-dms build PREFIX VERSION             # build a snapshot of a release
rddc-dms init-db                          # create the sheets, once
rddc-dms load SNAPSHOT...                 # load snapshots into Cirro Sheets
rddc-dms release create NAME SNAPSHOT...  # create a release set
rddc-dms unload SNAPSHOT                  # delete a snapshot's rows
```

A release obtained by hand is added with
`rddc-dms register PREFIX VERSION FILE... --source-url URL`. Each command has
`--help`.

## Sheets

`rddc-dms init-db` creates these sheets in the `dms` namespace of the Cirro
project:

| Sheet | Rows |
|---|---|
| `snapshot` | the snapshots, with their manifest and table checksums |
| `release_set` | the release sets |
| `release_member` | the snapshot of each resource in a release set |
| `term`, `synonym`, `subset`, `edge`, `mapping`, `replacement`, `ancestor` | the tables of all loaded snapshots. The first column of each is `snapshot` |

Sheets has no keys over several columns, no foreign keys that it enforces,
and no transaction over several sheets. In place of them:

- `snapshot.snapshot` and `release_set.name` are unique columns.
- `release_member.member` has the release set and the prefix as one value,
  `NAME/PREFIX`, and is unique, so a release set has one snapshot of a
  resource.
- A snapshot is loaded once it has a row in `snapshot`, which is stored after
  all of its other rows. A load that failed can be run again: it first
  deletes what was stored. `rddc-dms unload` also deletes it.
- `rddc-dms unload` refuses a snapshot that is in a release set.

The rows of a snapshot are stored in the order of their columns, so the rows
of a term are next to each other.

Different snapshots can be loaded at the same time. If two commands change
the same sheet at the same moment, Sheets can refuse one of the changes, and
that command fails and can be run again.

Do not load one snapshot twice at the same time, which can store its rows
twice. `load` compares the number of rows with the snapshot's `tables.json`,
so at least one of the two loads fails. Unload the snapshot then, and load it
again.

Sheets keeps the history of each sheet, one version for each change: all
versions of the last three years, and always the latest 10,000. It shows
whether rows of a loaded snapshot were changed. Rows that are unloaded stay in
the history until their version expires, which in practice is never. To remove
them for good, delete the sheet.

The sheets can also be read in the Cirro portal and queried with SQL there:
`SELECT * FROM dms.term WHERE snapshot = 'mondo/2026-11-03/1'`.

## Client

```python
from rddc_dms.client import Client

client = Client(PROJECT_ID, RELEASE_SET)
client.term(CURIE)            # name, definition, synonyms, edges, mappings
client.terms([CURIE, ...])    # records, and errors for CURIEs without one
client.descendants(CURIE)
client.mappings(CURIE)
client.search(TEXT, prefix=[PREFIX])
```

The client reads the rows of the release set's snapshots with filtered row
queries. A lookup is a few requests to Cirro, so `terms` is the way to look up
many concepts.

`search` is one SQL query. It finds the names and synonyms that contain every
word of the text, ignoring case, and ranks them by how much of the name or
synonym the text covers. It does not find similar spellings.

## Adding a resource

A resource needs an entry in the standards registry, a fetcher for the
entry's `versionSelectionMethod` in `fetch.py`, and an adapter for its source
format in `adapters/`. An adapter is a module with a function
`read(paths, prefix)` that yields `(table, row)` pairs, which are validated
against the data model in `model.py` when the snapshot is built.

## Tests

```
pytest
```

The tests use small synthetic releases in each source format. Loading and
lookups are tested against a stand-in for Cirro Sheets (`tests/fake_cirro.py`)
that keeps sheets in a local DuckDB database, so the tests need no Cirro
project.
