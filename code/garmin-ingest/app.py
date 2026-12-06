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


def _rephrase_with_trainer_voice(base_lines: List[str], voice_spec: dict, workout: dict) -> str:
    base_text = "\n".join(base_lines)
    notes_block = "\n".join(
        f"- {n.get('title') or 'Note'}: {(n.get('content') or '')[:600]}"
        for n in voice_spec["notes"]
    )
    prompt = (
        "Rephrase the workout feedback below so it sounds like this trainer, "
        "while keeping every number, metric, and core recommendation accurate.\n\n"
        f"Trainer: {voice_spec['trainer']}\n"
        f"Program: {voice_spec['program'] or '—'}\n"
        f"Specialties: {voice_spec['specialties'] or '—'}\n"
        f"Coaching approach: {voice_spec['unique_approach'] or '—'}\n"
        f"Approved notes:\n{notes_block or '—'}\n\n"
        f"Workout type: {workout.get('activity_type') or 'unknown'}\n"
        f"Base feedback:\n{base_text}"
    )
    engine = _rag_engine()
    result = engine.answer(
        prompt,
        {"activity": workout.get("activity_type")},
        history=[],
        trainer_notes=voice_spec["notes"],
        corrections=[],
    )
    return (result.get("answer") or "").strip() or base_text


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

    try:
        rewritten = _rephrase_with_trainer_voice(base_lines, voice_spec, w)
        if rewritten and rewritten != base_text:
            return DraftResult(text=rewritten, voice_applied=True)
        return DraftResult(text=rewritten or base_text, voice_applied=False)
    except Exception:
        logging.exception("Failed to rephrase draft feedback for trainer %s", trainer)
        return DraftResult(text=base_text, voice_applied=False)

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
            result = sync_mod.run_sync()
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

