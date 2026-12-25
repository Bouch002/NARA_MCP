"""
Offline tests: failed searches must never look like "nothing found", and the
query parameters must be ones NARA's API recognises. Uses a temporary cache.

Run with: python -m pytest test_search_errors.py
"""

import json

import pytest

import server

# From https://catalog.archives.gov/api/v2/swagger.json (GET /records/search)
KNOWN_PARAMS = {"q", "limit", "page", "startDate", "endDate", "recordGroupNumber",
                "levelOfDescription", "naId_is"}

SEARCHES = [
    ("nara_search_person", {"forename": "John", "surname": "Gillan", "date_from": 1916}),
    ("nara_search_records", {"query": "Gillan", "collection": "36", "date_from": 1916,
                             "date_to": 1917, "level": "item"}),
    ("nara_search_military", {"query": "Irish Brigade", "war": "civil_war"}),
    ("nara_search_immigration", {"surname": "Gillan", "arrival_year_from": 1916}),
    ("nara_get_record", {"identifier": "314109661"}),
    ("nara_search_presidential", {"query": "missile", "president": "kennedy"}),
]


def hit(naid="1", held_by="John F. Kennedy Library", **record):
    record = {"title": "T", "physicalOccurrences": [{"referenceUnits": [{"name": held_by}]}],
              **record}
    return {"_id": naid, "_source": {"record": record}}


def reply(*hits):
    return {"body": {"hits": {"hits": list(hits)}}}


@pytest.fixture(autouse=True)
def temp_cache(tmp_path, monkeypatch):
    monkeypatch.setattr(server, "DB_PATH", tmp_path / "cache.db")
    monkeypatch.setattr(server, "_db", None)
    yield
    if server._db is not None:
        server._db.close()


def call(name, args):
    result = server._dispatch(name, args)
    return result, json.loads(result["content"][0]["text"])


def searches_saved():
    return server._get_db().execute("SELECT COUNT(*) FROM searches").fetchone()[0]


@pytest.mark.parametrize("name,args", SEARCHES)
def test_failure_is_reported_not_cached_and_retried(name, args, monkeypatch):
    def fail(*_):
        raise RuntimeError("NARA API error 500")
    monkeypatch.setattr(server, "_api_call", fail)
    result, body = call(name, args)
    assert result["isError"] is True
    assert body["search_failed"] is True
    assert "500" in body["error"]
    assert body["result_count"] is None
    assert searches_saved() == 0

    monkeypatch.setattr(server, "_api_call", lambda *_: reply(hit()))
    result, body = call(name, args)
    assert "isError" not in result
    assert body["from_cache"] is False
    assert body.get("record") or body["result_count"] == 1
    assert call(name, args)[1]["from_cache"] is True


@pytest.mark.parametrize("name,args", SEARCHES)
def test_only_documented_parameters_are_sent(name, args, monkeypatch):
    sent = []
    monkeypatch.setattr(server, "_api_call", lambda _, p: sent.append(p) or reply())
    call(name, args)
    assert sent
    assert set().union(*sent) <= KNOWN_PARAMS


def test_genuine_zero_is_still_a_zero(monkeypatch):
    monkeypatch.setattr(server, "_api_call", lambda *_: reply())
    result, body = call("nara_search_records", {"query": "Zzyx"})
    assert "isError" not in result
    assert body["result_count"] == 0
    assert searches_saved() == 1


def test_each_record_group_is_searched_and_duplicates_merged(monkeypatch):
    groups = []

    def api(_, params):
        groups.append(params["recordGroupNumber"])
        return reply(hit("same"), hit(params["recordGroupNumber"]))
    monkeypatch.setattr(server, "_api_call", api)
    _, body = call("nara_search_military", {"query": "x", "war": "civil_war"})
    assert groups == ["94", "109", "15"]
    assert [r["naid"] for r in body["records"]] == ["same", "94", "109", "15"]


def test_one_failed_record_group_fails_the_search(monkeypatch):
    def api(_, params):
        if params["recordGroupNumber"] == "85":
            raise RuntimeError("timeout")
        return reply(hit())
    monkeypatch.setattr(server, "_api_call", api)
    assert call("nara_search_immigration", {"surname": "Gillan"})[1]["search_failed"] is True
    assert searches_saved() == 0


def test_unexpected_response_is_an_error():
    with pytest.raises(RuntimeError):
        server._parse_records({"message": "nope"})


def test_dates_and_record_group_are_read(monkeypatch):
    raw = reply(
        hit("1", inclusiveStartDate={"year": 1916}, inclusiveEndDate={"logicalDate": "1917-12-31"},
            ancestors=[{"naId": 344}, {"naId": 9, "recordGroupNumber": 85}]),
        hit("2", productionDates=[{"year": 1962}], recordGroupNumber=36),
        hit("3"),
    )
    got = [(r["date_start"], r["date_end"], r["record_group"]) for r in server._parse_records(raw)]
    assert got == [("1916", "1917", "85"), ("1962", "1962", "36"), ("", "", "")]


def test_presidential_keeps_only_that_library(monkeypatch):
    raw = reply(hit("1"), hit("2", "Harry S. Truman Library"), hit("3", "National Archives at Boston"))
    monkeypatch.setattr(server, "_api_call", lambda *_: raw)
    _, body = call("nara_search_presidential", {"query": "x", "president": "kennedy"})
    assert [r["naid"] for r in body["records"]] == ["1"]
