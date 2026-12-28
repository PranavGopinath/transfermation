"""v2: one model across the Big 5 leagues, league-aware.

Changes from v1:
- Teams carry their real league (v1's team files labeled every club "Premier League",
  so v1 silently trained on all five leagues with no way to tell them apart).
- Target is points per game, so 34-game leagues (Bundesliga, Ligue 1 since 2023-24)
  are comparable to 38-game ones. Predictions are converted back to points with the
  league's number of matches.
- Adds a league one-hot and league-relative stats (team stat minus its league-season
  average); CV picks which feature set to keep.
"""
from __future__ import annotations

import json
import math
import sys
from pathlib import Path

import joblib
import numpy as np
import pandas as pd
from scipy.stats import spearmanr
from sklearn.compose import ColumnTransformer
from sklearn.impute import SimpleImputer
from sklearn.linear_model import Ridge
from sklearn.metrics import mean_absolute_error, mean_squared_error
from sklearn.pipeline import Pipeline
from sklearn.preprocessing import StandardScaler
from xgboost import XGBRegressor

ROOT = Path(__file__).resolve().parents[4]
sys.path.insert(0, str(ROOT))
from src.lib.ml import features as F  # noqa: E402

MODELS_DIR = ROOT / "src/lib/ml/v2/big5"

# Seasons come from the data on disk, so adding a season's CSVs is enough to retrain on it.
# Each target season t is predicted from seasons before t; the latest season is held out
# as the test set, and CV is an expanding window over the target seasons before it.
SEASONS = F.available_seasons()
FEATURE_SEASONS = SEASONS[:-1]
TARGET_SEASONS = SEASONS[1:]
TEST_SEASON = TARGET_SEASONS[-1]
N_BOOT = 200         # bootstrap refits used for the transfer-delta range
INTERVAL = (10, 90)  # percentiles reported, i.e. an 80% range
CV_FOLDS = [dict(train=TARGET_SEASONS[:i], val=TARGET_SEASONS[i]) for i in range(1, len(TARGET_SEASONS) - 1)]
RANDOM_SEED = 42

FEATURE_SETS = {
    "raw": F.RAW_FEATURES,
    "rel": F.REL_FEATURES,
    "raw+rel": F.RAW_FEATURES + F.REL_FEATURES,
}


def build_dataset() -> pd.DataFrame:
    team_feats = {}
    for s in FEATURE_SEASONS:
        team_feats[s] = F.team_features_from_players(F.load_players(s)).set_index("Squad")

    rows = []
    for t in TARGET_SEASONS:
        hist = [s for s in F.history_seasons_for(t, FEATURE_SEASONS) if s in team_feats]
        prev_teams = set(team_feats[hist[0]].index)
        for _, r in F.load_team_tables(t).iterrows():
            hist_rows = [team_feats[s].loc[r.Squad].to_dict() for s in hist if r.Squad in team_feats[s].index]
            row = F.build_row(r.Squad, r.Comp, t, hist_rows, promoted=r.Squad not in prev_teams)
            row.update(MP=float(r.MP), points=float(r.Pts), ppg=float(r.Pts) / float(r.MP))
            rows.append(row)
    return pd.DataFrame(rows)


def make_pipeline(model: str, value_features: list[str]) -> Pipeline:
    num = value_features + F.CONTEXT_FEATURES + F.LEAGUE_FEATURES
    if model == "ridge":
        num_tf = Pipeline([("imp", SimpleImputer(strategy="median")), ("scaler", StandardScaler())])
        est = Ridge(alpha=3.0, random_state=RANDOM_SEED)
    else:
        num_tf = SimpleImputer(strategy="median")
        est = XGBRegressor(
            n_estimators=400, max_depth=4, learning_rate=0.07, subsample=0.9,
            colsample_bytree=0.8, reg_lambda=1.0, random_state=RANDOM_SEED, n_jobs=4, tree_method="hist",
        )
    prep = ColumnTransformer([
        ("num", num_tf, num),
        ("trend", SimpleImputer(strategy="constant", fill_value=0.0, keep_empty_features=True), F.TREND_FEATURES),
    ], remainder="drop")
    return Pipeline([("prep", prep), ("mdl", est)])


def metrics(points_true, points_pred) -> dict:
    return dict(
        mae=mean_absolute_error(points_true, points_pred),
        rmse=math.sqrt(mean_squared_error(points_true, points_pred)),
        spearman=spearmanr(points_true, points_pred).statistic,
    )


def within_league_spearman(df: pd.DataFrame, pred_col: str) -> float:
    return float(np.mean([spearmanr(g["points"], g[pred_col]).statistic for _, g in df.groupby("Comp")]))