# show sync progress or result in the sidebar
def show_sync_status(client: str) -> None:
    job = _sync_jobs().get(client)
    if not job:
        return
    if job["state"] == "running":
        st.sidebar.caption("Syncing your latest workouts...")
        if hasattr(st, "fragment"):
            _wait_for_sync(client)
    else:
        st.sidebar.caption(job["msg"])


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
    st.subheader(f"Conversation with {'your trainer' if current_user == client else client}")
    try:
        messages = get_direct_messages(trainer, client)
    except PermissionError as exc:
        st.error(str(exc))
        return
    if not messages:
        st.info("No messages yet. Start the conversation below.")
    for item in messages:
        who = "You" if item["sender"] == current_user else item["sender"]
        with st.chat_message("user" if item["sender"] == current_user else "assistant"):
            st.caption(f"{who} · {item['created_at'][:16].replace('T', ' ')}")
            st.write(item["message"])
    with st.form(f"direct_message_form_{trainer}_{client}_{current_user}", clear_on_submit=True):
        message = st.text_area("Message", placeholder="Write a message...", height=90)
        submitted = st.form_submit_button("Send message")
    if submitted:
        if message.strip():
            send_direct_message(trainer, client, current_user, message)
            st.rerun()
        else:
            st.info("Enter a message before sending.")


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
                        f'style="width:68px;height:68px;border-radius:14px;object-fit:cover;border:1px solid #51416f;flex-shrink:0;"/>'
                        f'<div>'
                        f'<div style="font-size:1.15rem;font-weight:700;color:#f5f3ff;line-height:1.2;">'
                        f'{escape(name)}{" · Current" if is_current else ""}</div>'
                        f'<div style="font-size:.9rem;font-weight:600;color:#c6aaff;margin-top:2px;">'
                        f'{escape(p.get("program") or "Coaching program")}</div>'
                        f'</div></div>'
                        f'<p style="color:#d1cce4;font-size:.92rem;line-height:1.45;min-height:2.7rem;margin:0 0 12px;">'
                        f'{escape(blurb)}</p>',
                        unsafe_allow_html=True,
                    )
                    if is_current:
                        st.caption("Your current trainer")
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
    st.subheader("Find your coach")
    st.caption(f"Your current trainer is {current}.")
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
            return context_mod.get_athlete_context(as_of=as_of)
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
    st.markdown('\n<style>\n:root {color-scheme:dark;}\n.stApp {background: radial-gradient(ellipse at 85% 0%, #24203e 0%, #101323 43%, #101323 100%); color:#f3f1fa;}\n[data-testid="stHeader"] {background:transparent;}\n[data-testid="stSidebar"] {background:#15182b; border-right:1px solid #30334a;}\n[data-testid="stSidebar"] [data-testid="stMarkdownContainer"] p {color:#b8bbd0;}\n[data-testid="stSidebar"] [role="radiogroup"] {gap:6px;}\n[data-testid="stSidebar"] [role="radiogroup"] label {padding:8px 10px; border-radius:9px;}\n[data-testid="stSidebar"] [role="radiogroup"] label:has(input:checked) {background:#382b58; border:1px solid #64508e;}\n.block-container {max-width:1350px; padding-top:3.5rem; padding-bottom:3rem;}\nh1,h2,h3 {letter-spacing:-.035em; color:#f5f3ff!important;}\n[data-testid="stCaptionContainer"] {color:#aeb3cb;}\n[data-testid="stMetric"] {background:#1b2035; border:1px solid #343951; border-radius:14px; padding:14px 12px; min-height:110px; box-shadow:0 5px 16px #080a1429;}\n[data-testid="stMetricLabel"] {color:#b9bdd3;}\n[data-testid="stMetricValue"] {font-size:clamp(1.05rem,1.65vw,1.65rem); color:#f5f3ff;}\n[data-testid="stMetricDelta"] {white-space:normal;}\n[data-testid="stVerticalBlockBorderWrapper"], [data-testid="stForm"] {border-color:#363950!important; border-radius:16px!important;}\n[data-testid="stChatMessage"] {background:#1b2035; border:1px solid #343951; border-radius:15px; padding:16px;}\n[data-testid="stChatMessage"]:has([data-testid="stChatMessageAvatarUser"]) {background:#29213f; border-color:#4c3c70;}\n[data-testid="stExpander"] details {background:#1b2035; border:1px solid #343951; border-radius:12px;}\n.stButton button, .stFormSubmitButton button, .stDownloadButton button {border-radius:10px; font-weight:600; border-color:#51456f;}\n.stButton button:hover, .stFormSubmitButton button:hover {border-color:#b69aff; color:#e3d6ff;}\nbutton[kind="primary"], button[kind="primaryFormSubmit"] {background:#7952ce!important; color:white!important; border-color:#7952ce!important;}\n[data-baseweb="input"], [data-baseweb="textarea"], [data-baseweb="select"] > div {border-radius:10px!important;}\n[data-testid="stAlert"] {border-radius:12px;}\n.relay-hero {padding:24px 28px; border:1px solid #51416f; border-radius:20px; background:linear-gradient(120deg,#25213e,#352651); margin:0 0 22px;}\n.relay-hero h1 {font-size:clamp(1.8rem,3vw,2.65rem); margin:4px 0 8px; padding:0; line-height:1.15;}\n.relay-hero p {color:#d1cce4; margin:0; font-size:1rem;}\n.relay-eyebrow {font-size:.72rem; letter-spacing:.16em; font-weight:700; color:#c6aaff; text-transform:uppercase;}\n.relay-brand {font-size:2.3rem; font-weight:850; letter-spacing:-.07em; font-style:italic; color:#e0d2ff; line-height:1.15;}\n.relay-brand span {color:#ad85ff;}\n.relay-tag {font-size:.8rem; color:#b8bbd0; margin:5px 0 18px;}\n.relay-login {text-align:center; padding:25px 12px 12px;}\n.relay-login .relay-brand {font-size:4rem;}\n.relay-login p {color:#c9c5dc; font-size:1.1rem;}\n</style>\n', unsafe_allow_html=True)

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

    st.sidebar.markdown('<div class="relay-brand">Relay<span>!</span></div><div class="relay-tag">Smart coaching. Human connection.</div>', unsafe_allow_html=True)
    st.sidebar.caption(f"Signed in as **{user['name']}**")
    if user["role"] == "client":
        show_sync_status(user["name"])
    if st.sidebar.button("Log out"):
        del st.session_state["user"]
        st.session_state.pop("sync_msg", None)
        st.rerun()
    st.sidebar.markdown("---")

    if user["role"] == "client":
        trainer = next((t for t, clist in get_roster().items() if user["name"] in clist), None)
        if trainer is None:
            st.error("Your account isn't assigned to a coach yet.")
            return
        st.sidebar.caption(f"Assigned Coach: **{trainer}**")
        render_client_portal(user["name"], trainer)
    else:
        render_trainer_dashboard(user["name"], get_roster())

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
        st.info("Your coach hasn't sent any feedback yet.")
        return
    sent.sort(key=lambda f: f["updated_at"], reverse=True)
    by_id = {w["activity_id"]: w for w in get_workouts(db_path, limit=None)}

    limit_key = f"feed_limit_{client}"
    limit = st.session_state.get(limit_key, FEED_PAGE)
    for f in sent[:limit]:
        w = by_id.get(f["activity_id"])
        with st.container(border=True):
            if w:
                st.markdown(f"**{pretty_type(w['activity_type'])}** · {(w['start_time_local'] or '')[:10]}")
                st.caption(_workout_summary(w))
            st.write(f["final_text"])
            st.caption(f"From {f['trainer']} · {f['updated_at'][:16].replace('T', ' ')}")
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

    c1, c2 = st.columns([1, 2])
    pick = c1.selectbox("Activity", ["All activities"] + sorted(df["type"].unique()), key=f"hist_type_{client}")
    span = c2.radio("Period", list(RANGES), index=1, horizontal=True, key=f"hist_range_{client}")

    if pick != "All activities":
        df = df[df["type"] == pick]
    days = RANGES[span]
    if days:
        df = df[df["date"] >= pd.Timestamp.now().normalize() - pd.Timedelta(days=days)]
    if df.empty:
        st.info("No workouts in this period.")
        return

    m = st.columns(4)
    m[0].metric("Workouts", len(df))
    m[1].metric("Distance", f"{df['distance_km'].sum():.1f} km")
    m[2].metric("Time", f"{df['duration_min'].sum() / 60:.1f} h")
    m[3].metric("Total load", f"{df['training_load'].sum():.0f}")

    weekly = df.set_index("date").resample("W")[["distance_km", "training_load"]].sum()
    left, right = st.columns(2)
    with left:
        with st.container(border=True):
            st.subheader("Weekly distance")
            relay_chart(weekly["distance_km"], "km")
    with right:
        with st.container(border=True):
            st.subheader("Weekly training load")
            relay_chart(weekly["training_load"], "Load", color="#5EEAD4")

    hr = df.set_index("date")["avg_hr"].dropna()
    if not hr.empty:
        st.subheader("Average heart rate per workout (bpm)")
        relay_chart(hr, "bpm", bars=False)

    if pick != "All activities": 
        valid = df[(df["distance_km"] > 0) & (df["duration_min"] > 0)].set_index("date")
        if not valid.empty:
            if df["activity_type"].isin(RUN_TYPES).all():
                st.subheader("Pace (min/km, lower is faster)")
                relay_chart(valid["duration_min"] / valid["distance_km"], "min/km", bars=False)
            else:
                st.subheader("Average speed (km/h)")
                relay_chart(valid["distance_km"] / (valid["duration_min"] / 60), "km/h", bars=False)

