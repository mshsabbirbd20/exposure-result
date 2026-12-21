from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
from typing import Any, Optional

from fastapi import FastAPI, Header, Request
from fastapi.responses import JSONResponse, Response

from db import (
    DB_PATH,
    bump_day,
    get_meta,
    highest_day,
    init_db,
    jdump,
    jload,
    next_seq,
    read_tx,
    set_meta,
    write_tx,
    SCHEMA,
    _conn,
    _lock,
)

app = FastAPI()

PACKAGE_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,63}$")
ID_RE = re.compile(r"^[A-Za-z0-9_.:-]{1,64}$")
VERSION_RE = re.compile(r"^(0|[1-9]\d{0,8})\.(0|[1-9]\d{0,8})\.(0|[1-9]\d{0,8})$")

def err(status: int, code: str, message: str) -> JSONResponse:
    return JSONResponse(status_code=status, content={"error": {"code": code, "message": message}})

class ApiError(Exception):
    def __init__(self, status: int, code: str, message: str):
        self.status = status
        self.code = code
        self.message = message

@app.exception_handler(ApiError)
async def api_error_handler(request: Request, exc: ApiError):
    return err(exc.status, exc.code, exc.message)

@app.exception_handler(Exception)
async def generic_error_handler(request: Request, exc: Exception):
    return err(500, "internal_error", "internal error")

def parse_json_body(raw: bytes) -> Any:
    if not raw:
        raise ApiError(422, "validation_failed", "body is required")
    try:
        return json.loads(raw)
    except Exception:
        raise ApiError(422, "validation_failed", "malformed json")

def expect_object(value: Any, ctx: str = "body") -> dict[str, Any]:
    if not isinstance(value, dict):
        raise ApiError(422, "validation_failed", f"{ctx} must be an object")
    return value

def reject_unknown_keys(obj: dict[str, Any], allowed: set[str], ctx: str = "body") -> None:
    extra = set(obj.keys()) - allowed
    if extra:
        raise ApiError(422, "validation_failed", f"unknown field: {sorted(extra)[0]}")

def require_str(obj: dict[str, Any], key: str, ctx: str = "body") -> str:
    if key not in obj:
        raise ApiError(422, "validation_failed", f"{ctx}.{key} is required")
    v = obj[key]
    if not isinstance(v, str):
        raise ApiError(422, "validation_failed", f"{ctx}.{key} must be a string")
    return v

def require_int(obj: dict[str, Any], key: str, ctx: str = "body") -> int:
    if key not in obj:
        raise ApiError(422, "validation_failed", f"{ctx}.{key} is required")
    v = obj[key]
    if isinstance(v, bool) or not isinstance(v, int):
        raise ApiError(422, "validation_failed", f"{ctx}.{key} must be an integer")
    return v

def optional_int(obj: dict[str, Any], key: str, ctx: str = "body") -> Optional[int]:
    if key not in obj:
        return None
    v = obj[key]
    if isinstance(v, bool) or not isinstance(v, int):
        raise ApiError(422, "validation_failed", f"{ctx}.{key} must be an integer")
    return v

def require_bool(obj: dict[str, Any], key: str, ctx: str = "body") -> bool:
    if key not in obj:
        raise ApiError(422, "validation_failed", f"{ctx}.{key} is required")
    v = obj[key]
    if not isinstance(v, bool):
        raise ApiError(422, "validation_failed", f"{ctx}.{key} must be a boolean")
    return v

def require_list(obj: dict[str, Any], key: str, ctx: str = "body") -> list[Any]:
    if key not in obj:
        raise ApiError(422, "validation_failed", f"{ctx}.{key} is required")
    v = obj[key]
    if not isinstance(v, list):
        raise ApiError(422, "validation_failed", f"{ctx}.{key} must be a list")
    return v

def optional_list(obj: dict[str, Any], key: str, ctx: str = "body") -> Optional[list[Any]]:
    if key not in obj:
        return None
    v = obj[key]
    if not isinstance(v, list):
        raise ApiError(422, "validation_failed", f"{ctx}.{key} must be a list")
    return v

def validate_day(day: int, ctx: str = "day") -> int:
    if day < 0:
        raise ApiError(422, "validation_failed", f"{ctx} must be >= 0")
    return day

def parse_version_text(v: str, ctx: str = "version") -> tuple[int, int, int]:
    m = VERSION_RE.match(v)
    if not m:
        raise ApiError(422, "validation_failed", f"{ctx} is invalid")
    return (int(m.group(1)), int(m.group(2)), int(m.group(3)))

def version_key(v: str) -> tuple[int, int, int]:
    return parse_version_text(v)

def version_lt(a: str, b: str) -> bool:
    return version_key(a) < version_key(b)

def version_eq(a: str, b: str) -> bool:
    return version_key(a) == version_key(b)

def version_gt(a: str, b: str) -> bool:
    return version_key(a) > version_key(b)

def version_le(a: str, b: str) -> bool:
    return version_key(a) <= version_key(b)

def validate_pkg_name(name: str, ctx: str = "package") -> str:
    if not PACKAGE_RE.match(name):
        raise ApiError(422, "validation_failed", f"{ctx} is invalid")
    return name

def validate_id(value: str, ctx: str = "id") -> str:
    if not ID_RE.match(value):
        raise ApiError(422, "validation_failed", f"{ctx} is invalid")
    return value

def validate_token_str(value: str, ctx: str = "token") -> str:
    if value == "":
        raise ApiError(422, "validation_failed", f"{ctx} must not be empty")
    return value

def normalize_version(v: str) -> str:
    # Stage 1 plain versions: canonical numeric tuple string
    p = parse_version_text(v)
    return f"{p[0]}.{p[1]}.{p[2]}"

def parse_range(obj: Any, ctx: str = "range") -> dict[str, Optional[str]]:
    r = expect_object(obj, ctx)
    reject_unknown_keys(r, {"introduced", "fixed"}, ctx)
    if "introduced" not in r or "fixed" not in r:
        raise ApiError(422, "validation_failed", f"{ctx}.introduced and fixed are required")
    intro = r["introduced"]
    fixed = r["fixed"]
    if intro is not None:
        if not isinstance(intro, str):
            raise ApiError(422, "validation_failed", f"{ctx}.introduced must be string or null")
        parse_version_text(intro, f"{ctx}.introduced")
    if fixed is not None:
        if not isinstance(fixed, str):
            raise ApiError(422, "validation_failed", f"{ctx}.fixed must be string or null")
        parse_version_text(fixed, f"{ctx}.fixed")
    if intro is not None and fixed is not None:
        if not version_lt(intro, fixed):
            raise ApiError(422, "validation_failed", f"{ctx}.introduced must be older than fixed")
    return {"introduced": intro, "fixed": fixed}

def in_range(version: str, rng: dict[str, Optional[str]]) -> bool:
    intro = rng.get("introduced")
    fixed = rng.get("fixed")
    if intro is not None and version_lt(version, intro):
        return False
    if fixed is not None and not version_lt(version, fixed):
        return False
    return True

