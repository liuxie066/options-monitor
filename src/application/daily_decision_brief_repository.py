from __future__ import annotations

import hashlib
import json
import re
import sqlite3
from collections import OrderedDict
from contextlib import ExitStack, contextmanager, nullcontext
from contextvars import ContextVar
from copy import deepcopy
from datetime import datetime, timezone
from functools import lru_cache
from pathlib import Path
from threading import Lock
from typing import Any, Callable, Iterable, Iterator, Mapping

from domain.domain.daily_decision_brief import (
    RETIRED_DAILY_BRIEF_FIELDS,
    build_daily_brief_candidate_identity,
    daily_brief_compatible_digests,
    daily_brief_digest,
    daily_brief_position_risk_alert_identities,
    daily_brief_roll_notification_identities,
    normalize_daily_decision_brief,
    normalize_persisted_daily_decision_brief,
    normalize_persisted_daily_decision_brief_with_digests,
    reconcile_daily_decision_brief_evidence,
)
from domain.domain.combo_candidate_evidence import (
    combo_exposure_render_context,
    derive_combo_candidate_exposures,
)
from domain.storage import paths
from domain.storage.json_io import atomic_write_json
from src.application.channels.feishu_notification_renderer import (
    feishu_notification_envelope_sha256,
    normalize_feishu_notification_envelope,
    normalized_feishu_notification_envelope_sha256,
)
from src.application.file_locks import exclusive_lock as _shared_exclusive_lock
from src.application.multi_tick_audit import daily_brief_phase
from src.infrastructure.io_utils import utc_now as _utc_now_iso
from src.infrastructure.decision_history_sqlite import (
    DecisionHistoryError,
    DecisionHistoryStore,
    _SQLITE_INT64_MAX,
    content_hash,
    history_path,
    is_read_transaction_active,
)


CURRENT_INDEX_SCHEMA_VERSION = "daily_decision_brief_current_index.v1"
DELIVERY_STATE_SCHEMA_VERSION = "daily_decision_brief_delivery.v2"
DELIVERY_STATE_V3 = "daily_decision_brief_delivery.v3"
DELIVERY_RECOVERY_SCHEMA_VERSION = "daily_decision_brief_delivery_recovery.v1"

_MARKET_RE = re.compile(r"^[A-Z0-9_-]+$")
_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_REVISION_RE = re.compile(r"\.r(?P<revision>\d{4})\.json$")
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
# Shape only, like _MARKET_RE above: the field layout and the no-colon rule are
# what this regex owns, while every value rule -- the strategy-family vocabulary,
# the supported markets, symbol canonicalization, and which families carry a
# branch suffix -- belongs to `build_daily_brief_candidate_identity`, which each
# identity is round-tripped through below.  Enumerating families here duplicated
# that domain vocabulary, and when the domain grew a `wheel` member this copy did
# not, so every Wheel candidate identity was rejected as "incompatible".
_CANDIDATE_IDENTITY_RE = re.compile(
    r"^candidate:v1:(?P<account>[^:]+):(?P<market>[A-Z0-9_-]+):(?P<symbol>[^:]+):"
    r"(?P<family>[^:]+)(?::(?P<branch_id>[^:]+))?$"
)
_SuccessfulRevisionSources = dict[
    tuple[str, str, str, str, int, str],
    tuple[dict[str, Any], Mapping[str, Any]],
]
# Delivery-state normalization re-validates every historical envelope on every
# read and write. The history row is still read fresh each time (deletion,
# corruption and identity tampering must fail closed), but an observation whose
# content hash is unchanged has already passed deep normalization; reuse that
# result for this process. A changed payload gets a new key and is normalized
# again. Bound retained source revisions and favor those read most recently.
_BriefCacheKey = tuple[str, str, str, str, int, str, str]
_ValidatedBrief = tuple[dict[str, Any], tuple[str, ...]]
_VALIDATED_BRIEF_CACHE: OrderedDict[_BriefCacheKey, _ValidatedBrief] = OrderedDict()
_VALIDATED_BRIEF_CACHE_LIMIT = 1024
_VALIDATED_BRIEF_CACHE_LOCK = Lock()


def _get_validated_brief(key: _BriefCacheKey) -> _ValidatedBrief | None:
    with _VALIDATED_BRIEF_CACHE_LOCK:
        value = _VALIDATED_BRIEF_CACHE.get(key)
        if value is not None:
            _VALIDATED_BRIEF_CACHE.move_to_end(key)
        return value


_MISSING = object()
_RETIRED_AI_MESSAGE_MARKERS = (
    "AI建议",
    "AI 建议",
    "AI Decision Advice",
)


class DailyDecisionBriefStateError(RuntimeError):
    """Raised when persisted Daily Decision Brief state is unsafe to infer from."""


class _DeferredDeliveryBytes:
    __slots__ = ("raw_bytes", "file_sha256")

    def __init__(self, *, raw_bytes: bytes, file_sha256: str) -> None:
        self.raw_bytes = raw_bytes
        self.file_sha256 = file_sha256

    def decode_json(self, *, path: Path) -> Any:
        try:
            return json.loads(self.raw_bytes.decode("utf-8"))
        except json.JSONDecodeError as exc:
            raise DailyDecisionBriefStateError(f"failed to read daily brief state: {path}: {exc}") from exc


def _invalidate_file_state(file_identity: tuple[str, str, str, str] | None) -> None:
    if file_identity is None:
        return
    validation = _DELIVERY_VALIDATION.get()
    if validation is not None:
        validation._file_states.pop(file_identity, None)


def _extract_delivery_revision_pairs(raw_days: Mapping[str, Any]) -> list[tuple[str, int]]:
    pairs: list[tuple[str, int]] = []
    seen: set[tuple[str, int]] = set()

    def _add(day: str, raw_rev: Any) -> None:
        if isinstance(raw_rev, bool) or raw_rev is None:
            return
        try:
            rev = int(raw_rev)
        except (TypeError, ValueError, OverflowError):
            return
        if rev < 0 or rev > _SQLITE_INT64_MAX:
            return
        pair = (day, rev)
        if pair not in seen:
            seen.add(pair)
            pairs.append(pair)

    for raw_date, raw_day in sorted(raw_days.items()):
        if not isinstance(raw_day, Mapping):
            continue
        try:
            market_date = _normalize_market_date(raw_date)
        except ValueError:
            continue
        fixed_raw = raw_day.get("fixed_reports")
        if isinstance(fixed_raw, Mapping):
            for _raw_target, raw_env in sorted(fixed_raw.items()):
                if isinstance(raw_env, Mapping) and str(raw_env.get("source_kind") or "").strip().lower() == "successful_brief":
                    _add(market_date, raw_env.get("revision"))
        alerted_raw = raw_day.get("alerted_candidates")
        if isinstance(alerted_raw, Mapping):
            for _raw_id, raw_alerted in sorted(alerted_raw.items()):
                if isinstance(raw_alerted, Mapping):
                    _add(market_date, raw_alerted.get("revision"))
        candidate_raw = raw_day.get("candidate_delivery")
        if isinstance(candidate_raw, Mapping) and str(candidate_raw.get("source_kind") or "").strip().lower() == "successful_brief":
            _add(market_date, candidate_raw.get("revision"))
        history_raw = raw_day.get("candidate_delivery_history")
        if isinstance(history_raw, list):
            for raw_env in history_raw:
                if isinstance(raw_env, Mapping) and str(raw_env.get("source_kind") or "").strip().lower() == "successful_brief":
                    _add(market_date, raw_env.get("revision"))
        recovery_raw = raw_day.get("recovery_reports")
        if isinstance(recovery_raw, Mapping):
            for raw_item in recovery_raw.values():
                if isinstance(raw_item, Mapping):
                    _add(market_date, raw_item.get("revision"))
    return pairs


def _materialize_delivery_state(
    *,
    schema_version: str,
    account: str,
    market: str,
    current: dict[str, tuple[str, dict, dict[tuple, str]]],
    copy_mode: str,
    target_date: str | None,
) -> dict[str, Any]:
    if copy_mode == "readonly":
        days = {market_date: cached[1] for market_date, cached in sorted(current.items())}
    elif copy_mode == "writable_day":
        days = {
            market_date: (deepcopy(cached[1]) if market_date == target_date else cached[1])
            for market_date, cached in sorted(current.items())
        }
    else:
        days = {market_date: deepcopy(cached[1]) for market_date, cached in sorted(current.items())}
    return {
        "schema_version": schema_version,
        "account": account,
        "market": market,
        "days": days,
    }


def _verify_warm_dependencies(
    *,
    observation: _BriefHistoryObservation | None,
    base: Path,
    account: str,
    market: str,
    ordered_pairs: list[tuple[str, int]],
) -> dict[tuple[str, int], str]:
    if not ordered_pairs:
        return {}
    try:
        if observation is not None and observation.matches(base=base, account=account, market=market):
            return observation.verify_warm_dependencies(ordered_pairs)
        store = DecisionHistoryStore(history_path(base))
        return store.verify_payload_hashes_batch(account=account, market=market, keys=ordered_pairs)
    except (DecisionHistoryError, OSError) as exc:
        raise DailyDecisionBriefStateError(str(exc)) from exc


class _DeliveryValidation:
    """Reuse days only when freshly read delivery AND source content match.

    Every observation reads authoritative history again, including under writer
    locks. File metadata is never freshness evidence. Cached results are private
    copies; a write can only reuse unchanged days.
    """

    def __init__(self) -> None:
        self._states: dict[tuple, dict[str, tuple[str, dict, dict[tuple, str]]]] = {}
        self._file_states: dict[
            tuple[str, str, str, str],
            tuple[str, str, tuple[str, ...], dict[str, tuple[str, dict, dict[tuple, str]]]],
        ] = {}

    def _normalize_changed_days(
        self,
        *,
        raw_obj: Mapping[str, Any],
        changed: dict[str, Any],
        changed_hashes: dict[str, str],
        current: dict[str, tuple[str, dict, dict[tuple, str]]],
        observation: _BriefHistoryObservation | None,
        base: Path,
        path: Path,
        account: str,
        market: str,
    ) -> None:
        if observation is not None and changed:
            observation.prefetch_rows(_extract_delivery_revision_pairs(changed))
        sources: _SuccessfulRevisionSources = {}
        normalized = _normalize_delivery_state(
            {**raw_obj, "days": changed},
            base=base,
            path=path,
            account=account,
            market=market,
            successful_sources=sources,
        )
        dependencies_by_date: dict[str, dict[tuple, str]] = {}
        for key, (_, source_raw) in sources.items():
            dependencies_by_date.setdefault(key[3], {})[key] = _observed_source_content_hash(source_raw)
        for market_date, day in normalized["days"].items():
            current[market_date] = (
                changed_hashes[market_date], day, dependencies_by_date.get(market_date, {}),
            )

    def _publish_and_materialize(
        self,
        *,
        file_id: tuple[str, str, str, str],
        identity: tuple[str, str, str, str, str],
        schema_version: str,
        account: str,
        market: str,
        file_sha256: str | None,
        is_live_file: bool,
        file_day_order: tuple[str, ...],
        current: dict[str, tuple[str, dict, dict[tuple, str]]],
        copy_mode: str,
        target_date: str | None,
    ) -> dict[str, Any]:
        self._states[identity] = current
        if is_live_file and file_sha256 is not None:
            self._file_states[file_id] = (file_sha256, schema_version, file_day_order, current)
        else:
            self._file_states.pop(file_id, None)
        return _materialize_delivery_state(
            schema_version=schema_version,
            account=account,
            market=market,
            current=current,
            copy_mode=copy_mode,
            target_date=target_date,
        )

    def normalize(
        self,
        raw: Any,
        *,
        base: Path,
        path: Path,
        account: str,
        market: str,
        file_sha256: str | None = None,
        copy_mode: str = "full",
        target_date: str | None = None,
        base_key: str | None = None,
        path_key: str | None = None,
    ) -> dict[str, Any]:
        base_str = base_key if base_key is not None else str(base.resolve())
        path_str = path_key if path_key is not None else str(path.resolve())
        file_id = (base_str, path_str, account, market)
        observation = _BRIEF_HISTORY_OBSERVATION.get()
        obs_matches = observation is not None and observation.matches(base=base, account=account, market=market)
        active_obs = observation if obs_matches else None
        is_live_file = file_sha256 is not None and (not obs_matches or observation._snapshot is None)

        try:
            if isinstance(raw, _DeferredDeliveryBytes):
                cached_file = self._file_states.get(file_id)
                if cached_file is not None and cached_file[0] == raw.file_sha256:
                    _cached_sha, schema_version, file_day_order, cached_days = cached_file
                    identity = (*file_id, schema_version)
                    ordered_pairs: list[tuple[str, int]] = []
                    seen_pairs: set[tuple[str, int]] = set()
                    for market_date in file_day_order:
                        cached = cached_days[market_date]
                        for key in cached[2]:
                            pair = (key[3], key[4])
                            if pair not in seen_pairs:
                                seen_pairs.add(pair)
                                ordered_pairs.append(pair)
                    verified_hashes = _verify_warm_dependencies(
                        observation=active_obs,
                        base=base,
                        account=account,
                        market=market,
                        ordered_pairs=ordered_pairs,
                    )
                    changed_dates = [
                        market_date
                        for market_date in file_day_order
                        if any(
                            verified_hashes.get((key[3], key[4])) != digest
                            for key, digest in cached_days[market_date][2].items()
                        )
                    ]
                    if not changed_dates:
                        return self._publish_and_materialize(
                            file_id=file_id,
                            identity=identity,
                            schema_version=schema_version,
                            account=account,
                            market=market,
                            file_sha256=raw.file_sha256,
                            is_live_file=is_live_file,
                            file_day_order=file_day_order,
                            current=cached_days,
                            copy_mode=copy_mode,
                            target_date=target_date,
                        )
                    raw_obj = raw.decode_json(path=path)
                    raw_days = _delivery_raw_days(raw_obj, path=path, account=account, market=market)
                    changed_set = set(changed_dates)
                    current = {d: cached_days[d] for d in file_day_order if d not in changed_set}
                    changed = {d: raw_days[d] for d in changed_dates}
                    changed_hashes = {d: cached_days[d][0] for d in changed_dates}
                    self._normalize_changed_days(
                        raw_obj=raw_obj,
                        changed=changed,
                        changed_hashes=changed_hashes,
                        current=current,
                        observation=active_obs,
                        base=base,
                        path=path,
                        account=account,
                        market=market,
                    )
                    return self._publish_and_materialize(
                        file_id=file_id,
                        identity=identity,
                        schema_version=schema_version,
                        account=account,
                        market=market,
                        file_sha256=raw.file_sha256,
                        is_live_file=is_live_file,
                        file_day_order=file_day_order,
                        current=current,
                        copy_mode=copy_mode,
                        target_date=target_date,
                    )
                raw = raw.decode_json(path=path)

            raw_days = _delivery_raw_days(raw, path=path, account=account, market=market)
            schema_version = raw["schema_version"]
            identity = (*file_id, schema_version)
            # Legacy date aliases and nonfinite render metadata are accepted by
            # the existing persistence contract. Keep their full validation path;
            # normalized aliases must never borrow a canonical day's content hash.
            try:
                canonical_dates = all(_normalize_market_date(day) == day for day in raw_days)
            except ValueError:
                canonical_dates = False
            if not canonical_dates:
                self._states.pop(identity, None)
                self._file_states.pop(file_id, None)
                if active_obs is not None:
                    active_obs.prefetch_rows(_extract_delivery_revision_pairs(raw_days))
                return _normalize_delivery_state(raw, base=base, path=path, account=account, market=market)

            previous = self._states.get(identity, {})
            day_hashes: dict[str, str] = {}
            reusable_candidates: list[tuple[str, tuple[str, dict, dict[tuple, str]]]] = []
            changed = {}
            changed_hashes = {}
            ordered_pairs = []
            seen_pairs = set()
            hit_nonfinite = False
            for market_date, raw_day in raw_days.items():
                try:
                    day_hash = content_hash(raw_day)
                except (TypeError, ValueError):
                    hit_nonfinite = True
                    break
                day_hashes[market_date] = day_hash
                cached = previous.get(market_date)
                if cached is not None and cached[0] == day_hash:
                    reusable_candidates.append((market_date, cached))
                    for key in cached[2]:
                        pair = (key[3], key[4])
                        if pair not in seen_pairs:
                            seen_pairs.add(pair)
                            ordered_pairs.append(pair)
                else:
                    changed[market_date] = raw_day
                    changed_hashes[market_date] = day_hash

            verified_hashes = _verify_warm_dependencies(
                observation=active_obs,
                base=base,
                account=account,
                market=market,
                ordered_pairs=ordered_pairs,
            )

            if hit_nonfinite:
                self._states.pop(identity, None)
                self._file_states.pop(file_id, None)
                if active_obs is not None:
                    active_obs.prefetch_rows(_extract_delivery_revision_pairs(raw_days))
                return _normalize_delivery_state(raw, base=base, path=path, account=account, market=market)

            current = {}
            for market_date, cached in reusable_candidates:
                if all(verified_hashes.get((key[3], key[4])) == digest for key, digest in cached[2].items()):
                    current[market_date] = cached
                else:
                    changed[market_date] = raw_days[market_date]
                    changed_hashes[market_date] = day_hashes[market_date]

            if changed or identity not in self._states:
                self._normalize_changed_days(
                    raw_obj=raw,
                    changed=changed,
                    changed_hashes=changed_hashes,
                    current=current,
                    observation=active_obs,
                    base=base,
                    path=path,
                    account=account,
                    market=market,
                )
            return self._publish_and_materialize(
                file_id=file_id,
                identity=identity,
                schema_version=schema_version,
                account=account,
                market=market,
                file_sha256=file_sha256,
                is_live_file=is_live_file,
                file_day_order=tuple(raw_days.keys()),
                current=current,
                copy_mode=copy_mode,
                target_date=target_date,
            )
        except BaseException:
            self._file_states.pop(file_id, None)
            raise


_DELIVERY_VALIDATION: ContextVar[_DeliveryValidation | None] = ContextVar("daily_brief_delivery_validation", default=None)


@contextmanager
def daily_brief_delivery_validation_scope() -> Iterator[None]:
    """One notification flow; no normalized delivery state survives this scope."""
    if _DELIVERY_VALIDATION.get() is not None:
        yield
        return
    validation = _DeliveryValidation()
    token = _DELIVERY_VALIDATION.set(validation)
    try:
        yield
    finally:
        validation._states.clear()
        validation._file_states.clear()
        _DELIVERY_VALIDATION.reset(token)


class DailyBriefReadScope:
    """Bound validation reuse to one operation's account/market; always read afresh."""

    def __init__(self, *, base: Path, account: str, market: str) -> None:
        self._identity = (Path(base).resolve(), _normalize_account(account), _normalize_market(market))
        self._validation = _DeliveryValidation()

    def _delivery_state_with_mode(
        self,
        *,
        base: Path,
        account: str,
        market: str,
        copy_mode: str = "full",
    ) -> dict[str, Any]:
        identity = (Path(base).resolve(), _normalize_account(account), _normalize_market(market))
        if identity != self._identity:
            raise ValueError("daily brief read scope identity mismatch")
        token = _DELIVERY_VALIDATION.set(_DELIVERY_VALIDATION.get() or self._validation)
        try:
            return _read_daily_decision_brief_delivery_state_internal(
                base=identity[0],
                account=identity[1],
                market=identity[2],
                copy_mode=copy_mode,
            )
        finally:
            _DELIVERY_VALIDATION.reset(token)

    def delivery_state(self, *, base: Path, account: str, market: str) -> dict[str, Any]:
        return self._delivery_state_with_mode(base=base, account=account, market=market, copy_mode="full")


