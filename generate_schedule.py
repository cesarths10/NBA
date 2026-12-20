"""Standalone utility to scrape NBA team schedules from RealGM using Cloudflare-resilient adaptive parsing."""

import argparse
import re
import time
from typing import Optional

import pandas as pd
from bs4 import BeautifulSoup

from realgm_client import (
    BASE_URL,
    RealGMClient,
    extract_table_headers,
    get_cell_by_aliases,
    iter_table_body_rows,
    normalize_header_key,
    parse_flexible_dates,
    resolve_url,
    row_cells_to_map,
)

# Master list of all 30 NBA team URL slug references on RealGM
DEFAULT_TEAM_REFS = [
    "Atlanta-Hawks", "Boston-Celtics", "Brooklyn-Nets", "Charlotte-Hornets", "Chicago-Bulls",
    "Cleveland-Cavaliers", "Dallas-Mavericks", "Denver-Nuggets", "Detroit-Pistons", "Golden-State-Warriors",
    "Houston-Rockets", "Indiana-Pacers", "Los-Angeles-Clippers", "Los-Angeles-Lakers", "Memphis-Grizzlies",
    "Miami-Heat", "Milwaukee-Bucks", "Minnesota-Timberwolves", "New-Orleans-Pelicans", "New-York-Knicks",
    "Oklahoma-City-Thunder", "Orlando-Magic", "Philadelphia-Sixers", "Phoenix-Suns", "Portland-Trail-Blazers",
    "Sacramento-Kings", "San-Antonio-Spurs", "Toronto-Raptors", "Utah-Jazz", "Washington-Wizards",
]

DATE_ALIASES = ("date",)
OPP_ALIASES = ("opponent", "opp")


def build_initial_df(year: int, team_refs: list = None) -> pd.DataFrame:
    """Build initial DataFrame mapping each NBA team to its RealGM schedule URL for the specified year."""
    team_refs = team_refs or DEFAULT_TEAM_REFS
    base = f"{BASE_URL}/nba/teams/{{team_ref}}/1/Schedule/{{year}}"
    rows = [{"TeamRef": tr, "Schedule": base.format(team_ref=tr, year=year)} for tr in team_refs]
    return pd.DataFrame(rows)


def extract_opponent_text(td) -> str:
    """Extract clean opponent team name from a schedule table cell."""
    a = td.find("a")
    if a and a.text:
        return a.text.strip()
    txt = td.get_text(separator=" ", strip=True)
    for marker in ("v.", "vs.", "vs", "@"):
        if txt.lower().startswith(marker):
            return txt[len(marker):].strip()
    return txt


def extract_team_from_href(href: str) -> str:
    """Extract clean team slug from a RealGM team hyperlink."""
    if not isinstance(href, str):
        return ""
    m = re.search(r"/teams/([^/]+)/", href)
    return m.group(1) if m else href


def normalize_opponent_text(opp: str, team_refs: list) -> str:
    """Normalize opponent text against known NBA team slugs using best-match scoring."""
    if not isinstance(opp, str):
        return ""
    s_norm = re.sub(r"\s+", " ", opp.strip()).strip()
    s_lower = s_norm.lower()
    best = None
    best_score = 0
    for tr in team_refs:
        tr_norm = tr.replace("-", " ").lower()
        if s_lower == tr_norm:
            return tr
        if s_lower in tr_norm and len(s_lower) > best_score:
            best = tr
            best_score = len(s_lower)
        elif tr_norm in s_lower and len(tr_norm) > best_score:
            best = tr
            best_score = len(tr_norm)
    if best:
        return best
    return "-".join([w.capitalize() for w in s_norm.split()])


def _find_schedule_table(soup: BeautifulSoup):
    """Locate the regular season schedule table by matching Date + Opponent headers."""
    for table in soup.find_all("table"):
        headers = {normalize_header_key(h) for h in extract_table_headers(table)}
        if any(a in headers for a in DATE_ALIASES) and any(a in headers for a in OPP_ALIASES):
            return table
    return soup.find("table", attrs={"data-toggle": "table"}) or soup.find("table", class_="table")


