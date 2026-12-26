"""Resolve shared watchlist settings without importing the scan pipeline."""
from __future__ import annotations

from typing import Callable

from src.application.config_profiles import ConfigProfileError, deep_merge
from domain.domain.sell_call_config import resolve_min_annualized_net_premium_return
from domain.domain.sell_put_config import resolve_min_annualized_net_return
from src.application.config_validator import validate_resolved_watchlist_item_runtime_config

LIQUIDITY_COMMON_FIELDS = (
    'min_open_interest',
    'min_volume',
    'max_spread_ratio',
)


def _resolve_profile_cfg(item: dict, profiles: dict) -> dict:
    use = item.get('use')
    if not use:
        return {}

    use_list: list[str] = []
    if isinstance(use, str):
        use_list = [use]
    elif isinstance(use, list):
        use_list = [x for x in use if isinstance(x, str)]

    merged: dict = {}
    for name in use_list:
        p = profiles.get(name)
        if not isinstance(p, dict):
            # Fail loudly rather than silently dropping the symbol's config when a
            # referenced template is renamed/removed (matches config_profiles behavior).
            raise ConfigProfileError(f"unknown profile reference: {name}")
        merged = deep_merge(merged, p)
    return merged


def _resolve_profile_side_cfg(item: dict, profiles: dict, side: str) -> dict:
    merged = _resolve_profile_cfg(item, profiles)
    side_cfg = merged.get(side)
    return dict(side_cfg) if isinstance(side_cfg, dict) else {}


def _extract_liquidity_fields(side_cfg: dict, *, is_put: bool, fields: tuple[str, ...] = LIQUIDITY_COMMON_FIELDS) -> dict:
    del is_put
    keys = list(fields)
    return {k: side_cfg[k] for k in keys if k in side_cfg}


def resolve_watchlist_item_runtime_config(
    *,
    item: dict,
    profiles: dict,
    apply_profiles_fn: Callable[[dict, dict], dict],
) -> dict:
    resolved = apply_profiles_fn(item, profiles)

    # Resolve min annualized return with a single source-of-truth chain:
    # symbol.sell_put > templates.sell_put > DEFAULT.
    resolved_put_min = resolve_min_annualized_net_return(symbol_cfg=item, profiles=profiles)
    sell_put_cfg = dict(resolved.get('sell_put') or {})
    sell_put_cfg['min_annualized_net_return'] = resolved_put_min
    resolved['sell_put'] = sell_put_cfg

    resolved_call_min = resolve_min_annualized_net_premium_return(symbol_cfg=item, profiles=profiles)
    sell_call_cfg = dict(resolved.get('sell_call') or {})
    sell_call_cfg['min_annualized_net_premium_return'] = resolved_call_min
    sell_call_cfg.pop('min_annualized_net_return', None)
    resolved['sell_call'] = sell_call_cfg

    resolved['_global_sell_put_liquidity'] = _extract_liquidity_fields(
        _resolve_profile_side_cfg(item, profiles, 'sell_put'),
        is_put=True,
    )
    resolved['_global_sell_call_liquidity'] = _extract_liquidity_fields(
        _resolve_profile_side_cfg(item, profiles, 'sell_call'),
        is_put=False,
    )
    validate_resolved_watchlist_item_runtime_config(resolved)
    return resolved
