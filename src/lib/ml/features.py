"""Team-season feature engineering shared by training (scripts/v2.py) and
inference (inference/simulator.py). Keep both sides on this module so the
features the model sees at prediction time match what it was trained on."""
from __future__ import annotations

from functools import lru_cache
from pathlib import Path
from typing import Iterable, List

import numpy as np
import pandas as pd

LEAGUES = ["Premier League", "La Liga", "Serie A", "Bundesliga", "Ligue 1"]
DATA_DIR = Path(__file__).resolve().parents[1] / "data"

BASES = [
    "gls_per90", "ast_per90", "sot_per90", "sca_per90",
    "tklint_per90", "blocks_per90", "prgp_per90", "prgc_per90", "prgr_per90",
    "avg_age_mwa",
]
REL_BASES = [f"rel_{m}" for m in BASES]  # stat minus its league-season average
HIST_METRICS = BASES + REL_BASES + ["team_minutes"]

LEAGUE_FEATURES = [f"league_{l.lower().replace(' ', '_')}" for l in LEAGUES]
# team_minutes is still computed but deliberately not a model feature: it tracks
# schedule length (34 vs 38 games), not quality, and blew up predictions for Ligue 1
# after it cut to 34 games in 2023-24.
TREND_FEATURES = [f"trend_{m}" for m in BASES]
RAW_FEATURES = [f"last1_{m}" for m in BASES] + [f"expw_{m}" for m in BASES]
REL_FEATURES = [f"last1_{m}" for m in REL_BASES] + [f"expw_{m}" for m in REL_BASES]
CONTEXT_FEATURES = ["history_len", "promoted", "missing_prev"]

_num = lambda s: pd.to_numeric(s, errors="coerce")


def normalize_comp(comp) -> str | float:
    """'eng Premier League' -> 'Premier League'; passes through clean names."""
    if comp is None or (isinstance(comp, float) and np.isnan(comp)):
        return np.nan
    s = str(comp).strip()
    for league in LEAGUES:
        if s.lower().endswith(league.lower()):
            return league
    return s


def normalize_columns(df: pd.DataFrame) -> pd.DataFrame:
    lower_to_orig = {c.lower(): c for c in df.columns}
    aliases = {
        "squad": "Squad", "team": "Squad", "club": "Squad",
        "comp": "Comp", "competition": "Comp", "league": "Comp",
        "player": "Player", "name": "Player",
        "min": "Min", "minutes": "Min",
        "gls": "Gls", "goals": "Gls", "ast": "Ast", "assists": "Ast",
        "sh": "Sh", "shots": "Sh", "sot": "SoT",
        "prgp": "PrgP", "prgc": "PrgC", "prgr": "PrgR",
        "tkl+int": "Tkl+Int", "tkl_int": "Tkl+Int", "tkl": "Tkl", "int": "Int",
        "blocks": "Blocks", "age": "Age", "sca": "SCA",
    }
    for lk, target in aliases.items():
        if lk in lower_to_orig and target not in df.columns:
            df = df.rename(columns={lower_to_orig[lk]: target})
    if "Tkl+Int" not in df.columns and {"Tkl", "Int"}.issubset(df.columns):
        df["Tkl+Int"] = _num(df["Tkl"]) + _num(df["Int"])
    df.columns = [str(c).strip() for c in df.columns]
    for k in ("Player", "Squad"):
        if k in df.columns:
            df[k] = df[k].astype(str).str.strip()
    if "Comp" in df.columns:
        df["Comp"] = df["Comp"].map(normalize_comp)
    return df


def _s(season: str) -> str:
    return season.replace("-", "_")


@lru_cache(maxsize=None)
def _team_tables_cached(season: str) -> pd.DataFrame:
    frames = [pd.read_csv(p) for p in DATA_DIR.glob(f"*_{_s(season)}_team_clean.csv")]
    if not frames:
        raise FileNotFoundError(f"No team tables for {season} in {DATA_DIR}")
    df = pd.concat(frames, ignore_index=True)
    df["Squad"] = df["Squad"].astype(str).str.strip()
    df["Comp"] = df["Comp"].map(normalize_comp)
    df["Season"] = season
    return df[["Season", "Squad", "Comp", "MP", "Pts", "GD", "xG", "xGA", "xGD"]]


