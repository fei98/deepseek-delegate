"""Project-local metadata and OpenCode 2.x usage accounting. No project file writes."""
from contextlib import contextmanager, closing
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import tempfile
import time
import uuid

WINDOW = 1048576
RESERVE = 32768
DEFAULT_BUDGET = 262144
FIELDS = ("input", "output", "reasoning", "cache_read", "cache_write")


def label(value):
    if not re.fullmatch(r"[\w-]{1,64}", value):
        raise ValueError("Use a short topic without spaces or paths.")
    return value


def fingerprint(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


def project_dir(root):
    home = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex")
    return home / "deepseek-state" / fingerprint(os.path.normcase(str(root.resolve())))


@contextmanager
def database(root, create=True):
    folder = project_dir(root)
    path = folder / "context.sqlite3"
    if not create and not path.exists():
        yield None
        return
    if create:
        folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    with closing(sqlite3.connect(path if create else path.as_uri() + "?mode=ro",
                                 uri=not create, timeout=5)) as db:
        db.row_factory = sqlite3.Row
        if create:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS notes(topic TEXT PRIMARY KEY, body TEXT, updated INTEGER);
                CREATE TABLE IF NOT EXISTS sessions(topic TEXT PRIMARY KEY, sid TEXT,
                  scope TEXT, slot TEXT, last_tokens INTEGER, updated INTEGER);
                CREATE TABLE IF NOT EXISTS runs(id INTEGER PRIMARY KEY, topic TEXT,
                  started INTEGER, expires INTEGER, state TEXT, route TEXT, usage TEXT);
            """)
        yield db


def note(db, topic):
    row = db and db.execute("SELECT body FROM notes WHERE topic=?", (topic,)).fetchone()
    if not row:
        raise ValueError("No such project note.")
    return row["body"]


def update_note(db, topic, text=None):
    with db:
        if text is None:
            db.execute("DELETE FROM notes WHERE topic=?", (topic,))
        else:
            db.execute("INSERT OR REPLACE INTO notes VALUES (?,?,?)", (topic, text, int(time.time())))
    return {"topic": topic, "status": "forgotten" if text is None else "remembered"}


def status(db):
    totals = dict.fromkeys(FIELDS, 0)
    result = {"notes": [], "sessions": [], "runs": 0, "incomplete_runs": 0,
              "known_tokens": totals, "last_runs": []}
    if db:
        result["notes"] = [dict(r) for r in db.execute(
            "SELECT topic,updated FROM notes ORDER BY updated DESC")]
        result["sessions"] = [dict(r) for r in db.execute(
            "SELECT topic,updated,last_tokens FROM sessions ORDER BY updated DESC")]
        for row in db.execute("SELECT topic,started,state,route,usage FROM runs ORDER BY id DESC"):
            result["runs"] += 1
            usage = json.loads(row["usage"] or "{}")
            if not usage.get("complete"):
                result["incomplete_runs"] += 1
            for field in FIELDS:
                totals[field] += usage.get(field, 0)
            if len(result["last_runs"]) < 5:
                result["last_runs"].append({**dict(row), "usage": usage or None})
    totals["total"] = sum(totals.values())
    return result


def estimate(text):
    # Approximate admission check, not the provider tokenizer or a billing ceiling.
    non_ascii = sum(not ch.isascii() for ch in text)
    return (len(text) - non_ascii + 2) // 3 + non_ascii * 2


def new_slot():
    return uuid.uuid4().hex


def plan(db, topic, scope, size, budget, fresh):
    if not RESERVE < budget <= WINDOW:
        raise ValueError(f"Budget must be between {RESERVE + 1} and {WINDOW}.")
    if size + RESERVE > budget:
        raise ValueError(f"Estimated fresh context {size + RESERVE} exceeds {budget}. Split the task.")
    row = db and topic and db.execute("SELECT * FROM sessions WHERE topic=?", (topic,)).fetchone()
    sid, slot, prior = None, new_slot(), 0
    if not topic:
        route = "isolated"
    elif fresh or not row:
        route = "fresh" if fresh else "new"
    elif row["scope"] != scope:
        route = "scope-reset"
    elif row["last_tokens"] is None:
        route = "usage-reset"
    elif row["last_tokens"] + size + RESERVE > budget:
        route = "budget-reset"
    else:
        sid, slot, prior, route = row["sid"], row["slot"], row["last_tokens"], "resume"
        if not re.fullmatch(r"ses_[A-Za-z0-9_-]{1,160}", sid):
            raise ValueError("Invalid local session reference.")
    return sid, slot, {"route": route, "budget": budget, "estimated_material": size,
                       "previous_step": prior, "reserve": RESERVE,
                       "estimated_context": prior + size + RESERVE}


def begin(db, topic, scope, size, budget, fresh, timeout):
    now = int(time.time())
    with db:
        db.execute("BEGIN IMMEDIATE")
        if topic:
            db.execute("UPDATE runs SET state='interrupted' WHERE topic=? AND state='running' AND expires<=?",
                       (topic, now))
            if db.execute("SELECT 1 FROM runs WHERE topic=? AND state='running'", (topic,)).fetchone():
                raise ValueError("This topic is already running.")
        sid, slot, forecast = plan(db, topic, scope, size, budget, fresh)
        # Invalidate before starting. Restore a link only after a verified result.
        db.execute("DELETE FROM sessions WHERE topic=?", (topic,))
        run = db.execute("INSERT INTO runs(topic,started,expires,state,route) VALUES(?,?,?,'running',?)",
                         (topic, now, now + timeout + 180, forecast["route"])).lastrowid
    return run, sid, slot, forecast


def finish(db, run, topic, scope, slot, sid, usage, success):
    with db:
        changed = db.execute("UPDATE runs SET state=?,usage=? WHERE id=? AND state='running'",
                             ("completed" if success else "failed", json.dumps(usage), run)).rowcount
        if success and changed and topic and sid:
            db.execute("INSERT OR REPLACE INTO sessions VALUES(?,?,?,?,?,?)",
                       (topic, sid, scope, slot, usage["last_step"], int(time.time())))


@contextmanager
def workspace(slot):
    # OpenCode resolves a resumed session against its original directory.
    if not re.fullmatch(r"[a-f0-9]{32}", slot):
        raise ValueError("Invalid staging slot.")
    parent = Path(tempfile.gettempdir()).resolve()
    stage = parent / ("flash-task-" + slot)
    stage.mkdir(mode=0o700, exist_ok=False)
    try:
        yield stage
    finally:
        if stage.parent != parent or stage.resolve() != stage or stage.is_symlink() or (
                getattr(stage, "is_junction", lambda: False)()):
            raise ValueError("Unexpected staging path. Cleanup refused.")
        shutil.rmtree(stage)


def parse_events(raw, expected=None):
    """Read only current-run events. Do not persist tool data or reasoning."""
    parts, ids, seen = [], set(), set()
    usage = dict.fromkeys(FIELDS, 0)
    failed, missing, last, steps = False, False, None, 0
    for line in raw.split("\n"):
        if not line.strip():
            continue
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            missing = True
            continue
        if not isinstance(event, dict):
            continue
        if event.get("sessionID"):
            ids.add(event["sessionID"])
        kind = event.get("type")
        part = event.get("part") or {}
        if kind == "error":
            failed = True
        elif kind == "text" and isinstance(part.get("text"), str):
            parts.append(part["text"])
        elif kind == "step_finish":
            key = part.get("id")
            if key and key in seen:
                continue
            seen.add(key)
            steps += 1
            tokens = part.get("tokens") or {}
            cache = tokens.get("cache") or {}
            values = [tokens.get("input"), tokens.get("output"), tokens.get("reasoning"),
                      cache.get("read"), cache.get("write")]
            if not all(type(n) is int and n >= 0 for n in values) or not sum(values):
                missing = True
                continue
            last = sum(values)
            for field, n in zip(FIELDS, values):
                usage[field] += n
    sid = next(iter(ids)) if len(ids) == 1 else ""
    complete = steps > 0 and not missing and not failed
    valid = bool(re.fullmatch(r"ses_[A-Za-z0-9_-]{1,160}", sid)) and (not expected or sid == expected)
    return sid, "".join(parts), dict(usage, total=sum(usage.values()), steps=steps,
        complete=complete and valid, last_step=last if complete and valid else None), valid and not failed
