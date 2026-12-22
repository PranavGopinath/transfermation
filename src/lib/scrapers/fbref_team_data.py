# Scrapes TEAM ("Squad ...") tables from a league's season overview page, e.g.
# https://fbref.com/en/comps/9/<SEASON>/<SEASON>-Premier-League-Stats
# Usage: python fbref_team_data.py <league> <season> [<season> ...]

import os
from io import StringIO
from typing import Dict, List, Optional, Tuple

import pandas as pd
from bs4 import BeautifulSoup, Comment

try:
    from .fbref_http import fetch
except ImportError:  # run as a script from this directory
    from fbref_http import fetch

# file prefix -> (FBref comp id, FBref URL slug, competition name)
LEAGUES = {
    "pl":         (9,  "Premier-League", "Premier League"),
    "la-liga":    (12, "La-Liga",        "La Liga"),
    "serie-a":    (11, "Serie-A",        "Serie A"),
    "bundesliga": (20, "Bundesliga",     "Bundesliga"),
    "ligue-1":    (13, "Ligue-1",        "Ligue 1"),
}
OUT_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "data")


def _flatten_columns(df: pd.DataFrame) -> pd.DataFrame:
    if isinstance(df.columns, pd.MultiIndex):
        df.columns = [c[-1] if isinstance(c, tuple) else c for c in df.columns.values]
    df.columns = [str(c).strip() for c in df.columns]
    return df

def _clean_body(df: pd.DataFrame) -> pd.DataFrame:
    if "Rk" in df.columns:
        df = df[df["Rk"].astype(str).str.lower() != "rk"]
    for k in ["Player", "Squad", "Comp", "Team", "Club"]:
        if k in df.columns:
            df[k] = df[k].astype(str).str.strip()
    rename_map = {}
    if "Squad" not in df.columns:
        if "Team" in df.columns: rename_map["Team"] = "Squad"
        if "Club" in df.columns: rename_map["Club"] = "Squad"
    if "Comp" not in df.columns:
        if "Competition" in df.columns: rename_map["Competition"] = "Comp"
        if "League" in df.columns: rename_map["League"] = "Comp"
    if rename_map:
        df = df.rename(columns=rename_map)
    df = df.dropna(how="all")
    if "Squad" in df.columns:
        df = df.dropna(subset=["Squad"])
    return df

TARGET_SECTIONS: Dict[str, List[str]] = {
    "Squad Standard Stats":       ["Squad","MP","GF","GA","Pts","xG","xGA"],
    "Squad Goalkeeping":          ["Squad","GA","SoTA","Saves","Save%"],
    "Squad Advanced Goalkeeping": ["Squad","PSxG","PSxG/SoT","PSxG+/-"],
    "Squad Shooting":             ["Squad","Sh","SoT","SoT%","Sh/90"],
    "Squad Passing":              ["Squad","Cmp","Att","Cmp%","TotDist"],
    "Squad Pass Types":           ["Squad","KP","1/3","PPA","CrsPA"],
    "Squad Goal and Shot Creation":["Squad","SCA","GCA","SCA90","GCA90"],
    "Squad Defensive Actions":    ["Squad","Tkl","Int","Clr","Err"],
    "Squad Possession":           ["Squad","Touches","Drib","Carries"],
    "Squad Playing Time":         ["Squad","Min","90s","Starts","Compl"],
    "Squad Miscellaneous Stats":  ["Squad","CrdY","CrdR","Fls","Fld","Off"],
    "League Table / Standings":   ["Squad","W","D","L","Pts"],
}

def _score_match(cols: List[str], wanted: List[str]) -> int:
    cset = set(c.strip() for c in cols)
    wset = set(wanted)
    return len(cset.intersection(wset))

def _label_table(df: pd.DataFrame) -> Optional[str]:
    cols = [str(c) for c in df.columns]
    best_name, best_score = None, -1
    for name, sig in TARGET_SECTIONS.items():
        s = _score_match(cols, sig)
        if s > best_score:
            best_name, best_score = name, s
    return best_name if best_score >= 2 and "Squad" in df.columns else None

