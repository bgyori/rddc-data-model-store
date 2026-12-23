"""Synthetic releases in the OBO, RxNorm RRF and SNOMED CT RF2 formats.

The content is made up for testing. Only the formats, column layouts and
SNOMED CT metadata concept identifiers follow the real releases.

Loading and lookups run against a stand-in for Cirro Sheets, in fake_cirro.
"""

import zipfile
from pathlib import Path

import pytest
from fake_cirro import FakeCirro

from rddc_dms import db
from rddc_dms.adapters.rxnorm import CONSO, CUI, REL, SAT
from rddc_dms.build import build
from rddc_dms.fetch import upload
from rddc_dms.sheets import Sheets
from rddc_dms.store import LocalStore

HP_OBO = """\
format-version: 1.2
data-version: hp/releases/2026-09-01
subsetdef: hposlim_core "Core clinical terminology"
synonymtypedef: layperson "layperson term"

[Term]
id: HP:0000118
name: Phenotypic abnormality

[Term]
id: HP:0012638
name: Abnormal nervous system physiology
is_a: HP:0000118 ! Phenotypic abnormality

[Term]
id: HP:0001250
name: Seizure
def: "An intermittent \\"abnormality\\" of nervous system physiology." [PMID:1]
synonym: "Epileptic seizure" EXACT []
synonym: "Fits" RELATED layperson [ORCID:0000-0000-0000-0000]
xref: UMLS:C0036572
xref: SNOMEDCT_US:91175000
xref: ICDO:8000/3
is_a: HP:0012638 ! Abnormal nervous system physiology
alt_id: HP:0002279
subset: hposlim_core
property_value: IAO:0000233 "https://example.org/issue/1" xsd:anyURI
property_value: IAO:0000116 "" xsd:string

[Term]
id: HP:0000001
name: obsolete abnormality
is_obsolete: true
replaced_by: HP:0001250
"""

MONDO_OBO = """\
format-version: 1.2
data-version: releases/2026-11-03

[Term]
id: MONDO:0000001
name: disease

[Term]
id: MONDO:0005148
name: type 2 diabetes mellitus
xref: DOID:9352 {source="MONDO:equivalentTo"}
xref: ICD10CM:E11 {source="MONDO:mondoIsBroaderThanSource"}
xref: NCIT:C26747 {source="MONDO:equivalentTo", source="MONDO:mondoIsNarrowerThanSource"}
property_value: skos:exactMatch DOID:9352
property_value: skos:closeMatch OMIM:125853
is_a: MONDO:0000001 ! disease
relationship: part_of MONDO:0000001
relationship: RO:0004003 HGNC:6091
relationship: should_conform_to http://example.org/pattern.yaml

[Term]
id: BFO:0000001
name: entity

[Typedef]
id: part_of
name: part of
xref: BFO:0000050
"""


def rrf(columns: list[str], **values) -> str:
    """Return an RRF line with the given values, in RRF's trailing-| style."""
    return "|".join(values.get(c, "") for c in columns) + "|\n"


def atom(rxcui, rxaui, sab, tty, code, text, suppress="N"):
    return rrf(CONSO, RXCUI=rxcui, LAT="ENG", RXAUI=rxaui, SAB=sab, TTY=tty,
               CODE=code, STR=text, SUPPRESS=suppress)


