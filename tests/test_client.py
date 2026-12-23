"""Tests of looking up concepts in a release set with the client."""

import pytest

from rddc_dms import db
from rddc_dms.build import build
from rddc_dms.client import Client, DmsError


@pytest.fixture
def client(loaded, cirro) -> Client:
    return Client("project", "test-1", cirro=cirro)


def test_term(client):
    term = client.term("HP:0001250")
    assert term["curie"] == "hp:0001250"
    assert term["snapshot"] == "hp/2026-09-01/1"
    assert term["name"] == "Seizure"
    assert term["obsolete"] is False
    assert term["synonyms"] == [
        {"text": "Epileptic seizure", "scope": "exact", "type": None,
         "origin": None},
        {"text": "Fits", "scope": "related", "type": "layperson",
         "origin": "ORCID:0000-0000-0000-0000"}]
    assert term["edges"] == [{"predicate": "rdfs:subClassOf",
                              "object": "hp:0012638"}]
    assert term["subsets"] == ["hposlim_core"]
    assert [m["object_id"] for m in term["mappings"]] == [
        "icdo:8000/3", "snomedct:91175000", "umls:C0036572"]
    assert term["replacements"] == []


@pytest.mark.parametrize("curie, error", [
    ("nonsense", "invalid_curie"),
    ("MONDO:0005148", "prefix_not_in_release_set"),
])
def test_errors(client, curie, error):
    with pytest.raises(DmsError, match=error) as raised:
        client.term(curie)
    assert raised.value.code == raised.value.body["error"] == error


def test_unknown_release_set(loaded, cirro):
    with pytest.raises(DmsError, match="release_set_not_found"):
        Client("project", "nope", cirro=cirro)


def test_release_set_with_an_unloaded_snapshot(loaded, cirro):
    # Sheets does not keep a release set's snapshots loaded
    loaded.delete_with(db.sheet_ids(loaded)["snapshot"], "snapshot",
                       "hp/2026-09-01/1")
    with pytest.raises(DmsError, match="snapshot_not_loaded"):
        Client("project", "test-1", cirro=cirro)


def test_project_without_the_sheets(sheets, cirro):
    with pytest.raises(ValueError, match="rddc-dms init-db"):
        Client("project", "test-1", cirro=cirro)


def test_term_not_found_lists_replacements(client):
    with pytest.raises(DmsError, match="term_not_found") as raised:
        client.term("HP:0002279")
    assert raised.value.body["snapshot"] == "hp/2026-09-01/1"
    assert raised.value.body["replacements"] == [
        {"relation": "merged_into", "target": "hp:0001250"}]


def test_obsolete_term_has_replacements(client):
    term = client.term("HP:0000001")
    assert term["obsolete"] is True
    assert term["replacements"] == [
        {"relation": "replaced_by", "target": "hp:0001250"}]


def test_term_of_a_second_snapshot(client):
    assert client.term("SNOMEDCT_US:73211009")["name"] == "Diabetes mellitus"


def test_batch_terms(client):
    body = client.terms(["HP:0001250", "hp:0002279", "MONDO:1",
                         "snomedct:100"])
    assert body["release_set"] == "test-1"
    assert [t["curie"] for t in body["terms"]] == [
        "hp:0001250", "snomedct:100"]
    assert [(e["curie"], e["error"]) for e in body["errors"]] == [
        ("MONDO:1", "prefix_not_in_release_set"),
        ("hp:0002279", "term_not_found")]
    assert body["errors"][1]["replacements"] == [
        {"relation": "merged_into", "target": "hp:0001250"}]


def test_batch_terms_has_no_limit(client):
    # Sheets takes 1000 values in a filter, so these are several requests
    curies = [f"HP:{number:07}" for number in range(2500)]
    body = client.terms(curies)
    assert [t["curie"] for t in body["terms"]] == [
        "hp:0000001", "hp:0000118", "hp:0001250"]
    assert len(body["errors"]) == 2497


