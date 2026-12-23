import re
import sqlite3
import threading
from datetime import datetime, timedelta, timezone
from hashlib import sha256
from pathlib import Path
from typing import Callable, Literal

from jobpipe.schemas import JobPost
from jobpipe.score import Decision

Status = Literal["processing", "drafted", "approved", "sending", "sent", "skipped", "failed", "manual", "capped"]
_ACTIVE = ("processing", "drafted", "approved", "sending", "sent")
RETRY_HOURS = 48
DUPLICATE_DAYS = 30  # the same company and title, or the same address, counts as a new opening after this
CAPPED_HOURS = 96  # a post that waited this long for room under a daily limit is named to the owner instead
MAX_ATTEMPTS = 3  # a post that breaks this often (unreadable reply, render error) is left alone
QUIET_DAYS = 30  # how long the daily summary keeps naming a source that went silent
HASH_VERSION = 2  # raise it when post_hash changes: stored channel posts are then hashed again at the next start

# A link, also one written without https://. Without a path it counts only with a common ending, or "team.We need" would be a site.
_LINK = re.compile(r"(?:https?://|www\.)[!-~\w]+|(?<![\w.@-])[a-z0-9-]+(?:\.[a-z0-9-]+)+(?:/[!-~\w]+|(?<=\.com|\.net|\.org|\.edu|\.gov|\.app|\.dev|\.xyz)(?![\w-])"
                   r"|(?<=\.io|\.ai|\.eg|\.uk|\.sa|\.ae|\.qa|\.kw|\.de|\.eu|\.co)(?![\w-])|(?<=\.info|\.jobs|\.site|\.tech|\.link)(?![\w-])"
                   r"|(?<=\.online|\.agency)(?![\w-])|(?<=\.example)(?![\w-]))", re.I)
_ADDRESS = re.compile(r"(?<![a-z0-9._%+-])[a-z0-9._%+-]+@[a-z0-9.-]+\.[a-z]{2,}", re.I)
_NAME = re.compile(r"(?<![\w.])@\w{3,}")  # a Telegram contact
_TRACKING = re.compile(r"(?:utm_\w+|fbclid|gclid|igsh)=", re.I)

_SCHEMA = """
CREATE TABLE IF NOT EXISTS jobs (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  post_hash TEXT NOT NULL,
  source TEXT,
  text TEXT,
  apply_email TEXT,
  category TEXT,
  status TEXT NOT NULL,
  created_at TEXT NOT NULL,
  sent_at TEXT,
  dup_key TEXT,
  state_at TEXT,                              -- when the status last changed: how old an approval or a send is
  send_attempted INTEGER NOT NULL DEFAULT 0,  -- n8n took the draft at least once, so the email may have gone out
  version INTEGER NOT NULL DEFAULT 1,         -- which saved draft the newest card shows; a tap must name it
  attempts INTEGER NOT NULL DEFAULT 0,        -- how often this post itself broke
  payload TEXT,                               -- a board card as JSON, so it can be tried again
  card_at TEXT,                               -- when its Telegram card was posted; empty means the owner never saw it
  notice INTEGER NOT NULL DEFAULT 0,          -- this send ended badly and the owner has not been told yet
  title TEXT,                                 -- the matched role, to tell a repost from another job at the same address
  seal TEXT,                                  -- fingerprint of the current draft's files; the card's buttons carry the same one
  reasons TEXT                                -- why it was skipped, so a wrong skip can be found
);
CREATE TABLE IF NOT EXISTS alert_mails (      -- alert emails n8n has shown us; the ones not done are asked for again
  id TEXT PRIMARY KEY,
  done INTEGER NOT NULL DEFAULT 0,
  attempts INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_hash ON jobs(post_hash);
CREATE INDEX IF NOT EXISTS idx_apply ON jobs(apply_email, category);
"""