def canonical_hash(body: Any) -> str:
    s = json.dumps(body, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(s.encode("utf-8")).hexdigest()

def get_bearer(auth: Optional[str]) -> str:
    if not auth:
        raise ApiError(401, "unauthenticated", "missing bearer token")
    if not auth.lower().startswith("bearer "):
        raise ApiError(401, "unauthenticated", "missing bearer token")
    token = auth[7:]
    if not token:
        raise ApiError(401, "unauthenticated", "missing bearer token")
    return token

def lookup_caller(conn: sqlite3.Connection, token: str) -> Optional[dict[str, Any]]:
    row = conn.execute("SELECT role, token, team_id FROM tokens WHERE token=?", (token,)).fetchone()
    if row is None:
        return None
    role = row["role"]
    team_id = row["team_id"]
    if role.startswith("team:"):
        return {"kind": "team", "role": "team", "team_id": team_id, "token": token}
    return {"kind": role, "role": role, "team_id": None, "token": token}

def require_auth(conn: sqlite3.Connection, request: Request) -> dict[str, Any]:
    token = get_bearer(request.headers.get("authorization"))
    caller = lookup_caller(conn, token)
    if caller is None:
        raise ApiError(401, "unauthenticated", "unknown token")
    return caller

def require_role(caller: dict[str, Any], allowed: set[str]) -> None:
    if caller["role"] not in allowed:
        raise ApiError(403, "forbidden", "forbidden")

def idem_key_header(request: Request) -> str:
    key = request.headers.get("Idempotency-Key")
    if key is None or len(key) < 1 or len(key) > 200:
        raise ApiError(422, "validation_failed", "Idempotency-Key header is required (1-200 chars)")
    return key

def check_idempotency(conn: sqlite3.Connection, caller: dict[str, Any], key: str, method: str, path: str, body: Any) -> Optional[tuple[int, Any]]:
    row = conn.execute(
        "SELECT method, path, body_hash, status, response_json FROM idempotency WHERE caller=? AND idem_key=?",
        (caller["role"] + (":" + caller["team_id"] if caller["team_id"] else ""), key),
    ).fetchone()
    if row is None:
        return None
    bh = canonical_hash(body)
    if row["method"] != method or row["path"] != path or row["body_hash"] != bh:
        raise ApiError(409, "idempotency_key_reuse", "idempotency key reuse")
    return int(row["status"]), json.loads(row["response_json"])

def store_idempotency(conn: sqlite3.Connection, caller: dict[str, Any], key: str, method: str, path: str, body: Any, status: int, response: Any) -> None:
    caller_key = caller["role"] + (":" + caller["team_id"] if caller["team_id"] else "")
    seq = next_seq(conn)
    conn.execute(
        "INSERT OR REPLACE INTO idempotency(caller, idem_key, method, path, body_hash, status, response_json, created_seq) VALUES(?,?,?,?,?,?,?,?)",
        (caller_key, key, method, path, canonical_hash(body), status, jdump(response), seq),
    )

def ensure_stale_time(conn: sqlite3.Connection, day: int) -> None:
    if day < highest_day(conn):
        raise ApiError(409, "stale_time", "stale day")

def row_to_deployment(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "deployment_id": row["deployment_id"],
        "team_id": row["team_id"],
        "criticality": int(row["criticality"]),
        "windows": jload(row["windows_json"]),
        "packages": jload(row["packages_json"]),
        "last_scan_day": None if row["last_scan_day"] is None else int(row["last_scan_day"]),
    }

def get_deployment(conn: sqlite3.Connection, dep_id: str) -> Optional[sqlite3.Row]:
    return conn.execute("SELECT * FROM deployments WHERE deployment_id=?", (dep_id,)).fetchone()

def get_advisory(conn: sqlite3.Connection, adv_id: str) -> Optional[sqlite3.Row]:
    return conn.execute("SELECT * FROM advisories WHERE advisory_id=?", (adv_id,)).fetchone()

def advisory_obj(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "advisory_id": row["advisory_id"],
        "package": row["package"],
        "ranges": jload(row["ranges_json"]),
        "severity": int(row["severity"]),
        "likelihood": int(row["likelihood"]),
        "published_day": int(row["published_day"]),
        "exploited_day": None if row["exploited_day"] is None else int(row["exploited_day"]),
    }

def release_exists(conn: sqlite3.Connection, package: str, version: str) -> bool:
    row = conn.execute("SELECT 1 FROM releases WHERE ecosystem='plain' AND package=? AND version_norm=?", (package, normalize_version(version))).fetchone()
    return row is not None

def get_release(conn: sqlite3.Connection, package: str, version: str) -> Optional[sqlite3.Row]:
    return conn.execute("SELECT * FROM releases WHERE ecosystem='plain' AND package=? AND version_norm=?", (package, normalize_version(version))).fetchone()

def validate_windows(windows: Any, ctx: str = "windows") -> list[int]:
    if not isinstance(windows, list) or len(windows) == 0:
        raise ApiError(422, "validation_failed", f"{ctx} must be a non-empty list")
    seen = set()
    out = []
    for i, w in enumerate(windows):
        if isinstance(w, bool) or not isinstance(w, int):
            raise ApiError(422, "validation_failed", f"{ctx}[{i}] must be integer")
        if w < 0 or w > 6:
            raise ApiError(422, "validation_failed", f"{ctx}[{i}] out of range")
        if w in seen:
            raise ApiError(422, "validation_failed", f"{ctx} must be distinct")
        seen.add(w)
        out.append(w)
    return out

def validate_criticality(c: Any, ctx: str = "criticality") -> int:
    if isinstance(c, bool) or not isinstance(c, int) or c < 1 or c > 5:
        raise ApiError(422, "validation_failed", f"{ctx} must be integer 1-5")
    return c

def reset_state(conn: sqlite3.Connection, body: dict[str, Any]) -> None:
    reject_unknown_keys(body, {"teams", "deployments", "feed_token", "scanner_token", "ops_token"})
    teams = require_list(body, "teams")
    deployments = require_list(body, "deployments")
    feed_token = require_str(body, "feed_token")
    scanner_token = require_str(body, "scanner_token")
    ops_token = require_str(body, "ops_token")
    if feed_token == "" or scanner_token == "" or ops_token == "":
        raise ApiError(422, "validation_failed", "tokens must be non-empty")

    seen_team_ids: set[str] = set()
    team_rows = []
    for i, t in enumerate(teams):
        to = expect_object(t, f"teams[{i}]")
        reject_unknown_keys(to, {"team_id", "token"}, f"teams[{i}]")
        tid = validate_id(require_str(to, "team_id", f"teams[{i}]"), f"teams[{i}].team_id")
        tok = require_str(to, "token", f"teams[{i}]")
        if tok == "":
            raise ApiError(422, "validation_failed", f"teams[{i}].token must not be empty")
        if tid in seen_team_ids:
            raise ApiError(422, "validation_failed", "duplicate team_id")
        seen_team_ids.add(tid)
        team_rows.append((tid, tok))

    token_values = [feed_token, scanner_token, ops_token] + [t[1] for t in team_rows]
    if len(token_values) != len(set(token_values)):
        raise ApiError(422, "validation_failed", "tokens must be unique")

    seen_dep_ids: set[str] = set()
    dep_rows = []
    for i, d in enumerate(deployments):
        dobj = expect_object(d, f"deployments[{i}]")
        reject_unknown_keys(dobj, {"deployment_id", "team_id", "criticality", "windows"}, f"deployments[{i}]")
        did = validate_id(require_str(dobj, "deployment_id", f"deployments[{i}]"), f"deployments[{i}].deployment_id")
        tid = validate_id(require_str(dobj, "team_id", f"deployments[{i}]"), f"deployments[{i}].team_id")
        crit = validate_criticality(require_int(dobj, "criticality", f"deployments[{i}]"), f"deployments[{i}].criticality")
        wins = validate_windows(dobj.get("windows"), f"deployments[{i}].windows")
        if did in seen_dep_ids:
            raise ApiError(422, "validation_failed", "duplicate deployment_id")
        if tid not in seen_team_ids:
            raise ApiError(422, "validation_failed", "deployment team_id unknown")
        seen_dep_ids.add(did)
        dep_rows.append((did, tid, crit, jdump(sorted(wins)), crit, jdump(sorted(wins)), jdump([]), None))

    # wipe
    for table in ["idempotency","request_log","acceptances","freezes","plans","changes","scans","advisories","releases","deployments","tokens","token_history","teams","meta"]:
        conn.execute(f"DELETE FROM {table}")
    conn.execute("INSERT INTO meta(k,v) VALUES('highest_day','0')")
    conn.execute("INSERT INTO meta(k,v) VALUES('seq','0')")
    for tid, tok in team_rows:
        conn.execute("INSERT INTO teams(team_id, token) VALUES(?,?)", (tid, tok))
        conn.execute("INSERT INTO tokens(role, token, team_id) VALUES(?,?,?)", (f"team:{tid}", tok, tid))
        conn.execute("INSERT OR IGNORE INTO token_history(token) VALUES(?)", (tok,))
    conn.execute("INSERT INTO tokens(role, token, team_id) VALUES('feed', ?, NULL)", (feed_token,))
    conn.execute("INSERT INTO tokens(role, token, team_id) VALUES('scanner', ?, NULL)", (scanner_token,))
    conn.execute("INSERT INTO tokens(role, token, team_id) VALUES('ops', ?, NULL)", (ops_token,))
    conn.execute("INSERT OR IGNORE INTO token_history(token) VALUES(?)", (feed_token,))
    conn.execute("INSERT OR IGNORE INTO token_history(token) VALUES(?)", (scanner_token,))
    conn.execute("INSERT OR IGNORE INTO token_history(token) VALUES(?)", (ops_token,))
    for row in dep_rows:
        conn.execute("INSERT INTO deployments(deployment_id,team_id,base_criticality,base_windows_json,criticality,windows_json,packages_json,last_scan_day) VALUES(?,?,?,?,?,?,?,?)", row)

@app.on_event("startup")
def on_startup() -> None:
    os.makedirs(os.path.dirname(DB_PATH), exist_ok=True)
    init_db()

@app.get("/health")
def health():
    return {"ok": True}

def compute_fix_by(opened_day: int, severity: int) -> int:
    if severity >= 90:
        return opened_day + 7
    if severity >= 70:
        return opened_day + 30
    if severity >= 40:
        return opened_day + 90
    return opened_day + 180

def exposure_is_overdue(fix_by: int, highest: int) -> bool:
    return highest > fix_by

def get_deployment_or_404(conn: sqlite3.Connection, dep_id: str, caller: dict[str, Any]) -> sqlite3.Row:
    row = get_deployment(conn, dep_id)
    if row is None:
        raise ApiError(404, "not_found", "deployment not found")
    if caller["role"] == "team" and row["team_id"] != caller["team_id"]:
        # another team's deployment is 404 to a team
        raise ApiError(404, "not_found", "deployment not found")
    return row

def advisory_record_for_response(row: sqlite3.Row) -> dict[str, Any]:
    return {"advisory": advisory_obj(row)}

def validate_ranges(ranges: Any, ctx: str = "ranges") -> list[dict[str, Optional[str]]]:
    if not isinstance(ranges, list) or len(ranges) < 1 or len(ranges) > 10:
        raise ApiError(422, "validation_failed", f"{ctx} must be a list of 1-10 ranges")
    out = []
    for i, r in enumerate(ranges):
        out.append(parse_range(r, f"{ctx}[{i}]"))
    return out

def validate_severity(v: Any) -> int:
    if isinstance(v, bool) or not isinstance(v, int) or v < 0 or v > 100:
        raise ApiError(422, "validation_failed", "severity must be integer 0-100")
    return v

def validate_likelihood(v: Any) -> int:
    if isinstance(v, bool) or not isinstance(v, int) or v < 0 or v > 1000:
        raise ApiError(422, "validation_failed", "likelihood must be integer 0-1000")
    return v

def validate_slots(v: Any) -> int:
    if isinstance(v, bool) or not isinstance(v, int) or v < 0 or v > 1000:
        raise ApiError(422, "validation_failed", "slots must be integer 0-1000")
    return v

def log_event(conn: sqlite3.Connection, day: Optional[int], kind: str, payload: dict[str, Any]) -> None:
    seq = next_seq(conn)
    conn.execute("INSERT INTO request_log(seq, day, kind, payload_json) VALUES(?,?,?,?)", (seq, day, kind, jdump(payload)))

def current_packages_for_dep(conn: sqlite3.Connection, dep_id: str) -> list[dict[str, str]]:
    row = conn.execute("SELECT packages_json FROM deployments WHERE deployment_id=?", (dep_id,)).fetchone()
    if row is None:
        return []
    return jload(row["packages_json"])

def deployment_windows(conn: sqlite3.Connection, dep_id: str) -> list[int]:
    row = conn.execute("SELECT windows_json FROM deployments WHERE deployment_id=?", (dep_id,)).fetchone()
    return jload(row["windows_json"]) if row else []


def deployment_criticality(conn: sqlite3.Connection, dep_id: str) -> int:
    row = conn.execute("SELECT criticality FROM deployments WHERE deployment_id=?", (dep_id,)).fetchone()
    return int(row["criticality"]) if row else 0

def all_releases(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    return conn.execute("SELECT * FROM releases WHERE ecosystem='plain' ORDER BY package, version_norm").fetchall()

def list_releases_for_package(conn: sqlite3.Connection, package: str) -> list[dict[str, Any]]:
    rows = conn.execute("SELECT version, version_norm, yanked_day FROM releases WHERE ecosystem='plain' AND package=? ORDER BY version_norm", (package,)).fetchall()
    out = []
    for r in rows:
        out.append({"version": r["version"], "version_norm": r["version_norm"], "yanked_day": r["yanked_day"]})
    out.sort(key=lambda x: version_key(x["version"]))
    return out

def is_yanked_release(release_row: Any) -> bool:
    return release_row["yanked_day"] is not None

def advisory_covers(conn: sqlite3.Connection, advisory: sqlite3.Row, pkg: str, version: str, ecosystem: str='plain') -> bool:
    if advisory["ecosystem"] != ecosystem:
        return False
    if advisory["package"] != pkg:
        return False
    # withdrawn? stage1 has no withdrawn but keep safe
    if advisory["withdrawn_day"] is not None:
        return False
    ranges = jload(advisory["ranges_json"])
    for rng in ranges:
        if in_range(version, rng):
            return True
    return False

def get_deployment_state_as_of(conn: sqlite3.Connection, dep_row: sqlite3.Row, as_of: Optional[int]) -> dict[str, Any]:
    dep_id = dep_row["deployment_id"]
    criticality = int(dep_row["base_criticality"])
    windows = jload(dep_row["base_windows_json"])
    changes = conn.execute("SELECT * FROM changes WHERE deployment_id=? ORDER BY day ASC, seq ASC", (dep_id,)).fetchall()
    for c in changes:
        cday = int(c["day"])
        if as_of is not None and cday > as_of:
            continue
        if c["criticality"] is not None:
            criticality = int(c["criticality"])
        if c["windows_json"] is not None:
            windows = jload(c["windows_json"])
    # packages/last_scan
    if as_of is None:
        scan = conn.execute("SELECT * FROM scans WHERE deployment_id=? ORDER BY day DESC, seq DESC LIMIT 1", (dep_id,)).fetchone()
    else:
        scan = conn.execute("SELECT * FROM scans WHERE deployment_id=? AND day <= ? ORDER BY day DESC, seq DESC LIMIT 1", (dep_id, as_of)).fetchone()
    packages = jload(scan["packages_json"]) if scan else []
    last_scan_day = int(scan["day"]) if scan else None
    # sort packages by package name
    packages = sorted(packages, key=lambda x: x["package"])
    return {
        "deployment_id": dep_id,
        "team_id": dep_row["team_id"],
        "criticality": criticality,
        "windows": windows,
        "packages": packages,
        "last_scan_day": last_scan_day,
    }

def compute_exposures(conn: sqlite3.Connection, as_of: Optional[int], caller: dict[str, Any], deployment_id_filter: Optional[str]=None, ecosystem_filter: Optional[str]=None) -> list[dict[str, Any]]:
    # determine highest day reference
    hd = highest_day(conn)
    ref_day = hd if as_of is None else as_of
    # deployments visible
    if caller["role"] == "team":
        deps = conn.execute("SELECT * FROM deployments WHERE team_id=? ORDER BY deployment_id", (caller["team_id"],)).fetchall()
    else:
        deps = conn.execute("SELECT * FROM deployments ORDER BY deployment_id").fetchall()
    if deployment_id_filter is not None:
        deps = [d for d in deps if d["deployment_id"] == deployment_id_filter]
    advisories = conn.execute("SELECT * FROM advisories ORDER BY advisory_id").fetchall()
    out = []
    for dep in deps:
        dep_state = get_deployment_state_as_of(conn, dep, as_of)
        pkg_map = {p["package"]: p["version"] for p in dep_state["packages"]}
        # determine criticality on ref day? weight uses criticality on day d (ref day)
        crit = dep_state["criticality"]
        for adv in advisories:
            if ecosystem_filter is not None and adv["ecosystem"] != ecosystem_filter:
                continue
            if adv["package"] not in pkg_map:
                continue
            ver = pkg_map[adv["package"]]
            if not advisory_covers(conn, adv, adv["package"], ver, adv["ecosystem"]):
                continue
            # determine opened_day: first moment rule2 starts to hold.
            # For stage 1 (no late scans/amendments) we can compute from scans and advisory published day.
            opened = compute_opened_day_stage1(conn, dep["deployment_id"], adv, as_of)
            if opened is None:
                continue
            if as_of is not None and opened > as_of:
                continue
            fix_by = compute_fix_by(opened, int(adv["severity"]))
            exploited = adv["exploited_day"] is not None and int(adv["exploited_day"]) <= ref_day
            overdue = ref_day > fix_by
            out.append({
                "deployment_id": dep["deployment_id"],
                "advisory_id": adv["advisory_id"],
                "package": adv["package"],
                "version": ver,
                "opened_day": opened,
                "fix_by": fix_by,
                "exploited": exploited,
                "overdue": overdue,
            })
    out.sort(key=lambda x: (x["deployment_id"], x["advisory_id"]))
    return out

def compute_opened_day_stage1(conn: sqlite3.Connection, dep_id: str, adv: sqlite3.Row, as_of: Optional[int]) -> Optional[int]:
    pub_day = int(adv["published_day"])
    pub_seq = None
    for row in conn.execute("SELECT seq, payload_json FROM request_log WHERE kind='advisory' ORDER BY seq ASC").fetchall():
        payload = jload(row["payload_json"])
        if payload.get("advisory_id") == adv["advisory_id"]:
            pub_seq = int(row["seq"])
            break
    events: list[tuple[int, int, str, Any]] = []
    events.append((pub_day, pub_seq if pub_seq is not None else -1, "publish", None))
    for row in conn.execute("SELECT * FROM scans WHERE deployment_id=? ORDER BY day ASC, seq ASC", (dep_id,)).fetchall():
        events.append((int(row["day"]), int(row["seq"]), "scan", jload(row["packages_json"])))
    events.sort(key=lambda e: (e[0], e[1]))
    current: dict[str, str] = {}
    published = False
    opened: Optional[int] = None
    for day, _seq, kind, payload in events:
        if as_of is not None and day > as_of:
            break
        if kind == "publish":
            published = True
        elif kind == "scan":
            current = {str(item["package"]): str(item["version"]) for item in payload}
        version = current.get(adv["package"])
        active = published and version is not None and advisory_covers(conn, adv, adv["package"], version, adv["ecosystem"])
        if active and opened is None:
            opened = day
        elif not active:
            opened = None
    return opened

def stale_error_response(conn: sqlite3.Connection, caller: dict[str, Any], key: str, method: str, path: str, body: Any, day: int) -> Optional[JSONResponse]:
    if day >= highest_day(conn):
        return None
    resp = {"error": {"code": "stale_time", "message": "stale day"}}
    store_idempotency(conn, caller, key, "POST", path, body, 409, resp)
    return JSONResponse(status_code=409, content=resp)


def validate_token_request(body: dict[str, Any]) -> tuple[str, Optional[str], str, int]:
    allowed = {"token", "day", "team_id", "role", "feed", "scanner"}
    reject_unknown_keys(body, allowed, "body")
    day = validate_day(require_int(body, "day"))
    selectors = [name for name in ("team_id", "role", "feed", "scanner") if name in body]
    if len(selectors) != 1:
        raise ApiError(422, "validation_failed", "must name exactly one target")
    selector = selectors[0]
    if selector == "team_id":
        team_id = validate_id(require_str(body, "team_id"), "team_id")
        new_token = require_str(body, "token")
        if new_token == "":
            raise ApiError(422, "validation_failed", "token must not be empty")
        return ("team", team_id, new_token, day)
    if selector == "role":
        role = require_str(body, "role")
        if role not in ("feed", "scanner"):
            raise ApiError(422, "validation_failed", "role must be feed or scanner")
        new_token = require_str(body, "token")
        if new_token == "":
            raise ApiError(422, "validation_failed", "token must not be empty")
        return (role, None, new_token, day)
    value = body[selector]
    if isinstance(value, str):
        new_token = value
    elif value is True:
        new_token = require_str(body, "token")
    else:
        raise ApiError(422, "validation_failed", f"{selector} selector invalid")
    if new_token == "":
        raise ApiError(422, "validation_failed", "token must not be empty")
    if "token" in body and body["token"] != new_token:
        raise ApiError(422, "validation_failed", "token mismatch")
    return (selector, None, new_token, day)


@app.post("/_test/reset")
async def test_reset(request: Request):
    raw = await request.body()
    body = expect_object(parse_json_body(raw))
    with write_tx() as conn:
        reset_state(conn, body)
    return Response(status_code=204)


def export_state(conn: sqlite3.Connection) -> dict[str, Any]:
    teams = [dict(r) for r in conn.execute("SELECT team_id, token FROM teams ORDER BY team_id").fetchall()]
    dep_state = []
    for r in conn.execute("SELECT * FROM deployments ORDER BY deployment_id").fetchall():
        dep_state.append({
            "deployment_id": r["deployment_id"],
            "team_id": r["team_id"],
            "criticality": int(r["criticality"]),
            "windows": jload(r["windows_json"]),
            "packages": jload(r["packages_json"]),
            "last_scan_day": None if r["last_scan_day"] is None else int(r["last_scan_day"]),
        })
    feed = conn.execute("SELECT token FROM tokens WHERE role='feed'").fetchone()
    scanner = conn.execute("SELECT token FROM tokens WHERE role='scanner'").fetchone()
    ops = conn.execute("SELECT token FROM tokens WHERE role='ops'").fetchone()
    releases = []
    for r in conn.execute("SELECT * FROM releases ORDER BY ecosystem, package, version_norm").fetchall():
        releases.append({
            "ecosystem": r["ecosystem"],
            "package": r["package"],
            "version": r["version"],
            "version_norm": r["version_norm"],
            "day": int(r["day"]),
            "yanked_day": None if r["yanked_day"] is None else int(r["yanked_day"]),
            "requires": jload(r["requires_json"]),
        })
    advisories = []
    for r in conn.execute("SELECT * FROM advisories ORDER BY advisory_id").fetchall():
        advisories.append({
            "advisory_id": r["advisory_id"],
            "ecosystem": r["ecosystem"],
            "package": r["package"],
            "ranges": jload(r["ranges_json"]),
            "severity": int(r["severity"]),
            "likelihood": int(r["likelihood"]),
            "published_day": int(r["published_day"]),
            "exploited_day": None if r["exploited_day"] is None else int(r["exploited_day"]),
            "amended_day": None if r["amended_day"] is None else int(r["amended_day"]),
            "withdrawn_day": None if r["withdrawn_day"] is None else int(r["withdrawn_day"]),
        })
    scans = [dict(id=r["id"], deployment_id=r["deployment_id"], day=int(r["day"]), seq=int(r["seq"]), packages=jload(r["packages_json"])) for r in conn.execute("SELECT * FROM scans ORDER BY seq").fetchall()]
    changes = []
    for r in conn.execute("SELECT * FROM changes ORDER BY seq").fetchall():
        changes.append({"id": r["id"], "deployment_id": r["deployment_id"], "day": int(r["day"]), "seq": int(r["seq"]), "criticality": None if r["criticality"] is None else int(r["criticality"]), "windows": None if r["windows_json"] is None else jload(r["windows_json"])})
    plans = []
    for r in conn.execute("SELECT * FROM plans ORDER BY day").fetchall():
        plans.append({"day": int(r["day"]), "slots": int(r["slots"]), "upgrades": jload(r["upgrades_json"])})
    freezes = [dict(id=r["id"], deployment_id=r["deployment_id"], from_day=int(r["from_day"]), until_day=int(r["until_day"]), day=int(r["day"])) for r in conn.execute("SELECT * FROM freezes ORDER BY id").fetchall()]
    acceptances = [dict(id=r["id"], deployment_id=r["deployment_id"], advisory_id=r["advisory_id"], from_day=int(r["from_day"]), until_day=int(r["until_day"]), day=int(r["day"])) for r in conn.execute("SELECT * FROM acceptances ORDER BY id").fetchall()]
    idem = []
    for r in conn.execute("SELECT * FROM idempotency ORDER BY created_seq").fetchall():
        idem.append({
            "caller": r["caller"],
            "idem_key": r["idem_key"],
            "method": r["method"],
            "path": r["path"],
            "body_hash": r["body_hash"],
            "status": int(r["status"]),
            "response_json": jload(r["response_json"]),
            "created_seq": int(r["created_seq"]),
        })
    token_history = [r["token"] for r in conn.execute("SELECT token FROM token_history ORDER BY token").fetchall()]
    token_rows = [dict(role=r["role"], token=r["token"], team_id=r["team_id"]) for r in conn.execute("SELECT role, token, team_id FROM tokens ORDER BY role").fetchall()]
    meta = {r["k"]: r["v"] for r in conn.execute("SELECT k,v FROM meta").fetchall()}
    request_log = [dict(seq=int(r["seq"]), day=None if r["day"] is None else int(r["day"]), kind=r["kind"], payload=jload(r["payload_json"])) for r in conn.execute("SELECT * FROM request_log ORDER BY seq").fetchall()]
    return {
        "format": "exposure-export-v1",
        "meta": meta,
        "teams": teams,
        "deployments": dep_state,
        "feed_token": None if feed is None else feed["token"],
        "scanner_token": None if scanner is None else scanner["token"],
        "ops_token": None if ops is None else ops["token"],
        "tokens": token_rows,
        "token_history": token_history,
        "releases": releases,
        "advisories": advisories,
        "scans": scans,
        "changes": changes,
        "plans": plans,
        "freezes": freezes,
        "acceptances": acceptances,
        "idempotency": idem,
        "request_log": request_log,
    }


@app.get("/_test/export")
def test_export():
    with read_tx() as conn:
        return export_state(conn)


@app.post("/tokens")
async def post_tokens(request: Request):
    raw = await request.body()
    body = None
    with write_tx() as conn:
        caller = require_auth(conn, request)
        require_role(caller, {"ops"})
        body = expect_object(parse_json_body(raw))
        # body checked after auth/permission
        target_role, team_id, new_token, day = validate_token_request(body)
        # path ids n/a
        key = idem_key_header(request)
        cached = check_idempotency(conn, caller, key, "POST", "/tokens", body)
        if cached is not None:
            status, resp = cached
            return JSONResponse(status_code=status, content=resp)
        stale = stale_error_response(conn, caller, key, "POST", "/tokens", body, day)
        if stale is not None:
            return stale
        # state checks
        if target_role == "team":
            team = conn.execute("SELECT team_id FROM teams WHERE team_id=?", (team_id,)).fetchone()
            if team is None:
                resp = {"error": {"code": "not_found", "message": "team not found"}}
                store_idempotency(conn, caller, key, "POST", "/tokens", body, 404, resp)
                return JSONResponse(status_code=404, content=resp)
        existing = conn.execute("SELECT 1 FROM token_history WHERE token=?", (new_token,)).fetchone()
        if existing is not None:
            resp = {"error": {"code": "token_taken", "message": "token already used"}}
            store_idempotency(conn, caller, key, "POST", "/tokens", body, 409, resp)
            return JSONResponse(status_code=409, content=resp)
        # apply
        if target_role == "team":
            role_key = f"team:{team_id}"
            # remove old token for this role
            old = conn.execute("SELECT token FROM tokens WHERE role=?", (role_key,)).fetchone()
            if old:
                conn.execute("DELETE FROM tokens WHERE role=?", (role_key,))
            conn.execute("INSERT INTO tokens(role, token, team_id) VALUES(?,?,?)", (role_key, new_token, team_id))
            conn.execute("INSERT OR IGNORE INTO token_history(token) VALUES(?)", (new_token,))
            # also update teams table token? teams table stores token from reset; better keep in sync
            conn.execute("UPDATE teams SET token=? WHERE team_id=?", (new_token, team_id))
            log_event(conn, day, "token", {"role":"team","team_id":team_id})
            resp = {"token": {"team_id": team_id, "day": day}}
        else:
            role_key = target_role
            old = conn.execute("SELECT token FROM tokens WHERE role=?", (role_key,)).fetchone()
            if old:
                conn.execute("DELETE FROM tokens WHERE role=?", (role_key,))
            conn.execute("INSERT INTO tokens(role, token, team_id) VALUES(?,?,NULL)", (role_key, new_token))
            conn.execute("INSERT OR IGNORE INTO token_history(token) VALUES(?)", (new_token,))
            log_event(conn, day, "token", {"role":target_role})
            resp = {"token": {"role": target_role, "day": day}}
        store_idempotency(conn, caller, key, "POST", "/tokens", body, 200, resp)
        bump_day(conn, day)
        return JSONResponse(status_code=200, content=resp)

@app.post("/releases")
async def post_releases(request: Request):
    raw = await request.body()
    body = None
    with write_tx() as conn:
        caller = require_auth(conn, request)
        require_role(caller, {"feed"})
        body = expect_object(parse_json_body(raw))
        reject_unknown_keys(body, {"package", "version", "day"})
        package = validate_pkg_name(require_str(body, "package"), "package")
        version = require_str(body, "version")
        parse_version_text(version, "version")
        day = validate_day(require_int(body, "day"))
        key = idem_key_header(request)
        cached = check_idempotency(conn, caller, key, "POST", "/releases", body)
        if cached is not None:
            status, resp = cached
            return JSONResponse(status_code=status, content=resp)
        stale = stale_error_response(conn, caller, key, "POST", "/releases", body, day)
        if stale is not None:
            return stale
        existing = get_release(conn, package, version)
        if existing is not None:
            resp = {"error": {"code": "already_released", "message": "release already exists"}}
            store_idempotency(conn, caller, key, "POST", "/releases", body, 409, resp)
            return JSONResponse(status_code=409, content=resp)
        conn.execute(
            "INSERT INTO releases(ecosystem,package,version,version_norm,day,yanked_day,requires_json) VALUES('plain',?,?,?,?,NULL,'[]')",
            (package, version, normalize_version(version), day),
        )
        log_event(conn, day, "release", {"package": package, "version": version})
        resp = {"release": {"package": package, "version": version, "day": day}}
        store_idempotency(conn, caller, key, "POST", "/releases", body, 201, resp)
        bump_day(conn, day)
        return JSONResponse(status_code=201, content=resp)

@app.post("/advisories")
async def post_advisories(request: Request):
    raw = await request.body()
    body = None
    with write_tx() as conn:
        caller = require_auth(conn, request)
        require_role(caller, {"feed"})
        body = expect_object(parse_json_body(raw))
        reject_unknown_keys(body, {"advisory_id", "package", "ranges", "severity", "likelihood", "day"})
        advisory_id = validate_id(require_str(body, "advisory_id"), "advisory_id")
        package = validate_pkg_name(require_str(body, "package"), "package")
        ranges = validate_ranges(body.get("ranges"))
        severity = validate_severity(body.get("severity"))
        likelihood = validate_likelihood(body.get("likelihood"))
        day = validate_day(require_int(body, "day"))
        key = idem_key_header(request)
        cached = check_idempotency(conn, caller, key, "POST", "/advisories", body)
        if cached is not None:
            status, resp = cached
            return JSONResponse(status_code=status, content=resp)
        stale = stale_error_response(conn, caller, key, "POST", "/advisories", body, day)
        if stale is not None:
            return stale
        existing = get_advisory(conn, advisory_id)
        if existing is not None:
            resp = {"error": {"code": "already_exists", "message": "advisory already exists"}}
            store_idempotency(conn, caller, key, "POST", "/advisories", body, 409, resp)
            return JSONResponse(status_code=409, content=resp)
        conn.execute(
            "INSERT INTO advisories(advisory_id,ecosystem,package,ranges_json,severity,likelihood,published_day,exploited_day,amended_day,withdrawn_day) VALUES(?,'plain',?,?,?,?,?,NULL,NULL,NULL)",
            (advisory_id, package, jdump(ranges), severity, likelihood, day),
        )
        log_event(conn, day, "advisory", {"advisory_id": advisory_id, "package": package})
        adv = {
            "advisory_id": advisory_id,
            "package": package,
            "ranges": ranges,
            "severity": severity,
            "likelihood": likelihood,
            "published_day": day,
            "exploited_day": None,
        }
        resp = {"advisory": adv}
        store_idempotency(conn, caller, key, "POST", "/advisories", body, 201, resp)
        bump_day(conn, day)
        return JSONResponse(status_code=201, content=resp)

@app.post("/advisories/{advisory_id}/exploited")
async def post_exploited(advisory_id: str, request: Request):
    raw = await request.body()
    body = None
    with write_tx() as conn:
        caller = require_auth(conn, request)
        require_role(caller, {"feed"})
        adv = get_advisory(conn, advisory_id)
        if adv is None:
            raise ApiError(404, "not_found", "advisory not found")
        body = expect_object(parse_json_body(raw))
        reject_unknown_keys(body, {"day"})
        day = validate_day(require_int(body, "day"))
        key = idem_key_header(request)
        path = f"/advisories/{advisory_id}/exploited"
        cached = check_idempotency(conn, caller, key, "POST", path, body)
        if cached is not None:
            status, resp = cached
            return JSONResponse(status_code=status, content=resp)
        stale = stale_error_response(conn, caller, key, "POST", path, body, day)
        if stale is not None:
            return stale
        if adv["exploited_day"] is not None:
            resp = {"error": {"code": "already_exploited", "message": "already exploited"}}
            store_idempotency(conn, caller, key, "POST", path, body, 409, resp)
            return JSONResponse(status_code=409, content=resp)
        conn.execute("UPDATE advisories SET exploited_day=? WHERE advisory_id=?", (day, advisory_id))
        adv2 = get_advisory(conn, advisory_id)
        resp = advisory_record_for_response(adv2)
        store_idempotency(conn, caller, key, "POST", path, body, 200, resp)
        bump_day(conn, day)
        log_event(conn, day, "exploited", {"advisory_id": advisory_id})
        return JSONResponse(status_code=200, content=resp)

@app.get("/advisories/{advisory_id}")
def get_advisory_endpoint(advisory_id: str, request: Request):
    with read_tx() as conn:
        caller = require_auth(conn, request)
        require_role(caller, {"ops"})
        adv = get_advisory(conn, advisory_id)
        if adv is None:
            raise ApiError(404, "not_found", "advisory not found")
        return advisory_record_for_response(adv)

def validate_package_entry(value: Any, label: str) -> dict[str, str]:
    obj = expect_object(value)
    reject_unknown_keys(obj, {"package", "version"}, label)
    package = validate_pkg_name(require_str(obj, "package"), f"{label}.package")
    version = require_str(obj, "version")
    parse_version_text(version, f"{label}.version")
    return {"package": package, "version": version}


def normalize_scan_packages(packages: Any) -> list[dict[str, str]]:
    if not isinstance(packages, list):
        raise ApiError(422, "validation_failed", "packages must be a list")
    out = []
    seen = set()
    for i, item in enumerate(packages):
        entry = validate_package_entry(item, f"packages[{i}]")
        key = entry["package"]
        if key in seen:
            raise ApiError(422, "validation_failed", "duplicate package")
        seen.add(key)
        out.append(entry)
    out.sort(key=lambda x: x["package"])
    return out

@app.post("/deployments/{deployment_id}/scans")
async def post_scan(deployment_id: str, request: Request):
    raw = await request.body()
    try:
        body = expect_object(parse_json_body(raw))
    except ApiError:
        # need auth/permission/path checks first per spec order; but we must parse to know? 
        # We'll do auth/path checks in tx then validate body.
        body = None
    path = f"/deployments/{deployment_id}/scans"
    with write_tx() as conn:
        caller = require_auth(conn, request)
        require_role(caller, {"scanner"})
        dep = get_deployment(conn, deployment_id)
        if dep is None:
            raise ApiError(404, "not_found", "deployment not found")
        # body validation
        if body is None:
            body = expect_object(parse_json_body(raw))
        reject_unknown_keys(body, {"day", "packages"})
        day = validate_day(require_int(body, "day"))
        packages = normalize_scan_packages(body.get("packages"))
        key = idem_key_header(request)
        cached = check_idempotency(conn, caller, key, "POST", path, body)
        if cached is not None:
            status, resp = cached
            return JSONResponse(status_code=status, content=resp)
        stale = stale_error_response(conn, caller, key, "POST", path, body, day)
        if stale is not None:
            return stale
        for p in packages:
            if not release_exists(conn, p["package"], p["version"]):
                resp = {"error": {"code": "unknown_release", "message": "unknown release"}}
                store_idempotency(conn, caller, key, "POST", path, body, 409, resp)
                return JSONResponse(status_code=409, content=resp)
        seq = next_seq(conn)
        conn.execute("INSERT INTO scans(deployment_id,day,seq,packages_json) VALUES(?,?,?,?)", (deployment_id, day, seq, jdump(packages)))
        latest = conn.execute("SELECT * FROM scans WHERE deployment_id=? ORDER BY day DESC, seq DESC LIMIT 1", (deployment_id,)).fetchone()
        last_day = int(latest["day"]) if latest else None
        conn.execute("UPDATE deployments SET packages_json=?, last_scan_day=? WHERE deployment_id=?", (jdump(jload(latest["packages_json"]) if latest else []), last_day, deployment_id))
        log_event(conn, day, "scan", {"deployment_id": deployment_id})
        dep2 = get_deployment(conn, deployment_id)
        resp = {"deployment": row_to_deployment(dep2)}
        store_idempotency(conn, caller, key, "POST", path, body, 200, resp)
        bump_day(conn, day)
        return JSONResponse(status_code=200, content=resp)

@app.get("/deployments/{deployment_id}")
def get_deployment_endpoint(deployment_id: str, request: Request):
    with read_tx() as conn:
        caller = require_auth(conn, request)
        # permission: team own or ops
        if caller["role"] not in ("team", "ops"):
            raise ApiError(403, "forbidden", "forbidden")
        dep = get_deployment_or_404(conn, deployment_id, caller)
        # return current state
        state = get_deployment_state_as_of(conn, dep, None)
        return {"deployment": state}

@app.post("/deployments/{deployment_id}/changes")
async def post_change(deployment_id: str, request: Request):
    raw = await request.body()
    body = None
    path = f"/deployments/{deployment_id}/changes"
    with write_tx() as conn:
        caller = require_auth(conn, request)
        require_role(caller, {"ops"})
        dep = get_deployment(conn, deployment_id)
        if dep is None:
            raise ApiError(404, "not_found", "deployment not found")
        body = expect_object(parse_json_body(raw))
        reject_unknown_keys(body, {"day", "criticality", "windows"})
        day = validate_day(require_int(body, "day"))
        has_crit = "criticality" in body
        has_win = "windows" in body
        if not has_crit and not has_win:
            raise ApiError(422, "validation_failed", "change must include criticality or windows")
        crit = validate_criticality(body["criticality"]) if has_crit else None
        wins = validate_windows(body["windows"]) if has_win else None
        key = idem_key_header(request)
        cached = check_idempotency(conn, caller, key, "POST", path, body)
        if cached is not None:
            status, resp = cached
            return JSONResponse(status_code=status, content=resp)
        stale = stale_error_response(conn, caller, key, "POST", path, body, day)
        if stale is not None:
            return stale
        seq = next_seq(conn)
        conn.execute(
            "INSERT INTO changes(deployment_id,day,seq,criticality,windows_json) VALUES(?,?,?,?,?)",
            (deployment_id, day, seq, crit, None if wins is None else jdump(sorted(wins))),
        )
        # recompute current deployment values (latest by day/seq overall? "From the change's day on..." so changes in future not effective now except when day passes; but day is request day. plans asked for after change use them.)
        # Current record should reflect changes whose day <= highest accepted day after this request? The request day is being accepted now.
        # Apply change effect to "current" view as of max(highest_day, day).
        apply_day = day
        # recompute current state as of apply_day
        dep2 = get_deployment(conn, deployment_id)
        state = get_deployment_state_as_of(conn, dep2, apply_day)
        # but also future changes with day>apply_day should not apply now; get_deployment_state_as_of handles by as_of.
        # store current as of highest accepted day after bump (which will be apply_day if >=)
        # We'll store state as of apply_day for now; reads without as_of use highest day.
        conn.execute("UPDATE deployments SET criticality=?, windows_json=? WHERE deployment_id=?", (state["criticality"], jdump(state["windows"]), deployment_id))
        log_event(conn, day, "change", {"deployment_id": deployment_id})
        # response is deployment record as of apply_day
        resp = {"deployment": state}
        store_idempotency(conn, caller, key, "POST", path, body, 200, resp)
        bump_day(conn, day)
        return JSONResponse(status_code=200, content=resp)

def validate_reset_body_for_import(body: dict[str, Any]) -> None:
    # not used
    pass

def import_state(conn: sqlite3.Connection, body: dict[str, Any]) -> None:
    # Accept our own export format only
    if not isinstance(body, dict) or body.get("format") != "exposure-export-v1":
        raise ApiError(422, "validation_failed", "invalid import document")
    required = {"format","meta","teams","deployments","feed_token","scanner_token","ops_token","tokens","token_history","releases","advisories","scans","changes","plans","freezes","acceptances","idempotency","request_log"}
    missing = required - set(body.keys())
    if missing:
        raise ApiError(422, "validation_failed", f"missing field: {sorted(missing)[0]}")
    reject_unknown_keys(body, required)
    try:
        # wipe
        for table in ["idempotency","request_log","acceptances","freezes","plans","changes","scans","advisories","releases","deployments","tokens","token_history","teams","meta"]:
            conn.execute(f"DELETE FROM {table}")
        # meta
        meta = body["meta"]
        if not isinstance(meta, dict):
            raise ApiError(422, "validation_failed", "invalid meta")
        for k in ["highest_day","seq"]:
            if k not in meta:
                raise ApiError(422, "validation_failed", "missing meta")
        for k,v in meta.items():
            conn.execute("INSERT INTO meta(k,v) VALUES(?,?)", (str(k), str(v)))
        # teams
        teams = body["teams"]
        if not isinstance(teams, list):
            raise ApiError(422, "validation_failed", "invalid teams")
        for t in teams:
            if not isinstance(t, dict) or set(t.keys()) != {"team_id","token"}:
                raise ApiError(422, "validation_failed", "invalid team")
            conn.execute("INSERT INTO teams(team_id,token) VALUES(?,?)", (t["team_id"], t["token"]))
        # tokens
        tokens = body["tokens"]
        if not isinstance(tokens, list):
            raise ApiError(422, "validation_failed", "invalid tokens")
        for t in tokens:
            if not isinstance(t, dict) or set(t.keys()) != {"role","token","team_id"}:
                raise ApiError(422, "validation_failed", "invalid token row")
            conn.execute("INSERT INTO tokens(role,token,team_id) VALUES(?,?,?)", (t["role"], t["token"], t["team_id"]))
        th = body["token_history"]
        if not isinstance(th, list):
            raise ApiError(422, "validation_failed", "invalid token_history")
        for tok in th:
            if not isinstance(tok, str):
                raise ApiError(422, "validation_failed", "invalid token_history")
            conn.execute("INSERT OR IGNORE INTO token_history(token) VALUES(?)", (tok,))
        # deployments
        deps = body["deployments"]
        if not isinstance(deps, list):
            raise ApiError(422, "validation_failed", "invalid deployments")
        for d in deps:
            if not isinstance(d, dict):
                raise ApiError(422, "validation_failed", "invalid deployment")
            for k in ("deployment_id","team_id","criticality","windows","packages","last_scan_day"):
                if k not in d:
                    raise ApiError(422, "validation_failed", f"invalid deployment: missing {k}")
            base_crit = d.get("base_criticality", d["criticality"])
            base_windows = d.get("base_windows_json")
            if base_windows is None:
                base_windows = d.get("base_windows", d["windows"])
            conn.execute(
                "INSERT INTO deployments(deployment_id,team_id,base_criticality,base_windows_json,criticality,windows_json,packages_json,last_scan_day) VALUES(?,?,?,?,?,?,?,?)",
                (
                    d["deployment_id"], d["team_id"], int(base_crit), jdump(base_windows) if not isinstance(base_windows, str) else base_windows,
                    int(d["criticality"]), jdump(d["windows"]) if not isinstance(d["windows"], str) else d["windows"],
                    jdump(d.get("packages", [])) if not isinstance(d.get("packages", []), str) else d.get("packages"),
                    d.get("last_scan_day"),
                ),
            )
        # releases
        releases = body["releases"]
        if not isinstance(releases, list):
            raise ApiError(422, "validation_failed", "invalid releases")
        for r in releases:
            if not isinstance(r, dict) or not {"package","version","day"}.issubset(r.keys()):
                raise ApiError(422, "validation_failed", "invalid release")
            conn.execute(
                "INSERT INTO releases(ecosystem,package,version,version_norm,day,yanked_day,requires_json) VALUES(?,?,?,?,?,?,?)",
                (r.get("ecosystem","plain"), r["package"], r["version"], r.get("version_norm", normalize_version(r["version"])), int(r["day"]), r.get("yanked_day"), jdump(r.get("requires", []))),
            )
        advisories = body["advisories"]
        if not isinstance(advisories, list):
            raise ApiError(422, "validation_failed", "invalid advisories")
        for a in advisories:
            if not isinstance(a, dict) or not {"advisory_id","package","ranges","severity","likelihood","published_day"}.issubset(a.keys()):
                raise ApiError(422, "validation_failed", "invalid advisory")
            conn.execute(
                "INSERT INTO advisories(advisory_id,ecosystem,package,ranges_json,severity,likelihood,published_day,exploited_day,amended_day,withdrawn_day) VALUES(?,?,?,?,?,?,?,?,?,?)",
                (a["advisory_id"], a.get("ecosystem","plain"), a["package"], jdump(a["ranges"]), int(a["severity"]), int(a["likelihood"]), int(a["published_day"]), a.get("exploited_day"), a.get("amended_day"), a.get("withdrawn_day")),
            )
        for lst_name in ("scans","changes","plans","freezes","acceptances","idempotency","request_log"):
            if not isinstance(body[lst_name], list):
                raise ApiError(422, "validation_failed", f"invalid {lst_name}")
        for srow in body["scans"]:
            if not isinstance(srow, dict) or not {"deployment_id","day","seq","packages"}.issubset(srow.keys()):
                raise ApiError(422, "validation_failed", "invalid scan")
            conn.execute("INSERT INTO scans(id,deployment_id,day,seq,packages_json) VALUES(?,?,?,?,?)", (srow.get("id"), srow["deployment_id"], int(srow["day"]), int(srow["seq"]), jdump(srow["packages"])))
        for c in body["changes"]:
            if not isinstance(c, dict) or not {"deployment_id","day","seq"}.issubset(c.keys()):
                raise ApiError(422, "validation_failed", "invalid change")
            conn.execute("INSERT INTO changes(id,deployment_id,day,seq,criticality,windows_json) VALUES(?,?,?,?,?,?)", (c.get("id"), c["deployment_id"], int(c["day"]), int(c["seq"]), c.get("criticality"), None if c.get("windows") is None else jdump(c["windows"])))
        for p in body["plans"]:
            if not isinstance(p, dict) or not {"day","slots","upgrades"}.issubset(p.keys()):
                raise ApiError(422, "validation_failed", "invalid plan")
            conn.execute("INSERT INTO plans(day,slots,upgrades_json) VALUES(?,?,?)", (int(p["day"]), int(p["slots"]), jdump(p["upgrades"])))
        for f in body["freezes"]:
            if not isinstance(f, dict) or not {"deployment_id","from_day","until_day","day"}.issubset(f.keys()):
                raise ApiError(422, "validation_failed", "invalid freeze")
            conn.execute("INSERT INTO freezes(id,deployment_id,from_day,until_day,day) VALUES(?,?,?,?,?)", (f.get("id"), f["deployment_id"], int(f["from_day"]), int(f["until_day"]), int(f["day"])))
        for a in body["acceptances"]:
            if not isinstance(a, dict) or not {"deployment_id","advisory_id","from_day","until_day","day"}.issubset(a.keys()):
                raise ApiError(422, "validation_failed", "invalid acceptance")
            conn.execute("INSERT INTO acceptances(id,deployment_id,advisory_id,from_day,until_day,day) VALUES(?,?,?,?,?,?)", (a.get("id"), a["deployment_id"], a["advisory_id"], int(a["from_day"]), int(a["until_day"]), int(a["day"])))
        for i in body["idempotency"]:
            if not isinstance(i, dict) or not {"caller","idem_key","method","path","body_hash","status","response_json","created_seq"}.issubset(i.keys()):
                raise ApiError(422, "validation_failed", "invalid idempotency row")
            conn.execute("INSERT INTO idempotency(caller,idem_key,method,path,body_hash,status,response_json,created_seq) VALUES(?,?,?,?,?,?,?,?)", (i["caller"], i["idem_key"], i["method"], i["path"], i["body_hash"], int(i["status"]), jdump(i["response_json"]), int(i["created_seq"])))
        for r in body["request_log"]:
            if not isinstance(r, dict) or not {"seq","kind","payload"}.issubset(r.keys()):
                raise ApiError(422, "validation_failed", "invalid request_log row")
            conn.execute("INSERT INTO request_log(seq,day,kind,payload_json) VALUES(?,?,?,?)", (int(r["seq"]), r.get("day"), r["kind"], jdump(r["payload"])))
    except ApiError:
        raise
    except (KeyError, TypeError, ValueError, sqlite3.Error, json.JSONDecodeError):
        raise ApiError(422, "validation_failed", "invalid import document")

@app.post("/_test/import")
async def test_import(request: Request):
    raw = await request.body()
    body = expect_object(parse_json_body(raw))
    probe = sqlite3.connect(":memory:")
    probe.row_factory = sqlite3.Row
    probe.executescript(SCHEMA)
    try:
        probe.execute("BEGIN")
        import_state(probe, body)
        probe.execute("ROLLBACK")
    finally:
        probe.close()
    with write_tx() as conn:
        import_state(conn, body)
    return Response(status_code=204)

@app.get("/exposures")
def get_exposures(request: Request, deployment_id: Optional[str] = None, limit: Optional[str] = None, after: Optional[str] = None):
    with read_tx() as conn:
        caller = require_auth(conn, request)
        if caller["role"] not in ("team", "ops"):
            raise ApiError(403, "forbidden", "forbidden")
        # validate params
        if deployment_id is not None:
            validate_id(deployment_id, "deployment_id")
            dep = get_deployment(conn, deployment_id)
            if dep is None:
                raise ApiError(404, "not_found", "deployment not found")
            if caller["role"] == "team" and dep["team_id"] != caller["team_id"]:
                raise ApiError(404, "not_found", "deployment not found")
        # limit
        lim = 100
        if limit is not None:
            if not re.fullmatch(r"\d+", limit):
                raise ApiError(422, "validation_failed", "limit must be integer")
            lim = int(limit)
            if lim < 1 or lim > 500:
                raise ApiError(422, "validation_failed", "limit out of range")
        after_dep = None
        after_adv = None
        if after is not None:
            if "/" not in after:
                raise ApiError(422, "validation_failed", "after must be <deployment_id>/<advisory_id>")
            parts = after.split("/", 1)
            if len(parts) != 2 or not parts[0] or not parts[1]:
                raise ApiError(422, "validation_failed", "after must be <deployment_id>/<advisory_id>")
            after_dep, after_adv = parts[0], parts[1]
            validate_id(after_dep, "after.deployment_id")
            validate_id(after_adv, "after.advisory_id")
        exposures = compute_exposures(conn, None, caller, deployment_id_filter=deployment_id)
        if after_dep is not None:
            exposures = [e for e in exposures if (e["deployment_id"], e["advisory_id"]) > (after_dep, after_adv)]
        page = exposures[:lim]
        has_more = len(exposures) > lim
        return {"exposures": page, "has_more": has_more}

def compute_summary(conn: sqlite3.Connection, as_of: Optional[int]) -> dict[str, Any]:
    hd = highest_day(conn)
    ref_day = hd if as_of is None else as_of
    caller = {"role": "ops", "team_id": None}
    exposures = compute_exposures(conn, as_of, caller)
    open_exposures = len(exposures)
    overdue = sum(1 for e in exposures if e["overdue"])
    exploited_open = sum(1 for e in exposures if e["exploited"])
    risk = 0
    # need criticality on ref day per deployment
    # compute_exposures doesn't return criticality; recompute
    # build map
    dep_rows = {r["deployment_id"]: r for r in conn.execute("SELECT * FROM deployments").fetchall()}
    adv_rows = {r["advisory_id"]: r for r in conn.execute("SELECT * FROM advisories").fetchall()}
    for e in exposures:
        dep = dep_rows.get(e["deployment_id"])
        adv = adv_rows.get(e["advisory_id"])
        if dep is None or adv is None:
            continue
        dep_state = get_deployment_state_as_of(conn, dep, as_of)
        crit = dep_state["criticality"]
        sev = int(adv["severity"])
        exploited_factor = 10 if (adv["exploited_day"] is not None and int(adv["exploited_day"]) <= ref_day) else 1
        overdue_factor = 5 if ref_day > e["fix_by"] else 1
        risk += crit * sev * exploited_factor * overdue_factor
    return {"day": ref_day, "open_exposures": open_exposures, "overdue": overdue, "exploited_open": exploited_open, "risk": risk}

@app.get("/summary")
def get_summary(request: Request):
    with read_tx() as conn:
        caller = require_auth(conn, request)
        require_role(caller, {"ops"})
        return compute_summary(conn, None)

def plan_upgrades_for_day(conn: sqlite3.Connection, day: int, slots: int) -> list[dict[str, str]]:
    # Stage 1 policy from spec
    hd = highest_day(conn)
    ref_day = day
    caller = {"role": "ops", "team_id": None}
    exposures = compute_exposures(conn, day, caller)
    # but "open exposures..." as of now/highest accepted day; plan is asked now for day.
    # compute using current state (None => highest accepted day)
    # Filter to deployments whose windows include plan day and have a released version newer than running that would close
    # Rank by weight on that day, highest first; tie lower deployment_id then lower advisory_id
    # Build candidates
    dep_rows = {r["deployment_id"]: r for r in conn.execute("SELECT * FROM deployments").fetchall()}
    adv_rows = {r["advisory_id"]: r for r in conn.execute("SELECT * FROM advisories").fetchall()}
    candidates = []
    for e in exposures:
        dep = dep_rows.get(e["deployment_id"])
        adv = adv_rows.get(e["advisory_id"])
        if dep is None or adv is None:
            continue
        dep_state = get_deployment_state_as_of(conn, dep, day)
        windows = dep_state["windows"]
        if (day % 7) not in set(windows):
            continue
        pkg = e["package"]
        current_ver = e["version"]
        # find any released version newer than current that would close this exposure
        releases = list_releases_for_package(conn, pkg)
        has_fix = False
        for rel in releases:
            rv = rel["version"]
            if not version_gt(rv, current_ver):
                continue
            # would close exposure: advisory ranges do not contain upgrade version
            if not advisory_covers(conn, adv, pkg, rv, adv["ecosystem"]):
                has_fix = True
                break
        if not has_fix:
            continue
        # weight on that day (plan day)
        crit = dep_state["criticality"]
        sev = int(adv["severity"])
        exploited_factor = 10 if (adv["exploited_day"] is not None and int(adv["exploited_day"]) <= day) else 1
        overdue_factor = 5 if day > e["fix_by"] else 1
        weight = crit * sev * exploited_factor * overdue_factor
        candidates.append({
            "weight": weight,
            "deployment_id": e["deployment_id"],
            "advisory_id": e["advisory_id"],
            "package": pkg,
            "current_version": current_ver,
        })
    # sort
    candidates.sort(key=lambda x: (-x["weight"], x["deployment_id"], x["advisory_id"]))
    upgrades = []
    used_dep_pkg = set()
    for c in candidates:
        if len(upgrades) >= slots:
            break
        dp = (c["deployment_id"], c["package"])
        if dp in used_dep_pkg:
            continue
        # choose oldest released version newer than the one deployment runs that lies outside every range of that advisory
        adv = adv_rows[c["advisory_id"]]
        releases = list_releases_for_package(conn, c["package"])
        chosen = None
        for rel in releases:
            rv = rel["version"]
            if not version_gt(rv, c["current_version"]):
                continue
            if not advisory_covers(conn, adv, c["package"], rv, adv["ecosystem"]):
                chosen = rv
                break
        if chosen is None:
            continue
        upgrades.append({"deployment_id": c["deployment_id"], "package": c["package"], "version": chosen})
        used_dep_pkg.add(dp)
    # sort? spec doesn't mandate order except showing list; keep deterministic
    # but "upgrades" is a list in example; keep insertion order
    return upgrades

@app.post("/plans")
async def post_plans(request: Request):
    raw = await request.body()
    body = None
    path = "/plans"
    with write_tx() as conn:
        caller = require_auth(conn, request)
        require_role(caller, {"ops"})
        body = expect_object(parse_json_body(raw))
        reject_unknown_keys(body, {"day", "slots"})
        day = validate_day(require_int(body, "day"))
        slots = validate_slots(body.get("slots"))
        key = idem_key_header(request)
        cached = check_idempotency(conn, caller, key, "POST", path, body)
        if cached is not None:
            status, resp = cached
            return JSONResponse(status_code=status, content=resp)
        stale = stale_error_response(conn, caller, key, "POST", "/plans", body, day)
        if stale is not None:
            return stale
        existing = conn.execute("SELECT 1 FROM plans WHERE day=?", (day,)).fetchone()
        if existing is not None:
            resp = {"error": {"code": "already_planned", "message": "plan already exists for day"}}
            store_idempotency(conn, caller, key, "POST", path, body, 409, resp)
            return JSONResponse(status_code=409, content=resp)
        upgrades = plan_upgrades_for_day(conn, day, slots)
        conn.execute("INSERT INTO plans(day,slots,upgrades_json) VALUES(?,?,?)", (day, slots, jdump(upgrades)))
        log_event(conn, day, "plan", {"day": day, "slots": slots})
        resp = {"plan": {"day": day, "slots": slots, "upgrades": upgrades}}
        store_idempotency(conn, caller, key, "POST", path, body, 201, resp)
        bump_day(conn, day)
        return JSONResponse(status_code=201, content=resp)
