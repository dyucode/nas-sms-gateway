"""SQLite state: dedupe, long-message assembly, outbox, unified SMS & call logs.

Message bodies are kept only for ``retention_days``; after that the content is
blanked but the hash stays for as long as the message is still in the modem (so
it is never announced twice). Undelivered messages are never removed.
"""

from __future__ import annotations

import hashlib
import os
import sqlite3
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Dict, List, Optional

from .pdu import Sms

SCHEMA = """
CREATE TABLE IF NOT EXISTS raw_parts(
  hash TEXT PRIMARY KEY,
  sender TEXT, ts TEXT, text TEXT,
  ref INTEGER, total INTEGER, seq INTEGER,
  seen_at REAL NOT NULL,
  composed INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS raw_by_key ON raw_parts(sender, ref, total);
CREATE TABLE IF NOT EXISTS outbox(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  sender TEXT, ts TEXT, text TEXT,
  incomplete INTEGER NOT NULL DEFAULT 0,
  created_at REAL NOT NULL,
  sent_at REAL,
  attempts INTEGER NOT NULL DEFAULT 0,
  next_try REAL NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS meta(k TEXT PRIMARY KEY, v TEXT);
CREATE TABLE IF NOT EXISTS messages(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  direction TEXT NOT NULL,
  peer TEXT NOT NULL,
  ts TEXT NOT NULL,
  text TEXT NOT NULL,
  incomplete INTEGER NOT NULL DEFAULT 0,
  status TEXT NOT NULL DEFAULT 'received',
  created_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS messages_by_peer ON messages(peer, created_at);
CREATE TABLE IF NOT EXISTS calls(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  direction TEXT NOT NULL,
  peer TEXT NOT NULL,
  status TEXT NOT NULL,
  started_at REAL NOT NULL,
  answered_at REAL,
  ended_at REAL,
  duration_sec INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS calls_by_start ON calls(started_at DESC);
"""

# A hash may be forgotten only when the message is old AND has left the modem.
HASH_MIN_AGE_DAYS = 400
HASH_GONE_DAYS = 30
LAST_SEEN_RESOLUTION = 86400  # refresh last_seen at most daily to limit disk writes


@dataclass
class OutMsg:
    id: int
    sender: str
    ts: str
    text: str
    incomplete: bool
    attempts: int
    done: int = 0


def _restrict_permissions(path: str) -> None:
    """Message bodies are private: keep the database readable by its owner only."""
    if path == ":memory:":
        return
    for target, mode in ((path, 0o600), (os.path.dirname(path) or ".", 0o700)):
        try:
            os.chmod(target, mode)
        except OSError:  # e.g. a directory owned by someone else; the file still counts
            pass


def _iso_now(ts: Optional[float] = None) -> str:
    t = time.time() if ts is None else ts
    return datetime.fromtimestamp(t, tz=timezone.utc).astimezone().isoformat(timespec="seconds")


