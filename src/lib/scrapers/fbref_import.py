"""Load FBref pages saved from your own browser into the scraper cache, then build CSVs.

FBref serves scripts a Cloudflare browser check, so pages are saved by hand (Cmd+S,
"Webpage, HTML Only" or "Webpage, Complete" both work) and imported here. Each saved
file is matched to the URL it came from (canonical link / og:url / "saved from"
comment), so file names don't matter.

No save shortcut (e.g. Dia, where Cmd+S toggles the sidebar)? Use the clipboard:
run `clip`, then for each page: open it, View Source (Cmd+Option+U), Cmd+A, Cmd+C.
Each copied page is imported as soon as it lands on the clipboard.

  pip install -r requirements.txt                      # scraper dependencies
  python fbref_import.py urls   2017-2018 2018-2019     # every page needed, one per line
  python fbref_import.py import ~/Downloads/fbref       # cache all saved pages found
  python fbref_import.py clip   2017-2018 2018-2019     # import pages as you copy their source
  python fbref_import.py status 2017-2018 2018-2019     # what's still missing
  python fbref_import.py build  2017-2018 2018-2019     # scrape (from cache) + clean -> data/
"""
from __future__ import annotations

import re
import subprocess
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import fbref_http  # noqa: E402
from fbref_player_data import table_types  # noqa: E402
from fbref_team_data import LEAGUES  # noqa: E402


def player_urls(season: str) -> list[str]:
    base = f"https://fbref.com/en/comps/Big5/{season}/"
    return [f"{base}{path}/players/{season}-Big-5-European-Leagues-Stats" for path in table_types.values()]


def team_urls(season: str) -> list[str]:
    return [f"https://fbref.com/en/comps/{cid}/{season}/{season}-{slug}-Stats" for cid, slug, _ in LEAGUES.values()]


def needed_urls(seasons: list[str]) -> list[str]:
    return [u for s in seasons for u in player_urls(s) + team_urls(s)]


def _norm(url: str) -> str:
    url = re.sub(r"^https?://(www\.)?", "", url.strip()).split("#")[0].split("?")[0]
    return url.rstrip("/").lower()


_URL_PATTERNS = [
    r'<link[^>]+rel="canonical"[^>]+href="([^"]+)"',
    r'<link[^>]+href="([^"]+)"[^>]+rel="canonical"',
    r'<meta[^>]+property="og:url"[^>]+content="([^"]+)"',
    r"saved from url=\(\d+\)(\S+)",
]


def source_urls(html: str) -> list[str]:
    head = html[:200_000]
    return [m for p in _URL_PATTERNS for m in re.findall(p, head)]


def looks_like_challenge(html: str) -> bool:
    return "Just a moment..." in html[:5000] or "challenge-platform" in html[:20000]


def import_html(html: str, label: str, known: dict[str, str]) -> str | None:
    """Cache one saved page under the URL it came from; returns that URL, or None if skipped."""
    if looks_like_challenge(html):
        print(f"  SKIP {label}: this is the Cloudflare check page, not the stats page; re-save it once the page loads.")
        return None
    cands = source_urls(html)
    url = next((known[_norm(c)] for c in cands if _norm(c) in known), None)
    if url is None:
        print(f"  SKIP {label}: not a page on the list (found {cands[:1] or 'no source URL'})")
        return None
    fbref_http.cache_put(url, html)
    print(f"  ok   {label} -> {url}")
    return url


def _known() -> dict[str, str]:
    return {_norm(u): u for u in needed_urls(_all_seasons_guess())}


def import_dir(folder: str) -> None:
    known = _known()
    files = sorted(p for ext in ("html", "htm") for p in Path(folder).expanduser().rglob(f"*.{ext}"))
    if not files:
        print(f"No .html files under {folder}")
        return
    ok = sum(import_html(f.read_text(encoding="utf-8", errors="replace"), f.name, known) is not None for f in files)
    print(f"Imported {ok}/{len(files)} files.")


def _clipboard() -> str:
    return subprocess.run(["pbpaste"], capture_output=True).stdout.decode("utf-8", errors="replace")


def clip(seasons: list[str], poll_s: float = 1.0) -> None:
    """Watch the clipboard and import every listed FBref page whose source gets copied."""
    known, needed = _known(), needed_urls(seasons)
    last = _clipboard()  # ignore whatever was already copied
    print(f"Watching the clipboard. For each page: open it, View Source (Cmd+Option+U), Cmd+A, Cmd+C.")
    print(f"{sum(map(fbref_http.is_cached, needed))}/{len(needed)} pages saved so far. Ctrl+C to stop.", flush=True)
    try:
        while True:
            time.sleep(poll_s)
            cur = _clipboard()
            if cur == last:
                continue
            last = cur
            if "<html" not in cur[:5000].lower():
                print("  (clipboard changed, but it isn't page source; copy from the View Source tab)", flush=True)
                continue
            if import_html(cur, "clipboard", known):
                done = sum(map(fbref_http.is_cached, needed))
                print(f"  {done}/{len(needed)} pages saved", flush=True)
                if done == len(needed):
                    print("All pages saved.")
                    return
    except KeyboardInterrupt:
        print()


def _all_seasons_guess() -> list[str]:
    return [f"{y}-{y + 1}" for y in range(2010, 2030)]


def status(seasons: list[str]) -> list[str]:
    missing = [u for u in needed_urls(seasons) if not fbref_http.is_cached(u)]
    total = len(needed_urls(seasons))
    print(f"{total - len(missing)}/{total} pages saved.")
    for u in missing:
        print(f"  missing  {u}")
    return missing


def build(seasons: list[str]) -> None:
    if status(seasons):
        sys.exit("Save the missing pages first.")
    from fbref_player_data import collect_season_player_stats
    from fbref_team_data import scrape_league_season

    data = HERE.parent / "data"
    for s in seasons:
        collect_season_player_stats(s)
        for league in LEAGUES:
            scrape_league_season(league, s)
    py = sys.executable
    subprocess.run([py, str(HERE / "clean_player_data.py"), *seasons], check=True, cwd=HERE)
    for s in seasons:
        tag = s.replace("-", "_")
        subprocess.run([py, str(HERE / "clean_team_data.py"), "--glob", str(data / f"*_{tag}_team_merged.csv"),
                        "--out-dir", str(data)], check=True, cwd=HERE)


if __name__ == "__main__":
    if len(sys.argv) < 3:
        sys.exit(__doc__)
    cmd, args = sys.argv[1], sys.argv[2:]
    if cmd == "urls":
        print("\n".join(needed_urls(args)))
    elif cmd == "import":
        import_dir(args[0])
    elif cmd == "clip":
        clip(args)
    elif cmd == "status":
        status(args)
    elif cmd == "build":
        build(args)
    else:
        sys.exit(__doc__)