def relay_chart(series, label, color="#A78BFA", bars=True, height=210):
    """Render a high-contrast Altair chart that matches the Relay dark theme."""
    import altair as alt

    frame = series.rename("value").reset_index()
    frame.columns = ["date", "value"]
    frame["date"] = pd.to_datetime(frame["date"], errors="coerce")
    frame["value"] = pd.to_numeric(frame["value"], errors="coerce")
    frame = frame.dropna(subset=["date", "value"]).sort_values("date")

    if frame.empty:
        st.info("Not enough data to display this chart.")
        return

    base = alt.Chart(frame).encode(
        x=alt.X(
            "date:T",
            title=None,
            axis=alt.Axis(
                format="%b %d",
                tickCount=5,
                labelAngle=0,
                labelColor="#D8DCEE",
                titleColor="#D8DCEE",
                domainColor="#65708C",
                tickColor="#65708C",
            ),
        ),
        y=alt.Y(
            "value:Q",
            title=label,
            axis=alt.Axis(
                labelColor="#D8DCEE",
                titleColor="#D8DCEE",
                domainColor="#65708C",
                tickColor="#65708C",
                grid=True,
                gridColor="#3B4561",
                gridOpacity=0.75,
                labelPadding=7,
                titlePadding=10,
            ),
        ),
        tooltip=[
            alt.Tooltip("date:T", title="Date", format="%b %d, %Y"),
            alt.Tooltip("value:Q", title=label, format=",.1f"),
        ],
    )

    if bars:
        chart = base.mark_bar(
            color=color,
            size=14,
            cornerRadiusTopLeft=4,
            cornerRadiusTopRight=4,
        )
    else:
        chart = base.mark_line(
            color=color,
            point=alt.OverlayMarkDef(
                filled=True,
                fill=color,
                stroke="#F3F1FA",
                strokeWidth=1.5,
                size=65,
            ),
            strokeWidth=3,
        )

    chart = (
        chart.properties(
            height=height,
            background="transparent",
        )
        .configure_view(
            stroke=None,
            fill="transparent",
        )
        .configure_axis(
            labelFont="sans-serif",
            titleFont="sans-serif",
            labelFontSize=11,
            titleFontSize=12,
            titleFontWeight=600,
        )
        .configure_legend(
            labelColor="#D8DCEE",
            titleColor="#F3F1FA",
        )
        .configure_title(
            color="#F3F1FA",
            font="sans-serif",
        )
    )

    st.altair_chart(chart, use_container_width=True, theme=None)