class Store:
    def __init__(self, path: str):
        self._lock = threading.RLock()
        self.db = sqlite3.connect(path, timeout=10, check_same_thread=False)
        self.db.executescript(SCHEMA)
        self._add_column("outbox", "done", "INTEGER NOT NULL DEFAULT 0")  # delivered-channels bitmask
        self._add_column("raw_parts", "last_seen", "REAL")
        self._add_column("raw_parts", "notify", "INTEGER NOT NULL DEFAULT 1")
        self._add_column("raw_parts", "outbox_id", "INTEGER")  # the message this part was delivered in
        self._add_column("raw_parts", "keep", "INTEGER NOT NULL DEFAULT 0")  # never delete from the modem
        self.db.commit()
        _restrict_permissions(path)

    def _add_column(self, table: str, column: str, decl: str) -> None:
        cols = {r[1] for r in self.db.execute(f"PRAGMA table_info({table})")}
        if column not in cols:
            self.db.execute(f"ALTER TABLE {table} ADD COLUMN {column} {decl}")

    def rollback(self) -> None:
        with self._lock:
            self.db.rollback()

    # -- meta -------------------------------------------------------------
    def get_meta(self, k: str) -> Optional[str]:
        with self._lock:
            row = self.db.execute("SELECT v FROM meta WHERE k=?", (k,)).fetchone()
            return row[0] if row else None

    def set_meta(self, k: str, v: str) -> None:
        with self._lock, self.db:
            self.db.execute("INSERT OR REPLACE INTO meta(k,v) VALUES(?,?)", (k, v))

    def del_meta(self, k: str) -> None:
        with self._lock, self.db:
            self.db.execute("DELETE FROM meta WHERE k=?", (k,))

    # -- ingest -----------------------------------------------------------
    @staticmethod
    def pdu_hash(pdu_hex: str) -> str:
        return hashlib.sha256(pdu_hex.strip().upper().encode()).hexdigest()

    def seen(self, pdu_hex: str, now: Optional[float] = None) -> bool:
        """True if the PDU is known. Also records that it is still in the modem."""
        now = time.time() if now is None else now
        h = self.pdu_hash(pdu_hex)
        with self._lock:
            row = self.db.execute("SELECT last_seen FROM raw_parts WHERE hash=?", (h,)).fetchone()
            if row is None:
                return False
            if row[0] is None or now - row[0] >= LAST_SEEN_RESOLUTION:
                with self.db:
                    self.db.execute("UPDATE raw_parts SET last_seen=? WHERE hash=?", (now, h))
            return True

    def can_delete(self, pdu_hex: str) -> bool:
        """True only if deleting this PDU from the modem can lose nothing."""
        with self._lock:
            row = self.db.execute(
                "SELECT composed, notify, keep, outbox_id, sender FROM raw_parts WHERE hash=?",
                (self.pdu_hash(pdu_hex),),
            ).fetchone()
            if row is None:
                return False
            composed, notify, keep, outbox_id, sender = row
            if not composed or not notify or keep:
                return False
            if outbox_id is not None:
                sent = self.db.execute("SELECT sent_at FROM outbox WHERE id=?", (outbox_id,)).fetchone()
                return sent is None or sent[0] is not None
            return self.db.execute(
                "SELECT 1 FROM outbox WHERE sent_at IS NULL AND sender=? LIMIT 1", (sender,)
            ).fetchone() is None

    def add(self, pdu_hex: str, sms: Sms, notify: bool = True, now: Optional[float] = None,
            keep: bool = False) -> bool:
        """Record a decoded message. Returns False if it was already known."""
        now = time.time() if now is None else now
        h = self.pdu_hash(pdu_hex)
        with self._lock:
            if self.db.execute("SELECT 1 FROM raw_parts WHERE hash=?", (h,)).fetchone():
                return False
            ref = total = seq = None
            if sms.concat:
                ref, total, seq = sms.concat
            composed = 0 if (sms.concat and total and total > 1) else 1
            with self.db:
                self.db.execute(
                    "INSERT INTO raw_parts(hash,sender,ts,text,ref,total,seq,seen_at,composed,last_seen,notify,keep) "
                    "VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                    (h, sms.sender, sms.timestamp, sms.text, ref, total, seq, now, composed, now, int(notify), int(keep)),
                )
                if composed == 1:
                    self._finish([h], sms.sender, sms.timestamp, sms.text, False, notify, now)
                elif composed == 0:
                    self._try_compose(sms.sender, ref, total, notify, now)
            return True

    def _parts(self, sender: str, ref: int, total: int) -> list:
        return self.db.execute(
            "SELECT hash, seq, text, ts, notify FROM raw_parts "
            "WHERE sender=? AND ref=? AND total=? AND composed=0 ORDER BY seq, seen_at",
            (sender, ref, total),
        ).fetchall()

    def _try_compose(self, sender: str, ref: int, total: int, notify: bool, now: float) -> None:
        rows = self._parts(sender, ref, total)
        by_seq = {}
        for _h, seq, text, ts, _n in rows:
            by_seq.setdefault(seq, (text, ts))
        if all(i in by_seq for i in range(1, total + 1)):
            text = "".join(by_seq[i][0] for i in range(1, total + 1))
            self._finish([r[0] for r in rows], sender, by_seq[1][1], text, False, notify, now)

    def _finish(self, hashes, sender, ts, text, incomplete, notify, now) -> None:
        outbox_id = None
        if notify:
            outbox_id = self.db.execute(
                "INSERT INTO outbox(sender,ts,text,incomplete,created_at) VALUES(?,?,?,?,?)",
                (sender, ts, text, 1 if incomplete else 0, now),
            ).lastrowid
        # Record in unified web message history when sender or text is present.
        if sender or text:
            self.db.execute(
                "INSERT INTO messages(direction,peer,ts,text,incomplete,status,created_at) "
                "VALUES('in',?,?,?,?,?,?)",
                (sender or "(unknown)", ts or _iso_now(now), text, 1 if incomplete else 0, "received", now),
            )
        self.db.executemany("UPDATE raw_parts SET composed=1, outbox_id=? WHERE hash=?",
                            [(outbox_id, h) for h in hashes])

    def flush_incomplete(self, timeout: float, now: Optional[float] = None) -> int:
        """Emit long messages whose remaining parts never arrived."""
        now = time.time() if now is None else now
        with self._lock:
            keys = self.db.execute(
                "SELECT sender, ref, total FROM raw_parts WHERE composed=0 GROUP BY sender, ref, total "
                "HAVING MIN(seen_at) < ?",
                (now - timeout,),
            ).fetchall()
            n = 0
            with self.db:
                for sender, ref, total in keys:
                    rows = self._parts(sender, ref, total)
                    by_seq = {}
                    for _h, seq, text, _ts, _n in rows:
                        by_seq.setdefault(seq, text)
                    text = "".join(by_seq[s] for s in sorted(by_seq))
                    notify = any(r[4] for r in rows)
                    self._finish([r[0] for r in rows], sender, rows[0][3], text, True, notify, now)
                    n += 1
            return n

    # -- outbox -----------------------------------------------------------
    def due(self, limit: int = 100, now: Optional[float] = None, channels: Optional[int] = None) -> List[OutMsg]:
        now = time.time() if now is None else now
        with self._lock:
            sql = "SELECT id,sender,ts,text,incomplete,attempts,done FROM outbox WHERE sent_at IS NULL AND next_try<=?"
            args: list = [now]
            if channels is not None:
                sql += " AND (done & ?) != ?"
                args += [channels, channels]
            rows = self.db.execute(sql + " ORDER BY id LIMIT ?", (*args, limit)).fetchall()
            return [OutMsg(r[0], r[1], r[2], r[3], bool(r[4]), r[5], r[6]) for r in rows]

    def mark_sent(self, mid: int, now: Optional[float] = None) -> None:
        with self._lock, self.db:
            self.db.execute("UPDATE outbox SET sent_at=? WHERE id=?", (time.time() if now is None else now, mid))

    def mark_channel(self, mid: int, bit: int, full_mask: int, now: Optional[float] = None) -> None:
        with self._lock, self.db:
            self.db.execute("UPDATE outbox SET done=done|? WHERE id=?", (bit, mid))
            self.db.execute("UPDATE outbox SET sent_at=? WHERE id=? AND (done & ?)=?",
                            (time.time() if now is None else now, mid, full_mask, full_mask))

    def finalize(self, full_mask: int, now: Optional[float] = None) -> int:
        with self._lock, self.db:
            return self.db.execute(
                "UPDATE outbox SET sent_at=? WHERE sent_at IS NULL AND (done & ?)=?",
                (time.time() if now is None else now, full_mask, full_mask),
            ).rowcount

    def mark_failed(self, mid: int, now: Optional[float] = None) -> None:
        now = time.time() if now is None else now
        with self._lock, self.db:
            row = self.db.execute("SELECT attempts FROM outbox WHERE id=?", (mid,)).fetchone()
            attempts = (row[0] if row else 0) + 1
            delay = min(30 * 2 ** min(attempts - 1, 20), 1800)
            self.db.execute("UPDATE outbox SET attempts=?, next_try=? WHERE id=?", (attempts, now + delay, mid))

    def reset_retries(self) -> None:
        with self._lock, self.db:
            self.db.execute("UPDATE outbox SET attempts=0, next_try=0 WHERE sent_at IS NULL")

    def pending_count(self) -> int:
        with self._lock:
            return self.db.execute("SELECT COUNT(*) FROM outbox WHERE sent_at IS NULL").fetchone()[0]

    def oldest_pending(self) -> Optional[float]:
        with self._lock:
            return self.db.execute("SELECT MIN(created_at) FROM outbox WHERE sent_at IS NULL").fetchone()[0]

    # -- unified SMS & call logs (Web Phone UI) ---------------------------
    def add_outgoing_sms(self, peer: str, text: str, status: str = "sent", now: Optional[float] = None) -> Dict:
        now = time.time() if now is None else now
        ts = _iso_now(now)
        with self._lock, self.db:
            mid = self.db.execute(
                "INSERT INTO messages(direction,peer,ts,text,incomplete,status,created_at) "
                "VALUES('out',?,?,?,0,?,?)",
                (peer, ts, text, status, now),
            ).lastrowid
        return {
            "id": mid,
            "direction": "out",
            "peer": peer,
            "ts": ts,
            "text": text,
            "incomplete": False,
            "status": status,
            "created_at": now,
        }

    def add_incoming_sms_direct(self, peer: str, text: str, now: Optional[float] = None) -> Dict:
        """Used by simulator mode to inject a received SMS directly into history."""
        now = time.time() if now is None else now
        ts = _iso_now(now)
        with self._lock, self.db:
            mid = self.db.execute(
                "INSERT INTO messages(direction,peer,ts,text,incomplete,status,created_at) "
                "VALUES('in',?,?,?,0,'received',?)",
                (peer, ts, text, now),
            ).lastrowid
        return {
            "id": mid,
            "direction": "in",
            "peer": peer,
            "ts": ts,
            "text": text,
            "incomplete": False,
            "status": "received",
            "created_at": now,
        }

    def list_threads(self, limit: int = 100) -> List[Dict]:
        with self._lock:
            rows = self.db.execute(
                "SELECT m.peer, m.text, m.ts, m.direction, m.created_at, cnt.n "
                "FROM messages m "
                "JOIN (SELECT peer, MAX(id) AS max_id, COUNT(*) AS n FROM messages GROUP BY peer) cnt "
                "  ON m.id = cnt.max_id "
                "ORDER BY m.created_at DESC LIMIT ?",
                (limit,),
            ).fetchall()
            return [
                {
                    "peer": r[0],
                    "last_text": r[1],
                    "last_ts": r[2],
                    "last_direction": r[3],
                    "last_at": r[4],
                    "count": r[5],
                }
                for r in rows
            ]

    def list_messages(self, peer: Optional[str] = None, limit: int = 200) -> List[Dict]:
        with self._lock:
            if peer is not None:
                rows = self.db.execute(
                    "SELECT id,direction,peer,ts,text,incomplete,status,created_at "
                    "FROM messages WHERE peer=? ORDER BY id DESC LIMIT ?",
                    (peer, limit),
                ).fetchall()
                rows.reverse()
            else:
                rows = self.db.execute(
                    "SELECT id,direction,peer,ts,text,incomplete,status,created_at "
                    "FROM messages ORDER BY id DESC LIMIT ?",
                    (limit,),
                ).fetchall()
            return [
                {
                    "id": r[0],
                    "direction": r[1],
                    "peer": r[2],
                    "ts": r[3],
                    "text": r[4],
                    "incomplete": bool(r[5]),
                    "status": r[6],
                    "created_at": r[7],
                }
                for r in rows
            ]

    def max_message_id(self) -> int:
        with self._lock:
            row = self.db.execute("SELECT COALESCE(MAX(id), 0) FROM messages").fetchone()
            return int(row[0]) if row else 0

    def list_messages_since(self, after_id: int, limit: int = 100) -> List[Dict]:
        with self._lock:
            rows = self.db.execute(
                "SELECT id,direction,peer,ts,text,incomplete,status,created_at "
                "FROM messages WHERE id>? ORDER BY id ASC LIMIT ?",
                (after_id, limit),
            ).fetchall()
            return [
                {
                    "id": r[0],
                    "direction": r[1],
                    "peer": r[2],
                    "ts": r[3],
                    "text": r[4],
                    "incomplete": bool(r[5]),
                    "status": r[6],
                    "created_at": r[7],
                }
                for r in rows
            ]

    def update_call_peer(self, call_id: int, peer: str) -> None:
        with self._lock, self.db:
            self.db.execute("UPDATE calls SET peer=? WHERE id=?", (peer, call_id))

    def start_call(self, direction: str, peer: str, status: str, now: Optional[float] = None) -> int:
        now = time.time() if now is None else now
        with self._lock, self.db:
            return self.db.execute(
                "INSERT INTO calls(direction,peer,status,started_at) VALUES(?,?,?,?)",
                (direction, peer or "(unknown)", status, now),
            ).lastrowid

    def mark_call_answered(self, call_id: int, now: Optional[float] = None) -> None:
        now = time.time() if now is None else now
        with self._lock, self.db:
            self.db.execute(
                "UPDATE calls SET status='active', answered_at=COALESCE(answered_at, ?) WHERE id=?",
                (now, call_id),
            )

    def end_call(self, call_id: int, status: str = "ended", now: Optional[float] = None) -> None:
        now = time.time() if now is None else now
        with self._lock, self.db:
            row = self.db.execute("SELECT answered_at FROM calls WHERE id=?", (call_id,)).fetchone()
            answered_at = row[0] if row else None
            dur = max(0, int(round(now - answered_at))) if answered_at else 0
            self.db.execute(
                "UPDATE calls SET status=?, ended_at=?, duration_sec=? WHERE id=?",
                (status, now, dur, call_id),
            )

    def list_calls(self, limit: int = 100) -> List[Dict]:
        with self._lock:
            rows = self.db.execute(
                "SELECT id,direction,peer,status,started_at,answered_at,ended_at,duration_sec "
                "FROM calls ORDER BY started_at DESC LIMIT ?",
                (limit,),
            ).fetchall()
            return [
                {
                    "id": r[0],
                    "direction": r[1],
                    "peer": r[2],
                    "status": r[3],
                    "started_at": r[4],
                    "answered_at": r[5],
                    "ended_at": r[6],
                    "duration_sec": r[7],
                }
                for r in rows
            ]

    # -- retention --------------------------------------------------------
    def prune(self, retention_days: int, now: Optional[float] = None) -> None:
        now = time.time() if now is None else now
        cutoff = now - retention_days * 86400
        with self._lock, self.db:
            self.db.execute(
                "UPDATE raw_parts SET sender='', text='', ts='' WHERE seen_at<? AND composed=1", (cutoff,)
            )
            self.db.execute("DELETE FROM outbox WHERE sent_at IS NOT NULL AND sent_at<?", (cutoff,))
            self.db.execute("DELETE FROM messages WHERE created_at<?", (cutoff,))
            self.db.execute("DELETE FROM calls WHERE started_at<?", (cutoff,))
            self.db.execute(
                "DELETE FROM raw_parts WHERE seen_at<? AND COALESCE(last_seen, seen_at)<?",
                (now - HASH_MIN_AGE_DAYS * 86400, now - HASH_GONE_DAYS * 86400),
            )

    def close(self) -> None:
        with self._lock:
            self.db.close()
