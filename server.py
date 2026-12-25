#!/usr/bin/env python3
"""
NARA MCP Server — National Archives and Records Administration Catalog API v2
Pure stdlib, no external dependencies. Python 3.10+

Auth:   NARA_API_KEY environment variable  (contact Catalog_API@nara.gov)
Cache:  nara_cache.db  (SQLite, auto-created alongside this file)
Rate:   <=1 req/sec enforced; cache hits skip the API entirely
"""

import json
import logging
import hashlib
import sqlite3
import time
import urllib.request
import urllib.parse
import urllib.error
import os
import sys
from logging.handlers import RotatingFileHandler
from pathlib import Path

# ── Configuration ─────────────────────────────────────────────────────────────

SERVER_DIR  = Path(__file__).parent
DB_PATH     = SERVER_DIR / "nara_cache.db"
LOG_PATH    = SERVER_DIR / "nara_mcp.log"

NARA_API_BASE = "https://catalog.archives.gov/api/v2"
NARA_API_KEY  = os.environ.get("NARA_API_KEY", "")

# Part of every cache key. Raise it when the way we query NARA changes, so that
# results saved by the older code are not served again.
CACHE_VERSION = 2

RATE_LIMIT_INTERVAL = 1.0   # seconds between live API calls
MAX_RESULTS         = 20

# ── Logging ───────────────────────────────────────────────────────────────────

_handler = RotatingFileHandler(LOG_PATH, maxBytes=1_000_000, backupCount=3)
logging.basicConfig(
    handlers=[_handler],
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(message)s",
)
log = logging.getLogger("nara_mcp")

# ── Rate limiter ──────────────────────────────────────────────────────────────

_last_request_time: float = 0.0

def _rate_limit() -> None:
    global _last_request_time
    elapsed = time.monotonic() - _last_request_time
    if elapsed < RATE_LIMIT_INTERVAL:
        time.sleep(RATE_LIMIT_INTERVAL - elapsed)
    _last_request_time = time.monotonic()

# ── Cache ─────────────────────────────────────────────────────────────────────

def _init_db() -> sqlite3.Connection:
    con = sqlite3.connect(DB_PATH)
    con.executescript("""
        CREATE TABLE IF NOT EXISTS searches (
            id           INTEGER PRIMARY KEY AUTOINCREMENT,
            tool         TEXT    NOT NULL,
            params_hash  TEXT    NOT NULL,
            gedcom_id    TEXT,
            result_count INTEGER DEFAULT 0,
            searched_at  TEXT    DEFAULT (datetime('now'))
        );
        CREATE TABLE IF NOT EXISTS records (
            id           INTEGER PRIMARY KEY AUTOINCREMENT,
            naid         TEXT    UNIQUE NOT NULL,
            reference    TEXT,
            title        TEXT,
            description  TEXT,
            level        TEXT,
            record_group TEXT,
            date_start   TEXT,
            date_end     TEXT,
            held_by      TEXT,
            online       INTEGER DEFAULT 0,
            catalog_url  TEXT,
            last_seen    TEXT    DEFAULT (datetime('now'))
        );
        CREATE TABLE IF NOT EXISTS search_records (
            search_id  INTEGER REFERENCES searches(id),
            record_id  INTEGER REFERENCES records(id),
            PRIMARY KEY (search_id, record_id)
        );
    """)
    con.commit()
    return con

_db: sqlite3.Connection | None = None

def _get_db() -> sqlite3.Connection:
    global _db
    if _db is None:
        _db = _init_db()
    return _db

def _cache_key(params: dict) -> str:
    normalised = json.dumps(
        {**params, "_cache_version": CACHE_VERSION}, sort_keys=True, ensure_ascii=False
    )
    return hashlib.sha256(normalised.encode()).hexdigest()

def _cache_lookup(tool: str, params_hash: str) -> tuple[int, list[dict]] | None:
    db = _get_db()
    row = db.execute(
        "SELECT id FROM searches WHERE tool=? AND params_hash=?",
        (tool, params_hash),
    ).fetchone()
    if not row:
        return None
    search_id = row[0]
    rows = db.execute("""
        SELECT r.naid, r.reference, r.title, r.description,
               r.level, r.record_group, r.date_start, r.date_end,
               r.held_by, r.online, r.catalog_url
        FROM records r
        JOIN search_records sr ON sr.record_id = r.id
        WHERE sr.search_id = ?
    """, (search_id,)).fetchall()
    return search_id, [
        {
            "naid": r[0], "reference": r[1], "title": r[2],
            "description": r[3], "level": r[4], "record_group": r[5],
            "date_start": r[6], "date_end": r[7], "held_by": r[8],
            "online": bool(r[9]), "catalog_url": r[10],
        }
        for r in rows
    ]

def _cache_store(
    tool: str,
    params_hash: str,
    gedcom_id: str | None,
    records: list[dict],
) -> int:
    db = _get_db()
    cur = db.execute(
        "INSERT INTO searches (tool, params_hash, gedcom_id, result_count) VALUES (?,?,?,?)",
        (tool, params_hash, gedcom_id, len(records)),
    )
    search_id = cur.lastrowid
    for r in records:
        db.execute("""
            INSERT INTO records
                (naid, reference, title, description, level, record_group,
                 date_start, date_end, held_by, online, catalog_url, last_seen)
            VALUES (?,?,?,?,?,?,?,?,?,?,?, datetime('now'))
            ON CONFLICT(naid) DO UPDATE SET
                title        = excluded.title,
                description  = excluded.description,
                record_group = excluded.record_group,
                date_start   = excluded.date_start,
                date_end     = excluded.date_end,
                last_seen    = excluded.last_seen
        """, (
            r.get("naid", ""), r.get("reference", ""), r.get("title", ""),
            r.get("description", ""), r.get("level", ""), r.get("record_group", ""),
            r.get("date_start", ""), r.get("date_end", ""), r.get("held_by", ""),
            1 if r.get("online") else 0, r.get("catalog_url", ""),
        ))
        rec_row = db.execute(
            "SELECT id FROM records WHERE naid=?", (r.get("naid", ""),)
        ).fetchone()
        if rec_row:
            db.execute(
                "INSERT OR IGNORE INTO search_records (search_id, record_id) VALUES (?,?)",
                (search_id, rec_row[0]),
            )
    db.commit()
    return search_id  # type: ignore[return-value]

# ── NARA API ──────────────────────────────────────────────────────────────────

def _api_call(endpoint: str, params: dict, *, _attempt: int = 1) -> dict:
    if not NARA_API_KEY:
        raise ValueError(
            "NARA_API_KEY environment variable not set. "
            "Contact Catalog_API@nara.gov for an API key."
        )
    _rate_limit()
    url = f"{NARA_API_BASE}/{endpoint}?{urllib.parse.urlencode(params)}"
    req = urllib.request.Request(
        url,
        headers={
            "x-api-key":    NARA_API_KEY,
            "Content-Type": "application/json",
            "User-Agent":   "NARA-MCP-Server/1.0",
        },
    )
    log.info("API call (attempt %d): %s", _attempt, url)
    max_attempts = 3
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            return json.loads(resp.read().decode())
    except urllib.error.HTTPError as e:
        body = e.read().decode(errors="replace")
        # Retry on 502/503/504 gateway errors — NARA backend can be slow
        if e.code in (502, 503, 504) and _attempt < max_attempts:
            wait = 2 ** _attempt   # 2s, 4s
            log.warning("HTTP %s on attempt %d — retrying in %ds", e.code, _attempt, wait)
            time.sleep(wait)
            return _api_call(endpoint, params, _attempt=_attempt + 1)
        log.error("HTTP %s: %s", e.code, body)
        raise RuntimeError(f"NARA API error {e.code}: {body[:200]}")
    except (urllib.error.URLError, TimeoutError, OSError) as e:
        if _attempt < max_attempts:
            wait = 2 ** _attempt
            log.warning("Network error on attempt %d (%s) — retrying in %ds", _attempt, e, wait)
            time.sleep(wait)
            return _api_call(endpoint, params, _attempt=_attempt + 1)
        log.error("Network error (all attempts exhausted): %s", e)
        raise RuntimeError(f"Network error after {max_attempts} attempts: {e}")

