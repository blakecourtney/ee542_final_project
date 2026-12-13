import base64
from dataclasses import dataclass
import hashlib
import io
import json
import hmac
import logging
import os
import re
import sqlite3
import threading
import time
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import List, Optional, Tuple
import pandas as pd
import streamlit as st
from garmin_ingest.analytics import analyze
from garmin_ingest import context as context_mod
from garmin_ingest.recommend import recommend
import coach_store
import ui

# get pathname
APP_DIR = Path(__file__).resolve().parent 

# fake account setup
PEOPLE = {
    "Anchal": ["Blake", "Kendal"],
    "Lily": ["Riley", "Bryn"],
}

# setup databases
CLIENT_DBS = {
    "Blake": str(APP_DIR / "data" / "garmin.db"),
}
FEEDBACK_DB = str(APP_DIR / "data" / "feedback.db")

# use ten most recent workouts
RECENT = 10  

# types of activities that should show pace
RUN_TYPES = {"running", "track_running", "treadmill_running", "trail_running"}

ALLOWED_AVATAR_EXTS = ("png", "jpg", "jpeg", "webp")
MAX_AVATAR_BYTES = 2_000_000


@dataclass(frozen=True)
class DraftResult:
    text: str
    voice_applied: bool = False
    voice_failed: bool = False


# get garmin database
def _open_garmin(db_path: str) -> sqlite3.Connection:
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    return conn

# get new sensor updates
@st.cache_data()
def get_workouts(db_path: str, limit: Optional[int] = RECENT) -> List[dict]:
    if not Path(db_path).exists():
        return []
    conn = _open_garmin(db_path)
    try:
        rows = conn.execute(
            """SELECT activity_id, activity_type, start_time_local, distance_m,
                      moving_duration_s, avg_hr, max_hr, training_load, aerobic_te
               FROM activities ORDER BY start_time_local DESC LIMIT ?""",
            (limit if limit is not None else -1,), 
        ).fetchall()
    finally:
        conn.close()
    return [dict(r) for r in rows]


def _trainer_profile_row(trainer: Optional[str]) -> Optional[dict]:
    if not trainer:
        return None
    conn = _feedback_conn()
    try:
        row = conn.execute(
            "SELECT program, specialties, description, unique_approach FROM trainer_profiles WHERE trainer = ?",
            (trainer,),
        ).fetchone()
        return dict(row) if row else None
    finally:
        conn.close()


def _build_trainer_voice_spec(trainer: Optional[str]) -> Optional[dict]:
    if not trainer:
        return None
    profile = _trainer_profile_row(trainer) or {}
    notes = []
    try:
        notes = coach_store.notes(trainer, approved_only=True)
    except Exception:
        logging.exception("Could not load approved notes for trainer %s", trainer)

    has_profile = any(
        (profile.get(k) or "").strip()
        for k in ("program", "specialties", "description", "unique_approach")
    )
    if not has_profile and not notes:
        return None

    return {
        "trainer": trainer,
        "program": (profile.get("program") or "").strip(),
        "specialties": (profile.get("specialties") or "").strip(),
        "unique_approach": (profile.get("unique_approach") or "").strip(),
        "notes": notes[:5],
    }


VOICE_SYSTEM = (
    "You rewrite short workout feedback so it sounds like a specific human coach. "
    "Speak directly to the athlete as \"you\". Keep every number, metric and recommendation exactly as given; "
    "do not add new facts, numbers or advice. Format the reply as:\n"
    "**Recommendation**: one or two sentences.\n**Why**:\n- two or three short bullets\n"
    "**Next step**: one sentence the athlete can act on.\nStay under 130 words."
)
VOICE_RETRY_SECONDS = 120


def _llm_base_url() -> str:
    # same server and env vars as fitness_rag_starter/rag_service.py
    return os.getenv("LLM_API_BASE", "http://127.0.0.1:8001/v1").rstrip("/")


def _rephrase_with_trainer_voice(base_lines: List[str], voice_spec: dict, workout: dict) -> str:
    """One short call to the local model. No research retrieval: rewording a draft doesn't need it,
    and it keeps the prompt to a few hundred tokens instead of ~4,000 (which overflowed the context)."""
    import httpx

    notes_block = "\n".join(
        f"- {n.get('title') or 'Note'}: {' '.join((n.get('content') or '').split())[:300]}"
        for n in voice_spec["notes"][:3]
    )
    prompt = (
        f"Coach: {voice_spec['trainer']}\n"
        f"Program: {voice_spec['program'] or '—'}\n"
        f"Specialties: {voice_spec['specialties'] or '—'}\n"
        f"Coaching approach: {voice_spec['unique_approach'] or '—'}\n"
        f"Coach's approved notes:\n{notes_block or '—'}\n\n"
        f"Workout type: {workout.get('activity_type') or 'unknown'}\n"
        "Feedback to rewrite in this coach's voice:\n" + "\n".join(base_lines)
    )
    base = _llm_base_url()
    with httpx.Client(timeout=90) as client:
        model = os.getenv("LLM_MODEL")
        if not model:
            models = client.get(f"{base}/models")
            models.raise_for_status()
            model = models.json()["data"][0]["id"]
        response = client.post(f"{base}/chat/completions", json={
            "model": model, "temperature": 0.3, "max_tokens": 350,
            "messages": [{"role": "system", "content": VOICE_SYSTEM}, {"role": "user", "content": prompt}],
        })
        response.raise_for_status()
        text = (response.json()["choices"][0].get("message", {}).get("content") or "").strip()
    if not text:
        raise RuntimeError("Local model returned an empty response.")
    return text


@st.cache_data(show_spinner="Writing the draft in your coaching voice…", max_entries=500)
def _voiced_draft(base_text: str, voice_sig: str, activity_type: str, _voice_spec: dict) -> str:
    """Cached per (draft, coach profile, activity) so the model runs once per workout, not on every rerun.
    Failures raise, so they are never cached."""
    return _rephrase_with_trainer_voice(base_text.splitlines(), _voice_spec, {"activity_type": activity_type})


# get recommendation (using recommend.py and analyze.py, rephrased in trainer voice when available)
def draft_feedback(db_path: str, w: dict, trainer: Optional[str] = None) -> DraftResult:
    conn = _open_garmin(db_path)
    try:
        base_lines = recommend(analyze(conn, w["activity_type"]))
    finally:
        conn.close()

    base_text = "\n".join(base_lines)
    voice_spec = _build_trainer_voice_spec(trainer)
    if not voice_spec:
        return DraftResult(text=base_text, voice_applied=False)

    voice_sig = hashlib.sha256(json.dumps(voice_spec, sort_keys=True, default=str).encode()).hexdigest()[:12]
    fail_key = f"voice_failed_{voice_sig}_{hashlib.sha256(base_text.encode()).hexdigest()[:8]}"
    failed_at = st.session_state.get(fail_key)
    if failed_at and time.time() - failed_at < VOICE_RETRY_SECONDS:
        # don't hammer a model that just failed: show the standard draft until the retry window passes
        return DraftResult(text=base_text, voice_applied=False, voice_failed=True)
    try:
        rewritten = _voiced_draft(base_text, voice_sig, w.get("activity_type") or "", voice_spec)
        st.session_state.pop(fail_key, None)
        return DraftResult(text=rewritten, voice_applied=rewritten != base_text)
    except Exception:
        logging.exception("Failed to rephrase draft feedback for trainer %s", trainer)
        st.session_state[fail_key] = time.time()
        return DraftResult(text=base_text, voice_applied=False, voice_failed=True)


def _retry_voice() -> None:
    for k in [k for k in st.session_state if str(k).startswith("voice_failed_")]:
        del st.session_state[k]


# sync new data 
@st.cache_resource
def _locks() -> dict:
    return {"context": threading.Lock(), "sync": threading.Lock()}  

@contextmanager
def _db_path_override(module, path: str, lock_name: str, locks: Optional[dict] = None):
    with (locks or _locks())[lock_name]:
        original = module.DB_PATH
        module.DB_PATH = path
        try:
            yield
        finally:
            module.DB_PATH = original

def sync_client_data(client: str, locks: Optional[dict] = None) -> Optional[str]:
    db_path = CLIENT_DBS.get(client)
    try:
        import garmin_ingest.sync as sync_mod
        with _db_path_override(sync_mod, db_path, "sync", locks), _garmin_key_override(get_garmin_key(client)):
            result = sync_mod.run_sync(db_path=db_path)
        get_workouts.clear()  
        return (f"Synced: {result['activities_written']} new activities.")
    except Exception:
        logging.exception("Sync failed for %s", client)
        return "Couldn't update. Showing only your last saved data."

# use each client's own garmin code (garmin_ingest/api.py reads it from this environment variable)
GARMIN_KEY_ENV = "GARMIN_PERSONAL_API_KEY"

@contextmanager
def _garmin_key_override(key: Optional[str]):
    if not key:
        yield
        return
    original = os.environ.get(GARMIN_KEY_ENV)
    os.environ[GARMIN_KEY_ENV] = key
    try:
        yield
    finally:
        if original is None:
            os.environ.pop(GARMIN_KEY_ENV, None)
        else:
            os.environ[GARMIN_KEY_ENV] = original

# garmin codes are saved encrypted, the secret for that is kept in data/secret.key
def _fernet():
    try:
        from cryptography.fernet import Fernet
    except ImportError as exc:
        raise RuntimeError("Saving a Garmin code needs the cryptography package. "
                           "Install it with: pip install cryptography") from exc
    key_file = APP_DIR / "data" / "secret.key"
    key_file.parent.mkdir(parents=True, exist_ok=True)
    if not key_file.exists():
        key_file.write_bytes(Fernet.generate_key())
        key_file.chmod(0o600)
    return Fernet(key_file.read_bytes())

# get a client's garmin code (None if they didn't add one)
def get_garmin_key(client: str) -> Optional[str]:
    conn = _feedback_conn()
    try:
        row = conn.execute("SELECT garmin_key FROM users WHERE display_name = ? AND role = 'client'",
                           (client,)).fetchone()
    finally:
        conn.close()
    if not row or not row["garmin_key"]:
        return None
    return _fernet().decrypt(row["garmin_key"].encode()).decode()

# every client with their own code gets their own garmin database
def garmin_db_path(username: str) -> str:
    return str(APP_DIR / "data" / "garmin" / f"{username}.db")

def load_client_dbs() -> None:
    conn = _feedback_conn()
    try:
        rows = conn.execute("SELECT username, display_name FROM users "
                            "WHERE role = 'client' AND garmin_key IS NOT NULL").fetchall()
    finally:
        conn.close()
    for r in rows:
        CLIENT_DBS[r["display_name"]] = garmin_db_path(r["username"])

# make sure a garmin code works before saving it
def check_garmin_key(key: str) -> Optional[str]:
    try:
        import garmin_ingest.api as api_mod
        with _locks()["sync"], _garmin_key_override(key):
            api_mod.list_activities(api_mod.make_client(), start=0, limit=1)
        return None
    except ImportError:
        return "The Garmin package isn't installed, so the code couldn't be checked."
    except Exception:
        logging.exception("Garmin code check failed")
        return "Couldn't connect to Garmin with that code. Check it and try again, or leave it blank."

# check if a client added their own garmin code
def has_own_garmin_key(client: str) -> bool:
    conn = _feedback_conn()
    try:
        row = conn.execute("SELECT 1 FROM users WHERE display_name = ? AND role = 'client' "
                           "AND garmin_key IS NOT NULL", (client,)).fetchone()
    finally:
        conn.close()
    return row is not None

def _username_of(client: str) -> Optional[str]:
    conn = _feedback_conn()
    try:
        row = conn.execute("SELECT username FROM users WHERE display_name = ? AND role = 'client'",
                           (client,)).fetchone()
    finally:
        conn.close()
    return row["username"] if row else None

# save a new garmin code for an existing client and start syncing
def connect_garmin(client: str, key: str) -> Optional[str]:
    username = _username_of(client)
    if not username:
        return "Couldn't find your account."
    if _sync_jobs().get(client, {}).get("state") == "running":
        return "A sync is running right now. Try again in a moment."
    try:
        fernet = _fernet()
    except RuntimeError as exc:
        return str(exc)
    error = check_garmin_key(key)
    if error:
        return error
    replacing = has_own_garmin_key(client)
    conn = _feedback_conn()
    try:
        conn.execute("UPDATE users SET garmin_key = ? WHERE display_name = ? AND role = 'client'",
                     (fernet.encrypt(key.encode()).decode(), client))
        conn.commit()
    finally:
        conn.close()
    if replacing:
        Path(garmin_db_path(username)).unlink(missing_ok=True)
    CLIENT_DBS[client] = garmin_db_path(username)
    get_workouts.clear()
    start_background_sync(client)
    return None