def _extract_all_tables_from_overview(html: str) -> List[pd.DataFrame]:
    soup = BeautifulSoup(html, "html.parser")
    frames: List[pd.DataFrame] = []

    def try_tables(tables_iter):
        for t in tables_iter:
            try:
                df = pd.read_html(StringIO(str(t)))[0]
                df = _clean_body(_flatten_columns(df))
                if "Squad" in df.columns or ("W" in df.columns and "Pts" in df.columns):
                    frames.append(df)
            except Exception:
                pass

    try_tables(soup.find_all("table"))
    for c in soup.find_all(string=lambda x: isinstance(x, Comment)):
        try:
            sub = BeautifulSoup(c, "html.parser")
            try_tables(sub.find_all("table"))
        except Exception:
            pass
    return frames

def scrape_team_overview_tables(league: str, season: str) -> Dict[str, pd.DataFrame]:
    comp_id, slug, _ = LEAGUES[league]
    url = f"https://fbref.com/en/comps/{comp_id}/{season}/{season}-{slug}-Stats"
    html = fetch(url)  # rate limited + cached; raises RateLimited on 429

    tables = _extract_all_tables_from_overview(html)

    labeled: Dict[str, pd.DataFrame] = {}
    for df in tables:
        name = _label_table(df)
        if not name:
            continue
        if name not in labeled:
            labeled[name] = df

    if "League Table / Standings" not in labeled:
        for df in tables:
            cols = set(df.columns)
            if {"Squad","W","D","L","Pts"}.issubset(cols):
                labeled["League Table / Standings"] = df
                break

    return labeled


def merge_squad_sections_to_wide(sections: Dict[str, pd.DataFrame], season: str, comp_name: str) -> pd.DataFrame:
    """
    Merge all 'Squad …' tables into one wide team frame and attach Pts from standings.
    """
    squad_keys = [k for k in sections.keys() if k.startswith("Squad ")]
    if not squad_keys:
        raise RuntimeError("No 'Squad …' tables found to merge.")

    start_key = "Squad Standard Stats" if "Squad Standard Stats" in squad_keys else squad_keys[0]
    wide = sections[start_key].copy()

    wide = wide[wide["Squad"].astype(str).str.len() > 0]
    wide = wide.drop_duplicates(subset=["Squad"])

    for k in squad_keys:
        if k == start_key:
            continue
        df = sections[k].copy()
        if "Squad" not in df.columns:
            continue
        df = df[df["Squad"].astype(str).str.len() > 0]
        df = df.drop_duplicates(subset=["Squad"])

        dup_cols = set(wide.columns).intersection(set(df.columns)) - {"Squad"}
        df = df.drop(columns=list(dup_cols), errors="ignore")

        tag = k.replace("Squad ", "").replace(" ", "").lower()
        wide = pd.merge(wide, df, on="Squad", how="left", suffixes=("", f"_{tag}"))

    if "League Table / Standings" in sections:
        st = sections["League Table / Standings"]
        if {"Squad", "Pts"}.issubset(st.columns):
            st2 = st[["Squad", "Pts"]].drop_duplicates(subset=["Squad"])
            if "Pts" in wide.columns:
                wide = wide.drop(columns=["Pts"])
            wide = pd.merge(wide, st2, on="Squad", how="left")

    wide["Season"] = season
    wide["Comp"] = comp_name

    wide.columns = [str(c).strip() for c in wide.columns]
    return wide


def scrape_league_season(league: str, season: str) -> str:
    """Scrape one league-season and write <league>_<season>_team_merged.csv; returns the path."""
    sections = scrape_team_overview_tables(league, season)
    if not sections:
        raise RuntimeError(f"No team sections found for {league} {season}")
    wide = merge_squad_sections_to_wide(sections, season, LEAGUES[league][2])
    os.makedirs(OUT_DIR, exist_ok=True)
    out = os.path.join(OUT_DIR, f"{league}_{season.replace('-', '_')}_team_merged.csv")
    wide.to_csv(out, index=False)
    print(f"Saved merged team dataset: {out}")
    return out


if __name__ == "__main__":
    import sys
    league, *seasons = sys.argv[1:] or ["pl", "2024-2025"]
    for season in seasons:
        scrape_league_season(league, season)