def _record_dates(rec: dict) -> tuple[str, str]:
    """Return (start, end) years, or blanks when the record itself carries no dates."""
    def year(value: object) -> str:
        if not isinstance(value, dict):
            return ""
        return str(value.get("year") or str(value.get("logicalDate") or "")[:4])

    for prefix in ("inclusive", "coverage"):
        start = year(rec.get(f"{prefix}StartDate"))
        end   = year(rec.get(f"{prefix}EndDate"))
        if start or end:
            return start, end
    years = sorted(filter(None, map(year, rec.get("productionDates") or [])))
    return (years[0], years[-1]) if years else ("", "")


def _search_records(
    query:         str,
    record_groups: list[str] | None = None,
    date_from:     int | None = None,
    date_to:       int | None = None,
    level:         str | None = None,
    limit:         int = MAX_RESULTS,
) -> list[dict]:
    """
    Run a catalog search. Raises if any request fails.

    Parameter names follow https://catalog.archives.gov/api/v2/swagger.json.
    NARA silently ignores names it does not know, so a misspelt filter returns
    unfiltered results rather than an error.
    """
    api_params: dict = {"q": query, "limit": limit}
    if date_from:
        api_params["startDate"] = str(date_from)
    if date_to:
        api_params["endDate"] = str(date_to)
    if level:
        api_params["levelOfDescription"] = level

    if not record_groups:
        return _parse_records(_api_call("records/search", api_params))

    # recordGroupNumber is documented as a single value: one request per group.
    api_params["limit"] = -(-limit // len(record_groups))
    found: dict[str, dict] = {}
    for group in record_groups:
        raw = _api_call("records/search", {**api_params, "recordGroupNumber": group})
        for record in _parse_records(raw):
            found.setdefault(record["naid"], record)
    return list(found.values())


def _mark_failed(response: dict, exc: Exception) -> dict:
    """Turn a response into an explicit failure, keeping any manual-search links."""
    return {
        "search_failed": True,
        "error": str(exc),
        "warning": (
            "The NARA search did not complete, so this is NOT evidence that no "
            "records exist. Nothing was cached; run the search again."
        ),
        **response,
        "result_count": None,
    }


def _parse_records(raw: dict) -> list[dict]:
    """Normalise a NARA API v2 search response into a flat list of record dicts."""
    results = []
    try:
        hits = raw["body"]["hits"]["hits"]
    except (KeyError, TypeError):
        # Not a search response. Never let this pass as "no records found".
        raise RuntimeError(f"Unexpected NARA API response: {str(raw)[:200]}") from None
    for hit in hits:
        src  = hit.get("_source", {})
        naid = str(hit.get("_id", ""))

        # v2 API: primary data lives under _source.record
        rec = src.get("record", {})

        title = rec.get("title", "")

        # Scope / description
        scope = rec.get("scopeAndContentNote", "")
        if not scope:
            notes = rec.get("generalNotes", {})
            scope = notes.get("content", "") if isinstance(notes, dict) else str(notes or "")
        if isinstance(scope, list):
            scope = " ".join(str(s) for s in scope)
        description = scope[:500]

        date_start, date_end = _record_dates(rec)

        reference    = rec.get("localIdentifier", "")
        level        = rec.get("levelOfDescription", "")

        # Record group number: on the record itself, or on its record group ancestor
        record_group = str(rec.get("recordGroupNumber") or next(
            (a["recordGroupNumber"] for a in rec.get("ancestors") or []
             if a.get("recordGroupNumber")), ""
        ))

        # Holding location
        held_by = ""
        occurrences = rec.get("physicalOccurrences", [])
        if occurrences and isinstance(occurrences, list):
            ref_units = occurrences[0].get("referenceUnits", [])
            if ref_units:
                held_by = ref_units[0].get("name", "")

        # Online if digitalObjects present
        online = bool(rec.get("digitalObjects"))

        results.append({
            "naid":         naid,
            "reference":    reference,
            "title":        title,
            "description":  description,
            "level":        level,
            "record_group": record_group,
            "date_start":   date_start,
            "date_end":     date_end,
            "held_by":      held_by,
            "online":       online,
            "catalog_url":  f"https://catalog.archives.gov/id/{naid}",
        })
    return results

# ── GEDCOM helpers ────────────────────────────────────────────────────────────

# 1890 included but flagged with a fire warning — fragments survive for some counties.
# 1960+ are under the 72-year privacy rule and not yet public.
US_CENSUS_YEARS = [
    1790, 1800, 1810, 1820, 1830, 1840,
    1850, 1860, 1870, 1880, 1890,
    1900, 1910, 1920, 1930, 1940, 1950,
]

_US_STATES = {
    "alabama", "alaska", "arizona", "arkansas", "california", "colorado",
    "connecticut", "delaware", "florida", "georgia", "hawaii", "idaho",
    "illinois", "indiana", "iowa", "kansas", "kentucky", "louisiana",
    "maine", "maryland", "massachusetts", "michigan", "minnesota",
    "mississippi", "missouri", "montana", "nebraska", "nevada",
    "new hampshire", "new jersey", "new mexico", "new york",
    "north carolina", "north dakota", "ohio", "oklahoma", "oregon",
    "pennsylvania", "rhode island", "south carolina", "south dakota",
    "tennessee", "texas", "utah", "vermont", "virginia", "washington",
    "west virginia", "wisconsin", "wyoming",
}

def _is_foreign_born(birthplace: str) -> bool:
    if not birthplace:
        return False
    bp = birthplace.lower()
    if any(ind in bp for ind in ("united states", "u.s.", "usa", "america")):
        return False
    if any(state in bp for state in _US_STATES):
        return False
    return True   # anything else treated as foreign for link-generation purposes

def _relevant_census_years(
    birth_year: int | None,
    death_year: int | None,
) -> list[int]:
    return [
        y for y in US_CENSUS_YEARS
        if (birth_year is None or y >= birth_year - 2)
        and (death_year is None or y <= death_year + 1)
    ]

def _derive_eligibility(
    date_from:  int | None,
    date_to:    int | None,
    birthplace: str | None,
    occupation: str | None,
) -> list[str]:
    eligible: list[str] = []

    if date_from:
        if date_from <= 1865:
            eligible.append("civil_war_pension")       # RG 15
        if 1872 <= date_from <= 1900:
            eligible.append("wwi_draft")               # RG 163
        if 1877 <= date_from <= 1926:
            eligible.append("wwii_draft")              # RG 147
        if date_from <= 1900:
            eligible.append("freedmens_bureau_era")    # RG 105 context

    if date_from and date_to:
        if date_from <= 1957:
            eligible.append("passenger_lists")
        if date_from >= 1906:
            eligible.append("naturalisation_post1906")
        else:
            eligible.append("naturalisation_pre1906")

    if birthplace and _is_foreign_born(birthplace):
        eligible.append("immigration")
        eligible.append("naturalisation")

    if occupation:
        occ = occupation.lower()
        _military = {
            "soldier", "private", "sergeant", "corporal", "captain",
            "colonel", "major", "lieutenant", "general", "infantry",
            "artillery", "cavalry", "ranger", "marine",
        }
        _naval = {
            "mariner", "sailor", "seaman", "boatswain", "navigator",
            "admiral", "commodore", "navy", "naval",
        }
        if any(t in occ for t in _military):
            eligible.append("military_fan_out")
        if any(t in occ for t in _naval):
            eligible.append("naval_fan_out")

    return eligible

# ── Supplementary link builders ───────────────────────────────────────────────

def _q(s: str) -> str:
    """URL-encode a search string."""
    return urllib.parse.quote(s)

def _build_census_links(
    forename: str,
    surname:  str,
    birth_year: int | None,
    death_year: int | None,
) -> dict:
    years    = _relevant_census_years(birth_year, death_year)
    name_q   = _q(f"{forename} {surname}")
    fn_q     = _q(forename)
    sn_q     = _q(surname)
    by_from  = str(birth_year) if birth_year else ""
    by_to    = str(birth_year + 5) if birth_year else ""

    links: dict = {}
    for year in years:
        entry: dict = {
            "ancestry":     f"https://www.ancestry.com/search/categories/usfedcen/?name={name_q}&birth={by_from}",
            "familysearch": f"https://www.familysearch.org/search/record/results?q.givenName={fn_q}&q.surname={sn_q}&q.birthLikeDate.from={by_from}&q.birthLikeDate.to={by_to}",
        }
        if year == 1890:
            entry["warning"] = (
                "1890 census substantially destroyed by fire in 1921 — "
                "fragments survive for some counties only."
            )
        links[str(year)] = entry

    links["note"] = (
        "1890 census mostly destroyed by fire. "
        "1960+ census records are under the 72-year privacy rule and not yet public. "
        "Most recent publicly available census: 1950."
    )
    return links

def _build_military_links(
    forename:   str,
    surname:    str,
    birth_year: int | None,
    eligibility: list[str],
) -> dict:
    name_q = _q(f"{forename} {surname}")
    fn_q   = _q(forename)
    sn_q   = _q(surname)
    links: dict = {}

    if "wwi_draft" in eligibility:
        links["wwi_draft_registration"] = {
            "familysearch": f"https://www.familysearch.org/search/record/results?q.givenName={fn_q}&q.surname={sn_q}&collectionId=1968530",
            "ancestry":     f"https://www.ancestry.com/search/collections/6482/?name={name_q}",
            "fold3":        f"https://www.fold3.com/search#query={name_q}&record_type=Draft+Registrations",
            "note": (
                "WWI Draft (RG 163): 24 million men registered 1917-1918. "
                "Includes occupation, employer, physical description, nearest relative."
            ),
        }

    if "wwii_draft" in eligibility:
        links["wwii_draft_registration"] = {
            "familysearch": f"https://www.familysearch.org/search/record/results?q.givenName={fn_q}&q.surname={sn_q}&collectionId=2190985",
            "ancestry":     f"https://www.ancestry.com/search/collections/2238/?name={name_q}",
            "note": (
                "WWII Draft (RG 147): 64 million men registered. "
                "Old Man's Draft (April 1942) covers men born 1877-1897 separately."
            ),
        }

    if "civil_war_pension" in eligibility:
        links["civil_war_pension"] = {
            "fold3":        f"https://www.fold3.com/search#query={name_q}&record_type=Civil+War+Pension",
            "ancestry":     f"https://www.ancestry.com/search/collections/1491/?name={name_q}",
            "familysearch": f"https://www.familysearch.org/search/record/results?q.givenName={fn_q}&q.surname={sn_q}&collectionId=1840215",
            "note": (
                "RG 15 pension files often contain personal narratives, affidavits, "
                "family data — frequently more detailed than service records."
            ),
        }

    links["general_military"] = {
        "fold3":           f"https://www.fold3.com/search#query={name_q}",
        "ancestry_military": f"https://www.ancestry.com/search/categories/military/?name={name_q}",
        "nprc_request":    "https://www.archives.gov/veterans/military-service-records",
        "note": (
            "NPRC St Louis fire (1973): ~80% of Army records 1912-1960 and ~75% of "
            "Air Force records 1947-1964 were destroyed. "
            "Absence of a service record does not mean the person did not serve. "
            "Check draft registrations (RG 163/147) and unit records (RG 120/407) as alternatives."
        ),
    }
    return links

def _build_immigration_links(
    forename:   str,
    surname:    str,
    birth_year: int | None,
    birthplace: str | None,
) -> dict:
    name_q = _q(f"{forename} {surname}".strip())
    fn_q   = _q(forename)
    sn_q   = _q(surname)
    bp_q   = _q(birthplace or "")

    return {
        "ellis_island": {
            "url":  "https://www.statueofliberty.org/ellis-island/ellis-island-history/ellis-island-search/",
            "note": "Ellis Island peak arrivals 1892-1954.",
        },
        "ancestry_immigration": f"https://www.ancestry.com/search/categories/immigration/?name={name_q}",
        "familysearch_immigration": (
            f"https://www.familysearch.org/search/record/results"
            f"?q.givenName={fn_q}&q.surname={sn_q}&q.birthLikePlace={bp_q}"
        ),
        "castle_garden": {
            "url":  "https://www.castlegarden.org/",
            "note": "Pre-Ellis Island arrivals 1820-1892 (Battery Park, NYC).",
        },
        "naturalisation": {
            "familysearch": (
                f"https://www.familysearch.org/search/record/results"
                f"?q.givenName={fn_q}&q.surname={sn_q}&q.collectionId=1840847"
            ),
            "note": (
                "Pre-1906 declarations filed at any court — search RG 21 (district courts). "
                "Post-1906 standardised through INS — RG 85."
            ),
        },
        "note": (
            "Passenger lists (RG 36) cover arrivals 1820-1957. "
            "Post-1893 manifests include age, marital status, last residence, destination, and contact in home country."
        ),
    }

def _build_vital_links(
    forename:   str,
    surname:    str,
    birth_year: int | None,
) -> dict:
    name_q = _q(f"{forename} {surname}")
    fn_q   = _q(forename)
    sn_q   = _q(surname)

    result: dict = {
        "note": (
            "US vital records (births, marriages, deaths) are held by individual states — "
            "there is no federal equivalent of the UK GRO. "
            "Dates of state-level registration vary widely."
        ),
        "familysearch_vital": (
            f"https://www.familysearch.org/search/record/results"
            f"?q.givenName={fn_q}&q.surname={sn_q}"
        ),
        "ancestry_vital":    f"https://www.ancestry.com/search/categories/vital/?name={name_q}",
        "state_records_guide": "https://www.cdc.gov/nchs/w2w/index.htm",
    }

    if birth_year and birth_year >= 1880:
        result["social_security_death_index"] = {
            "familysearch": (
                f"https://www.familysearch.org/search/record/results"
                f"?q.givenName={fn_q}&q.surname={sn_q}&collectionId=1202535"
            ),
            "note": (
                "SSDI covers deaths reported to SSA from 1936. "
                "Most useful post-1962 when employer reporting became comprehensive."
            ),
        }

    return result

def _build_newspaper_links(forename: str, surname: str) -> dict:
    name_q = _q(f"{forename} {surname}")
    fn_q   = _q(forename)
    sn_q   = _q(surname)

    return {
        "chronicling_america": {
            "url":  f"https://chroniclingamerica.loc.gov/search/pages/results/?andtext={name_q}",
            "note": "Library of Congress — historic US newspapers 1770-1963. Free.",
        },
        "genealogy_bank": (
            f"https://www.genealogybank.com/find/obituaries"
            f"?fname={fn_q}&lname={sn_q}"
        ),
        "ancestry_newspapers": f"https://www.ancestry.com/search/categories/newspapers/?name={name_q}",
    }

# ── Series suggestion lookup table ────────────────────────────────────────────

SERIES_SUGGESTIONS: dict[str, dict] = {

    "military_army_civil_war_union": {
        "nara": [
            {
                "record_group": "RG 94",
                "title":        "Records of the Adjutant General's Office",
                "contents":     "Compiled military service records, muster rolls, regimental books 1775-1912",
                "url":          "https://catalog.archives.gov/search?q=*:*&f.recordGroupNumber=94",
            },
            {
                "record_group": "RG 15",
                "title":        "Records of the Veterans Administration",
                "contents":     "Pension application files — widow and survivor pensions. Often contain personal narratives.",
                "url":          "https://catalog.archives.gov/search?q=*:*&f.recordGroupNumber=15",
            },
        ],
        "tna_complementary": [
            {
                "series":            "FO 5",
                "title":             "Foreign Office: General Correspondence — United States",
                "relevance":         "British subjects who served in the Civil War; consular records of deaths, estates, and pension requests",
                "tna_discovery_url": "https://discovery.nationalarchives.gov.uk/results/r?_q=*&_ser=FO+5",
            },
            {
                "series":            "WO 97",
                "title":             "Royal Hospital Chelsea: Soldiers' Documents",
                "relevance":         "British-born soldiers who later served in US forces — discharge papers cross-reference",
                "tna_discovery_url": "https://discovery.nationalarchives.gov.uk/results/r?_q=*&_ser=WO+97",
            },
        ],
        "old_bailey_complementary": [
            {
                "relevance":              "British soldiers who deserted and fled to the US pre-war; deserters tried on return to UK",
                "suggested_search_terms": ["desertion", "regiment", "enlisting"],
                "old_bailey_search_url":  "https://www.oldbaileyonline.org/search/#term=desertion+regiment&fromYear=1830&toYear=1870",
                "note": (
                    "Proceedings record regiment, rank, and regimental number for soldier defendants — "
                    "cross-references directly to WO 97 at TNA."
                ),
            },
        ],
    },

    "military_revolutionary_war": {
        "nara": [
            {
                "record_group": "RG 93",
                "title":        "War Department Collection of Revolutionary War Records",
                "contents":     "Compiled service records, muster rolls, pay vouchers 1775-1783",
                "url":          "https://catalog.archives.gov/search?q=*:*&f.recordGroupNumber=93",
            },
            {
                "record_group": "RG 15",
                "title":        "Veterans Administration — Revolutionary War Pensions",
                "contents":     "Pension files with personal narratives, witness statements, family data",
                "url":          "https://catalog.archives.gov/search?q=*:*&f.recordGroupNumber=15",
            },
        ],
        "tna_complementary": [
            {
                "series":            "CO 5",
                "title":             "Colonial Office: America and West Indies",
                "relevance":         "British military correspondence pre-independence; Loyalist claims post-war",
                "tna_discovery_url": "https://discovery.nationalarchives.gov.uk/results/r?_q=*&_ser=CO+5",
            },
            {
                "series":            "AO 12",
                "title":             "Audit Office: American Loyalists Claims",
                "relevance":         "Loyalist soldiers and families who fled to Britain or Canada after 1783",
                "tna_discovery_url": "https://discovery.nationalarchives.gov.uk/results/r?_q=*&_ser=AO+12",
            },
            {
                "series":            "WO 28",
                "title":             "War Office: Headquarters Records — America",
                "relevance":         "British Army in North America 1754-1783 — muster rolls, returns",
                "tna_discovery_url": "https://discovery.nationalarchives.gov.uk/results/r?_q=*&_ser=WO+28",
            },
        ],
        "old_bailey_complementary": [
            {
                "relevance":              "British soldiers returned from American campaign tried for offences 1780s-1790s",
                "suggested_search_terms": ["american", "soldier", "regiment"],
                "old_bailey_search_url":  "https://www.oldbaileyonline.org/search/#term=american+soldier&fromYear=1775&toYear=1800",
                "note": (
                    "Post-revolution demobilisation produced a spike in soldier prosecutions at Old Bailey. "
                    "Proceedings record regiment and rank — cross-references to WO 28 / WO 97."
                ),
            },
        ],
    },

    "military_naval": {
        "nara": [
            {
                "record_group": "RG 24",
                "title":        "Bureau of Naval Personnel",
                "contents":     "Logs, muster rolls, service records — US Navy",
                "url":          "https://catalog.archives.gov/search?q=*:*&f.recordGroupNumber=24",
            },
            {
                "record_group": "RG 45",
                "title":        "Naval Records Collection of the Office of Naval Records",
                "contents":     "Correspondence, logs, prize records — pre-1910",
                "url":          "https://catalog.archives.gov/search?q=*:*&f.recordGroupNumber=45",
            },
        ],
        "tna_complementary": [
            {
                "series":            "ADM 36",
                "title":             "Admiralty: Ships' Musters",
                "relevance":         "British naval muster books — cross-reference sailors named in Old Bailey prize/piracy cases",
                "tna_discovery_url": "https://discovery.nationalarchives.gov.uk/results/r?_q=*&_ser=ADM+36",
            },
            {
                "series":            "ADM 1",
                "title":             "Admiralty: Correspondence",
                "relevance":         "Anti-piracy patrols, prize disputes, Anglo-American naval incidents",
                "tna_discovery_url": "https://discovery.nationalarchives.gov.uk/results/r?_q=*&_ser=ADM+1",
            },
            {
                "series":            "HCA 1",
                "title":             "High Court of Admiralty: Criminal Proceedings",
                "relevance":         "Piracy trials — joint Anglo-American cases; names cross-reference to NARA RG 45",
                "tna_discovery_url": "https://discovery.nationalarchives.gov.uk/results/r?_q=*&_ser=HCA+1",
            },
        ],
        "old_bailey_complementary": [
            {
                "relevance":              "Sailors tried for theft, mutiny, assault, and piracy — ship and rating always recorded pre-1900",
                "suggested_search_terms": ["sailor", "seaman", "ship", "piracy", "mutiny"],
                "old_bailey_search_url":  "https://www.oldbaileyonline.org/search/#term=sailor+seaman+ship&fromYear=1674&toYear=1913",
                "note": (
                    "Rating and ship name in Old Bailey proceedings cross-references directly to "
                    "ADM 36 muster books at TNA. Anglo-American prize cases appear in both HCA 1 (TNA) and RG 45 (NARA)."
                ),
            },
        ],
    },

    "military_wwi": {
        "nara": [
            {
                "record_group": "RG 120",
                "title":        "American Expeditionary Forces (WWI)",
                "contents":     "Unit records, orders, after-action reports — US forces in France 1917-1919",
                "url":          "https://catalog.archives.gov/search?q=*:*&f.recordGroupNumber=120",
            },
            {
                "record_group": "RG 163",
                "title":        "Selective Service System — WWI Draft Registrations",
                "contents":     "12 million draft cards 1917-1918. Name, age, occupation, employer, physical description, nearest relative.",
                "url":          "https://catalog.archives.gov/search?q=*:*&f.recordGroupNumber=163",
            },
        ],
        "tna_complementary": [
            {
                "series":            "WO 372",
                "title":             "Medal Index Cards",
                "relevance":         "British-born soldiers who also served in US forces may hold dual cards",
                "tna_discovery_url": "https://discovery.nationalarchives.gov.uk/results/r?_q=*&_ser=WO+372",
            },
            {
                "series":            "WO 363",
                "title":             "Burnt Documents — WWI Service Records (~40% survival)",
                "relevance":         "Cross-reference for UK-born soldiers in the AEF",
                "tna_discovery_url": "https://discovery.nationalarchives.gov.uk/results/r?_q=*&_ser=WO+363",
            },
            {
                "series":            "WO 95",
                "title":             "War Diaries",
                "relevance":         "Unit-level British Army diaries — cross-reference against AEF unit records for joint operations",
                "tna_discovery_url": "https://discovery.nationalarchives.gov.uk/results/r?_q=*&_ser=WO+95",
            },
        ],
        "old_bailey_complementary": [
            {
                "relevance":              "Old Bailey online archive ends at 1913 — minimal overlap with WWI service",
                "suggested_search_terms": ["soldier", "regiment"],
                "old_bailey_search_url":  "https://www.oldbaileyonline.org/search/#term=soldier+regiment&fromYear=1910&toYear=1913",
                "note": (
                    "Old Bailey records end at 1913 in the online archive. "
                    "For wartime criminal cases 1914-1918 use TNA MEPO 3 (Metropolitan Police case files)."
                ),
            },
        ],
    },

    "immigration_naturalisation": {
        "nara": [
            {
                "record_group": "RG 36",
                "title":        "Bureau of Customs — Passenger Lists",
                "contents":     "Ship passenger manifests 1820-1957. Post-1893 manifests include age, marital status, last residence, destination, and US contact.",
                "url":          "https://catalog.archives.gov/search?q=*:*&f.recordGroupNumber=36",
            },
            {
                "record_group": "RG 85",
                "title":        "Immigration and Naturalization Service",
                "contents":     "Naturalisation records post-1906, alien registration (WWII), border crossing records",
                "url":          "https://catalog.archives.gov/search?q=*:*&f.recordGroupNumber=85",
            },
            {
                "record_group": "RG 21",
                "title":        "Records of District Courts of the United States",
                "contents":     "Declarations of intention and petitions for naturalisation pre-1906 (filed at any court)",
                "url":          "https://catalog.archives.gov/search?q=*:*&f.recordGroupNumber=21",
            },
        ],
        "tna_complementary": [
            {
                "series":            "BT 26",
                "title":             "Board of Trade: Passenger Lists Inward",
                "relevance":         "UK departures — last UK record before US arrival for British emigrants",
                "tna_discovery_url": "https://discovery.nationalarchives.gov.uk/results/r?_q=*&_ser=BT+26",
            },
            {
                "series":            "BT 27",
                "title":             "Board of Trade: Passenger Lists Outward",
                "relevance":         "Returning emigrants — cross-reference with NARA inbound manifests",
                "tna_discovery_url": "https://discovery.nationalarchives.gov.uk/results/r?_q=*&_ser=BT+27",
            },
            {
                "series":            "HO 45",
                "title":             "Home Office: Registered Papers",
                "relevance":         "Passport applications and alien registration for UK-born emigrants",
                "tna_discovery_url": "https://discovery.nationalarchives.gov.uk/results/r?_q=*&_ser=HO+45",
            },
        ],
        "old_bailey_complementary": [
            {
                "relevance":              "Immigrant defendants — nationality and last residence often recorded; useful for pre-departure criminal history",
                "suggested_search_terms": ["alien", "immigrant", "foreign"],
                "old_bailey_search_url":  "https://www.oldbaileyonline.org/search/#term=alien+immigrant+foreign&fromYear=1800&toYear=1913",
                "note": (
                    "Old Bailey records often note country of origin, confirming emigration date bracket. "
                    "Cross-reference with UK departure lists in TNA BT 26."
                ),
            },
        ],
    },

    "freedmens_bureau": {
        "nara": [
            {
                "record_group": "RG 105",
                "title":        "Bureau of Refugees, Freedmen, and Abandoned Lands",
                "contents":     "Labour contracts, ration records, marriage registers, hospital records, letters 1865-1872. Invaluable for post-Civil War Black genealogy. FamilySearch has fully indexed many sub-series.",
                "url":          "https://catalog.archives.gov/search?q=*:*&f.recordGroupNumber=105",
            },
        ],
        "tna_complementary": [
            {
                "series":            "CO 318",
                "title":             "Colonial Office: West Indies — Original Correspondence",
                "relevance":         "For freedmen with Caribbean origins — pre-emancipation records, plantation inventories",
                "tna_discovery_url": "https://discovery.nationalarchives.gov.uk/results/r?_q=*&_ser=CO+318",
            },
            {
                "series":            "T 71",
                "title":             "Slave Compensation Records (1833 Abolition Act)",
                "relevance":         "Names plantation owners and sometimes enslaved individuals — useful for Caribbean-origin ancestors",
                "tna_discovery_url": "https://discovery.nationalarchives.gov.uk/results/r?_q=*&_ser=T+71",
            },
        ],
        "old_bailey_complementary": [
            {
                "relevance":              "Some cases involving escaped slaves who reached Britain appear in Old Bailey proceedings",
                "suggested_search_terms": ["slave", "negro", "freedom"],
                "old_bailey_search_url":  "https://www.oldbaileyonline.org/search/#term=slave+negro+freedom&fromYear=1800&toYear=1870",
                "note": (
                    "Limited direct relevance — Old Bailey rarely had jurisdiction over US freedmen cases directly. "
                    "More useful for British Caribbean context."
                ),
            },
        ],
    },

    "native_american": {
        "nara": [
            {
                "record_group": "RG 75",
                "title":        "Bureau of Indian Affairs",
                "contents":     "Tribal rolls (Dawes, Baker, Guion Miller), allotment records, agency correspondence, school records",
                "url":          "https://catalog.archives.gov/search?q=*:*&f.recordGroupNumber=75",
            },
        ],
        "tna_complementary": [
            {
                "series":            "CO 5",
                "title":             "Colonial Office: America and West Indies",
                "relevance":         "Pre-independence British treaty records with Native nations",
                "tna_discovery_url": "https://discovery.nationalarchives.gov.uk/results/r?_q=*&_ser=CO+5",
            },
        ],
        "old_bailey_complementary": [
            {
                "relevance":              "Rare — Native Americans occasionally appear in Old Bailey proceedings as defendants or witnesses",
                "suggested_search_terms": ["indian", "native", "american"],
                "old_bailey_search_url":  "https://www.oldbaileyonline.org/search/#term=indian+native+american&fromYear=1700&toYear=1900",
                "note": "More likely context: British colonial agents involved in Native land disputes.",
            },
        ],
    },

    "presidential": {
        "nara": [
            {
                "record_group": "Presidential Libraries",
                "title":        "Presidential Library System",
                "contents":     "Papers, photos, recordings, and electronic records from Hoover through most recent administrations. Each library has its own finding aids.",
                "url":          "https://catalog.archives.gov/search?q=*:*&f.typeOfMaterials=Presidential+Records",
            },
        ],
        "tna_complementary": [
            {
                "series":            "FO 371",
                "title":             "Foreign Office: General Political Correspondence",
                "relevance":         "British diplomatic assessments of US presidents — especially useful for 20th-century administrations",
                "tna_discovery_url": "https://discovery.nationalarchives.gov.uk/results/r?_q=*&_ser=FO+371",
            },
            {
                "series":            "PREM",
                "title":             "Prime Minister's Office: Correspondence and Papers",
                "relevance":         "PM-to-President communications, summit cables, Anglo-American policy records",
                "tna_discovery_url": "https://discovery.nationalarchives.gov.uk/results/r?_q=*&_ser=PREM",
            },
        ],
        "old_bailey_complementary": [
            {
                "relevance": "Not applicable — presidential matters are outside Old Bailey jurisdiction.",
                "note":      "Skip Old Bailey for presidential research threads.",
            },
        ],
    },
}

KEYWORD_TO_CATEGORY: dict[str, str] = {
    "civil war":          "military_army_civil_war_union",
    "union army":         "military_army_civil_war_union",
    "confederate":        "military_army_civil_war_union",
    "revolutionary war":  "military_revolutionary_war",
    "revolution":         "military_revolutionary_war",
    "loyalist":           "military_revolutionary_war",
    "navy":               "military_naval",
    "naval":              "military_naval",
    "sailor":             "military_naval",
    "seaman":             "military_naval",
    "piracy":             "military_naval",
    "ship":               "military_naval",
    "world war i":        "military_wwi",
    "wwi":                "military_wwi",
    "great war":          "military_wwi",
    "aef":                "military_wwi",
    "draft":              "military_wwi",
    "immigrant":          "immigration_naturalisation",
    "immigration":        "immigration_naturalisation",
    "passenger":          "immigration_naturalisation",
    "naturalisation":     "immigration_naturalisation",
    "naturalization":     "immigration_naturalisation",
    "ellis island":       "immigration_naturalisation",
    "freedmen":           "freedmens_bureau",
    "freedman":           "freedmens_bureau",
    "slavery":            "freedmens_bureau",
    "reconstruction":     "freedmens_bureau",
    "native american":    "native_american",
    "indian affairs":     "native_american",
    "tribal":             "native_american",
    "dawes":              "native_american",
    "president":          "presidential",
    "presidential":       "presidential",
    "white house":        "presidential",
}

# ── Tool implementations ──────────────────────────────────────────────────────

def tool_nara_search_history(
    gedcom_id: str | None = None,
    keyword:   str | None = None,
) -> dict:
    db = _get_db()

    if gedcom_id:
        searches = db.execute("""
            SELECT s.id, s.tool, s.gedcom_id, s.result_count, s.searched_at
            FROM searches s
            WHERE s.gedcom_id = ?
            ORDER BY s.searched_at DESC
        """, (gedcom_id,)).fetchall()
    else:
        searches = db.execute("""
            SELECT s.id, s.tool, s.gedcom_id, s.result_count, s.searched_at
            FROM searches s
            ORDER BY s.searched_at DESC LIMIT 50
        """).fetchall()

    if not searches:
        return {"from_cache": True, "searches": [], "message": "No search history found."}

    results = []
    for s in searches:
        search_id = s[0]
        if keyword:
            recs = db.execute("""
                SELECT r.naid, r.title, r.reference, r.record_group, r.date_start, r.date_end
                FROM records r
                JOIN search_records sr ON sr.record_id = r.id
                WHERE sr.search_id = ?
                  AND (r.title LIKE ? OR r.description LIKE ?)
            """, (search_id, f"%{keyword}%", f"%{keyword}%")).fetchall()
        else:
            recs = db.execute("""
                SELECT r.naid, r.title, r.reference, r.record_group, r.date_start, r.date_end
                FROM records r
                JOIN search_records sr ON sr.record_id = r.id
                WHERE sr.search_id = ?
            """, (search_id,)).fetchall()

        results.append({
            "search_id":    s[0],
            "tool":         s[1],
            "gedcom_id":    s[2],
            "result_count": s[3],
            "searched_at":  s[4],
            "records": [
                {
                    "naid": r[0], "title": r[1], "reference": r[2],
                    "record_group": r[3], "date_start": r[4], "date_end": r[5],
                }
                for r in recs
            ],
        })

    return {"from_cache": True, "searches": results, "total": len(results)}


def tool_nara_suggest_series(context: str) -> dict:
    ctx = context.lower()
    matched: list[str] = []
    for keyword, category in KEYWORD_TO_CATEGORY.items():
        if keyword in ctx and category not in matched:
            matched.append(category)

    if not matched:
        matched = list(SERIES_SUGGESTIONS.keys())[:3]

    return {
        "from_cache":      True,
        "context":         context,
        "suggestions":     {k: SERIES_SUGGESTIONS[k] for k in matched if k in SERIES_SUGGESTIONS},
        "cross_server_note": (
            "Each suggestion includes direct TNA Discovery series links and Old Bailey search links. "
            "For military or naval queries, always search all three servers in parallel."
        ),
    }


def tool_nara_search_person(
    forename:    str,
    surname:     str,
    date_from:   int | None = None,
    date_to:     int | None = None,
    birthplace:  str | None = None,
    occupation:  str | None = None,
    record_type: str | None = None,
    gedcom_id:   str | None = None,
) -> dict:
    params = {
        "forename": forename, "surname": surname,
        "date_from": date_from, "date_to": date_to,
        "birthplace": birthplace, "occupation": occupation,
        "record_type": record_type,
    }
    params_hash = _cache_key(params)
    eligibility = _derive_eligibility(date_from, date_to, birthplace, occupation)

    cached = _cache_lookup("nara_search_person", params_hash)
    if cached:
        _, records = cached
        return _build_person_response(
            forename, surname, date_from, date_to,
            birthplace, occupation, eligibility, records, from_cache=True,
        )

    query_parts = [f'"{forename} {surname}"']
    if record_type:
        query_parts.append(record_type)
    if occupation:
        query_parts.append(occupation)

    try:
        records = _search_records(" ".join(query_parts), None, date_from, date_to)
    except Exception as exc:
        log.error("nara_search_person error: %s", exc)
        return _mark_failed(_build_person_response(
            forename, surname, date_from, date_to,
            birthplace, occupation, eligibility, [], from_cache=False,
        ), exc)

    _cache_store("nara_search_person", params_hash, gedcom_id, records)
    return _build_person_response(
        forename, surname, date_from, date_to,
        birthplace, occupation, eligibility, records, from_cache=False,
    )


def _build_person_response(
    forename:    str,
    surname:     str,
    date_from:   int | None,
    date_to:     int | None,
    birthplace:  str | None,
    occupation:  str | None,
    eligibility: list[str],
    records:     list[dict],
    from_cache:  bool,
) -> dict:
    response: dict = {
        "from_cache":           from_cache,
        "result_count":         len(records),
        "records":              records,
        "census_search_links":  _build_census_links(forename, surname, date_from, date_to),
        "supplementary_search_links": {},
    }
    supp = response["supplementary_search_links"]

    # Military / naval fan-out — triggers cross-server hint
    if "military_fan_out" in eligibility or "naval_fan_out" in eligibility:
        supp["military_links"] = _build_military_links(
            forename, surname, date_from, eligibility
        )
        supp["cross_server_hint"] = {
            "message": (
                "Military or naval occupation detected — search all three servers in parallel."
            ),
            "tna_suggested_series": {
                "WO 363": "https://discovery.nationalarchives.gov.uk/results/r?_q=*&_ser=WO+363",
                "WO 372": "https://discovery.nationalarchives.gov.uk/results/r?_q=*&_ser=WO+372",
                "ADM 36": "https://discovery.nationalarchives.gov.uk/results/r?_q=*&_ser=ADM+36",
            },
            "old_bailey_suggested": (
                "https://www.oldbaileyonline.org/search/#term="
                + _q(f"{forename} {surname} soldier seaman")
            ),
        }
    elif any(e in eligibility for e in ("wwi_draft", "wwii_draft", "civil_war_pension")):
        supp["military_links"] = _build_military_links(
            forename, surname, date_from, eligibility
        )

    if "immigration" in eligibility or "passenger_lists" in eligibility:
        supp["immigration_links"] = _build_immigration_links(
            forename, surname, date_from, birthplace
        )

    supp["vital_records"]     = _build_vital_links(forename, surname, date_from)
    supp["newspaper_archive"] = _build_newspaper_links(forename, surname)

    # NPRC fire warning — analogous to TNA WO 363 gap warning
    if "wwi_draft" in eligibility or "wwii_draft" in eligibility:
        supp["nprc_fire_warning"] = (
            "NPRC St Louis fire (1973): ~80% of Army records 1912-1960 and "
            "~75% of Air Force records 1947-1964 were destroyed. "
            "Absence of a service record does NOT mean the person did not serve. "
            "Check draft registrations (RG 163/147) and unit records (RG 120/407) as alternatives."
        )

    return response


def tool_nara_search_records(
    query:      str,
    collection: str | None = None,
    date_from:  int | None = None,
    date_to:    int | None = None,
    level:      str | None = None,
    gedcom_id:  str | None = None,
) -> dict:
    params      = {"query": query, "collection": collection,
                   "date_from": date_from, "date_to": date_to, "level": level}
    params_hash = _cache_key(params)

    cached = _cache_lookup("nara_search_records", params_hash)
    if cached:
        _, records = cached
        return {"from_cache": True, "result_count": len(records), "records": records}

    try:
        records = _search_records(
            query, [collection] if collection else None, date_from, date_to, level
        )
    except Exception as exc:
        log.error("nara_search_records error: %s", exc)
        return _mark_failed({"from_cache": False, "records": []}, exc)

    _cache_store("nara_search_records", params_hash, gedcom_id, records)
    return {"from_cache": False, "result_count": len(records), "records": records}


_WAR_RG_MAP: dict[str, list[str]] = {
    "revolutionary": ["93", "15"],
    "civil_war":     ["94", "109", "15"],
    "wwi":           ["120", "163", "92"],
    "wwii":          ["407", "147", "338"],
    "korea":         ["338", "319"],
    "vietnam":       ["472", "319"],
}

def tool_nara_search_military(
    query:     str,
    war:       str | None = None,
    date_from: int | None = None,
    date_to:   int | None = None,
    gedcom_id: str | None = None,
) -> dict:
    rg_numbers  = _WAR_RG_MAP.get(war or "", ["94", "15", "24", "45"])
    params      = {"query": query, "war": war, "date_from": date_from, "date_to": date_to}
    params_hash = _cache_key(params)

    cached = _cache_lookup("nara_search_military", params_hash)
    if cached:
        _, records = cached
        return _build_military_response(records, from_cache=True)

    try:
        records = _search_records(query, rg_numbers, date_from, date_to)
    except Exception as exc:
        log.error("nara_search_military error: %s", exc)
        return _mark_failed(_build_military_response([], from_cache=False), exc)

    _cache_store("nara_search_military", params_hash, gedcom_id, records)
    return _build_military_response(records, from_cache=False)


def _build_military_response(records: list[dict], from_cache: bool) -> dict:
    return {
        "from_cache":    from_cache,
        "result_count":  len(records),
        "records":       records,
        "nprc_fire_warning": (
            "NPRC St Louis fire (1973): ~80% of Army records 1912-1960 and "
            "~75% of Air Force records 1947-1964 destroyed. "
            "Absence of a service record does NOT mean the person did not serve."
        ),
        "cross_server_hints": {
            "search_old_bailey": True,
            "old_bailey_note": (
                "Old Bailey proceedings pre-1913 record regiment, rank, and ship for "
                "soldier and sailor defendants. "
                "These cross-reference directly to TNA WO/ADM service records."
            ),
            "old_bailey_search_url": "https://www.oldbaileyonline.org/search/#term=soldier+regiment+seaman+ship",
            "search_tna": True,
            "tna_military_series": {
                "WO 363": {
                    "title": "Burnt Documents — WWI Service Records (~40% survival)",
                    "url":   "https://discovery.nationalarchives.gov.uk/results/r?_q=*&_ser=WO+363",
                },
                "WO 372": {
                    "title": "WWI Medal Index Cards (near-complete survival — start here)",
                    "url":   "https://discovery.nationalarchives.gov.uk/results/r?_q=*&_ser=WO+372",
                },
                "WO 97": {
                    "title": "Chelsea Soldiers' Documents — British-born soldiers",
                    "url":   "https://discovery.nationalarchives.gov.uk/results/r?_q=*&_ser=WO+97",
                },
                "ADM 36": {
                    "title": "Admiralty Ships' Musters — naval cross-reference",
                    "url":   "https://discovery.nationalarchives.gov.uk/results/r?_q=*&_ser=ADM+36",
                },
            },
        },
    }


def tool_nara_search_immigration(
    surname:           str,
    forename:          str | None = None,
    arrival_year_from: int | None = None,
    arrival_year_to:   int | None = None,
    origin_country:    str | None = None,
    gedcom_id:         str | None = None,
) -> dict:
    params = {
        "surname": surname, "forename": forename,
        "arrival_year_from": arrival_year_from,
        "arrival_year_to":   arrival_year_to,
        "origin_country":    origin_country,
    }
    params_hash = _cache_key(params)

    cached = _cache_lookup("nara_search_immigration", params_hash)
    if cached:
        _, records = cached
        return {
            "from_cache":  True,
            "result_count": len(records),
            "records":     records,
            "supplementary": _build_immigration_links(
                forename or "", surname, arrival_year_from, origin_country
            ),
        }

    name_str = f'"{forename} {surname}"' if forename else f'"{surname}"'
    query_parts = [name_str]
    if origin_country:
        query_parts.append(origin_country)

    try:
        records = _search_records(
            " ".join(query_parts),
            ["36", "85", "21"],   # Customs, INS, District Courts
            arrival_year_from, arrival_year_to,
        )
    except Exception as exc:
        log.error("nara_search_immigration error: %s", exc)
        return _mark_failed({
            "from_cache": False,
            "records":    [],
            "supplementary": _build_immigration_links(
                forename or "", surname, arrival_year_from, origin_country
            ),
        }, exc)

    _cache_store("nara_search_immigration", params_hash, gedcom_id, records)
    return {
        "from_cache":   False,
        "result_count": len(records),
        "records":      records,
        "supplementary": _build_immigration_links(
            forename or "", surname, arrival_year_from, origin_country
        ),
        "tna_complement": {
            "BT 26 (UK outbound passenger lists)": "https://discovery.nationalarchives.gov.uk/results/r?_q=*&_ser=BT+26",
            "BT 27 (UK inbound passenger lists)":  "https://discovery.nationalarchives.gov.uk/results/r?_q=*&_ser=BT+27",
            "note": (
                "Cross-reference UK departure records (TNA BT 26) with NARA arrival manifests "
                "to confirm emigration date, ship name, and last UK address."
            ),
        },
    }


def tool_nara_get_record(
    identifier: str,
    gedcom_id:  str | None = None,
) -> dict:
    params      = {"identifier": identifier}
    params_hash = _cache_key(params)

    cached = _cache_lookup("nara_get_record", params_hash)
    if cached:
        _, records = cached
        if records:
            return {"from_cache": True, "record": records[0]}

    # Numeric → direct NaId lookup; anything else → exact-phrase search
    if identifier.strip().isdigit():
        api_params: dict = {"naId_is": identifier.strip(), "limit": 1}
    else:
        api_params = {"q": f'"{identifier}"', "limit": 5}

    try:
        raw     = _api_call("records/search", api_params)
        records = _parse_records(raw)
    except Exception as exc:
        log.error("nara_get_record error: %s", exc)
        return _mark_failed({"from_cache": False, "record": None}, exc)

    _cache_store("nara_get_record", params_hash, gedcom_id, records)

    if records:
        return {"from_cache": False, "record": records[0]}
    return {
        "from_cache": False,
        "record":     None,
        "message":    f"No record found for identifier: {identifier}",
    }


_PRESIDENTIAL_LIBRARIES: dict[str, str] = {
    "hoover":     "Herbert Hoover Presidential Library",
    "roosevelt":  "Franklin D. Roosevelt Presidential Library",
    "truman":     "Harry S. Truman Presidential Library",
    "eisenhower": "Dwight D. Eisenhower Presidential Library",
    "kennedy":    "John F. Kennedy Presidential Library",
    "johnson":    "Lyndon Baines Johnson Presidential Library",
    "nixon":      "Richard Nixon Presidential Library",
    "ford":       "Gerald R. Ford Presidential Library",
    "carter":     "Jimmy Carter Presidential Library",
    "reagan":     "Ronald Reagan Presidential Library",
    "bush":       "George H.W. Bush Presidential Library",
    "clinton":    "William J. Clinton Presidential Library",
    "gwbush":     "George W. Bush Presidential Library",
    "obama":      "Barack Obama Presidential Library",
}

def tool_nara_search_presidential(
    query:     str,
    president: str | None = None,
    date_from: int | None = None,
    date_to:   int | None = None,
    gedcom_id: str | None = None,
) -> dict:
    params      = {"query": query, "president": president,
                   "date_from": date_from, "date_to": date_to}
    params_hash = _cache_key(params)

    cached = _cache_lookup("nara_search_presidential", params_hash)
    if cached:
        _, records = cached
        return {"from_cache": True, "result_count": len(records), "records": records}

    query_parts = [query]
    if president:
        query_parts.append(president)

    library_name: str | None = None
    if president:
        for key, name in _PRESIDENTIAL_LIBRARIES.items():
            if key in president.lower():
                library_name = name
                break

    # NARA has no "presidential" filter, so keep only what a presidential library
    # holds. It names them e.g. "John F. Kennedy Library".
    surname = library_name.split(" Presidential")[0].split()[-1] if library_name else ""
    try:
        found = _search_records(" ".join(query_parts), None, date_from, date_to, limit=100)
    except Exception as exc:
        log.error("nara_search_presidential error: %s", exc)
        return _mark_failed({"from_cache": False, "records": []}, exc)
    records = [
        r for r in found
        if r["held_by"].endswith("Library") and surname in r["held_by"]
    ][:MAX_RESULTS]

    _cache_store("nara_search_presidential", params_hash, gedcom_id, records)

    return {
        "from_cache":   False,
        "result_count": len(records),
        "records":      records,
        "library":      library_name,
        "tna_complement": {
            "FO 371 (Foreign Office political correspondence)": "https://discovery.nationalarchives.gov.uk/results/r?_q=*&_ser=FO+371",
            "PREM (Prime Minister's correspondence)":           "https://discovery.nationalarchives.gov.uk/results/r?_q=*&_ser=PREM",
            "note": (
                "British diplomatic assessments and PM-to-President communications "
                "complement presidential library holdings for Anglo-American affairs."
            ),
        },
    }

# ── MCP tool definitions ──────────────────────────────────────────────────────

TOOLS: list[dict] = [
    {
        "name":        "nara_search_history",
        "description": (
            "Query the local NARA search cache. Always run this first — cache hits are "
            "instant and free. Filter by gedcom_id to see everything found for a specific ancestor."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "gedcom_id": {
                    "type":        "string",
                    "description": "GEDCOM person ID e.g. @I47@ — filters cache to this ancestor",
                },
                "keyword": {
                    "type":        "string",
                    "description": "Optional keyword to filter cached records by title or description",
                },
            },
        },
    },
    {
        "name":        "nara_suggest_series",
        "description": (
            "Suggest relevant NARA record groups and complementary TNA Discovery / Old Bailey "
            "resources from a plain-English research context. No API call — instant. "
            "Always includes direct clickable links to TNA series and Old Bailey searches."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "context": {
                    "type":        "string",
                    "description": "Plain-English research context e.g. 'WWI soldier born 1895 New York, immigrant from Ireland'",
                },
            },
            "required": ["context"],
        },
    },
    {
        "name":        "nara_search_person",
        "description": (
            "Primary person search. Pass GEDCOM birth/death dates, birthplace, and occupation "
            "explicitly for best results. Automatically generates census links, draft eligibility, "
            "immigration links, NPRC fire warnings, and cross-server military fan-out hints."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "forename":    {"type": "string"},
                "surname":     {"type": "string"},
                "date_from":   {"type": "integer", "description": "Birth year from GEDCOM"},
                "date_to":     {"type": "integer", "description": "Death year from GEDCOM"},
                "birthplace":  {"type": "string",  "description": "Birthplace from GEDCOM — triggers immigration links if non-US"},
                "occupation":  {"type": "string",  "description": "Occupation from GEDCOM — triggers military/naval fan-out if applicable"},
                "record_type": {"type": "string",  "description": "military | immigration | naturalisation | pension | draft"},
                "gedcom_id":   {"type": "string",  "description": "GEDCOM ID label e.g. @I47@ — tags cache entry only, no other effect"},
            },
            "required": ["forename", "surname"],
        },
    },
    {
        "name":        "nara_search_records",
        "description": (
            "Broad keyword search across all 35M+ NARA catalogue records. "
            "Use for place, event, unit, ship, or topic searches rather than specific persons."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "query":      {"type": "string"},
                "collection": {"type": "string",  "description": "Record Group number e.g. '94' for Adjutant General"},
                "date_from":  {"type": "integer"},
                "date_to":    {"type": "integer"},
                "level":      {"type": "string",  "description": "recordGroup | series | fileUnit | item"},
                "gedcom_id":  {"type": "string"},
            },
            "required": ["query"],
        },
    },
    {
        "name":        "nara_search_military",
        "description": (
            "Targeted military records search across relevant Record Groups (RG 94, 15, 120, 163, etc.). "
            "Automatically includes cross-server hints: TNA WO/ADM series links and Old Bailey "
            "soldier/sailor search URL. Always fan out to all three servers for military queries."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "query":     {"type": "string",  "description": "Person name, regiment, unit, or battle"},
                "war":       {"type": "string",  "description": "revolutionary | civil_war | wwi | wwii | korea | vietnam"},
                "date_from": {"type": "integer"},
                "date_to":   {"type": "integer"},
                "gedcom_id": {"type": "string"},
            },
            "required": ["query"],
        },
    },
    {
        "name":        "nara_search_immigration",
        "description": (
            "Targeted immigration and naturalisation search across RG 36 (passenger lists), "
            "RG 85 (INS), and RG 21 (court naturalisation records). "
            "Includes TNA BT 26/27 cross-reference links for UK departure records."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "surname":           {"type": "string"},
                "forename":          {"type": "string"},
                "arrival_year_from": {"type": "integer"},
                "arrival_year_to":   {"type": "integer"},
                "origin_country":    {"type": "string"},
                "gedcom_id":         {"type": "string"},
            },
            "required": ["surname"],
        },
    },
    {
        "name":        "nara_get_record",
        "description": (
            "Fetch the full catalogue description for a specific NARA record. "
            "Accepts a numeric NaId (e.g. '12345678') or a reference string."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "identifier": {"type": "string", "description": "Numeric NaId or reference string"},
                "gedcom_id":  {"type": "string"},
            },
            "required": ["identifier"],
        },
    },
    {
        "name":        "nara_search_presidential",
        "description": (
            "Search Presidential Library holdings within the NARA catalogue. "
            "Includes TNA FO 371 and PREM cross-reference links for Anglo-American diplomatic research."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "query":     {"type": "string"},
                "president": {"type": "string", "description": "e.g. 'truman', 'kennedy', 'reagan'"},
                "date_from": {"type": "integer"},
                "date_to":   {"type": "integer"},
                "gedcom_id": {"type": "string"},
            },
            "required": ["query"],
        },
    },
]

