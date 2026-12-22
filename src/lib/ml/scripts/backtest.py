"""Backtest the transfer simulator against real squad changes.

For each club present in consecutive seasons (prev -> t), feed its actual
departures and Big 5 arrivals through the simulator and compare the predicted
points change with what happened. The model for window t is retrained on target
seasons before t only, so no club is scored by a model that saw its outcome.

Outputs (src/lib/ml/v2/big5/backtest/):
  clubs.csv     one row per club-window
  summary.json  headline metrics, pooled and per window

Run:  PYTHONPATH=. python src/lib/ml/scripts/backtest.py
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parents[4]
sys.path.insert(0, str(ROOT))
from src.lib.ml import features as F  # noqa: E402
from src.lib.ml.inference import simulator as sim  # noqa: E402
from src.lib.ml.scripts import v2  # noqa: E402

OUT_DIR = ROOT / "src/lib/ml/v2/big5/backtest"
# Every consecutive (prev, t) pair whose model has at least one earlier target season to train on.
WINDOWS = [(v2.TARGET_SEASONS[i - 1], v2.TARGET_SEASONS[i]) for i in range(1, len(v2.TARGET_SEASONS))]
N_BOOT = 2000
RNG = np.random.default_rng(42)


# ---------------------------------------------------------------------------
# Who moved
# ---------------------------------------------------------------------------
def _ident(df: pd.DataFrame) -> pd.Series:
    return df["Player"].astype(str) + "|" + df["Nation"].fillna("").astype(str)


def _season_line(rows: pd.DataFrame) -> pd.Series:
    """Collapse a player's rows (one per club if he moved mid-season) into one."""
    line = rows.iloc[0].copy()
    cols = [c for c in sim.COUNT_COLS if c in rows.columns]
    line[cols] = rows[cols].apply(pd.to_numeric, errors="coerce").sum()
    return line


def squad_changes(club: str, prev: str, t: str) -> dict:
    p_prev, p_t = F.load_players(prev), F.load_players(t)
    p_prev = p_prev.assign(_id=_ident(p_prev))
    p_t = p_t.assign(_id=_ident(p_t))

    at_club_prev = p_prev[p_prev["Squad"] == club]
    at_club_t = p_t[p_t["Squad"] == club]
    ids_prev, ids_t = set(at_club_prev["_id"]), set(at_club_t["_id"])

    departures = at_club_prev[~at_club_prev["_id"].isin(ids_t)]
    outgoing = departures.groupby("Player")["Min"].sum().to_dict()

    incoming, arrivals_seen, arrivals_unseen = [], [], []
    seen_min = unseen_min = 0.0
    for pid, rows_t in at_club_t[~at_club_t["_id"].isin(ids_prev)].groupby("_id"):
        mins_t = float(pd.to_numeric(rows_t["Min"], errors="coerce").fillna(0).sum())
        src = p_prev[p_prev["_id"] == pid]
        # Guard against namesakes: the same player is ~1 year older (FBref ages are
        # at season start, so allow 0-2).
        age_t = pd.to_numeric(rows_t["Age"], errors="coerce").iloc[0]
        if not src.empty and pd.notna(age_t):
            gap = age_t - pd.to_numeric(src["Age"], errors="coerce")
            src = src[gap.between(0, 2) | gap.isna()]
        name = rows_t["Player"].iloc[0]
        if src.empty or pd.to_numeric(src["Min"], errors="coerce").fillna(0).sum() <= 0:
            unseen_min += mins_t
            arrivals_unseen.append(name)
        else:
            seen_min += mins_t
            arrivals_seen.append(name)
            incoming.append((_season_line(src), mins_t))  # prev-season rates, actual t minutes

    team_min_t = float(pd.to_numeric(at_club_t["Min"], errors="coerce").fillna(0).sum())
    arrival_min = seen_min + unseen_min
    return dict(
        incoming=incoming,
        outgoing=outgoing,
        n_out=len(outgoing),
        n_in_seen=len(arrivals_seen),
        n_in_unseen=len(arrivals_unseen),
        departure_min=float(departures["Min"].sum()),
        arrival_min_seen=seen_min,
        arrival_min_unseen=unseen_min,
        # Share of the new season's arrival minutes we could model (1.0 if no arrivals).
        coverage=seen_min / arrival_min if arrival_min > 0 else 1.0,
        turnover_share=arrival_min / team_min_t if team_min_t > 0 else np.nan,
        arrivals_seen="; ".join(arrivals_seen),
        arrivals_unseen="; ".join(arrivals_unseen),
        departures="; ".join(outgoing),
    )