class _BriefHistoryObservation(DailyBriefReadScope):
    """Private snapshot for one batch or delivery observation; never a freshness lease."""

    def __init__(self, *, base: Path, account: str, market: str, stack: ExitStack) -> None:
        super().__init__(base=base, account=account, market=market)
        self._base_key = str(self._identity[0])
        self._store = DecisionHistoryStore(history_path(self._identity[0]))
        self._stack = stack
        self._connection = None
        self._connection_error: Exception | None = None
        self._prefetched_rows: dict[tuple[str, int], sqlite3.Row | None] = {}
        self._snapshot = None
        self._snapshot_error: Exception | None = None
        self._delivery_raw: Any = _MISSING
        self._delivery_read_error: Exception | None = None
        self._payloads: dict[tuple, Any] = {}
        self._payload_hashes: dict[int, tuple[Any, str]] = {}
        # Only keys: do not keep evicted cache values alive through this observation.
        self._validated_sources: dict[tuple[str, int, str], tuple] = {}
        self._revisions: dict[str, list[int]] = {}
        self._delivery: dict[str, Any] | None = None
        self._fanout_by_date: dict[str, list[dict[str, Any]]] | None = None

    def matches(self, *, base: Path, account: str, market: str) -> bool:
        if self._identity[1] != account or self._identity[2] != market:
            return False
        if base == self._identity[0]:
            return True
        return self._identity[0] == Path(base).resolve()

    def connection(self):
        if self._connection_error is not None:
            raise self._connection_error
        if self._connection is None:
            self._connection = self._stack.enter_context(self._store.connect())
        return self._connection

    def capture(self, market_dates: Iterable[str]) -> None:
        base, account, market = self._identity
        path = _delivery_path(base, account, market)
        _invalidate_file_state((self._base_key, str(path.resolve()), account, market))
        dates = set(market_dates)
        try:
            self._delivery_raw = _read_json_strict(path)
        except (DailyDecisionBriefStateError, UnicodeError) as exc:
            # Surface file errors only if the batch reaches delivery validation.
            self._delivery_read_error = exc
        if isinstance(self._delivery_raw, Mapping):
            raw_days = self._delivery_raw.get("days")
            if isinstance(raw_days, Mapping):
                for day in raw_days:
                    try:
                        dates.add(_normalize_market_date(day))
                    except ValueError:
                        pass  # The delivery validator reports malformed dates.
        try:
            self._snapshot = self._store.snapshot_rows(account=account, market=market, market_dates=sorted(dates))
        except (DecisionHistoryError, OSError) as exc:
            self._snapshot_error = exc

    def delivery_raw(
        self,
        path: Path,
        *,
        file_identity: tuple[str, str, str, str] | None = None,
    ) -> tuple[Any, str | None]:
        if self._snapshot is None:
            return _read_delivery_state_raw(path, file_identity=file_identity)
        _invalidate_file_state(file_identity)
        if self._delivery_read_error is not None:
            raise self._delivery_read_error
        return self._delivery_raw, None

    def prefetch_rows(self, keys: Iterable[tuple[str, int]]) -> None:
        if self._snapshot is not None:
            return
        missing = list(
            dict.fromkeys(
                (day, rev)
                for day, rev in keys
                if type(day) is str
                and type(rev) is int
                and 0 <= rev <= _SQLITE_INT64_MAX
                and (day, rev) not in self._prefetched_rows
            )
        )
        if not missing:
            return
        try:
            conn = self.connection()
        except (DecisionHistoryError, OSError) as exc:
            self._connection_error = exc
            return
        try:
            rows_by_key = self._store.get_rows_batch(
                account=self._identity[1],
                market=self._identity[2],
                keys=missing,
                conn=conn,
            )
        except sqlite3.Error as exc:
            if not is_read_transaction_active(conn):
                self._connection_error = exc
                raise
            return
        for key in missing:
            self._prefetched_rows[key] = rows_by_key.get(key)

    def verify_warm_dependencies(self, ordered_pairs: list[tuple[str, int]]) -> dict[tuple[str, int], str]:
        if not ordered_pairs:
            return {}
        if self._snapshot is not None:
            if self._snapshot_error is not None:
                raise self._snapshot_error
            hashes: dict[tuple[str, int], str] = {}
            for market_date, revision in ordered_pairs:
                raw = self._snapshot.get(market_date, {}).get(revision)
                if raw is not None:
                    hashes[(market_date, revision)] = self._store.verify_row_payload_hash(raw)
            return hashes
        return self._store.verify_payload_hashes_batch(
            account=self._identity[1],
            market=self._identity[2],
            keys=ordered_pairs,
            conn=self.connection(),
        )

    def payload(self, *, market_date: str | None, revision: int | None, successful: bool) -> Any:
        key = (market_date, revision, successful)
        if key not in self._payloads:
            if self._snapshot_error is not None:
                raise self._snapshot_error
            if self._snapshot is None:
                if (
                    not successful
                    and market_date is not None
                    and revision is not None
                    and (market_date, revision) in self._prefetched_rows
                ):
                    raw_row = self._prefetched_rows[(market_date, revision)]
                    row = self._store.decode_row(raw_row, _payload_only=True) if raw_row is not None else None
                else:
                    row = self._store.get(
                        account=self._identity[1],
                        market=self._identity[2],
                        market_date=market_date,
                        revision=revision,
                        successful=successful,
                        conn=self.connection(),
                        _payload_only=True,
                    )
            else:
                if market_date is None or revision is None:
                    raise DecisionHistoryError("history_snapshot_requires_revision")
                raw = self._snapshot.get(market_date, {}).get(revision)
                row = (
                    self._store.decode_row(raw, _payload_only=True)
                    if raw is not None and (not successful or raw["successful"])
                    else None
                )
            self._payloads[key] = row["payload"] if row else None
            if row is not None:
                # decode already verified this hash; the private raw payload stays read-only.
                self._payload_hashes[id(row["payload"])] = (row["payload"], row["payload_hash"])
        raw = self._payloads[key]
        # These source objects stay private to one observation; normalizers
        # construct the consumer results. Recopying every source adds no isolation.
        return raw if raw is not None else _MISSING

    def revisions(self, market_date: str) -> list[int]:
        if self._snapshot_error is not None:
            raise self._snapshot_error
        if self._snapshot is not None:
            return list(self._snapshot.get(market_date, {}))
        if market_date not in self._revisions:
            self._revisions[market_date] = self._store.revisions(
                account=self._identity[1], market=self._identity[2], market_date=market_date,
                conn=self.connection())
        return list(self._revisions[market_date])

    def fanout_children(self, market_date: str) -> list[dict[str, Any]]:
        if self._fanout_by_date is None:
            base, account, market = self._identity
            by_date: dict[str, list[dict[str, Any]]] = {}
            for child in read_daily_brief_fanout_children(base=base, account=account, market=market):
                day = child["spec"]["metadata"].get("market_trading_date")
                if isinstance(day, str):
                    by_date.setdefault(day, []).append(child)
            self._fanout_by_date = by_date
        return self._fanout_by_date.get(market_date, [])

    def _delivery_state_with_mode(
        self,
        *,
        base: Path,
        account: str,
        market: str,
        copy_mode: str = "full",
    ) -> dict[str, Any]:
        return self.delivery_state(base=base, account=account, market=market)

    def delivery_state(self, *, base: Path, account: str, market: str) -> dict[str, Any]:
        if not self.matches(base=base, account=_normalize_account(account), market=_normalize_market(market)):
            raise ValueError("daily brief read scope identity mismatch")
        if self._delivery is None:
            # This batch already memoizes the whole result, so its own per-day
            # validation cache would only hash and copy entries without reusing them.
            base_path, account_norm, market_norm = self._identity
            self._delivery = read_daily_decision_brief_delivery_state(
                base=base_path, account=account_norm, market=market_norm,
            )
        # This private scope never escapes the batch. The exposure reader only
        # reads its state and constructs separate output objects for every date.
        return self._delivery


_BRIEF_HISTORY_OBSERVATION: ContextVar[_BriefHistoryObservation | None] = ContextVar("brief_history_observation", default=None)


def _observed_source_content_hash(raw: Any) -> str:
    observation = _BRIEF_HISTORY_OBSERVATION.get()
    if observation is not None:
        observed = observation._payload_hashes.get(id(raw))
        if observed is not None and observed[0] is raw:
            return observed[1]
    return content_hash(raw)


@contextmanager
def _brief_history_observation(*, base: Path, account: str, market: str,
                               market_dates: Iterable[str] | None = None) -> Iterator[_BriefHistoryObservation]:
    current = _BRIEF_HISTORY_OBSERVATION.get()
    if market_dates is None and current is not None and current.matches(base=base, account=account, market=market):
        yield current
        return
    with ExitStack() as stack:
        observation = _BriefHistoryObservation(base=base, account=account, market=market, stack=stack)
        token = _BRIEF_HISTORY_OBSERVATION.set(observation)
        try:
            if market_dates is not None:
                observation.capture(market_dates)
            yield observation
        finally:
            observation._validated_sources.clear()
            observation._prefetched_rows.clear()
            observation._payload_hashes.clear()
            observation._payloads.clear()
            _BRIEF_HISTORY_OBSERVATION.reset(token)


@daily_brief_phase("delivery_observation", operation="validate_delivery_state", measure_cpu=True)
def _observe_delivery_state(
    raw: Any,
    *,
    base: Path,
    path: Path,
    account: str,
    market: str,
    file_sha256: str | None = None,
    _copy_mode: str = "full",
    _target_date: str | None = None,
    _base_key: str | None = None,
    _path_key: str | None = None,
) -> dict[str, Any]:
    validation = _DELIVERY_VALIDATION.get()
    # A new independent observation always reopens history. A batch's nested
    # normalization shares only that batch's already-open read-only transaction.
    with _brief_history_observation(base=base, account=account, market=market) as observation:
        if validation is not None:
            return validation.normalize(
                raw,
                base=base,
                path=path,
                account=account,
                market=market,
                file_sha256=file_sha256,
                copy_mode=_copy_mode,
                target_date=_target_date,
                base_key=_base_key,
                path_key=_path_key,
            )
        raw_obj = raw.decode_json(path=path) if isinstance(raw, _DeferredDeliveryBytes) else raw
        if (
            isinstance(raw_obj, Mapping)
            and raw_obj.get("schema_version") in {DELIVERY_STATE_SCHEMA_VERSION, DELIVERY_STATE_V3}
            and isinstance(raw_obj.get("days"), Mapping)
        ):
            try:
                if (
                    _normalize_account(raw_obj.get("account")) == account
                    and _normalize_market(raw_obj.get("market")) == market
                ):
                    observation.prefetch_rows(_extract_delivery_revision_pairs(raw_obj["days"]))
            except ValueError:
                pass
        return _normalize_delivery_state(raw_obj, base=base, path=path, account=account, market=market)


@contextmanager
def _exclusive_lock(path: Path) -> Iterator[None]:
    with ExitStack() as stack:
        with daily_brief_phase("lock_wait", operation="acquire"):
            stack.enter_context(_shared_exclusive_lock(path))
        yield


def _persist_json(path: Path, payload: Any) -> None:
    with daily_brief_phase("persist", operation="atomic_write"):
        atomic_write_json(path, payload, indent=None)


def persist_daily_decision_brief_success(
    *,
    base: Path,
    brief: Mapping[str, Any],
    recovery_intent: Mapping[str, Any] | None = None,
    recovery_intent_factory: Callable[[], Mapping[str, Any] | None] | None = None,
) -> dict[str, Any]:
    """Persist one reliable successful brief without making a delivery decision."""

    base_path = Path(base).resolve()
    source = dict(brief or {})
    market = _normalize_market(source.get("market"))
    account = _normalize_account(source.get("account"))
    market_date = _normalize_market_date(source.get("market_trading_date"))
    run_id = str(source.get("run_id") or "").strip()
    if not run_id:
        raise ValueError("run_id is required for daily brief persistence")

    state_dir = paths.account_state_dir(base_path, account)
    state_dir.mkdir(parents=True, exist_ok=True)
    lock_path = state_dir / f"daily_decision_brief.{market}.lock"
    with _exclusive_lock(lock_path):
        current_path = _current_path(base_path, account, market)
        normalized, previous = _append_decision(
            base=base_path, source=source, successful=True, recovery_intent=recovery_intent,
            recovery_intent_factory=recovery_intent_factory,
        )
        revision = int(normalized["revision"])
        revision_path = _revision_path(base_path, account, market, market_date, revision)
        run_brief_path = (
            paths.run_account_state_dir(base_path, run_id, account)
            / f"daily_decision_brief.{market}.json"
        )
        shared_index_path = (
            paths.shared_state_dir(base_path)
            / "current"
            / "daily_decision_briefs.current.json"
        )
        shared_lock_path = (
            paths.shared_state_dir(base_path)
            / "current"
            / "daily_decision_briefs.current.lock"
        )
        brief_digest = daily_brief_digest(normalized)
        current_export = _history_raw(base=base_path, account=account, market=market, successful=True)
        with _exclusive_lock(shared_lock_path):
            shared_index = _load_current_index(shared_index_path)
            shared_index["items"][f"{market}/{account}"] = {
                "market": market,
                "market_trading_date": current_export["market_trading_date"],
                "account": account,
                "revision": current_export["revision"],
                "run_id": current_export["run_id"],
                "brief_digest": daily_brief_digest(current_export),
                "path": _relative_path(base_path, current_path),
            }
            shared_index["updated_at_utc"] = normalized.get("generated_at_utc") or _utc_now_iso()
            _persist_json(revision_path, normalized)
            _persist_json(current_path, current_export)
            _persist_json(run_brief_path, normalized)
            _persist_json(shared_index_path, shared_index)

        previous_ids = (
            _candidate_identity_set(previous)
            if previous is not None and previous.get("market_trading_date") == market_date
            else set()
        )
        current_ids = _candidate_identity_set(normalized)
        return {
            "brief": normalized,
            "previous_successful_brief": previous,
            "previous_successful_revision": (int(previous["revision"]) if previous else None),
            "previous_successful_brief_digest": (daily_brief_digest(previous) if previous else None),
            "previous_candidate_identities": sorted(previous_ids),
            "current_candidate_identities": sorted(current_ids),
            "newly_detected_candidate_identities": sorted(current_ids - previous_ids),
            "current_revision": revision,
            "current_brief_digest": brief_digest,
            "paths": {
                "revision": revision_path,
                "current": current_path,
                "run_brief": run_brief_path,
                "shared_index": shared_index_path,
            },
        }


def _append_decision(*, base: Path, source: Mapping[str, Any], successful: bool,
                     recovery_intent: Mapping[str, Any] | None = None,
                     recovery_intent_factory: Callable[[], Mapping[str, Any] | None] | None = None,
                     ) -> tuple[dict[str, Any], dict[str, Any] | None]:
    candidate = dict(source)
    candidate.update(account=_normalize_account(source.get("account")), market=_normalize_market(source.get("market")),
                     market_trading_date=_normalize_market_date(source.get("market_trading_date")), revision=0)
    if not str(candidate.get("run_id") or "").strip():
        raise ValueError("run_id is required for decision history")
    original = normalize_daily_decision_brief(candidate)
    if successful and (original.get("status") not in {"ready", "degraded"} or original.get("actionability") == "blocked"):
        raise ValueError("only ready or degraded non-blocked daily briefs may advance successful current")

    def build(revision: int, previous: dict[str, Any] | None) -> dict[str, Any]:
        value = {**original, "revision": revision}
        if successful and previous and previous.get("market_trading_date") == original["market_trading_date"]:
            return reconcile_daily_decision_brief_evidence(previous, value)
        return normalize_daily_decision_brief(value)

    legacy = any(paths.account_state_dir(base, original["account"]).glob(f"daily_decision_brief.{original['market']}.*.r*.json"))
    try:
        # Delivery provenance belongs to the persistence input, not the domain Brief.
        # The existing SQLite transaction commits it together with the successful
        # revision, so a crash before delivery-state binding cannot lose its source.
        history_input = dict(original)
        store = DecisionHistoryStore(history_path(base))
        existing = (store.get(account=original["account"], market=original["market"], run_id=original["run_id"])
                    if store.path.exists() else None)
        if existing is not None:
            original_input = dict(existing["input"])
            original_input.pop("notification_recovery_intent", None)
            if content_hash(original_input) != content_hash(original) or existing["successful"] != int(successful):
                raise DecisionHistoryError("history_run_conflict")
            # Intent absence is frozen too; a replay must never observe current delivery state.
            history_input = existing["input"]
        else:
            if recovery_intent_factory is not None:
                recovery_intent = recovery_intent_factory()
            if recovery_intent is not None:
                history_input["notification_recovery_intent"] = deepcopy(dict(recovery_intent))
        stored, previous = store.append(history_input, successful=successful, build=build, legacy_present=legacy)
        return stored, normalize_persisted_daily_decision_brief(previous) if previous else None
    except (DecisionHistoryError, OSError) as exc:
        raise DailyDecisionBriefStateError(str(exc)) from exc


def persist_daily_decision_brief_failure(*, base: Path, brief: Mapping[str, Any]) -> dict[str, Any]:
    """Retain an actual unsuccessful run without changing successful current."""
    normalized, _previous = _append_decision(base=Path(base).resolve(), source=brief, successful=False)
    return normalized


def _history_raw(*, base: Path, account: str, market: str, market_date: str | None = None,
                 revision: int | None = None, successful: bool = False) -> Any:
    try:
        observation = _BRIEF_HISTORY_OBSERVATION.get()
        if observation is not None and observation.matches(base=base, account=account, market=market):
            return observation.payload(market_date=market_date, revision=revision, successful=successful)
        row = DecisionHistoryStore(history_path(base)).get(account=account, market=market, market_date=market_date,
                                                          revision=revision, successful=successful, _payload_only=True)
    except (DecisionHistoryError, OSError) as exc:
        raise DailyDecisionBriefStateError(str(exc)) from exc
    return row["payload"] if row else _MISSING


def read_daily_decision_brief_recovery_source(
    *, base: Path, account: str, market: str, market_trading_date: str,
    scheduled_target_market: str, original_failure_key: str, original_failure_digest: str,
) -> dict[str, Any]:
    """Read the first committed scheduled recovery intent, never infer from latest."""
    account, market, day = (_normalize_account(account), _normalize_market(market),
                            _normalize_market_date(market_trading_date))
    store = DecisionHistoryStore(history_path(Path(base).resolve()))
    previous = None
    try:
        with store.connect() as conn:
            for revision in store.revisions(account=account, market=market, market_date=day, conn=conn):
                row = store.get(account=account, market=market, market_date=day, revision=revision, successful=True, conn=conn)
                if row is None:
                    continue
                brief = normalize_persisted_daily_decision_brief(row["payload"])
                intent = row["input"].get("notification_recovery_intent")
                if (isinstance(intent, Mapping)
                        and intent.get("scheduled_target_market") == scheduled_target_market
                        and intent.get("original_failure_key") == original_failure_key
                        and intent.get("original_failure_digest") == original_failure_digest):
                    return {
                        "available": True, "brief": brief, "previous_successful_brief": previous,
                        "recovery_intent": deepcopy(dict(intent)),
                        "current_revision": brief["revision"], "current_brief_digest": daily_brief_digest(brief),
                        "current_candidate_identities": sorted(_candidate_identity_set(brief)),
                    }
                previous = brief
    except (DecisionHistoryError, OSError) as exc:
        raise DailyDecisionBriefStateError(str(exc)) from exc
    return {"available": False}


