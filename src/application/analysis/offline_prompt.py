"""Mac-only synthetic consumer. No channel registration, background service or real send."""

from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
import json
import math
from pathlib import Path
import sqlite3
import time
from uuid import uuid4

from src.application.agent_tool_config import load_runtime_config
from src.application.analysis_routing import (
    analysis_control_replacement,
    classify_sensitive_routing,
    parse_strict_prompt,
    REDACTED_ANALYSIS_PROMPT,
    REDACTED_ANALYSIS_CONTROL,
    sha256_utf8,
)
from src.application.bot.config_scope import resolve_replay_authorization, resolve_trusted_config_scope
from src.application.bot.control.audit import InboundAuditStore, build_command_id, _insert_record
from src.application.bot.control.config_loader import load_bot_read_scope
from src.application.bot.control.policy import check_reply_authorization
from src.application.bot.host_schema import _minimal_expiry_authorization_json
from src.application.bot.host_store import BotHostStore
from src.application.channels.wechat_clawbot.state_store import WechatClawbotStateStore
from .contracts import canonical_json_sha256 as digest
from .offline_budget import transaction, Refused
from .offline_instant import instant_input, question_text
from .offline_prompt_runner import PromptRunner
from .scope_manifest import VerifiedScopeAuthorization


@dataclass(frozen=True, repr=False)
class FixtureGrant:
    scope: VerifiedScopeAuthorization
    transport: str
    config_path: str
    bot_config_path: str
    expires: float


@dataclass(frozen=True)
class Status:
    code: str
    command: str | None = None


def envelope(target, text):
    # Only opaque commitments enter SQLite, including for synthetic WeChat contexts.
    data = {**target, "text": digest([target, text])}
    if "context_token" in target:
        data["context_token"] = digest(target["context_token"])
    return data


def identity(req):
    return req.channel, req.sender_id, req.conversation_id


def target_for(req):
    if req.channel == "feishu":
        return dict(message_id=req.message_id, reply_in_thread=False)
    ctx = req.reply_context
    token = ctx.get("context_token")
    if not token or ctx.get("group_id") or ctx.get("to_user_id") != req.sender_id:
        raise Refused("private binding")
    bindings = WechatClawbotStateStore(Path(ctx["state_dir"])).load_bindings()["bindings"]
    matches = [b for b in bindings.values() if b.get("to_user_id") == req.sender_id and not b.get("group_id")]
    if len(matches) != 1 or matches[0].get("context_token") != token:
        raise Refused("context changed")
    return dict(to_user_id=req.sender_id, context_token=token, group_id=None)


def commitment(record):
    return digest(
        [
            record["delivery_key"],
            record["payload_sha256"],
            _minimal_expiry_authorization_json(record["authorization_json"]),
        ]
    )