def relay_dashboard_activity(db_path):
    df = _history_frame(get_workouts(db_path, limit=None))
    if df.empty:
        return
    end = df["date"].max().normalize()
    start = end - pd.Timedelta(days=27)
    recent = df[df["date"] >= start]
    left, right = st.columns([3, 2])
    with left:
        with st.container(border=True):
            st.subheader("Training activity")
            st.caption(f"28 days through {end:%b %d, %Y} · recorded workouts")
            daily = recent.set_index("date")["duration_min"].resample("D").sum().reindex(pd.date_range(start, end), fill_value=0)
            relay_chart(daily, "Minutes", height=180)
    with right:
        with st.container(border=True):
            st.subheader("Recent sessions")
            for w in get_workouts(db_path, limit=3):
                st.markdown(f"**{pretty_type(w['activity_type'])}** · {(w['start_time_local'] or '')[:10]}")
                st.caption(_workout_summary(w))


# page for connecting, replacing or removing a garmin code
def render_garmin_connection(client_name: str) -> None:
    st.subheader("Connect Garmin")
    flash = st.session_state.pop("garmin_flash", None)
    if flash:
        st.success(flash)

    own_key = has_own_garmin_key(client_name)
    if own_key:
        st.success("Your Garmin account is connected.")
    elif CLIENT_DBS.get(client_name):
        st.info("Your workouts come from the app's default Garmin account.")
    else:
        st.info("No Garmin account is connected yet. Add your Garmin API code below to see your workouts here.")

    with st.form(f"garmin_form_{client_name}", clear_on_submit=True):
        key = st.text_input("Garmin API code", type="password")
        submitted = st.form_submit_button("Replace code" if own_key else "Connect Garmin")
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
        st.button("Sync now", key=f"sync_now_{client_name}", on_click=start_background_sync, args=(client_name,))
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