# remove a client's garmin code and the garmin data synced with it
def disconnect_garmin(client: str) -> Optional[str]:
    username = _username_of(client)
    if not username:
        return "Couldn't find your account."
    if _sync_jobs().get(client, {}).get("state") == "running":
        return "A sync is running right now. Try again in a moment."
    conn = _feedback_conn()
    try:
        conn.execute("UPDATE users SET garmin_key = NULL WHERE display_name = ? AND role = 'client'", (client,))
        conn.commit()
    finally:
        conn.close()
    Path(garmin_db_path(username)).unlink(missing_ok=True)
    CLIENT_DBS.pop(client, None)
    _sync_jobs().pop(client, None)
    get_workouts.clear()
    return None

# run the sync in the background so logging in is instant
@st.cache_resource
def _sync_jobs() -> dict:
    return {}

def _background_sync(client: str, jobs: dict, locks: dict) -> None:
    msg = ""
    try:
        msg = sync_client_data(client, locks) or ""
    finally:
        jobs[client] = {"state": "done", "msg": msg}

def start_background_sync(client: str) -> None:
    if not CLIENT_DBS.get(client):
        return
    jobs = _sync_jobs()
    if jobs.get(client, {}).get("state") == "running":
        return
    jobs[client] = {"state": "running", "msg": ""}
    threading.Thread(target=_background_sync, args=(client, jobs, _locks()), daemon=True).start()

# reload the page by itself once the sync is done
if hasattr(st, "fragment"):
    @st.fragment(run_every=2)
    def _wait_for_sync(client: str) -> None:
        if _sync_jobs().get(client, {}).get("state") != "running":
            st.rerun()

# sync progress or result for the sidebar: (message, still running?)
def sync_status(client: str) -> Tuple[Optional[str], bool]:
    job = _sync_jobs().get(client)
    if not job:
        return None, False
    if job["state"] == "running":
        if hasattr(st, "fragment"):
            _wait_for_sync(client)
        return "Syncing your latest workouts…", True
    return job["msg"], False


# put trainer feedback in database
def _feedback_conn() -> sqlite3.Connection:
    Path(FEEDBACK_DB).parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(FEEDBACK_DB)
    conn.row_factory = sqlite3.Row
    conn.execute("""CREATE TABLE IF NOT EXISTS feedback (
        client      TEXT NOT NULL,
        activity_id INTEGER NOT NULL,
        trainer     TEXT NOT NULL,
        ai_draft    TEXT,
        final_text  TEXT,
        status      TEXT NOT NULL,
        updated_at  TEXT NOT NULL,
        PRIMARY KEY (client, activity_id)
    )""")
    conn.execute("""CREATE TABLE IF NOT EXISTS direct_messages (
        id          INTEGER PRIMARY KEY AUTOINCREMENT,
        trainer     TEXT NOT NULL,
        client      TEXT NOT NULL,
        sender      TEXT NOT NULL,
        message     TEXT NOT NULL,
        created_at  TEXT NOT NULL,
        is_read     INTEGER NOT NULL DEFAULT 0
    )""")
    conn.execute("""CREATE TABLE IF NOT EXISTS users (
        username      TEXT PRIMARY KEY,
        display_name  TEXT NOT NULL,   -- unique; used as the client/trainer name everywhere
        role          TEXT NOT NULL,   -- 'trainer' or 'client'
        trainer       TEXT,            -- clients only: display_name of their coach
        garmin_key    TEXT,            -- clients only: encrypted garmin api code
        salt          BLOB NOT NULL,
        password_hash TEXT NOT NULL
    )""")
    cols = {r["name"] for r in conn.execute("PRAGMA table_info(users)")}
    if "trainer" not in cols: 
        conn.execute("ALTER TABLE users ADD COLUMN trainer TEXT")
    if "garmin_key" not in cols:
        conn.execute("ALTER TABLE users ADD COLUMN garmin_key TEXT")
    conn.execute("""CREATE TABLE IF NOT EXISTS trainer_profiles (
        trainer TEXT PRIMARY KEY, program TEXT, specialties TEXT, description TEXT, unique_approach TEXT
    )""")
    conn.commit()
    return conn

# get the feedback for a specific workout
def get_feedback(client: str, activity_id: int) -> Optional[dict]:
    conn = _feedback_conn()
    try:
        row = conn.execute("SELECT * FROM feedback WHERE client = ? AND activity_id = ?",
                           (client, activity_id)).fetchone()
        return dict(row) if row else None
    finally:
        conn.close()

# get all feedback for a specific client
def get_feedback_map(client: str) -> dict:
    conn = _feedback_conn()
    try:
        rows = conn.execute("SELECT * FROM feedback WHERE client = ?", (client,)).fetchall()
        return {r["activity_id"]: dict(r) for r in rows}
    finally:
        conn.close()

# get workouts that trainer has given feedback on
def approved_activity_ids(client: str) -> set:
    conn = _feedback_conn()
    try:
        rows = conn.execute("SELECT activity_id FROM feedback WHERE client = ? AND status = 'Approved'",
                            (client,)).fetchall()
        return {r["activity_id"] for r in rows}
    finally:
        conn.close()

# update feedback when trainer submits
def save_feedback(client, activity_id, trainer, ai_draft, final_text) -> None:
    if not is_coach_of(trainer, client):
        raise PermissionError(f"{trainer} is not {client}'s coach.")
    conn = _feedback_conn()
    try:
        conn.execute(
            """INSERT INTO feedback (client, activity_id, trainer, ai_draft, final_text, status, updated_at)
               VALUES (?, ?, ?, ?, ?, 'Approved', ?)
               ON CONFLICT(client, activity_id) DO UPDATE SET
                   trainer = excluded.trainer, final_text = excluded.final_text,
                   status = 'Approved', updated_at = excluded.updated_at""",
            (client, activity_id, trainer, ai_draft, final_text, datetime.now().isoformat(timespec="seconds")),
        )
        conn.commit()
    finally:
        conn.close()

# send message between trainer and client
def send_direct_message(trainer: str, client: str, sender: str, message: str) -> None:
    if not is_coach_of(trainer, client):
        raise PermissionError("This trainer/client relationship is not valid.")
    body = message.strip()
    if not body:
        return
    if sender not in {trainer, client}:
        raise PermissionError("Sender is not part of this conversation.")
    conn = _feedback_conn()
    try:
        conn.execute(
            "INSERT INTO direct_messages (trainer, client, sender, message, created_at) VALUES (?, ?, ?, ?, ?)",
            (trainer, client, sender, body, datetime.now().isoformat(timespec="seconds")),
        )
        conn.commit()
    finally:
        conn.close()

# get message from trainer/client
def get_direct_messages(trainer: str, client: str) -> List[dict]:
    if not is_coach_of(trainer, client):
        raise PermissionError("This trainer/client relationship is not valid.")
    conn = _feedback_conn()
    try:
        rows = conn.execute(
            "SELECT * FROM direct_messages WHERE trainer = ? AND client = ? ORDER BY id",
            (trainer, client),
        ).fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()

# create message ui
def render_direct_messages(trainer: str, client: str, current_user: str) -> None:
    other = trainer if current_user == client else client
    try:
        messages = get_direct_messages(trainer, client)
    except PermissionError as exc:
        st.error(str(exc))
        return
    if not messages:
        ui.html(f'<div class="relay-empty">{ui.icon("waving_hand", 36)}<strong>Start the conversation</strong>'
                f'Send {escape_html(other)} a question about your plan, a workout, or how you\'re feeling.</div>')
    else:
        bubbles = []
        for item in messages:
            mine = item["sender"] == current_user
            bubbles.append(ui.bubble(item["message"], mine, "You" if mine else item["sender"],
                                     ui.nice_date(item["created_at"], with_time=True)))
        ui.html(f'<div class="relay-thread">{"".join(bubbles)}</div>')
    message = st.chat_input(f"Message {other}…", key=f"dm_input_{trainer}_{client}_{current_user}")
    if message and message.strip():
        send_direct_message(trainer, client, current_user, message)
        st.rerun()


# setup logins
DEFAULT_PASSWORD = "demo1234" 
TRAINER_SIGNUP_CODE = "coach-2026" 

def _hash_password(password: str, salt: bytes) -> str:
    return hashlib.pbkdf2_hmac("sha256", password.encode(), salt, 200_000).hex()

def _username_for(name: str) -> str:
    return name.lower().replace(" ", "_")  # "Kendal" -> "kendal"

# create default accounts
def seed_users(roster: dict) -> None:
    conn = _feedback_conn()
    try:
        existing = {r["username"] for r in conn.execute("SELECT username FROM users")}
        people = []
        for trainer, clients in roster.items():
            people.append((trainer, "trainer", None))
            people.extend((c, "client", trainer) for c in clients)
        for name, role, trainer in people:
            username = _username_for(name)
            if username in existing:
                continue
            salt = os.urandom(16)
            conn.execute(
                "INSERT INTO users (username, display_name, role, trainer, salt, password_hash) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (username, name, role, trainer, salt, _hash_password(DEFAULT_PASSWORD, salt)),
            )
        conn.commit()
    finally:
        conn.close()

# get all users
def get_roster() -> dict:
    conn = _feedback_conn()
    try:
        rows = conn.execute(
            "SELECT display_name, role, trainer FROM users ORDER BY display_name"
        ).fetchall()
    finally:
        conn.close()
    roster = {}
    for row in rows:
        if row["role"] == "trainer":
            roster.setdefault(row["display_name"], [])
    for row in rows:
        if row["role"] == "client" and row["trainer"] in roster:
            clients = roster[row["trainer"]]
            if row["display_name"] not in clients:
                clients.append(row["display_name"])
    return roster

# get client's coach
def is_coach_of(trainer: str, client: str) -> bool:
    conn = _feedback_conn()
    try:
        row = conn.execute("SELECT 1 FROM users WHERE display_name = ? AND role = 'client' AND trainer = ?",
                           (client, trainer)).fetchone()
        return row is not None
    finally:
        conn.close()

# create new accounts
def create_user(username: str, display_name: str, password: str, role: str,
                trainer: Optional[str] = None, garmin_key: Optional[str] = None) -> Optional[str]:
    username = username.strip().lower()
    display_name = " ".join(display_name.split())
    if not re.fullmatch(r"[a-z0-9_]{3,30}", username):
        return "Username must be 3-30 characters: lowercase letters, numbers, underscores."
    if not display_name:
        return "Please enter your name."
    if len(password) < 8:
        return "Password must be at least 8 characters."
    if role == "client" and not trainer:
        return "Please choose a coach."
    conn = _feedback_conn()
    try:
        if role == "client" and not conn.execute("SELECT 1 FROM users WHERE display_name = ? AND role = 'trainer'", (trainer,)).fetchone():
            return "Please choose an available trainer."
        if conn.execute("SELECT 1 FROM users WHERE username = ?", (username,)).fetchone():
            return "That username is taken."
        if conn.execute("SELECT 1 FROM users WHERE lower(display_name) = lower(?)", (display_name,)).fetchone():
            return "Someone with that name already has an account."
        encrypted_key = None
        if role == "client" and garmin_key:
            try:
                fernet = _fernet()
            except RuntimeError as exc:
                return str(exc)
            error = check_garmin_key(garmin_key)
            if error:
                return error
            encrypted_key = fernet.encrypt(garmin_key.encode()).decode()
        salt = os.urandom(16)
        conn.execute(
            "INSERT INTO users (username, display_name, role, trainer, garmin_key, salt, password_hash) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (username, display_name, role, trainer if role == "client" else None,
             encrypted_key, salt, _hash_password(password, salt)),
        )
        conn.commit()
        return None
    finally:
        conn.close()

# check password when logging in
def authenticate(username: str, password: str) -> Optional[dict]:
    conn = _feedback_conn()
    try:
        row = conn.execute("SELECT * FROM users WHERE username = ?",
                           (username.strip().lower(),)).fetchone()
    finally:
        conn.close()
    if row is None:
        return None
    attempt = _hash_password(password, row["salt"])
    if not hmac.compare_digest(attempt, row["password_hash"]):
        return None
    return {"username": row["username"], "name": row["display_name"], "role": row["role"]}

# sync data when logging in
def _start_session(user: dict) -> None:
    if user["role"] == "client":
        start_background_sync(user["name"])
    st.session_state.pop("signup_pending", None)
    st.session_state.pop("signup_back", None)
    st.session_state.user = user
    st.rerun()

