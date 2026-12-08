"""Who outreach reached on LinkedIn and where each person stands, in the bot's database (DB_PATH).

A person moves through these states:

    invited            a connection request was sent; checked again from the next day
    connected          they accepted, or were a connection already: the message is due
    messaging          the agent is sending the message (a lease; see uncertain)
    messaged           the message with the job and resume was sent
    withdrawn          still pending after OUTREACH_WITHDRAW_AFTER_DAYS: the request was taken back
    not_connected      the request is gone without an acceptance (declined or expired)
    no_connect         LinkedIn offered no Connect button; nothing was sent
    conversation       a conversation with them already exists: you answer it yourself
    company_replied    the company answered the email, so they are not messaged: reply yourself
    uncertain          the agent may or may not have sent the message; never sent again automatically

Nothing here talks to LinkedIn; outreach.linkedin and outreach.flow do.
"""
from __future__ import annotations

import json
import re
import sqlite3
import time
from contextlib import closing
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional

from common.company_store import connect

PEOPLE = "outreach_people"
COMPANIES = "outreach_linkedin"
PAUSES = "outreach_pauses"
PROFILE = re.compile(r"https://(?:[a-z]{2,3}\.)?linkedin\.com/in/([^/?#\s]+)/?", re.I)
FOLLOW_UP = ("invited", "connected")


def initialize(db: str) -> None:
    with connect(db) as con:
        con.execute(f"""CREATE TABLE IF NOT EXISTS {PEOPLE} (
            person_id TEXT PRIMARY KEY, company_id TEXT NOT NULL, company TEXT NOT NULL,
            name TEXT NOT NULL, title TEXT NOT NULL DEFAULT '', profile_url TEXT NOT NULL,
            grp TEXT NOT NULL DEFAULT '', state TEXT NOT NULL,
            job_id TEXT NOT NULL DEFAULT '', job_title TEXT NOT NULL DEFAULT '', job_url TEXT NOT NULL DEFAULT '',
            invited_at REAL NOT NULL DEFAULT 0, accepted_at REAL NOT NULL DEFAULT 0,
            messaged_at REAL NOT NULL DEFAULT 0, updated_at REAL NOT NULL,
            why TEXT NOT NULL DEFAULT '', data_json TEXT NOT NULL DEFAULT '{{}}')""")
        con.execute(f"""CREATE TABLE IF NOT EXISTS {COMPANIES} (
            company_id TEXT PRIMARY KEY, company TEXT NOT NULL, state TEXT NOT NULL,
            attempts INTEGER NOT NULL DEFAULT 0, updated_at REAL NOT NULL, why TEXT NOT NULL DEFAULT '',
            data_json TEXT NOT NULL DEFAULT '{{}}')""")
        con.execute(f"""CREATE TABLE IF NOT EXISTS {PAUSES} (
            name TEXT PRIMARY KEY, until REAL NOT NULL, why TEXT NOT NULL DEFAULT '')""")


def profile_url(value: Any) -> str:
    """The canonical https://www.linkedin.com/in/<slug>/ of a member profile link, or ''."""
    match = PROFILE.match(str(value or "").strip())
    return "https://www.linkedin.com/in/%s/" % match.group(1).lower() if match else ""


def _row(row: Any) -> Dict[str, Any]:
    item = dict(row)
    item["data"] = json.loads(item.pop("data_json") or "{}")
    item["group"] = item.pop("grp")
    return item


def people(db: str, company_id: str = "", states: Iterable[str] = ()) -> List[Dict[str, Any]]:
    initialize(db)
    wanted = tuple(states)
    with connect(db) as con:
        rows = con.execute(f"SELECT * FROM {PEOPLE} ORDER BY invited_at, updated_at").fetchall()
    return [_row(row) for row in rows
            if (not company_id or row["company_id"] == company_id) and (not wanted or row["state"] in wanted)]