# Which status may follow which. A send needs an approval first; "sending" means n8n has taken the draft, so the job can no
# longer go back to drafted. Sent and skipped are final. A failed job moves on only if n8n had taken it: a late "sent" report
# corrects it, and the owner may tap Send again; if that second send cannot start it is failed again, never drafted. Failed and capped posts that were never drafted go through restart() instead.
_TRANSITIONS = {
    "processing": {"drafted", "manual", "failed"},
    "drafted": {"approved", "skipped", "failed"},
    "approved": {"sending", "drafted", "failed"},
    "sending": {"sent", "failed"},
    "failed": {"sent", "approved"},
}
_NEW_COLUMNS = {"dup_key": "TEXT", "state_at": "TEXT", "send_attempted": "INTEGER NOT NULL DEFAULT 0",
                "version": "INTEGER NOT NULL DEFAULT 1", "attempts": "INTEGER NOT NULL DEFAULT 0", "payload": "TEXT", "card_at": "TEXT", "title": "TEXT",
                "notice": "INTEGER NOT NULL DEFAULT 0", "seal": "TEXT", "reasons": "TEXT"}


class _Result:
    """What a statement returned, read in full while the connection lock was held."""

    def __init__(self, rows: list, lastrowid: int | None, rowcount: int):
        self._rows, self._next = rows, 0
        self.lastrowid, self.rowcount = lastrowid, rowcount

    def fetchone(self):
        if self._next >= len(self._rows):
            return None
        self._next += 1
        return self._rows[self._next - 1]

    def fetchall(self) -> list:
        rest, self._next = self._rows[self._next:], len(self._rows)
        return rest

    def __iter__(self):
        return iter(self.fetchall())


class _SharedConnection:
    """One sqlite connection used by all of the API's worker threads. sqlite3 raises "bad parameter or other API misuse" when
    two threads use a connection at once, so each statement runs under a lock and its rows are read before the lock is
    released. No thread ever touches the connection, or a live cursor, while another one does."""

    def __init__(self, path: str):
        self._conn = sqlite3.connect(path, check_same_thread=False, timeout=30)
        self._lock = threading.RLock()

    def execute(self, sql: str, args=()) -> _Result:
        with self._lock:
            cur = self._conn.execute(sql, args)
            return _Result(cur.fetchall(), cur.lastrowid, cur.rowcount)

    def executescript(self, script: str) -> None:
        with self._lock:
            self._conn.executescript(script)

    def commit(self) -> None:
        with self._lock:
            self._conn.commit()

    def rollback(self) -> None:
        with self._lock:
            self._conn.rollback()


