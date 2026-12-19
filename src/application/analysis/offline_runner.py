"""Mac offline weekly experiments only. No production launcher, CLI, IM or scheduler."""

from datetime import datetime, timezone
import fcntl
import json
import os
from pathlib import Path
import sqlite3
import tempfile
import time
from uuid import uuid4

from .contracts import canonical_json_bytes, canonical_json_sha256, is_sha256_hex, sha256_bytes
from .offline_budget import Budget, PRICE, Refused, connect, transaction
from .trial_1b0.fake_proxy import (
    FakeModelUpstreamServer,
    PeerIdentity,
    TrialAuthProxyServer,
    TrialProxyRunAuth,
    build_fake_responses_json,
)
from .trial_1b0.loopback_adapter import _UnixHTTPConnection

QUESTION = "Review weekly boundaries, direction rejections and missing evidence."
MODEL = "offline-fixture"
MAX_RESULT = 65536
ACTIVE = ("starting", "running", "validating", "cancelling")
SCHEMA = """
CREATE TABLE IF NOT EXISTS analysis_run(
 run_id TEXT PRIMARY KEY, request_id TEXT UNIQUE, request_digest TEXT, kind TEXT,
 scope TEXT, snapshot_sha256 TEXT, versions_sha256 TEXT, source_ref TEXT, auth_ref TEXT,
 state TEXT, epoch INTEGER, boot_id TEXT, deadline REAL, unit_ref TEXT, budget_ref TEXT,
 cancel_at REAL, wrapper_exit INTEGER, runtime_exit INTEGER, result_sha256 TEXT,
 receipt_sha256 TEXT, manifest_sha256 TEXT, reason_code TEXT, created TEXT, updated TEXT,
 reconciliation TEXT);
CREATE UNIQUE INDEX IF NOT EXISTS one_active ON analysis_run((1))
 WHERE state IN ('starting','running','validating','cancelling','interrupted');
CREATE TABLE IF NOT EXISTS analysis_event(
 seq INTEGER PRIMARY KEY, run_id TEXT REFERENCES analysis_run, epoch INTEGER,
 utc TEXT, code TEXT, actor_ref TEXT, evidence_digest TEXT);
"""


def binding(export):
    snapshot = {"snapshot": export.snapshot, "facts": export.facts}
    auth = export.authorization
    scope = export.snapshot["scope"]
    versions = export.trusted_versions
    if (
        export.snapshot["kind"] != "weekly"
        or scope["account_alias"] != auth.account_alias
        or scope["market"] != auth.market
        or versions["scope_manifest_sha256"] != auth.manifest_sha256
        or versions["config_generation_id"] != auth.config_generation_id
        or versions["config_sha256"] != auth.config_sha256
        or versions["source_run_id"] != auth.source_run_id
        or canonical_json_sha256(snapshot) != export.snapshot_sha256
        or export.snapshot_sha256 != versions["snapshot_sha256"]
        or canonical_json_sha256(versions) != export.trusted_versions_sha256
    ):
        raise Refused("source binding")
    return canonical_json_sha256(
        [
            versions,
            QUESTION,
            MODEL,
            PRICE,
            MAX_RESULT,
            "no-cli",
            "no-image",
            "trial-proxy-json-r1",
            "result.v1",
            "receipt.v1",
        ]
    )