def record_daily_decision_brief_candidates(
    *,
    base: Path,
    account: str,
    market: str,
    market_trading_date: str,
    revision: int,
    brief_digest: str,
    candidate_identities: list[str] | tuple[str, ...],
    observed_at_utc: datetime | str | None = None,
) -> dict[str, Any]:
    """Replace pending candidates only from the day's latest successful snapshot."""

    base_path = Path(base).resolve()
    account_norm = _normalize_account(account)
    market_norm = _normalize_market(market)
    date_norm = _normalize_market_date(market_trading_date)
    revision_norm = _normalize_revision(revision)
    digest_norm = _normalize_sha256(brief_digest, field="brief_digest")
    identities = _normalize_candidate_identities(
        candidate_identities,
        account=account_norm,
        market=market_norm,
    )
    observed_at = _coerce_utc_iso(observed_at_utc)

    state_dir = paths.account_state_dir(base_path, account_norm)
    state_dir.mkdir(parents=True, exist_ok=True)
    lock_path = state_dir / f"daily_decision_brief.{market_norm}.lock"
    delivery_path = _delivery_path(base_path, account_norm, market_norm)
    with _exclusive_lock(lock_path):
        _validate_successful_revision_source(
            base=base_path,
            account=account_norm,
            market=market_norm,
            market_trading_date=date_norm,
            revision=revision_norm,
            source_digest=digest_norm,
        )
        latest_raw = _history_raw(
            base=base_path, account=account_norm, market=market_norm,
            market_date=date_norm, successful=True,
        )
        latest = _normalize_persisted_brief(
            latest_raw, path=history_path(base_path), account=account_norm, market=market_norm,
        )
        if latest["market_trading_date"] != date_norm or revision_norm > int(latest["revision"]):
            raise DailyDecisionBriefStateError("daily brief candidate revision has no matching successful current")
        state = _load_or_create_delivery_state(
            base=base_path,
            path=delivery_path,
            account=account_norm,
            market=market_norm,
        )
        if revision_norm < int(latest["revision"]):
            day = state["days"].get(date_norm, {})
            return {
                "state": state,
                "market_trading_date": date_norm,
                "pending_candidate_identities": sorted(day.get("pending_candidates", {})),
                "alerted_candidate_identities": sorted(day.get("alerted_candidates", {})),
                "path": delivery_path,
                "applied": False,
                "reason": "stale_revision",
            }
        day = _delivery_day(state, date_norm)
        alerted = set(day["alerted_candidates"])
        existing_pending = day["pending_candidates"]
        day["pending_candidates"] = {
            identity: dict(
                existing_pending.get(identity)
                or {
                    "first_seen_revision": revision_norm,
                    "first_seen_at_utc": observed_at,
                }
            )
            for identity in identities
            if identity not in alerted
        }
        _persist_json(delivery_path, state)
        return {
            "state": state,
            "market_trading_date": date_norm,
            "pending_candidate_identities": sorted(day["pending_candidates"]),
            "alerted_candidate_identities": sorted(alerted),
            "path": delivery_path,
            "applied": True,
            "reason": "applied",
        }


def record_daily_decision_brief_fixed_recovery(
    *,
    base: Path,
    account: str,
    market: str,
    market_trading_date: str,
    scheduled_target_market: str,
    revision: int,
    brief_digest: str,
    candidate_identities: list[str] | tuple[str, ...],
    recorded_at_utc: datetime | str | None = None,
) -> dict[str, Any]:
    """Bind one fixed target to its exact successful Brief before target commit."""

    base_path = Path(base).resolve()
    account_norm = _normalize_account(account)
    market_norm = _normalize_market(market)
    date_norm = _normalize_market_date(market_trading_date)
    target_norm = _normalize_scheduled_target(
        scheduled_target_market,
        market_date=date_norm,
    )
    revision_norm = _normalize_revision(revision)
    digest_norm = _normalize_sha256(brief_digest, field="brief_digest")
    identities = _normalize_candidate_identities(
        candidate_identities,
        account=account_norm,
        market=market_norm,
    )
    source_brief = _validate_successful_revision_source(
        base=base_path,
        account=account_norm,
        market=market_norm,
        market_trading_date=date_norm,
        revision=revision_norm,
        source_digest=digest_norm,
    )
    if identities != sorted(_candidate_identity_set(source_brief)):
        raise ValueError("fixed recovery candidate_identities must match the referenced brief")
    recovery = {
        "scheduled_target_market": target_norm,
        "revision": revision_norm,
        "brief_digest": digest_norm,
        "candidate_identities": identities,
        "recorded_at_utc": _coerce_utc_iso(recorded_at_utc),
    }

    state_dir = paths.account_state_dir(base_path, account_norm)
    state_dir.mkdir(parents=True, exist_ok=True)
    lock_path = state_dir / f"daily_decision_brief.{market_norm}.lock"
    delivery_path = _delivery_path(base_path, account_norm, market_norm)
    recovery_path = _delivery_recovery_path(base_path, account_norm, market_norm)
    with _exclusive_lock(lock_path):
        base_key = str(base_path)
        path_key = str(delivery_path.resolve())
        delivery_raw, file_sha256 = _read_delivery_state_raw(
            delivery_path,
            file_identity=(base_key, path_key, account_norm, market_norm),
        )
        if delivery_raw is not _MISSING:
            delivery = _observe_delivery_state(
                delivery_raw,
                base=base_path,
                path=delivery_path,
                account=account_norm,
                market=market_norm,
                file_sha256=file_sha256,
                _copy_mode="readonly",
                _base_key=base_key,
                _path_key=path_key,
            )
            day = delivery["days"].get(date_norm)
            if isinstance(day, Mapping) and target_norm in day["fixed_reports"]:
                return {
                    "recorded": False,
                    "reason": "envelope_exists",
                    "recovery": None,
                    "path": recovery_path,
                }

        state = _load_or_create_delivery_recovery_state(
            base=base_path,
            path=recovery_path,
            account=account_norm,
            market=market_norm,
        )
        day = state["days"].setdefault(date_norm, {})
        existing = day.get(target_norm)
        if isinstance(existing, Mapping):
            if any(
                existing.get(key) != recovery[key]
                for key in (
                    "scheduled_target_market",
                    "revision",
                    "brief_digest",
                    "candidate_identities",
                )
            ):
                raise DailyDecisionBriefStateError(
                    "fixed recovery target is already bound to another brief revision"
                )
            return {
                "recorded": False,
                "reason": "already_recorded",
                "recovery": dict(existing),
                "path": recovery_path,
            }
        day[target_norm] = recovery
        _persist_json(recovery_path, state)
        return {
            "recorded": True,
            "reason": "recorded",
            "recovery": recovery,
            "path": recovery_path,
        }


def read_daily_decision_brief_fixed_recovery(
    *,
    base: Path,
    account: str,
    market: str,
    market_trading_date: str,
    read_scope: DailyBriefReadScope | None = None,
) -> dict[str, Any]:
    """Read the oldest exact fixed-report recovery not superseded by an envelope."""

    base_path = Path(base).resolve()
    account_norm = _normalize_account(account)
    market_norm = _normalize_market(market)
    date_norm = _normalize_market_date(market_trading_date)
    recovery_path = _delivery_recovery_path(base_path, account_norm, market_norm)
    raw = _read_json_strict(recovery_path)
    if raw is _MISSING:
        return {
            "available": False,
            "reason": "not_found",
            "recovery": None,
            "path": recovery_path,
        }
    state = _normalize_delivery_recovery_state(
        raw,
        base=base_path,
        path=recovery_path,
        account=account_norm,
        market=market_norm,
    )
    fixed_reports: Mapping[str, Any] = {}
    delivery_result = _read_daily_decision_brief_delivery_state_internal(
        base=base_path,
        account=account_norm,
        market=market_norm,
        read_scope=read_scope,
        copy_mode="readonly",
    )
    if delivery_result.get("reason") == "state_invalid":
        raise DailyDecisionBriefStateError(delivery_result["error"])
    if delivery_result.get("available"):
        delivery_day = delivery_result["state"]["days"].get(date_norm)
        if isinstance(delivery_day, Mapping):
            fixed_reports = delivery_day["fixed_reports"]
    recoveries = state["days"].get(date_norm, {})
    for target in sorted(recoveries):
        if target in fixed_reports:
            continue
        recovery = dict(recoveries[target])
        brief = _validate_successful_revision_source(
            base=base_path,
            account=account_norm,
            market=market_norm,
            market_trading_date=date_norm,
            revision=int(recovery["revision"]),
            source_digest=str(recovery["brief_digest"]),
        )
        return {
            "available": True,
            "reason": "recovery_pending",
            "recovery": recovery,
            "brief": brief,
            "brief_digest": daily_brief_digest(brief),
            "candidate_identities": sorted(_candidate_identity_set(brief)),
            "path": recovery_path,
        }
    return {
        "available": False,
        "reason": "none",
        "recovery": None,
        "path": recovery_path,
    }


def prepare_daily_decision_brief_delivery(
    *,
    base: Path,
    account: str,
    market: str,
    market_trading_date: str,
    run_id: str,
    delivery_kind: str,
    source_kind: str,
    source_digest: str,
    rendered_message: str,
    revision: int | None = None,
    scheduled_target_market: str | None = None,
    candidate_identities: list[str] | tuple[str, ...] = (),
    source_reference: str | None = None,
    render_context: Mapping[str, Any] | None = None,
    rendered_transport: Mapping[str, Any] | None = None,
    display_evidence: list[Mapping[str, Any]] | None = None,
    prepared_at_utc: datetime | str | None = None,
) -> dict[str, Any]:
    """Persist an exact v2 delivery envelope and its run-scoped audit copy."""

    base_path = Path(base).resolve()
    account_norm = _normalize_account(account)
    market_norm = _normalize_market(market)
    date_norm = _normalize_market_date(market_trading_date)
    run_id_norm = _normalize_run_id(run_id)
    kind_norm = str(delivery_kind or "").strip().lower()
    if kind_norm not in {"fixed_report", "fixed_failure", "fixed_recovery_report", "candidate_alert"}:
        raise ValueError("delivery_kind must be fixed_report, fixed_failure, or candidate_alert")
    source_kind_norm = str(source_kind or "").strip().lower()
    if source_kind_norm not in {"successful_brief", "scan_failure"}:
        raise ValueError("source_kind must be successful_brief or scan_failure")
    if (kind_norm == "fixed_failure") != (source_kind_norm == "scan_failure"):
        raise ValueError("fixed_failure must use scan_failure and other deliveries must use successful_brief")
    digest_norm = _normalize_sha256(source_digest, field="source_digest")
    message = str(rendered_message or "")
    if not message.strip():
        raise ValueError("rendered_message is required")
    message_sha256 = hashlib.sha256(message.encode("utf-8")).hexdigest()
    rendered_transport_norm = (
        normalize_feishu_notification_envelope(
            rendered_transport,
            expected_text=message,
        )
        if rendered_transport is not None
        else None
    )
    if kind_norm == "fixed_failure" and rendered_transport_norm is not None:
        raise ValueError("fixed_failure must remain a plain-text notification")
    rendered_transport_sha256 = (
        normalized_feishu_notification_envelope_sha256(rendered_transport_norm)
        if rendered_transport_norm is not None
        else None
    )
    prepared_at = _coerce_utc_iso(prepared_at_utc)
    context = dict(render_context or {})
    identities = _normalize_candidate_identities(
        candidate_identities,
        account=account_norm,
        market=market_norm,
    )
    evidence = (
        _normalize_display_evidence(display_evidence, identities=identities)
        if display_evidence is not None else None
    )

    revision_norm: int | None
    source_reference_norm = str(source_reference or "").strip()
    source_brief: dict[str, Any] | None = None
    if source_kind_norm == "successful_brief":
        if revision is None:
            raise ValueError("revision is required for successful_brief delivery")
        revision_norm = _normalize_revision(revision)
        source_brief = _validate_successful_revision_source(
            base=base_path,
            account=account_norm,
            market=market_norm,
            market_trading_date=date_norm,
            revision=revision_norm,
            source_digest=digest_norm,
        )
        source_reference_norm = ""
    else:
        if revision is not None:
            raise ValueError("scan_failure delivery must not reference a revision")
        if not source_reference_norm:
            raise ValueError("source_reference is required for scan_failure delivery")
        source_reference_norm = _validate_failure_source_reference(
            base=base_path,
            source_reference=source_reference_norm,
            source_digest=digest_norm,
        )
        revision_norm = None
    if source_brief is not None and not set(identities).issubset(_candidate_identity_set(source_brief)):
        raise ValueError("candidate_identities must come from the referenced successful brief")
    if source_brief is not None:
        _validate_optional_combo_render_context(
            context,
            brief=source_brief,
            candidate_identities=identities,
        )
    if kind_norm == "fixed_failure" and identities:
        raise ValueError("fixed_failure must not include candidate_identities")

    target_norm: str | None = None
    if kind_norm.startswith("fixed_"):
        target_norm = _normalize_scheduled_target(scheduled_target_market, market_date=date_norm)
        delivery_key = (_recovery_delivery_key if kind_norm == "fixed_recovery_report" else _fixed_delivery_key)(
            market=market_norm,
            market_date=date_norm,
            account=account_norm,
            scheduled_target_market=target_norm,
        )
    else:
        if scheduled_target_market not in (None, ""):
            raise ValueError("candidate_alert must not include scheduled_target_market")
        if not identities:
            raise ValueError("candidate_alert requires candidate_identities")
        delivery_key = _candidate_delivery_key(
            market=market_norm,
            market_date=date_norm,
            account=account_norm,
            candidate_identities=identities,
        )

    envelope = {
        "status": "pending",
        "delivery_kind": kind_norm,
        "source_kind": source_kind_norm,
        "revision": revision_norm,
        "source_run_id": (str(source_brief.get("run_id") or "").strip() or None) if source_brief else None,
        "source_digest": digest_norm,
        "source_reference": source_reference_norm or None,
        "delivery_key": delivery_key,
        "rendered_message": message,
        "message_sha256": message_sha256,
        "rendered_transport": rendered_transport_norm,
        "rendered_transport_sha256": rendered_transport_sha256,
        "candidate_identities": identities,
        "scheduled_target_market": target_norm,
        "render_context": context,
        "first_prepared_at_utc": prepared_at,
        "last_attempt_at_utc": None,
        "confirmed_at_utc": None,
        "confirmed_attribution_route_key": None,
    }
    if evidence is not None:
        envelope["display_evidence"] = evidence

    state_dir = paths.account_state_dir(base_path, account_norm)
    state_dir.mkdir(parents=True, exist_ok=True)
    lock_path = state_dir / f"daily_decision_brief.{market_norm}.lock"
    delivery_path = _delivery_path(base_path, account_norm, market_norm)
    plan_path = (
        paths.run_account_state_dir(base_path, run_id_norm, account_norm)
        / f"daily_decision_brief_delivery_plan.{market_norm}.json"
    )
    with _exclusive_lock(lock_path):
        state = _load_or_create_delivery_state(
            base=base_path,
            path=delivery_path,
            account=account_norm,
            market=market_norm,
        )
        day = _delivery_day(state, date_norm)
        if kind_norm == "fixed_recovery_report":
            existing = day.get("recovery_reports", {}).get(target_norm)
            if not existing:
                raise DailyDecisionBriefStateError("recovery binding is missing")
            if any(existing.get(k) != envelope.get(k) for k in ("delivery_key", "revision", "source_digest", "candidate_identities", "render_context")):
                raise DailyDecisionBriefStateError("recovery binding does not match prepared source")
            if existing["status"] == "pending" and prepared_at >= existing["cutoff_utc"]:
                return {"prepared": False, "reason": "expired", "envelope": None}
            if not existing.get("rendered_message"):
                if existing["status"] != "pending":
                    return {"prepared": False, "reason": "already_final", "envelope": None}
                persisted = {**existing, **envelope}
                prepared = True
            else:
                persisted, prepared = _resolve_prepared_envelope(existing=existing, candidate=envelope, allow_pending_upgrade=False, preserve_attempt_metadata=True)
            day["recovery_reports"][target_norm] = persisted
        elif kind_norm.startswith("fixed_"):
            existing = day["fixed_reports"].get(target_norm)
            persisted, prepared = _resolve_prepared_envelope(
                existing=existing,
                candidate=envelope,
                allow_pending_upgrade=(
                    isinstance(existing, Mapping)
                    and existing.get("delivery_kind") == "fixed_failure"
                    and kind_norm == "fixed_report"
                ),
                preserve_attempt_metadata=True,
            )
            day["fixed_reports"][target_norm] = persisted
        else:
            existing = day.get("candidate_delivery")
            if not set(identities).issubset(day["pending_candidates"]):
                raise DailyDecisionBriefStateError(
                    "candidate delivery identities must be pending for the market date"
                )
            if (
                isinstance(existing, Mapping)
                and existing.get("status") == "confirmed"
                and existing.get("delivery_key") != envelope["delivery_key"]
            ):
                history = day["candidate_delivery_history"]
                if not any(
                    item.get("delivery_key") == existing.get("delivery_key")
                    for item in history
                ):
                    history.append(dict(existing))
                existing = None
            persisted, prepared = _resolve_prepared_envelope(
                existing=existing,
                candidate=envelope,
                allow_pending_upgrade=(
                    isinstance(existing, Mapping)
                    and existing.get("delivery_key") != envelope["delivery_key"]
                ),
                preserve_attempt_metadata=False,
            )
            day["candidate_delivery"] = persisted
        _persist_json(delivery_path, state)
        if kind_norm == "fixed_report":
            _remove_daily_decision_brief_fixed_recovery(
                base=base_path,
                account=account_norm,
                market=market_norm,
                market_trading_date=date_norm,
                scheduled_target_market=str(target_norm),
            )
        plan = {
            "schema_version": "daily_decision_brief_delivery_plan.v1",
            "run_id": run_id_norm,
            "account": account_norm,
            "market": market_norm,
            "market_trading_date": date_norm,
            "envelope": persisted,
        }
        _persist_json(plan_path, plan)
        return {
            "prepared": prepared,
            "reason": "prepared" if prepared else "already_prepared",
            "envelope": persisted,
            "state": state,
            "paths": {"delivery": delivery_path, "run_plan": plan_path},
        }


def _read_daily_decision_brief_delivery_state_internal(
    *,
    base: Path,
    account: str,
    market: str,
    bounded: bool = False,
    read_scope: DailyBriefReadScope | None = None,
    copy_mode: str = "full",
) -> dict[str, Any]:
    if read_scope is not None:
        if bounded:
            raise ValueError("bounded receipt reads cannot share an unbounded read scope")
        return read_scope._delivery_state_with_mode(
            base=base, account=account, market=market, copy_mode=copy_mode,
        )

    base_path = Path(base).resolve()
    account_norm = _normalize_account(account)
    market_norm = _normalize_market(market)
    path = _delivery_path(base_path, account_norm, market_norm)
    base_key = str(base_path)
    path_key = str(path.resolve())
    file_identity = (base_key, path_key, account_norm, market_norm)
    if bounded:
        _invalidate_file_state(file_identity)
        from src.application.receipt_query import read_receipt_json
        raw = read_receipt_json(path)
        file_sha256 = None
    else:
        observation = _BRIEF_HISTORY_OBSERVATION.get()
        if observation is not None and observation.matches(base=base_path, account=account_norm, market=market_norm):
            raw, file_sha256 = observation.delivery_raw(path, file_identity=file_identity)
        else:
            raw, file_sha256 = _read_delivery_state_raw(path, file_identity=file_identity)
    if raw is _MISSING:
        return {"available": False, "reason": "not_found", "state": None, "path": path}
    try:
        state = _observe_delivery_state(
            raw,
            base=base_path,
            path=path,
            account=account_norm,
            market=market_norm,
            file_sha256=file_sha256,
            _copy_mode=copy_mode,
            _base_key=base_key,
            _path_key=path_key,
        )
    except DailyDecisionBriefStateError as exc:
        return {"available": False, "reason": "state_invalid", "error": str(exc), "state": None, "path": path}
    return {"available": True, "reason": "ok", "state": state, "path": path}


def read_daily_decision_brief_delivery_state(
    *,
    base: Path,
    account: str,
    market: str,
    bounded: bool = False,
    read_scope: DailyBriefReadScope | None = None,
) -> dict[str, Any]:
    """Read and validate only v2 delivery state without writing anything."""

    return _read_daily_decision_brief_delivery_state_internal(
        base=base,
        account=account,
        market=market,
        bounded=bounded,
        read_scope=read_scope,
        copy_mode="full",
    )


