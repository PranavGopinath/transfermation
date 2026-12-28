from __future__ import annotations

import json
import re
import sys
from pathlib import Path

import joblib
import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parents[4]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
from src.lib.ml import features as F  # noqa: E402

MODELS_DIR = ROOT / "src/lib/ml/v2/big5"
PIPE = joblib.load(MODELS_DIR / "pipeline.joblib")
META = json.loads((MODELS_DIR / "metadata.json").read_text())
_BOOT_PATH = MODELS_DIR / "bootstrap.joblib"
_BOOT: list | None = None


class NotFound(ValueError):
    """The team or player isn't in the data for the season the prediction is built from."""


def _bootstrap_models() -> list:
    global _BOOT
    if _BOOT is None:
        _BOOT = joblib.load(_BOOT_PATH) if _BOOT_PATH.exists() else []
    return _BOOT


def previous_season(season: str) -> str:
    y1 = int(season.split("-")[0])
    return f"{y1-1}-{y1}"


def check_target_season(target_season: str) -> str:
    """Validate a 'YYYY-YYYY' target season we have the previous season's data for; returns that season."""
    m = re.fullmatch(r"(\d{4})-(\d{4})", target_season or "")
    if not m or int(m[2]) != int(m[1]) + 1:
        raise ValueError(f"target_season must look like 2025-2026, got {target_season!r}.")
    prev = previous_season(target_season)
    seasons = F.available_seasons()
    if prev not in seasons:
        raise ValueError(f"No data for {prev}, the season before {target_season}; data covers {seasons[0]} to {seasons[-1]}.")
    return prev


def _num(s):
    return pd.to_numeric(s, errors="coerce")


_normalize_cols = F.normalize_columns


# Season-total columns: scaled with minutes when a player is added, removed or rebalanced.
# (Rates like OnOff_xG and Age are left alone; they're minute-weighted downstream.)
COUNT_COLS = [
    "Min", "Gls", "Ast", "Sh", "SoT", "SCA", "Tkl", "Int", "Blocks", "PrgP", "PrgC", "PrgR", "Tkl+Int",
    "npxG", "xAG", "Clr", "Err", "Recov", "AerWon", "AerLost", "onxG", "onxGA", "PSxG+/-",
]
SIGNED_COLS = {"PSxG+/-"}  # can legitimately be negative


def apply_transfer_to_players(
    team_players_prev: pd.DataFrame,
    incoming_row: pd.Series,
    projected_minutes_in: int,
    outgoing_minutes: dict[str, int] | None = None,
    cross_league_scale: float = 1.0,
) -> pd.DataFrame:
    """Single-signing scenario (what the app sends)."""
    return apply_squad_changes(
        team_players_prev, [(incoming_row, projected_minutes_in)], outgoing_minutes, cross_league_scale
    )


