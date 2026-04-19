#!/usr/bin/env python3
"""
Quick smoke-test for the NARA MCP server.
Sends JSON-RPC messages over stdin/stdout and checks responses.
No API key required for the static / cache-only tests.
"""

import io
import json
import subprocess
import sys
from pathlib import Path

# Force UTF-8 output on Windows
sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", errors="replace")

SERVER = Path(__file__).parent / "server.py"
PASS   = "\033[92mPASS\033[0m"
FAIL   = "\033[91mFAIL\033[0m"

def run_messages(messages: list[dict], env_extra: dict | None = None) -> list[dict]:
    """Spin up the server, send all messages, collect responses."""
    import os
    env = os.environ.copy()
    if env_extra:
        env.update(env_extra)

    payload = "\n".join(json.dumps(m) for m in messages) + "\n"
    proc = subprocess.run(
        [sys.executable, str(SERVER)],
        input=payload,
        capture_output=True,
        text=True,
        timeout=15,
        env=env,
    )
    responses = []
    for line in proc.stdout.splitlines():
        line = line.strip()
        if line:
            try:
                responses.append(json.loads(line))
            except json.JSONDecodeError:
                pass
    return responses


def check(label: str, condition: bool, detail: str = "") -> bool:
    status = PASS if condition else FAIL
    print(f"  [{status}] {label}")
    if not condition and detail:
        print(f"         {detail}")
    return condition


def find_response(responses: list[dict], msg_id: int) -> dict | None:
    return next((r for r in responses if r.get("id") == msg_id), None)


def find_tool_result_text(response: dict | None) -> str:
    try:
        return response["result"]["content"][0]["text"]  # type: ignore[index]
    except (KeyError, IndexError, TypeError):
        return ""


all_passed = True