# page that sums up recent training and what the coach recommends
def render_summary(client_name: str, trainer_name: str, db_path: Optional[str]) -> None:
    if not db_path:
        st.info("Your training summary will appear here once your Garmin account is connected. "
                "You can add it under Connect Garmin.")
        return
    workouts = get_workouts(db_path, limit=None)
    if not workouts:
        st.info("No workouts synced yet. Once your data is synced, your summary will show up here.")
        return
    df = _history_frame(workouts)
    by_id = {w["activity_id"]: w for w in workouts}
    feedback = get_feedback_map(client_name)

    # everything the coach has recommended: workout feedback and updates published in the AI chat
    recs = []
    for f in feedback.values():
        if f["status"] != "Approved":
            continue
        w = by_id.get(f["activity_id"])
        about = (f"on your {pretty_type(w['activity_type']).lower()} workout from "
                 f"{(w['start_time_local'] or '')[:10]}") if w else ""
        recs.append({"when": datetime.fromisoformat(f["updated_at"]), "text": f["final_text"],
                     "trainer": f["trainer"], "about": about})
    try:
        for e in coach_store.list_client(client_name):
            if e["edited_answer"]:
                recs.append({"when": datetime.fromisoformat(e["edited_at"]).astimezone().replace(tzinfo=None),
                             "text": e["edited_answer"], "trainer": e["edited_by"],
                             "about": f"in reply to your question: {e['question'][:60]}"})
    except Exception:
        logging.exception("Could not load trainer updates for %s", client_name)
    recs.sort(key=lambda r: r["when"], reverse=True)
    reviewed_ids = {f["activity_id"] for f in feedback.values() if f["status"] == "Approved"}

    st.subheader("Your next steps")
    if recs:
        top = recs[0]
        with st.container(border=True):
            st.write(top["text"])
            st.caption(f"From {top['trainer']} · {top['when']:%Y-%m-%d}" + (f" · {top['about']}" if top["about"] else ""))
        if workouts[0]["activity_id"] not in reviewed_ids:
            st.info("Your latest workout hasn't been reviewed yet, so these next steps come from an earlier review.")
    else:
        st.info(f"{trainer_name} hasn't sent any recommendations yet. They will show up here after your first review.")

    st.subheader("Rest or train?")
    advice = readiness_advice(current_context(client_name))
    with st.container(border=True):
        st.markdown(f"**:{advice['color']}[{advice['icon']} {advice['headline']}]**")
        st.write(advice["advice"])
        for reason in advice["reasons"]:
            st.caption(f"• {reason}")
    st.caption("This is automatic guidance from your recent training load, not medical advice. If your coach "
               "tells you something different, follow your coach. If you feel unwell or have pain, stop and check in.")

    st.subheader("Training at a glance")
    span = st.radio("Period", ["Last 7 days", "Last 30 days"], horizontal=True,
                    key=f"summary_span_{client_name}", label_visibility="collapsed")
    days = 7 if span == "Last 7 days" else 30
    today = pd.Timestamp.now().normalize()
    start = today - pd.Timedelta(days=days - 1)
    now_df = df[(df["date"] >= start) & (df["date"] < today + pd.Timedelta(days=1))]
    before_df = df[(df["date"] >= start - pd.Timedelta(days=days)) & (df["date"] < start)]

    def totals(d):
        load = d["training_load"].sum() if d["training_load"].notna().any() else None
        return len(d), d["distance_km"].sum(), d["duration_min"].sum() / 60, load
    now_t, before_t = totals(now_df), totals(before_df)
    m = st.columns(4)
    m[0].metric("Workouts", now_t[0], f"{now_t[0] - before_t[0]:+d} vs previous {days} days", delta_color="off")
    m[1].metric("Distance", f"{now_t[1]:.1f} km", f"{now_t[1] - before_t[1]:+.1f} km", delta_color="off")
    m[2].metric("Time", f"{now_t[2]:.1f} h", f"{now_t[2] - before_t[2]:+.1f} h", delta_color="off")
    if now_t[3] is None:
        m[3].metric("Training load", "—")
    else:
        m[3].metric("Training load", f"{now_t[3]:.0f}", f"{now_t[3] - (before_t[3] or 0):+.0f}", delta_color="off")
    if now_df.empty:
        st.caption(f"No workouts recorded in the last {days} days.")
    else:
        st.caption(f"Compared with the {days} days before.")

    st.subheader("Recent workouts")
    rows = []
    for w in workouts[:5]:
        f = feedback.get(w["activity_id"])
        rows.append({
            "Date": (w["start_time_local"] or "")[:10],
            "Type": pretty_type(w["activity_type"]),
            "Distance (km)": round(w["distance_m"] / 1000, 2) if w["distance_m"] else None,
            "Duration": fmt_duration(w["moving_duration_s"]),
            "Coach feedback": "✅ Sent" if f and f["status"] == "Approved" else "⏳ Waiting",
        })
    show_table(pd.DataFrame(rows))

    if len(recs) > 1:
        st.subheader("Earlier recommendations")
        for r in recs[1:5]:
            with st.container(border=True):
                st.write(r["text"])
                st.caption(f"From {r['trainer']} · {r['when']:%Y-%m-%d}" + (f" · {r['about']}" if r["about"] else ""))
        st.caption("You can see all of your coach's feedback under Coach Feedback.")

