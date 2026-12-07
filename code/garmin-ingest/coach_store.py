"""Persistent AI-coaching conversations and trainer review; separate from Garmin sensor DB."""
import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from difflib import SequenceMatcher


DB = Path(__file__).resolve().parent / 'data' / 'ai_coach.db'

def connect():
    DB.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(str(DB), timeout=15)
    con.row_factory = sqlite3.Row
    con.execute('PRAGMA busy_timeout=15000')
    con.execute('''CREATE TABLE IF NOT EXISTS exchanges (
      id INTEGER PRIMARY KEY AUTOINCREMENT, client TEXT NOT NULL, trainer TEXT NOT NULL,
      question TEXT NOT NULL, ai_answer TEXT NOT NULL, sources_json TEXT NOT NULL,
      created_at TEXT NOT NULL, edited_answer TEXT, edited_by TEXT,
      edited_at TEXT, reviewed_at TEXT, seen_at TEXT)''')
    con.execute('''CREATE TABLE IF NOT EXISTS trainer_notes (
      id INTEGER PRIMARY KEY AUTOINCREMENT, trainer TEXT NOT NULL, title TEXT NOT NULL,
      content TEXT NOT NULL, approved INTEGER NOT NULL DEFAULT 0,
      created_at TEXT NOT NULL)''')
    cols = {r['name'] for r in con.execute('PRAGMA table_info(exchanges)')}
    if 'edit_score' not in cols:
        con.execute('ALTER TABLE exchanges ADD COLUMN edit_score REAL')#1.0 = trainer changed nothing
    if 'examples_json' not in cols:
        con.execute('ALTER TABLE exchanges ADD COLUMN examples_json TEXT')#which corrections informed this answer
    con.commit()
    return con

def now():
    return datetime.now(timezone.utc).isoformat(timespec='seconds')

def add(client, trainer, question, answer, sources, examples=None):
    with connect() as con:
        cur = con.execute('''INSERT INTO exchanges
            (client, trainer, question, ai_answer, sources_json, examples_json, created_at)
            VALUES (?,?,?,?,?,?,?)''',
            (client, trainer, question, answer, json.dumps(sources), json.dumps(examples or []), now()))
        return cur.lastrowid

def list_client(client):
    with connect() as con:
        return [dict(r) for r in con.execute('SELECT * FROM exchanges WHERE client=? ORDER BY id', (client,))]

def list_trainer(trainer, client):
    with connect() as con:
        return [dict(r) for r in con.execute('SELECT * FROM exchanges WHERE trainer=? AND client=? ORDER BY id DESC', (trainer,client))]

def publish(exchange_id, trainer, content):
    if not content.strip():
        raise ValueError('A published response cannot be empty.')
    edited = content.strip()
    with connect() as con:
        #look up the original AI answer, which also confirms this trainer owns the exchange
        row = con.execute('SELECT ai_answer FROM exchanges WHERE id=? AND trainer=?',
                          (exchange_id, trainer)).fetchone()
        if row is None:
            raise PermissionError('This response is not assigned to this trainer.')

        score = edit_similarity(row['ai_answer'], edited)

        con.execute('''UPDATE exchanges
                       SET edited_answer=?, edited_by=?, edited_at=?, reviewed_at=?, seen_at=NULL,
                           edit_score=?
                       WHERE id=? AND trainer=?''',
                    (edited, trainer, now(), now(), score, exchange_id, trainer))

def mark_reviewed(exchange_id, trainer):
    with connect() as con:
        con.execute('UPDATE exchanges SET reviewed_at=? WHERE id=? AND trainer=?', (now(),exchange_id,trainer))

def unseen_count(client):
    with connect() as con:
        return con.execute('SELECT count(*) FROM exchanges WHERE client=? AND edited_at IS NOT NULL AND seen_at IS NULL', (client,)).fetchone()[0]

def mark_seen(client):
    with connect() as con:
        con.execute('UPDATE exchanges SET seen_at=? WHERE client=? AND edited_at IS NOT NULL AND seen_at IS NULL', (now(),client))

def add_note(trainer,title,content):
    with connect() as con:
        con.execute('INSERT INTO trainer_notes (trainer,title,content,created_at) VALUES (?,?,?,?)', (trainer,title,content,now()))

def notes(trainer, approved_only=False):
    with connect() as con:
        q='SELECT * FROM trainer_notes WHERE trainer=?' + (' AND approved=1' if approved_only else '') + ' ORDER BY id DESC'
        return [dict(r) for r in con.execute(q,(trainer,))]

def approve_note(note_id,trainer):
    with connect() as con:
        con.execute('UPDATE trainer_notes SET approved=1 WHERE id=? AND trainer=?',(note_id,trainer))


def set_note_approval(note_id, trainer, approved):
    """Approve or deactivate only the current trainer's own note."""
    with connect() as con:
        cur = con.execute('UPDATE trainer_notes SET approved=? WHERE id=? AND trainer=?',
                          (int(bool(approved)), note_id, trainer))
        if cur.rowcount != 1:
            raise PermissionError('Trainer note not found or not owned by this trainer.')


def delete_note(note_id, trainer):
    with connect() as con:
        cur = con.execute('DELETE FROM trainer_notes WHERE id=? AND trainer=?', (note_id, trainer))
        if cur.rowcount != 1:
            raise PermissionError('Trainer note not found or not owned by this trainer.')

def edit_similarity(original: str, edited: str) -> float:
    """1.0 means the trainer published the AI answer unchanged; lower means bigger edits."""
    return round(SequenceMatcher(None, original or '', edited or '').ratio(), 3)

def corrections(trainer: str) -> list[dict]:
    """Past exchanges where this trainer actually changed the AI's answer, newest first."""
    with connect() as con:
        rows = con.execute('''
            SELECT id, client, question, ai_answer, edited_answer, edit_score, edited_at
            FROM exchanges
            WHERE trainer = ?
              AND edited_answer IS NOT NULL
              AND edited_answer != ai_answer
            ORDER BY edited_at DESC
        ''', (trainer,)).fetchall()
    same = lambda a, b: ' '.join((a or '').split()) == ' '.join((b or '').split())
    # skip answers published unchanged apart from whitespace: they teach the model nothing
    return [dict(r) for r in rows if not same(r['ai_answer'], r['edited_answer'])]

def edit_scores(trainer):
    """Every scored, published answer for this trainer, oldest first."""
    with connect() as con:
        rows = con.execute('''
            SELECT edited_at, edit_score, examples_json
            FROM exchanges
            WHERE trainer = ? AND edit_score IS NOT NULL
            ORDER BY edited_at
        ''', (trainer,)).fetchall()
    return [dict(r) for r in rows]