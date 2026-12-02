"""Fixed NVDA/OpenD inputs shared by required-data boundary tests."""


def nvda_discovery_identity(trading_date: str) -> dict[str, object]:
    return {
        "symbol": "NVDA",
        "underlier": "US.NVDA",
        "source": "opend",
        "host": "127.0.0.1",
        "port": 11111,
        "trading_date": trading_date,
    }


def nvda_put_side_plan(*, min_dte: int, max_dte: int) -> dict[str, object]:
    return {
        "option_type": "put",
        "min_dte": min_dte,
        "max_dte": max_dte,
        "explicit_expirations": ["2026-08-21"],
        "strike_window": {
            "min_strike": 100.0,
            "max_strike": 100.0,
            "source": "fixture",
            "buffer_applied": False,
            "buffer_pct": 0.0,
            "base_min_strike": 100.0,
            "base_max_strike": 100.0,
        },
        "planning_reason": "fixture",
        "source_fields": ["sell_put"],
        "spot_reference": 110.0,
        "min_strike": 100.0,
        "max_strike": 100.0,
        "expiration_count": 1,
        "required_exact_strikes_by_expiration": {
            "2026-08-21": [100.0],
        },
    }
