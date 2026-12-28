from __future__ import annotations

import ast
import dataclasses
from dataclasses import dataclass, field

BUDGET_FILL_STOP_RATIO: float = 0.995

@dataclass(frozen=True)
class V3EngineConfig:
    # Existing pricing/margin knobs
    p20_min_ratio: float = 0.82
    buy_discount_ratio: float = 0.86
    dump_buy_discount_ratio: float = 0.85
    realized_profit_factor: float = 0.50
    margin_gate_factor: float = 0.92

    # Pricing & spike guards
    hold_buy_p20_ratio: float = 0.92
    hold_buy_fallback_ratio: float = 0.90
    evergreen_buy_p20_ratio: float = 0.92
    evergreen_buy_fallback_ratio: float = 0.90
    evergreen_faded_7d_ratio: float = 0.80
    evergreen_max_ask_overshoot: float = 1.15
    spike_ratio_threshold: float = 1.50
    volume_drop_threshold: float = 0.60
    volume_low_max_price_ratio_7_30: float = 0.90
    spike_fade_ratio_7_30: float = 1.15
    spike_fade_buy_mult: float = 0.92
    tempered_faded_7d_ratio: float = 0.85
    tempered_max_ask_overshoot: float = 1.10
    tempered_7d_blend_weight: float = 0.75

    # Sizing & risk scaling
    capturable_vol_factor: float = 0.25
    capturable_7d_floor_ratio: float = 0.60
    capturable_side_min: float = 0.35
    capturable_side_max: float = 1.25
    capturable_side_offset: float = 0.50
    risk_cv_14d_threshold: float = 0.12
    risk_cv_14d_slope: float = 3.0
    risk_cv_min_scale: float = 0.40
    risk_vol_ratio_floor: float = 0.75
    risk_vol_drop_scale: float = 0.65
    evergreen_cv_14d_threshold: float = 0.15
    evergreen_cv_drop_scale: float = 0.60

    # Fundamental checks
    min_active_days_30d: int = 10
    min_spread_vol_score: float = 0.0
    price_ratio_7_30_min: float = 0.75
    price_ratio_7_30_max: float | None = None
    price_ratio_30_180_max: float | None = None
    max_dip_room_p20: float = 0.50
    min_flow_bid_share_30d: float = 0.15
    min_flow_dump_freq_pct: float | None = None
    max_flow_dump_freq_pct: float | None = None
    min_liquidity_turnover_m: float = 1.0
    min_liquidity_history_days: int = 30
    recent_flow_min_ratio: float = 0.60
    swing_min_spread_7d_pct: float = 0.0
    swing_min_spread_shift: float = 0.0
    swing_max_spread_shift: float = 1.75
    swing_max_cv_14d: float | None = None
    swing_max_cv_30d: float | None = None
    swing_min_reversals_30d: int = 0
    loss_guard_crash_ratio_7_30: float = 0.88
    loss_guard_max_cv_14d: float = 0.18
    loss_guard_max_spread_shift: float = 1.60

    # Scoring weights
    hold_rebound_weight: float = 0.03
    tactical_spread_shift_base: float = 0.85
    tactical_spread_shift_weight: float = 0.15
    tactical_spread_shift_bounds: tuple[float, float] = (0.75, 1.25)
    evergreen_stability_base: float = 1.10
    evergreen_stability_cv_weight: float = 0.50
    evergreen_stability_bounds: tuple[float, float] = (0.75, 1.10)

@dataclass(frozen=True)
class LiveOrderPricing:
    tick_increment: float = 0.01
    spot_sell_weight: float = 0.50
    csv_sell_weight: float = 0.50
    csv_sell_cap_mult: float | None = None
    buy_ceil_ratio: float | None = None
    price_sync_tolerance: float = 0.01
    hold_prime_prox_min: float = 60.0
    hold_prime_prox_max: float = 92.0
    hold_prime_min_margin: float = 20.0
    hold_low_vol_threshold: float = 2.5
    hold_low_vol_max_capital: float = 500_000_000.0
    hold_prime_dip_limit: int = 8

@dataclass(frozen=True)
class DeskPricingConfig:
    fallback_low_ratio: float
    fallback_bid_ratio: float
    tick_increment: float
    stability_min: float
    stability_max: float
    stability_drift_weight: float
    stability_dump_weight: float
    sell_ask_cap_mult: float
    buy_cap_ratio: float
    stabilized_ask_base_weight: float = 0.95
    stabilized_ask_score_weight: float = 0.05
    sell_stabilized_weight: float = 0.50
    sell_baseline_weight: float = 0.50
    sell_vwap30_mult: float | None = None
    sell_vwap180_mult: float | None = None
    sell_vwap30_cap_mult: float | None = None
    max_live_ask_vwap180_ratio: float | None = None