RXNORM_FILES = {
    "RXNCONSO.RRF": [
        atom("161", "A1", "RXNORM", "IN", "161", "acetaminophen"),
        atom("161", "A2", "MMSL", "IN", "d00049", "Acetaminophen"),
        atom("161", "A3", "ATC", "RXN_IN", "N02BE01", "acetaminophen"),
        atom("161", "A4", "RXNORM", "SY", "161", "APAP"),
        atom("161", "A9", "SNOMEDCT_US", "FN", "387517004",
             "Paracetamol (substance)"),
        atom("161", "A10", "SNOMEDCT_US", "PT", "387517004", "Paracetamol"),
        atom("161", "A5", "DRUGBANK", "IN", "DB00316", "Acetaminophen",
             suppress="O"),
        atom("198440", "A6", "RXNORM", "SCD", "198440",
             "acetaminophen 500 MG Oral Tablet"),
        atom("198440", "A7", "RXNORM", "PSN", "198440",
             "Acetaminophen 500 mg tablet"),
        atom("999", "A8", "MMSL", "BD", "x", "Only in another source"),
    ],
    "RXNREL.RRF": [
        rrf(REL, RXCUI1="161", STYPE1="CUI", REL="RO", RXCUI2="198440",
            STYPE2="CUI", RELA="has_ingredient", SAB="RXNORM"),
        rrf(REL, RXAUI1="A2", STYPE1="AUI", REL="RO", RXAUI2="A6",
            STYPE2="AUI", RELA="atom_relation", SAB="RXNORM"),
    ],
    "RXNSAT.RRF": [
        rrf(SAT, RXCUI="198440", RXAUI="A6", ATN="NDC", SAB="RXNORM",
            ATV="00000000001", SUPPRESS="N"),
        rrf(SAT, RXCUI="198440", RXAUI="A6", ATN="NDC", SAB="MMSL",
            ATV="00000000002", SUPPRESS="N"),
    ],
    "RXNCUI.RRF": [
        rrf(CUI, CUI1="100", VER_START="2020", VER_END="2021",
            CARDINALITY="1", CUI2="161"),
        rrf(CUI, CUI1="101", VER_START="2020", VER_END="2021",
            CARDINALITY="2", CUI2="198440"),
        rrf(CUI, CUI1="161", VER_START="2020", VER_END="2026",
            CARDINALITY="1", CUI2="161"),
    ],
}

US = "900000000000509007"
GB = "900000000000508004"
PREFERRED = "900000000000548007"
ACCEPTABLE = "900000000000549004"
FSN = "900000000000003001"
SYNONYM = "900000000000013009"
DEFINITION = "900000000000550004"
INFERRED = "900000000000011006"
STATED = "900000000000010007"


def rf2(header: str, rows: list[str]) -> str:
    """Return an RF2 file with tab-separated columns and CRLF line ends."""
    return "".join(line.replace(" ", "\t") + "\r\n"
                   for line in [header, *rows])


SNOMED_FILES = {
    "Terminology/sct2_Concept_Snapshot_US1000124_20260901.txt": rf2(
        "id effectiveTime active moduleId definitionStatusId", [
            "138875005 20020131 1 m 900000000000074008",
            "404684003 20020131 1 m 900000000000074008",
            "73211009 20020131 1 m 900000000000074008",
            "100 20020131 0 m 900000000000074008",
        ]),
    "Terminology/sct2_Description_Snapshot-en_US1000124_20260901.txt": rf2(
        "id effectiveTime active moduleId conceptId languageCode typeId "
        "term caseSignificanceId", [
            f"d1 2002 1 m 73211009 en {FSN} Diabetes_mellitus_(disorder) c",
            f"d2 2002 1 m 73211009 en {SYNONYM} Diabetes_mellitus c",
            f"d3 2002 1 m 73211009 en {SYNONYM} DM_-_Diabetes_mellitus c",
            f"d4 2002 1 m 73211009 en {SYNONYM} Diabetes_(GB_only) c",
            f"d5 2002 0 m 73211009 en {SYNONYM} Retired_synonym c",
            f"d6 2002 1 m 404684003 en {SYNONYM} Clinical_finding c",
            f"d7 2002 1 m 138875005 en {SYNONYM} SNOMED_CT_Concept c",
        ]),
    "Terminology/sct2_TextDefinition_Snapshot-en_US1000124_20260901.txt": rf2(
        "id effectiveTime active moduleId conceptId languageCode typeId "
        "term caseSignificanceId", [
            f"t1 2002 1 m 73211009 en {DEFINITION} A_metabolic_disease. c",
        ]),
    "Terminology/sct2_Relationship_Snapshot_US1000124_20260901.txt": rf2(
        "id effectiveTime active moduleId sourceId destinationId "
        "relationshipGroup typeId characteristicTypeId modifierId", [
            f"r1 2002 1 m 73211009 404684003 0 116680003 {INFERRED} x",
            f"r2 2002 1 m 404684003 138875005 0 116680003 {INFERRED} x",
            f"r3 2002 1 m 73211009 113331007 1 363698007 {INFERRED} x",
            f"r4 2002 1 m 73211009 138875005 0 116680003 {STATED} x",
            f"r5 2002 0 m 100 404684003 0 116680003 {INFERRED} x",
        ]),
    "Refset/Language/der2_cRefset_LanguageSnapshot-en_US1000124_20260901.txt":
        rf2("id effectiveTime active moduleId refsetId "
            "referencedComponentId acceptabilityId", [
                f"l1 2002 1 m {US} d1 {PREFERRED}",
                f"l2 2002 1 m {US} d2 {PREFERRED}",
                f"l3 2002 1 m {US} d3 {ACCEPTABLE}",
                f"l4 2002 1 m {GB} d4 {PREFERRED}",
                f"l5 2002 1 m {US} d5 {ACCEPTABLE}",
                f"l6 2002 1 m {US} d6 {PREFERRED}",
                f"l7 2002 1 m {US} d7 {PREFERRED}",
                f"l8 2002 1 m {US} t1 {PREFERRED}",
            ]),
    "Refset/Content/der2_cRefset_AssociationSnapshot_US1000124_20260901.txt":
        rf2("id effectiveTime active moduleId refsetId "
            "referencedComponentId targetComponentId", [
                "a1 2002 1 m 900000000000526001 100 73211009",
                "a2 2002 1 m 1186921001 100 404684003",
            ]),
}


