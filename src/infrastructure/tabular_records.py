"""Convert tabular DataFrame objects to plain record dicts lazily."""

from __future__ import annotations

from math import copysign
from typing import Any, Iterator


__all__ = ["dataframe_records"]


def _object_rows(frame: Any) -> Iterator[list[Any]]:
    # Bound temporary boxed arrays and row lists while building the records.
    batch_size = 1024
    if len(frame) <= batch_size:
        yield from frame.to_numpy(dtype=object).tolist()
        return
    for start in range(0, len(frame), batch_size):
        yield from frame.iloc[start:start + batch_size].to_numpy(dtype=object).tolist()


def dataframe_records(frame: Any) -> list[dict[str, Any]]:
    import numpy as np
    import pandas as pd
    from pandas.api.types import is_extension_array_dtype

    if not isinstance(frame, pd.DataFrame) or not len(frame.columns) or not frame.columns.is_unique:
        return frame.to_dict(orient="records")
    dtypes = frame.dtypes
    columns = list(frame.columns)
    object_columns = [i for i, dtype in enumerate(dtypes) if dtype == object or is_extension_array_dtype(dtype)]
    # String arrays can box the same symbol, path or status once per contract.
    # Keep just the last plain string per column, even across batch boundaries.
    last_text = [None] * len(columns)
    # Neighboring contracts often repeat prices and ticks. Match only native
    # floats, preserving the sign of zero and leaving NaNs untouched.
    float_columns = [i for i, dtype in enumerate(dtypes) if dtype == np.float64]
    last_float = [None] * len(columns)
    records = []
    for row in _object_rows(frame):
        for i in object_columns:
            value = row[i]
            if type(value) is str:
                if value == last_text[i]:
                    row[i] = last_text[i]
                else:
                    last_text[i] = value
            elif value is pd.NA:
                row[i] = None
            elif not isinstance(value, np.generic):
                continue
            elif isinstance(value, np.datetime64):
                row[i] = pd.Timestamp(value)
            elif isinstance(value, np.timedelta64):
                row[i] = pd.Timedelta(value)
            elif isinstance(value, np.integer):
                row[i] = int(value)
            elif isinstance(value, np.floating):
                row[i] = float(value)
            elif isinstance(value, np.bool_):
                row[i] = bool(value)
        for i in float_columns:
            value = row[i]
            if type(value) is not float:
                continue
            previous = last_float[i]
            if value == previous and (value != 0.0 or copysign(1.0, value) == copysign(1.0, previous)):
                row[i] = previous
            else:
                last_float[i] = value
        records.append(dict(zip(columns, row)))
    return records