def load_team_tables(season: str) -> pd.DataFrame:
    """League tables for all Big 5 leagues in a season (Squad, Comp, MP, Pts, GD, xG, xGA, xGD)."""
    return _team_tables_cached(season).copy()


# Defensive / on-pitch columns that fbref_clean dropped, recovered from fbref_merged.
# merged column -> name used here. Merged files repeat some headers across FBref
# tables, so pandas suffixes them (.1); "On-Off.1" is the xG on-off, "Won"/"Lost_misc"
# are aerial duels from the misc table.
MERGED_EXTRAS = {
    "onxG": "onxG", "onxGA": "onxGA", "On-Off.1": "OnOff_xG",
    "Err": "Err", "Recov": "Recov", "Won": "AerWon", "Lost_misc": "AerLost",
}


def _merged_extras(season: str) -> pd.DataFrame:
    m = pd.read_csv(DATA_DIR / f"fbref_merged_{_s(season)}.csv", low_memory=False)
    keep = ["Player", "Squad", "Nation"] + [c for c in MERGED_EXTRAS if c in m.columns]
    m = m[keep].rename(columns=MERGED_EXTRAS)
    for k in ("Player", "Squad"):
        m[k] = m[k].astype(str).str.strip()
    for c in MERGED_EXTRAS.values():
        if c in m.columns:
            m[c] = _num(m[c])
    return m.drop_duplicates(subset=["Player", "Squad", "Nation"])


@lru_cache(maxsize=None)
def _players_cached(season: str) -> pd.DataFrame:
    df = normalize_columns(pd.read_csv(DATA_DIR / f"fbref_clean_{_s(season)}.csv"))
    df = df.merge(_merged_extras(season), on=["Player", "Squad", "Nation"], how="left")
    # fbref_clean has no league column; every squad appears in exactly one team table.
    df["Comp"] = df["Squad"].map(_team_tables_cached(season).set_index("Squad")["Comp"])
    return df[df["Comp"].notna()].reset_index(drop=True)


def load_players(season: str) -> pd.DataFrame:
    """All Big 5 player-season rows, with a normalized 'Comp' column."""
    return _players_cached(season).copy()


def available_seasons() -> List[str]:
    return sorted(p.name[len("fbref_clean_"):-len(".csv")].replace("_", "-")
                  for p in DATA_DIR.glob("fbref_clean_*.csv"))


def team_features_from_players(players: pd.DataFrame) -> pd.DataFrame:
    """Aggregate player rows into one row of per-90 team stats per squad.
    Expects a 'Comp' column; adds league-relative versions of each stat."""
    df = normalize_columns(players.copy())
    if "Squad" not in df.columns or "Min" not in df.columns:
        raise ValueError("Expected 'Squad' and 'Min' columns in player DF.")

    feats = []
    for squad, g in df.groupby("Squad"):
        mins = _num(g["Min"]).fillna(0.0)
        tot_min = float(mins.sum())

        def per90(col):
            total = float(_num(g[col]).fillna(0.0).sum()) if col in g else 0.0
            return total / (tot_min / 90.0) if tot_min > 0 else np.nan

        def mwa(col):
            s = _num(g[col]).fillna(0.0) if col in g else pd.Series(0.0, index=g.index)
            return float((s * mins).sum() / tot_min) if tot_min > 0 else np.nan

        feats.append({
            "Squad": squad,
            "Comp": g["Comp"].dropna().iloc[0] if "Comp" in g and g["Comp"].notna().any() else np.nan,
            "team_minutes": tot_min,
            "gls_per90": per90("Gls"),
            "ast_per90": per90("Ast"),
            "sot_per90": per90("SoT"),
            "sca_per90": per90("SCA"),
            "tklint_per90": per90("Tkl+Int"),
            "blocks_per90": per90("Blocks"),
            "prgp_per90": per90("PrgP"),
            "prgc_per90": per90("PrgC"),
            "prgr_per90": per90("PrgR"),
            "avg_age_mwa": mwa("Age"),
        })
    out = pd.DataFrame(feats)
    league_mean = out.groupby("Comp")[BASES].transform("mean")
    for m in BASES:
        out[f"rel_{m}"] = out[m] - league_mean[m]
    return out