def bootstrap_models(tr: pd.DataFrame, model: str, features: list[str]) -> list[Pipeline]:
    """Refit the model on clubs resampled with replacement. Resampling whole clubs (all of a
    club's seasons together) respects that a club's seasons are correlated. The spread of a
    transfer's predicted delta across these refits is the model's uncertainty about it."""
    rng = np.random.default_rng(RANDOM_SEED)
    by_club = {c: g for c, g in tr.groupby("Squad")}
    clubs = list(by_club)
    models = []
    for _ in range(N_BOOT):
        sample = pd.concat([by_club[c] for c in rng.choice(clubs, size=len(clubs))], ignore_index=True)
        models.append(make_pipeline(model, features).fit(sample, sample.ppg))
    return models


def main():
    data = build_dataset()
    candidates = [(m, fs) for m in ("ridge", "xgb") for fs in FEATURE_SETS]

    cv = []
    for fold in CV_FOLDS:
        tr = data[data.Season.isin(fold["train"])]
        va = data[data.Season == fold["val"]].copy()
        for model, fs in candidates:
            pipe = make_pipeline(model, FEATURE_SETS[fs]).fit(tr, tr.ppg)
            va["pred"] = pipe.predict(va) * va.MP
            m = metrics(va.points, va.pred) | {"within_league_spearman": within_league_spearman(va, "pred")}
            cv.append({"model": model, "features": fs, "fold": fold["val"], **m})
            print(f"[CV {fold['val']}] {model:5s} {fs:8s} MAE={m['mae']:.2f} RMSE={m['rmse']:.2f} "
                  f"ρ={m['spearman']:.3f} ρ_league={m['within_league_spearman']:.3f}")
    cv = pd.DataFrame(cv)
    best = cv.groupby(["model", "features"])["mae"].mean().idxmin()
    print(f"\nBest by CV MAE: {best}")

    tr, te = data[data.Season != TEST_SEASON], data[data.Season == TEST_SEASON].copy()
    pipe = make_pipeline(best[0], FEATURE_SETS[best[1]]).fit(tr, tr.ppg)
    te["pred_ppg"] = pipe.predict(te)
    te["pred"] = te.pred_ppg * te.MP
    m = metrics(te.points, te.pred) | {"within_league_spearman": within_league_spearman(te, "pred")}
    per_league = {c: mean_absolute_error(g.points, g.pred) for c, g in te.groupby("Comp")}
    print(f"[TEST {TEST_SEASON}] MAE={m['mae']:.2f} RMSE={m['rmse']:.2f} ρ={m['spearman']:.3f} "
          f"ρ_league={m['within_league_spearman']:.3f}")
    print("  per-league MAE:", {k: round(v, 2) for k, v in per_league.items()})

    # How far real season totals land from the prediction, per game so it scales to any league.
    resid_ppg = (te.points - te.pred) / te.MP
    resid_q = [float(np.percentile(resid_ppg, q)) for q in INTERVAL]
    print(f"  {INTERVAL[1] - INTERVAL[0]}% of test seasons within {resid_q[0] * 38:+.1f} / {resid_q[1] * 38:+.1f} "
          f"points (38 games) of the prediction")

    MODELS_DIR.mkdir(parents=True, exist_ok=True)
    joblib.dump(pipe, MODELS_DIR / "pipeline.joblib")
    joblib.dump(bootstrap_models(tr, best[0], FEATURE_SETS[best[1]]), MODELS_DIR / "bootstrap.joblib", compress=3)
    cv.to_csv(MODELS_DIR / "cv_results.csv", index=False)
    (te[["Squad", "Comp", "Season", "MP", "points", "pred"]]
     .rename(columns={"points": "actual"})
     .sort_values(["Comp", "actual"], ascending=[True, False])
     .to_csv(MODELS_DIR / f"pred_vs_actual_{TEST_SEASON}.csv", index=False))
    (MODELS_DIR / "metadata.json").write_text(json.dumps({
        "model": best[0],
        "feature_set": best[1],
        "target": "points_per_game",
        "leagues": F.LEAGUES,
        "cv_folds": CV_FOLDS,
        "test_season": TEST_SEASON,
        "metrics": {f"test_{k}": float(v) for k, v in m.items()},
        "test_mae_by_league": per_league,
        "interval_percentiles": list(INTERVAL),
        "test_residual_ppg_quantiles": resid_q,
        "n_bootstrap": N_BOOT,
    }, indent=2))
    print(f"Saved artifacts in {MODELS_DIR}")


if __name__ == "__main__":
    main()