def scrape_schedules(
    season_df: pd.DataFrame,
    year: int,
    output_xlsx: str,
    *,
    verbose: bool = False,
    limit: Optional[int] = None,
    save_initial: Optional[str] = None,
):
    """Scrape game schedules for all teams in the season DataFrame and export to Excel."""
    client = RealGMClient(timeout=20, max_retries=3)

    if "TeamHref" not in season_df.columns and "TeamRef" in season_df.columns:
        season_df = season_df.rename(columns={"TeamRef": "TeamHref"})

    if save_initial:
        season_df.to_excel(save_initial, index=False)

    rows = []
    iterable = list(season_df.iterrows())[:limit] if limit else season_df.iterrows()

    for _, row in iterable:
        team_href = row.get("TeamHref")
        schedule_url = row.get("Schedule")
        if pd.isna(schedule_url) or not schedule_url:
            continue
        schedule_url = resolve_url(schedule_url)

        html = client.get_html(schedule_url, timeout=20, require_table=True)
        if not html:
            time.sleep(1)
            continue

        soup = BeautifulSoup(html, "lxml")
        table = _find_schedule_table(soup)
        if not table:
            time.sleep(1)
            continue

        headers = extract_table_headers(table)
        for tr in iter_table_body_rows(table):
            cell_map, tds = row_cells_to_map(tr, headers)
            date_td = get_cell_by_aliases(cell_map, DATE_ALIASES) or (tds[0] if len(tds) > 0 else None)
            opp_td = get_cell_by_aliases(cell_map, OPP_ALIASES) or (tds[1] if len(tds) > 1 else None)
            if date_td is None or opp_td is None:
                continue

            a_date = date_td.find("a")
            date_text = a_date.get_text(" ", strip=True) if (a_date and a_date.text) else date_td.get_text(" ", strip=True)
            opp_text = extract_opponent_text(opp_td)
            rows.append({"TeamHref": team_href, "ScheduleURL": schedule_url, "Date": date_text, "Opponent": opp_text})

        time.sleep(0.5)

    out_df = pd.DataFrame(rows)
    if not out_df.empty:
        out_df["Team"] = out_df["TeamHref"].apply(extract_team_from_href)
        out_df["Date"] = parse_flexible_dates(out_df["Date"]).dt.strftime("%m/%d/%Y")
        out_df["Opponent"] = out_df["Opponent"].apply(lambda o: normalize_opponent_text(o, DEFAULT_TEAM_REFS))
        final_df = out_df[["Team", "Date", "Opponent"]].copy()
    else:
        final_df = pd.DataFrame(columns=["Team", "Date", "Opponent"])

    final_df.to_excel(output_xlsx, index=False)
    if verbose:
        print(f"Wrote {output_xlsx} with {len(final_df)} rows")


def parse_args():
    p = argparse.ArgumentParser()
    p.add_argument("--year", type=int, default=2027, help="Target NBA season end year (e.g. 2027 for 2026-27 season)")
    p.add_argument("--output", type=str, default=None)
    p.add_argument("--verbose", action="store_true", help="Print summary at end")
    p.add_argument("--limit", type=int, default=None, help="Limit number of teams to process (useful for testing)")
    p.add_argument("--save-initial", type=str, default=None, help="Optionally save the initial df to an xlsx file")
    return p.parse_args()


def main():
    args = parse_args()
    output = args.output or f"{args.year}-Schedules-Extracted.xlsx"
    initial_df = build_initial_df(args.year)
    scrape_schedules(initial_df, args.year, output, verbose=args.verbose, limit=args.limit, save_initial=args.save_initial)


def run_schedule(year: int = 2027, output: str = None, verbose: bool = False, limit: int = None, save_initial: str = None):
    """Programmatic entrypoint to run schedule extraction from external scripts."""
    output = output or f"{year}-Schedules-Extracted.xlsx"
    initial_df = build_initial_df(year)
    scrape_schedules(initial_df, year, output, verbose=verbose, limit=limit, save_initial=save_initial)
    return output


if __name__ == "__main__":
    main()