# log in page
def render_login() -> None:
    st.markdown('<div class="relay-login"><div class="relay-brand">Relay<span>!</span></div><p>Smart coaching. Human connection.</p><div class="relay-eyebrow">AI guidance · Real trainers · Your fitness data</div></div>', unsafe_allow_html=True)
    if st.session_state.get("signup_pending"):
        render_signup()
        return
    _, col, _ = st.columns([1, 2, 1])
    with col:
        tab_login, tab_signup = st.tabs(["Log in", "Create account"])
        with tab_login:
            with st.form("login_form"):
                username = st.text_input("Username")
                password = st.text_input("Password", type="password")
                submitted = st.form_submit_button("Log in", type="primary")
            if submitted:
                user = authenticate(username, password)
                if user:
                    _start_session(user)
                else:
                    time.sleep(1)
                    st.error("Invalid username or password.")
        with tab_signup:
            render_signup()

# create account page
def trainer_profiles():
    conn = _feedback_conn()
    try:
        return [dict(r) for r in conn.execute("""SELECT u.display_name AS trainer,
            p.program, p.specialties, p.description, p.unique_approach
            FROM users u LEFT JOIN trainer_profiles p ON p.trainer = u.display_name
            WHERE u.role = 'trainer' ORDER BY u.display_name""")]
    finally:
        conn.close()


def _trainer_blurb(profile: dict) -> str:
    raw = (
        (profile.get("unique_approach") or "").strip()
        or (profile.get("specialties") or "").strip()
        or (profile.get("description") or "").strip()
        or "Structured coaching focused on steady progress and sustainable recovery."
    )
    compact = " ".join(raw.split())
    if len(compact) <= 135:
        return compact
    return compact[:132].rsplit(" ", 1)[0].rstrip(".,;:") + "…"


def _trainer_avatar_dir() -> Path:
    return APP_DIR / "data" / "trainer_avatars"


def _trainer_avatar_file(trainer_name: str) -> Optional[Path]:
    slug = _username_for(trainer_name)
    avatar_dir = _trainer_avatar_dir()
    for ext in ALLOWED_AVATAR_EXTS:
        candidate = avatar_dir / f"{slug}.{ext}"
        if candidate.is_file():
            return candidate
    return None


def _save_trainer_avatar(trainer_name: str, uploaded_file) -> None:
    raw = uploaded_file.getvalue()
    if len(raw) > MAX_AVATAR_BYTES:
        raise ValueError("Image exceeds the 2 MB limit.")
    ext = Path(uploaded_file.name or "").suffix.lower().lstrip(".")
    if ext == "jpeg":
        ext = "jpg"
    if ext not in ALLOWED_AVATAR_EXTS:
        raise ValueError("Unsupported image format. Use PNG, JPG, or WEBP.")

    try:
        from PIL import Image
        with Image.open(io.BytesIO(raw)) as img:
            img.verify()
    except Exception as exc:
        raise ValueError("Uploaded file is not a valid image.") from exc

    slug = _username_for(trainer_name)
    avatar_dir = _trainer_avatar_dir()
    avatar_dir.mkdir(parents=True, exist_ok=True)
    for old_ext in ALLOWED_AVATAR_EXTS:
        old_path = avatar_dir / f"{slug}.{old_ext}"
        if old_path.exists():
            old_path.unlink(missing_ok=True)

    target = avatar_dir / f"{slug}.{ext}"
    target.write_bytes(raw)


def _trainer_image_src(trainer_name: str) -> str:
    avatar_file = _trainer_avatar_file(trainer_name)
    if avatar_file is not None:
        ext = avatar_file.suffix.lower().lstrip(".")
        mime = "image/jpeg" if ext in ("jpg", "jpeg") else f"image/{ext}"
        encoded = base64.b64encode(avatar_file.read_bytes()).decode("ascii")
        return f"data:{mime};base64,{encoded}"

    initials = "".join(part[0].upper() for part in trainer_name.split()[:2]) or "T"
    svg = (
        f'<svg xmlns="http://www.w3.org/2000/svg" width="160" height="160" viewBox="0 0 160 160">'
        f'<defs><linearGradient id="g" x1="0" y1="0" x2="1" y2="1">'
        f'<stop offset="0%" stop-color="#352651"/><stop offset="100%" stop-color="#1b2035"/>'
        f'</linearGradient></defs>'
        f'<rect width="160" height="160" rx="24" fill="url(#g)"/>'
        f'<text x="80" y="94" text-anchor="middle" fill="#e0d2ff" '
        f'font-family="sans-serif" font-size="48" font-weight="700">{initials}</text>'
        f'</svg>'
    )
    return "data:image/svg+xml;base64," + base64.b64encode(svg.encode("utf-8")).decode("ascii")


def choose_trainer(key, current=None, columns: int = 2):
    from html import escape

    profiles = trainer_profiles()
    names = [p["trainer"] for p in profiles]
    if not names:
        st.info("No trainers are available yet.")
        return None
    selected = st.session_state.get(key)
    if selected not in names or selected == current:
        selected = None

    cols_per_row = max(1, columns)
    for start in range(0, len(profiles), cols_per_row):
        row_profiles = profiles[start : start + cols_per_row]
        grid_cols = st.columns(cols_per_row)
        for idx, p in enumerate(row_profiles):
            name = p["trainer"]
            is_current = name == current
            active = selected == name
            blurb = _trainer_blurb(p)
            img_src = _trainer_image_src(name)

            with grid_cols[idx]:
                with st.container(border=True):
                    st.markdown(
                        f'<div style="display:flex;gap:14px;align-items:center;margin-bottom:10px;">'
                        f'<img src="{img_src}" alt="{escape(name)}" '
                        f'style="width:72px;height:72px;border-radius:50%;object-fit:cover;flex-shrink:0;'
                        f'box-shadow:0 0 0 3px {"#5EEAD4" if is_current else "#3A2D6B"};"/>'
                        f'<div>'
                        f'<div style="font-family:var(--display);font-size:1.35rem;font-weight:700;color:#F5F1FF;line-height:1.2;">'
                        f'{escape(name)}</div>'
                        f'<div style="font-size:.92rem;font-weight:600;color:#A78BFA;margin-top:2px;">'
                        f'{escape(p.get("program") or "Coaching program")}</div>'
                        + ('<span class="relay-chip relay-chip-done" style="margin-top:6px">Your coach</span>' if is_current else '')
                        + f'</div></div>'
                        f'<p style="color:#DCD3FA;font-size:.95rem;line-height:1.5;min-height:2.9rem;margin:0 0 12px;">'
                        f'{escape(blurb)}</p>',
                        unsafe_allow_html=True,
                    )
                    if is_current:
                        st.caption(f"You're training with {name} now.")
                    else:
                        if st.button(
                            f"Selected: {name}" if active else f"Switch to {name}" if current else f"Choose {name}",
                            key=f"{key}_card_{name}",
                            type="primary" if active else "secondary",
                            use_container_width=True,
                        ):
                            st.session_state[key] = name
                            st.rerun()
    return selected


def render_trainer_profile(trainer):
    from html import escape

    st.subheader("Your coaching program")
    p = next((p for p in trainer_profiles() if p['trainer'] == trainer), {})
    img_src = _trainer_image_src(trainer)
    upload_key = f"trainer_avatar_upload_{trainer}"

    with st.form("trainer_profile_form"):
        st.markdown(
            f'<div style="display:flex;gap:14px;align-items:center;margin-bottom:12px;">'
            f'<img src="{img_src}" alt="{escape(trainer)}" '
            f'style="width:72px;height:72px;border-radius:14px;object-fit:cover;border:1px solid #51416f;flex-shrink:0;"/>'
            f'<div><div style="font-weight:700;color:#f5f3ff;">Profile photo</div>'
            f'<div style="color:#aeb3cb;font-size:.85rem;">Shown on the trainer selection grid (PNG, JPG, WEBP · up to 2 MB).</div>'
            f'</div></div>',
            unsafe_allow_html=True,
        )
        avatar_file = st.file_uploader(
            "Upload profile photo",
            type=list(ALLOWED_AVATAR_EXTS),
            key=upload_key,
        )
        program = st.text_input("Program name", p.get('program') or "")
        specialties = st.text_input("Specialties", p.get('specialties') or "")
        description = st.text_area("Program description", p.get('description') or "")
        unique = st.text_area("What makes your program unique?", p.get('unique_approach') or "")
        if st.form_submit_button("Save profile", type="primary"):
            try:
                if avatar_file is not None:
                    _save_trainer_avatar(trainer, avatar_file)
            except ValueError as exc:
                st.error(str(exc))
                return
            with _feedback_conn() as conn:
                conn.execute("INSERT OR REPLACE INTO trainer_profiles VALUES (?, ?, ?, ?, ?)",
                             (trainer, program, specialties, description, unique))
            conn.close()
            st.success("Your profile is now visible to clients.")
            st.rerun()


def render_change_trainer(client, current):
    selected = choose_trainer(f"change_trainer_{client}", current)
    if not selected or selected == current:
        return
    st.info("Your new trainer will be able to view your workout and health data. Your previous trainer will lose access through the trainer dashboard. Existing feedback and AI chat history are retained; direct messages remain with the original conversation.")
    consent = st.checkbox("I agree to share my training data with this trainer.", key=f"consent_{client}_{selected}")
    if st.button("Confirm trainer change", type="primary", disabled=not consent):
        with _feedback_conn() as conn:
            result = conn.execute("""UPDATE users SET trainer = ? WHERE display_name = ? AND role = 'client'
                AND trainer = ? AND EXISTS (SELECT 1 FROM users WHERE display_name = ? AND role = 'trainer')""",
                (selected, client, current, selected))
        conn.close()
        if result.rowcount:
            st.session_state.pop(f"change_trainer_{client}", None)
            st.rerun()
        else:
            st.error("The trainer assignment changed or the trainer is unavailable. Reload and try again.")


def render_signup() -> None:
    pending = st.session_state.get("signup_pending")
    if pending:
        st.caption("Step 2 of 2")
        st.progress(1.0)
        st.subheader("Find your coach")
        coach = choose_trainer("signup_coach")
        consent = st.checkbox("I agree to share my workout and health data with my selected coach.")
        if st.button("Create account", type="primary", disabled=not (coach and consent)):
            with st.spinner("Creating your account..."):
                error = create_user(pending['username'], pending['name'], pending['password'], "client", coach, pending['garmin_key'])
            if error:
                st.error(error)
            else:
                name = " ".join(pending['name'].split())
                username = pending['username'].strip().lower()
                if pending['garmin_key']:
                    CLIENT_DBS[name] = garmin_db_path(username)
                st.session_state.pop("signup_pending", None)
                st.session_state.pop("signup_coach", None)
                _start_session({"username": username, "name": name, "role": "client"})
        if st.button("Back to account details"):
            st.session_state["signup_back"] = {k: pending[k] for k in ('name', 'username')}
            st.session_state.pop("signup_pending", None)
            st.session_state.pop("signup_coach", None)
            st.rerun()
        return
    role = st.radio("I am a", ["Client", "Trainer"], horizontal=True, key="signup_role").lower()
    back = st.session_state.get("signup_back", {})
    if role == "client":
        st.caption("Step 1 of 2")
        st.progress(0.5)
    with st.form("signup_form"):
        name = st.text_input("Full name", value=back.get('name', ''))
        username = st.text_input("Choose a username", value=back.get('username', ''))
        password = st.text_input("Password (8+ characters)", type="password")
        confirm = st.text_input("Confirm password", type="password")
        garmin_key, code = "", ""
        if role == "client":
            garmin_key = st.text_input("Garmin API code (optional)", type="password")
            st.caption("Optional. Your code is stored encrypted when your account is created.")
        else:
            code = st.text_input("Trainer sign-up code", type="password")
        submitted = st.form_submit_button("Continue to trainer selection" if role == "client" else "Create account", type="primary")
    if not submitted:
        return
    if password != confirm:
        st.error("Passwords don't match.")
    elif not name.strip() or not re.fullmatch(r"[a-z0-9_]{3,30}", username.strip().lower()) or len(password) < 8:
        st.error("Enter your name, a valid username (3-30 letters, numbers or underscores), and a password of at least 8 characters.")
    elif role == "client":
        st.session_state["signup_pending"] = dict(name=name, username=username, password=password, garmin_key=garmin_key.strip() or None)
        st.session_state.pop("signup_back", None)
        st.rerun()
    elif not hmac.compare_digest(code, TRAINER_SIGNUP_CODE):
        st.error("Invalid trainer sign-up code.")
    else:
        error = create_user(username, name, password, role)
        if error:
            st.error(error)
        else:
            _start_session({"username": username.strip().lower(), "name": " ".join(name.split()), "role": role})


# get workout data
def load_context(client: str, workout: dict) -> Optional[dict]:
    db_path = CLIENT_DBS.get(client)
    if not db_path:
        return None
    try:
        as_of = datetime.fromisoformat(workout["start_time_local"])
    except (TypeError, ValueError):
        as_of = None
    try:
        with _db_path_override(context_mod, db_path, "context"):
            return context_mod.get_athlete_context(as_of=as_of, db_path=db_path)
    except Exception:
        logging.exception("Could not load athlete context for %s", client)
        return None