class OfflinePrompts:
    """Single event-loop owner. Clock, authority directory and sealed projections are test fixtures."""

    def __init__(self, root, grants, latest, *, clock=time.monotonic, utc=lambda: datetime.now(timezone.utc), **limits):
        self.clock, self.utc, self.grants, self.latest = clock, utc, grants, latest
        self._clock_anchor = clock()
        self._store_utc_anchor = max(datetime.now(timezone.utc), utc())
        self.handles = {}
        self.outgoing = {}
        self.sent = []
        self.unresolved = {}
        self.runner = PromptRunner(root, self._current, clock=clock, utc=utc, **limits)
        try:
            self.store = BotHostStore(self.runner.root / "private_im.sqlite3")
            self.store._ensure_schema()
            InboundAuditStore(self.store.path)._ensure_schema()
            self.im = self.store._connect()
            self.im.row_factory = sqlite3.Row
            self.im.execute("PRAGMA busy_timeout=0")
            self.im.executescript("""
                CREATE TABLE IF NOT EXISTS private_handoff(
                  cid TEXT PRIMARY KEY,session TEXT,control_scope TEXT,authority TEXT,deadline REAL,
                  epoch INTEGER NOT NULL,state TEXT,run_id TEXT UNIQUE,delivery TEXT UNIQUE, proof TEXT);
                CREATE UNIQUE INDEX IF NOT EXISTS one_session ON private_handoff(session) WHERE state='pending';
            """)
            # No memory handles survive a restart. Do not guess delivery or rebuild a question.
            with transaction(self.im):
                self.im.execute("UPDATE private_handoff SET state='lost' WHERE state='pending'")
                self.im.execute("""UPDATE bot_reply_outbox SET payload_json='{}',
                    status=CASE WHEN status='delivering' THEN 'delivery_unknown' ELSE 'terminal_failed' END
                    WHERE reply_route='analysis' AND status IN ('pending','delivering','retryable_failed')""")
            self.store.purge_expired_replies()
            self._recover_mirror()
        except BaseException:
            self.runner.close()
            raise

    def _recover_mirror(self):
        # Only reconcile proven non-starts or a settled, already committed reply.
        runner = self.runner
        for r in runner.db.execute("SELECT * FROM analysis_run WHERE kind='instant' AND state='interrupted'"):
            key = r["run_id"], r["epoch"]
            budget = runner.budget.get(key)
            sent = self.im.execute(
                """SELECT h.proof,h.cid,o.* FROM private_handoff h JOIN bot_reply_outbox o
                ON h.delivery=o.delivery_key WHERE h.run_id=? AND h.epoch=? AND h.state='reply_committed'""",
                key,
            ).fetchone()
            ran = runner.db.execute(
                "SELECT 1 FROM analysis_event WHERE run_id=? AND epoch=? AND code='running'", key
            ).fetchone()
            if not ran and (not budget or budget["state"] == "released"):
                target = "failed"
            elif (
                sent
                and sent["proof"] == commitment(sent)
                and sent["delivery_key"] == sent["channel"] + ":" + sent["cid"]
                and budget
                and budget["state"] == "settled"
                and r["result_sha256"]
                and budget["proof"] == digest([*key, "settled", budget["amount"], r["result_sha256"]])
            ):
                target = "completed"
            else:
                continue
            with transaction(runner.db):
                runner._move(key, ("interrupted",), target, actor="recovery")

    def _store_now_iso(self) -> str:
        elapsed = self.clock() - self._clock_anchor
        return (self._store_utc_anchor + timedelta(seconds=elapsed)).isoformat()

    def close(self):
        self.handles.clear()
        self.outgoing.clear()
        self.im.close()
        self.runner.close()

    def row(self, cid):
        return self.im.execute("SELECT * FROM private_handoff WHERE cid=?", (cid,)).fetchone()

    def _authorize(self, req):
        candidates = self.grants.get(identity(req), ())
        if len(candidates) != 1:
            raise Refused("not uniquely authorized")
        grant = candidates[0]
        ctx = req.reply_context or {}
        if (
            not grant.transport
            or ctx.get("reply_sender_identity") != grant.transport
            or not math.isfinite(grant.expires)
            or self.clock() >= grant.expires
            or (req.config_path, req.bot_config_path) != (grant.config_path, grant.bot_config_path)
            or (
                req.channel == "wechat"
                and (
                    not isinstance(ctx.get("state_dir"), str)
                    or not ctx["state_dir"]
                    or str(Path(ctx["state_dir"]).resolve()) != grant.transport
                )
            )
        ):
            raise Refused("authority")
        market = grant.scope.market.lower()
        if resolve_trusted_config_scope(config_path=req.config_path, config_key=req.config_key)[
            0
        ] != market or load_bot_read_scope(config_path=req.bot_config_path, primary_market=market)[0] != {market}:
            raise Refused("market")
        _, config = load_runtime_config(config_key=None, config_path=req.config_path)
        if grant.scope.real_account not in config["accounts"]:
            raise Refused("account")
        auth = resolve_replay_authorization(req)
        target = target_for(req)
        if not auth.get("scope") or (req.channel == "wechat" and not auth.get("binding_generation")):
            raise Refused("unverified")
        return (
            grant,
            auth,
            target,
            digest(
                [
                    auth,
                    target,
                    grant.scope.manifest_sha256,
                    grant.scope.account_alias,
                    grant.scope.real_account,
                    grant.scope.market,
                    grant.scope.config_generation_id,
                    grant.scope.config_sha256,
                ]
            ),
        )

    def _valid(self, req, authority, record):
        try:
            grant, auth, target, ref = self._authorize(req)
            if ref != authority:
                return False
            check_reply_authorization(
                record,
                channel=req.channel,
                current_allowed_senders=lambda: f"{req.channel}:{req.sender_id}",
                config_key=req.config_key,
                config_path=req.config_path,
                bot_config_path=req.bot_config_path,
                transport_identity=grant.transport,
                allow_unscoped=False,
            )
            return True
        except Exception:
            return False

    def _gate(self, req):
        grant, auth, target, ref = self._authorize(req)
        from src.application.bot.config_scope import freeze_reply_authorization

        payload = envelope(target, "")
        record = dict(
            reply_route="analysis",
            payload_json=json.dumps(payload),
            authorization_json=json.dumps(freeze_reply_authorization(auth, channel=req.channel, payload=payload)),
        )
        if not self._valid(req, ref, record):
            raise Refused("authorization")
        return grant, auth, target, ref

    def receive(self, req, *, early=False):
        raw = req.native_text
        if not isinstance(raw, str) or not raw:
            return Status("silent")
        replacement = analysis_control_replacement(raw)
        if replacement is None and classify_sensitive_routing(text=req.text, native_text=raw) == "none":
            return Status("pass_through")
        if (
            req.channel not in {"feishu", "wechat"}
            or req.chat_kind != "private"
            or req.origin != "direct_text"
            or not all(isinstance(x, str) and x.strip() == x and x for x in (*identity(req), req.native_message_id))
            or req.native_message_id != req.message_id
        ):
            return Status("silent")
        try:
            if early and (req.channel != "feishu" or replacement is None):
                return Status("ignored")
            return self._admit(req, raw, replacement, early)
        except sqlite3.OperationalError:
            return Status("unavailable")
        except Exception:
            return Status("denied")

    def _admit(self, req, raw, replacement, early):
        now = self.clock()
        observed = self.utc()
        if req.received_monotonic is not None:
            if not math.isfinite(req.received_monotonic) or req.received_monotonic > now:
                raise Refused("invalid clock")
            now = req.received_monotonic
        session = digest(identity(req))
        cid = build_command_id(channel=req.channel, sender_id=req.sender_id, message_id=req.message_id, text=raw)
        old = self.im.execute(
            "SELECT * FROM inbound_command_audit WHERE channel=? AND message_id=?", (req.channel, req.message_id)
        ).fetchone()
        try:
            grant, auth, target, ref = self._gate(req)
        except Exception:
            if not old:
                # A later grant must not turn an already denied message into a new task.
                with transaction(self.im):
                    _insert_record(
                        self.im,
                        dict(
                            command_id=cid,
                            channel=req.channel,
                            sender_id=req.sender_id,
                            conversation_id=req.conversation_id,
                            message_id=req.message_id,
                            raw_text=REDACTED_ANALYSIS_PROMPT if replacement is None else REDACTED_ANALYSIS_CONTROL,
                            raw_text_sha256=sha256_utf8(raw),
                            decision="analysis_denied",
                        ),
                    )
            return Status("denied")
        control_scope = digest(
            [
                auth["scope"],
                auth.get("binding_generation"),
                grant.transport,
                grant.scope.manifest_sha256,
                grant.scope.real_account,
                grant.scope.account_alias,
                grant.scope.market,
                grant.scope.config_generation_id,
            ]
        )
        if old:
            if (
                old["decision"] == "analysis_denied"
                or old["command_id"] != cid
                or old["raw_text_sha256"] != sha256_utf8(raw)
                or json.loads(old["replay_authorization_json"]) != {"authority": ref, "scope": control_scope}
            ):
                raise Refused("replay")
            row = self.row(cid)
            return Status(row["state"] if row else old["decision"], cid)
        parsed = parse_strict_prompt(raw if replacement is None else replacement)
        code = "help"
        question = None
        if parsed.kind == "prompt_question":
            try:
                question = question_text(parsed.question, grant.scope)
            except Exception:
                code = "denied"
        token = uuid4().hex
        record = dict(
            command_id=cid,
            channel=req.channel,
            sender_id=req.sender_id,
            conversation_id=req.conversation_id,
            message_id=req.message_id,
            raw_text=REDACTED_ANALYSIS_PROMPT if replacement is None else REDACTED_ANALYSIS_CONTROL,
            raw_text_sha256=sha256_utf8(raw),
            decision="analysis_pending",
            replay_authorization={"authority": ref, "scope": control_scope},
        )
        prior = None
        if replacement is not None:
            prior = self._prepare_control(record, session, control_scope)
            if early:
                return Status("cancelled" if prior else "no_active_run", cid)
            if prior:
                code = "cancelled"
            elif code != "denied":
                code = "no_active_run"
            if replacement and parsed.kind == "none":
                code = "replacement_control"
            # No replacement may jump ahead of a worker being revoked.
            if (
                replacement
                and self.runner.db.execute(
                    "SELECT 1 FROM analysis_run WHERE state IN ('starting','running','validating','cancelling','interrupted')"
                ).fetchone()
            ):
                code = "rejected_busy"
                question = None
        with transaction(self.im):
            _insert_record(self.im, record, execution_state="processing", execution_token=token)
            active = self.im.execute(
                "SELECT * FROM private_handoff WHERE session=? AND state='pending'", (session,)
            ).fetchone()
            if question:
                if self.clock() >= now + 175:
                    code = "timed_out"
                elif active:
                    code = "rejected_busy"
                else:
                    self.im.execute(
                        "INSERT INTO private_handoff VALUES(?,?,?,?,?,1,'pending',NULL,NULL,NULL)",
                        (cid, session, control_scope, ref, now + 180),
                    )
                    code = "pending"
            if (
                self.im.execute(
                    """UPDATE inbound_command_audit SET decision=?,execution_state='completed',execution_token=NULL
                WHERE command_id=? AND execution_token=? AND execution_state='processing'""",
                    (code, cid, token),
                ).rowcount
                != 1
            ):
                raise Refused("claim")
        if code == "pending":
            self.handles[cid] = (
                replace(req, text="", native_text=None, reply_context=dict(req.reply_context)),
                question,
                observed,
            )
        return Status(code, cid)

    def _prepare_control(self, record, session, control_scope):
        channel = record["channel"] + ":analysis_control"
        prior_target = None
        with transaction(self.im):
            prior = self.im.execute(
                "SELECT * FROM inbound_command_audit WHERE channel=? AND message_id=?", (channel, record["message_id"])
            ).fetchone()
            if prior:
                frozen = json.loads(prior["replay_authorization_json"])
                if (
                    prior["raw_text_sha256"] != record["raw_text_sha256"]
                    or frozen["authority"] != record["replay_authorization"]["authority"]
                ):
                    raise Refused("control conflict")
                prior_target = frozen["target"]
            else:
                active = self.im.execute(
                    "SELECT * FROM private_handoff WHERE session=? AND state='pending'", (session,)
                ).fetchone()
                if active and active["control_scope"] != control_scope:
                    raise Refused("cancel scope")
                cid = active["cid"] if active else None
                _insert_record(
                    self.im,
                    {
                        **record,
                        "channel": channel,
                        "command_id": record["command_id"] + ":analysis_control",
                        "decision": "analysis_control",
                        "replay_authorization": {**record["replay_authorization"], "target": cid},
                    },
                )
                if active:
                    self.im.execute(
                        "UPDATE private_handoff SET state='cancelled' WHERE cid=? AND epoch=? AND state='pending'",
                        (cid, active["epoch"]),
                    )
        target = prior_target if prior else cid
        if target:
            self._stop(target)
        return target

    def _stop(self, cid):
        row = self.row(cid)
        try:
            if row["run_id"]:
                self.runner.cancel((row["run_id"], row["epoch"]))
            if cid in self.handles:
                self._commit(cid, "cancelled", "cancelled")
        finally:
            self.handles.pop(cid, None)

    def _pending(self, cid):
        row = self.row(cid)
        if not row or row["state"] != "pending" or self.clock() >= row["deadline"] - 5:
            raise Refused("late")
        return row

    def _export(self, cid):
        row = self._pending(cid)
        req, question, at = self.handles[cid]
        grant, _, _, ref = self._gate(req)
        if ref != row["authority"]:
            raise Refused("changed")
        return instant_input(grant.scope, self.latest(grant.scope), question, at, fresh_at=self.utc())

    def _current(self, run):
        row = self.im.execute(
            "SELECT cid FROM private_handoff WHERE run_id=? AND epoch=?", (run["run_id"], run["epoch"])
        ).fetchone()
        export = self._export(row["cid"])
        if export.versions != run["versions_sha256"]:
            raise Refused("changed")
        return export

    def _commit(self, cid, state, body):
        req = self.handles[cid][0]
        row = self.row(cid)
        expected = "cancelled" if state == "cancelled" else "pending"
        if row["state"] != expected or row["delivery"]:
            return row["state"]
        ttl = 0
        try:
            grant, auth, target, ref = self._gate(req)
            ttl = min(3600, math.floor(grant.expires - self.clock()))
            allowed = ref == row["authority"] and ttl > 0
        except Exception:
            allowed = False
        if not allowed and state in ("reply_committed", "failed"):
            state = "auth_revoked"
        delivery = f"{req.channel}:{cid}" if allowed else None
        now_iso = self._store_now_iso()
        with transaction(self.im):
            if state == "reply_committed":
                self._pending(cid)
            if (
                self.im.execute(
                    "UPDATE private_handoff SET state=?,delivery=? WHERE cid=? AND epoch=? AND state=? AND delivery IS NULL",
                    (state, delivery, cid, row["epoch"], expected),
                ).rowcount
                != 1
            ):
                raise Refused("lost handoff")
            if delivery:
                payload = envelope(target, body)
                queued = self.store._enqueue_reply(
                    self.im,
                    delivery_key=delivery,
                    channel=req.channel,
                    payload=payload,
                    authorization=auth,
                    reply_route="analysis",
                    payload_ttl_seconds=ttl,
                    now=now_iso,
                )
                if not queued["enqueued_new"]:
                    raise Refused("already committed")
                self.im.execute("UPDATE private_handoff SET proof=? WHERE cid=?", (commitment(queued), cid))
                if state == "reply_committed":
                    self._pending_deadline(row)
        if delivery:
            self.outgoing[cid] = (req, body, self.clock() + ttl)
        self.handles.pop(cid, None)
        return state

    def _pending_deadline(self, row):
        if self.clock() >= row["deadline"] - 5:
            raise Refused("deadline")

    def consume(self, cid, fixture):
        row = self.row(cid)
        if not row or row["state"] != "pending" or row["run_id"]:
            return Status(row["state"] if row else "missing", cid)
        key = None
        try:
            self._pending_deadline(row)
            export = self._export(cid)
            try:
                key = self.runner.occupy(cid, uuid4().hex, export, row["deadline"])
            except (sqlite3.IntegrityError, Refused):
                return Status(self._commit(cid, "rejected_busy", "rejected_busy"), cid)
            with transaction(self.im):
                self._pending(cid)
                if (
                    self.im.execute(
                        """UPDATE private_handoff SET run_id=? WHERE cid=? AND epoch=? AND state='pending'
                    AND run_id IS NULL""",
                        (key[0], cid, key[1]),
                    ).rowcount
                    != 1
                ):
                    raise Refused("backfill")
            self.runner.launch(key)
            raw = self.runner.exchange(key, fixture(key[0], export))
            body = self.runner.render(key, raw)
            self.runner.current(key, "validating")
            state = self._commit(cid, "reply_committed", body)
        except Exception:
            if key:
                if self.clock() >= row["deadline"] - 5:
                    self.runner.tick(key)
                self.runner.fail(key)
            current = self.row(cid)
            if current["state"] != "pending":
                return Status(current["state"], cid)
            state = "timed_out" if self.clock() >= row["deadline"] - 5 else "failed"
            try:
                return Status(self._commit(cid, state, state), cid)
            except Exception:
                self._forget(cid, state)
                return Status("unavailable", cid)

        target_runner_state = "completed" if state == "reply_committed" else "failed"
        try:
            with transaction(self.runner.db):
                self.runner._move(key, ("validating",), target_runner_state)
        except sqlite3.OperationalError:
            self.runner.defer_terminal(key, target_runner_state)
        return Status(state, cid)

    def _forget(self, cid, state):
        self.handles.pop(cid, None)
        self.unresolved[cid] = state

    def tick(self):
        for key in self.runner.live.union(self.runner.deferred):
            self.runner.tick(key)
        for cid in tuple(self.handles):
            if self.clock() >= self.row(cid)["deadline"] - 5:
                try:
                    self._commit(cid, "timed_out", "timed_out")
                except Exception:
                    self._forget(cid, "timed_out")
        for cid, state in tuple(self.unresolved.items()):
            try:
                with transaction(self.im):
                    self.im.execute("UPDATE private_handoff SET state=? WHERE cid=? AND state='pending'", (state, cid))
                del self.unresolved[cid]
            except sqlite3.OperationalError:
                pass
        for cid, (_, _, expires) in tuple(self.outgoing.items()):
            if self.clock() >= expires:
                self.outgoing.pop(cid, None)
        if not self.unresolved:
            try:
                self.store.purge_expired_replies(now=self._store_now_iso())
            except sqlite3.OperationalError:
                # Monotonic expiry already removed the only plaintext copy.
                return

    def send_fixture(self, cid, *, outcome="delivered", before_send=None):
        if cid not in self.outgoing:
            return False
        req, body, expires = self.outgoing[cid]
        row = self.row(cid)
        delivery = row["delivery"]

        def allowed(record):
            return (
                self.clock() < expires
                and commitment(record) == row["proof"]
                and self._valid(req, row["authority"], record)
            )

        now_iso = self._store_now_iso()
        record = self.store.claim_reply(delivery_key=delivery, before=now_iso, authorize=allowed)
        self.outgoing.pop(cid, None)
        if not record or record.get("authorization_blocked"):
            return False
        attempt = record["attempt_count"]
        if before_send:
            before_send()
        try:
            check_now_iso = self._store_now_iso()
            ready = (
                allowed(record)
                and json.loads(record["payload_json"]) == envelope(target_for(req), body)
                and self.store.verify_reply_claim_ready(delivery, attempt_count=attempt, now=check_now_iso)[0]
            )
        except Exception:
            ready = False
        if ready:
            self.sent.append((delivery, digest(body)))
            if outcome == "delivered":
                return self.store.mark_reply_delivered(delivery, attempt_count=attempt)
        self.store.mark_reply_failed(
            delivery,
            error="fixture_failure" if ready else "authorization_revoked",
            attempt_count=attempt,
            retryable=False,
            delivery_unknown=ready and outcome == "unknown",
        )
        return False