# ---------------------------------------------------------------------------
# Scoring
# ---------------------------------------------------------------------------
def fit_model_before(data: pd.DataFrame, t: str):
    meta = json.loads((ROOT / "src/lib/ml/v2/big5/metadata.json").read_text())
    tr = data[data["Season"].map(lambda s: int(s[:4])) < int(t[:4])]
    pipe = v2.make_pipeline(meta["model"], v2.FEATURE_SETS[meta["feature_set"]])
    return pipe.fit(tr, tr["ppg"]), len(tr)


def run_window(data: pd.DataFrame, prev: str, t: str) -> pd.DataFrame:
    pipe, n_train = fit_model_before(data, t)
    print(f"[{prev} -> {t}] model trained on {n_train} team-seasons before {t}")

    tables_prev = F.load_team_tables(prev).set_index("Squad")
    tables_t = F.load_team_tables(t).set_index("Squad")
    clubs = sorted(set(tables_prev.index) & set(tables_t.index))
    p_t = F.load_players(t)

    rows = []
    for club in clubs:
        ch = squad_changes(club, prev, t)
        prev_players = F.load_players(prev)
        team_prev = prev_players[prev_players["Squad"] == club]
        mp = float(tables_t.loc[club, "MP"])

        X_base = sim._build_feature_vector(club, t)
        swapped = sim.apply_squad_changes(team_prev, ch["incoming"], ch["outgoing"])
        X_with = sim._build_feature_vector(club, t, swapped_prev=swapped)
        # Ceiling: the club's actual season-t squad stats in place of last season's.
        X_oracle = sim._build_feature_vector(club, t, swapped_prev=p_t[p_t["Squad"] == club])

        base, with_, oracle = (float(pipe.predict(X)[0]) * mp for X in (X_base, X_with, X_oracle))
        rows.append(dict(
            window=f"{prev}->{t}", club=club, league=tables_t.loc[club, "Comp"], MP=mp,
            points_prev=float(tables_prev.loc[club, "Pts"]), actual=float(tables_t.loc[club, "Pts"]),
            base=base, with_transfers=with_, oracle=oracle,
            **{k: v for k, v in ch.items() if k not in ("incoming", "outgoing")},
        ))
    return pd.DataFrame(rows)


def _slope(x: np.ndarray, y: np.ndarray) -> float:
    x = x - x.mean()
    return float((x * (y - y.mean())).sum() / (x ** 2).sum()) if (x ** 2).sum() > 0 else np.nan


def summarize(df: pd.DataFrame) -> dict:
    pred_delta = (df["with_transfers"] - df["base"]).to_numpy()
    resid = (df["actual"] - df["base"]).to_numpy()
    n = len(df)
    boots = []
    for _ in range(N_BOOT):
        i = RNG.integers(0, n, n)
        boots.append(_slope(pred_delta[i], resid[i]))
    moved = np.abs(pred_delta) > 0.5
    return dict(
        n_clubs=n,
        mae_base=float(np.abs(resid).mean()),
        mae_with_transfers=float(np.abs(df["actual"] - df["with_transfers"]).mean()),
        mae_oracle=float(np.abs(df["actual"] - df["oracle"]).mean()),
        # Regress actual-base on predicted delta: 1 = right size, 0 = no signal.
        slope=_slope(pred_delta, resid),
        slope_ci95=[float(np.nanpercentile(boots, 2.5)), float(np.nanpercentile(boots, 97.5))],
        corr=float(np.corrcoef(pred_delta, resid)[0, 1]),
        sign_agreement=float((np.sign(pred_delta[moved]) == np.sign(resid[moved])).mean()) if moved.any() else np.nan,
        mean_abs_pred_delta=float(np.abs(pred_delta).mean()),
        mean_abs_actual_change_vs_base=float(np.abs(resid).mean()),
    )


def main():
    data = v2.build_dataset()
    clubs = pd.concat([run_window(data, prev, t) for prev, t in WINDOWS], ignore_index=True)

    clubs["coverage_band"] = pd.cut(clubs["coverage"], [-0.01, 0.5, 0.8, 1.0], labels=["<50%", "50-80%", ">80%"])
    summary = {
        "pooled": summarize(clubs),
        "by_window": {w: summarize(g) for w, g in clubs.groupby("window")},
        "by_coverage": {str(b): summarize(g) for b, g in clubs.groupby("coverage_band", observed=True) if len(g) >= 10},
        "notes": [
            "Arrivals use prev-season per-90 rates and their ACTUAL season-t minutes (optimistic vs. app use).",
            "Arrivals with no Big 5 minutes last season are not modeled; see coverage.",
            "Per-window models are trained only on seasons before the window's target.",
        ],
    }

    OUT_DIR.mkdir(parents=True, exist_ok=True)
    clubs.to_csv(OUT_DIR / "clubs.csv", index=False)
    (OUT_DIR / "summary.json").write_text(json.dumps(summary, indent=2))
    print(json.dumps(summary, indent=2))


if __name__ == "__main__":
    main()