# display workout data
def render_context(ctx: Optional[dict]) -> None:
    with st.expander("Training context (what the AI clone will see)"):
        if not ctx:
            st.caption("Training context isn't available for this workout.")
            return
        w7 = ctx.get("last_7_days") or {}
        w42 = ctx.get("last_42_days") or {}
        rec = ctx.get("recovery") or {}
        if "data" in rec and rec["data"] is None:
            st.caption(f"No sleep or recovery data was recorded for {rec.get('date', 'this day')}.")

        score = rec.get("sleep_score")
        hrv_note = {"below": "below normal", "within": "within normal",
                    "above": "above normal"}.get(rec.get("hrv_vs_normal"))
        hr_diff = rec.get("resting_hr_vs_avg")

        c = st.columns(6)
        c[0].metric("Last 7 days", f"{w7.get('sessions', '—')} sessions",
                    f"{w7.get('hours', '—')} h · load {w7.get('training_load', '—')}", delta_color="off")
        c[1].metric("Weekly avg (6 wk)", fmt_num(w42.get("weekly_avg_hours"), " h", 1),
                    f"load {w42.get('weekly_avg_load', '—')}", delta_color="off")
        c[2].metric("Load ratio", fmt_num(ctx.get("load_ratio"), digits=2))
        c[3].metric("Sleep", fmt_num(rec.get("sleep_hours"), " h", 1),
                    f"score {score:.0f}" if score is not None else None, delta_color="off")
        c[4].metric("HRV", fmt_num(rec.get("hrv_last_night"), " ms"), hrv_note, delta_color="off")
        c[5].metric("Resting HR", fmt_num(rec.get("resting_hr"), " bpm"),
                    f"{hr_diff:+.1f} vs 30-day avg" if hr_diff is not None else None, delta_color="off")

# format activity type
def pretty_type(t: Optional[str]) -> str:
    return (t or "unknown").replace("_", " ").title()

# format values
def fmt_duration(seconds) -> str:
    if not seconds:
        return "—"
    s = int(seconds)
    h, rem = divmod(s, 3600)
    m, sec = divmod(rem, 60)
    return f"{h}:{m:02d}:{sec:02d}" if h else f"{m}:{sec:02d}"
def fmt_num(v, suffix="", digits=0) -> str:
    return "—" if v is None else f"{v:.{digits}f}{suffix}"
def pace_or_speed(w: dict) -> Tuple[str, str]:
    d, t = w["distance_m"], w["moving_duration_s"]
    if not d or not t:
        return "Pace", "—"
    if w["activity_type"] in RUN_TYPES:
        pace = t / 60 / (d / 1000)
        return "Pace", f"{int(pace)}:{int((pace % 1) * 60):02d} /km"
    return "Avg Speed", f"{(d / 1000) / (t / 3600):.1f} km/h"

# display workout data 
def render_workout_stats(w: dict) -> None:
    st.markdown(f"**{pretty_type(w['activity_type'])}** · {(w['start_time_local'] or '')[:16]}")
    pace_label, pace_val = pace_or_speed(w)
    c = st.columns(6)
    c[0].metric("Distance", fmt_num((w["distance_m"] or 0) / 1000 if w["distance_m"] else None, " km", 2))
    c[1].metric("Duration", fmt_duration(w["moving_duration_s"]))
    c[2].metric(pace_label, pace_val)
    c[3].metric("Avg / Max HR", f"{fmt_num(w['avg_hr'])} / {fmt_num(w['max_hr'])}")
    c[4].metric("Training Load", fmt_num(w["training_load"]))
    c[5].metric("Aerobic TE", fmt_num(w["aerobic_te"], digits=1))

# Presentation-only styling. No changes to storage or coaching logic.
def apply_relay_theme():
    ui.apply_theme()

def relay_hero(label, title, subtitle):
    from html import escape
    st.markdown(f'<div class="relay-hero"><div class="relay-eyebrow">{escape(label)}</div><h1>{escape(title)}</h1><p>{escape(subtitle)}</p></div>', unsafe_allow_html=True)

# main page once logged in
def main():
    st.set_page_config(page_title="Relay!", page_icon="🏃", layout="wide")
    apply_relay_theme()
    seed_users(PEOPLE)
    # add clients who connected their own garmin code
    load_client_dbs()

    user = st.session_state.get("user")
    if not user:
        render_login()
        return

    if user["role"] == "client":
        trainer = next((t for t, clist in get_roster().items() if user["name"] in clist), None)
        status, syncing = sync_status(user["name"])
        ui.sidebar_profile(user["name"], trainer, "client", status, syncing)
        st.sidebar.write("")
        if trainer is None:
            st.error("Your account isn't assigned to a coach yet.")
        else:
            render_client_portal(user["name"], trainer)
    else:
        ui.sidebar_profile(user["name"], None, "trainer", None, False)
        st.sidebar.markdown("---")
        render_trainer_dashboard(user["name"], get_roster())

    st.sidebar.markdown("---")
    if st.sidebar.button("Log out", icon=":material/logout:"):
        del st.session_state["user"]
        st.session_state.pop("sync_msg", None)
        st.rerun()

# display recent data
FEED_PAGE = 10
RANGES = {"30 days": 30, "90 days": 90, "6 months": 182, "1 year": 365, "All time": None}

# workout data to show
def _workout_summary(w: dict) -> str:
    parts = []
    if w["distance_m"]:
        parts.append(f"{w['distance_m'] / 1000:.2f} km")
    if w["moving_duration_s"]:
        parts.append(fmt_duration(w["moving_duration_s"]))
    if w["avg_hr"] is not None:
        parts.append(f"{w['avg_hr']:.0f} bpm avg")
    if w["training_load"] is not None:
        parts.append(f"load {w['training_load']:.0f}")
    return " · ".join(parts)

# extend feedback shown
def _more_feedback(limit_key: str, limit: int) -> None:
    st.session_state[limit_key] = limit + FEED_PAGE

# display table showing completed feedback
def _render_feedback_feed(client: str, db_path: str) -> None:
    sent = [f for f in get_feedback_map(client).values() if f["status"] == "Approved"]
    if not sent:
        ui.html(f'<div class="relay-empty">{ui.icon("forum", 32)}<strong>No feedback yet</strong>'
                'Your coach\'s notes on each workout will collect here.</div>')
        return
    sent.sort(key=lambda f: f["updated_at"], reverse=True)
    by_id = {w["activity_id"]: w for w in get_workouts(db_path, limit=None)}

    types = sorted({pretty_type(by_id[f["activity_id"]]["activity_type"]) for f in sent if f["activity_id"] in by_id})
    if len(types) > 1:
        pick = _choice("Activity", ["All"] + types, f"feed_type_{client}", "All")
        if pick != "All":
            sent = [f for f in sent if f["activity_id"] in by_id
                    and pretty_type(by_id[f["activity_id"]]["activity_type"]) == pick]

    limit_key = f"feed_limit_{client}"
    limit = st.session_state.get(limit_key, FEED_PAGE)
    for f in sent[:limit]:
        w = by_id.get(f["activity_id"])
        head = ""
        if w:
            head = (f'<div class="relay-row" style="padding:0 0 14px">{ui.sport_badge(w["activity_type"], 40)}'
                    f'<div class="relay-row-main"><strong>{escape_html(pretty_type(w["activity_type"]))} · '
                    f'{escape_html(ui.nice_date(w["start_time_local"]))}</strong>'
                    f'<span>{escape_html(_workout_summary(w))}</span></div></div>')
        ui.html(ui.message_card(head + ui.coaching_body(f["final_text"]), f["trainer"],
                                f"Sent {ui.nice_date(f['updated_at'])}", "coach"))
    if len(sent) > limit:
        st.button("Load more", key=f"feed_more_{client}", on_click=_more_feedback, args=(limit_key, limit))

# organize history related data
def _history_frame(workouts: List[dict]) -> pd.DataFrame:
    df = pd.DataFrame(workouts)
    df["date"] = pd.to_datetime(df["start_time_local"], errors="coerce")
    df = df.dropna(subset=["date"])
    df["type"] = df["activity_type"].apply(lambda t: pretty_type(t if isinstance(t, str) else None))
    df["distance_km"] = df["distance_m"] / 1000
    df["duration_min"] = df["moving_duration_s"] / 60
    return df.sort_values("date")

# display client history
def _render_client_history(client: str, db_path: str) -> None:
    workouts = get_workouts(db_path, limit=None)
    if not workouts:
        st.info("No workout history yet.")
        return
    df = _history_frame(workouts)

    c1, c2 = st.columns([1, 2], vertical_alignment="bottom")
    pick = c1.selectbox("Activity", ["All activities"] + sorted(df["type"].unique()), key=f"hist_type_{client}")
    with c2:
        span = _choice("Period", list(RANGES), f"hist_range_{client}", "90 days")

    if pick != "All activities":
        df = df[df["type"] == pick]
    days = RANGES[span]
    if days:
        df = df[df["date"] >= pd.Timestamp.now().normalize() - pd.Timedelta(days=days)]
    if df.empty:
        st.info("No workouts in this period.")
        return

    st.write("")
    ui.tiles([
        ui.stat_tile("Workouts", f"{len(df)}", icon_name="event_available", color="#A78BFA"),
        ui.stat_tile("Distance", f"{df['distance_km'].sum():,.1f} km", icon_name="straighten", color="#7DD3FC"),
        ui.stat_tile("Time", f"{df['duration_min'].sum() / 60:,.1f} h", icon_name="timer", color="#5EEAD4"),
        ui.stat_tile("Total load", f"{df['training_load'].sum():,.0f}", icon_name="local_fire_department", color="#FB923C"),
    ], 4)

    weekly = df.set_index("date").resample("W")[["distance_km", "training_load"]].sum()
    st.write("")
    left, right = st.columns(2)
    with left:
        with st.container(border=True):
            ui.section("Weekly distance", "km")
            relay_chart(weekly["distance_km"], "km", color="#7DD3FC")
    with right:
        with st.container(border=True):
            ui.section("Weekly training load")
            relay_chart(weekly["training_load"], "Load", color="#FB923C")

    hr = df.set_index("date")["avg_hr"].dropna()
    if not hr.empty:
        with st.container(border=True):
            ui.section("Average heart rate per workout", "bpm")
            relay_chart(hr, "bpm", color="#FB7185", bars=False)

    if pick != "All activities":
        valid = df[(df["distance_km"] > 0) & (df["duration_min"] > 0)].set_index("date")
        if not valid.empty:
            with st.container(border=True):
                if df["activity_type"].isin(RUN_TYPES).all():
                    ui.section("Pace", "min/km · lower is faster")
                    relay_chart(valid["duration_min"] / valid["distance_km"], "min/km", color="#A78BFA", bars=False)
                else:
                    ui.section("Average speed", "km/h")
                    relay_chart(valid["distance_km"] / (valid["duration_min"] / 60), "km/h", color="#A78BFA", bars=False)

def relay_chart(series, label, color="#A78BFA", bars=True, height=220):
    """Altair chart in the Relay! palette. Hovering highlights a bar or point and shows its value."""
    import altair as alt

    frame = series.rename("value").reset_index()
    frame.columns = ["date", "value"]
    frame["date"] = pd.to_datetime(frame["date"], errors="coerce")
    frame["value"] = pd.to_numeric(frame["value"], errors="coerce")
    frame = frame.dropna(subset=["date", "value"]).sort_values("date")
    if frame.empty:
        st.info("Not enough data to display this chart.")
        return

    axis = dict(labelColor=ui.MUTED, titleColor=ui.MUTED, domain=False, ticks=False, labelPadding=8)
    hover = alt.selection_point(on="pointerover", nearest=True, empty=False, clear="pointerout")
    base = alt.Chart(frame).encode(
        x=alt.X("date:T", title=None, axis=alt.Axis(format="%b %d", tickCount=5, labelAngle=0, grid=False, **axis)),
        y=alt.Y("value:Q", title=None, axis=alt.Axis(grid=True, gridColor=ui.LINE, gridOpacity=.6,
                                                     gridDash=[3, 4], tickCount=4, **axis)),
        tooltip=[alt.Tooltip("date:T", title="Date", format="%a %b %d, %Y"),
                 alt.Tooltip("value:Q", title=label, format=",.1f")],
    )
    if bars:
        bar_hover = alt.selection_point(on="pointerover", clear="pointerout", empty=False)
        chart = base.mark_bar(color=color, size=14, cornerRadiusTopLeft=5, cornerRadiusTopRight=5).encode(
            opacity=alt.condition(bar_hover, alt.value(1), alt.value(.85))).add_params(bar_hover)
    else:
        area = base.mark_area(line=False, color=alt.Gradient(
            gradient="linear", x1=1, x2=1, y1=1, y2=0,
            stops=[alt.GradientStop(color="#00000000", offset=0), alt.GradientStop(color=color + "55", offset=1)]))
        line = base.mark_line(color=color, strokeWidth=2.5, interpolate="monotone")
        points = base.mark_point(filled=True, color=color, stroke=ui.INK, strokeWidth=2).encode(
            size=alt.condition(hover, alt.value(140), alt.value(36))).add_params(hover)
        chart = area + line + points
    chart = (chart.properties(height=height, background="transparent")
             .configure_view(stroke=None, fill="transparent")
             .configure_axis(labelFont="sans-serif", labelFontSize=11))
    st.altair_chart(chart, use_container_width=True, theme=None)


