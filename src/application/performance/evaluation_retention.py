"""Immutable, per-account valuation witnesses outside the rotating run workspace."""
from hashlib import sha256
import json
import os
import re
import stat

from domain.storage.no_follow import atomic_replace_bytes, open_directory_chain
from src.application.futu_position_book import evidence_digest


_NAME = re.compile(r"(\d{1,16})-([0-9a-f]{64})-(\d{1,16})-([0-9a-f]{64})(?:-c(\d{1,16}))?\.json")
_SCHEMA = "evaluation_position_book.v1"


def _folder(account, physical):
    return ("output_accounts", account, "state", "evaluation_books", physical)


def _cash_time(rows):
    times = {r["resources"]["cash"]["at_ms"] for r in rows or () if "cash" in r.get("resources", {})}
    if not times:
        return None
    stamp, = times
    if type(stamp) is not int or not 1 <= stamp < 10**16:
        raise ValueError("balance_time")
    return stamp


def retain_generation(root, account, physical, identity, at, revision, observations):
    """No external IDs, raw balance responses, order rows or trade history."""
    if not isinstance(account, str) or not account.strip() or not isinstance(physical, str) or not physical.strip():
        raise ValueError("book_scope")
    if not isinstance(identity, str) or not identity.strip():
        raise ValueError("snapshot_identity")
    if type(at) is not int or not 0 < at < 10**16:
        raise ValueError("observed_at_ms")
    if type(revision) is not int or not 1 <= revision < 10**16:
        revision, observations = 0, None
    key = evidence_digest(identity)
    envelope = {"schema_version": _SCHEMA, "account": account, "physical_account_ref": physical,
                "observed_at_ms": at, "revision": revision, "identity_sha256": key, "observations": observations}
    data = json.dumps(envelope, sort_keys=True, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode()
    # One optional index, no second copy of the book or balance.
    cash_at = _cash_time(observations)
    index = f"-c{cash_at}" if cash_at is not None else ""
    name = f"{at}-{key}-{revision}-{sha256(data).hexdigest()}{index}.json"
    if not _NAME.fullmatch(name):
        raise ValueError("book_filename")
    atomic_replace_bytes(base=root, components=_folder(account, physical), name=name, payload=data,
                         file_mode=0o600, final_dir_mode=0o700)


def _read(folder, name, digest):
    fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=folder)
    with os.fdopen(fd, "rb") as source:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise ValueError("book_not_regular")
        raw = source.read(16 * 1024 * 1024 + 1)
    if len(raw) > 16 * 1024 * 1024 or sha256(raw).hexdigest() != digest:
        raise ValueError("book_integrity")
    return json.loads(raw)


def retained_generations(root, account, physical, start, end, rejected, selected):
    try:
        folder = open_directory_chain(base=root, components=_folder(account, physical), create=False)
    except FileNotFoundError:
        return
    try:
        # Discover by either timestamp. Then load every version of that identity,
        # including a correction or tombstone that no longer carries cash.
        candidates = []
        for name in sorted(os.listdir(folder)):
            parts = _NAME.fullmatch(name)
            if not parts:
                continue
            at, key, revision, digest, cash_at = parts.groups()
            at, revision = int(at), int(revision)
            cash_at = int(cash_at) if cash_at else None
            if start <= at <= end or cash_at is not None and start <= cash_at <= end:
                selected.add((account, key))
            candidates.append((name, at, key, revision, digest, cash_at))
        for name, at, key, revision, digest, cash_at in candidates:
            if (account, key) not in selected:
                continue
            try:
                item = _read(folder, name, digest)
                rows = item["observations"]
                if (item["schema_version"] != _SCHEMA or item["account"] != account
                        or item["physical_account_ref"] != physical or item["observed_at_ms"] != at
                        or item["revision"] != revision or item["identity_sha256"] != key
                        or _cash_time(rows) != cash_at):
                    raise ValueError("book_identity")
                if rows is not None and (not isinstance(rows, list) or not rows or any(
                    r["account"] != account or r["physical_account_ref"] != physical
                    or r["observed_at_ms"] != at or r["revision"] != revision
                    or evidence_digest(r["snapshot_id"]) != key for r in rows
                )):
                    raise ValueError("book_scope")
            except (OSError, TypeError, KeyError, ValueError, AttributeError):
                # A damaged correction still supersedes the prior generation.
                rejected["retained_book_unverified"] += 1
                rows = None
            yield key, revision, rows
    finally:
        os.close(folder)