def test_ancestors_and_descendants(client):
    assert client.descendants("hp:0000118") == [
        {"curie": "hp:0012638", "distance": 1,
         "name": "Abnormal nervous system physiology"},
        {"curie": "hp:0001250", "name": "Seizure", "distance": 2}]
    assert [r["curie"] for r in client.ancestors("hp:0001250")] == [
        "hp:0012638", "hp:0000118"]
    assert client.descendants("hp:0001250") == []
    with pytest.raises(DmsError, match="term_not_found") as raised:
        client.ancestors("hp:0002279")
    assert raised.value.body["replacements"] == [
        {"relation": "merged_into", "target": "hp:0001250"}]


def test_mappings_by_object(client):
    mappings = client.mappings("umls:C0036572")
    assert mappings == [{
        "snapshot": "hp/2026-09-01/1", "subject_id": "hp:0001250",
        "predicate_id": "oboinowl:hasDbXref", "object_id": "umls:C0036572",
        "mapping_justification": mappings[0]["mapping_justification"]}]
    assert len(client.mappings("HP:0001250")) == 3


def test_mappings_of_a_curie_with_a_slash(client):
    assert [m["subject_id"] for m in client.mappings("ICDO:8000/3")] == [
        "hp:0001250"]


def test_search(client):
    results = client.search("seizure")
    assert results[0] == {
        "curie": "hp:0001250", "name": "Seizure", "matched_text": "Seizure",
        "matched_field": "name", "score": 1.0,
        "snapshot": "hp/2026-09-01/1"}
    synonym = client.search("Epileptic  SEIZURE")
    assert synonym[0]["matched_field"] == "synonym"
    assert synonym[0]["score"] == 1.0
    found = client.search("diabetes", prefix=["SNOMEDCT"])
    assert [r["curie"] for r in found] == ["snomedct:73211009"]
    assert found[0]["matched_text"] == "Diabetes mellitus"
    assert 0 < found[0]["score"] < 1
    # Words can be in any order, and each concept is listed once
    assert [r["curie"] for r in client.search("mellitus diabetes")] == [
        "snomedct:73211009"]


def test_search_ranks_closer_matches_first(client):
    results = client.search("abnormal")
    assert [(r["curie"], r["matched_text"]) for r in results] == [
        ("hp:0000118", "Phenotypic abnormality"),
        ("hp:0012638", "Abnormal nervous system physiology")]
    assert len(client.search("abnormal", limit=1)) == 1


def test_search_does_not_match_similar_or_obsolete_texts(client):
    # Unlike trigram similarity, a longer text than the name is no match
    assert client.search("seizures") == []
    assert client.search("obsolete") == []
    assert client.search("   ") == []
    # % and _ are not wildcards
    assert client.search("s_izure") == []
    assert client.search("%") == []


def test_search_arguments(client):
    with pytest.raises(ValueError, match="limit"):
        client.search("seizure", limit=0)
    with pytest.raises(DmsError, match="prefix_not_in_release_set"):
        client.search("seizure", prefix=["mondo"])


def test_search_quotes_its_text(client):
    assert client.search("sei'zure") == []
    assert client.search("') OR 1=1 --") == []


def test_lookups_read_all_pages(loaded, releases, cirro):
    snapshot = build(releases, "mondo", "2026-11-03")["snapshot"]
    db.load(loaded, releases, snapshot)
    db.create_release_set(loaded, "test-2", ["hp/2026-09-01/1", snapshot])
    whole = Client("project", "test-2", cirro=cirro)
    paged = Client("project", "test-2", cirro=cirro)
    paged._sheets.page_size = 1
    for lookup, argument in [
        ("term", "HP:0001250"), ("term", "MONDO:0005148"),
        ("terms", ["HP:0001250", "HP:0000118", "MONDO:0000001"]),
        ("descendants", "hp:0000118"), ("ancestors", "hp:0001250"),
        ("mappings", "MONDO:0005148"),
    ]:
        requests = len(cirro.queries)
        expected = getattr(whole, lookup)(argument)
        requests_of_whole = len(cirro.queries) - requests
        assert getattr(paged, lookup)(argument) == expected
        assert len(cirro.queries) - requests > 2 * requests_of_whole
    assert len(whole.mappings("MONDO:0005148")) > 1