def apply_squad_changes(
    team_players_prev: pd.DataFrame,
    incoming: list[tuple[pd.Series, float]],
    outgoing_minutes: dict[str, int] | None = None,
    cross_league_scale: float = 1.0,
) -> pd.DataFrame:
    """Edit last season's squad: remove `outgoing_minutes` from named players, add each
    (player_row, projected_minutes) in `incoming` at his per-90 rates, then rebalance
    the remaining outfield players so total team minutes are unchanged."""
    df = _normalize_cols(team_players_prev.copy())
    for c in COUNT_COLS:
        if c in df.columns:
            df[c] = _num(df[c]).astype(float)

    team_minutes_baseline = float(_num(df.get("Min", 0)).fillna(0).sum())

    if outgoing_minutes:
        for name, mins_out in outgoing_minutes.items():
            if mins_out <= 0:
                continue
            mask = df["Player"].astype(str).str.lower() == str(name).lower()
            if not mask.any():
                continue
            cur_min = float(_num(df.loc[mask, "Min"]).sum())
            if cur_min <= 0:
                continue
            frac = max(0.0, min(mins_out / cur_min, 1.0))
            for col in COUNT_COLS:
                if col in df.columns:
                    cur = _num(df.loc[mask, col]).astype(float)
                    df.loc[mask, col] = (cur * (1.0 - frac)).astype(float)

    inc_rows = []
    for incoming_row, projected_minutes_in in incoming:
        inc = _normalize_cols(pd.DataFrame([incoming_row])).iloc[0].to_dict()
        inc["Squad"] = df["Squad"].iloc[0]
        if "Comp" in df.columns:
            inc["Comp"] = df["Comp"].iloc[0]
        # The incoming row holds the player's season totals over the minutes he actually
        # played. Rescale those totals to the projected minutes (i.e. keep his per-90
        # rates) so a full season of output isn't credited to a partial-season projection.
        actual_min = float(_num(pd.Series([inc.get("Min")])).fillna(0.0).iloc[0])
        projected_min = float(projected_minutes_in)
        minutes_ratio = projected_min / actual_min if actual_min > 0 else 0.0
        for col in COUNT_COLS:
            if col == "Min":
                continue
            val = _num(pd.Series([inc.get(col)])).iloc[0] if col in inc else np.nan
            if pd.isna(val):
                continue
            inc[col] = cross_league_scale * float(val) * minutes_ratio
        inc["Min"] = projected_min
        inc_rows.append(inc)

    n_existing = len(df)
    if inc_rows:
        df = pd.concat([df, pd.DataFrame(inc_rows)], ignore_index=True)
    incoming_mask = pd.Series(df.index >= n_existing, index=df.index)

    total_after = float(_num(df.get("Min", 0)).fillna(0).sum())
    delta = total_after - team_minutes_baseline

    if abs(delta) > 1e-6:
        if "Pos" in df.columns:
            outfield_mask = ~df["Pos"].astype(str).str.contains("GK", case=False, na=False)
        else:
            outfield_mask = pd.Series(True, index=df.index)

        candidates = df.index[outfield_mask & ~incoming_mask]

        if delta > 0:
            df = df.copy()
            donors = df.loc[candidates].copy()
            donors["_min"] = _num(donors.get("Min", 0)).fillna(0).astype(float)
            donors = donors.sort_values("_min", ascending=False)
            remaining = delta
            cap_fraction = 0.25
            for idx, rowp in donors.iterrows():
                if remaining <= 1e-6:
                    break
                cur = float(rowp["_min"])
                if cur <= 0:
                    continue
                take = min(cur * cap_fraction, remaining)
                factor = max(0.0, (cur - take) / max(cur, 1e-9))
                for col in COUNT_COLS:
                    if col in df.columns:
                        curv = _num(df.at[idx, col]).astype(float) if np.ndim(df.at[idx, col]) != 0 else float(_num(df.at[idx, col]))
                        df.at[idx, col] = float(curv) * factor
                remaining -= take

            if remaining > 1e-6:
                mins = _num(df.loc[candidates, "Min"]).fillna(0).astype(float)
                tot = float(mins.sum())
                if tot > 0:
                    frac = (mins / tot).clip(lower=0, upper=1)
                    scale = 1.0 - (remaining * frac / mins.replace(0, np.nan)).fillna(0)
                    scale = scale.clip(lower=0.0)
                    for idx, fac in scale.items():
                        for col in COUNT_COLS:
                            if col in df.columns:
                                df.at[idx, col] = float(_num(df.at[idx, col])) * float(fac)

        else:
            need = -delta
            pool = df.loc[candidates].copy()
            pool_min = float(_num(pool.get("Min", 0)).fillna(0).sum())
            if pool_min > 0:
                factor_up = 1.0 + need / pool_min
                for idx in pool.index:
                    for col in COUNT_COLS:
                        if col in df.columns:
                            df.at[idx, col] = float(_num(df.at[idx, col])) * float(factor_up)

    for c in COUNT_COLS:
        if c in df.columns and c not in SIGNED_COLS:
            arr = _num(df[c]).astype(float)
            arr[arr < 0] = 0.0
            df[c] = arr

    return df


def _team_league(team: str, season: str) -> str:
    tables = F.load_team_tables(season)
    row = tables[tables["Squad"].str.lower() == team.lower()]
    if row.empty:
        raise NotFound(f"{team} not found in {season} league tables.")
    return row.iloc[0]["Comp"]


def _league_matches(league: str, season: str) -> int:
    """Matches per team in the league, taken from the most recent table we have."""
    tables = F.load_team_tables(season)
    return int(tables.loc[tables["Comp"] == league, "MP"].max())


def _build_feature_vector(team: str, target_season: str, swapped_prev: pd.DataFrame | None = None) -> pd.DataFrame:
    """Feature row for `team` in `target_season`. If `swapped_prev` is given, it replaces
    the team's squad in the previous season (the transfer scenario)."""
    prev = previous_season(target_season)
    hist = F.history_seasons_for(target_season, F.available_seasons())
    if not hist or hist[0] != prev:
        raise ValueError(f"Expected history's most recent season to be {prev}, found {hist[:1]}")
    league = _team_league(team, prev)

    hist_rows = []
    for s in hist:
        players = F.load_players(s)
        players = players[players["Comp"] == league]
        if s == prev and swapped_prev is not None:
            players = pd.concat(
                [players[players["Squad"].str.lower() != team.lower()], swapped_prev], ignore_index=True
            )
        feats = F.team_features_from_players(players)  # league-relative stats need the whole league
        row = feats[feats["Squad"].str.lower() == team.lower()]
        if not row.empty:
            hist_rows.append(row.iloc[0].to_dict())

    return pd.DataFrame([F.build_row(team, league, target_season, hist_rows, promoted=0)])