def read_confirmed_attribution_render_context(
    *, base: Path, account: str, market: str,
    read_scope: DailyBriefReadScope | None = None,
) -> dict[str, Any]:
    """Return the latest successful confirmed envelope's frozen render context."""
    result = _read_daily_decision_brief_delivery_state_internal(
        base=base, account=account, market=market, read_scope=read_scope, copy_mode="readonly",
    )
    confirmed = []
    for day in (result.get("state") or {}).get("days", {}).values():
        envelopes = [*(day.get("fixed_reports") or {}).values(),
                     *(day.get("recovery_reports") or {}).values(),
                     *(day.get("candidate_delivery_history") or [])]
        if day.get("candidate_delivery"):
            envelopes.append(day["candidate_delivery"])
        confirmed.extend(item for item in envelopes
                         if item["status"] == "confirmed" and item["source_kind"] == "successful_brief")
    if not confirmed:
        return {}
    latest = max(confirmed, key=lambda item: (item["confirmed_at_utc"], item["delivery_key"]))
    context = latest.get("render_context") or {}
    if (not context.get("attribution_route_key")
            or context["attribution_route_key"] != latest.get("confirmed_attribution_route_key")):
        return {}
    return deepcopy(dict(context))


def read_daily_brief_fanout_children(
    *, base: Path, account: str, market: str, market_trading_date: str | None = None,
) -> list[dict[str, Any]]:
    """Project shared delivery facts without treating a partial parent as sent."""
    from src.application.notification_fanout import list_notification_fanouts

    children = []
    for fanout in list_notification_fanouts(base=base, account=account, logical_key_prefix="daily-brief:"):
        for child in fanout["children"]:
            metadata = child["spec"]["metadata"]
            if metadata.get("market") != market:
                continue
            if market_trading_date and metadata.get("market_trading_date") != market_trading_date:
                continue
            children.append({**child, "fanout_id": fanout["fanout_id"],
                "logical_key": fanout["logical_key"], "created_at_ms": fanout["created_at_ms"]})
    return children


def read_confirmed_fanout_attribution_context(
    *, base: Path, account: str, market: str, identity_key: str,
) -> dict[str, Any]:
    confirmed = [child for child in read_daily_brief_fanout_children(base=base, account=account, market=market)
        if child["identity_key"] == identity_key and child["delivery_confirmed"]
        and child["spec"]["metadata"].get("delivery_kind") != "fixed_failure"]
    if not confirmed:
        return {}
    latest = max(confirmed, key=lambda child: (child["confirmed_at_ms"], child["child_id"]))
    return dict(latest["spec"]["metadata"].get("render_context") or {})


def read_daily_brief_fanout_recovery_source(
    *, base: Path, account: str, market: str, market_trading_date: str,
    after_utc: str, before_utc: str, original_failure_child_id: str, original_failure_spec_digest: str,
) -> dict[str, Any] | None:
    """Select the earliest committed intent for this exact confirmed failure."""
    after = datetime.fromisoformat(after_utc.replace("Z", "+00:00"))
    before = datetime.fromisoformat(before_utc.replace("Z", "+00:00"))
    store = DecisionHistoryStore(history_path(Path(base).resolve()))
    account, market, day = (_normalize_account(account), _normalize_market(market),
        _normalize_market_date(market_trading_date))
    try:
        with store.connect() as conn:
            for revision in store.revisions(account=account, market=market, market_date=day, conn=conn):
                row = store.get(account=account, market=market, market_date=day, revision=revision, successful=True, conn=conn)
                if row is None:
                    continue
                intent = row["input"].get("notification_recovery_intent") or {}
                for recovery in intent.get("fanout_recoveries", []):
                    if (recovery["original_failure_child_id"] != original_failure_child_id
                            or recovery["original_failure_spec_digest"] != original_failure_spec_digest):
                        continue
                    brief = normalize_persisted_daily_decision_brief(row["payload"])
                    generated = datetime.fromisoformat(brief["generated_at_utc"].replace("Z", "+00:00"))
                    if after < generated <= before and generated < datetime.fromisoformat(recovery["cutoff_utc"]):
                        return {"brief": brief, "recovery_intent": deepcopy(recovery),
                            "current_candidate_identities": sorted(_candidate_identity_set(brief)),
                            "current_revision": brief["revision"], "current_brief_digest": daily_brief_digest(brief)}
    except (DecisionHistoryError, OSError) as exc:
        raise DailyDecisionBriefStateError(str(exc)) from exc
    return None


def record_daily_brief_fanout_plan(*, base: Path, account: str, market: str, run_id: str,
                                  fanouts: list[dict[str, Any]]) -> None:
    """Retain exact run-to-child content references; child facts own outcomes."""
    from domain.storage.json_io import atomic_write_private_json
    from src.application.receipt_query import receipt_digest

    path = paths.run_account_state_dir(base, _normalize_run_id(run_id), _normalize_account(account)) / (
        f"daily_decision_brief_fanout_plan.{_normalize_market(market)}.json")
    entries = [{"fanout_id": item["fanout_id"], "child_id": child["child_id"],
        "spec_digest": receipt_digest(child["spec"])} for item in fanouts for child in item["children"]]
    atomic_write_private_json(path, {"account": account, "market": market, "run_id": run_id, "children": entries})


def _query_daily_brief_fanout_receipts(*, base, account, market, query):
    from src.application.receipt_query import read_receipt_json, receipt_digest, receipt_event, receipt_matches

    children = read_daily_brief_fanout_children(base=base, account=account, market=market)
    selected = None
    if query.get("run_id"):
        run_id = _normalize_run_id(query["run_id"])
        path = paths.run_account_state_dir(base, run_id, account) / f"daily_decision_brief_fanout_plan.{market}.json"
        if path.exists():
            plan = read_receipt_json(path)
            if any(plan.get(key) != value for key, value in (("account", account), ("market", market), ("run_id", run_id))):
                raise ValueError("daily_brief_run_scope_mismatch")
            selected = {entry["child_id"]: entry for entry in plan["children"]}
            retained = {child["child_id"]: child for child in children}
            for child_id, entry in selected.items():
                child = retained.get(child_id)
                if (child is None or child["fanout_id"] != entry["fanout_id"]
                        or receipt_digest(child["spec"]) != entry["spec_digest"]):
                    raise ValueError("daily_brief_run_content_mismatch")
    rows = []
    for child in children:
        metadata = child["spec"]["metadata"]
        if selected is not None and child["child_id"] not in selected:
            continue
        event = receipt_event(source="daily_brief", event_id=child["child_id"], account=account, market=market,
            kind="monitor" if metadata["delivery_kind"] == "candidate_alert" else "scheduled",
            occurred=child["created_at_ms"], recorded=child.get("confirmed_at_ms"), revision=metadata.get("revision"),
            body=child["spec"]["message"], delivery=child["status"],
            run_id=query.get("run_id") if selected is not None else metadata.get("run_id"),
            business_result={"delivery_kind": metadata["delivery_kind"], "fanout_id": child["fanout_id"],
                "route_id": child["route_id"], "identity_key": child["identity_key"],
                "source_digest": metadata.get("source_digest")})
        if receipt_matches(event, query):
            rows.append(event)
    return rows, selected is not None


def read_retryable_daily_decision_brief_delivery(
    *,
    base: Path,
    account: str,
    market: str,
    market_trading_date: str,
    read_scope: DailyBriefReadScope | None = None,
    now_utc: datetime | str | None = None,
) -> dict[str, Any]:
    """Return the next exact pending/ambiguous envelope without mutation."""

    date_norm = _normalize_market_date(market_trading_date)
    result = read_daily_decision_brief_delivery_state(base=base, account=account, market=market, read_scope=read_scope)
    if not result.get("available"):
        return {**result, "envelope": None}
    day = result["state"]["days"].get(date_norm)
    if not day:
        return {**result, "reason": "no_delivery_day", "envelope": None}
    fixed = [day["fixed_reports"][key] for key in sorted(day["fixed_reports"])]
    candidate = day.get("candidate_delivery")
    recoveries = [item for _, item in sorted(day.get("recovery_reports", {}).items()) if item.get("rendered_message")]
    envelopes = fixed + recoveries + ([candidate] if isinstance(candidate, Mapping) else [])
    ambiguous = [item for item in envelopes if item.get("status") == "ambiguous"]
    if ambiguous:
        return {**result, "reason": "ambiguous", "envelope": ambiguous[0]}
    pending_fixed = [item for item in fixed if item.get("status") == "pending"]
    if pending_fixed:
        return {**result, "reason": "pending_fixed", "envelope": pending_fixed[0]}
    pending_recovery = [item for item in recoveries if item["status"] == "pending" and _coerce_utc_iso(now_utc) < item["cutoff_utc"]]
    if pending_recovery:
        return {**result, "reason": "pending_recovery", "envelope": pending_recovery[0]}
    if (
        isinstance(candidate, Mapping)
        and candidate.get("status") == "pending"
        and set(candidate.get("candidate_identities") or []).issubset(day["pending_candidates"])
    ):
        return {**result, "reason": "pending_candidates", "envelope": candidate}
    if isinstance(candidate, Mapping) and candidate.get("status") == "pending":
        return {**result, "reason": "stale_candidate_envelope", "envelope": None}
    return {**result, "reason": "none", "envelope": None}


def list_pending_legacy_daily_brief_deliveries(
    *, base: Path, account: str, market: str, market_trading_date: str,
    now_utc: datetime | str | None = None,
) -> list[dict[str, Any]]:
    """Select original envelopes independently; ambiguous siblings never retry."""
    result = _read_daily_decision_brief_delivery_state_internal(
        base=base, account=account, market=market, copy_mode="readonly",
    )
    if not result.get("available"):
        if result.get("reason") == "state_invalid":
            raise DailyDecisionBriefStateError("legacy daily brief delivery state invalid")
        return []
    day = result["state"]["days"].get(_normalize_market_date(market_trading_date), {})
    envelopes = [*day.get("fixed_reports", {}).values(), *day.get("recovery_reports", {}).values()]
    candidate = day.get("candidate_delivery")
    if candidate and set(candidate["candidate_identities"]).issubset(day.get("pending_candidates", {})):
        envelopes.append(candidate)
    now = _coerce_utc_iso(now_utc)
    return [deepcopy(envelope) for envelope in envelopes if envelope["status"] == "pending"
        and (envelope["delivery_kind"] != "fixed_recovery_report" or now < envelope["cutoff_utc"])]


def classify_retryable_daily_decision_brief_payload(
    *,
    base: Path,
    account: str,
    market: str,
    market_trading_date: str,
    envelope: Mapping[str, Any],
) -> str:
    """Classify one validated frozen envelope without mutating delivery state."""

    base_path = Path(base).resolve()
    account_norm = _normalize_account(account)
    market_norm = _normalize_market(market)
    date_norm = _normalize_market_date(market_trading_date)
    validated_source_raw: list[Mapping[str, Any]] = []
    normalized = _normalize_delivery_envelope(
        envelope,
        base=base_path,
        path=_delivery_path(base_path, account_norm, market_norm),
        account=account_norm,
        market=market_norm,
        market_date=date_norm,
        expected_target=(
            str(envelope.get("scheduled_target_market") or "").strip()
            if str(envelope.get("delivery_kind") or "").startswith("fixed_")
            else None
        ),
        expected_candidate=(str(envelope.get("delivery_kind") or "") == "candidate_alert"),
        validated_source_raw=validated_source_raw,
    )

    if normalized["source_kind"] == "successful_brief":
        raw = validated_source_raw[0]
        if any(
            field in raw for field in RETIRED_DAILY_BRIEF_FIELDS
        ):
            return "legacy_ai_payload_retired"

    message_sources = [str(normalized.get("rendered_message") or "")]
    transport = normalized.get("rendered_transport")
    if isinstance(transport, Mapping):
        message_sources.append(
            json.dumps(transport, ensure_ascii=False, sort_keys=True)
        )
    if any(
        marker in content
        for content in message_sources
        for marker in _RETIRED_AI_MESSAGE_MARKERS
    ):
        return "legacy_ai_payload_retired"
    return "clean"


def record_daily_decision_brief_delivery_attempt(
    *,
    base: Path,
    account: str,
    market: str,
    market_trading_date: str,
    delivery_key: str,
    source_digest: str,
    message_sha256: str,
    transport_idempotency_key: str,
    ambiguous: bool,
    attempted_at_utc: datetime | str | None = None,
) -> dict[str, Any]:
    """Record one exact provider attempt without rotating its envelope."""

    attempted_at = _coerce_utc_iso(attempted_at_utc)
    with _locked_delivery_envelope(
        base=base,
        account=account,
        market=market,
        market_trading_date=market_trading_date,
        delivery_key=delivery_key,
        source_digest=source_digest,
        message_sha256=message_sha256,
        transport_idempotency_key=transport_idempotency_key,
    ) as (state, day, envelope, delivery_path):
        if envelope["status"] in {"confirmed", "expired_unconfirmed"}:
            return {
                "updated": False,
                "reason": "already_final",
                "envelope": deepcopy(envelope),
                "path": delivery_path,
            }
        envelope["last_attempt_at_utc"] = attempted_at
        if ambiguous:
            envelope["status"] = "ambiguous"
        elif envelope["delivery_kind"] == "fixed_recovery_report" and envelope.get("attempt_prior_status") == "pending":
            envelope["status"] = "pending"
        if envelope["delivery_kind"] == "fixed_recovery_report":
            envelope["attempt_prior_status"] = None
        _persist_json(delivery_path, state)
        return {
            "updated": True,
            "reason": "ambiguous" if ambiguous else "definite_failure",
            "envelope": deepcopy(envelope),
            "path": delivery_path,
        }


def validate_daily_decision_brief_delivery_identity(
    *,
    base: Path,
    account: str,
    market: str,
    market_trading_date: str,
    delivery_key: str,
    source_digest: str,
    message_sha256: str,
    transport_idempotency_key: str,
) -> dict[str, Any]:
    """Validate and return the exact persisted envelope without mutating it."""

    with _locked_delivery_envelope(
        base=base,
        account=account,
        market=market,
        market_trading_date=market_trading_date,
        delivery_key=delivery_key,
        source_digest=source_digest,
        message_sha256=message_sha256,
        transport_idempotency_key=transport_idempotency_key,
    ) as (_state, _day, envelope, delivery_path):
        return {
            "available": True,
            "delivery_kind": str(envelope["delivery_kind"]),
            "status": str(envelope["status"]),
            "envelope": deepcopy(envelope),
            "path": delivery_path,
        }


def confirm_daily_decision_brief_delivery_v2(
    *,
    base: Path,
    account: str,
    market: str,
    market_trading_date: str,
    delivery_key: str,
    source_digest: str,
    message_sha256: str,
    transport_idempotency_key: str,
    confirmed_at_utc: datetime | str | None = None,
    attribution_route_key: str | None = None,
) -> dict[str, Any]:
    """Confirm one exact v2 envelope and advance candidate delivery state."""

    confirmed_at = _coerce_utc_iso(confirmed_at_utc)
    route_key = (_normalize_sha256(attribution_route_key, field="attribution_route_key")
                 if attribution_route_key is not None else None)
    with _locked_delivery_envelope(
        base=base,
        account=account,
        market=market,
        market_trading_date=market_trading_date,
        delivery_key=delivery_key,
        source_digest=source_digest,
        message_sha256=message_sha256,
        transport_idempotency_key=transport_idempotency_key,
    ) as (state, day, envelope, delivery_path):
        if envelope["status"] == "expired_unconfirmed":
            raise DailyDecisionBriefStateError("expired daily brief delivery cannot be confirmed")
        if envelope["status"] == "confirmed":
            return {
                "advanced": False,
                "reason": "already_confirmed",
                "envelope": deepcopy(envelope),
                "path": delivery_path,
            }
        _mark_delivery_envelope_confirmed(
            day=day,
            envelope=envelope,
            confirmed_at=confirmed_at,
        )
        envelope["confirmed_attribution_route_key"] = route_key
        _persist_json(delivery_path, state)
        return {
            "advanced": True,
            "reason": "confirmed",
            "envelope": deepcopy(envelope),
            "path": delivery_path,
        }