class OfflineRunner:
    """One local owner per isolated directory. Re-export on every authority boundary."""

    instructions = QUESTION

    def __init__(
        self,
        root: Path,
        export_current,
        *,
        per_run=300000,
        daily=600000,
        clock=time.monotonic,
        utc=lambda: datetime.now(timezone.utc),
    ):
        self.root = root / "om-offline"
        self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.export_current, self.clock, self.utc = export_current, clock, utc
        self.boot = uuid4().hex
        task_db = self.root / "analysis_runner.sqlite3"
        cost_db = self.root / "om-analysis-budget" / "budget.sqlite3"
        if any(p.is_symlink() for p in (self.root, task_db, cost_db.parent, cost_db)):
            raise Refused("linked offline storage")
        if task_db.exists() != cost_db.exists():
            raise Refused("incomplete database pair")
        # A second opener must not recover and revoke a still-owned job.
        self._owner = (self.root / "owner.lock").open("a")
        try:
            fcntl.flock(self._owner, fcntl.LOCK_EX | fcntl.LOCK_NB)
            reopening = task_db.exists()
            if reopening and (not task_db.stat().st_size or not cost_db.stat().st_size):
                raise Refused("empty runner or budget database")
            self.db = connect(task_db)
            if not reopening:
                self.db.executescript(SCHEMA)
            self.budget = Budget(cost_db.parent, per_run, daily, initialize=not reopening)
            # Only a crash before reserve confirmation can legitimately lack a
            # reservation. A running event survives subsequent interruption.
            if reopening:
                self._verify_reservations()
            self.proxies = {}
            self.signals = []
            self.live = set()
            self.recover()
        except BaseException:
            if hasattr(self, "budget"):
                self.budget.db.close()
            if hasattr(self, "db"):
                self.db.close()
            self._owner.close()
            raise

    def _verify_reservations(self):
        confirmed = self.db.execute("""
            SELECT r.run_id,r.epoch,r.versions_sha256 FROM analysis_run r
            JOIN analysis_event e ON r.run_id=e.run_id AND r.epoch=e.epoch
            WHERE e.code='running'""")
        for rid, epoch, versions in confirmed:
            reservation = self.budget.get((rid, epoch))
            if not reservation or reservation["versions"] != versions:
                raise Refused("missing or mismatched confirmed budget")

    def close(self):
        for proxy in self.proxies.values():
            proxy.revoke()
        self.budget.db.close()
        self.db.close()
        self._owner.close()

    def row(self, run_id):
        row = self.db.execute("SELECT * FROM analysis_run WHERE run_id=?", (run_id,)).fetchone()
        if not row:
            raise Refused("unknown run")
        return row

    def _move(self, key, states, target, *, actor="runner", evidence=None, **fields):
        # Caller holds the runner transaction. Field names are internal constants.
        fields.update(state=target, updated=self.utc().isoformat())
        assignments = ",".join(f"{k}=?" for k in fields)
        slots = ",".join("?" for _ in states)
        if not self.db.execute(
            f"""UPDATE analysis_run SET {assignments}
                WHERE run_id=? AND epoch=? AND state IN ({slots})""",
            (*fields.values(), *key, *states),
        ).rowcount:
            raise Refused("state or epoch conflict")
        self.db.execute(
            """INSERT INTO analysis_event(run_id,epoch,utc,code,actor_ref,evidence_digest)
            VALUES (?,?,?,?,?,?)""",
            (*key, fields["updated"], target, actor, evidence),
        )

    def submit(self, request_id):
        if not isinstance(request_id, str) or not request_id or len(request_id) > 128:
            raise Refused("invalid request")
        export = self.export_current()
        versions = binding(export)
        scope = canonical_json_bytes(export.snapshot["scope"]).decode()
        digest = canonical_json_sha256(["weekly", scope, versions])
        request_ref = sha256_bytes(request_id.encode())
        with transaction(self.db):
            old = self.db.execute("SELECT * FROM analysis_run WHERE request_id=?", (request_ref,)).fetchone()
            if old:
                if old["request_digest"] != digest:
                    raise Refused("request conflict")
                return old["run_id"]
            rid = uuid4().hex
            self.db.execute(
                """INSERT INTO analysis_run
                (run_id,request_id,request_digest,kind,scope,snapshot_sha256,versions_sha256,
                source_ref,auth_ref,state,epoch,created) VALUES (?,?,?,'weekly',?,?,?,?,?,'queued',1,?)""",
                (
                    rid,
                    request_ref,
                    digest,
                    scope,
                    export.snapshot_sha256,
                    versions,
                    canonical_json_sha256(export.trusted_versions),
                    export.authorization.manifest_sha256,
                    self.utc().isoformat(),
                ),
            )
            self._move((rid, 1), ("queued",), "queued")
            return rid

    def current(self, key, state):
        row = self.row(key[0])
        if (
            row["epoch"] != key[1]
            or row["state"] != state
            or row["boot_id"] != self.boot
            or self.clock() >= row["deadline"] - 5
        ):
            raise Refused("inactive or expired")
        return row

    def source(self, row):
        export = self.export_current()
        if binding(export) != row["versions_sha256"]:
            raise Refused("authorization or source changed")
        return export

    def start(self, run_id):
        key = (run_id, 1)
        if self.budget.pending():
            raise Refused("unresolved reservation")
        with transaction(self.db):
            if self.db.execute("""SELECT 1 FROM analysis_run WHERE state IN
                    ('starting','running','validating','cancelling','interrupted')""").fetchone():
                raise Refused("busy")
            self._move(
                key,
                ("queued",),
                "starting",
                boot_id=self.boot,
                deadline=self.clock() + 180,
                unit_ref=f"fixture-{run_id}",
                budget_ref=canonical_json_sha256(key),
            )
        try:
            row = self.current(key, "starting")
            data = self.input_bytes(row)
            cap = len(data) + MAX_RESULT
            if len(data) > 131072:
                raise Refused("input too large")
            self.budget.reserve(key, row["versions_sha256"], self.utc(), cap)
            with transaction(self.db):
                self.current(key, "starting")
                self._move(key, ("starting",), "running")
            self.live.add(key)
            return key
        except Exception:
            self.fail(key)
            raise

    def input_bytes(self, row):
        export = self.source(row)
        return canonical_json_bytes(
            {
                "snapshot": export.snapshot,
                "facts": export.facts,
                "run_id": row["run_id"],
                "snapshot_sha256": row["snapshot_sha256"],
            }
        )

    def exchange(self, key, fixture):
        """One synthetic worker with a local-only upstream. Never accepts argv, URLs or keys."""
        self.tick(key)
        row = self.current(key, "running")
        try:
            data = self.input_bytes(row)
            reply = build_fake_responses_json(fixture)
            upstream = FakeModelUpstreamServer(handler=lambda _: (200, {"Content-Type": "application/json"}, reply))
        except Exception:
            self.fail(key)
            raise
        try:
            with tempfile.TemporaryDirectory(dir="/tmp", prefix="om-off-") as tmp:
                host, port = upstream.start()
                unit = f"om-analysis@{key[0]}.service"
                auth = TrialProxyRunAuth(
                    *key,
                    os.getuid(),
                    unit,
                    MODEL,
                    expected_input_sha256=sha256_bytes(data),
                    expected_instructions_sha256=sha256_bytes(self.instructions.encode()),
                    deadline_monotonic=time.monotonic() + max(0, row["deadline"] - 5 - self.clock()),
                )
                proxy = TrialAuthProxyServer(
                    socket_path=Path(tmp) / "model.sock",
                    run_auth=auth,
                    upstream_host=host,
                    upstream_port=port,
                    peer_inspector=lambda _: PeerIdentity(
                        os.getpid(), os.getuid(), os.getgid(), f"0::/omanalysis.slice/{unit}", False
                    ),
                )
                self.proxies[key] = proxy
                conn = _UnixHTTPConnection(str(proxy.socket_path), timeout=3)
                try:
                    proxy.start()
                    self.current(key, "running")
                    self.budget.send_once(key)
                    conn.request(
                        "POST",
                        "/v1/responses",
                        body=canonical_json_bytes(
                            {
                                "model": MODEL,
                                "instructions": self.instructions,
                                "input": data.decode(),
                                "stream": False,
                                "store": False,
                            }
                        ),
                        headers={"Authorization": "Bearer dummy", "Content-Type": "application/json"},
                    )
                    response = conn.getresponse()
                    body = response.read()
                    if response.status != 200 or len(upstream.captured_requests) != 1:
                        raise Refused("fixture rejected")
                    raw = json.loads(body)["output"][0]["content"][0]["text"].encode()
                    digest = sha256_bytes(raw)
                    if len(raw) > MAX_RESULT or proxy.audit_events[0].result_sha256 != digest:
                        raise Refused("unverified response")
                    self.budget.settle(key, len(data) + len(raw), digest)
                finally:
                    conn.close()
                    proxy.stop()
                    self.proxies.pop(key, None)
        except Exception:
            self.fail(key)
            raise
        finally:
            upstream.stop()
        self.finish(key, digest, wrapper_exit=0, runtime_exit=0)
        return raw

    def finish(self, key, digest, *, wrapper_exit, runtime_exit):
        self.tick(key)
        row = self.current(key, "running")
        budget = self.budget.get(key)
        if (
            not budget
            or budget["state"] != "settled"
            or key in self.proxies
            or budget["versions"] != row["versions_sha256"]
            or budget["proof"] != canonical_json_sha256([*key, "settled", budget["amount"], digest])
            or not is_sha256_hex(digest)
            or type(wrapper_exit) is not int
            or wrapper_exit != 0
            or type(runtime_exit) is not int
            or runtime_exit != 0
        ):
            self.fail(key)
            raise Refused("unclean exit")
        self.live.discard(key)
        self.tick(key)
        with transaction(self.db):
            self.current(key, "running")
            self._move(
                key,
                ("running",),
                "validating",
                wrapper_exit=wrapper_exit,
                runtime_exit=runtime_exit,
                result_sha256=digest,
                evidence=budget["proof"],
            )

    def _revoke(self, key):
        if key in self.proxies:
            self.proxies[key].revoke()
        try:
            record = self.budget.revoke(key)
            return record is None or record["amount"] is not None
        except sqlite3.Error:
            return False

    def _clean_files(self, key):
        """Bare exchanges are in memory. The draft owner also checks its disk output."""

    def _clean(self, key):
        try:
            self._clean_files(key)
        except (OSError, ValueError):
            return False
        return True

    def fail(self, key):
        row = self.row(key[0])
        if row["epoch"] != key[1] or row["state"] not in ACTIVE:
            return
        self.live.discard(key)
        clean = self._revoke(key) and key not in self.proxies and self._clean(key)
        if row["state"] == "cancelling":
            self.tick(key)
            return
        with transaction(self.db):
            self._move(
                key, ("starting", "running", "validating"), "failed" if clean else "interrupted", reason_code="failure"
            )

    def cancel(self, key):
        self.tick(key, cancel=True)

    def tick(self, key, *, cancel=False):
        """Deterministic watchdog step. Signals describe the simulated group only."""
        now = self.clock()
        with transaction(self.db):
            row = self.row(key[0])
            if row["epoch"] != key[1]:
                raise Refused("stale epoch")
            if cancel and row["state"] == "queued":
                self._move(key, ("queued",), "cancelled", cancel_at=now, reason_code="cancelled")
                return
            if row["state"] not in ACTIVE:
                return
            if row["state"] != "cancelling":
                expired = now >= row["deadline"] - 5
                if not expired and not cancel:
                    return
                self._move(
                    key, ACTIVE, "cancelling", cancel_at=now, reason_code="timed_out" if expired else "cancelled"
                )
                self.signals.append((key, "TERM"))
        row = self.row(key[0])
        known = self._revoke(key)
        limit = min(row["cancel_at"] + 5, row["deadline"])
        if now >= limit and key in self.live:
            self.signals.append((key, "KILL"))
            self.live.discard(key)
        clean = known and key not in self.live and key not in self.proxies and self._clean(key)
        if clean or now >= limit:
            with transaction(self.db):
                self._move(key, ("cancelling",), row["reason_code"] if clean else "interrupted")

    def recover(self):
        for row in self.db.execute(
            "SELECT * FROM analysis_run WHERE state IN ('starting','running','validating','cancelling')"
        ):
            key = row["run_id"], row["epoch"]
            with transaction(self.db):
                self._move(key, ACTIVE, "interrupted", reason_code=row["reason_code"] or "lost_owner")
            self._revoke(key)

    def reconcile(self, key, amount, evidence, actor):
        row = self.row(key[0])
        if (
            actor != "offline-reviewer"
            or not is_sha256_hex(evidence)
            or type(amount) is not int
            or amount < 0
            or row["epoch"] != key[1]
            or key in self.live
            or key in self.proxies
        ):
            raise Refused("invalid review")
        decision = canonical_json_sha256([*key, amount, evidence, actor])
        if row["state"] == "interrupted_checked" and row["reconciliation"] == decision:
            return
        if row["state"] != "interrupted":
            raise Refused("not interrupted")
        item = self.budget.get(key)
        if item is None:
            self._verify_reservations()
        if item and (
            (item["amount"] is not None and item["amount"] != amount)
            or amount > item["cap"]
            or (item["state"] == "held" and amount)
        ):
            raise Refused("settlement conflict")
        item = self.budget.revoke(key)
        if item is None and amount:
            raise Refused("missing reservation")
        proof = (
            self.budget.settle(key, amount, evidence, manual=True) if item else canonical_json_sha256([*key, "absent"])
        )
        self._clean_files(key)
        with transaction(self.db):
            self._move(
                key, ("interrupted",), "interrupted_checked", reconciliation=decision, actor=actor, evidence=proof
            )