# ── MCP JSON-RPC loop ─────────────────────────────────────────────────────────

def _tool_result(content: str) -> dict:
    return {"content": [{"type": "text", "text": content}]}


def _dispatch(name: str, args: dict) -> dict:
    try:
        if name == "nara_search_history":
            result = tool_nara_search_history(
                gedcom_id=args.get("gedcom_id"),
                keyword=args.get("keyword"),
            )
        elif name == "nara_suggest_series":
            result = tool_nara_suggest_series(context=args["context"])
        elif name == "nara_search_person":
            result = tool_nara_search_person(
                forename=args["forename"],
                surname=args["surname"],
                date_from=args.get("date_from"),
                date_to=args.get("date_to"),
                birthplace=args.get("birthplace"),
                occupation=args.get("occupation"),
                record_type=args.get("record_type"),
                gedcom_id=args.get("gedcom_id"),
            )
        elif name == "nara_search_records":
            result = tool_nara_search_records(
                query=args["query"],
                collection=args.get("collection"),
                date_from=args.get("date_from"),
                date_to=args.get("date_to"),
                level=args.get("level"),
                gedcom_id=args.get("gedcom_id"),
            )
        elif name == "nara_search_military":
            result = tool_nara_search_military(
                query=args["query"],
                war=args.get("war"),
                date_from=args.get("date_from"),
                date_to=args.get("date_to"),
                gedcom_id=args.get("gedcom_id"),
            )
        elif name == "nara_search_immigration":
            result = tool_nara_search_immigration(
                surname=args["surname"],
                forename=args.get("forename"),
                arrival_year_from=args.get("arrival_year_from"),
                arrival_year_to=args.get("arrival_year_to"),
                origin_country=args.get("origin_country"),
                gedcom_id=args.get("gedcom_id"),
            )
        elif name == "nara_get_record":
            result = tool_nara_get_record(
                identifier=args["identifier"],
                gedcom_id=args.get("gedcom_id"),
            )
        elif name == "nara_search_presidential":
            result = tool_nara_search_presidential(
                query=args["query"],
                president=args.get("president"),
                date_from=args.get("date_from"),
                date_to=args.get("date_to"),
                gedcom_id=args.get("gedcom_id"),
            )
        else:
            return _tool_result(json.dumps({"error": f"Unknown tool: {name}"}))

        response = _tool_result(json.dumps(result, indent=2, ensure_ascii=False))
        if result.get("search_failed"):
            response["isError"] = True
        return response

    except Exception as exc:
        log.error("Tool %s error: %s", name, exc, exc_info=True)
        return {**_tool_result(json.dumps({"error": str(exc)})), "isError": True}