def reconcile_daily_decision_brief_delivery_resolution(
    *,
    base: Path,
    account: str,
    market: str,
    market_trading_date: str,
    delivery_key: str,
    source_digest: str,
    message_sha256: str,
    transport_idempotency_key: str,
    resolution: str,
    resolved_at_utc: datetime | str,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Bind an operator resolution to the exact frozen delivery envelope."""

    outcome = str(resolution or "").strip().lower()
    if outcome not in {"delivered", "failed"}:
        raise ValueError("daily brief delivery resolution must be delivered or failed")
    resolved_at = _coerce_utc_iso(resolved_at_utc)
    with _locked_delivery_envelope(
        base=base,
        account=account,
        market=market,
        market_trading_date=market_trading_date,
        delivery_key=delivery_key,
        source_digest=source_digest,
        message_sha256=message_sha256,
        transport_idempotency_key=transport_idempotency_key,
    ) as (state, day, envelope, delivery_path):
        status = str(envelope["status"])
        if outcome == "delivered":
            if status == "expired_unconfirmed":
                raise DailyDecisionBriefStateError(
                    "expired daily brief delivery cannot be resolved as delivered"
                )
            would_change = status != "confirmed"
            if would_change and not dry_run:
                _mark_delivery_envelope_confirmed(
                    day=day,
                    envelope=envelope,
                    confirmed_at=resolved_at,
                )
        else:
            if status == "confirmed":
                raise DailyDecisionBriefStateError(
                    "confirmed daily brief delivery cannot be resolved as failed"
                )
            if status == "expired_unconfirmed":
                raise DailyDecisionBriefStateError(
                    "expired daily brief delivery cannot be retried"
                )
            would_change = status != "pending"
            if not dry_run:
                envelope["status"] = "pending"
                if envelope["delivery_kind"] == "fixed_recovery_report":
                    envelope["attempt_prior_status"] = None
                envelope["last_attempt_at_utc"] = resolved_at
                envelope["confirmed_at_utc"] = None
        if would_change and not dry_run:
            _persist_json(delivery_path, state)
        return {
            "updated": bool(would_change and not dry_run),
            "would_change": would_change,
            "dry_run": bool(dry_run),
            "reason": (
                "confirmed"
                if outcome == "delivered" and would_change
                else "already_confirmed"
                if outcome == "delivered"
                else "retry_enabled"
                if would_change
                else "already_pending"
            ),
            "envelope": deepcopy(envelope),
            "path": delivery_path,
        }


def _mark_delivery_envelope_confirmed(
    *,
    day: dict[str, Any],
    envelope: dict[str, Any],
    confirmed_at: str,
) -> None:
    envelope["status"] = "confirmed"
    if envelope["delivery_kind"] == "fixed_recovery_report":
        envelope["attempt_prior_status"] = None
    envelope["last_attempt_at_utc"] = confirmed_at
    envelope["confirmed_at_utc"] = confirmed_at
    if envelope["delivery_kind"] not in {"fixed_report", "fixed_recovery_report", "candidate_alert"}:
        return
    revision = int(envelope["revision"])
    via = str(envelope["delivery_kind"])
    evidence = envelope.get("display_evidence")
    notified = (
        {row["identity"] for row in evidence
         if row["state"] == "expanded" or (
             row["state"] == "summary_notified"
             and not row["identity"].startswith("position-roll:")
         )}
        if evidence is not None else set(envelope["candidate_identities"])
    )
    for identity in envelope["candidate_identities"]:
        if identity not in notified:
            continue
        day["alerted_candidates"].setdefault(
            identity,
            {
                "revision": revision,
                "brief_digest": str(envelope["source_digest"]),
                "delivery_key": str(envelope["delivery_key"]),
                "confirmed_at_utc": confirmed_at,
                "via": via,
            },
        )
        day["pending_candidates"].pop(identity, None)


def expire_daily_decision_brief_delivery_day(
    *,
    base: Path,
    account: str,
    market: str,
    market_trading_date: str,
) -> dict[str, Any]:
    """Expire unresolved envelopes for one market day without touching later days."""

    base_path = Path(base).resolve()
    account_norm = _normalize_account(account)
    market_norm = _normalize_market(market)
    date_norm = _normalize_market_date(market_trading_date)
    delivery_path = _delivery_path(base_path, account_norm, market_norm)
    lock_path = paths.account_state_dir(base_path, account_norm) / f"daily_decision_brief.{market_norm}.lock"
    with _exclusive_lock(lock_path):
        base_key = str(base_path)
        path_key = str(delivery_path.resolve())
        raw, file_sha256 = _read_delivery_state_raw(
            delivery_path,
            file_identity=(base_key, path_key, account_norm, market_norm),
        )
        if raw is _MISSING:
            return {"updated": False, "reason": "not_found", "path": delivery_path}
        state = _observe_delivery_state(
            raw,
            base=base_path,
            path=delivery_path,
            account=account_norm,
            market=market_norm,
            file_sha256=file_sha256,
            _copy_mode="writable_day",
            _target_date=date_norm,
            _base_key=base_key,
            _path_key=path_key,
        )
        day = state["days"].get(date_norm)
        if not day:
            return {"updated": False, "reason": "no_delivery_day", "path": delivery_path}
        changed = False
        envelopes = list(day["fixed_reports"].values()) + list(day.get("recovery_reports", {}).values())
        if isinstance(day.get("candidate_delivery"), Mapping):
            envelopes.append(day["candidate_delivery"])
        for envelope in envelopes:
            if envelope["status"] in {"pending", "ambiguous"}:
                envelope["status"] = "expired_unconfirmed"
                changed = True
        if changed:
            _persist_json(delivery_path, state)
        return {
            "updated": changed,
            "reason": "expired" if changed else "already_final",
            "path": delivery_path,
        }


def read_run_daily_decision_brief(
    *, base: Path, account: str, market: str, run_id: str,
) -> dict[str, Any]:
    """Read only this run, reconciling a success export with immutable history.

    Failures are retained in history without a success export. Missing success
    exports/history never fall back to current or another run's revision.
    """
    base = Path(base).resolve()
    account = _normalize_account(account)
    market = _normalize_market(market)
    run_id = _normalize_run_id(run_id)
    path = paths.run_account_state_dir(base, run_id, account) / f"daily_decision_brief.{market}.json"
    unavailable = {"available": False, "brief": None, "path": path}
    try:
        if not history_path(base).exists():
            return {**unavailable, "reason": "not_found"}
        row = DecisionHistoryStore(history_path(base)).get(
            account=account, market=market, run_id=run_id, _payload_only=True,
        )
        if row is None:
            return {**unavailable, "reason": "not_found"}
        brief = _normalize_persisted_brief(row["payload"], path=history_path(base), account=account, market=market)
        if row["successful"]:
            exported = _read_json_strict(path)
            if exported is _MISSING:
                return {**unavailable, "reason": "not_found"}
            exported = _normalize_persisted_brief(exported, path=path, account=account, market=market)
            if (exported["run_id"], exported["market_trading_date"], exported["revision"]) != (
                run_id, brief["market_trading_date"], brief["revision"],
            ):
                raise DailyDecisionBriefStateError(f"daily brief run export identity mismatch: {path}")
            _validate_successful_revision_source(
                base=base, account=account, market=market,
                market_trading_date=brief["market_trading_date"], revision=int(brief["revision"]),
                source_digest=daily_brief_digest(exported),
            )
    except (DailyDecisionBriefStateError, DecisionHistoryError, OSError, UnicodeError) as exc:
        return {**unavailable, "reason": "state_invalid", "error": str(exc)}
    return {
        "available": True, "reason": "ok" if row["successful"] else "scan_failed",
        "brief": brief, "brief_digest": daily_brief_digest(brief),
        "path": path if row["successful"] else history_path(base),
    }


def _read_latest_attempt(*, base: Path, account: str, market: str) -> dict[str, Any]:
    unavailable = {"available": False, "account": account, "market": market}
    try:
        if not history_path(base).exists():
            return {**unavailable, "reason": "not_found"}
        row = DecisionHistoryStore(history_path(base)).get(account=account, market=market, _payload_only=True)
        if row is None:
            return {**unavailable, "reason": "not_found"}
        brief = _normalize_persisted_brief(row["payload"], path=history_path(base), account=account, market=market)
    except (DecisionHistoryError, DailyDecisionBriefStateError, OSError):
        return {**unavailable, "reason": "state_invalid"}
    return {
        "available": True,
        "reason": "ok" if row["successful"] else "scan_failed",
        **{key: brief[key] for key in (
            "account", "market", "market_trading_date", "run_id", "revision",
            "generated_at_utc", "status", "actionability",
        )},
        "reason_codes": sorted({str(gap["reason"]) for gap in brief["data_gaps"] if gap.get("reason")}),
    }


def read_latest_daily_decision_brief(*, base: Path, account: str, market: str) -> dict[str, Any]:
    """Read the latest successful content alongside the latest recorded attempt."""
    base_path = Path(base).resolve()
    account_norm = _normalize_account(account)
    market_norm = _normalize_market(market)
    path = _current_path(base_path, account_norm, market_norm)
    result = _read_brief_result(base=base_path, path=path, account=account_norm, market=market_norm)
    attempt = _read_latest_attempt(base=base_path, account=account_norm, market=market_norm)
    if not result.get("available"):
        return {**result, "latest_attempt": attempt}
    try:
        _validate_current_revision(
            base=base_path,
            current=result["brief"],
            current_path=path,
        )
    except DailyDecisionBriefStateError as exc:
        return {
            "available": False, "reason": "state_invalid", "error": str(exc),
            "brief": None, "path": path, "latest_attempt": attempt,
        }
    return {**result, "latest_attempt": attempt}


def read_daily_decision_brief(
    *,
    base: Path,
    account: str,
    market: str,
    market_trading_date: str,
    revision: int | None = None,
) -> dict[str, Any]:
    base_path = Path(base).resolve()
    account_norm = _normalize_account(account)
    market_norm = _normalize_market(market)
    date_norm = _normalize_market_date(market_trading_date)
    if revision is None:
        listed = list_daily_decision_brief_revisions(
            base=base_path,
            account=account_norm,
            market=market_norm,
            market_trading_date=date_norm,
        )
        if not listed["available"]:
            return listed
        revision_norm = int(listed["revisions"][-1])
    else:
        revision_norm = _normalize_revision(revision)
    path = _revision_path(base_path, account_norm, market_norm, date_norm, revision_norm)
    return _read_brief_result(
        base=base_path, path=path,
        account=account_norm,
        market=market_norm,
        market_trading_date=date_norm,
        revision=revision_norm,
    )


def list_daily_decision_brief_revisions(
    *,
    base: Path,
    account: str,
    market: str,
    market_trading_date: str,
) -> dict[str, Any]:
    base_path = Path(base).resolve()
    account_norm = _normalize_account(account)
    market_norm = _normalize_market(market)
    date_norm = _normalize_market_date(market_trading_date)
    try:
        revisions = _list_revision_numbers(
            base=base_path,
            account=account_norm,
            market=market_norm,
            market_trading_date=date_norm,
        )
    except DailyDecisionBriefStateError as exc:
        return {"available": False, "reason": "state_invalid", "error": str(exc), "revisions": []}
    if not revisions:
        return {
            "available": False,
            "reason": "not_found",
            "account": account_norm,
            "market": market_norm,
            "market_trading_date": date_norm,
            "revisions": [],
        }
    return {
        "available": True,
        "reason": "ok",
        "account": account_norm,
        "market": market_norm,
        "market_trading_date": date_norm,
        "revisions": revisions,
    }


def read_combo_candidate_exposures_batch(
    *, base: Path, account: str, market: str, market_trading_dates: Iterable[str],
) -> dict[str, dict[str, Any]]:
    """Observe one account/market's requested dates in one read-only operation.

    Raw history for requested dates and dates referenced by delivery state is
    copied from one snapshot. Decode and validation run after the transaction closes.
    Already validated source normalization is reused with independent result copies.
    No observation survives this call; independent readers always observe anew.
    """
    identity = dict(base=Path(base).resolve(), account=_normalize_account(account), market=_normalize_market(market))
    dates = list(dict.fromkeys(_normalize_market_date(day) for day in market_trading_dates))
    if not dates:
        return {}
    with _brief_history_observation(**identity, market_dates=dates) as observation:
        return {day: read_combo_candidate_exposures(
            **identity, market_trading_date=day, read_scope=observation) for day in dates}


def read_combo_candidate_exposures(
    *,
    base: Path,
    account: str,
    market: str,
    market_trading_date: str,
    read_scope: DailyBriefReadScope | None = None,
) -> dict[str, Any]:
    """Rebuild exact Combo exposure facts from frozen Brief and delivery state."""

    base_path = Path(base).resolve()
    account_norm = _normalize_account(account)
    market_norm = _normalize_market(market)
    date_norm = _normalize_market_date(market_trading_date)
    listed = list_daily_decision_brief_revisions(
        base=base_path,
        account=account_norm,
        market=market_norm,
        market_trading_date=date_norm,
    )
    if not listed.get("available"):
        return {**listed, "complete": False, "delivery_available": False, "exposures": []}
    delivery_result = read_daily_decision_brief_delivery_state(
        base=base_path,
        account=account_norm,
        market=market_norm,
        read_scope=read_scope,
    )
    delivery_day = (
        (delivery_result.get("state") or {}).get("days", {}).get(date_norm)
        if delivery_result.get("available")
        else None
    )
    envelopes: list[dict[str, Any]] = []
    if isinstance(delivery_day, Mapping):
        envelopes.extend(
            dict(item)
            for item in (delivery_day.get("fixed_reports") or {}).values()
            if isinstance(item, Mapping)
        )
        envelopes.extend(
            dict(item)
            for item in (delivery_day.get("recovery_reports") or {}).values()
            if isinstance(item, Mapping)
        )
        candidate = delivery_day.get("candidate_delivery")
        if isinstance(candidate, Mapping):
            envelopes.append(dict(candidate))
        envelopes.extend(
            dict(item)
            for item in (delivery_day.get("candidate_delivery_history") or [])
            if isinstance(item, Mapping)
        )

    if isinstance(read_scope, _BriefHistoryObservation):
        fanout_children = read_scope.fanout_children(date_norm)
    else:
        fanout_children = read_daily_brief_fanout_children(base=base_path, account=account_norm,
            market=market_norm, market_trading_date=date_norm)
    for child in fanout_children:
        metadata = child["spec"]["metadata"]
        if metadata["delivery_kind"] != "fixed_failure":
            envelopes.append({"status": child["status"], "source_kind": "successful_brief",
                "delivery_key": child["child_id"], **{key: metadata.get(key) for key in
                    ("revision", "source_digest", "render_context")},
                **({"display_evidence": metadata["display_evidence"]}
                   if "display_evidence" in metadata else {})})
    delivery_available = delivery_result.get("available") is True or (
        delivery_result.get("reason") == "not_found" and bool(fanout_children))

    out_by_id: dict[str, dict[str, Any]] = {}
    invalid_revisions: list[int] = []
    for revision in listed["revisions"]:
        compatible_digests: list[str] = []
        result = _read_brief_result(
            base=base_path, path=_revision_path(base_path, account_norm, market_norm, date_norm, int(revision)),
            account=account_norm,
            market=market_norm,
            market_trading_date=date_norm,
            revision=int(revision),
            source_digests=compatible_digests,
            read_only=True,
        )
        if not result.get("available"):
            invalid_revisions.append(int(revision))
            continue
        brief = result["brief"]
        exposures = derive_combo_candidate_exposures(brief)
        for exposure in exposures:
            item = dict(exposure)
            confirmed_envelopes = [
                envelope
                for envelope in envelopes
                if envelope.get("status") == "confirmed"
                and envelope.get("source_kind") == "successful_brief"
                and envelope.get("revision") is not None
                and int(envelope["revision"]) == int(revision)
                and str(envelope.get("source_digest") or "") in compatible_digests
                and str(item["candidate_exposure_id"])
                in set((envelope.get("render_context") or {}).get("candidate_exposure_ids") or [])
                and str(item["candidate_occurrence_id"])
                in set((envelope.get("render_context") or {}).get("candidate_occurrence_ids") or [])
                and ("display_evidence" not in envelope or any(
                    row.get("identity") == item["candidate_identity"] and row.get("state") == "expanded"
                    for row in envelope["display_evidence"]
                ))
            ]
            item["delivery_confirmed"] = bool(confirmed_envelopes)
            item["confirmed_delivery_keys"] = sorted(
                {str(envelope.get("delivery_key") or "") for envelope in confirmed_envelopes}
                - {""}
            )
            out_by_id[str(item["candidate_exposure_id"])] = item
    return {
        "available": True,
        "reason": "partial" if invalid_revisions or not delivery_available else "ok",
        "complete": not invalid_revisions and delivery_available,
        "delivery_available": delivery_available,
        "account": account_norm,
        "market": market_norm,
        "market_trading_date": date_norm,
        "invalid_revisions": invalid_revisions,
        "exposures": [out_by_id[key] for key in sorted(out_by_id)],
    }


def _read_brief_result(
    *,
    base: Path,
    path: Path,
    account: str,
    market: str,
    market_trading_date: str | None = None,
    revision: int | None = None,
    source_digests: list[str] | None = None,
    read_only: bool = False,
) -> dict[str, Any]:
    digests: list[str] = []
    try:
        raw = _history_raw(base=base, account=account, market=market, market_date=market_trading_date,
                           revision=revision, successful=market_trading_date is None)
        if raw is _MISSING:
            return {"available": False, "reason": "not_found", "brief": None, "path": path}
        observation = _BRIEF_HISTORY_OBSERVATION.get()
        validated = None
        if (observation is not None and observation.matches(base=base, account=account, market=market)
                and market_trading_date is not None and revision is not None):
            cache_key = observation._validated_sources.pop(
                (market_trading_date, revision, _observed_source_content_hash(raw)), None)
            if cache_key is not None:
                validated = _get_validated_brief(cache_key)
        if validated is None:
            brief = _normalize_persisted_brief(
                raw, path=path, account=account, market=market, source_digests=digests,
            )
        else:
            # Only the private exposure reader inspects cached evidence directly.
            brief = validated[0] if read_only else deepcopy(validated[0])
            digests.extend(validated[1])
            if brief["account"] != account or brief["market"] != market:
                raise DailyDecisionBriefStateError(f"daily brief state identity mismatch: {path}")
        if market_trading_date is not None and brief["market_trading_date"] != market_trading_date:
            raise DailyDecisionBriefStateError(f"daily brief date mismatch: {path}")
        if revision is not None and int(brief["revision"]) != revision:
            raise DailyDecisionBriefStateError(f"daily brief revision mismatch: {path}")
    except DailyDecisionBriefStateError as exc:
        return {"available": False, "reason": "state_invalid", "error": str(exc), "brief": None, "path": path}
    if source_digests is not None:
        source_digests.extend(digests)
    return {
        "available": True,
        "reason": "ok",
        "brief": brief,
        "brief_digest": digests[0],
        "candidate_identities": sorted(_candidate_identity_set(brief)),
        "path": path,
    }


def _current_path(base: Path, account: str, market: str) -> Path:
    return paths.account_state_dir(base, account) / f"daily_decision_brief.{market}.current.json"


def _revision_path(base: Path, account: str, market: str, market_date: str, revision: int) -> Path:
    return paths.account_state_dir(base, account) / (
        f"daily_decision_brief.{market}.{market_date}.r{int(revision):04d}.json"
    )


def _delivery_path(base: Path, account: str, market: str) -> Path:
    return paths.account_state_dir(base, account) / f"daily_decision_brief.{market}.delivery.json"


def _delivery_recovery_path(base: Path, account: str, market: str) -> Path:
    return paths.account_state_dir(base, account) / f"daily_decision_brief.{market}.recovery.json"


def _list_revision_numbers(
    *,
    base: Path,
    account: str,
    market: str,
    market_trading_date: str,
) -> list[int]:
    try:
        observation = _BRIEF_HISTORY_OBSERVATION.get()
        if observation is not None and observation.matches(base=base, account=account, market=market):
            return observation.revisions(market_trading_date)
        return DecisionHistoryStore(history_path(base)).revisions(account=account, market=market, market_date=market_trading_date)
    except (DecisionHistoryError, OSError) as exc:
        raise DailyDecisionBriefStateError(str(exc)) from exc


def _normalize_persisted_brief(
    raw: Any, *, path: Path, account: str, market: str,
    source_digests: list[str] | None = None,
) -> dict[str, Any]:
    if not isinstance(raw, Mapping):
        raise DailyDecisionBriefStateError(f"daily brief state is not an object: {path}")
    try:
        if source_digests is None:
            brief = normalize_persisted_daily_decision_brief(raw)
        else:
            # Keep legacy digests tied to this raw observation, before stripping.
            brief, digests = normalize_persisted_daily_decision_brief_with_digests(raw)
    except (TypeError, ValueError) as exc:
        raise DailyDecisionBriefStateError(f"daily brief state is incompatible: {path}: {exc}") from exc
    if brief["account"] != account or brief["market"] != market:
        raise DailyDecisionBriefStateError(f"daily brief state identity mismatch: {path}")
    if source_digests is not None:
        source_digests.extend(digests)
    return brief


def _empty_delivery_state(*, account: str, market: str) -> dict[str, Any]:
    return {
        "schema_version": DELIVERY_STATE_SCHEMA_VERSION,
        "account": account,
        "market": market,
        "days": {},
    }


def _load_or_create_delivery_state(
    *,
    base: Path,
    path: Path,
    account: str,
    market: str,
    copy_mode: str = "full",
    target_date: str | None = None,
) -> dict[str, Any]:
    base_key = str(base.resolve())
    path_key = str(path.resolve())
    raw, file_sha256 = _read_delivery_state_raw(
        path,
        file_identity=(base_key, path_key, account, market),
    )
    if raw is _MISSING:
        return _empty_delivery_state(account=account, market=market)
    return _observe_delivery_state(
        raw,
        base=base,
        path=path,
        account=account,
        market=market,
        file_sha256=file_sha256,
        _copy_mode=copy_mode,
        _target_date=target_date,
        _base_key=base_key,
        _path_key=path_key,
    )


def _empty_delivery_recovery_state(*, account: str, market: str) -> dict[str, Any]:
    return {
        "schema_version": DELIVERY_RECOVERY_SCHEMA_VERSION,
        "account": account,
        "market": market,
        "days": {},
    }


def _load_or_create_delivery_recovery_state(
    *,
    base: Path,
    path: Path,
    account: str,
    market: str,
) -> dict[str, Any]:
    raw = _read_json_strict(path)
    if raw is _MISSING:
        return _empty_delivery_recovery_state(account=account, market=market)
    return _normalize_delivery_recovery_state(
        raw,
        base=base,
        path=path,
        account=account,
        market=market,
    )


@daily_brief_phase("history_validate", operation="normalize_delivery_recovery_state")
def _normalize_delivery_recovery_state(
    raw: Any,
    *,
    base: Path,
    path: Path,
    account: str,
    market: str,
) -> dict[str, Any]:
    if not isinstance(raw, Mapping):
        raise DailyDecisionBriefStateError(f"daily brief recovery state is not an object: {path}")
    if raw.get("schema_version") != DELIVERY_RECOVERY_SCHEMA_VERSION:
        raise DailyDecisionBriefStateError(f"unsupported daily brief recovery schema: {path}")
    try:
        state_account = _normalize_account(raw.get("account"))
        state_market = _normalize_market(raw.get("market"))
    except ValueError as exc:
        raise DailyDecisionBriefStateError(f"daily brief recovery state is incompatible: {path}: {exc}") from exc
    if state_account != account or state_market != market:
        raise DailyDecisionBriefStateError(f"daily brief recovery identity mismatch: {path}")
    raw_days = raw.get("days")
    if not isinstance(raw_days, Mapping):
        raise DailyDecisionBriefStateError(f"daily brief recovery days are invalid: {path}")

    days: dict[str, dict[str, Any]] = {}
    for raw_date, raw_recoveries in sorted(raw_days.items()):
        try:
            market_date = _normalize_market_date(raw_date)
        except ValueError as exc:
            raise DailyDecisionBriefStateError(f"daily brief recovery date is invalid: {path}: {exc}") from exc
        if not isinstance(raw_recoveries, Mapping):
            raise DailyDecisionBriefStateError(f"daily brief recoveries are invalid: {path}: {market_date}")
        normalized_recoveries: dict[str, Any] = {}
        for raw_target, raw_recovery in sorted(raw_recoveries.items()):
            if not isinstance(raw_recovery, Mapping):
                raise DailyDecisionBriefStateError(f"daily brief recovery is invalid: {path}: {raw_target}")
            try:
                target = _normalize_scheduled_target(raw_target, market_date=market_date)
                stored_target = _normalize_scheduled_target(
                    raw_recovery.get("scheduled_target_market"),
                    market_date=market_date,
                )
                revision = _normalize_revision(raw_recovery.get("revision"))
                digest = _normalize_sha256(raw_recovery.get("brief_digest"), field="brief_digest")
                recorded_at = _normalize_required_utc_iso(
                    raw_recovery.get("recorded_at_utc"),
                    field="recorded_at_utc",
                )
                identities = _normalize_candidate_identities(
                    raw_recovery.get("candidate_identities") or [],
                    account=account,
                    market=market,
                )
            except ValueError as exc:
                raise DailyDecisionBriefStateError(f"daily brief recovery is invalid: {path}: {exc}") from exc
            if target != stored_target:
                raise DailyDecisionBriefStateError(f"daily brief recovery target mismatch: {path}: {target}")
            source_brief = _validate_successful_revision_source(
                base=base,
                account=account,
                market=market,
                market_trading_date=market_date,
                revision=revision,
                source_digest=digest,
            )
            if identities != sorted(_candidate_identity_set(source_brief)):
                raise DailyDecisionBriefStateError(f"daily brief recovery candidates mismatch: {path}: {target}")
            normalized_recoveries[target] = {
                "scheduled_target_market": target,
                "revision": revision,
                "brief_digest": daily_brief_digest(source_brief),
                "candidate_identities": identities,
                "recorded_at_utc": recorded_at,
            }
        days[market_date] = normalized_recoveries
    return {
        "schema_version": DELIVERY_RECOVERY_SCHEMA_VERSION,
        "account": account,
        "market": market,
        "days": days,
    }


def _remove_daily_decision_brief_fixed_recovery(
    *,
    base: Path,
    account: str,
    market: str,
    market_trading_date: str,
    scheduled_target_market: str,
) -> None:
    path = _delivery_recovery_path(base, account, market)
    raw = _read_json_strict(path)
    if raw is _MISSING:
        return
    state = _normalize_delivery_recovery_state(
        raw,
        base=base,
        path=path,
        account=account,
        market=market,
    )
    day = state["days"].get(market_trading_date)
    if not isinstance(day, dict) or scheduled_target_market not in day:
        return
    day.pop(scheduled_target_market, None)
    if not day:
        state["days"].pop(market_trading_date, None)
    _persist_json(path, state)


def _delivery_day(state: dict[str, Any], market_date: str) -> dict[str, Any]:
    return state["days"].setdefault(
        market_date,
        {
            "fixed_reports": {},
            "pending_candidates": {},
            "alerted_candidates": {},
            "candidate_delivery": None,
            "candidate_delivery_history": [],
        },
    )


def _delivery_raw_days(raw: Any, *, path: Path, account: str, market: str) -> Mapping[str, Any]:
    if not isinstance(raw, Mapping):
        raise DailyDecisionBriefStateError(f"daily brief delivery state is not an object: {path}")
    if raw.get("schema_version") not in {DELIVERY_STATE_SCHEMA_VERSION, DELIVERY_STATE_V3}:
        raise DailyDecisionBriefStateError(f"unsupported daily brief delivery schema: {path}")
    try:
        state_account = _normalize_account(raw.get("account"))
        state_market = _normalize_market(raw.get("market"))
    except ValueError as exc:
        raise DailyDecisionBriefStateError(f"daily brief delivery state is incompatible: {path}: {exc}") from exc
    if state_account != account or state_market != market:
        raise DailyDecisionBriefStateError(f"daily brief delivery identity mismatch: {path}")
    raw_days = raw.get("days")
    if not isinstance(raw_days, Mapping):
        raise DailyDecisionBriefStateError(f"daily brief delivery days are invalid: {path}")

    return raw_days


@daily_brief_phase("history_validate", operation="normalize_delivery_state")
def _normalize_delivery_state(
    raw: Any,
    *,
    base: Path,
    path: Path,
    account: str,
    market: str,
    successful_sources: _SuccessfulRevisionSources | None = None,
) -> dict[str, Any]:
    raw_days = _delivery_raw_days(raw, path=path, account=account, market=market)
    # Each normalization observes its sources once; the caller may retain the
    # content hashes as dependencies, but must read those sources again on reuse.
    if successful_sources is None:
        successful_sources = {}
    days: dict[str, Any] = {}
    for raw_date, raw_day in sorted(raw_days.items()):
        try:
            market_date = _normalize_market_date(raw_date)
        except ValueError as exc:
            raise DailyDecisionBriefStateError(f"daily brief delivery date is invalid: {path}: {exc}") from exc
        if not isinstance(raw_day, Mapping):
            raise DailyDecisionBriefStateError(f"daily brief delivery day is not an object: {path}: {market_date}")
        fixed_raw = raw_day.get("fixed_reports")
        pending_raw = raw_day.get("pending_candidates")
        alerted_raw = raw_day.get("alerted_candidates")
        if not isinstance(fixed_raw, Mapping) or not isinstance(pending_raw, Mapping) or not isinstance(alerted_raw, Mapping):
            raise DailyDecisionBriefStateError(f"daily brief delivery day collections are invalid: {path}: {market_date}")

        fixed: dict[str, Any] = {}
        for raw_target, raw_envelope in sorted(fixed_raw.items()):
            try:
                target = _normalize_scheduled_target(raw_target, market_date=market_date)
            except ValueError as exc:
                raise DailyDecisionBriefStateError(f"daily brief fixed target is invalid: {path}: {exc}") from exc
            fixed[target] = _normalize_delivery_envelope(
                raw_envelope,
                base=base,
                path=path,
                account=account,
                market=market,
                market_date=market_date,
                expected_target=target,
                expected_candidate=False,
                successful_sources=successful_sources,
            )

        if any(item["delivery_kind"] == "fixed_recovery_report" for item in fixed.values()):
            raise DailyDecisionBriefStateError("recovery cannot replace an original fixed report")

        pending: dict[str, Any] = {}
        for raw_identity, raw_pending in sorted(pending_raw.items()):
            try:
                identity = _normalize_candidate_identities(
                    [raw_identity],
                    account=account,
                    market=market,
                )[0]
            except ValueError as exc:
                raise DailyDecisionBriefStateError(
                    f"daily brief pending candidate identity is invalid: {path}: {exc}"
                ) from exc
            if not isinstance(raw_pending, Mapping):
                raise DailyDecisionBriefStateError(f"daily brief pending candidate is invalid: {path}: {identity}")
            try:
                first_revision = _normalize_revision(raw_pending.get("first_seen_revision"))
                first_seen = _normalize_required_utc_iso(
                    raw_pending.get("first_seen_at_utc"),
                    field="first_seen_at_utc",
                )
            except ValueError as exc:
                raise DailyDecisionBriefStateError(f"daily brief pending candidate is invalid: {path}: {exc}") from exc
            pending[identity] = {
                "first_seen_revision": first_revision,
                "first_seen_at_utc": first_seen,
            }

        alerted: dict[str, Any] = {}
        for raw_identity, raw_alerted in sorted(alerted_raw.items()):
            try:
                identity = _normalize_candidate_identities(
                    [raw_identity],
                    account=account,
                    market=market,
                )[0]
            except ValueError as exc:
                raise DailyDecisionBriefStateError(
                    f"daily brief alerted candidate identity is invalid: {path}: {exc}"
                ) from exc
            if not isinstance(raw_alerted, Mapping):
                raise DailyDecisionBriefStateError(f"daily brief alerted candidate is invalid: {path}: {identity}")
            try:
                alerted_revision = _normalize_revision(raw_alerted.get("revision"))
                alerted_digest = _normalize_sha256(raw_alerted.get("brief_digest"), field="brief_digest")
                confirmed_at = _normalize_required_utc_iso(
                    raw_alerted.get("confirmed_at_utc"),
                    field="confirmed_at_utc",
                )
            except ValueError as exc:
                raise DailyDecisionBriefStateError(f"daily brief alerted candidate is invalid: {path}: {exc}") from exc
            delivery_key = str(raw_alerted.get("delivery_key") or "").strip()
            via = str(raw_alerted.get("via") or "").strip().lower()
            if not delivery_key or via not in {"fixed_report", "fixed_recovery_report", "candidate_alert", "legacy_delivery"}:
                raise DailyDecisionBriefStateError(f"daily brief alerted candidate metadata is invalid: {path}: {identity}")
            source_brief, _ = _read_validated_successful_revision_source(
                base=base,
                account=account,
                market=market,
                market_trading_date=market_date,
                revision=alerted_revision,
                source_digest=alerted_digest,
                read_only=True,
                successful_sources=successful_sources,
            )
            if identity not in _candidate_identity_set(source_brief):
                raise DailyDecisionBriefStateError(
                    f"daily brief alerted candidate is absent from its revision: {path}: {identity}"
                )
            alerted[identity] = {
                "revision": alerted_revision,
                "brief_digest": alerted_digest,
                "delivery_key": delivery_key,
                "confirmed_at_utc": confirmed_at,
                "via": via,
            }

        candidate_raw = raw_day.get("candidate_delivery")
        candidate = None
        if candidate_raw is not None:
            candidate = _normalize_delivery_envelope(
                candidate_raw,
                base=base,
                path=path,
                account=account,
                market=market,
                market_date=market_date,
                expected_target=None,
                expected_candidate=True,
                successful_sources=successful_sources,
            )
        history_raw = raw_day.get("candidate_delivery_history", [])
        if not isinstance(history_raw, list):
            raise DailyDecisionBriefStateError(
                f"daily brief candidate delivery history is invalid: {path}: {market_date}"
            )
        history: list[dict[str, Any]] = []
        history_keys: set[str] = set()
        for raw_envelope in history_raw:
            normalized_envelope = _normalize_delivery_envelope(
                raw_envelope,
                base=base,
                path=path,
                account=account,
                market=market,
                market_date=market_date,
                expected_target=None,
                expected_candidate=True,
                successful_sources=successful_sources,
            )
            if normalized_envelope["status"] != "confirmed":
                raise DailyDecisionBriefStateError(
                    f"daily brief candidate delivery history must be confirmed: {path}: {market_date}"
                )
            delivery_key = str(normalized_envelope["delivery_key"])
            if delivery_key in history_keys:
                raise DailyDecisionBriefStateError(
                    f"daily brief candidate delivery history contains duplicate keys: {path}: {market_date}"
                )
            history_keys.add(delivery_key)
            history.append(normalized_envelope)
        if candidate is not None and str(candidate["delivery_key"]) in history_keys:
            raise DailyDecisionBriefStateError(
                f"daily brief current candidate delivery duplicates history: {path}: {market_date}"
            )
        recovery_raw = raw_day.get("recovery_reports", {})
        if not isinstance(recovery_raw, Mapping) or (recovery_raw and raw["schema_version"] != DELIVERY_STATE_V3):
            raise DailyDecisionBriefStateError("invalid recovery collection")
        recoveries = {target: _normalize_recovery(item, target=target, fixed=fixed, base=base, path=path, account=account, market=market, market_date=market_date, successful_sources=successful_sources) for target, item in recovery_raw.items()}
        days[market_date] = {
            "fixed_reports": fixed,
            "pending_candidates": pending,
            "alerted_candidates": alerted,
            "candidate_delivery": candidate,
            "candidate_delivery_history": history,
        }
        if raw["schema_version"] == DELIVERY_STATE_V3:
            days[market_date]["recovery_reports"] = recoveries
        if set(pending) & set(alerted):
            raise DailyDecisionBriefStateError(
                f"daily brief candidate cannot be both pending and alerted: {path}: {market_date}"
            )

    return {
        "schema_version": raw["schema_version"],
        "account": account,
        "market": market,
        "days": days,
    }


def _normalize_delivery_envelope(
    raw: Any,
    *,
    base: Path,
    path: Path,
    account: str,
    market: str,
    market_date: str,
    expected_target: str | None,
    expected_candidate: bool,
    validated_source_raw: list[Mapping[str, Any]] | None = None,
    successful_sources: _SuccessfulRevisionSources | None = None,
) -> dict[str, Any]:
    if not isinstance(raw, Mapping):
        raise DailyDecisionBriefStateError(f"daily brief delivery envelope is not an object: {path}")
    envelope = dict(raw)
    status = str(envelope.get("status") or "").strip().lower()
    if status not in {"pending", "ambiguous", "confirmed", "expired_unconfirmed"}:
        raise DailyDecisionBriefStateError(f"daily brief delivery status is invalid: {path}")
    delivery_kind = str(envelope.get("delivery_kind") or "").strip().lower()
    valid_kinds = {"candidate_alert"} if expected_candidate else {"fixed_report", "fixed_failure", "fixed_recovery_report"}
    if delivery_kind not in valid_kinds:
        raise DailyDecisionBriefStateError(f"daily brief delivery kind is invalid: {path}")
    source_kind = str(envelope.get("source_kind") or "").strip().lower()
    if source_kind not in {"successful_brief", "scan_failure"}:
        raise DailyDecisionBriefStateError(f"daily brief delivery source kind is invalid: {path}")
    if (delivery_kind == "fixed_failure") != (source_kind == "scan_failure"):
        raise DailyDecisionBriefStateError(f"daily brief delivery source/kind mismatch: {path}")
    try:
        source_digest = _normalize_sha256(envelope.get("source_digest"), field="source_digest")
        candidate_identities = _normalize_candidate_identities(
            envelope.get("candidate_identities") or [],
            account=account,
            market=market,
        )
        display_evidence = (
            _normalize_display_evidence(envelope["display_evidence"], identities=candidate_identities)
            if "display_evidence" in envelope else None
        )
        first_prepared = _normalize_required_utc_iso(
            envelope.get("first_prepared_at_utc"),
            field="first_prepared_at_utc",
        )
        last_attempt = _normalize_optional_utc_iso(
            envelope.get("last_attempt_at_utc"),
            field="last_attempt_at_utc",
        )
        confirmed_at = _normalize_optional_utc_iso(
            envelope.get("confirmed_at_utc"),
            field="confirmed_at_utc",
        )
        confirmed_route_raw = envelope.get("confirmed_attribution_route_key")
        confirmed_route_key = (_normalize_sha256(confirmed_route_raw, field="confirmed_attribution_route_key")
                               if confirmed_route_raw is not None else None)
    except ValueError as exc:
        raise DailyDecisionBriefStateError(f"daily brief delivery envelope is invalid: {path}: {exc}") from exc
    rendered_message = str(envelope.get("rendered_message") or "")
    message_sha256 = str(envelope.get("message_sha256") or "").strip()
    if not rendered_message.strip() or not _SHA256_RE.fullmatch(message_sha256):
        raise DailyDecisionBriefStateError(f"daily brief delivery message is invalid: {path}")
    if hashlib.sha256(rendered_message.encode("utf-8")).hexdigest() != message_sha256:
        raise DailyDecisionBriefStateError(f"daily brief delivery message digest mismatch: {path}")
    rendered_transport_raw = envelope.get("rendered_transport")
    rendered_transport_sha256 = str(envelope.get("rendered_transport_sha256") or "").strip() or None
    if rendered_transport_raw is None:
        if rendered_transport_sha256 is not None:
            raise DailyDecisionBriefStateError(f"daily brief delivery transport digest has no payload: {path}")
        rendered_transport = None
    else:
        try:
            rendered_transport = normalize_feishu_notification_envelope(
                rendered_transport_raw,
                expected_text=rendered_message,
            )
        except ValueError as exc:
            raise DailyDecisionBriefStateError(
                f"daily brief delivery transport is invalid: {path}: {exc}"
            ) from exc
        actual_transport_sha256 = normalized_feishu_notification_envelope_sha256(rendered_transport)
        if rendered_transport_sha256 != actual_transport_sha256:
            raise DailyDecisionBriefStateError(f"daily brief delivery transport digest mismatch: {path}")
    if delivery_kind == "fixed_failure" and rendered_transport is not None:
        raise DailyDecisionBriefStateError(f"fixed failure delivery must not contain card transport: {path}")
    if status == "confirmed" and confirmed_at is None:
        raise DailyDecisionBriefStateError(f"confirmed daily brief delivery has no confirmation time: {path}")
    if status != "confirmed" and confirmed_at is not None:
        raise DailyDecisionBriefStateError(f"unconfirmed daily brief delivery has a confirmation time: {path}")
    render_context = envelope.get("render_context")
    if not isinstance(render_context, Mapping):
        raise DailyDecisionBriefStateError(f"daily brief delivery render context is invalid: {path}")
    source_reference = str(envelope.get("source_reference") or "").strip() or None

    source_run_id: str | None = None
    revision: int | None
    if source_kind == "successful_brief":
        try:
            revision = _normalize_revision(envelope.get("revision"))
        except ValueError as exc:
            raise DailyDecisionBriefStateError(f"daily brief delivery revision is invalid: {path}: {exc}") from exc
        if source_reference is not None:
            raise DailyDecisionBriefStateError(f"successful daily brief delivery has a failure source: {path}")
        source_brief, source_raw = _read_validated_successful_revision_source(
            base=base,
            account=account,
            market=market,
            market_trading_date=market_date,
            revision=revision,
            source_digest=source_digest,
            read_only=True,
            successful_sources=successful_sources,
        )
        source_run_id = str(source_brief.get("run_id") or "").strip() or None
        if validated_source_raw is not None:
            validated_source_raw.append(source_raw)
        if not set(candidate_identities).issubset(_candidate_identity_set(source_brief)):
            raise DailyDecisionBriefStateError(
                f"daily brief delivery candidates are absent from the source revision: {path}"
            )
        try:
            _validate_optional_combo_render_context(
                render_context,
                brief=source_brief,
                candidate_identities=candidate_identities,
            )
        except ValueError as exc:
            raise DailyDecisionBriefStateError(
                f"daily brief delivery Combo evidence is invalid: {path}: {exc}"
            ) from exc
    else:
        if envelope.get("revision") is not None or not source_reference:
            raise DailyDecisionBriefStateError(f"scan failure delivery source is invalid: {path}")
        revision = None

    target = envelope.get("scheduled_target_market")
    delivery_key = str(envelope.get("delivery_key") or "").strip()
    if expected_candidate:
        if target not in (None, "") or not candidate_identities:
            raise DailyDecisionBriefStateError(f"candidate delivery target or identities are invalid: {path}")
        target_norm = None
        expected_key = _candidate_delivery_key(
            market=market,
            market_date=market_date,
            account=account,
            candidate_identities=candidate_identities,
        )
    else:
        try:
            target_norm = _normalize_scheduled_target(target, market_date=market_date)
        except ValueError as exc:
            raise DailyDecisionBriefStateError(f"fixed delivery target is invalid: {path}: {exc}") from exc
        if target_norm != expected_target:
            raise DailyDecisionBriefStateError(f"fixed delivery target does not match its state key: {path}")
        expected_key = (_recovery_delivery_key if delivery_kind == "fixed_recovery_report" else _fixed_delivery_key)(
            market=market,
            market_date=market_date,
            account=account,
            scheduled_target_market=target_norm,
        )
    if delivery_key != expected_key:
        raise DailyDecisionBriefStateError(f"daily brief delivery key mismatch: {path}")
    return {
        **({k: envelope.get(k) for k in ("cutoff_utc", "original_failure_key", "original_failure_digest", "diff", "render_limits", "bound_at_utc", "attempt_prior_status")} if delivery_kind == "fixed_recovery_report" else {}),
        "status": status,
        "delivery_kind": delivery_kind,
        "source_kind": source_kind,
        "revision": revision,
        "source_run_id": source_run_id,
        "source_digest": source_digest,
        "source_reference": source_reference,
        "delivery_key": delivery_key,
        "rendered_message": rendered_message,
        "message_sha256": message_sha256,
        "rendered_transport": rendered_transport,
        "rendered_transport_sha256": rendered_transport_sha256,
        "candidate_identities": candidate_identities,
        **({"display_evidence": display_evidence} if display_evidence is not None else {}),
        "scheduled_target_market": target_norm,
        "render_context": dict(render_context),
        "first_prepared_at_utc": first_prepared,
        "last_attempt_at_utc": last_attempt,
        "confirmed_at_utc": confirmed_at,
        "confirmed_attribution_route_key": confirmed_route_key,
    }


def _validate_optional_combo_render_context(
    context: Mapping[str, Any],
    *,
    brief: Mapping[str, Any],
    candidate_identities: list[str] | tuple[str, ...],
) -> None:
    occurrence_raw = context.get("candidate_occurrence_ids")
    exposure_raw = context.get("candidate_exposure_ids")
    rendered_identity_raw = context.get("rendered_combo_candidate_identities")
    if occurrence_raw is None and exposure_raw is None:
        return
    if (
        not isinstance(occurrence_raw, list)
        or not isinstance(exposure_raw, list)
        or not isinstance(rendered_identity_raw, list)
    ):
        raise ValueError("Combo evidence IDs must be lists")
    rendered_identities = sorted(
        {
            str(item).strip()
            for item in rendered_identity_raw
            if str(item).strip()
        }
    )
    if not set(rendered_identities).issubset(set(candidate_identities)):
        raise ValueError("rendered Combo identities must be delivered candidate identities")
    expected = combo_exposure_render_context(
        derive_combo_candidate_exposures(
            brief,
            candidate_identities=rendered_identities,
        )
    )
    observed = {
        "candidate_occurrence_ids": sorted(
            {str(item).strip() for item in occurrence_raw if str(item).strip()}
        ),
        "candidate_exposure_ids": sorted(
            {str(item).strip() for item in exposure_raw if str(item).strip()}
        ),
    }
    if observed != expected:
        raise ValueError("Combo evidence IDs do not match the frozen Brief revision")


@contextmanager
def _locked_delivery_envelope(
    *,
    base: Path,
    account: str,
    market: str,
    market_trading_date: str,
    delivery_key: str,
    source_digest: str,
    message_sha256: str,
    transport_idempotency_key: str,
) -> Iterator[tuple[dict[str, Any], dict[str, Any], dict[str, Any], Path]]:
    base_path = Path(base).resolve()
    account_norm = _normalize_account(account)
    market_norm = _normalize_market(market)
    date_norm = _normalize_market_date(market_trading_date)
    key_norm = str(delivery_key or "").strip()
    digest_norm = _normalize_sha256(source_digest, field="source_digest")
    message_digest_norm = _normalize_sha256(message_sha256, field="message_sha256")
    from src.application.notification_delivery_adapter import build_notification_transport_key

    if str(transport_idempotency_key or "").strip() != build_notification_transport_key(key_norm):
        raise DailyDecisionBriefStateError("daily brief provider idempotency key mismatch")
    delivery_path = _delivery_path(base_path, account_norm, market_norm)
    lock_path = paths.account_state_dir(base_path, account_norm) / f"daily_decision_brief.{market_norm}.lock"
    with _exclusive_lock(lock_path):
        base_key = str(base_path)
        path_key = str(delivery_path.resolve())
        raw, file_sha256 = _read_delivery_state_raw(
            delivery_path,
            file_identity=(base_key, path_key, account_norm, market_norm),
        )
        if raw is _MISSING:
            raise DailyDecisionBriefStateError(f"daily brief delivery state is missing: {delivery_path}")
        state = _observe_delivery_state(
            raw,
            base=base_path,
            path=delivery_path,
            account=account_norm,
            market=market_norm,
            file_sha256=file_sha256,
            _copy_mode="writable_day",
            _target_date=date_norm,
            _base_key=base_key,
            _path_key=path_key,
        )
        day = state["days"].get(date_norm)
        if not day:
            raise DailyDecisionBriefStateError("daily brief delivery day is missing")
        envelope = next(
            (item for item in day["fixed_reports"].values() if item["delivery_key"] == key_norm),
            None,
        )
        if envelope is None:
            envelope = next((item for item in day.get("recovery_reports", {}).values() if item.get("delivery_key") == key_norm and item.get("rendered_message")), None)
        candidate = day.get("candidate_delivery")
        if envelope is None and isinstance(candidate, Mapping) and candidate.get("delivery_key") == key_norm:
            envelope = candidate
        if envelope is None:
            envelope = next(
                (
                    item
                    for item in day.get("candidate_delivery_history") or []
                    if item.get("delivery_key") == key_norm
                ),
                None,
            )
        if envelope is None:
            raise DailyDecisionBriefStateError("daily brief delivery key does not reference a prepared envelope")
        if envelope["source_digest"] != digest_norm:
            raise DailyDecisionBriefStateError("daily brief delivery source digest mismatch")
        if envelope["message_sha256"] != message_digest_norm:
            raise DailyDecisionBriefStateError("daily brief delivery message digest mismatch")
        yield state, day, envelope, delivery_path


def _validate_successful_revision_source(
    *,
    base: Path,
    account: str,
    market: str,
    market_trading_date: str,
    revision: int,
    source_digest: str,
    successful_sources: _SuccessfulRevisionSources | None = None,
) -> dict[str, Any]:
    brief, _ = _read_validated_successful_revision_source(
        base=base,
        account=account,
        market=market,
        market_trading_date=market_trading_date,
        revision=revision,
        source_digest=source_digest,
        successful_sources=successful_sources,
    )
    return brief


def _read_validated_successful_revision_source(
    *,
    base: Path,
    account: str,
    market: str,
    market_trading_date: str,
    revision: int,
    source_digest: str,
    read_only: bool = False,
    successful_sources: _SuccessfulRevisionSources | None = None,
) -> tuple[dict[str, Any], Mapping[str, Any]]:
    # Keep history batches at their enclosing owner; do not emit per-source events.
    observation = _BRIEF_HISTORY_OBSERVATION.get()
    obs_matches = observation is not None and observation.matches(base=base, account=account, market=market)
    timing = (
        daily_brief_phase("source_read", operation="validated_successful_revision", measure_cpu=True)
        if not obs_matches
        else nullcontext()
    )
    with timing:
        base_key = observation._base_key if obs_matches else str(base.resolve())
        key = (base_key, account, market, market_trading_date, revision, source_digest)
        if successful_sources is not None and key in successful_sources:
            brief, raw = successful_sources[key]
            return (brief if read_only else deepcopy(brief)), raw
        revision_path = _revision_path(base, account, market, market_trading_date, revision)
        raw = _history_raw(base=base, account=account, market=market, market_date=market_trading_date, revision=revision)
        if raw is _MISSING:
            raise DailyDecisionBriefStateError(f"daily brief delivery references a missing revision: {revision_path}")
        if not isinstance(raw, Mapping):
            raise DailyDecisionBriefStateError(f"daily brief state is not an object: {revision_path}")
        observed_entry = observation._payload_hashes.get(id(raw)) if obs_matches else None
        has_observed_proof = observed_entry is not None and observed_entry[0] is raw
        observation_digest = observed_entry[1] if has_observed_proof else _observed_source_content_hash(raw)
        is_private_canonical = read_only and has_observed_proof
        cache_key = (*key, observation_digest)
        cached = _get_validated_brief(cache_key)
        if cached is not None:
            # Envelope validation only inspects this brief. Other callers receive
            # an independent object so their edits cannot change cached evidence.
            brief, compatible_digests = cached
            if not read_only:
                brief = deepcopy(brief)
        else:
            try:
                brief, compatible_digests = normalize_persisted_daily_decision_brief_with_digests(
                    raw, already_json_safe=is_private_canonical,
                )
            except (TypeError, ValueError) as exc:
                raise DailyDecisionBriefStateError(
                    f"daily brief state is incompatible: {revision_path}: {exc}"
                ) from exc
            # Mutable callers need an independent copy.
            entry = (brief if read_only else deepcopy(brief), compatible_digests)
            with _VALIDATED_BRIEF_CACHE_LOCK:
                _VALIDATED_BRIEF_CACHE[cache_key] = entry
                _VALIDATED_BRIEF_CACHE.move_to_end(cache_key)
                if len(_VALIDATED_BRIEF_CACHE) > _VALIDATED_BRIEF_CACHE_LIMIT:
                    _VALIDATED_BRIEF_CACHE.popitem(last=False)
        if brief["account"] != account or brief["market"] != market:
            raise DailyDecisionBriefStateError(f"daily brief state identity mismatch: {revision_path}")
        if brief["market_trading_date"] != market_trading_date or int(brief["revision"]) != revision:
            raise DailyDecisionBriefStateError(f"daily brief delivery revision identity mismatch: {revision_path}")
        if source_digest not in compatible_digests:
            raise DailyDecisionBriefStateError(f"daily brief delivery source digest mismatch: {revision_path}")
        if obs_matches:
            observation._validated_sources[(market_trading_date, revision, observation_digest)] = cache_key
        if successful_sources is not None:
            successful_sources[key] = (brief, raw)
        return brief, raw


def _resolve_prepared_envelope(
    *,
    existing: Any,
    candidate: dict[str, Any],
    allow_pending_upgrade: bool,
    preserve_attempt_metadata: bool,
) -> tuple[dict[str, Any], bool]:
    if existing is None:
        return candidate, True
    if not isinstance(existing, Mapping):
        raise DailyDecisionBriefStateError("existing daily brief delivery envelope is invalid")
    current = dict(existing)
    status = str(current.get("status") or "")
    if _delivery_envelope_content(current) == _delivery_envelope_content(candidate):
        return current, False
    if status == "ambiguous":
        raise DailyDecisionBriefStateError("ambiguous daily brief delivery envelope is frozen")
    if status in {"confirmed", "expired_unconfirmed"}:
        return current, False
    if status != "pending" or not allow_pending_upgrade:
        raise DailyDecisionBriefStateError("pending daily brief delivery envelope cannot change content")
    updated = dict(candidate)
    if preserve_attempt_metadata:
        updated["first_prepared_at_utc"] = current.get("first_prepared_at_utc")
        updated["last_attempt_at_utc"] = current.get("last_attempt_at_utc")
    return updated, True


def _delivery_envelope_content(envelope: Mapping[str, Any]) -> dict[str, Any]:
    return {
        key: envelope.get(key)
        for key in (
            "delivery_kind",
            "source_kind",
            "revision",
            "source_digest",
            "source_reference",
            "delivery_key",
            "rendered_message",
            "message_sha256",
            "rendered_transport",
            "rendered_transport_sha256",
            "candidate_identities",
            "display_evidence",
            "scheduled_target_market",
            "render_context",
        )
    }


def _fixed_delivery_key(
    *,
    market: str,
    market_date: str,
    account: str,
    scheduled_target_market: str,
) -> str:
    return f"option-report:{market}:{market_date}:{account}:{scheduled_target_market}"


def _recovery_delivery_key(*, market: str, market_date: str, account: str, scheduled_target_market: str) -> str:
    return f"option-report-recovery:{market}:{market_date}:{account}:{scheduled_target_market}"


def _normalize_recovery(
    raw: Any,
    *,
    target: str,
    fixed: Mapping[str, Any],
    base: Path,
    path: Path,
    account: str,
    market: str,
    market_date: str,
    successful_sources: _SuccessfulRevisionSources,
) -> dict[str, Any]:
    if not isinstance(raw, Mapping):
        raise DailyDecisionBriefStateError("invalid recovery binding")
    try:
        normalized_target = _normalize_scheduled_target(target, market_date=market_date)
        if target != normalized_target or raw.get("scheduled_target_market") != target:
            raise ValueError("target mismatch")
        cutoff = _normalize_required_utc_iso(raw.get("cutoff_utc"), field="cutoff_utc")
        bound = _normalize_required_utc_iso(raw.get("bound_at_utc"), field="bound_at_utc")
        if raw.get("cutoff_utc") != cutoff or raw.get("bound_at_utc") != bound:
            raise ValueError("noncanonical recovery time")
        revision = _normalize_revision(raw.get("revision"))
        digest = _normalize_sha256(raw.get("source_digest"), field="source_digest")
        ids = _normalize_candidate_identities(raw.get("candidate_identities"), account=account, market=market)
        if not all(isinstance(raw.get(k), Mapping) for k in ("render_context", "diff", "render_limits")):
            raise ValueError("rebuild inputs invalid")
        if raw.get("attempt_prior_status") not in (None, "pending", "ambiguous"):
            raise ValueError("attempt prior status invalid")
        if not (datetime.fromisoformat(target).astimezone(timezone.utc).isoformat() < bound < cutoff):
            raise ValueError("binding time invalid")
    except (ValueError, TypeError) as exc:
        raise DailyDecisionBriefStateError(f"invalid recovery binding: {exc}") from exc
    original = fixed.get(target)
    if (
        not original
        or original.get("delivery_kind") != "fixed_failure"
        or original.get("status") != "confirmed"
        or raw.get("original_failure_key") != original.get("delivery_key")
        or raw.get("original_failure_digest") != original.get("source_digest")
    ):
        raise DailyDecisionBriefStateError("recovery original failure mismatch")
    source = _validate_successful_revision_source(
        base=base,
        account=account,
        market=market,
        market_trading_date=market_date,
        revision=revision,
        source_digest=digest,
        successful_sources=successful_sources,
    )
    if (
        source.get("status") not in {"ready", "degraded"}
        or source.get("actionability") == "blocked"
        or not set(ids).issubset(_candidate_identity_set(source))
    ):
        raise DailyDecisionBriefStateError("recovery source is not eligible")
    try:
        _validate_optional_combo_render_context(raw["render_context"], brief=source, candidate_identities=ids)
    except ValueError as exc:
        raise DailyDecisionBriefStateError(f"recovery render context invalid: {exc}") from exc
    try:
        generated = _normalize_required_utc_iso(source.get("generated_at_utc"), field="generated_at_utc")
    except ValueError as exc:
        raise DailyDecisionBriefStateError(f"recovery source time invalid: {exc}") from exc
    if (
        generated
        <= max(datetime.fromisoformat(target).astimezone(timezone.utc).isoformat(), original["first_prepared_at_utc"])
        or generated > bound
    ):
        raise DailyDecisionBriefStateError("recovery source is stale")
    if (
        raw.get("delivery_kind") != "fixed_recovery_report"
        or raw.get("source_kind") != "successful_brief"
        or raw.get("delivery_key")
        != _recovery_delivery_key(
            market=market, market_date=market_date, account=account, scheduled_target_market=target
        )
    ):
        raise DailyDecisionBriefStateError("recovery identity mismatch")
    if raw.get("source_reference") is not None or raw.get("source_run_id") != source.get("run_id"):
        raise DailyDecisionBriefStateError("recovery source identity mismatch")
    if raw.get("rendered_message"):
        return _normalize_delivery_envelope(
            raw,
            base=base,
            path=path,
            account=account,
            market=market,
            market_date=market_date,
            expected_target=target,
            expected_candidate=False,
            successful_sources=successful_sources,
        )
    if raw.get("status") not in {"pending", "expired_unconfirmed"} or any(
        raw.get(k) is not None
        for k in (
            "rendered_message",
            "message_sha256",
            "rendered_transport",
            "rendered_transport_sha256",
            "first_prepared_at_utc",
            "last_attempt_at_utc",
            "confirmed_at_utc",
            "confirmed_attribution_route_key",
            "attempt_prior_status",
        )
    ):
        raise DailyDecisionBriefStateError("unrendered recovery is invalid")
    return dict(raw)


def bind_daily_decision_brief_recovery_report(
    *,
    base: Path,
    account: str,
    market: str,
    market_trading_date: str,
    scheduled_target_market: str,
    cutoff_utc: datetime | str,
    revision: int,
    brief_digest: str,
    candidate_identities: list[str] | tuple[str, ...] = (),
    render_context: Mapping[str, Any] | None = None,
    diff: Mapping[str, Any] | None = None,
    render_limits: Mapping[str, Any] | None = None,
    now_utc: datetime | str | None = None,
) -> dict[str, Any]:
    base = Path(base).resolve()
    account, market, date = (
        _normalize_account(account),
        _normalize_market(market),
        _normalize_market_date(market_trading_date),
    )
    target = _normalize_scheduled_target(scheduled_target_market, market_date=date)
    now, cutoff = _coerce_utc_iso(now_utc), _normalize_required_utc_iso(cutoff_utc, field="cutoff_utc")
    if not datetime.fromisoformat(target).astimezone(timezone.utc).isoformat() < now < cutoff:
        return {"available": False, "reason": "outside_window", "recovery": None}
    path = _delivery_path(base, account, market)
    lock = paths.account_state_dir(base, account) / f"daily_decision_brief.{market}.lock"
    with _exclusive_lock(lock):
        state = _load_or_create_delivery_state(base=base, path=path, account=account, market=market)
        day = state["days"].get(date)
        original = day and day["fixed_reports"].get(target)
        if not original or original["delivery_kind"] != "fixed_failure" or original["status"] != "confirmed":
            return {"available": False, "reason": "original_failure_not_confirmed", "recovery": None}
        existing = day.get("recovery_reports", {}).get(target)
        if existing:
            return {"available": False, "reason": "already_bound", "recovery": dict(existing)}
        source = _validate_successful_revision_source(
            base=base,
            account=account,
            market=market,
            market_trading_date=date,
            revision=_normalize_revision(revision),
            source_digest=_normalize_sha256(brief_digest, field="brief_digest"),
        )
        ids = _normalize_candidate_identities(candidate_identities, account=account, market=market)
        record = {
            "status": "pending",
            "delivery_kind": "fixed_recovery_report",
            "source_kind": "successful_brief",
            "revision": _normalize_revision(revision),
            "source_run_id": source.get("run_id"),
            "source_digest": brief_digest,
            "source_reference": None,
            "delivery_key": _recovery_delivery_key(
                market=market, market_date=date, account=account, scheduled_target_market=target
            ),
            "scheduled_target_market": target,
            "original_failure_key": original["delivery_key"],
            "original_failure_digest": original["source_digest"],
            "cutoff_utc": cutoff,
            "bound_at_utc": now,
            "candidate_identities": ids,
            "render_context": dict(render_context or {}),
            "diff": dict(diff or {}),
            "render_limits": dict(render_limits or {}),
            "attempt_prior_status": None,
        }
        _normalize_recovery(
            record,
            target=target,
            fixed=day["fixed_reports"],
            base=base,
            path=path,
            account=account,
            market=market,
            market_date=date,
            successful_sources={},
        )
        state["schema_version"] = DELIVERY_STATE_V3
        day.setdefault("recovery_reports", {})[target] = record
        _persist_json(path, state)
        return {"available": True, "reason": "bound", "recovery": dict(record)}


def read_daily_decision_brief_recovery_report(
    *,
    base: Path,
    account: str,
    market: str,
    market_trading_date: str,
    now_utc: datetime | str | None = None,
    read_scope: DailyBriefReadScope | None = None,
) -> dict[str, Any]:
    date = _normalize_market_date(market_trading_date)
    state = _read_daily_decision_brief_delivery_state_internal(
        base=base, account=account, market=market, read_scope=read_scope, copy_mode="readonly",
    )
    result = {"available": False, "recovery": None, "brief": None, "brief_digest": None, "candidate_identities": []}
    if not state.get("available"):
        return {**result, "reason": state.get("reason")}
    day = state["state"]["days"].get(date, {})
    for _, item in sorted(day.get("recovery_reports", {}).items()):
        if (
            item["status"] == "pending"
            and not item.get("rendered_message")
            and _coerce_utc_iso(now_utc) < item["cutoff_utc"]
        ):
            brief = _validate_successful_revision_source(
                base=Path(base).resolve(),
                account=_normalize_account(account),
                market=_normalize_market(market),
                market_trading_date=date,
                revision=item["revision"],
                source_digest=item["source_digest"],
            )
            copied = deepcopy(item)
            return {
                "available": True,
                "reason": "ok",
                "recovery": copied,
                "brief": brief,
                "brief_digest": item["source_digest"],
                "candidate_identities": list(copied["candidate_identities"]),
            }
    return {**result, "reason": "none"}


def expire_daily_decision_brief_recovery_reports(
    *, base: Path, account: str, market: str, market_trading_date: str, now_utc: datetime | str | None = None
) -> dict[str, Any]:
    base = Path(base).resolve()
    account, market, date = (
        _normalize_account(account),
        _normalize_market(market),
        _normalize_market_date(market_trading_date),
    )
    path = _delivery_path(base, account, market)
    lock = paths.account_state_dir(base, account) / f"daily_decision_brief.{market}.lock"
    with _exclusive_lock(lock):
        if not path.exists():
            _invalidate_file_state((str(base), str(path.resolve()), account, market))
            return {"updated": False, "reason": "not_found"}
        state = _load_or_create_delivery_state(
            base=base, path=path, account=account, market=market, copy_mode="writable_day", target_date=date,
        )
        changed = False
        for item in state["days"].get(date, {}).get("recovery_reports", {}).values():
            if item["status"] == "pending" and _coerce_utc_iso(now_utc) >= item["cutoff_utc"]:
                item["status"] = "expired_unconfirmed"
                changed = True
        if changed:
            _persist_json(path, state)
        return {"updated": changed, "reason": "expired" if changed else "none"}


def begin_daily_decision_brief_recovery_attempt(
    *,
    base: Path,
    account: str,
    market: str,
    market_trading_date: str,
    delivery_key: str,
    source_digest: str,
    message_sha256: str,
    transport_idempotency_key: str,
    attempted_at_utc: datetime | str | None = None,
) -> dict[str, Any]:
    now = _coerce_utc_iso(attempted_at_utc)
    with _locked_delivery_envelope(
        base=base,
        account=account,
        market=market,
        market_trading_date=market_trading_date,
        delivery_key=delivery_key,
        source_digest=source_digest,
        message_sha256=message_sha256,
        transport_idempotency_key=transport_idempotency_key,
    ) as (state, _day, envelope, path):
        if envelope["delivery_kind"] != "fixed_recovery_report":
            raise DailyDecisionBriefStateError("not a recovery delivery")
        status = envelope["status"]
        if status in {"confirmed", "expired_unconfirmed"}:
            return {"started": False, "reason": "already_final", "envelope": deepcopy(envelope)}
        if status == "pending" and now >= envelope["cutoff_utc"]:
            envelope["status"] = "expired_unconfirmed"
            _persist_json(path, state)
            return {"started": False, "reason": "expired", "envelope": deepcopy(envelope)}
        envelope["attempt_prior_status"] = status
        envelope["status"] = "ambiguous"
        envelope["last_attempt_at_utc"] = now
        _persist_json(path, state)
        return {"started": True, "reason": "started", "envelope": deepcopy(envelope)}


def _candidate_delivery_key(
    *,
    market: str,
    market_date: str,
    account: str,
    candidate_identities: list[str],
) -> str:
    raw = json.dumps(sorted(candidate_identities), ensure_ascii=False, separators=(",", ":"))
    digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()
    return f"option-candidates:{market}:{market_date}:{account}:{digest}"


def _normalize_candidate_identities(
    values: Any,
    *,
    account: str,
    market: str,
) -> list[str]:
    if isinstance(values, (str, bytes)) or not isinstance(values, (list, tuple, set, frozenset)):
        raise ValueError("candidate_identities must be a collection")
    return sorted({_validated_candidate_identity(str(raw or "").strip(), account, market) for raw in values})


@lru_cache(maxsize=1024)
def _validated_candidate_identity(identity: str, account: str, market: str) -> str:
    if identity.startswith(f"position-roll:v1:{account}:{market}:"):
        suffix = identity.removeprefix(f"position-roll:v1:{account}:{market}:")
        direction, _, digest = suffix.partition(":")
        if direction not in {"roll_up", "roll_down"} or not _SHA256_RE.fullmatch(digest):
            raise ValueError(f"candidate identity is incompatible: {identity!r}")
        return identity
    if identity.startswith(f"position-risk-alert:v1:{account}:{market}:"):
        suffix = identity.removeprefix(f"position-risk-alert:v1:{account}:{market}:")
        parts = suffix.split(":")
        if len(parts) != 3 or parts[0] not in {"warn", "red"} or not parts[1] or not _SHA256_RE.fullmatch(parts[2]):
            raise ValueError(f"candidate identity is incompatible: {identity!r}")
        return identity
    match = _CANDIDATE_IDENTITY_RE.fullmatch(identity)
    if not match or match.group("account") != account or match.group("market") != market:
        raise ValueError(f"candidate identity is incompatible: {identity!r}")
    try:
        rebuilt = build_daily_brief_candidate_identity(
            account=match.group("account"),
            market=match.group("market"),
            symbol=match.group("symbol"),
            strategy_family=match.group("family"),
            wheel_branch_id=match.group("branch_id"),
        )
    except ValueError as exc:
        raise ValueError(f"candidate identity is incompatible: {identity!r}") from exc
    if rebuilt != identity:
        raise ValueError(f"candidate identity is not canonical: {identity!r}")
    return identity


def _normalize_display_evidence(
    values: Any, *, identities: list[str],
) -> list[dict[str, str]]:
    if not isinstance(values, list):
        raise ValueError("display_evidence must be a list")
    expected = set(identities)
    states: dict[str, str] = {}
    for row in values:
        if not isinstance(row, Mapping) or set(row) != {"identity", "state"}:
            raise ValueError("display_evidence rows must contain identity and state")
        identity, state = row["identity"], row["state"]
        if not isinstance(identity, str) or identity not in expected or identity in states:
            raise ValueError("display_evidence identity is missing, repeated, or incompatible")
        if not isinstance(state, str) or state not in {"expanded", "summary_notified", "not_shown"}:
            raise ValueError("display_evidence state is invalid")
        states[identity] = state
    if states.keys() != expected:
        raise ValueError("display_evidence must cover every candidate identity exactly once")
    return [{"identity": identity, "state": states[identity]} for identity in identities]


def _validate_failure_source_reference(
    *,
    base: Path,
    source_reference: str,
    source_digest: str,
) -> str:
    candidate = Path(source_reference)
    path = candidate.resolve() if candidate.is_absolute() else (base / candidate).resolve()
    try:
        relative = path.relative_to(base.resolve())
    except ValueError as exc:
        raise ValueError("source_reference must stay under the runtime root") from exc
    if not path.is_file():
        raise DailyDecisionBriefStateError(f"scan failure source artifact is missing: {path}")
    actual = hashlib.sha256(path.read_bytes()).hexdigest()
    if actual != source_digest:
        raise DailyDecisionBriefStateError(f"scan failure source digest mismatch: {path}")
    return relative.as_posix()


def _normalize_scheduled_target(value: Any, *, market_date: str) -> str:
    text = str(value or "").strip()
    if not text:
        raise ValueError("scheduled_target_market is required")
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError as exc:
        raise ValueError("scheduled_target_market must be an ISO datetime") from exc
    if parsed.tzinfo is None or parsed.date().isoformat() != market_date:
        raise ValueError("scheduled_target_market must be timezone-aware and match market_trading_date")
    return parsed.isoformat()


def _normalize_sha256(value: Any, *, field: str) -> str:
    text = str(value or "").strip().lower()
    if not _SHA256_RE.fullmatch(text):
        raise ValueError(f"{field} must be a SHA-256 hex digest")
    return text


def _normalize_run_id(value: Any) -> str:
    run_id = str(value or "").strip()
    if not run_id or "/" in run_id or "\\" in run_id or run_id in {".", ".."}:
        raise ValueError("run_id must be a non-empty path-safe identifier")
    return run_id


def _normalize_required_utc_iso(value: Any, *, field: str) -> str:
    if value in (None, ""):
        raise ValueError(f"{field} is required")
    return _normalize_optional_utc_iso(value, field=field) or ""


def _normalize_optional_utc_iso(value: Any, *, field: str) -> str | None:
    if value in (None, ""):
        return None
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError as exc:
        raise ValueError(f"{field} must be an ISO datetime") from exc
    if parsed.tzinfo is None:
        raise ValueError(f"{field} must be timezone-aware")
    return parsed.astimezone(timezone.utc).isoformat()


@daily_brief_phase("history_validate", operation="validate_current_revision")
def _validate_current_revision(*, base: Path, current: Mapping[str, Any], current_path: Path) -> None:
    raw = _history_raw(base=base, account=str(current["account"]), market=str(current["market"]),
                       market_date=str(current["market_trading_date"]), revision=int(current["revision"]))
    if raw is _MISSING or daily_brief_digest(raw) != daily_brief_digest(current):
        raise DailyDecisionBriefStateError("daily brief current state digest mismatch")


def _load_current_index(path: Path) -> dict[str, Any]:
    raw = _read_json_strict(path)
    if raw is _MISSING:
        return {"schema_version": CURRENT_INDEX_SCHEMA_VERSION, "updated_at_utc": "", "items": {}}
    if not isinstance(raw, Mapping) or raw.get("schema_version") != CURRENT_INDEX_SCHEMA_VERSION:
        raise DailyDecisionBriefStateError(f"unsupported daily brief current index: {path}")
    items = raw.get("items")
    if not isinstance(items, Mapping):
        raise DailyDecisionBriefStateError(f"daily brief current index items are invalid: {path}")
    out = dict(raw)
    out["items"] = dict(items)
    return out


def _candidate_identity_set(brief: Mapping[str, Any] | None) -> set[str]:
    if not isinstance(brief, Mapping) or brief.get("actionability") != "live_actionable":
        return set()
    identities = {
        str(item.get("identity") or "").strip()
        for item in brief.get("candidate_index") or []
        if isinstance(item, Mapping) and str(item.get("identity") or "").strip()
    }
    rolls = daily_brief_roll_notification_identities(brief)
    risk_alerts = daily_brief_position_risk_alert_identities(brief)
    if identities:
        return identities | rolls | risk_alerts
    identities.update(rolls)
    identities.update(risk_alerts)
    for action in brief.get("actions") or []:
        if not isinstance(action, Mapping):
            continue
        if action.get("state") != "active" or action.get("priority") not in {"P0", "P1"}:
            continue
        if action.get("action_type") not in {"open_candidate", "open_combo_yield"}:
            continue
        metrics = action.get("metrics")
        capacity = metrics.get("capacity") if isinstance(metrics, Mapping) else None
        try:
            contracts = int(float(capacity.get("contracts_available"))) if isinstance(capacity, Mapping) else 0
        except (TypeError, ValueError, OverflowError):
            contracts = 0
        if contracts < 1:
            continue
        try:
            identities.add(
                build_daily_brief_candidate_identity(
                    account=brief.get("account"),
                    market=brief.get("market"),
                    symbol=action.get("symbol"),
                    strategy_family=action.get("strategy_family"),
                )
            )
        except ValueError:
            continue
    return identities


@daily_brief_phase("state_read", operation="json_read", measure_cpu=True)
def _read_delivery_state_raw(
    path: Path,
    *,
    file_identity: tuple[str, str, str, str] | None = None,
) -> tuple[Any, str | None]:
    try:
        raw_bytes = path.read_bytes()
        file_sha256 = hashlib.sha256(raw_bytes).hexdigest()
        if file_identity is not None:
            validation = _DELIVERY_VALIDATION.get()
            if validation is not None:
                cached_file = validation._file_states.get(file_identity)
                if cached_file is not None and cached_file[0] == file_sha256:
                    return _DeferredDeliveryBytes(raw_bytes=raw_bytes, file_sha256=file_sha256), file_sha256
        return json.loads(raw_bytes.decode("utf-8")), file_sha256
    except FileNotFoundError:
        _invalidate_file_state(file_identity)
        return _MISSING, None
    except (OSError, json.JSONDecodeError) as exc:
        _invalidate_file_state(file_identity)
        raise DailyDecisionBriefStateError(f"failed to read daily brief state: {path}: {exc}") from exc
    except BaseException:
        _invalidate_file_state(file_identity)
        raise


@daily_brief_phase("state_read", operation="json_read", measure_cpu=True)
def _read_json_strict(path: Path) -> Any:
    if not path.exists():
        return _MISSING
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise DailyDecisionBriefStateError(f"failed to read daily brief state: {path}: {exc}") from exc


def _normalize_market(value: Any) -> str:
    market = str(value or "").strip().upper()
    if not market or not _MARKET_RE.fullmatch(market):
        raise ValueError("market must be a non-empty path-safe identifier")
    return market


def _normalize_account(value: Any) -> str:
    account = str(value or "").strip().lower()
    if not account or "/" in account or "\\" in account or account in {".", ".."}:
        raise ValueError("account must be a non-empty path-safe identifier")
    return account


def _normalize_market_date(value: Any) -> str:
    text = str(value or "").strip()
    if not _DATE_RE.fullmatch(text):
        raise ValueError("market_trading_date must use YYYY-MM-DD")
    try:
        datetime.fromisoformat(text)
    except ValueError as exc:
        raise ValueError("market_trading_date must be a valid date") from exc
    return text


def _normalize_revision(value: Any) -> int:
    if isinstance(value, bool):
        raise ValueError("revision must be a non-negative integer")
    try:
        revision = int(value)
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError("revision must be a non-negative integer") from exc
    if revision < 0:
        raise ValueError("revision must be a non-negative integer")
    return revision


def _coerce_utc_iso(value: datetime | str | None) -> str:
    if value is None:
        return _utc_now_iso()
    if isinstance(value, datetime):
        parsed = value
    else:
        try:
            parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        except ValueError as exc:
            raise ValueError("confirmed_at_utc must be an ISO datetime") from exc
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc).isoformat()


def _relative_path(base: Path, path: Path) -> str:
    try:
        return path.resolve().relative_to(base.resolve()).as_posix()
    except ValueError:
        return path.name


__all__ = [
    "CURRENT_INDEX_SCHEMA_VERSION",
    "DELIVERY_RECOVERY_SCHEMA_VERSION",
    "DELIVERY_STATE_SCHEMA_VERSION",
    "DailyDecisionBriefStateError",
    "bind_daily_decision_brief_recovery_report",
    "begin_daily_decision_brief_recovery_attempt",
    "expire_daily_decision_brief_recovery_reports",
    "read_daily_decision_brief_recovery_report",
    "read_daily_decision_brief_recovery_source",
    "classify_retryable_daily_decision_brief_payload",
    "list_daily_decision_brief_revisions",
    "persist_daily_decision_brief_success",
    "prepare_daily_decision_brief_delivery",
    "reconcile_daily_decision_brief_delivery_resolution",
    "read_daily_decision_brief",
    "read_daily_decision_brief_delivery_state",
    "read_confirmed_attribution_render_context",
    "read_confirmed_fanout_attribution_context",
    "read_daily_brief_fanout_children",
    "read_daily_brief_fanout_recovery_source",
    "record_daily_brief_fanout_plan",
    "read_daily_decision_brief_fixed_recovery",
    "read_combo_candidate_exposures",
    "read_combo_candidate_exposures_batch",
    "read_latest_daily_decision_brief",
    "read_run_daily_decision_brief",
    "read_retryable_daily_decision_brief_delivery",
    "list_pending_legacy_daily_brief_deliveries",
    "record_daily_decision_brief_candidates",
    "record_daily_decision_brief_fixed_recovery",
    "validate_daily_decision_brief_delivery_identity",
]


def query_daily_brief_receipts(*, base: Path, account: str, market: str, query: dict[str, Any]) -> list[dict[str, Any]]:
    """Query retained delivery envelopes, including fixed failures, independently of run plans."""
    from src.application.receipt_query import read_receipt_json, receipt_event, receipt_matches
    fanout_rows, fanout_plan = _query_daily_brief_fanout_receipts(base=base, account=account, market=market, query=query)
    if fanout_plan or (query.get("run_id") and fanout_rows):
        return fanout_rows
    path = _delivery_path(Path(base).resolve(), _normalize_account(account), _normalize_market(market))
    result = read_daily_decision_brief_delivery_state(base=base, account=account, market=market, bounded=True)
    if not result.get("available"):
        if result.get("reason") == "not_found" and fanout_rows:
            return fanout_rows
        raise ValueError("daily_brief_" + str(result.get("reason")))
    selected_key = None
    selected_envelope = None
    if query.get("run_id"):
        run_id = _normalize_run_id(query["run_id"])
        plan = read_receipt_json(paths.run_account_state_dir(base, run_id, account) / f"daily_decision_brief_delivery_plan.{market}.json")
        if plan.get("account") != account or plan.get("market") != market or plan.get("run_id") != run_id:
            raise ValueError("daily_brief_run_scope_mismatch")
        selected_envelope = plan.get("envelope")
        if not isinstance(selected_envelope, Mapping):
            raise ValueError("daily_brief_run_plan_invalid")
        selected_key = selected_envelope.get("delivery_key")
        if not selected_key:
            raise ValueError("daily_brief_run_plan_invalid")
    rows = list(fanout_rows)
    for day in result["state"]["days"].values():
        envelopes = list((day.get("fixed_reports") or {}).values()) + list((day.get("recovery_reports") or {}).values()) + list(day.get("candidate_delivery_history") or [])
        if day.get("candidate_delivery"):
            envelopes.append(day["candidate_delivery"])
        for item in envelopes:
            if selected_key and item["delivery_key"] != selected_key:
                continue
            if selected_envelope is not None and _delivery_envelope_content(selected_envelope) != _delivery_envelope_content(item):
                raise ValueError("daily_brief_run_content_mismatch")
            event = receipt_event(source="daily_brief", event_id=item["delivery_key"], account=account, market=market,
                kind="monitor" if item["delivery_kind"] == "candidate_alert" else "scheduled",
                occurred=item.get("first_prepared_at_utc") or item.get("bound_at_utc"), recorded=item.get("last_attempt_at_utc"),
                revision=item.get("revision"), body=item.get("rendered_message"), delivery=item.get("status"),
                business_result={"delivery_kind": item["delivery_kind"], "source_kind": item["source_kind"],
                                 "source_reference": item.get("source_reference")},
                run_id=query.get("run_id") if selected_key else (item.get("render_context") or {}).get("run_id"),
                diagnostic_code="scan_failure" if item["delivery_kind"] == "fixed_failure" else None)
            if item["delivery_kind"] == "fixed_recovery_report" and not item.get("rendered_message"):
                event["receipt_body"] = None
                event["body_provenance"] = "unavailable"
            if receipt_matches(event, query):
                rows.append(event)
    return rows