def relay_dashboard_activity(db_path):
    df = _history_frame(get_workouts(db_path, limit=None))
    if df.empty:
        return
    end = df["date"].max().normalize()
    start = end - pd.Timedelta(days=27)
    recent = df[df["date"] >= start]
    st.write("")
    left, right = st.columns([3, 2])
    with left:
        with st.container(border=True):
            ui.section("Last four weeks", f"minutes per day through {end:%b} {end.day}")
            daily = recent.set_index("date")["duration_min"].resample("D").sum().reindex(pd.date_range(start, end), fill_value=0)
            relay_chart(daily, "Minutes", height=190)
    with right:
        with st.container(border=True):
            ui.section("Recent sessions")
            rows = "".join(
                f'<div class="relay-row" style="padding:10px 0">{ui.sport_badge(w["activity_type"], 36)}'
                f'<div class="relay-row-main"><strong>{escape_html(pretty_type(w["activity_type"]))}</strong>'
                f'<span>{escape_html(ui.nice_date(w["start_time_local"]))} · {escape_html(_workout_summary(w))}</span></div></div>'
                for w in get_workouts(db_path, limit=4))
            ui.html(rows)


# page for connecting, replacing or removing a garmin code
def render_garmin_connection(client_name: str) -> None:
    flash = st.session_state.pop("garmin_flash", None)
    if flash:
        st.success(flash)

    own_key = has_own_garmin_key(client_name)
    if own_key:
        state = ("check_circle", "#34D399", "Connected", "Your own Garmin account syncs each time you log in.")
    elif CLIENT_DBS.get(client_name):
        state = ("link", "#FBBF24", "Using the demo account", "Your workouts come from the app's default Garmin account.")
    else:
        state = ("link_off", "#FB7185", "Not connected", "Add your Garmin API code below to see your workouts here.")
    latest = get_workouts(CLIENT_DBS[client_name], limit=1) if CLIENT_DBS.get(client_name) else []
    last = (f"Latest workout: {ui.nice_date(latest[0]['start_time_local'], with_time=True)}" if latest else "")
    ui.html(f'<div class="relay-msg" style="display:flex;gap:16px;align-items:center;border-left:4px solid {state[1]}">'
            f'{ui.icon(state[0], 34, state[1])}<div><strong style="font-size:1.15rem">{state[2]}</strong>'
            f'<div style="color:var(--muted)">{state[3]}</div>'
            f'{f"<div style=color:var(--muted);font-size:.85rem;margin-top:4px>{last}</div>" if last else ""}</div></div>')
    with st.expander("Where do I find my Garmin API code?"):
        st.markdown("1. Log in at **connect.garmin.com** and open **Settings → Personal API Key**.\n"
                    "2. Create a key and copy it right away. Garmin only shows it once.\n"
                    "3. Paste it below. It's stored encrypted and only used to sync your data.")

    with st.form(f"garmin_form_{client_name}", clear_on_submit=True):
        key = st.text_input("Garmin API code", type="password")
        submitted = st.form_submit_button("Replace code" if own_key else "Connect Garmin", type="primary")
    if own_key:
        st.caption("Replacing your code downloads your Garmin data again from scratch.")
    else:
        st.caption("Your code is stored encrypted and only used to sync your Garmin data.")
    if submitted:
        if not key.strip():
            st.error("Enter your Garmin API code.")
        else:
            with st.spinner("Connecting to Garmin..."):
                error = connect_garmin(client_name, key.strip())
            if error:
                st.error(error)
            else:
                st.session_state["garmin_flash"] = "Connected! Your workouts are syncing in the background."
                st.rerun()

    if own_key:
        st.button("Sync now", icon=":material/sync:", key=f"sync_now_{client_name}", on_click=start_background_sync, args=(client_name,))
        with st.expander("Disconnect Garmin"):
            st.write("This removes your saved code and deletes your synced Garmin data from this app. "
                     "Your coach's past feedback stays.")
            if st.button("Disconnect and delete my Garmin data", key=f"disconnect_{client_name}"):
                error = disconnect_garmin(client_name)
                if error:
                    st.error(error)
                else:
                    st.session_state["garmin_flash"] = "Garmin disconnected and your synced data was removed."
                    st.rerun()

# thresholds for the load ratio (training load of the last 7 days compared with your usual week)
LOAD_LOW = 0.8
LOAD_HIGH = 1.3
LOAD_VERY_HIGH = 1.5

# turn the load ratio and recovery data into plain advice on resting or training
def readiness_advice(ctx: Optional[dict]) -> dict:
    if not ctx:
        return {"level": "unknown", "icon": "⚪", "color": "gray", "headline": "We couldn't load your training data",
                "advice": "Try again in a moment, or check that your Garmin account is connected.", "reasons": []}
    ratio = ctx.get("load_ratio")
    if ratio is None:
        return {"level": "unknown", "icon": "⚪", "color": "gray", "headline": "Not enough training history yet",
                "advice": "After a few weeks of workouts, we can compare your recent load with your usual "
                          "and suggest when to rest or push.", "reasons": []}
    week = ctx.get("last_7_days") or {}
    usual = (ctx.get("last_42_days") or {}).get("weekly_avg_load")
    reasons = [f"Your training load over the last 7 days is {week.get('training_load', '—')}, compared with your "
               f"usual {usual if usual is not None else '—'} per week (ratio {ratio:.2f})."]
    if ratio < LOAD_LOW:
        level = "build"
    elif ratio <= LOAD_HIGH:
        level = "steady"
    elif ratio <= LOAD_VERY_HIGH:
        level = "ease"
    else:
        level = "rest"

    rec = ctx.get("recovery") or {}
    flags = []
    if rec.get("sleep_hours") is not None and rec["sleep_hours"] < 6:
        flags.append(f"You slept {rec['sleep_hours']:.1f} hours last night.")
    if rec.get("hrv_vs_normal") == "below":
        flags.append("Your HRV is below your normal range.")
    if rec.get("resting_hr_vs_avg") is not None and rec["resting_hr_vs_avg"] >= 5:
        flags.append(f"Your resting heart rate is {rec['resting_hr_vs_avg']:.0f} bpm above your 30-day average.")
    if rec.get("body_battery_peak") is not None and rec["body_battery_peak"] < 50:
        flags.append(f"Your Body Battery only reached {rec['body_battery_peak']:.0f}.")
    reasons += flags
    if len(flags) >= 2:
        level = {"build": "steady", "steady": "ease", "ease": "rest", "rest": "rest"}[level]

    icon, color, headline, advice = {
        "build": ("🔵", "blue", "Room to build",
                  "Your load is lower than usual. If you feel good, you can add a normal session or two."),
        "steady": ("🟢", "green", "Stick to your routine",
                   "Your load is in line with your usual training. Keep following your plan and your coach's advice."),
        "ease": ("🟡", "orange", "Ease off a little",
                 "Your recent load is higher than usual, or your recovery signals are off. Keep your next "
                 "sessions easy and focus on sleep, food and recovery."),
        "rest": ("🔴", "red", "Prioritize rest",
                 "Your load is much higher than usual, or several recovery signals are off. Take a rest day or "
                 "very light activity, and check in with your coach before any hard session."),
    }[level]
    if len(flags) == 1 and level in ("build", "steady"):
        advice += " One recovery signal is off, so keep today's session light."
    return {"level": level, "icon": icon, "color": color, "headline": headline, "advice": advice, "reasons": reasons}

# get a client's training context for today
def current_context(client: str) -> Optional[dict]:
    return load_context(client, {"start_time_local": None})

# ---------------------------------------------------------------------------
# Client pages
# ---------------------------------------------------------------------------
CLIENT_PAGES = {
    "Summary": "space_dashboard",
    "Latest Workout": "directions_run",
    "Coach Feedback": "forum",
    "History": "monitoring",
    "AI Coach Chat": "auto_awesome",
    "Message Trainer": "chat",
    "Connect Garmin": "watch",
    "Change Trainer": "swap_horiz",
}


def _go_to(client_name: str, page: str) -> None:
    st.session_state[f"client_view_{client_name}"] = page


def _choice(label: str, options: list, key: str, default):
    """Pill-style single choice (segmented control on newer Streamlit, radio otherwise)."""
    if hasattr(st, "segmented_control"):
        value = st.segmented_control(label, options, default=default, key=key, label_visibility="collapsed")
        return value or default
    return st.radio(label, options, index=options.index(default), horizontal=True, key=key,
                    label_visibility="collapsed")


def _coach_recommendations(client_name: str, by_id: dict, feedback: dict) -> list:
    """Everything the coach has recommended: workout feedback and updates published in the AI chat."""
    recs = []
    for f in feedback.values():
        if f["status"] != "Approved":
            continue
        w = by_id.get(f["activity_id"])
        about = (f"About your {pretty_type(w['activity_type']).lower()} on "
                 f"{ui.nice_date(w['start_time_local'])}") if w else ""
        recs.append({"when": datetime.fromisoformat(f["updated_at"]), "text": f["final_text"],
                     "trainer": f["trainer"], "about": about})
    try:
        for e in coach_store.list_client(client_name):
            if e["edited_answer"]:
                recs.append({"when": datetime.fromisoformat(e["edited_at"]).astimezone().replace(tzinfo=None),
                             "text": e["edited_answer"], "trainer": e["edited_by"],
                             "about": f"Reply to your question: “{e['question'][:80]}”"})
    except Exception:
        logging.exception("Could not load trainer updates for %s", client_name)
    recs.sort(key=lambda r: r["when"], reverse=True)
    return recs


def _plain_preview(text: str, n: int = 90) -> str:
    p = ui.parse_coaching(text)
    body = p["recommendation"] if p else text
    body = re.sub(r"[*_`#>\[\]]", "", " ".join(body.split()))
    return body if len(body) <= n else body[:n].rsplit(" ", 1)[0] + "…"