@dataclass(frozen=True)
class DeskSelectionConfig:
    min_bid_share_30d: float = 0.12
    edge_baseline_pct: float = 5.35
    max_effective_edge_pct: float = 45.0
    swing_amp_min_pct: float = 14.0
    turnover_archetype_floor_m: float = 120.0
    min_dump_freq_floor_pct: float = 22.0
    dump_freq_floor_offset_pct: float = 5.0
    non_archetype_min_dump_freq_pct: float = 45.0
    tactical_min_daily_vol: float = 5.0
    hold_min_daily_vol: float = 2.5
    hold_min_active_days: int = 12
    hold_deep_mfg_ratio_cap: float = 0.85
    hold_deep_mfg_ratio_offset: float = 0.05
    hold_target_vwap180_mult: float = 0.96
    momentum_guard_bounds: tuple[float, float] = (0.75, 1.05)
    profit_velocity_elasticity_weight: float = 0.3
    ask_cap_vwap30_mult: float = 1.40
    thin_lowball_max_days_supply: float = 0.35
    thin_lowball_min_spread_gap: float = 0.03
    dip_ratio_7d_30d: float = 0.78
    sticky_dip_ratio_7d_30d: float = 0.68
    default_bid_share_30d: float = 0.35
    fallback_bid_share_30d: float = 1.0
    log_turnover_weight_base: float = 1.0

@dataclass(frozen=True)
class DeskProfile:
    name: str
    ratio: float
    vol_pct: float
    max_line_cap: float
    min_line_cap: float
    min_margin: float
    live_min_margin: float
    sticky_margin_floor: float
    cancel_floor: float
    max_hold_days: int
    take_profit_days: int
    take_profit_roi: float
    sort_col: str
    price_col: str
    min_price_m: float
    max_price_m: float
    min_turnover_m: float
    min_spread_pct: float
    min_dump_freq_pct: float = 0.0
    min_daily_vol: float = 0.0
    min_history_days: int = 0
    max_vwap_ratio_180d: float | None = None
    excluded_categories: tuple[str, ...] = ()
    sticky_min_cap_ratio: float = 0.35
    bid_share_bounds: tuple[float, float] = (0.05, 0.95)
    pricing: DeskPricingConfig | None = None
    selection: DeskSelectionConfig = field(default_factory=DeskSelectionConfig)
    live_pricing: LiveOrderPricing = field(default_factory=LiveOrderPricing)
    v3: V3EngineConfig = field(default_factory=V3EngineConfig)

DESK_PROFILES: dict[str, DeskProfile] = {
    "hold": DeskProfile(
        name="hold",
        ratio=0.20,
        vol_pct=0.06,
        max_line_cap=1.5e9,
        min_line_cap=150.0e6,
        min_margin=20.0,
        live_min_margin=20.0,
        sticky_margin_floor=10.0,
        cancel_floor=10.0,
        max_hold_days=21,
        take_profit_days=4,
        take_profit_roi=8.0,
        sort_col="upside_pct",
        price_col="price_m_180d",
        min_price_m=15.0,
        max_price_m=2500.0,
        min_turnover_m=10.0,
        min_spread_pct=8.0,
        min_history_days=60,
        max_vwap_ratio_180d=0.9,
        excluded_categories=("Skill",),
        pricing=DeskPricingConfig(
            fallback_low_ratio=0.94,
            fallback_bid_ratio=0.92,
            tick_increment=0.01,
            stability_min=0.70,
            stability_max=1.0,
            stability_drift_weight=1.2,
            stability_dump_weight=0.2,
            sell_ask_cap_mult=1.25,
            buy_cap_ratio=0.94,
            sell_vwap30_mult=1.220,
            sell_vwap180_mult=0.960,
            max_live_ask_vwap180_ratio=0.90,
        ),
    ),
    "tactical": DeskProfile(
        name="tactical",
        ratio=0.45,
        vol_pct=0.15,
        max_line_cap=1.5e9,
        min_line_cap=100.0e6,
        min_margin=9.0,
        live_min_margin=9.0,
        sticky_margin_floor=4.5,
        cancel_floor=4.5,
        max_hold_days=10,
        take_profit_days=2,
        take_profit_roi=5.985,
        sort_col="swing_score",
        price_col="price_m_30d",
        min_price_m=3.0,
        max_price_m=2500.0,
        min_turnover_m=25.0,
        min_spread_pct=10.125,
        min_dump_freq_pct=35.0,
        pricing=DeskPricingConfig(
            fallback_low_ratio=0.94,
            fallback_bid_ratio=0.92,
            tick_increment=0.01,
            stability_min=0.70,
            stability_max=1.0,
            stability_drift_weight=1.2,
            stability_dump_weight=0.2,
            sell_ask_cap_mult=1.25,
            buy_cap_ratio=0.95,
            sell_vwap30_mult=1.0293,
        ),
    ),
    "evergreen": DeskProfile(
        name="evergreen",
        ratio=0.35,
        vol_pct=0.22,
        max_line_cap=1.2e9,
        min_line_cap=100.0e6,
        min_margin=7.0,
        live_min_margin=7.0,
        sticky_margin_floor=2.0,
        cancel_floor=2.0,
        max_hold_days=3,
        take_profit_days=0,
        take_profit_roi=2.0,
        sort_col="profit_velocity",
        price_col="price_m_30d",
        min_price_m=1.0,
        max_price_m=2500.0,
        min_turnover_m=45.0,
        min_spread_pct=13.0,
        min_daily_vol=10.0,
        pricing=DeskPricingConfig(
            fallback_low_ratio=0.94,
            fallback_bid_ratio=0.92,
            tick_increment=0.01,
            stability_min=0.70,
            stability_max=1.0,
            stability_drift_weight=1.2,
            stability_dump_weight=0.2,
            sell_ask_cap_mult=1.25,
            buy_cap_ratio=0.98,
            sell_vwap30_mult=1.035,
            sell_vwap30_cap_mult=1.065,
            sell_stabilized_weight=0.45,
            sell_baseline_weight=0.55,
        ),
    ),
}

