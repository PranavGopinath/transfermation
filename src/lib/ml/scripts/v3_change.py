"""v3: transfer-change model.

Step 1 (learned): predict the change in a club's xGD per game from one season to the
next, from how its real transfers changed the squad's stat profile.
Step 2 (fixed): convert xGD per game to points per game with a per-league rate fit
on league tables (ppg ~ xGD/game).

Each row is a club present in two consecutive Big 5 seasons. Transfer features are
built with the same squad-editing code the app uses (simulator.apply_squad_changes):
  delta_<stat> = profile(prev squad after real transfers) - profile(prev squad)
using arrivals' previous-season rates and their actual new-season minutes.

Evaluation: leave-one-window-out. The "full" model must beat an identical "base"
model that has no transfer features.

Run:  PYTHONPATH=. python src/lib/ml/scripts/v3_change.py
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import joblib
import numpy as np
import pandas as pd
from sklearn.impute import SimpleImputer
from sklearn.linear_model import RidgeCV
from sklearn.pipeline import Pipeline
from sklearn.preprocessing import StandardScaler

ROOT = Path(__file__).resolve().parents[4]
sys.path.insert(0, str(ROOT))
from src.lib.ml import features as F  # noqa: E402
from src.lib.ml.inference import simulator as sim  # noqa: E402
from src.lib.ml.scripts.backtest import squad_changes  # noqa: E402

OUT_DIR = ROOT / "src/lib/ml/v3/change"
ALPHAS = np.logspace(-1, 3, 25)
N_BOOT = 2000
RNG = np.random.default_rng(42)

DELTA_FEATURES = [f"d_{f}" for f in F.PROFILE_FEATURES]
BASE_FEATURES = ["prev_xgd_pg", "prev_age", "unseen_arrival_share", "departure_share"] + F.LEAGUE_FEATURES


# ---------------------------------------------------------------------------
# Step 2: xGD -> points exchange rate
# ---------------------------------------------------------------------------
def fit_points_rates() -> dict:
    d = pd.concat([F.load_team_tables(s) for s in F.available_seasons()], ignore_index=True)
    d["ppg"], d["xgd_pg"] = d.Pts / d.MP, d.xGD / d.MP
    rates = {}
    for comp, g in [("_pooled", d)] + list(d.groupby("Comp")):
        slope, intercept = np.polyfit(g.xgd_pg, g.ppg, 1)
        rates[comp] = dict(points_per_xgd=float(slope), intercept=float(intercept),
                           r2=float(np.corrcoef(g.xgd_pg, g.ppg)[0, 1] ** 2), n=len(g))
    return rates


# ---------------------------------------------------------------------------
# Dataset
# ---------------------------------------------------------------------------
def build_dataset() -> pd.DataFrame:
    seasons = F.available_seasons()
    rows = []
    for prev, t in zip(seasons, seasons[1:]):
        tp, tt = F.load_team_tables(prev).set_index("Squad"), F.load_team_tables(t).set_index("Squad")
        players_prev = F.load_players(prev)
        for club in sorted(set(tp.index) & set(tt.index)):
            ch = squad_changes(club, prev, t)
            squad = players_prev[players_prev["Squad"] == club]
            before = F.squad_profile(squad).iloc[0]
            after = F.squad_profile(sim.apply_squad_changes(squad, ch["incoming"], ch["outgoing"])).iloc[0]
            team_min = float(pd.to_numeric(squad["Min"], errors="coerce").fillna(0).sum())
            row = dict(
                window=f"{prev}->{t}", club=club, league=tt.loc[club, "Comp"], MP=float(tt.loc[club, "MP"]),
                prev_xgd_pg=tp.loc[club, "xGD"] / tp.loc[club, "MP"],
                prev_age=before["age"],
                unseen_arrival_share=ch["arrival_min_unseen"] / team_min,
                departure_share=ch["departure_min"] / team_min,
                d_xgd_pg=tt.loc[club, "xGD"] / tt.loc[club, "MP"] - tp.loc[club, "xGD"] / tp.loc[club, "MP"],
                d_ppg=tt.loc[club, "Pts"] / tt.loc[club, "MP"] - tp.loc[club, "Pts"] / tp.loc[club, "MP"],
                coverage=ch["coverage"], arrivals_seen=ch["arrivals_seen"], departures=ch["departures"],
            )
            row.update(F.league_one_hot(row["league"]))
            row.update({f"d_{f}": after[f] - before[f] for f in F.PROFILE_FEATURES})
            rows.append(row)
        print(f"built {prev}->{t}")
    return pd.DataFrame(rows)


def make_model() -> Pipeline:
    return Pipeline([
        ("imp", SimpleImputer(strategy="median")),
        ("sc", StandardScaler()),
        ("mdl", RidgeCV(alphas=ALPHAS)),  # alpha picked by leave-one-out within the training folds
    ])


# ---------------------------------------------------------------------------
# Evaluation
# ---------------------------------------------------------------------------
def _slope(x, y):
    x = x - x.mean()
    return float((x * (y - y.mean())).sum() / (x ** 2).sum())


def evaluate(data: pd.DataFrame, rates: dict) -> tuple[pd.DataFrame, dict]:
    data = data.copy()
    full_cols = BASE_FEATURES + DELTA_FEATURES
    for w in data.window.unique():
        tr, te = data.window != w, data.window == w
        base = make_model().fit(data.loc[tr, BASE_FEATURES], data.loc[tr, "d_xgd_pg"])
        full = make_model().fit(data.loc[tr, full_cols], data.loc[tr, "d_xgd_pg"])
        data.loc[te, "pred_base"] = base.predict(data.loc[te, BASE_FEATURES])
        data.loc[te, "pred_full"] = full.predict(data.loc[te, full_cols])
        no_transfer = data.loc[te, full_cols].copy()
        no_transfer[DELTA_FEATURES] = 0.0
        # The part of the full model's prediction that comes from the transfers.
        data.loc[te, "transfer_effect"] = data.loc[te, "pred_full"] - full.predict(no_transfer)

    rate = data.league.map(lambda l: rates[l]["points_per_xgd"])
    for c in ("pred_base", "pred_full", "transfer_effect"):
        data[c.replace("pred", "pts").replace("transfer_effect", "pts_transfer_effect")] = data[c] * rate * data.MP
    data["actual_d_pts"] = data.d_ppg * data.MP

    def block(df):
        x, y = df.transfer_effect.to_numpy(), (df.d_xgd_pg - df.pred_base).to_numpy()
        boots = [_slope(x[i], y[i]) for i in (RNG.integers(0, len(df), len(df)) for _ in range(N_BOOT))]
        moved = np.abs(df.pts_transfer_effect) > 0.5
        return dict(
            n=len(df),
            xgd_mae_base=float((df.d_xgd_pg - df.pred_base).abs().mean()),
            xgd_mae_full=float((df.d_xgd_pg - df.pred_full).abs().mean()),
            pts_mae_base=float((df.actual_d_pts - df.pts_base).abs().mean()),
            pts_mae_full=float((df.actual_d_pts - df.pts_full).abs().mean()),
            slope=_slope(x, y),
            slope_ci95=[float(np.percentile(boots, 2.5)), float(np.percentile(boots, 97.5))],
            corr=float(np.corrcoef(x, y)[0, 1]),
            sign_agreement=float((np.sign(x[moved]) == np.sign(y[moved])).mean()),
            mean_abs_transfer_effect_pts=float(df.pts_transfer_effect.abs().mean()),
        )

    summary = {"pooled": block(data), "by_window": {w: block(g) for w, g in data.groupby("window")}}
    return data, summary


def main():
    rates = fit_points_rates()
    print("xGD -> points rates:", {k: round(v["points_per_xgd"], 2) for k, v in rates.items()})
    data = build_dataset()
    print(f"{len(data)} club-windows")

    scored, summary = evaluate(data, rates)
    print(json.dumps(summary, indent=2))

    # Final model on all windows, plus readable coefficients (per 1 SD of each feature).
    full_cols = BASE_FEATURES + DELTA_FEATURES
    final = make_model().fit(data[full_cols], data["d_xgd_pg"])
    coefs = pd.Series(final.named_steps["mdl"].coef_, index=full_cols).sort_values(key=abs, ascending=False)
    print(f"\nalpha={final.named_steps['mdl'].alpha_:.2f}; coefficients (xGD/game per 1 SD):")
    print(coefs.round(4).to_string())

    OUT_DIR.mkdir(parents=True, exist_ok=True)
    joblib.dump(final, OUT_DIR / "pipeline.joblib")
    scored.to_csv(OUT_DIR / "backtest_clubs.csv", index=False)
    (OUT_DIR / "metadata.json").write_text(json.dumps({
        "target": "change in xGD per game (season t minus t-1)",
        "base_features": BASE_FEATURES,
        "delta_features": DELTA_FEATURES,
        "alpha": float(final.named_steps["mdl"].alpha_),
        "points_rates": rates,
        "backtest": summary,
        "coefficients_per_sd": coefs.to_dict(),
    }, indent=2))
    print(f"Saved artifacts in {OUT_DIR}")


if __name__ == "__main__":
    main()