# page that sums up recent training and what the coach recommends
def render_summary(client_name: str, trainer_name: str, db_path: Optional[str]) -> None:
    if not db_path:
        ui.html(f'<div class="relay-empty">{ui.icon("watch", 36)}<strong>Connect Garmin to see your summary</strong>'
                'Your workouts, training load and coach feedback will show up here.</div>')
        st.button("Connect Garmin", type="primary", on_click=_go_to, args=(client_name, "Connect Garmin"))
        return
    workouts = get_workouts(db_path, limit=None)
    if not workouts:
        st.info("No workouts synced yet. Once your data is synced, your summary will show up here.")
        return
    df = _history_frame(workouts)
    by_id = {w["activity_id"]: w for w in workouts}
    feedback = get_feedback_map(client_name)
    recs = _coach_recommendations(client_name, by_id, feedback)
    reviewed_ids = {f["activity_id"] for f in feedback.values() if f["status"] == "Approved"}

    # 1. Rest or train: the most time-sensitive question, so it leads
    ctx = current_context(client_name)
    advice = readiness_advice(ctx)
    ui.section("Rest or train today?")
    ui.html(ui.readiness_card(advice, (ctx or {}).get("load_ratio")))
    ui.html('<p class="relay-fineprint">Automatic guidance from your recent training load, not medical advice. '
            'If your coach says something different, follow your coach. If you feel unwell or have pain, stop and check in.</p>')

    # 2. Latest word from the coach
    ui.section(f"Your next step from {trainer_name}")
    if recs:
        top = recs[0]
        about = top["about"]
        if workouts[0]["activity_id"] not in reviewed_ids:
            about += (" · " if about else "") + "Your latest workout hasn't been reviewed yet."
        ui.html(ui.message_card(ui.coaching_body(top["text"]), top["trainer"],
                                ui.relative_day(top["when"]), "coach", about))
    else:
        ui.html(f'<div class="relay-empty">{ui.icon("forum", 32)}<strong>No recommendations yet</strong>'
                f'{escape_html(trainer_name)} will send next steps after reviewing your first workout.</div>')

    # 3. Training at a glance, with a daily sparkline in each tile
    left, right = st.columns([3, 2], vertical_alignment="bottom")
    with left:
        ui.section("Training at a glance")
    with right:
        span = _choice("Period", ["Last 7 days", "Last 30 days"], f"summary_span_{client_name}", "Last 7 days")
    days = 7 if span == "Last 7 days" else 30
    today = pd.Timestamp.now().normalize()
    start = today - pd.Timedelta(days=days - 1)
    now_df = df[(df["date"] >= start) & (df["date"] < today + pd.Timedelta(days=1))]
    before_df = df[(df["date"] >= start - pd.Timedelta(days=days)) & (df["date"] < start)]

    def totals(d):
        load = d["training_load"].sum() if d["training_load"].notna().any() else None
        return len(d), d["distance_km"].sum(), d["duration_min"].sum() / 60, load
    now_t, before_t = totals(now_df), totals(before_df)

    day_index = pd.date_range(start, today)
    labels = [f"{d:%a %b} {d.day}" for d in day_index]
    daily = now_df.set_index(now_df["date"].dt.normalize())

    def per_day(col=None, agg="sum", scale=1.0):
        if daily.empty:
            return [0] * len(day_index)
        g = daily.groupby(level=0)
        series = g.size() if col is None else g[col].sum()
        return list((series.reindex(day_index, fill_value=0) * scale).values)

    def sign(x):
        return 1 if x > 0 else -1 if x < 0 else 0

    cmp = f"vs previous {days} days"
    items = [
        ui.stat_tile("Workouts", f"{now_t[0]}", f"{now_t[0] - before_t[0]:+d} {cmp}", sign(now_t[0] - before_t[0]),
                     ui.spark(per_day(), "#A78BFA", labels), "event_available", "#A78BFA"),
        ui.stat_tile("Distance", f"{now_t[1]:.1f} km", f"{now_t[1] - before_t[1]:+.1f} km", sign(now_t[1] - before_t[1]),
                     ui.spark(per_day("distance_km"), "#7DD3FC", labels, " km"), "straighten", "#7DD3FC"),
        ui.stat_tile("Time", f"{now_t[2]:.1f} h", f"{now_t[2] - before_t[2]:+.1f} h", sign(now_t[2] - before_t[2]),
                     ui.spark(per_day("duration_min", scale=1 / 60), "#5EEAD4", labels, " h"), "timer", "#5EEAD4"),
    ]
    if now_t[3] is None:
        items.append(ui.stat_tile("Training load", "—", None, 0, "", "local_fire_department", "#FB923C"))
    else:
        diff = now_t[3] - (before_t[3] or 0)
        items.append(ui.stat_tile("Training load", f"{now_t[3]:.0f}", f"{diff:+.0f}", sign(diff),
                                  ui.spark(per_day("training_load"), "#FB923C", labels), "local_fire_department", "#FB923C"))
    ui.tiles(items, 4)
    if now_df.empty:
        st.caption(f"No workouts recorded in the last {days} days.")

    # 4. Recent workouts
    ui.section("Recent workouts", f"{sum(w['activity_id'] in reviewed_ids for w in workouts[:5])} of the last 5 reviewed")
    rows = "".join(ui.workout_row(w, _workout_summary(w), w["activity_id"] in reviewed_ids,
                                  pretty_type(w["activity_type"])) for w in workouts[:5])
    ui.html(f'<div class="relay-list">{rows}</div>')
    st.write("")
    st.button("See all in History", icon=":material/monitoring:", on_click=_go_to, args=(client_name, "History"),
              key=f"summary_to_history_{client_name}")

    # 5. Earlier recommendations, collapsed so the page stays short
    if len(recs) > 1:
        ui.section(f"Earlier from {trainer_name}")
        for r in recs[1:5]:
            with st.expander(f"**{r['when']:%b} {r['when'].day}** · {_plain_preview(r['text'])}"):
                ui.html(ui.coaching_body(r["text"]))
                if r["about"]:
                    st.caption(r["about"])
        st.button("All coach feedback", icon=":material/forum:", on_click=_go_to,
                  args=(client_name, "Coach Feedback"), key=f"summary_to_feedback_{client_name}")


def escape_html(text) -> str:
    from html import escape
    return escape(str(text))


def render_latest_workout(client_name: str, trainer_name: str, db_path: Optional[str]) -> None:
    latest_list = get_workouts(db_path, limit=1) if db_path else []
    if not latest_list:
        st.info("No workouts synced yet. Once your data is synced, it will show up here.")
        return
    w = latest_list[0]
    when = w["start_time_local"]
    ui.html(f'<div class="relay-hero-workout">{ui.sport_badge(w["activity_type"], 68)}<div>'
            f'<h2>{escape_html(pretty_type(w["activity_type"]))}</h2>'
            f'<p>{escape_html(ui.nice_date(when, with_time=True))} · {escape_html(ui.relative_day(when))}</p></div></div>')
    pace_label, pace_val = pace_or_speed(w)
    _, color = ui.sport_style(w["activity_type"])
    ui.tiles([
        ui.stat_tile("Distance", fmt_num(w["distance_m"] / 1000 if w["distance_m"] else None, " km", 2), icon_name="straighten", color=color),
        ui.stat_tile("Duration", fmt_duration(w["moving_duration_s"]), icon_name="timer", color=color),
        ui.stat_tile(pace_label, pace_val, icon_name="speed", color=color),
        ui.stat_tile("Avg / max HR", f"{fmt_num(w['avg_hr'])} / {fmt_num(w['max_hr'])}", icon_name="favorite", color="#FB7185"),
        ui.stat_tile("Training load", fmt_num(w["training_load"]), icon_name="local_fire_department", color="#FB923C"),
        ui.stat_tile("Aerobic effect", fmt_num(w["aerobic_te"], digits=1), icon_name="trending_up", color="#5EEAD4"),
    ], 6)

    ui.section(f"What {trainer_name} thinks")
    fb = get_feedback(client_name, w["activity_id"])
    if fb and fb["status"] == "Approved":
        ui.html(ui.message_card(ui.coaching_body(fb["final_text"]), fb["trainer"],
                                ui.nice_date(fb["updated_at"], with_time=True), "coach"))
    else:
        ui.html(f'<div class="relay-empty">{ui.icon("hourglass_top", 32)}<strong>Waiting for {escape_html(trainer_name)}</strong>'
                'Feedback on this workout will appear here once it has been reviewed.</div>')
        st.write("")
        st.button(f"Message {trainer_name}", icon=":material/chat:", on_click=_go_to,
                  args=(client_name, "Message Trainer"), key=f"latest_msg_{client_name}")
    relay_dashboard_activity(db_path)


# display client portal
def render_client_portal(client_name: str, trainer_name: str):
    nav_key = f"client_view_{client_name}"
    if st.session_state.get(nav_key) not in CLIENT_PAGES:
        st.session_state[nav_key] = "Summary"
    view = st.sidebar.radio(
        "Navigation", list(CLIENT_PAGES), key=nav_key, label_visibility="collapsed",
        format_func=lambda v: f":material/{CLIENT_PAGES[v]}: {v}",
    )
    chip = ui.coach_chip(trainer_name, _trainer_image_src(trainer_name) if _trainer_avatar_file(trainer_name) else None)
    today = datetime.now()
    headers = {
        "Summary": (f"Welcome back, {client_name}.", f"{today:%A, %B} {today.day}. Here's where your training stands."),
        "Latest Workout": ("Your latest workout", "The most recent session from your Garmin."),
        "Coach Feedback": ("Coach feedback", f"Every note {trainer_name} has sent about your workouts."),
        "History": ("Training history", "Your activity, distance and training load over time."),
        "AI Coach Chat": ("AI coach", f"Ask about training and recovery. {trainer_name} can review and update any answer."),
        "Message Trainer": (f"Messages with {trainer_name}", "A direct line to your coach."),
        "Connect Garmin": ("Connect Garmin", "Link your Garmin account so your workouts sync automatically."),
        "Change Trainer": ("Change coach", f"You're currently coached by {trainer_name}."),
    }
    title, subtitle = headers[view]
    ui.page_header(title, subtitle, chip if view in ("Summary", "Coach Feedback", "AI Coach Chat") else "")
    db_path = CLIENT_DBS.get(client_name)

    if view == "Change Trainer":
        render_change_trainer(client_name, trainer_name)
    elif view == "Summary":
        render_summary(client_name, trainer_name, db_path)
    elif view == "Latest Workout":
        render_latest_workout(client_name, trainer_name, db_path)
    elif view == "Coach Feedback":
        if db_path:
            _render_feedback_feed(client_name, db_path)
        else:
            st.info("Workout feedback will appear here once workout data is connected.")
    elif view == "History":
        if db_path:
            _render_client_history(client_name, db_path)
        else:
            st.info("Workout history will appear here once workout data is connected.")
    elif view == "AI Coach Chat":
        render_ai_coach_chat(client_name, db_path)
    elif view == "Message Trainer":
        render_direct_messages(trainer_name, client_name, client_name)
    elif view == "Connect Garmin":
        render_garmin_connection(client_name)

# RAG integration: lazily load the embedding model and FAISS index once.
@st.cache_resource(show_spinner="Loading AI coaching knowledge base...")
def _rag_engine():
    import sys
    rag_root = APP_DIR.parent.parent / "fitness_rag_starter"
    if not (rag_root / "rag_service.py").is_file():
        raise FileNotFoundError(f"RAG service missing at {rag_root / 'rag_service.py'}")
    if str(rag_root) not in sys.path:
        sys.path.insert(0, str(rag_root))
    from rag_service import FitnessRAG
    return FitnessRAG()


def _show_sources(sources):
    if sources:
        with st.expander("Research sources"):
            seen = set()
            for src in sources:
                identity = (src.get("title"), src.get("url"))
                if identity in seen:
                    continue
                seen.add(identity)
                title = src.get("title", "Research")
                url = src.get("url", "")
                if url.startswith(("https://", "http://")):
                    st.markdown(f"- [{title}]({url})")
                else:
                    st.write(title)


AI_STARTERS = [
    "What should my next workout be?",
    "Am I recovering well enough?",
    "How do I build endurance safely?",
]


def _ask_starter(client_name: str, question: str) -> None:
    st.session_state[f"ai_prefill_{client_name}"] = question


def render_ai_coach_chat(client_name: str, db_path: Optional[str]):
    if not db_path:
        st.warning("Connect Garmin first so the AI coach can see your training.")
        return
    # Persist conversations in SQLite, not only Streamlit session state.
    exchanges = coach_store.list_client(client_name)
    unseen = coach_store.unseen_count(client_name)
    if unseen:
        st.success(f"{unseen} new update(s) from your coach below.", icon=":material/notifications_active:")
    trainer = next((t for t, clients in get_roster().items() if client_name in clients), None)

    if not exchanges:
        ui.html(f'<div class="relay-empty">{ui.icon("auto_awesome", 36)}<strong>Ask your first question</strong>'
                'Answers use your Garmin data and sports-science research. Try one of these:</div>')
    for item in exchanges:
        ui.html(ui.bubble(item["question"], True, "You", ui.nice_date(item["created_at"], with_time=True)))
        ui.html(ui.message_card(ui.coaching_body(item["ai_answer"]), "Relay! AI coach", "", "ai"))
        used = json.loads(item.get("examples_json") or "[]")
        if used:
            # count only: corrections can come from this coach's other clients, so their questions stay private
            st.caption(f"Shaped by {len(used)} of your coach's past corrections.")
        _show_sources(json.loads(item["sources_json"]))
        if item["edited_answer"]:
            ui.html(ui.message_card(ui.coaching_body(item["edited_answer"]), item["edited_by"] or "Your coach",
                                    f"Updated {ui.nice_date(item['edited_at'])}", "coach",
                                    "Your coach reviewed the answer above and sent this update."))
        st.write("")
    if unseen:
        coach_store.mark_seen(client_name)
    _watch_for_trainer_updates(client_name)

    # one-tap starter questions
    starters = st.container(key=f"relay-starters-{client_name}")
    cols = starters.columns(len(AI_STARTERS))
    for col, q in zip(cols, AI_STARTERS):
        col.button(q, key=f"starter_{client_name}_{q}", on_click=_ask_starter, args=(client_name, q),
                   use_container_width=True)

    typed = st.chat_input("Ask about workouts, recovery, or training…", key=f"ai_chat_input_{client_name}")
    question = typed or st.session_state.pop(f"ai_prefill_{client_name}", None)
    if not question:
        return
    ui.html(ui.bubble(question, True, "You", "just now"))
    with st.spinner("Reading your training data and the research…"):
        try:
            engine = _rag_engine()
            from rag_service import athlete_context_for_db
            athlete = athlete_context_for_db(db_path, context_mod)
            history = []
            for e in exchanges[-3:]:
                history.extend([{'role':'user','content':e['question']},
                                {'role':'assistant','content':e['edited_answer'] or e['ai_answer']}])
            approved = coach_store.notes(trainer, approved_only=True) if trainer else []
            past_corrections = coach_store.corrections(trainer) if trainer else []
            result = engine.answer(question, athlete, history=history,
                                   trainer_notes=approved, corrections=past_corrections)
            coach_store.add(client_name, trainer or '', question, result['answer'], result['sources'],
                            examples=result.get('corrections_used'))
        except Exception as exc:
            logging.exception("AI coach failed for %s", client_name)
            st.error("The AI coach isn't available right now, so your question wasn't saved. Try again in a minute.")
            st.caption(f"Technical details: {type(exc).__name__}: {exc}")
            return
    st.rerun()


