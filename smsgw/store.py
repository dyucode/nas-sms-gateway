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
CREATE TABLE IF NOT EXISTS contacts(
  peer TEXT PRIMARY KEY,
  name TEXT NOT NULL,
  note TEXT NOT NULL DEFAULT '',
  updated_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS modems(
  id TEXT PRIMARY KEY,
  label TEXT NOT NULL DEFAULT '',
  phone_number TEXT NOT NULL DEFAULT '',
  port_path TEXT NOT NULL DEFAULT '',
  iccid TEXT NOT NULL DEFAULT '',
  imei TEXT NOT NULL DEFAULT '',
  updated_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS signal_history(
  ts REAL NOT NULL,
  rssi_dbm INTEGER,
  rsrp INTEGER,
  rsrq INTEGER,
  band TEXT NOT NULL DEFAULT '',
  rat TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS signal_by_ts ON signal_history(ts DESC);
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
    modem_id: str = "default"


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
        self._add_column("outbox", "modem_id", "TEXT NOT NULL DEFAULT 'default'")
        self._add_column("raw_parts", "last_seen", "REAL")
        self._add_column("raw_parts", "notify", "INTEGER NOT NULL DEFAULT 1")
        self._add_column("raw_parts", "outbox_id", "INTEGER")  # the message this part was delivered in
        self._add_column("raw_parts", "keep", "INTEGER NOT NULL DEFAULT 0")  # never delete from the modem
        self._add_column("raw_parts", "modem_id", "TEXT NOT NULL DEFAULT 'default'")
        self._add_column("messages", "modem_id", "TEXT NOT NULL DEFAULT 'default'")
        self._add_column("calls", "modem_id", "TEXT NOT NULL DEFAULT 'default'")
        self._add_column("signal_history", "modem_id", "TEXT NOT NULL DEFAULT 'default'")
        self.db.execute("CREATE INDEX IF NOT EXISTS messages_by_modem ON messages(modem_id, created_at)")
        self.db.execute("CREATE INDEX IF NOT EXISTS calls_by_modem ON calls(modem_id, started_at DESC)")
        self.db.execute("CREATE INDEX IF NOT EXISTS signal_by_modem_ts ON signal_history(modem_id, ts DESC)")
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

    # -- modems metadata (multi-SIM) --------------------------------------
    def list_modems(self) -> List[Dict]:
        with self._lock:
            rows = self.db.execute(
                "SELECT id,label,phone_number,port_path,iccid,imei,updated_at FROM modems ORDER BY id"
            ).fetchall()
            return [
                {
                    "id": r[0],
                    "label": r[1],
                    "phone_number": r[2],
                    "port_path": r[3],
                    "iccid": r[4],
                    "imei": r[5],
                    "updated_at": r[6],
                }
                for r in rows
            ]

    def get_modem(self, modem_id: str) -> Optional[Dict]:
        with self._lock:
            r = self.db.execute(
                "SELECT id,label,phone_number,port_path,iccid,imei,updated_at FROM modems WHERE id=?",
                (modem_id,),
            ).fetchone()
            if not r:
                return None
            return {
                "id": r[0],
                "label": r[1],
                "phone_number": r[2],
                "port_path": r[3],
                "iccid": r[4],
                "imei": r[5],
                "updated_at": r[6],
            }

    def upsert_modem(
        self,
        modem_id: str,
        label: Optional[str] = None,
        phone_number: Optional[str] = None,
        port_path: Optional[str] = None,
        iccid: Optional[str] = None,
        imei: Optional[str] = None,
        now: Optional[float] = None,
    ) -> Dict:
        mid = (modem_id or "default").strip()
        if not mid:
            raise ValueError("modem_id is required")
        t = time.time() if now is None else now
        with self._lock, self.db:
            r = self.db.execute(
                "SELECT id,label,phone_number,port_path,iccid,imei,updated_at FROM modems WHERE id=?",
                (mid,),
            ).fetchone()
            existing = (
                {
                    "label": r[1],
                    "phone_number": r[2],
                    "port_path": r[3],
                    "iccid": r[4],
                    "imei": r[5],
                }
                if r
                else None
            )
            eff_label = (existing["label"] if existing else "") if label is None else label.strip()[:40]
            eff_phone = (existing["phone_number"] if existing else "") if phone_number is None else phone_number.strip()[:32]
            eff_port = (existing["port_path"] if existing else "") if port_path is None else port_path.strip()[:64]
            eff_iccid = (existing["iccid"] if existing else "") if iccid is None else iccid.strip()[:32]
            eff_imei = (existing["imei"] if existing else "") if imei is None else imei.strip()[:32]
            self.db.execute(
                "INSERT INTO modems(id,label,phone_number,port_path,iccid,imei,updated_at) VALUES(?,?,?,?,?,?,?) "
                "ON CONFLICT(id) DO UPDATE SET label=excluded.label, phone_number=excluded.phone_number, "
                "port_path=excluded.port_path, iccid=excluded.iccid, imei=excluded.imei, updated_at=excluded.updated_at",
                (mid, eff_label, eff_phone, eff_port, eff_iccid, eff_imei, t),
            )
        return {
            "id": mid,
            "label": eff_label,
            "phone_number": eff_phone,
            "port_path": eff_port,
            "iccid": eff_iccid,
            "imei": eff_imei,
            "updated_at": t,
        }

    # -- ingest -----------------------------------------------------------
    @staticmethod
    def pdu_hash(pdu_hex: str, modem_id: str = "default") -> str:
        norm = pdu_hex.strip().upper()
        key = norm if modem_id == "default" else f"{modem_id}:{norm}"
        return hashlib.sha256(key.encode()).hexdigest()

    def seen(self, pdu_hex: str, now: Optional[float] = None, modem_id: str = "default") -> bool:
        """True if the PDU is known. Also records that it is still in the modem."""
        now = time.time() if now is None else now
        h = self.pdu_hash(pdu_hex, modem_id=modem_id)
        with self._lock:
            row = self.db.execute("SELECT last_seen FROM raw_parts WHERE hash=?", (h,)).fetchone()
            if row is None:
                return False
            if row[0] is None or now - row[0] >= LAST_SEEN_RESOLUTION:
                with self.db:
                    self.db.execute("UPDATE raw_parts SET last_seen=? WHERE hash=?", (now, h))
            return True

    def can_delete(self, pdu_hex: str, modem_id: str = "default") -> bool:
        """True only if deleting this PDU from the modem can lose nothing."""
        with self._lock:
            row = self.db.execute(
                "SELECT composed, notify, keep, outbox_id, sender FROM raw_parts WHERE hash=?",
                (self.pdu_hash(pdu_hex, modem_id=modem_id),),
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
                "SELECT 1 FROM outbox WHERE sent_at IS NULL AND sender=? AND modem_id=? LIMIT 1",
                (sender, modem_id),
            ).fetchone() is None

    def add(self, pdu_hex: str, sms: Sms, notify: bool = True, now: Optional[float] = None,
            keep: bool = False, modem_id: str = "default") -> bool:
        """Record a decoded message. Returns False if it was already known."""
        now = time.time() if now is None else now
        h = self.pdu_hash(pdu_hex, modem_id=modem_id)
        with self._lock:
            if self.db.execute("SELECT 1 FROM raw_parts WHERE hash=?", (h,)).fetchone():
                return False
            ref = total = seq = None
            if sms.concat:
                ref, total, seq = sms.concat
            composed = 0 if (sms.concat and total and total > 1) else 1
            with self.db:
                self.db.execute(
                    "INSERT INTO raw_parts(hash,sender,ts,text,ref,total,seq,seen_at,composed,last_seen,notify,keep,modem_id) "
                    "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (h, sms.sender, sms.timestamp, sms.text, ref, total, seq, now, composed, now, int(notify), int(keep), modem_id),
                )
                if composed == 1:
                    self._finish([h], sms.sender, sms.timestamp, sms.text, False, notify, now, modem_id=modem_id)
                elif composed == 0:
                    self._try_compose(sms.sender, ref, total, notify, now, modem_id=modem_id)
            return True

    def _parts(self, sender: str, ref: int, total: int, modem_id: str = "default") -> list:
        return self.db.execute(
            "SELECT hash, seq, text, ts, notify FROM raw_parts "
            "WHERE sender=? AND ref=? AND total=? AND modem_id=? AND composed=0 ORDER BY seq, seen_at",
            (sender, ref, total, modem_id),
        ).fetchall()

    def _try_compose(self, sender: str, ref: int, total: int, notify: bool, now: float, modem_id: str = "default") -> None:
        rows = self._parts(sender, ref, total, modem_id=modem_id)
        by_seq = {}
        for _h, seq, text, ts, _n in rows:
            by_seq.setdefault(seq, (text, ts))
        if all(i in by_seq for i in range(1, total + 1)):
            text = "".join(by_seq[i][0] for i in range(1, total + 1))
            self._finish([r[0] for r in rows], sender, by_seq[1][1], text, False, notify, now, modem_id=modem_id)

    def _finish(self, hashes, sender, ts, text, incomplete, notify, now, modem_id: str = "default") -> None:
        outbox_id = None
        if notify:
            outbox_id = self.db.execute(
                "INSERT INTO outbox(sender,ts,text,incomplete,created_at,modem_id) VALUES(?,?,?,?,?,?)",
                (sender, ts, text, 1 if incomplete else 0, now, modem_id),
            ).lastrowid
        # Record in unified web message history when sender or text is present.
        if sender or text:
            self.db.execute(
                "INSERT INTO messages(direction,peer,ts,text,incomplete,status,created_at,modem_id) "
                "VALUES('in',?,?,?,?,?,?,?)",
                (sender or "(unknown)", ts or _iso_now(now), text, 1 if incomplete else 0, "received", now, modem_id),
            )
        self.db.executemany("UPDATE raw_parts SET composed=1, outbox_id=? WHERE hash=?",
                            [(outbox_id, h) for h in hashes])

    def flush_incomplete(self, timeout: float, now: Optional[float] = None, modem_id: Optional[str] = None) -> int:
        """Emit long messages whose remaining parts never arrived."""
        now = time.time() if now is None else now
        with self._lock:
            if modem_id is not None:
                keys = self.db.execute(
                    "SELECT sender, ref, total, modem_id FROM raw_parts WHERE composed=0 AND modem_id=? "
                    "GROUP BY sender, ref, total, modem_id HAVING MIN(seen_at) < ?",
                    (modem_id, now - timeout),
                ).fetchall()
            else:
                keys = self.db.execute(
                    "SELECT sender, ref, total, modem_id FROM raw_parts WHERE composed=0 "
                    "GROUP BY sender, ref, total, modem_id HAVING MIN(seen_at) < ?",
                    (now - timeout,),
                ).fetchall()
            n = 0
            with self.db:
                for sender, ref, total, mid in keys:
                    rows = self._parts(sender, ref, total, modem_id=mid)
                    by_seq = {}
                    for _h, seq, text, _ts, _n in rows:
                        by_seq.setdefault(seq, text)
                    text = "".join(by_seq[s] for s in sorted(by_seq))
                    notify = any(r[4] for r in rows)
                    self._finish([r[0] for r in rows], sender, rows[0][3], text, True, notify, now, modem_id=mid)
                    n += 1
            return n

    # -- outbox -----------------------------------------------------------
    def due(self, limit: int = 100, now: Optional[float] = None, channels: Optional[int] = None) -> List[OutMsg]:
        now = time.time() if now is None else now
        with self._lock:
            sql = "SELECT id,sender,ts,text,incomplete,attempts,done,modem_id FROM outbox WHERE sent_at IS NULL AND next_try<=?"
            args: list = [now]
            if channels is not None:
                sql += " AND (done & ?) != ?"
                args += [channels, channels]
            rows = self.db.execute(sql + " ORDER BY id LIMIT ?", (*args, limit)).fetchall()
            return [OutMsg(r[0], r[1], r[2], r[3], bool(r[4]), r[5], r[6], r[7]) for r in rows]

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
    def add_outgoing_sms(
        self,
        peer: str,
        text: str,
        status: str = "sent",
        now: Optional[float] = None,
        modem_id: str = "default",
    ) -> Dict:
        now = time.time() if now is None else now
        ts = _iso_now(now)
        with self._lock, self.db:
            mid = self.db.execute(
                "INSERT INTO messages(direction,peer,ts,text,incomplete,status,created_at,modem_id) "
                "VALUES('out',?,?,?,0,?,?,?)",
                (peer, ts, text, status, now, modem_id),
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
            "modem_id": modem_id,
        }

    def add_incoming_sms_direct(
        self,
        peer: str,
        text: str,
        now: Optional[float] = None,
        modem_id: str = "default",
    ) -> Dict:
        """Test/demo helper to insert an incoming SMS record directly into history."""
        now = time.time() if now is None else now
        ts = _iso_now(now)
        with self._lock, self.db:
            mid = self.db.execute(
                "INSERT INTO messages(direction,peer,ts,text,incomplete,status,created_at,modem_id) "
                "VALUES('in',?,?,?,0,'received',?,?)",
                (peer, ts, text, now, modem_id),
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
            "modem_id": modem_id,
        }

    def list_threads(self, limit: int = 100, modem_id: Optional[str] = None) -> List[Dict]:
        with self._lock:
            if modem_id and modem_id != "all":
                rows = self.db.execute(
                    "SELECT m.peer, m.text, m.ts, m.direction, m.created_at, cnt.n, m.modem_id "
                    "FROM messages m "
                    "JOIN (SELECT peer, MAX(id) AS max_id, COUNT(*) AS n FROM messages "
                    "      WHERE modem_id=? GROUP BY peer) cnt "
                    "  ON m.id = cnt.max_id "
                    "ORDER BY m.created_at DESC LIMIT ?",
                    (modem_id, limit),
                ).fetchall()
            else:
                rows = self.db.execute(
                    "SELECT m.peer, m.text, m.ts, m.direction, m.created_at, cnt.n, m.modem_id "
                    "FROM messages m "
                    "JOIN (SELECT modem_id, peer, MAX(id) AS max_id, COUNT(*) AS n FROM messages "
                    "      GROUP BY modem_id, peer) cnt "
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
                    "modem_id": r[6],
                }
                for r in rows
            ]

    def list_messages(
        self,
        peer: Optional[str] = None,
        limit: int = 200,
        modem_id: Optional[str] = None,
    ) -> List[Dict]:
        clauses: List[str] = []
        args: list = []
        if peer is not None:
            clauses.append("peer=?")
            args.append(peer)
        if modem_id and modem_id != "all":
            clauses.append("modem_id=?")
            args.append(modem_id)
        where = f"WHERE {' AND '.join(clauses)} " if clauses else ""
        args.append(limit)
        with self._lock:
            rows = self.db.execute(
                "SELECT id,direction,peer,ts,text,incomplete,status,created_at,modem_id "
                f"FROM messages {where}ORDER BY id DESC LIMIT ?",
                tuple(args),
            ).fetchall()
            if peer is not None:
                rows.reverse()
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
                    "modem_id": r[8],
                }
                for r in rows
            ]

    def max_message_id(self) -> int:
        with self._lock:
            row = self.db.execute("SELECT COALESCE(MAX(id), 0) FROM messages").fetchone()
            return int(row[0]) if row else 0

    def list_messages_since(
        self,
        after_id: int,
        limit: int = 100,
        modem_id: Optional[str] = None,
    ) -> List[Dict]:
        with self._lock:
            if modem_id and modem_id != "all":
                rows = self.db.execute(
                    "SELECT id,direction,peer,ts,text,incomplete,status,created_at,modem_id "
                    "FROM messages WHERE id>? AND modem_id=? ORDER BY id ASC LIMIT ?",
                    (after_id, modem_id, limit),
                ).fetchall()
            else:
                rows = self.db.execute(
                    "SELECT id,direction,peer,ts,text,incomplete,status,created_at,modem_id "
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
                    "modem_id": r[8],
                }
                for r in rows
            ]

    def update_call_peer(self, call_id: int, peer: str) -> None:
        with self._lock, self.db:
            self.db.execute("UPDATE calls SET peer=? WHERE id=?", (peer, call_id))

    def start_call(
        self,
        direction: str,
        peer: str,
        status: str,
        now: Optional[float] = None,
        modem_id: str = "default",
    ) -> int:
        now = time.time() if now is None else now
        with self._lock, self.db:
            return self.db.execute(
                "INSERT INTO calls(direction,peer,status,started_at,modem_id) VALUES(?,?,?,?,?)",
                (direction, peer or "(unknown)", status, now, modem_id),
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

    def list_calls(self, limit: int = 100, modem_id: Optional[str] = None) -> List[Dict]:
        with self._lock:
            if modem_id and modem_id != "all":
                rows = self.db.execute(
                    "SELECT id,direction,peer,status,started_at,answered_at,ended_at,duration_sec,modem_id "
                    "FROM calls WHERE modem_id=? ORDER BY started_at DESC LIMIT ?",
                    (modem_id, limit),
                ).fetchall()
            else:
                rows = self.db.execute(
                    "SELECT id,direction,peer,status,started_at,answered_at,ended_at,duration_sec,modem_id "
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
                    "modem_id": r[8],
                }
                for r in rows
            ]

    # -- contacts ---------------------------------------------------------
    def list_contacts(self) -> List[Dict]:
        with self._lock:
            rows = self.db.execute(
                "SELECT peer,name,note,updated_at FROM contacts ORDER BY LOWER(name), peer"
            ).fetchall()
            return [{"peer": r[0], "name": r[1], "note": r[2], "updated_at": r[3]} for r in rows]

    def contacts_map(self) -> Dict[str, str]:
        with self._lock:
            rows = self.db.execute("SELECT peer,name FROM contacts").fetchall()
            return {r[0]: r[1] for r in rows}

    def upsert_contact(self, peer: str, name: str, note: str = "", now: Optional[float] = None) -> Dict:
        p = peer.strip()
        n = name.strip()
        if not p or not n:
            raise ValueError("peer and name are required")
        t = time.time() if now is None else now
        nt = note.strip()
        with self._lock, self.db:
            self.db.execute(
                "INSERT INTO contacts(peer,name,note,updated_at) VALUES(?,?,?,?) "
                "ON CONFLICT(peer) DO UPDATE SET name=excluded.name, note=excluded.note, updated_at=excluded.updated_at",
                (p, n, nt, t),
            )
        return {"peer": p, "name": n, "note": nt, "updated_at": t}

    def delete_contact(self, peer: str) -> bool:
        with self._lock, self.db:
            cur = self.db.execute("DELETE FROM contacts WHERE peer=?", (peer.strip(),))
            return cur.rowcount > 0

    # -- signal history ---------------------------------------------------
    def record_signal(
        self,
        rssi_dbm: Optional[int],
        rsrp: Optional[int] = None,
        rsrq: Optional[int] = None,
        band: str = "",
        rat: str = "",
        now: Optional[float] = None,
        modem_id: str = "default",
    ) -> None:
        if rssi_dbm is None and rsrp is None:
            return
        t = time.time() if now is None else now
        with self._lock, self.db:
            self.db.execute(
                "INSERT INTO signal_history(ts,rssi_dbm,rsrp,rsrq,band,rat,modem_id) VALUES(?,?,?,?,?,?,?)",
                (t, rssi_dbm, rsrp, rsrq, band or "", rat or "", modem_id),
            )

    def list_signal_history(
        self,
        hours: int = 24,
        now: Optional[float] = None,
        modem_id: Optional[str] = None,
    ) -> List[Dict]:
        t = time.time() if now is None else now
        cutoff = t - hours * 3600
        with self._lock:
            if modem_id and modem_id != "all":
                rows = self.db.execute(
                    "SELECT ts,rssi_dbm,rsrp,rsrq,band,rat,modem_id FROM signal_history "
                    "WHERE ts>=? AND modem_id=? ORDER BY ts ASC",
                    (cutoff, modem_id),
                ).fetchall()
            else:
                rows = self.db.execute(
                    "SELECT ts,rssi_dbm,rsrp,rsrq,band,rat,modem_id FROM signal_history WHERE ts>=? ORDER BY ts ASC",
                    (cutoff,),
                ).fetchall()
            return [
                {
                    "ts": r[0],
                    "rssi_dbm": r[1],
                    "rsrp": r[2],
                    "rsrq": r[3],
                    "band": r[4],
                    "rat": r[5],
                    "modem_id": r[6],
                }
                for r in rows
            ]

    # -- search & dashboard stats ----------------------------------------
    def search_messages(
        self,
        query: str,
        limit: int = 100,
        modem_id: Optional[str] = None,
    ) -> List[Dict]:
        q = (query or "").strip()
        if not q:
            return self.list_messages(limit=limit, modem_id=modem_id)
        escaped = q.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        like = f"%{escaped}%"
        with self._lock:
            if modem_id and modem_id != "all":
                rows = self.db.execute(
                    "SELECT id,direction,peer,ts,text,incomplete,status,created_at,modem_id "
                    "FROM messages WHERE modem_id=? AND "
                    "(peer LIKE ? ESCAPE '\\' COLLATE NOCASE OR text LIKE ? ESCAPE '\\' COLLATE NOCASE) "
                    "ORDER BY id DESC LIMIT ?",
                    (modem_id, like, like, limit),
                ).fetchall()
            else:
                rows = self.db.execute(
                    "SELECT id,direction,peer,ts,text,incomplete,status,created_at,modem_id "
                    "FROM messages WHERE peer LIKE ? ESCAPE '\\' COLLATE NOCASE OR text LIKE ? ESCAPE '\\' COLLATE NOCASE "
                    "ORDER BY id DESC LIMIT ?",
                    (like, like, limit),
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
                    "modem_id": r[8],
                }
                for r in rows
            ]

    def latest_incoming_messages(
        self,
        limit: int = 20,
        modem_id: Optional[str] = None,
    ) -> List[Dict]:
        with self._lock:
            if modem_id and modem_id != "all":
                rows = self.db.execute(
                    "SELECT id,direction,peer,ts,text,incomplete,status,created_at,modem_id "
                    "FROM messages WHERE direction='in' AND modem_id=? ORDER BY id DESC LIMIT ?",
                    (modem_id, limit),
                ).fetchall()
            else:
                rows = self.db.execute(
                    "SELECT id,direction,peer,ts,text,incomplete,status,created_at,modem_id "
                    "FROM messages WHERE direction='in' ORDER BY id DESC LIMIT ?",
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
                    "modem_id": r[8],
                }
                for r in rows
            ]

    def stats_today(self, now: Optional[float] = None, modem_id: Optional[str] = None) -> Dict:
        t = time.time() if now is None else now
        local_dt = datetime.fromtimestamp(t, tz=timezone.utc).astimezone()
        start_of_day = local_dt.replace(hour=0, minute=0, second=0, microsecond=0).timestamp()
        with self._lock:
            if modem_id and modem_id != "all":
                in_today = self.db.execute(
                    "SELECT COUNT(*) FROM messages WHERE direction='in' AND created_at>=? AND modem_id=?",
                    (start_of_day, modem_id),
                ).fetchone()[0]
                out_today = self.db.execute(
                    "SELECT COUNT(*) FROM messages WHERE direction='out' AND created_at>=? AND modem_id=?",
                    (start_of_day, modem_id),
                ).fetchone()[0]
                calls_today = self.db.execute(
                    "SELECT COUNT(*) FROM calls WHERE started_at>=? AND modem_id=?",
                    (start_of_day, modem_id),
                ).fetchone()[0]
                total_messages = self.db.execute(
                    "SELECT COUNT(*) FROM messages WHERE modem_id=?", (modem_id,)
                ).fetchone()[0]
                total_calls = self.db.execute(
                    "SELECT COUNT(*) FROM calls WHERE modem_id=?", (modem_id,)
                ).fetchone()[0]
            else:
                in_today = self.db.execute(
                    "SELECT COUNT(*) FROM messages WHERE direction='in' AND created_at>=?", (start_of_day,)
                ).fetchone()[0]
                out_today = self.db.execute(
                    "SELECT COUNT(*) FROM messages WHERE direction='out' AND created_at>=?", (start_of_day,)
                ).fetchone()[0]
                calls_today = self.db.execute(
                    "SELECT COUNT(*) FROM calls WHERE started_at>=?", (start_of_day,)
                ).fetchone()[0]
                total_messages = self.db.execute("SELECT COUNT(*) FROM messages").fetchone()[0]
                total_calls = self.db.execute("SELECT COUNT(*) FROM calls").fetchone()[0]
        return {
            "in_today": int(in_today),
            "out_today": int(out_today),
            "calls_today": int(calls_today),
            "total_messages": int(total_messages),
            "total_calls": int(total_calls),
        }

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
            self.db.execute("DELETE FROM signal_history WHERE ts<?", (now - 48 * 3600,))
            self.db.execute(
                "DELETE FROM raw_parts WHERE seen_at<? AND COALESCE(last_seen, seen_at)<?",
                (now - HASH_MIN_AGE_DAYS * 86400, now - HASH_GONE_DAYS * 86400),
            )

    def close(self) -> None:
        with self._lock:
            self.db.close()
