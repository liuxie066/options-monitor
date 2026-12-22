from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace

import pytest

from src.application.tick_run_workspace import (
    AccountRunConfigError,
    load_account_run_config,
    prepare_tick_run_workspace,
    publish_account_run_config,
)


def _account_config(*, account: str = "lx", marker: str = "a") -> dict:
    return {
        "portfolio": {"account": account},
        "runtime": {"marker": marker},
        "symbols": [],
    }


def _prepare_workspace(base, run_id, *, default_account):
    return prepare_tick_run_workspace(
        base=base,
        run_id=run_id,
        default_account=default_account,
    )


def _publish_config(base, run_id, *, config, account: str = "lx"):
    return publish_account_run_config(
        base=base,
        run_id=run_id,
        account=account,
        config=config,
    )


def _load_config(authority, run_id, *, base, account: str = "lx"):
    return load_account_run_config(
        authority=authority,
        base=base,
        run_id=run_id,
        account=account,
    )


def test_prepare_tick_run_workspace_creates_required_dirs(tmp_path) -> None:
    workspace = _prepare_workspace(tmp_path, "20260513T010203", default_account="lx")

    assert workspace.accounts_root == (tmp_path / "output_accounts").resolve()
    assert (workspace.accounts_root / "lx" / "raw").is_dir()
    assert (workspace.accounts_root / "lx" / "parsed").is_dir()
    assert (workspace.accounts_root / "lx" / "reports").is_dir()
    assert (workspace.accounts_root / "lx" / "state").is_dir()
    assert workspace.run_dir.is_dir()
    assert (workspace.shared_required / "raw").is_dir()
    assert (workspace.shared_required / "parsed").is_dir()
    assert (tmp_path / "output_runs" / "20260513T010203" / "state").is_dir()
    pointer = tmp_path / "output_shared" / "state" / "last_run_dir.txt"
    assert pointer.read_text(encoding="utf-8").strip() == str(workspace.run_dir)


def test_prepare_tick_run_workspace_preserves_historical_runs(tmp_path) -> None:
    import os
    import time

    historical_run = tmp_path / "output_runs" / "20260101T000000"
    historical_run.mkdir(parents=True)
    old_timestamp = time.time() - 8 * 86400
    os.utime(historical_run, (old_timestamp, old_timestamp))

    _prepare_workspace(tmp_path, "20260719T120000", default_account="lx")

    assert historical_run.is_dir()


def test_account_config_publication_is_run_scoped_under_overlap(tmp_path) -> None:
    historical = tmp_path / "output_accounts" / "lx" / "state" / "config.override.json"
    historical.parent.mkdir(parents=True)
    historical.write_text("historical\n", encoding="utf-8")

    def _publish(run_id: str, marker: str):
        return _publish_config(tmp_path, run_id, config=_account_config(marker=marker))

    with ThreadPoolExecutor(max_workers=2) as executor:
        first = executor.submit(_publish, "run-a", "a")
        second = executor.submit(_publish, "run-b", "b")
        authority_a = first.result()
        authority_b = second.result()

    assert authority_a.state_path != authority_b.state_path
    assert authority_a.account_config_sha256 != authority_b.account_config_sha256
    assert "/run-a/accounts/lx/" in authority_a.state_path.as_posix()
    assert "/run-b/accounts/lx/" in authority_b.state_path.as_posix()
    assert _load_config(authority_a, "run-a", base=tmp_path)["runtime"]["marker"] == "a"
    assert _load_config(authority_b, "run-b", base=tmp_path)["runtime"]["marker"] == "b"
    assert not (authority_a.state_path.parent.parent / "config.override.json").exists()
    assert not (authority_b.state_path.parent.parent / "config.override.json").exists()
    assert historical.read_text(encoding="utf-8") == "historical\n"


def test_account_config_publication_ignores_existing_account_level_sibling(
    tmp_path,
) -> None:
    sibling = (
        tmp_path
        / "output_runs"
        / "run-existing"
        / "accounts"
        / "lx"
        / "config.override.json"
    )
    sibling.parent.mkdir(parents=True)
    historical_bytes = b"historical sibling bytes\n"
    sibling.write_bytes(historical_bytes)

    authority = _publish_config(
        tmp_path,
        "run-existing",
        config=_account_config(marker="canonical"),
    )

    assert authority.state_path.read_bytes() == authority.canonical_bytes
    assert _load_config(authority, "run-existing", base=tmp_path)["runtime"] == {
        "marker": "canonical"
    }
    assert sibling.read_bytes() == historical_bytes


def test_same_run_identical_config_is_adopted_concurrently(tmp_path) -> None:
    config = _account_config(marker="same")
    with ThreadPoolExecutor(max_workers=8) as executor:
        authorities = list(
            executor.map(
                lambda _index: _publish_config(tmp_path, "run-same", config=config),
                range(16),
            )
        )

    assert len({item.state_path for item in authorities}) == 1
    assert len({item.account_config_sha256 for item in authorities}) == 1
    authority = authorities[0]
    assert authority.state_path.read_bytes() == authority.canonical_bytes
    assert not (authority.state_path.parent.parent / "config.override.json").exists()
    assert not list(authority.state_path.parent.glob(".*.tmp"))


def test_same_run_different_config_fails_without_overwrite(tmp_path) -> None:
    original = _publish_config(
        tmp_path, "run-conflict", config=_account_config(marker="original")
    )
    state_before = original.state_path.read_bytes()

    with pytest.raises(AccountRunConfigError) as raised:
        _publish_config(
            tmp_path, "run-conflict", config=_account_config(marker="replacement")
        )

    assert raised.value.code == "ACCOUNT_CONFIG_STATE_CONFLICT"
    assert original.state_path.read_bytes() == state_before
    assert not (original.state_path.parent.parent / "config.override.json").exists()