def trainer_panel_label(title, subtitle, human=False):
    from html import escape
    color = "#79e3cf" if human else "#c6aaff"
    background = "#183331" if human else "#302443"
    st.markdown(f'<div style="background:{background};border-left:3px solid {color};border-radius:10px;padding:12px 15px;margin-bottom:8px"><strong style="color:{color}">{escape(title)}</strong><div style="color:#d1cce4;font-size:.85rem;margin-top:4px">{escape(subtitle)}</div></div>', unsafe_allow_html=True)


def render_ai_review(trainer_name, client_name):
    scores = coach_store.edit_scores(trainer_name)
    if scores:
        df = pd.DataFrame(scores)
        df["used_corrections"] = df["examples_json"].fillna("[]").map(lambda s: s != "[]")
        with st.expander("📈 How well the AI matches your coaching", expanded=False):
            c1, c2, c3 = st.columns(3)
            c1.metric("Answers reviewed", len(df))
            c2.metric("Avg. match", f"{df['edit_score'].mean():.0%}")
            learned = df[df["used_corrections"]]["edit_score"]
            c3.metric("Match when learning from you",
                      f"{learned.mean():.0%}" if len(learned) else "–")
            st.line_chart(df.set_index("edited_at")["edit_score"])
            st.caption("100% means you published the AI answer unchanged. "
                       "Higher over time means the AI is learning your style.")
    st.subheader("AI Coaching Review")
    st.caption("Clients receive AI replies immediately. Publishing an edit adds a trainer update to their chat.")
    if not is_coach_of(trainer_name, client_name):
        st.error("You cannot review another trainer's client.")
        return
    records = coach_store.list_trainer(trainer_name, client_name)
    if not records:
        st.info("No AI questions from this client yet.")
    counts = st.columns(4)
    counts[0].metric("Conversations", len(records))
    counts[1].metric("Needs review", sum(not r['edited_at'] and not r['reviewed_at'] for r in records))
    counts[2].metric("Reviewed", sum(bool(r['reviewed_at']) and not r['edited_at'] for r in records))
    counts[3].metric("Trainer updates", sum(bool(r['edited_at']) for r in records))
    filter_choice = st.selectbox("Filter AI conversations", ["All", "Needs review", "Reviewed", "Updated"],
                                 key=f"ai_review_filter_{trainer_name}_{client_name}")
    if filter_choice != "All":
        def review_status(r):
            return "Updated" if r['edited_at'] else "Reviewed" if r['reviewed_at'] else "Needs review"
        records = [r for r in records if review_status(r) == filter_choice]
    st.caption(f"Showing {len(records)} conversation(s)")
    for index, rec in enumerate(records):
        status = "Updated" if rec['edited_at'] else "Reviewed" if rec['reviewed_at'] else "Needs review"
        symbol = {"Updated": "🟢", "Reviewed": "✓", "Needs review": "◷"}[status]
        with st.expander(f"{symbol} {status} · #{rec['id']} · {rec['question'][:75]}", expanded=index == 0):
            st.caption("CLIENT QUESTION")
            st.markdown(rec['question'])
            left, right = st.columns(2)
            with left:
                trainer_panel_label("Relay! AI guidance", "Original response · read only")
                st.text_area("Original AI response", value=rec['ai_answer'], height=280, disabled=True,
                             key=f"review_original_{rec['id']}", label_visibility="collapsed")
                _show_sources(json.loads(rec['sources_json']))
                if st.button("Mark reviewed", key=f"review_{rec['id']}"):
                    coach_store.mark_reviewed(rec['id'], trainer_name)
                    st.rerun()
            with right:
                trainer_panel_label("Human trainer update", "Refine the guidance before publishing", human=True)
                edited = st.text_area("Trainer update (optional)", value=rec['edited_answer'] or rec['ai_answer'],
                                      height=280, key=f"coach_edit_{rec['id']}", label_visibility="collapsed")
                if st.button("Publish update to client", type="primary", key=f"publish_{rec['id']}"):
                    coach_store.publish(rec['id'], trainer_name, edited)
                    st.rerun()
                if rec['edited_at']:
                    st.caption(f"Last published {rec['edited_at']}")


def render_trainer_knowledge(trainer_name):
    st.subheader("Trainer Knowledge Base")
    st.caption("Upload coaching notes for review. Approved notes inform future AI answers for this trainer's clients.")
    notes = coach_store.notes(trainer_name)
    metrics = st.columns(3)
    metrics[0].metric("Documents", len(notes))
    metrics[1].metric("Approved for AI", sum(bool(n['approved']) for n in notes))
    metrics[2].metric("Pending / inactive", sum(not n['approved'] for n in notes))
    trainer_panel_label("Your coaching expertise", "Upload guidance, then approve it for use in future AI responses.", human=True)
    uploaded=st.file_uploader("Upload TXT, MD, or PDF (2 MB demo limit)",type=['txt','md','pdf'],key=f"notes_{trainer_name}")
    if uploaded is not None and st.button("Stage document for approval",key=f"stage_{trainer_name}"):
        try:
            raw=uploaded.getvalue()
            if len(raw)>2_000_000:
                raise ValueError("Document exceeds the 2 MB demo limit.")
            if uploaded.name.lower().endswith('.pdf'):
                from pypdf import PdfReader
                reader=PdfReader(io.BytesIO(raw))
                content='\n'.join(page.extract_text() or '' for page in reader.pages[:30])
            else:
                content=raw.decode('utf-8')
            if not content.strip():
                raise ValueError("No extractable text found.")
            coach_store.add_note(trainer_name, uploaded.name, content[:12000])
            st.success("Document staged. Approve it below before the AI can use it.")
        except Exception as exc:
            st.error(f"Could not stage document: {exc}")
    st.subheader("Coaching documents")
    for n in coach_store.notes(trainer_name):
        with st.expander(f"{'Approved' if n['approved'] else 'Pending'} · {n['title']} · #{n['id']}"):
            st.text(n['content'][:1500])
            left, right = st.columns(2)
            if not n['approved'] and left.button("Approve for AI use",key=f"approve_note_{n['id']}"):
                coach_store.set_note_approval(n['id'], trainer_name, True)
                st.rerun()
            if n['approved'] and left.button("Deactivate",key=f"deactivate_note_{n['id']}"):
                coach_store.set_note_approval(n['id'], trainer_name, False)
                st.rerun()
            if right.button("Delete document",key=f"delete_note_{n['id']}"):
                coach_store.delete_note(n['id'], trainer_name)
                st.rerun()
    st.caption("Approved trainer notes are retrieved by question relevance, separately from the research FAISS index.")


# display trainer portal
# display trainer portal
def render_trainer_dashboard(trainer_name: str, roster: dict):
    st.markdown("""<style>
    .relay-hero {padding:16px 24px;margin-bottom:10px;}
    textarea:disabled {opacity:1!important;color:#D8DCEE!important;-webkit-text-fill-color:#D8DCEE!important;background:#20263B!important;}
    </style>""", unsafe_allow_html=True)
    relay_hero("Trainer workspace", f"Welcome, {trainer_name}.", "Review training, refine AI guidance and stay connected with your clients.")

    nav_items = [
        "Review Workouts",
        "Workout History",
        "Client Messages",
        "AI Coaching Review",
        "AI / Knowledge Base",
        "Edit Profile",
    ]
    nav_key = f"trainer_page_{trainer_name}"
    if st.session_state.get(nav_key) not in nav_items:
        st.session_state[nav_key] = nav_items[0]

    page = st.sidebar.radio(
        "Trainer Navigation",
        nav_items,
        key=nav_key,
    )

    if page == "Edit Profile":
        render_trainer_profile(trainer_name)
        return

    clients = roster.get(trainer_name, [])
    if not clients:
        st.info("No clients have selected you as their coach yet.")
        return

    data = {}
    for c in clients:
        db_path = CLIENT_DBS.get(c)
        show_all = st.session_state.get(f"show_all_{c}", False)
        workouts = get_workouts(db_path, limit=None if show_all else RECENT) if db_path else []
        done = approved_activity_ids(c)
        pending = sum(1 for w in workouts if w["activity_id"] not in done)
        data[c] = (db_path, workouts, pending, show_all)

    active_key = f"active_client_{trainer_name}"
    radio_key = f"client_radio_{trainer_name}"
    if st.session_state.get(active_key) not in clients:
        st.session_state[active_key] = clients[0]
    if st.session_state.get(radio_key) not in clients:
        st.session_state.pop(radio_key, None)

    def remember_client():
        st.session_state[active_key] = st.session_state[radio_key]

    st.sidebar.subheader("Your Clients")
    selected = st.sidebar.radio(
        "Select a client", clients,
        index=clients.index(st.session_state[active_key]),
        format_func=lambda c: (
            f"{c} · {data[c][2]} to review" if data[c][2]
            else f"{c} · No data" if not data[c][0]
            else c
        ),
        key=radio_key, on_change=remember_client, label_visibility="collapsed",
    )
    st.session_state[active_key] = selected

    db_path, workouts, pending, show_all = data[selected]
    st.subheader(f"Client: {selected}")
    if page == "Client Messages":
        render_direct_messages(trainer_name, selected, trainer_name)
    elif page == "AI Coaching Review":
        render_ai_review(trainer_name, selected)
    elif page == "AI / Knowledge Base":
        render_trainer_knowledge(trainer_name)
    elif page == "Workout History":
        if not db_path:
            st.info("No workouts synced for this client yet.")
        else:
            _render_history(selected, db_path, trainer_name)
    else:
        if not db_path:
            st.info("No workouts synced for this client yet.")
        else:
            render_client_workouts(trainer_name, selected, db_path, workouts, pending, view="Review")

# button to save edited feedback and show next workout
def _approve_and_advance(trainer_name, client, aid, draft, workout_ids, sel_key, active_key, edit_key):
    save_feedback(client, aid, trainer_name, draft, st.session_state[edit_key])
    st.session_state.pop(f"{edit_key}_saved", None)
    done = approved_activity_ids(client)
    pending = [i for i in workout_ids if i not in done]
    later = [i for i in pending if workout_ids.index(i) > workout_ids.index(aid)]
    nxt = (later or pending or [None])[0]
    if nxt is None:
        st.session_state["flash"] = f"Feedback sent to {client}. All caught up!"
    else:
        st.session_state[active_key] = nxt
        st.session_state.pop(sel_key, None)  
        st.session_state["flash"] = f"Feedback sent to {client}. Showing the next workout to review."

def _set_show_all(client, widget_key):
    st.session_state[f"show_all_{client}"] = st.session_state[widget_key]
def show_table(df) -> None:
    try:
        st.dataframe(df, width="stretch", hide_index=True)
    except Exception: 
        st.dataframe(df, use_container_width=True, hide_index=True)

# show workout history
def _history_rows(workouts: List[dict], fb: dict) -> List[dict]:
    rows = []
    for w in workouts:
        f = fb.get(w["activity_id"])
        reviewed = bool(f and f["status"] == "Approved")
        rows.append({
            "_id": w["activity_id"],
            "_reviewed": reviewed,
            "Date": (w["start_time_local"] or "")[:10],
            "Type": pretty_type(w["activity_type"]),
            "Distance (km)": round(w["distance_m"] / 1000, 2) if w["distance_m"] else None,
            "Duration": fmt_duration(w["moving_duration_s"]),
            "Avg HR": w["avg_hr"],
            "Load": round(w["training_load"]) if w["training_load"] is not None else None,
            "Status": "✅ Reviewed" if reviewed else "⏳ Needs review",
            "Feedback sent": (f["updated_at"][:10] if reviewed else ""),
        })
    return rows

# button to review selected workout
def _open_in_review(trainer_name: str, client: str, aid: int) -> None:
    st.session_state[f"show_all_{client}"] = True
    st.session_state.pop(f"showall_widget_{client}", None)
    st.session_state[f"active_workout_{client}"] = aid
    st.session_state.pop(f"sel_{client}", None)
    st.session_state[f"trainer_page_{trainer_name}"] = "Review Workouts"

# display workout history
HIST_PAGE = 15

