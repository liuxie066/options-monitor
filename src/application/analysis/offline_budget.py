"""Synthetic, one-call proxy accounting. No provider or business database."""

from contextlib import contextmanager
from datetime import timedelta, timezone
from pathlib import Path
import sqlite3

from .contracts import canonical_json_sha256, is_sha256_hex


class Refused(ValueError):
    pass


@contextmanager
def transaction(db):
    db.execute("BEGIN IMMEDIATE")
    try:
        yield
        db.commit()
    except BaseException:
        db.rollback()
        raise


def connect(path: Path):
    db = sqlite3.connect(path, timeout=1, isolation_level=None)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA foreign_keys=ON")
    return db


SHANGHAI = timezone(timedelta(hours=8))
PRICE = "synthetic-byte-v1"


class Budget:
    """Amounts are integer fixture units. Hold the full cap until usage is known."""

    def __init__(self, directory, per_run, daily, *, initialize=True):
        if not all(type(n) is int and 0 < n <= 10**12 for n in (per_run, daily)):
            raise Refused("invalid limits")
        self.per_run, self.daily = per_run, daily
        directory.mkdir(mode=0o700, exist_ok=True)
        self.db = connect(directory / "budget.sqlite3")
        if not initialize:
            if (
                self.db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='reservation'").fetchone()
                is None
            ):
                self.db.close()
                raise Refused("missing budget table")
            return
        self.db.execute("""CREATE TABLE IF NOT EXISTS reservation(
            run_id TEXT, epoch INTEGER, versions TEXT NOT NULL, price TEXT NOT NULL,
            first_day TEXT, last_day TEXT, cap INTEGER, request_limit INTEGER,
            requests INTEGER DEFAULT 0, state TEXT, amount INTEGER, proof TEXT,
            PRIMARY KEY(run_id,epoch))""")

    def get(self, key):
        return self.db.execute("SELECT * FROM reservation WHERE run_id=? AND epoch=?", key).fetchone()

    def pending(self):
        return [
            tuple(r)
            for r in self.db.execute(
                "SELECT run_id,epoch FROM reservation WHERE state IN ('held','in_flight','unknown')"
            )
        ]

    def reserve(self, key, versions, start, cap):
        if type(cap) is not int or not 0 < cap <= self.per_run or not is_sha256_hex(versions):
            raise Refused("run cap")
        first = start.astimezone(SHANGHAI).date().isoformat()
        last = (start.astimezone(SHANGHAI) + timedelta(seconds=180)).date().isoformat()
        terms = (versions, PRICE, first, last, cap, 1)
        with transaction(self.db):
            old = self.get(key)
            if old:
                if tuple(old)[2:8] != terms:
                    raise Refused("reservation conflict")
                return old
            for day in {first, last}:
                # Unresolved amounts remain held even beyond the original days.
                used = self.db.execute(
                    """SELECT COALESCE(SUM(COALESCE(amount,cap)),0)
                    FROM reservation WHERE amount IS NULL OR ? BETWEEN first_day AND last_day""",
                    (day,),
                ).fetchone()[0]
                if used + cap > self.daily:
                    raise Refused("daily cap")
            self.db.execute(
                """INSERT INTO reservation
                (run_id,epoch,versions,price,first_day,last_day,cap,request_limit,state)
                VALUES (?,?,?,?,?,?,?,?,'held')""",
                (*key, *terms),
            )
            return self.get(key)

    def send_once(self, key):
        with transaction(self.db):
            if not self.db.execute(
                """UPDATE reservation SET requests=requests+1,state='in_flight'
                WHERE run_id=? AND epoch=? AND state='held' AND requests<request_limit""",
                key,
            ).rowcount:
                raise Refused("not reserved or replay")

    def revoke(self, key):
        with transaction(self.db):
            row = self.get(key)
            if not row:
                return None
            if row["state"] == "held":
                self._close(key, "released", 0, "not_sent")
            elif row["state"] == "in_flight":
                self.db.execute("UPDATE reservation SET state='unknown' WHERE run_id=? AND epoch=?", key)
            return self.get(key)

    def _close(self, key, state, amount, evidence):
        proof = canonical_json_sha256([*key, state, amount, evidence])
        self.db.execute(
            "UPDATE reservation SET state=?,amount=?,proof=? WHERE run_id=? AND epoch=?", (state, amount, proof, *key)
        )
        return proof

    def settle(self, key, amount, evidence, *, manual=False):
        with transaction(self.db):
            row = self.get(key)
            if not row or not is_sha256_hex(evidence) or type(amount) is not int or not 0 <= amount <= row["cap"]:
                raise Refused("invalid usage")
            if row["amount"] is not None:
                if row["amount"] != amount:
                    raise Refused("settlement conflict")
                return row["proof"]
            if row["state"] not in ("in_flight", "unknown"):
                raise Refused("not sent")
            if manual:
                state = "reconciled_consumed" if amount else "reconciled_released"
            else:
                state = "settled_late" if row["state"] == "unknown" else "settled"
            return self._close(key, state, amount, evidence)