class Store:
    def __init__(self, db_path: Path, clock: Callable[[], datetime] | None = None):
        Path(db_path).parent.mkdir(parents=True, exist_ok=True)
        self._conn = _SharedConnection(str(db_path))
        self._conn.executescript(_SCHEMA)
        self._clock = clock or (lambda: datetime.now(timezone.utc))
        self.data_dir = Path(db_path).parent
        self._out = self.data_dir / "out"
        self._upgrade(self._out)
        self._conn.execute("CREATE INDEX IF NOT EXISTS idx_dup ON jobs(dup_key)")
        self._conn.commit()

    def _upgrade(self, out_dir: Path) -> None:
        """Add the columns an older database lacks, all or nothing: the service and the approver may both start at the same
        moment, and a restart halfway must not leave a new column without its old facts."""
        self._conn.execute("BEGIN IMMEDIATE")
        try:
            self._add_columns(out_dir)
        except BaseException:
            self._conn.rollback()
            raise
        self._conn.commit()

    def _add_columns(self, out_dir: Path) -> None:
        have = {r[1] for r in self._conn.execute("PRAGMA table_info(jobs)")}
        for name, kind in _NEW_COLUMNS.items():
            if name not in have:
                self._conn.execute(f"ALTER TABLE jobs ADD COLUMN {name} {kind}")
        if "card_at" not in have:
            self._conn.execute("UPDATE jobs SET card_at=created_at WHERE status IN ('drafted','approved','sending','sent','manual')")
        if self._conn.execute("PRAGMA user_version").fetchall()[0][0] < HASH_VERSION:
            for job_id, text in self._conn.execute("SELECT id, text FROM jobs WHERE COALESCE(source,'') NOT LIKE 'board:%'").fetchall():
                self._conn.execute("UPDATE jobs SET post_hash=? WHERE id=?", (self.post_hash(text or ""), job_id))
            self._conn.execute(f"PRAGMA user_version={HASH_VERSION}")
        if "send_attempted" not in have:  # older versions kept this fact in marker files
            for marker in [*out_dir.glob("*/send_attempted"), *out_dir.glob("*/sending")]:
                if marker.parent.name.isdigit():
                    self._conn.execute("UPDATE jobs SET send_attempted=1 WHERE id=?", (int(marker.parent.name),))

    @staticmethod
    def destinations(text: str) -> list[str]:
        """The links, addresses and @names in a post, written one way: the letters of a link's path keep their case, which can matter."""
        found = set()
        for link in _LINK.findall(text):
            link = re.sub(r"^(?:https?://)?(?:www\.)?", "", link, flags=re.I)
            host = re.match(r"[^/?#]*", link).group(0)
            rest = link[len(host):]
            if "@" not in host:  # with a user part the real host is easy to misread: such a link counts exactly as written
                page, mark, query = rest.partition("?")
                query = "&".join(p for p in query.split("&") if not _TRACKING.match(p))
                rest = page + (mark + query if query else "")
            found.add((host.lower() + rest).rstrip("*.,;:!?)>]}\"'/&#"))
        text = _LINK.sub(" ", text)
        return sorted(found | {a.lower() for a in _ADDRESS.findall(text)} | {n.lower() for n in _NAME.findall(text)})

    @classmethod
    def post_hash(cls, text: str) -> str:
        """Spacing, case, emoji and punctuation do not make another post, but another link or address does."""
        words = _ADDRESS.sub(" ", _LINK.sub(" ", text))
        same = [re.sub(r"[\W_]+", " ", words.lower()).strip(), *cls.destinations(text)]
        return sha256("\n".join(same).encode("utf8", "replace")).hexdigest()

    def seen(self, text: str, board: bool = False) -> bool:
        """Already handled. A failed or capped post is not (it may be tried again) unless its email may have gone out.
        A board job's key matches only board rows and a post's text only channel rows, or a post could spell a key and hide that job."""
        row = self._conn.execute("SELECT 1 FROM jobs WHERE post_hash=? AND (COALESCE(source,'') LIKE 'board:%')=? "
                                 "AND (status NOT IN ('failed','capped') OR send_attempted=1) LIMIT 1",
                                 (self.post_hash(text), int(board))).fetchone()
        return row is not None

    def waiting_retry(self, key: str, board: bool = False) -> int | None:
        """The row of this same post if it is waiting for another try, so a second copy continues it instead of adding one."""
        row = self._conn.execute(
            "SELECT id FROM jobs WHERE post_hash=? AND (COALESCE(source,'') LIKE 'board:%')=? "
            "AND (status='capped' OR (status='failed' AND attempts<?)) AND send_attempted=0 LIMIT 1",
            (self.post_hash(key), int(board), MAX_ATTEMPTS)).fetchone()
        return row[0] if row else None

    def unfinished(self, key: str, board: bool = False) -> int | None:
        """The row an unexpected error left in the middle of its work."""
        row = self._conn.execute("SELECT id FROM jobs WHERE post_hash=? AND (COALESCE(source,'') LIKE 'board:%')=? AND status='processing' "
                                 "ORDER BY id DESC LIMIT 1", (self.post_hash(key), int(board))).fetchone()
        return row[0] if row else None

    def _ago(self, hours: float) -> str:
        return (self._clock() - timedelta(hours=hours)).isoformat()

    def add_job(self, text: str, source: str, job: JobPost, decision: Decision, status: Status, key: str | None = None,
                dup_key: str | None = None, payload: str | None = None, attempts: int = 0) -> int:
        category = decision.role.category if decision.role else None
        now = self._clock().isoformat()
        cur = self._conn.execute(
            "INSERT INTO jobs(post_hash, source, text, apply_email, category, status, created_at, state_at, dup_key, payload, attempts, title, reasons) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (self.post_hash(key or text), source, text, job.apply_email, category, status, now, now, dup_key, payload, attempts,
             decision.role.title if decision.role else None, ", ".join(decision.reasons)[:300] or None),
        )
        self._conn.commit()
        return cur.lastrowid

    def restart(self, job_id: int, job: JobPost, decision: Decision, status: Status, broke: bool = False) -> None:
        """Another try at a failed or capped post, in its own row: its age and its number of tries carry on."""
        self._conn.execute(
            "UPDATE jobs SET apply_email=?, category=?, title=?, reasons=?, status=?, state_at=?, card_at=NULL, attempts=attempts+? "
            "WHERE id=? AND status IN ('failed','capped') AND send_attempted=0",
            (job.apply_email, decision.role.category if decision.role else None, decision.role.title if decision.role else None,
             ", ".join(decision.reasons)[:300] or None, status, self._clock().isoformat(), int(broke), job_id))
        self._conn.commit()

    def pending_mails(self, ids: list[str]) -> list[str]:
        """Which of these alert emails (newest first) still have to be handled, oldest first. The very first look starts
        from now: what is already in the mailbox counts as handled."""
        if ids and self._conn.execute("SELECT 1 FROM alert_mails LIMIT 1").fetchone() is None:
            for mail_id in ids:
                self.mail_done(mail_id)
            return []
        done = {r[0] for r in self._conn.execute("SELECT id FROM alert_mails WHERE done=1").fetchall()}
        return [i for i in reversed(ids) if i not in done]

    def mail_done(self, mail_id: str) -> None:
        self._conn.execute("INSERT INTO alert_mails (id, done) VALUES (?, 1) ON CONFLICT(id) DO UPDATE SET done=1", (mail_id,))
        self._conn.commit()

    def mail_broke(self, mail_id: str) -> int:
        self._conn.execute("INSERT INTO alert_mails (id, attempts) VALUES (?, 1) ON CONFLICT(id) DO UPDATE SET attempts=attempts+1", (mail_id,))
        self._conn.commit()
        return self._conn.execute("SELECT attempts FROM alert_mails WHERE id=?", (mail_id,)).fetchone()[0]

    def count_attempt(self, job_id: int) -> int:
        self._conn.execute("UPDATE jobs SET attempts=attempts+1 WHERE id=?", (job_id,))
        self._conn.commit()
        return self._conn.execute("SELECT attempts FROM jobs WHERE id=?", (job_id,)).fetchone()[0]

    def mark_card(self, job_id: int) -> None:
        self._conn.execute("UPDATE jobs SET card_at=? WHERE id=?", (self._clock().isoformat(), job_id))
        self._conn.commit()

    def used_up(self) -> list[tuple[int, str, str]]:
        """Posts that will not be tried again but that the owner has not heard of: cut off too often, still failing after
        RETRY_HOURS, or waiting for room for CAPPED_HOURS. A post that got old while the PC was off gets one more try first."""
        return self._conn.execute(
            "SELECT id, source, text FROM jobs WHERE status IN ('failed','capped') AND send_attempted=0 "
            "AND ((status='failed' AND julianday(state_at)-julianday(created_at)>=?) OR attempts>=? OR (status='capped' AND created_at<?)) ORDER BY id",
            (RETRY_HOURS / 24, MAX_ATTEMPTS, self._ago(CAPPED_HOURS))).fetchall()

    def give_up(self, job_id: int) -> None:
        self._conn.execute("UPDATE jobs SET status='skipped', state_at=? WHERE id=? AND status IN ('failed','capped') AND send_attempted=0",
                           (self._clock().isoformat(), job_id))
        self._conn.commit()

    def fail_interrupted(self) -> int:
        """At service start: a post still "processing", or drafted without its card, was cut off by a crash or a rebuild.
        Hand it to the retry sweep."""
        cur = self._conn.execute("UPDATE jobs SET status='failed', attempts=attempts+1, state_at=? "
                                 "WHERE status='processing' OR (status='drafted' AND card_at IS NULL)",
                                 (self._clock().isoformat(),))
        self._conn.commit()
        return cur.rowcount

    def already_applied(self, apply_email: str, category: str) -> bool:
        """A draft or an email to this address for this kind of role in the last DUPLICATE_DAYS."""
        marks = ",".join("?" * len(_ACTIVE))
        row = self._conn.execute(
            f"SELECT 1 FROM jobs WHERE apply_email=? AND category=? AND (status IN ({marks}) OR send_attempted=1) "
            "AND MAX(created_at, COALESCE(sent_at,''))>=? LIMIT 1", (apply_email, category, *_ACTIVE, self._ago(24 * DUPLICATE_DAYS)),
        ).fetchone()
        return row is not None

    def titles_at(self, apply_email: str, days: float | None = None) -> set[str]:
        """The roles already drafted or sent to this address, ever or in the last `days`."""
        marks = ",".join("?" * len(_ACTIVE))
        return {(r[0] or "").strip().lower() for r in self._conn.execute(
            f"SELECT title FROM jobs WHERE apply_email=? AND (status IN ({marks}) OR send_attempted=1) "
            "AND MAX(created_at, COALESCE(sent_at,''))>=?", (apply_email, *_ACTIVE, self._ago(24 * days) if days else ""))}

    def set_status(self, job_id: int, status: Status, version: int | None = None, only_from: Status | None = None) -> bool:
        """Move a job along the approval flow. False when the move is not allowed (or the job does not exist). `version` makes
        the move depend on the draft the tapped card shows; one statement checks and changes, so two callers cannot both win."""
        previous = [p for p, nexts in _TRANSITIONS.items() if status in nexts]
        if only_from:
            previous = [p for p in previous if p == only_from]
        if not previous:
            return False
        now = self._clock().isoformat()
        cur = self._conn.execute(
            f"UPDATE jobs SET status=?, state_at=?, notice={int(status == 'failed')}, sent_at=COALESCE(?, sent_at), send_attempted=MAX(send_attempted, ?) "
            f"WHERE id=? AND status IN ({','.join('?' * len(previous))}) AND (status!='failed' OR send_attempted=1) AND version=COALESCE(?, version) "
            # an approval that cannot start goes back to a new card only when no earlier send of this job was under way
            "AND (status!='approved' OR ?='sending' OR send_attempted=?)",
            (status, now, now if status == "sent" else None, int(status == "sending"), job_id, *previous, version,
             status, int(status == "failed")))
        self._conn.commit()
        return cur.rowcount == 1

    def told(self, job_id: int) -> None:
        self._conn.execute("UPDATE jobs SET notice=0 WHERE id=?", (job_id,))
        self._conn.commit()

    def untold_sends(self) -> list[int]:
        """Sends that ended badly and whose warning did not reach the owner."""
        return [r[0] for r in self._conn.execute("SELECT id FROM jobs WHERE status='failed' AND send_attempted=1 AND notice=1 ORDER BY id")]

    def card_not_out(self, job_id: int) -> None:
        self._conn.execute("UPDATE jobs SET card_at=NULL WHERE id=?", (job_id,))
        self._conn.commit()

    def get_title(self, job_id: int) -> str | None:
        row = self._conn.execute("SELECT title FROM jobs WHERE id=?", (job_id,)).fetchone()
        return row[0] if row else None

    def get_version(self, job_id: int) -> int:
        row = self._conn.execute("SELECT version FROM jobs WHERE id=?", (job_id,)).fetchone()
        return row[0] if row else 1

    def folder(self, job_id: int, version: int) -> Path:
        return self._out / str(job_id) if version == 1 else self._out / str(job_id) / f"v{version}"

    def seal_of(self, job_id: int, version: int) -> str:
        """Fingerprint of a saved draft and its PDFs. Job numbers start again with a new database, this does not repeat."""
        files = sorted(p for p in self.folder(job_id, version).glob("*") if p.name == "draft.json" or p.suffix == ".pdf")
        return sha256(b"".join(p.name.encode() + sha256(p.read_bytes()).digest() for p in files)).hexdigest()[:16]

    def get_seal(self, job_id: int) -> str | None:
        """None for a draft from before seals existed."""
        row = self._conn.execute("SELECT seal FROM jobs WHERE id=?", (job_id,)).fetchone()
        return row[0] if row else None

    def set_version(self, job_id: int, version: int, seal: str | None = None) -> bool:
        """Make a newly written draft the current one. Refused once the owner has answered the card."""
        cur = self._conn.execute("UPDATE jobs SET version=?, seal=? WHERE id=? AND status IN ('processing','drafted')", (version, seal, job_id))
        self._conn.commit()
        return cur.rowcount == 1

    def older_than(self, status: str, minutes: float) -> list[int]:
        """Jobs that have been in a status for longer than this (rows from before the column existed count as old)."""
        return [r[0] for r in self._conn.execute("SELECT id FROM jobs WHERE status=? AND COALESCE(state_at,'')<? ORDER BY id",
                                                 (status, self._ago(minutes / 60)))]

    def get_status(self, job_id: int) -> str | None:
        row = self._conn.execute("SELECT status FROM jobs WHERE id=?", (job_id,)).fetchone()
        return row[0] if row else None

    def get_job(self, job_id: int) -> dict | None:
        row = self._conn.execute("SELECT id, text, source, status, apply_email FROM jobs WHERE id=?", (job_id,)).fetchone()
        return dict(zip(("id", "text", "source", "status", "apply_email"), row)) if row else None

    def day_stats(self, start_iso: str, end_iso: str) -> dict:
        """Counts for jobs created in [start, end), sends in that window, and every draft still unanswered."""
        q = self._conn.execute
        by_status = dict(q("SELECT status, COUNT(*) FROM jobs WHERE created_at>=? AND created_at<? GROUP BY status", (start_iso, end_iso)).fetchall())
        sent = q(
            "SELECT category, apply_email FROM jobs WHERE status='sent' AND sent_at>=? AND sent_at<? ORDER BY sent_at",
            (start_iso, end_iso),
        ).fetchall()
        waiting = q("SELECT COUNT(*) FROM jobs WHERE status='drafted'").fetchone()[0]
        boards = q(
            "SELECT substr(source,7), COUNT(*) FROM jobs WHERE source LIKE 'board:%' AND created_at>=? AND created_at<? "
            "GROUP BY source ORDER BY COUNT(*) DESC, source", (start_iso, end_iso)).fetchall()
        return {"by_status": by_status, "sent": sent, "waiting": waiting, "boards": boards}

    def seen_dup(self, dup_key: str) -> bool:
        """The same company and title already reached you (from another board)."""
        row = self._conn.execute(
            f"SELECT 1 FROM jobs WHERE dup_key=? AND status IN ({','.join('?' * len(_ACTIVE))},'manual') AND created_at>=? LIMIT 1",
            (dup_key, *_ACTIVE, self._ago(24 * DUPLICATE_DAYS))).fetchone()
        return row is not None

    def quiet_sources(self) -> list[tuple[str, str]]:
        """Channels and boards that delivered in the last QUIET_DAYS but not in the last 24 hours, with their last post's time."""
        return self._conn.execute(
            "SELECT source, MAX(created_at) FROM jobs WHERE source LIKE 'telegram:%' OR source LIKE 'whatsapp:%' OR source LIKE 'board:%' "
            "GROUP BY source HAVING MAX(created_at)<? AND MAX(created_at)>=? ORDER BY source", (self._ago(24), self._ago(24 * QUIET_DAYS))).fetchall()

    def for_retry(self, status: Status, limit: int, drafts: bool | None = None) -> list[tuple[int, str, str, str | None]]:
        """Failed or capped posts and board cards worth another try, the longest untouched first, so that two bad ones at
        the head cannot hold up the rest, and one per source in turn, so that a noisy channel cannot either. Never one whose email may have gone out."""
        kind = "" if drafts is None else f"AND apply_email IS {'NOT ' if drafts else ''}NULL "  # which daily limit it waits for
        return self._conn.execute(
            "SELECT id, source, text, payload FROM jobs WHERE status=? AND send_attempted=0 AND attempts<? AND state_at IS NOT NULL "
            "AND (source NOT LIKE 'board:%' OR payload IS NOT NULL) " + kind +
            "ORDER BY ROW_NUMBER() OVER (PARTITION BY source ORDER BY state_at, id), state_at, id LIMIT ?",
            (status, MAX_ATTEMPTS, limit)).fetchall()

    def manual_last_24h(self, category: str | None = None) -> int:
        since = self._ago(24)
        sql, args = "SELECT COUNT(*) FROM jobs WHERE status='manual' AND card_at>=?", [since]
        if category:
            sql, args = sql + " AND category=?", args + [category]
        return self._conn.execute(sql, args).fetchone()[0]

    def drafts_last_24h(self) -> int:
        """Draft cards posted, whatever became of them: skipping one does not make room for another."""
        return self._conn.execute("SELECT COUNT(*) FROM jobs WHERE status!='manual' AND card_at>=?",
                                  (self._ago(24),)).fetchone()[0]

    def sends_committed(self, exclude: int = 0) -> int:
        """Sent in the last 24 hours plus approved and still on their way: what the daily send limit must count. `exclude` is
        the job being tapped, whose own failed send must not block its second try."""
        return self.sent_last_24h(exclude) + self._conn.execute(
            "SELECT COUNT(*) FROM jobs WHERE status IN ('approved', 'sending') AND id!=?", (exclude,)).fetchone()[0]

    def sent_last_24h(self, exclude: int = 0) -> int:
        """Emails that went out, or may have: a send that ended in an error still counts."""
        since = self._ago(24)
        return self._conn.execute("SELECT COUNT(*) FROM jobs WHERE id!=? AND ((status='sent' AND sent_at>=?) OR "
                                  "(status='failed' AND send_attempted=1 AND state_at>=?))", (exclude, since, since)).fetchone()[0]