# -- Test 1: Protocol handshake ---------------------------------------------
print("\n-- Test 1: Protocol handshake --")
responses = run_messages([
    {"jsonrpc": "2.0", "id": 1, "method": "initialize",
     "params": {"protocolVersion": "2024-11-05", "capabilities": {}, "clientInfo": {"name": "test"}}},
    {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
])

r1 = find_response(responses, 1)
r2 = find_response(responses, 2)

ok = check("initialize returns protocolVersion",
           r1 and r1.get("result", {}).get("protocolVersion") == "2024-11-05")
all_passed = all_passed and ok

ok = check("serverInfo name is 'nara-mcp'",
           r1 and r1.get("result", {}).get("serverInfo", {}).get("name") == "nara-mcp")
all_passed = all_passed and ok

tools = r2.get("result", {}).get("tools", []) if r2 else []
tool_names = {t["name"] for t in tools}
EXPECTED_TOOLS = {
    "nara_search_history", "nara_suggest_series", "nara_search_person",
    "nara_search_records", "nara_search_military", "nara_search_immigration",
    "nara_get_record", "nara_search_presidential",
}
ok = check(f"tools/list returns all 8 tools (got {len(tools)})",
           tool_names == EXPECTED_TOOLS,
           f"Missing: {EXPECTED_TOOLS - tool_names}")
all_passed = all_passed and ok

ok = check("every tool has inputSchema",
           all("inputSchema" in t for t in tools))
all_passed = all_passed and ok

# -- Test 2: nara_suggest_series (static — no API call) --------------------
print("\n-- Test 2: nara_suggest_series (static, no API) --")
responses = run_messages([
    {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
    {"jsonrpc": "2.0", "id": 2, "method": "tools/call",
     "params": {"name": "nara_suggest_series",
                "arguments": {"context": "WWI soldier born 1895 New York immigrant from Ireland"}}},
    {"jsonrpc": "2.0", "id": 3, "method": "tools/call",
     "params": {"name": "nara_suggest_series",
                "arguments": {"context": "sailor piracy ship 1820"}}},
    {"jsonrpc": "2.0", "id": 4, "method": "tools/call",
     "params": {"name": "nara_suggest_series",
                "arguments": {"context": "civil war union army pension"}}},
])

for msg_id, context, expected_cat, expected_tna_series in [
    (2, "wwi+ireland",   "military_wwi",             "WO 363"),
    (3, "sailor/piracy", "military_naval",            "ADM 36"),
    (4, "civil war",     "military_army_civil_war_union", "WO 97"),
]:
    r = find_response(responses, msg_id)
    text = find_tool_result_text(r)
    result = json.loads(text) if text else {}

    ok = check(f"[{context}] from_cache=True", result.get("from_cache") is True)
    all_passed = all_passed and ok

    ok = check(f"[{context}] suggestions includes '{expected_cat}'",
               expected_cat in result.get("suggestions", {}))
    all_passed = all_passed and ok

    # Check TNA link is present in the category
    suggestions = result.get("suggestions", {})
    tna_entries = suggestions.get(expected_cat, {}).get("tna_complementary", [])
    tna_series_names = [e.get("series", "") for e in tna_entries]
    ok = check(f"[{context}] TNA series '{expected_tna_series}' linked",
               any(expected_tna_series in s for s in tna_series_names))
    all_passed = all_passed and ok

    # Check Old Bailey link is present
    ob_entries = suggestions.get(expected_cat, {}).get("old_bailey_complementary", [])
    ok = check(f"[{context}] Old Bailey search URL present",
               any("old_bailey_search_url" in e or "note" in e for e in ob_entries))
    all_passed = all_passed and ok

# -- Test 3: nara_search_history (cache query — no API) --------------------
print("\n-- Test 3: nara_search_history (empty cache — no API) --")
responses = run_messages([
    {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
    {"jsonrpc": "2.0", "id": 2, "method": "tools/call",
     "params": {"name": "nara_search_history", "arguments": {}}},
    {"jsonrpc": "2.0", "id": 3, "method": "tools/call",
     "params": {"name": "nara_search_history",
                "arguments": {"gedcom_id": "@I99@"}}},
])

for msg_id, label in [(2, "no filter"), (3, "gedcom_id filter")]:
    r = find_response(responses, msg_id)
    text = find_tool_result_text(r)
    result = json.loads(text) if text else {}
    ok = check(f"[{label}] from_cache=True", result.get("from_cache") is True)
    all_passed = all_passed and ok
    ok = check(f"[{label}] 'searches' key present", "searches" in result)
    all_passed = all_passed and ok

# -- Test 4: GEDCOM eligibility logic --------------------------------------
print("\n-- Test 4: GEDCOM eligibility derivation (internal) --")
# Import the module directly to unit-test the helpers
import importlib.util, os
spec = importlib.util.spec_from_file_location("server", SERVER)
mod  = importlib.util.load_from_spec = None
try:
    spec2 = importlib.util.spec_from_file_location("nara_server", SERVER)
    m = importlib.util.module_from_spec(spec2)
    spec2.loader.exec_module(m)  # type: ignore

    cases = [
        # (date_from, date_to, birthplace, occupation, must_include, must_exclude, label)
        (1880, 1950, "County Cork, Ireland", None,
         ["wwi_draft", "immigration", "passenger_lists"], [], "Irish immigrant born 1880"),
        (1895, 1945, "New York, USA", "Sergeant",
         ["wwi_draft", "military_fan_out"], ["immigration"], "NY soldier born 1895"),
        (1820, 1890, None, "Mariner",
         ["civil_war_pension", "naval_fan_out"], [], "Mariner born 1820"),
        (1900, 1970, "Germany", "Private",
         ["wwi_draft", "wwii_draft", "immigration", "military_fan_out"], [], "German-born soldier 1900"),
    ]
    for date_from, date_to, birthplace, occupation, must_have, must_not, label in cases:
        elig = m._derive_eligibility(date_from, date_to, birthplace, occupation)
        for tag in must_have:
            ok = check(f"[{label}] eligibility includes '{tag}'", tag in elig)
            all_passed = all_passed and ok
        for tag in must_not:
            ok = check(f"[{label}] eligibility excludes '{tag}'", tag not in elig)
            all_passed = all_passed and ok

    # Census year filtering
    years = m._relevant_census_years(1875, 1945)
    ok = check("census years: 1880 included for birth 1875", 1880 in years)
    all_passed = all_passed and ok
    ok = check("census years: 1950 excluded for death 1945", 1950 not in years)
    all_passed = all_passed and ok
    ok = check("census years: 1890 included (with fire warning)", 1890 in years)
    all_passed = all_passed and ok

    # Foreign-born detection
    for bp, expected, label in [
        ("County Cork, Ireland", True,  "Ireland → foreign"),
        ("New York, USA",        False, "New York → domestic"),
        ("Bavaria, Germany",     True,  "Germany → foreign"),
        ("Texas",                False, "Texas → domestic"),
    ]:
        ok = check(f"_is_foreign_born: {label}", m._is_foreign_born(bp) is expected)
        all_passed = all_passed and ok

except Exception as exc:
    print(f"  [{FAIL}] Could not import server module for unit tests: {exc}")
    all_passed = False

# -- Test 5: API tools fail gracefully without key -------------------------
print("\n-- Test 5: API tools fail gracefully (no NARA_API_KEY) --")
responses = run_messages([
    {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
    {"jsonrpc": "2.0", "id": 2, "method": "tools/call",
     "params": {"name": "nara_search_person",
                "arguments": {"forename": "John", "surname": "Smith", "date_from": 1880}}},
    {"jsonrpc": "2.0", "id": 3, "method": "tools/call",
     "params": {"name": "nara_search_military",
                "arguments": {"query": "John Smith", "war": "wwi"}}},
], env_extra={"NARA_API_KEY": ""})   # explicitly blank

for msg_id, tool in [(2, "nara_search_person"), (3, "nara_search_military")]:
    r = find_response(responses, msg_id)
    text = find_tool_result_text(r)
    # Should return a valid JSON response (not crash), with either empty records or error key
    try:
        result = json.loads(text)
        ok = check(f"[{tool}] returns valid JSON without key", True)
        # Should have records (empty) or error — not an unhandled exception
        has_records = "records" in result
        has_error   = "error" in result
        ok = check(f"[{tool}] returns 'records' or 'error' key (not crash)",
                   has_records or has_error)
        all_passed = all_passed and ok
    except Exception as exc:
        ok = check(f"[{tool}] returns valid JSON without key", False, str(exc))
        all_passed = False

# -- Test 6: Unknown method returns proper JSON-RPC error ------------------
print("\n-- Test 6: Unknown method handling --")
responses = run_messages([
    {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
    {"jsonrpc": "2.0", "id": 2, "method": "nonexistent/method", "params": {}},
])
r = find_response(responses, 2)
ok = check("unknown method returns JSON-RPC error",
           r is not None and "error" in r and r["error"].get("code") == -32601)
all_passed = all_passed and ok

# -- Test 7: Live API calls (requires NARA_API_KEY) -------------------------
import os, sqlite3

API_KEY_FILE = Path(__file__).parent / "NARAAPIME"
api_key = os.environ.get("NARA_API_KEY", "")
if not api_key and API_KEY_FILE.exists():
    api_key = API_KEY_FILE.read_text().strip()

if not api_key:
    print("\n-- Test 7: Live API calls -- SKIPPED (no NARA_API_KEY)")
else:
    print("\n-- Test 7: Live API calls (real NARA API) --")

    # Wipe cache entries for our test queries so we always get a fresh API hit
    db_path = Path(__file__).parent / "nara_cache.db"
    if db_path.exists():
        con = sqlite3.connect(db_path)
        for tool, hash_prefix in [
            ("nara_search_person",      None),
            ("nara_search_military",    None),
            ("nara_search_immigration", None),
            ("nara_search_records",     None),
        ]:
            con.execute("DELETE FROM searches WHERE tool=?", (tool,))
        con.commit()
        con.close()

    live_messages = [
        {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
        # Person search — Irish immigrant soldier
        {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {
            "name": "nara_search_person",
            "arguments": {
                "forename": "Patrick", "surname": "Murphy",
                "date_from": 1850, "date_to": 1920,
                "birthplace": "County Mayo, Ireland",
                "occupation": "soldier",
                "gedcom_id": "@ITEST1@",
            },
        }},
        # Military search — Civil War
        {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {
            "name": "nara_search_military",
            "arguments": {
                "query": "Irish Brigade New York",
                "war": "civil_war",
                "date_from": 1861, "date_to": 1865,
            },
        }},
        # Immigration search — German arrival
        {"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {
            "name": "nara_search_immigration",
            "arguments": {
                "surname": "Schmidt", "forename": "Friedrich",
                "arrival_year_from": 1880, "arrival_year_to": 1910,
                "origin_country": "Germany",
            },
        }},
        # Broad records search — Freedmen's Bureau
        {"jsonrpc": "2.0", "id": 5, "method": "tools/call", "params": {
            "name": "nara_search_records",
            "arguments": {
                "query": "Freedmen Bureau labour contracts",
                "collection": "105",
                "date_from": 1865, "date_to": 1872,
            },
        }},
        # Presidential search — Kennedy
        {"jsonrpc": "2.0", "id": 6, "method": "tools/call", "params": {
            "name": "nara_search_presidential",
            "arguments": {
                "query": "Cuban missile crisis",
                "president": "kennedy",
                "date_from": 1961, "date_to": 1963,
            },
        }},
    ]

    live_responses = run_messages(live_messages, env_extra={"NARA_API_KEY": api_key})

    live_checks = [
        (2, "nara_search_person  [Patrick Murphy, Ireland, soldier]"),
        (3, "nara_search_military [Irish Brigade civil_war]"),
        (4, "nara_search_immigration [Friedrich Schmidt, Germany]"),
        (5, "nara_search_records  [Freedmen Bureau RG 105]"),
        (6, "nara_search_presidential [Kennedy, Cuban missile crisis]"),
    ]

    for msg_id, label in live_checks:
        r = find_response(live_responses, msg_id)
        text = find_tool_result_text(r)
        try:
            result = json.loads(text)
        except Exception:
            result = {}

        from_cache   = result.get("from_cache")
        result_count = result.get("result_count", -1)
        records      = result.get("records", [])

        ok = check(f"[{label}] hit API (from_cache=False)", from_cache is False,
                   f"from_cache={from_cache}")
        all_passed = all_passed and ok

        ok = check(f"[{label}] result_count > 0 (got {result_count})", result_count > 0)
        all_passed = all_passed and ok

        if records:
            first = records[0]
            print(f"         title : {first.get('title','')[:80]}")
            print(f"         naid  : {first.get('naid','')}  |  url: {first.get('catalog_url','')}")

    # Confirm cache was populated — re-running same queries should now be cache hits
    print("\n  -- Cache round-trip (same queries, should be cache hits) --")
    cached_responses = run_messages(live_messages, env_extra={"NARA_API_KEY": api_key})
    for msg_id, label in live_checks:
        r = find_response(cached_responses, msg_id)
        text = find_tool_result_text(r)
        try:
            result = json.loads(text)
        except Exception:
            result = {}
        ok = check(f"[{label}] second run from_cache=True", result.get("from_cache") is True)
        all_passed = all_passed and ok

# -- Summary ----------------------------------------------------------------
print("\n" + "-" * 50)
if all_passed:
    print(f"  {PASS} All tests passed.")
else:
    print(f"  {FAIL} Some tests failed — see above.")
print("-" * 50)
sys.exit(0 if all_passed else 1)
