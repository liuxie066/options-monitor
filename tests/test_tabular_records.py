from __future__ import annotations

import ast
from contextlib import nullcontext
from decimal import Decimal
from pathlib import Path
import subprocess
import sys

import numpy as np
import pandas as pd
import pytest

from src.adapters.futu import gateway as futu_gateway
from src.infrastructure import fetch_control
from src.infrastructure.tabular_records import dataframe_records


ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.parametrize("frame", [
    pd.DataFrame(),
    pd.DataFrame(index=[0, 1]),
    pd.DataFrame(columns=["code", "price"]),
    pd.DataFrame({"acc_id": [999000000000000001], "price": [1.125], "ready": [True]}),
    pd.DataFrame({"value": [np.int64(999000000000000001), np.float32(1.25), np.bool_(True), pd.NA]}, dtype=object),
    pd.DataFrame({"value": [np.datetime64("2026-10-11"), np.timedelta64(5, "s"), Decimal("1.125")]}, dtype=object),
    pd.DataFrame({"time": pd.to_datetime(["2026-10-11T01:00:00Z", None]), "price": [1.25, float("nan")]}),
    pd.DataFrame({"qty": pd.Series([1, None], dtype="Int64"), "code": pd.Series(["US.NVDA", None], dtype="string")}),
    pd.DataFrame([[1, 2]], columns=["qty", "qty"]),
])
def test_dataframe_records_preserves_pandas_values_and_scalar_types(frame: pd.DataFrame) -> None:
    with pytest.warns(UserWarning) if not frame.columns.is_unique else nullcontext():
        expected = frame.to_dict("records")
    with pytest.warns(UserWarning) if not frame.columns.is_unique else nullcontext():
        actual = dataframe_records(frame)
    assert len(actual) == len(expected)
    for left, right in zip(actual, expected, strict=True):
        assert left.keys() == right.keys()
        for key, value in right.items():
            assert type(left[key]) is type(value)
            assert left[key] == value or left[key] is value or (pd.isna(left[key]) and pd.isna(value))


def test_dataframe_records_keeps_duplicate_index_rows() -> None:
    frame = pd.DataFrame([{"deal_id": "1"}, {"deal_id": "2"}], index=[0, 0])
    assert dataframe_records(frame) == [{"deal_id": "1"}, {"deal_id": "2"}]


def test_dataframe_records_preserves_order_and_nullable_values_across_batches() -> None:
    frame = pd.DataFrame(
        {
            "id": range(999000000000000001, 999000000000002050),
            "qty": pd.array([7] * 1023 + [None, None] + [3] * 1024, dtype="Int64"),
        },
        index=[0] * 2049,
    )
    assert dataframe_records(frame) == frame.to_dict("records")


def test_dataframe_records_shares_repeated_text_across_batches_without_coercing_objects() -> None:
    class Label(str):
        pass

    symbol = "US.NVDA"
    labels = [symbol.encode().decode() for _ in range(1025)]
    labels.extend([Label(symbol), "US.MSFT", None])
    frame = pd.DataFrame({"symbol": labels}, dtype=object)
    rows = dataframe_records(frame)
    assert rows == frame.to_dict("records")
    assert rows[0]["symbol"] is rows[1024]["symbol"]
    assert type(rows[1025]["symbol"]) is Label


def test_dataframe_records_shares_equal_float_quotes_without_losing_signed_zero() -> None:
    frame = pd.DataFrame({"tick": [0.01] * 1025 + [0.0, -0.0, -0.0, 0.0, np.nan, 0.02]})
    rows = dataframe_records(frame)
    assert rows[0]["tick"] is rows[1024]["tick"]
    assert [row["tick"].hex() for row in rows] == [x.hex() for x in frame["tick"]]


def test_dataframe_records_keeps_dataframe_compatible_transport() -> None:
    class Frame:
        def to_dict(self, *, orient: str) -> list[dict[str, str]]:
            assert orient == "records"
            return [{"deal_id": "1"}]

    assert dataframe_records(Frame()) == [{"deal_id": "1"}]


def test_futu_dataframe_is_retired_with_zero_production_imports() -> None:
    assert not (ROOT / "src/infrastructure/futu_dataframe.py").exists()
    with pytest.raises(ModuleNotFoundError):
        __import__("src.infrastructure.futu_dataframe")
    for folder in ("src", "domain"):
        for path in (ROOT / folder).rglob("*.py"):
            text = path.read_text(encoding="utf-8")
            assert "futu_dataframe" not in text, f"stale futu_dataframe reference in {path}"


def test_tabular_records_import_does_not_eagerly_import_pandas_or_numpy() -> None:
    out = subprocess.check_output(
        [
            sys.executable,
            "-c",
            "import sys, src.infrastructure.tabular_records; "
            "print('pandas' in sys.modules, 'numpy' in sys.modules)",
        ],
        cwd=ROOT,
        text=True,
    ).strip()
    assert out == "False False"


def test_fetch_control_exports_public_timeout_alias_and_literal_all() -> None:
    assert fetch_control.FetchControlTimeout is fetch_control._FetchControlTimeout
    assert issubclass(fetch_control.FetchControlTimeout, TimeoutError)
    assert set(fetch_control.__all__) == {
        "FetchControlTimeout",
        "SUPERVISED_SUBPROCESS_PARENT_ENV",
        "_FetchControlTimeout",
        "check_fetch_control",
        "wait_fetch_control",
    }
    tree = ast.parse((ROOT / "src/infrastructure/fetch_control.py").read_text(encoding="utf-8"))
    all_nodes = [
        node.value
        for node in tree.body
        if isinstance(node, ast.Assign)
        and any(isinstance(t, ast.Name) and t.id == "__all__" for t in node.targets)
    ]
    assert len(all_nodes) == 1
    assert isinstance(all_nodes[0], (ast.List, ast.Tuple))
    assert all(isinstance(elt, ast.Constant) and isinstance(elt.value, str) for elt in all_nodes[0].elts)


def test_futu_gateway_keeps_thin_fetch_control_reexports() -> None:
    assert futu_gateway.check_fetch_control is fetch_control.check_fetch_control
    assert futu_gateway.wait_fetch_control is fetch_control.wait_fetch_control
    assert futu_gateway._FetchControlTimeout is fetch_control.FetchControlTimeout
    assert futu_gateway.SUPERVISED_SUBPROCESS_PARENT_ENV == fetch_control.SUPERVISED_SUBPROCESS_PARENT_ENV