def _send(msg: dict) -> None:
    sys.stdout.write(json.dumps(msg) + "\n")
    sys.stdout.flush()


def main() -> None:
    log.info("NARA MCP server starting")
    for raw_line in sys.stdin:
        line = raw_line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except json.JSONDecodeError:
            continue

        msg_id = msg.get("id")
        method = msg.get("method", "")
        params = msg.get("params", {})

        if method == "initialize":
            _send({
                "jsonrpc": "2.0",
                "id":      msg_id,
                "result":  {
                    "protocolVersion": "2024-11-05",
                    "capabilities":    {"tools": {}},
                    "serverInfo":      {"name": "nara-mcp", "version": "1.0.0"},
                },
            })

        elif method == "tools/list":
            _send({
                "jsonrpc": "2.0",
                "id":      msg_id,
                "result":  {"tools": TOOLS},
            })

        elif method == "tools/call":
            tool_name = params.get("name", "")
            tool_args = params.get("arguments", {})
            result    = _dispatch(tool_name, tool_args)
            _send({"jsonrpc": "2.0", "id": msg_id, "result": result})

        elif method == "notifications/initialized":
            pass  # no response required

        else:
            if msg_id is not None:
                _send({
                    "jsonrpc": "2.0",
                    "id":      msg_id,
                    "error":   {"code": -32601, "message": f"Method not found: {method}"},
                })


if __name__ == "__main__":
    main()