def test_load_rechecks_published_bytes_even_after_success(tmp_path) -> None:
    config = _account_config()
    authority = _publish_config(tmp_path, "run-recheck", config=config)
    assert _load_config(authority, "run-recheck", base=tmp_path) == config
    # Equivalent JSON with different bytes still conflicts with the frozen generation.
    authority.state_path.write_bytes(authority.canonical_bytes + b" ")
    with pytest.raises(AccountRunConfigError) as raised:
        _load_config(authority, "run-recheck", base=tmp_path)
    assert raised.value.code == "ACCOUNT_CONFIG_PARENT_BYTES_MISMATCH"


def test_account_config_authority_rejects_cross_run_consumption(tmp_path) -> None:
    authority = _publish_config(tmp_path, "run-a", config=_account_config())

    with pytest.raises(AccountRunConfigError) as raised:
        _load_config(replace(authority, run_id="run-b"), "run-b", base=tmp_path)

    assert raised.value.code == "ACCOUNT_CONFIG_PATH_MISMATCH"


@pytest.mark.parametrize(
    "account",
    ["../lx", "/tmp/lx", "lx/sy", r"lx\sy", ".", "lx.sy"],
)
def test_account_config_publication_rejects_unsafe_account_before_writes(
    tmp_path,
    account: str,
) -> None:
    with pytest.raises(AccountRunConfigError) as raised:
        _publish_config(
            tmp_path, "run-safe", account=account, config=_account_config(account=account)
        )

    assert raised.value.code == "ACCOUNT_CONFIG_IDENTITY_INVALID"
    assert not (tmp_path / "output_runs").exists()


def test_account_config_semantic_scope_is_validated_before_writes(tmp_path) -> None:
    with pytest.raises(AccountRunConfigError) as raised:
        _publish_config(
            tmp_path, "run-semantic-mismatch", config=_account_config(account="sy")
        )

    assert raised.value.code == "ACCOUNT_CONFIG_ACCOUNT_MISMATCH"
    assert not (tmp_path / "output_runs").exists()


def test_account_config_publication_rejects_symlinked_ancestor(tmp_path) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    (tmp_path / "output_runs").symlink_to(outside, target_is_directory=True)

    with pytest.raises(AccountRunConfigError) as raised:
        _publish_config(tmp_path, "run-symlink", config=_account_config())

    assert raised.value.code == "ACCOUNT_CONFIG_STATE_WRITE_FAILED"
    assert list(outside.iterdir()) == []


def test_account_config_load_rejects_account_directory_symlink_swap(tmp_path) -> None:
    authority = _publish_config(tmp_path, "run-swap", config=_account_config())
    account_dir = authority.state_path.parent.parent
    preserved = account_dir.with_name("lx-preserved")
    account_dir.rename(preserved)
    outside = tmp_path / "outside-account"
    outside.mkdir()
    account_dir.symlink_to(outside, target_is_directory=True)

    with pytest.raises(AccountRunConfigError) as raised:
        _load_config(authority, "run-swap", base=tmp_path)

    assert raised.value.code == "ACCOUNT_CONFIG_STATE_UNAVAILABLE"
    assert list(outside.iterdir()) == []


def test_prepare_workspace_rejects_unsafe_default_account_before_writes(
    tmp_path,
) -> None:
    with pytest.raises(AccountRunConfigError) as raised:
        _prepare_workspace(tmp_path, "run-safe", default_account="../lx")

    assert raised.value.code == "ACCOUNT_CONFIG_IDENTITY_INVALID"
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize("packed", [False, True])
@pytest.mark.parametrize("change", ["same", "short", "long", "middle", "empty"])
def test_state_readback_compares_complete_file_in_chunks(tmp_path, change, packed):
    import hashlib
    import zlib

    from src.application.tick_run_workspace import (
        AccountRunStateMismatch,
        PackedStateBytes,
        account_run_state_sha256_safely,
        read_account_run_state_bytes_safely,
        write_account_run_state_bytes_once_safely,
    )

    target = dict(base=tmp_path, run_id="run1", account="lx", name="sample")
    expected = b"" if change == "empty" else b"a" * (512 * 1024 + 7)
    stored = expected
    if change == "short":
        stored = expected[:-1]
    elif change == "long":
        stored = expected + b"b"
    elif change == "middle":
        stored = expected[:262144] + b"b" + expected[262145:]
    write_account_run_state_bytes_once_safely(**target, payload=stored)
    assert read_account_run_state_bytes_safely(**target) == stored
    assert account_run_state_sha256_safely(**target) == hashlib.sha256(stored).digest()
    payload = expected
    if packed:
        payload = PackedStateBytes(tuple(
            zlib.compress(expected[i:i + 262144]) for i in range(0, len(expected), 262144)
        ))
    if stored == expected:
        write_account_run_state_bytes_once_safely(**target, payload=payload)
        assert read_account_run_state_bytes_safely(**target, expected_bytes=payload) is payload
    else:
        with pytest.raises(AccountRunStateMismatch):
            read_account_run_state_bytes_safely(**target, expected_bytes=payload)
        with pytest.raises(AccountRunConfigError) as conflict:
            write_account_run_state_bytes_once_safely(**target, payload=payload)
        assert conflict.value.code == "ACCOUNT_RUN_STATE_CONFLICT"
    assert read_account_run_state_bytes_safely(**target) == stored