def entry(prefix: str) -> dict:
    """Return a standards registry entry for a prefix."""
    return {"id": prefix.upper(), "bioregistryPrefix": prefix,
            "releaseVersion": None}


@pytest.fixture
def store(tmp_path) -> LocalStore:
    return LocalStore(tmp_path / "store")


@pytest.fixture
def releases(tmp_path, store) -> LocalStore:
    """Return a store with the synthetic releases registered in it."""
    source = tmp_path / "source"
    source.mkdir()
    (source / "hp.obo").write_text(HP_OBO)
    (source / "mondo.obo").write_text(MONDO_OBO)
    rxnorm = source / "RxNorm_full_12072026.zip"
    with zipfile.ZipFile(rxnorm, "w") as archive:
        for name, lines in RXNORM_FILES.items():
            archive.writestr(f"rrf/{name}", "".join(lines))
            # The release also contains the prescribable subset
            archive.writestr(f"prescribe/rrf/{name}", "".join(lines[:1]))
    snomed = source / "SnomedCT_US1000124_20260901T120000Z.zip"
    with zipfile.ZipFile(snomed, "w") as archive:
        for name, text in SNOMED_FILES.items():
            archive.writestr(f"SnomedCT/Snapshot/{name}",
                             text.replace("_", " "))
    for prefix, version, path in [
        ("hp", "2026-09-01", source / "hp.obo"),
        ("mondo", "2026-11-03", source / "mondo.obo"),
        ("rxnorm", "2026-12-07", rxnorm),
        ("snomedct", "2026-09-01", snomed),
    ]:
        upload(store, entry(prefix), version, [Path(path)], "MANUAL",
               ["https://example.org"])
    return store


@pytest.fixture
def cirro(tmp_path) -> FakeCirro:
    return FakeCirro(tmp_path / "cirro")


@pytest.fixture
def sheets(cirro) -> Sheets:
    """Return the sheets of a project, without waits between job checks."""
    sheets = Sheets("project", cirro)
    sheets.poll_interval = 0
    return sheets


@pytest.fixture
def empty(sheets) -> Sheets:
    """Return the sheets of a project in which no snapshot is loaded."""
    db.init_schema(sheets)
    return sheets


@pytest.fixture
def loaded(releases, sheets) -> Sheets:
    """Return sheets with two loaded snapshots, in release set test-1."""
    db.init_schema(sheets)
    for prefix, version in [("hp", "2026-09-01"), ("snomedct", "2026-09-01")]:
        snapshot = build(releases, prefix, version)["snapshot"]
        db.load(sheets, releases, snapshot)
    db.create_release_set(sheets, "test-1", ["hp/2026-09-01/1",
                                             "snomedct/2026-09-01/1"])
    return sheets
