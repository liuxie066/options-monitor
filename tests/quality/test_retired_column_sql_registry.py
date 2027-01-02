"""Pin the retired-column SQL registry to the tree (slice 3 gate, step 1).

The registry (docs/retired_column_sql_registry.json) enumerates every live
statement that names a retired lot column. Any drift -- a statement added,
repointed, or removed -- must turn these tests red rather than pass silently.
"""

from __future__ import annotations

import json
import subprocess
import sys

import pytest

from scripts.retired_column_scan import (
    EXEMPT_MODULES,
    REGISTRY_PATH,
    ROOT,
    scan,
)


@pytest.fixture(scope="module")
def cli_check_result() -> subprocess.CompletedProcess[str]:
    # Run the real CLI `--check` subprocess once for the unchanged tree.
    return subprocess.run(
        [sys.executable, str(ROOT / "scripts" / "retired_column_scan.py"), "--check"],
        capture_output=True,
        text=True,
        check=False,
    )


@pytest.fixture(scope="module")
def tree_scan(cli_check_result: subprocess.CompletedProcess[str]):
    # A zero exit with the exact match banner proves `scan() == registry` on the
    # unchanged checked-in tree, so sharing the committed document avoids a second
    # full-repo AST scan; fall back to `scan()` on drift so direct tree assertions
    # still report the exact diff. Planted inputs always scan independently.
    if (
        cli_check_result.returncode == 0
        and "retired-column registry matches the tree" in cli_check_result.stdout
        and cli_check_result.stderr == ""
    ):
        return json.loads(REGISTRY_PATH.read_text(encoding="utf-8"))
    return scan()


def test_the_committed_registry_matches_the_tree(cli_check_result, tree_scan) -> None:
    assert cli_check_result.returncode == 0, cli_check_result.stderr
    registry = json.loads(REGISTRY_PATH.read_text(encoding="utf-8"))
    assert tree_scan == registry


def test_every_exempt_module_still_names_retired_columns(tree_scan) -> None:
    """A renamed exempt module must fail here, not hollow out the exemption."""
    src = tree_scan["src"]
    named = {h["module"] for h in src["exempt_hits"] + src["exempt_dynamic"]}
    assert set(EXEMPT_MODULES) <= named


def test_a_planted_statement_naming_a_retired_column_is_flagged(tmp_path) -> None:
    planted = tmp_path / "src" / "planted.py"
    planted.parent.mkdir(parents=True)
    planted.write_text(
        'SQL_OLD = "SELECT record_id, expiration FROM position_lots WHERE account = ?"\n'
        'SQL_OTHER_TABLE = "SELECT expiration FROM option_contracts"\n'
        'INDEX_NAME = "idx_position_lots_account_record"\n'
        'def read(conn, column):\n'
        '    return conn.execute(f"SELECT {column} FROM position_lots")\n',
        encoding="utf-8",
    )
    planted_scan = scan(root=tmp_path)
    detail = planted_scan["src"]["detail"]
    flagged = {h["digest"]: h for h in detail}

    kinds = {h["kind"] for h in flagged.values() if h["module"] == "src/planted.py"}
    # The position_lots statement is a read hit; the index-name constant is an
    # index_name hit. The option_contracts expiration is a different table's
    # domain concept and must NOT be flagged.
    assert kinds == {"read", "index_name"}
    dynamic = planted_scan["src"]["dynamic_sql"]
    assert [(h["module"], h["columns"]) for h in dynamic] == [
        ("src/planted.py", []),
    ]


def test_check_mode_round_trips(cli_check_result) -> None:
    assert cli_check_result.returncode == 0, cli_check_result.stderr
    assert "retired-column registry matches the tree" in cli_check_result.stdout
    assert cli_check_result.stderr == ""


def test_check_rejects_metadata_only_drift(tmp_path, monkeypatch, capsys, tree_scan) -> None:
    from copy import deepcopy
    from scripts import retired_column_scan as scanner

    document = deepcopy(tree_scan)
    path = tmp_path / "registry.json"
    monkeypatch.setattr(scanner, "REGISTRY_PATH", path)
    monkeypatch.setattr(scanner, "scan", lambda: document)
    for key in ("detail", "dynamic_sql", "exempt_hits", "exempt_dynamic"):
        stale = deepcopy(document)
        stale["src"][key] = [] if document["src"][key] else [{"unexpected": "metadata drift"}]
        assert stale != document, key
        path.write_text(json.dumps(stale), encoding="utf-8")
        assert scanner.main(["--check"]) == 1, key
        assert "registry is stale" in capsys.readouterr().err
    path.write_text(json.dumps(document), encoding="utf-8")
    assert scanner.main(["--check"]) == 0


def test_runtime_sql_no_longer_names_retired_columns(tree_scan) -> None:
    registry = tree_scan["src"]
    assert registry["detail"] == []
    assert {(h["module"], h["digest"]) for h in registry["dynamic_sql"]} == {
        ("src/application/ledger/repository_projection_schema.py", "sha256:00304c6023cc01e1"),
        ("src/application/ledger/repository_projection_schema.py", "sha256:10ccc631371b73ad"),
        ("src/application/ledger/repository_projection_schema.py", "sha256:11efe2ef73a5d799"),
        ("src/application/ledger/repository_projection_schema.py", "sha256:3db215a46c8ea0c6"),
        ("src/application/ledger/repository_projection_schema.py", "sha256:471fd62ac2cbdaf6"),
        ("src/application/ledger/repository_projection_schema.py", "sha256:d899e724f091dcce"),
        ("src/application/ledger/repository_projection_schema.py", "sha256:e65279505d598965"),
    }