def _expw(arr: np.ndarray, half_life: float = 1.0) -> float:
    mask = np.isfinite(arr)
    if not mask.any():
        return np.nan
    w = 0.5 ** (np.arange(len(arr), dtype=float) / half_life)
    w = w[mask] / w[mask].sum()
    return float((arr[mask] * w).sum())


def _trend(arr: np.ndarray) -> float:
    mask = np.isfinite(arr)
    if mask.sum() < 2:
        return np.nan
    x = np.arange(len(arr), dtype=float)[mask]
    return float(np.polyfit(x, arr[mask], 1)[0])


def aggregate_history(rows: List[dict]) -> dict:
    """rows: the team's per-season feature dicts, most recent first."""
    out = {"history_len": len(rows)}
    for m in HIST_METRICS:
        arr = np.array([r.get(m, np.nan) for r in rows], dtype=float)
        out[f"last1_{m}"] = arr[0] if len(arr) else np.nan
        out[f"expw_{m}"] = _expw(arr) if len(arr) else np.nan
        out[f"trend_{m}"] = _trend(arr) if len(arr) else np.nan
    return out


def league_one_hot(league: str) -> dict:
    return {col: int(normalize_comp(league) == l) for col, l in zip(LEAGUE_FEATURES, LEAGUES)}


def history_seasons_for(target_season: str, available: Iterable[str]) -> List[str]:
    ty = int(target_season.split("-")[0])
    hist = [s for s in available if int(s.split("-")[0]) <= ty - 1]
    return sorted(hist, key=lambda s: int(s.split("-")[0]), reverse=True)


def build_row(team: str, league: str, target_season: str, hist_rows: List[dict], promoted: int) -> dict:
    out = {"Season": target_season, "Squad": team, "Comp": league, "promoted": int(promoted)}
    out.update(aggregate_history(hist_rows))
    out["missing_prev"] = int(not hist_rows)
    out.update(league_one_hot(league))
    return out


# ---------------------------------------------------------------------------
# v3 squad profile (used by the change model): attack, defense, GK and on-pitch impact
# ---------------------------------------------------------------------------
PROFILE_COUNTS = {  # player season total -> team per-90 feature
    "npxG": "npxg", "xAG": "xag", "SCA": "sca", "PrgP": "prgp", "PrgC": "prgc",
    "Tkl+Int": "tklint", "Blocks": "blocks", "Clr": "clr", "Err": "err", "Recov": "recov",
    "AerWon": "aerwon", "AerLost": "aerlost", "PSxG+/-": "gk_psxg_pm",
}
PROFILE_RATES = {"OnOff_xG": "onoff_xg", "Age": "age"}  # minute-weighted averages
PROFILE_FEATURES = list(PROFILE_COUNTS.values()) + list(PROFILE_RATES.values())


def squad_profile(players: pd.DataFrame) -> pd.DataFrame:
    """One row per squad: per-90 team rates for PROFILE_COUNTS and minute-weighted
    averages for PROFILE_RATES."""
    df = normalize_columns(players.copy())
    out = []
    for squad, g in df.groupby("Squad"):
        mins = _num(g["Min"]).fillna(0.0)
        tot = float(mins.sum())
        row = {"Squad": squad}
        for col, name in PROFILE_COUNTS.items():
            total = float(_num(g[col]).fillna(0.0).sum()) if col in g else 0.0
            row[name] = total / (tot / 90.0) if tot > 0 else np.nan
        for col, name in PROFILE_RATES.items():
            v = _num(g[col]) if col in g else pd.Series(np.nan, index=g.index)
            ok = v.notna() & (mins > 0)
            row[name] = float((v[ok] * mins[ok]).sum() / mins[ok].sum()) if ok.any() else np.nan
        out.append(row)
    return pd.DataFrame(out)