# display client portal
def render_client_portal(client_name: str, trainer_name: str):

    view = st.sidebar.radio(
        "Navigation",
        ["Summary", "Latest Workout", "Coach Feedback", "History", "AI Coach Chat", "Message Trainer", "Connect Garmin", "Change Trainer"],
        key=f"client_view_{client_name}",
    )
    if view == "Summary":
        relay_hero("Athlete workspace", f"Welcome, {client_name}.", f"Your training, insights and coaching — connected. Your coach: {trainer_name}.")
    elif view == "Latest Workout":
        relay_hero("Athlete workspace", "Your latest workout", f"The most recent session from your Garmin data. Your coach: {trainer_name}.")
    elif view == "History":
        relay_hero("Performance analytics", "Your training history", "Explore your activity, distance and training load.")
    elif view == "Coach Feedback":
        relay_hero("Human coaching", "Coach feedback", f"Personal guidance from {trainer_name}.")
    elif view == "Message Trainer":
        relay_hero("Human coaching", "Your trainer", f"Stay connected with {trainer_name}.")
    elif view == "Connect Garmin":
        relay_hero("Your data", "Connect Garmin", "Link your Garmin account so your workouts sync automatically.")
    db_path = CLIENT_DBS.get(client_name)
    latest_list = get_workouts(db_path, limit=1) if db_path else []

    if view == "Change Trainer":
        render_change_trainer(client_name, trainer_name)
    elif view == "Summary":
        render_summary(client_name, trainer_name, db_path)
    elif view == "Latest Workout":
        if not latest_list:
            st.info("No workouts synced yet. Once your data is synced, it will show up here.")
            return
        latest = latest_list[0]
        st.subheader("Most Recent Workout")
        with st.container(border=True):
            render_workout_stats(latest)
        relay_dashboard_activity(db_path)
        st.subheader("Coach Feedback")
        fb = get_feedback(client_name, latest["activity_id"])
        if fb and fb["status"] == "Approved":
            st.success(fb["final_text"])
            st.caption(f"From {fb['trainer']} · {fb['updated_at']}")
        else:
            st.info(f"{trainer_name} hasn't reviewed this workout yet.")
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