def build_feature_vector_baseline(team: str, target_season: str) -> pd.DataFrame:
    return _build_feature_vector(team, target_season)


def build_feature_vector_with_swap(
    team: str,
    target_season: str,
    incoming_player_name: str,
    incoming_source_season: str | None,
    projected_minutes_in: int,
    outgoing_minutes: dict[str, int] | None = None,
    cross_league_scale: float = 1.0,
) -> pd.DataFrame:
    prev = previous_season(target_season)
    if incoming_source_season is not None and incoming_source_season != prev:
        raise ValueError(f"incoming_source_season must be {prev} for target {target_season}, got {incoming_source_season}")

    prev_players = F.load_players(prev)
    team_prev = prev_players[prev_players["Squad"].str.lower() == team.lower()].copy()
    if team_prev.empty:
        raise NotFound(f"{team} not found in {prev} players.")

    inc_rows = prev_players[prev_players["Player"].str.lower() == incoming_player_name.lower()]
    if inc_rows.empty:
        raise NotFound(f"Incoming player {incoming_player_name} not found in season {prev}.")
    # A player who moved mid-season has one row per club; combine them into one season line.
    incoming_row = inc_rows.iloc[0].copy()
    if len(inc_rows) > 1:
        count_cols = [c for c in COUNT_COLS if c in inc_rows.columns]
        incoming_row[count_cols] = inc_rows[count_cols].apply(_num).sum()

    team_prev_swapped = apply_transfer_to_players(
        team_prev, incoming_row, projected_minutes_in, outgoing_minutes, cross_league_scale=cross_league_scale
    )
    return _build_feature_vector(team, target_season, swapped_prev=team_prev_swapped)


def predict_with_and_without_transfer(
    team: str,
    target_season: str,
    incoming_player_name: str,
    projected_minutes_in: int,
    outgoing_minutes: dict[str, int] | None = None,
    cross_league_scale: float = 1.0,
) -> dict:
    prev = check_target_season(target_season)
    league = _team_league(team, prev)
    matches = _league_matches(league, prev)

    # The model predicts points per game; scale by the league's schedule length.
    X_base = build_feature_vector_baseline(team, target_season)
    X_swap = build_feature_vector_with_swap(
        team, target_season, incoming_player_name, None,
        projected_minutes_in, outgoing_minutes, cross_league_scale,
    )
    base_pred = float(PIPE.predict(X_base)[0]) * matches
    with_pred = float(PIPE.predict(X_swap)[0]) * matches

    out = {
        "season_target": target_season,
        "season_features_from": prev,
        "league": league,
        "matches": matches,
        "points_base": base_pred,
        "points_with": with_pred,
        "delta": with_pred - base_pred,
    }
    out.update(_ranges(X_base, X_swap, with_pred, matches))
    return out


def _ranges(X_base: pd.DataFrame, X_swap: pd.DataFrame, with_pred: float, matches: int) -> dict:
    """Two ranges, answering different questions (both are 80% by default):

    delta_range: how sure the model is about this transfer's effect. The delta recomputed
      under each bootstrap refit of the model. It reflects uncertainty in the model's
      coefficients only; the backtest shows the model's transfer effects are themselves
      weak, so treat a range that crosses 0 as "no clear effect".
    points_with_range: where the season total would typically land. The prediction plus
      the spread of real outcomes around predictions on the held-out test season.
    """
    pct = META.get("interval_percentiles", [10, 90])
    out = {"range_level": (pct[1] - pct[0]) / 100}
    boot = _bootstrap_models()
    if boot:
        X = pd.concat([X_base, X_swap], ignore_index=True)
        deltas = np.array([np.diff(m.predict(X))[0] for m in boot]) * matches
        out["delta_range"] = [float(v) for v in np.percentile(deltas, pct)]
    q = META.get("test_residual_ppg_quantiles")
    if q:
        out["points_with_range"] = [with_pred + q[0] * matches, with_pred + q[1] * matches]
    return out