def _history_table_html(rows: List[dict], by_id: dict) -> str:
    def cell(v, suffix=""):
        return "—" if v in (None, "", "None") else f"{v}{suffix}"
    max_load = max((by_id[r["_id"]]["training_load"] or 0 for r in rows), default=0) or 1
    body, week = [], None
    for r in rows:
        w = by_id[r["_id"]]
        d = pd.to_datetime(w["start_time_local"], errors="coerce")
        wk = (d - pd.Timedelta(days=d.weekday())).normalize() if pd.notna(d) else None
        if wk is not None and wk != week:
            week = wk
            same = [x for x in rows if pd.notna(pd.to_datetime(by_id[x["_id"]]["start_time_local"], errors="coerce"))
                    and (pd.to_datetime(by_id[x["_id"]]["start_time_local"]) - pd.Timedelta(
                        days=pd.to_datetime(by_id[x["_id"]]["start_time_local"]).weekday())).normalize() == wk]
            km = sum((by_id[x["_id"]]["distance_m"] or 0) for x in same) / 1000
            todo = sum(not x["_reviewed"] for x in same)
            body.append(f'<tr class="relay-week"><td colspan="8">Week of {wk:%b} {wk.day}'
                        f'<span>{len(same)} workout{"s" if len(same) != 1 else ""} · {km:,.1f} km'
                        f'{f" · {todo} to review" if todo else " · all reviewed"}</span></td></tr>')
        chip = ('<span class="relay-chip relay-chip-done">' + ui.icon("check", 14) + 'Reviewed</span>' if r["_reviewed"]
                else '<span class="relay-chip">' + ui.icon("schedule", 14) + 'Needs review</span>')
        hr = f"{w['avg_hr']:.0f}" if w["avg_hr"] is not None else None
        load = w["training_load"]
        load_html = "—" if load is None else (
            f'<div class="relay-load"><span>{load:.0f}</span>'
            f'<i style="width:{max(4, load / max_load * 100):.0f}%"></i></div>')
        body.append(
            f'<tr class="{"" if r["_reviewed"] else "relay-pending"}">'
            f'<td class="relay-td-date">{escape_html(ui.nice_date(w["start_time_local"]))}</td>'
            f'<td><div class="relay-td-act">{ui.sport_badge(w["activity_type"], 30)}{escape_html(r["Type"])}</div></td>'
            f'<td class="num">{escape_html(cell(r["Distance (km)"], " km"))}</td>'
            f'<td class="num">{escape_html(cell(r["Duration"] if r["Duration"] != "—" else None))}</td>'
            f'<td class="num">{escape_html(cell(hr))}</td>'
            f"<td>{load_html}</td>"
            f"<td>{chip}</td>"
            f'<td class="relay-td-muted">{escape_html(ui.nice_date(r["Feedback sent"]) if r["Feedback sent"] else "—")}</td>'
            "</tr>")
    return ('<div class="relay-table-wrap"><table class="relay-table"><thead><tr>'
            '<th>Date</th><th>Activity</th><th class="num">Distance</th><th class="num">Time</th>'
            '<th class="num">Avg HR</th><th>Training load</th><th>Status</th><th>Feedback sent</th>'
            '</tr></thead><tbody>' + "".join(body) + "</tbody></table></div>")


def _render_history(client: str, db_path: str, trainer_name: str) -> None:
    workouts = get_workouts(db_path, limit=None)
    if not workouts:
        st.info("No workouts synced for this client yet.")
        return
    rows = _history_rows(workouts, get_feedback_map(client))
    by_id = {w["activity_id"]: w for w in workouts}

    reviewed = [r for r in rows if r["_reviewed"]]
    last_sent = max((r["Feedback sent"] for r in reviewed), default="")
    month_ago = (pd.Timestamp.now() - pd.Timedelta(days=30)).strftime("%Y-%m-%d")
    recent_pending = sum(1 for r in rows if not r["_reviewed"] and r["Date"] >= month_ago)
    ui.tiles([
        ui.stat_tile("Workouts", f"{len(rows):,}", icon_name="event_available", color="#A78BFA"),
        ui.stat_tile("Needs review (30 days)", f"{recent_pending}", icon_name="schedule", color="#FBBF24"),
        ui.stat_tile("Reviewed", f"{len(reviewed)}", icon_name="task_alt", color="#5EEAD4"),
        ui.stat_tile("Last feedback sent", ui.nice_date(last_sent) if last_sent else "—", icon_name="send", color="#7DD3FC"),
    ], 4)
    st.write("")

    c1, c2 = st.columns([3, 2], vertical_alignment="bottom")
    types = sorted({r["Type"] for r in rows})
    picked = c1.multiselect("Activity type", types, key=f"hist_types_{client}", placeholder="All activities")
    with c2:
        status = _choice("Show", ["All", "Needs review", "Reviewed"], f"hist_status_{client}", "All")

    shown = [r for r in rows
             if (not picked or r["Type"] in picked)
             and (status == "All" or (status == "Reviewed") == r["_reviewed"])]
    if not shown:
        st.info("No workouts match these filters.")
        return

    limit_key = f"hist_limit_{client}"
    limit = st.session_state.get(limit_key, HIST_PAGE)
    ui.section("Workouts", f"Showing {min(limit, len(shown))} of {len(shown)}")
    ui.html(_history_table_html(shown[:limit], by_id))
    if len(shown) > limit:
        st.write("")
        st.button("Show more", icon=":material/expand_more:", key=f"hist_more_{client}",
                  on_click=lambda: st.session_state.__setitem__(limit_key, limit + HIST_PAGE * 2))

    # detail for one workout
    ui.section("Workout details")
    shown_by_id = {r["_id"]: r for r in shown}
    ids = list(shown_by_id)
    open_key = f"hist_open_{client}"
    if st.session_state.get(open_key) not in shown_by_id:
        st.session_state.pop(open_key, None)
    aid = st.selectbox("Open a workout", ids, key=open_key,
                       format_func=lambda i: f"{ui.nice_date(by_id[i]['start_time_local'])} · {shown_by_id[i]['Type']}"
                                             f" · {'Reviewed' if shown_by_id[i]['_reviewed'] else 'Needs review'}")
    w = by_id[aid]
    with st.container(border=True):
        pace_label, pace_val = pace_or_speed(w)
        _, color = ui.sport_style(w["activity_type"])
        ui.html(f'<div class="relay-hero-workout">{ui.sport_badge(w["activity_type"], 52)}<div>'
                f'<h2 style="font-size:1.4rem">{escape_html(pretty_type(w["activity_type"]))}</h2>'
                f'<p>{escape_html(ui.nice_date(w["start_time_local"], with_time=True))}</p></div></div>')
        ui.tiles([
            ui.stat_tile("Distance", fmt_num(w["distance_m"] / 1000 if w["distance_m"] else None, " km", 2), icon_name="straighten", color=color),
            ui.stat_tile("Duration", fmt_duration(w["moving_duration_s"]), icon_name="timer", color=color),
            ui.stat_tile(pace_label, pace_val, icon_name="speed", color=color),
            ui.stat_tile("Avg / max HR", f"{fmt_num(w['avg_hr'])} / {fmt_num(w['max_hr'])}", icon_name="favorite", color="#FB7185"),
            ui.stat_tile("Training load", fmt_num(w["training_load"]), icon_name="local_fire_department", color="#FB923C"),
            ui.stat_tile("Aerobic effect", fmt_num(w["aerobic_te"], digits=1), icon_name="trending_up", color="#5EEAD4"),
        ], 6)
        st.write("")
        f = get_feedback(client, aid)
        if f and f["status"] == "Approved":
            ui.html(ui.message_card(ui.coaching_body(f["final_text"]), f["trainer"],
                                    f"Sent {ui.nice_date(f['updated_at'], with_time=True)}", "coach",
                                    f"This is what {client} sees."))
            if f["ai_draft"]:
                with st.expander("AI draft generated for this workout"):
                    st.text(f["ai_draft"])
            label = "Edit this feedback"
        else:
            ui.html(f'<div class="relay-empty" style="padding:28px">{ui.icon("hourglass_top", 28)}'
                    f'<strong>No feedback sent yet</strong>{escape_html(client)} is waiting on your review of this workout.</div>')
            label = "Review this workout"
        st.write("")
        st.button(label, type="primary", icon=":material/rate_review:", key=f"hist_edit_{client}_{aid}",
                  on_click=_open_in_review, args=(trainer_name, client, aid))

# display client workouts
def render_client_workouts(trainer_name, client, db_path, workouts, pending=0, view="Review"):
    if not is_coach_of(trainer_name, client):
        st.error("You don't have access to this client.")
        return

    flash = st.session_state.pop("flash", None)
    if flash:
        st.success(flash)

    show_all = st.session_state.get(f"show_all_{client}", False)
    showall_key = f"showall_widget_{client}"
    st.checkbox("Show all workouts", value=show_all, key=showall_key,
                on_change=_set_show_all, args=(client, showall_key))
    if not workouts:
        st.info("No workouts synced for this client yet.")
        return
    st.subheader("Workout review queue")
    metrics = st.columns(3)
    metrics[0].metric("Workouts in view", len(workouts))
    metrics[1].metric("Awaiting review", pending)
    metrics[2].metric("Reviewed in view", len(workouts) - pending)

    by_id = {w["activity_id"]: w for w in workouts}
    ids = list(by_id)
    done = approved_activity_ids(client)

    sel_key = f"sel_{client}"
    active_key = f"active_workout_{client}"
    if st.session_state.get(active_key) not in by_id:
        st.session_state[active_key] = next((i for i in ids if i not in done), ids[0])
    if st.session_state.get(sel_key) not in by_id:
        st.session_state.pop(sel_key, None)

    def remember_workout():
        st.session_state[active_key] = st.session_state[sel_key]

    def option_label(i):
        w = by_id[i]
        return f"{'✅' if i in done else '⏳'} {(w['start_time_local'] or '')[:10]} · {pretty_type(w['activity_type'])}"

    aid = st.selectbox("Workout", ids, index=ids.index(st.session_state[active_key]),
                       format_func=option_label, key=sel_key, on_change=remember_workout)
    st.session_state[active_key] = aid
    chosen = by_id[aid]
    render_workout_stats(chosen)
    render_context(load_context(client, chosen))

    existing = get_feedback(client, aid)
    is_approved = bool(existing and existing.get("status") == "Approved")
    voice_failed = False
    if is_approved and existing.get("ai_draft"):
        draft = existing["ai_draft"]
    else:
        result = draft_feedback(db_path, chosen, trainer=trainer_name)
        draft, voice_failed = result.text, result.voice_failed

    draft_sig = hashlib.sha256(draft.encode()).hexdigest()[:8]
    initial_text = (existing.get("final_text") if is_approved else None) or draft
    # One box per workout. Its text is only replaced while the trainer hasn't edited it,
    # so reruns (or the voiced draft arriving later) never wipe what they typed.
    edit_key = f"edit_{client}_{aid}"
    seed_key, saved_key = f"{edit_key}_seed", f"{edit_key}_saved"
    saved = st.session_state.get(saved_key)  # survives switching pages (Streamlit drops widget state)
    if edit_key not in st.session_state:
        st.session_state[edit_key] = saved if saved is not None else initial_text
    elif saved is None and st.session_state[edit_key] == st.session_state.get(seed_key):
        st.session_state[edit_key] = initial_text
    st.session_state[seed_key] = initial_text
    if voice_failed:
        c1, c2 = st.columns([5, 1], vertical_alignment="center")
        c1.caption("Couldn't reach the local AI model, so this is the standard draft, not one in your voice. "
                   "Check that llama-server is running.")
        c2.button("Retry", icon=":material/refresh:", key=f"voice_retry_{client}_{aid}", on_click=_retry_voice)

    col1, col2 = st.columns(2)
    with col1:
        trainer_panel_label("Relay! AI draft", "Generated from workout analytics · read only")
        st.text_area("AI draft", value=draft, height=150, disabled=True,
                     key=f"orig_{client}_{aid}_{draft_sig}", label_visibility="collapsed")
    with col2:
        trainer_panel_label("Your coaching feedback", "Edit and approve before sending", human=True)
        st.text_area("Your feedback", height=150, key=edit_key, label_visibility="collapsed",
                     on_change=lambda: st.session_state.__setitem__(saved_key, st.session_state[edit_key]))

    st.button("Approve & Send", type="primary", key=f"save_{client}_{aid}", on_click=_approve_and_advance,
              args=(trainer_name, client, aid, draft, ids, sel_key, active_key, edit_key))
    if is_approved:
        st.caption(f"Last sent {existing['updated_at']}")

@st.fragment(run_every="10s")
def _watch_for_trainer_updates(client_name: str):
    """Every 10 seconds, check for new trainer updates; if there are any, refresh the page to show them."""
    if coach_store.unseen_count(client_name):
        st.rerun()

if __name__ == "__main__":
    main()