def render_ai_coach_chat(client_name: str, db_path: Optional[str]):
    st.subheader("✦ AI Fitness Coach")
    st.caption("Personalized guidance from your training data, with updates from your assigned trainer.")
    if not db_path:
        st.warning("No Garmin database is configured for this client.")
        return
    # Persist conversations in SQLite, not only Streamlit session state.
    exchanges = coach_store.list_client(client_name)
    if not exchanges:
        st.info("Start with a question about your training, recovery, or fitness goals.")
    unseen = coach_store.unseen_count(client_name)
    if unseen:
        st.info(f"You have {unseen} updated coaching recommendation(s) from your trainer.")
    trainer = next((t for t, clients in get_roster().items() if client_name in clients), None)
    for item in exchanges:
        with st.chat_message("user", avatar="👤"):
            st.markdown(item["question"])
        with st.chat_message("assistant", avatar="✨"):
            st.markdown("**:violet[Relay! AI Coach]**")
            st.markdown(item["ai_answer"])
            st.caption("AI-generated guidance")
            used = json.loads(item.get("examples_json") or "[]")
            if used:
                with st.expander(f"Learned from {len(used)} past trainer correction(s)"):
                    for ex in used:
                        st.write(f"• \"{ex['question']}\" (similarity {ex['similarity']})")
            _show_sources(json.loads(item["sources_json"]))
        if item["edited_answer"]:
            with st.chat_message("assistant", avatar="👤"):
                st.markdown(f"**:green[Trainer update]** · {item['edited_by']}")
                st.markdown(item["edited_answer"])
                st.caption(f"Published {item['edited_at']}")
    if unseen:
        coach_store.mark_seen(client_name)
    _watch_for_trainer_updates(client_name)
    question = st.chat_input("Ask about workouts, recovery, or training...", key=f"ai_chat_input_{client_name}")
    if not question:
        return
    with st.chat_message("user", avatar="👤"):
        st.markdown(question)
    with st.chat_message("assistant", avatar="✨"):
        st.markdown("**:violet[Relay! AI Coach]**")
        with st.spinner("Preparing your recommendation..."):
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
                st.error("AI coach is temporarily unavailable. Your question was not saved.")
                st.caption(f"Technical details: {type(exc).__name__}: {exc}")
                return
        st.markdown(result['answer'])
        st.caption("AI-generated guidance")
        _show_sources(result['sources'])
        if result.get('trainer_sources'):
            with st.expander("Trainer guidance used"):
                for note in result['trainer_sources']:
                    st.write(f"• {note['title']}")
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
def _render_history(client: str, db_path: str, trainer_name: str) -> None:
    workouts = get_workouts(db_path, limit=None) 
    if not workouts:
        st.info("No workouts synced for this client yet.")
        return
    rows = _history_rows(workouts, get_feedback_map(client))

    c1, c2 = st.columns([2, 1])
    types = sorted({r["Type"] for r in rows})
    picked = c1.multiselect("Activity type", types, key=f"hist_types_{client}")
    status = c2.radio("Show", ["All", "Reviewed", "Needs review"], key=f"hist_status_{client}")

    shown = [r for r in rows
             if (not picked or r["Type"] in picked)
             and (status == "All" or (status == "Reviewed") == r["_reviewed"])]
    st.caption(f"{len(shown)} of {len(rows)} workouts")
    if not shown:
        st.info("No workouts match these filters.")
        return

    df = pd.DataFrame([{k: v for k, v in r.items() if not k.startswith("_")} for r in shown])
    show_table(df)

    by_id = {r["_id"]: r for r in shown}
    ids = list(by_id)
    open_key = f"hist_open_{client}"
    if st.session_state.get(open_key) not in by_id:
        st.session_state.pop(open_key, None)
    aid = st.selectbox("Open a workout", ids, key=open_key,
                       format_func=lambda i: f"{by_id[i]['Date']} · {by_id[i]['Type']} · {by_id[i]['Status']}")
    workout = next(w for w in workouts if w["activity_id"] == aid)
    render_workout_stats(workout)

    f = get_feedback(client, aid)
    if f and f["status"] == "Approved":
        st.markdown("**Feedback sent to the client:**")
        st.success(f["final_text"])
        st.caption(f"Sent by {f['trainer']} · {f['updated_at']}")
        if f["ai_draft"]:
            with st.expander("AI draft that was generated for this workout"):
                st.text(f["ai_draft"])
    else:
        st.info("No feedback has been sent for this workout yet.")
    st.button("Open in Review to edit", key=f"hist_edit_{client}_{aid}",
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
    if is_approved and existing.get("ai_draft"):
        draft = existing["ai_draft"]
    else:
        draft = draft_feedback(db_path, chosen, trainer=trainer_name).text

    draft_sig = hashlib.sha256(draft.encode()).hexdigest()[:8]
    edit_key = f"edit_{client}_{aid}_{draft_sig}"
    initial_text = (existing.get("final_text") if is_approved else None) or draft

    col1, col2 = st.columns(2)
    with col1:
        trainer_panel_label("Relay! AI draft", "Generated from workout analytics · read only")
        st.text_area("AI draft", value=draft, height=150, disabled=True,
                     key=f"orig_{client}_{aid}_{draft_sig}", label_visibility="collapsed")
    with col2:
        trainer_panel_label("Your coaching feedback", "Edit and approve before sending", human=True)
        st.text_area("Your feedback", value=initial_text, height=150,
                     key=edit_key, label_visibility="collapsed")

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