def read(db: str) -> Dict[str, Any]:
    """Everyone recorded and the LinkedIn pause ({"until", "why"} or None), creating nothing: for the dashboard."""
    saved: Dict[str, Any] = {"people": [], "pause": None}
    if not Path(db).is_file():
        return saved
    with closing(sqlite3.connect(Path(db).resolve().as_uri() + "?mode=ro", uri=True, timeout=30)) as con:
        con.row_factory = sqlite3.Row
        tables = {row[0] for row in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if PEOPLE in tables:
            saved["people"] = [_row(row) for row in con.execute(f"SELECT * FROM {PEOPLE} ORDER BY invited_at, updated_at")]
        if PAUSES in tables:
            row = con.execute(f"SELECT until, why FROM {PAUSES} WHERE name='linkedin'").fetchone()
            saved["pause"] = dict(row) if row else None
    return saved


def attach(db: str, companies: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Each company's people under "linkedin", for the dashboard. Read-only: [] before the first round."""
    found: Dict[str, List[Dict[str, Any]]] = {}
    for person in read(db)["people"]:
        found.setdefault(person["company_id"], []).append(
            {key: person[key] for key in ("name", "title", "profile_url", "state", "why", "updated_at")})
    for item in companies:
        item["linkedin"] = found.get(item["company_id"], [])
    return companies


def add(db: str, company: Dict[str, Any], job: Dict[str, Any], person: Dict[str, Any], state: str,
        now: Optional[float] = None) -> bool:
    """Record a person the agent invited or found; False when they were already recorded."""
    now = time.time() if now is None else now
    url = profile_url(person.get("profile_url"))
    if not url:
        return False
    initialize(db)
    with connect(db) as con:
        changed = con.execute(
            f"""INSERT OR IGNORE INTO {PEOPLE}(person_id,company_id,company,name,title,profile_url,grp,state,
                job_id,job_title,job_url,invited_at,accepted_at,updated_at,why)
                VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (url, company["company_id"], company["name"], str(person.get("name") or "").strip()[:200],
             str(person.get("title") or "").strip()[:300], url, person.get("group") or "", state,
             str(job.get("job_id") or ""), str(job.get("title") or ""), str(job.get("url") or ""),
             now if state == "invited" else 0, now if state == "connected" else 0, now,
             str(person.get("why") or "")[:400])).rowcount
    return bool(changed)


def set_state(db: str, person_id: str, state: str, why: str = "", data: Optional[Dict[str, Any]] = None,
              now: Optional[float] = None) -> None:
    now = time.time() if now is None else now
    stamps = {"connected": "accepted_at", "messaged": "messaged_at"}
    with connect(db) as con:
        con.execute(f"UPDATE {PEOPLE} SET state=?, why=?, updated_at=?, data_json=COALESCE(?, data_json) WHERE person_id=?",
                    (state, why[:400], now, json.dumps(data) if data is not None else None, person_id))
        if state in stamps:
            con.execute(f"UPDATE {PEOPLE} SET {stamps[state]}=? WHERE person_id=? AND {stamps[state]}=0", (now, person_id))


def invites_since(db: str, since: float) -> int:
    initialize(db)
    with connect(db) as con:
        return con.execute(f"SELECT COUNT(*) FROM {PEOPLE} WHERE invited_at >= ?", (since,)).fetchone()[0]


def company(db: str, company_id: str) -> Optional[Dict[str, Any]]:
    initialize(db)
    with connect(db) as con:
        row = con.execute(f"SELECT * FROM {COMPANIES} WHERE company_id=?", (company_id,)).fetchone()
    if row is None:
        return None
    item = dict(row)
    item["data"] = json.loads(item.pop("data_json") or "{}")
    return item


def set_company(db: str, company_row: Dict[str, Any], state: str, why: str = "",
                data: Optional[Dict[str, Any]] = None, now: Optional[float] = None) -> None:
    """The company's LinkedIn step: done, no_people, not_found or failed (each failure counts an attempt)."""
    now = time.time() if now is None else now
    initialize(db)
    with connect(db) as con:
        con.execute(f"""INSERT INTO {COMPANIES}(company_id,company,state,attempts,updated_at,why,data_json)
            VALUES(?,?,?,?,?,?,?) ON CONFLICT(company_id) DO UPDATE SET state=excluded.state,
            attempts={COMPANIES}.attempts+excluded.attempts, updated_at=excluded.updated_at, why=excluded.why,
            data_json=excluded.data_json""",
                    (company_row["company_id"], company_row["name"], state, 1 if state == "failed" else 0, now,
                     why[:400], json.dumps(data or {})))


def paused(db: str, now: Optional[float] = None) -> str:
    """Why LinkedIn outreach is paused, or '' when it is not."""
    now = time.time() if now is None else now
    initialize(db)
    with connect(db) as con:
        row = con.execute(f"SELECT until, why FROM {PAUSES} WHERE name='linkedin'").fetchone()
    return row["why"] if row and row["until"] > now else ""


def pause(db: str, days: float, why: str, now: Optional[float] = None) -> None:
    now = time.time() if now is None else now
    initialize(db)
    with connect(db) as con:
        con.execute(f"INSERT INTO {PAUSES}(name,until,why) VALUES('linkedin',?,?) "
                    f"ON CONFLICT(name) DO UPDATE SET until=excluded.until, why=excluded.why",
                    (now + days * 86400, why[:400]))
