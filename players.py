"""Scrape active NBA player rosters from RealGM into players.csv using adaptive table parsing."""

import os
import traceback
from typing import Optional

import pandas as pd
from bs4 import BeautifulSoup

from realgm_client import (
    BASE_URL,
    RealGMClient,
    extract_player_id,
    extract_table_headers,
    fetch_htmls_selenium,
    get_cell_by_aliases,
    get_text_by_aliases,
    iter_table_body_rows,
    normalize_header_key,
    row_cells_to_map,
)

# Target RealGM URL for active NBA player rosters
URL = f"{BASE_URL}/nba/players"
# Default output CSV path in the project directory
DEFAULT_OUTPUT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "players.csv")

# Header alias mappings supporting both thead labels and responsive data-th attributes
PLAYER_ALIASES = ("player", "name")
POS_ALIASES = ("pos", "position")
AGE_ALIASES = ("age",)
TEAM_ALIASES = ("current team", "team")
YOS_ALIASES = ("yos", "exp", "years", "experience")


def _is_roster_table(headers: list[str]) -> bool:
    """Identify the RealGM NBA roster table by inspecting normalized column headers."""
    norm = {normalize_header_key(h) for h in headers if h}
    has_player = any(a in norm for a in PLAYER_ALIASES)
    has_meta = any(a in norm for a in (*POS_ALIASES, *TEAM_ALIASES, *AGE_ALIASES))
    return has_player and has_meta


def _parse_table_rows_from_soup(soup: BeautifulSoup) -> list[dict]:
    """
    Parse HTML tables to extract structured player rows using adaptive header & data-th matching.
    Works whether RealGM uses responsive td[data-th] attributes, standard thead columns,
    reordered columns, or newly added extra columns.
    """
    tables = soup.find_all("table")
    if not tables:
        print("Error: No tables found in page source")
        return []

    # Prioritize tables whose headers explicitly look like a player roster table
    prioritized = sorted(
        tables,
        key=lambda t: (0 if _is_roster_table(extract_table_headers(t)) else 1, -len(t.find_all("tr"))),
    )

    for table in prioritized:
        headers = extract_table_headers(table)
        rows = []

        for tr in iter_table_body_rows(table):
            cell_map, _ = row_cells_to_map(tr, headers)
            player_cell = get_cell_by_aliases(cell_map, PLAYER_ALIASES)
            if player_cell is None:
                continue

            player_name = ""
            player_link = ""
            a = player_cell.find("a")
            if a:
                player_name = a.get_text(" ", strip=True)
                player_link = a.get("href", "")
            else:
                player_name = player_cell.get_text(" ", strip=True)

            if not player_name:
                continue

            pid_int = extract_player_id(player_link)
            pid = str(pid_int) if pid_int is not None else ""

            rows.append(
                {
                    "Player": player_name,
                    "PlayerHref": player_link or "",
                    "Pos": get_text_by_aliases(cell_map, POS_ALIASES),
                    "Age": get_text_by_aliases(cell_map, AGE_ALIASES),
                    "Current Team": get_text_by_aliases(cell_map, TEAM_ALIASES),
                    "YOS": get_text_by_aliases(cell_map, YOS_ALIASES),
                    "PlayerID": pid,
                }
            )

        if rows:
            print(f"Found {len(rows)} players in table")
            return rows

    print("No valid player rows found in any table")
    return []


def _fetch_html_curl_cffi(url: str) -> str:
    """Fetch webpage HTML via RealGMClient with automatic browser fingerprint rotation."""
    client = RealGMClient(timeout=30, max_retries=3)
    print(f"Fetching {url} using curl_cffi ({client.current_target} impersonation)...")
    html = client.get_html(url, timeout=30, require_table=True)
    if not html:
        print(f"curl_cffi failed to fetch valid table HTML from {url}")
    return html


def _scrape_with_selenium(url: str = URL) -> str:
    """Fallback headless Chrome scraper using Selenium when HTTP fetching is blocked."""
    print("Setting up Selenium as fallback...")
    results = fetch_htmls_selenium([url], timeout=30, wait_selector="table tbody tr", wait_seconds=10)
    return results[0] if results else ""


def _save_players_to_csv(html: str, out_path: str) -> bool:
    """Parse HTML, convert extracted player rows into a DataFrame, and atomically write to CSV."""
    if not html:
        return False
    soup = BeautifulSoup(html, "lxml")
    rows = _parse_table_rows_from_soup(soup)

    if not rows:
        print("No rows found to save")
        return False

    df = pd.DataFrame(rows, columns=["Player", "Pos", "Age", "Current Team", "YOS", "PlayerHref", "PlayerID"])
    tmp_path = f"{out_path}.tmp"
    try:
        df.to_csv(tmp_path, index=False, encoding="utf-8")
        os.replace(tmp_path, out_path)
        print(f"Successfully wrote {len(df)} players to {out_path}")
        return True
    except Exception:
        print("Exception during csv write")
        traceback.print_exc()
        if os.path.exists(tmp_path):
            try:
                os.remove(tmp_path)
            except Exception:
                pass
        return False


def run_players(out_path: Optional[str] = None) -> str:
    """Main player scraper orchestrator trying fast curl_cffi first with Selenium fallback."""
    out_path = out_path or DEFAULT_OUTPUT
    html = _fetch_html_curl_cffi(URL)
    if html and "<table" in html.lower():
        if _save_players_to_csv(html, out_path):
            return out_path

    print("Falling back to Selenium...")
    html = _scrape_with_selenium(URL)
    ok = _save_players_to_csv(html, out_path)
    return out_path if ok else ""


if __name__ == "__main__":
    result = run_players()
    if not result:
        raise SystemExit(1)