@dataclass(frozen=True)
class UniverseQueryConfig:
    history_lookback_days: int = 180
    medium_lookback_days: int = 30
    short_lookback_days: int = 7
    floor_lookback_days: int = 14
    min_low_quantile: float = 0.25
    p20_low_quantile: float = 0.20
    bid_share_min: float = 0.02
    bid_share_max: float = 0.95
    bid_share_fallback: float = 0.25
    dump_drop_threshold: float = 0.045
    dump_min_bid_share: float = 0.25
    default_bid_share_30d: float = 0.35

UNIVERSE_QUERY_CONFIG = UniverseQueryConfig()


# Help AI Optimizer query desk profile object using AST
def _get_profile_attr(cfg: DeskProfile, path: str):
    cur = cfg
    for part in path.split("."):
        cur = getattr(cur, part)
    return cur


def _set_profile_attr(cfg: DeskProfile, path: str, value) -> DeskProfile:
    parts = path.split(".")
    if len(parts) == 1:
        return dataclasses.replace(cfg, **{parts[0]: value})
    head, tail = parts[0], ".".join(parts[1:])
    return dataclasses.replace(cfg, **{head: _set_profile_attr(getattr(cfg, head), tail, value)})


def _replace_desk_paths_in_source(
    src: str,
    desk: str,
    profile_cfg: DeskProfile,
    paths: set[str] | tuple[str, ...] | list[str],
) -> str:
    """Replaces keyword argument values inside `DESK_PROFILES[desk]` for dotted paths."""
    tree = ast.parse(src)
    lines = src.splitlines(keepends=True)
    # Map (line_no_1based, col_offset) -> replacement literal string
    replacements: dict[tuple[int, int], tuple[int, int, str]] = {}

    def _walk_call(call_node: ast.Call, prefix: str) -> None:
        for kw in call_node.keywords:
            if kw.arg is None:
                continue
            full_path = f"{prefix}.{kw.arg}" if prefix else kw.arg
            if isinstance(kw.value, ast.Call):
                _walk_call(kw.value, full_path)
            if full_path in paths:
                val = _get_profile_attr(profile_cfg, full_path)
                val_node = kw.value
                # Preserve leading '-' if present on ast.UnaryOp(ast.USub(), Constant)
                if (
                    isinstance(val_node, ast.UnaryOp)
                    and isinstance(val_node.op, ast.USub)
                    and isinstance(val_node.operand, ast.Constant)
                ):
                    start_line = val_node.operand.lineno
                    start_col = val_node.operand.col_offset
                    end_line = val_node.operand.end_lineno
                    end_col = val_node.operand.end_col_offset
                    lit = repr(abs(val)) if isinstance(val, (int, float)) else repr(val)
                else:
                    start_line = val_node.lineno
                    start_col = val_node.col_offset
                    end_line = val_node.end_lineno
                    end_col = val_node.end_col_offset
                    lit = repr(val)
                if start_line and end_line and start_col is not None and end_col is not None:
                    replacements[(start_line, start_col)] = (end_line, end_col, lit)

    for node in ast.walk(tree):
        if isinstance(node, ast.Assign):
            targets_match = any(
                isinstance(t, ast.Name) and t.id == "DESK_PROFILES" for t in node.targets
            )
            if targets_match and isinstance(node.value, ast.Dict):
                for k, v in zip(node.value.keys, node.value.values):
                    if isinstance(k, ast.Constant) and k.value == desk and isinstance(v, ast.Call):
                        _walk_call(v, "")

    if not replacements:
        return src

    # Convert (lineno, col_offset) to flat character indices
    line_offsets = [0]
    for ln in lines:
        line_offsets.append(line_offsets[-1] + len(ln))

    def _to_idx(lineno: int, col: int) -> int:
        return line_offsets[lineno - 1] + col

    out = src
    for (s_line, s_col), (e_line, e_col, lit) in sorted(replacements.items(), reverse=True):
        s_idx = _to_idx(s_line, s_col)
        e_idx = _to_idx(e_line, e_col)
        out = out[:s_idx] + lit + out[e_idx:]
    return out