"""NBA Game Logs scraper supporting fast daily boxscore sync, self-healing season audits, and adaptive table parsing."""

import os
import re
import sqlite3
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta, timezone
from typing import Optional
from urllib.parse import urljoin

import pandas as pd
from bs4 import BeautifulSoup, Tag

from realgm_client import (
    BASE_URL,
    KNOWN_MASCOTS,
    TEAM_MASCOT_MAP,
    RealGMClient,
    clean_mascot,
    extract_player_id,
    extract_table_headers,
    fetch_htmls_selenium,
    get_cell_by_aliases,
    get_text_by_aliases,
    iter_table_body_rows,
    normalize_header_key,
    normalize_minutes,
    parse_flexible_dates,
    parse_float,
    parse_int,
    resolve_url,
    row_cells_to_map,
    split_made_attempted,
)

# Base site URL for resolving relative player links
BASE = BASE_URL

# Standardized SQLite table columns for gamelogs
DB_COLS = [
    "Player", "PlayerID", "SummaryHref", "GameLogsURL", "GameType", "Season",
    "Date", "Team", "Opponent", "WL", "Status", "Pos", "MIN", "PTS",
    "FGM", "FGA", "FGPercent", "TPM", "TPA", "TPPercent", "FTM", "FTA",
    "FTPercent", "ORB", "DRB", "REB", "AST", "STL", "BLK", "TOV", "PF", "FIC",
]

# Adaptive header alias definitions for RealGM boxscore and game log tables
BOX_PLAYER_ALIASES = ("player", "name")
BOX_STATUS_ALIASES = ("status", "role")
BOX_POS_ALIASES = ("pos", "position")
BOX_MIN_ALIASES = ("min", "mins", "mp", "minutes")
BOX_FGM_A_ALIASES = ("fgm-a", "fg", "fgm/a")
BOX_3PM_A_ALIASES = ("3pm-a", "3p", "3pt", "3ptm-a", "3pm/a", "tpm-a")
BOX_FTM_A_ALIASES = ("ftm-a", "ft", "ftm/a")
BOX_FGM_ALIASES = ("fgm",)
BOX_FGA_ALIASES = ("fga",)
BOX_FGP_ALIASES = ("fg%", "fgpercent", "fg_pct")
BOX_3PM_ALIASES = ("3pm", "tpm", "3ptm")
BOX_3PA_ALIASES = ("3pa", "tpa", "3pta")
BOX_3PP_ALIASES = ("3p%", "3pt%", "tppercent", "tp_pct")
BOX_FTM_ALIASES = ("ftm",)
BOX_FTA_ALIASES = ("fta",)
BOX_FTP_ALIASES = ("ft%", "ftpercent", "ft_pct")
BOX_FIC_ALIASES = ("fic",)
BOX_ORB_ALIASES = ("off", "orb", "oreb", "or")
BOX_DRB_ALIASES = ("def", "drb", "dreb", "dr")
BOX_REB_ALIASES = ("reb", "trb", "tot")
BOX_AST_ALIASES = ("ast", "a")
BOX_PF_ALIASES = ("pf", "fouls")
BOX_STL_ALIASES = ("stl", "st")
BOX_BLK_ALIASES = ("blk", "bl")
BOX_TOV_ALIASES = ("to", "tov", "turnovers")
BOX_PTS_ALIASES = ("pts", "points")

# Non-playing status/minutes markers to skip DNP/inactive rows if RealGM ever lists them
DNP_MARKERS = ("dnp", "did not play", "inactive", "not with team", "suspended", "injured")


def clean_header(col) -> str:
    """Clean and normalize raw table header strings by removing special characters and spaces."""
    if col is None:
        return ""
    s = str(col).strip()
    if not s:
        return ""
    s = re.sub(r"\s+", "_", s)
    s = re.sub(r"[^A-Za-z0-9_%]", "", s)
    return s


def calc_season(d) -> Optional[str]:
    """Calculate NBA season format (e.g. '2026-27') based on game date."""
    if pd.isna(d):
        return None
    season_end = d.year + 1 if d.month >= 8 else d.year
    return f"{season_end - 1}-{str(season_end)[-2:]}"


def season_label_to_year(season_label: str) -> str:
    """Map season label (e.g. '2026-27') to RealGM URL season end year (e.g. '2027')."""
    if not season_label:
        return "All"
    m = re.match(r"^(\d{4})-(\d{2})$", season_label.strip())
    if m:
        y1, y2 = m.groups()
        century = y1[:2]
        return f"{century}{y2}"
    return season_label.strip()


def classify_game_type(dt: datetime, season: Optional[str] = None) -> str:
    """Classify GameType based on NBA calendar schedule boundaries."""
    season = season or calc_season(dt)
    if season == "2026-27":
        if dt < datetime(2026, 10, 20):
            return "Preseason"
        if dt > datetime(2027, 4, 11):
            return "Playoffs"
        return "Regular Season"
    if dt.month in (9, 10) and dt.day < 20:
        return "Preseason"
    if dt.month in (4, 5, 6) and dt.day > 15:
        return "Playoffs"
    return "Regular Season"


def build_gamelogs_url(summary_url: str, season_year: str = "All") -> str:
    """Construct the RealGM game logs URL for a player, optionally targeting a specific season year."""
    if not summary_url:
        return ""
    if summary_url.startswith("/"):
        summary_url = urljoin(BASE, summary_url)

    pid = extract_player_id(summary_url)
    if pid is None:
        return ""

    target_segment = f"/GameLogs/{pid}/NBA/{season_year}"
    gamelogs = re.sub(r"/Summary/\d+", target_segment, summary_url)
    if "/GameLogs/" not in gamelogs:
        base_player = re.sub(r"/Summary/\d+", "", summary_url)
        gamelogs = base_player.rstrip("/") + target_segment

    return gamelogs


def fetch_htmls_curl_cffi(urls: list[str], timeout: int = 20) -> list[str]:
    """Batch fetch URLs using RealGMClient with automatic browser TLS fingerprint rotation."""
    client = RealGMClient(timeout=timeout, max_retries=2)
    return [client.get_html(url, timeout=timeout) for url in urls]


# ---------------------------------------------------------------------------
# Adaptive Player Game Logs table parsing
# ---------------------------------------------------------------------------

def _is_gamelogs_table(headers: list[str]) -> bool:
    """Return True if table headers look like a RealGM player game log table."""
    norm = {normalize_header_key(h) for h in headers if h}
    has_date = "date" in norm
    has_stats = any(k in norm for k in ("pts", "opponent", "opp", "min", "fgm", "fgm-a"))
    return has_date and has_stats


def parse_gamelogs_table(html: str) -> pd.DataFrame:
    """
    Parse a RealGM player game logs table HTML into a structured pandas DataFrame.
    Resilient to table CSS/class changes, multi-row thead headers, missing tbody,
    or responsive data-th layouts.
    """
    soup = BeautifulSoup(html, "lxml")

    # Prefer tables whose headers match a player game log schema
    candidate_tables = []
    for selector in ('div.fixed-table-body table', 'table[data-toggle="table"]'):
        t = soup.select_one(selector)
        if t is not None and t not in candidate_tables:
            candidate_tables.append(t)
    for t in soup.find_all("table"):
        if t not in candidate_tables:
            candidate_tables.append(t)

    table = None
    for t in candidate_tables:
        if _is_gamelogs_table(extract_table_headers(t)):
            table = t
            break

    # Fallback to widest/longest table if header detection didn't match
    if table is None and candidate_tables:
        table = max(candidate_tables, key=lambda t: len(t.find_all("tr")))
    if table is None:
        return pd.DataFrame()

    headers = extract_table_headers(table)
    rows = []
    for tr in iter_table_body_rows(table):
        cells = tr.find_all("td")
        if not cells:
            continue
        row = {}
        for i, td in enumerate(cells):
            key = headers[i] if i < len(headers) and headers[i] else td.get("data-th", f"col_{i}")
            a = td.find("a")
            if a and a.get("href"):
                row[key] = a.get_text(" ", strip=True)
                row[f"{key}Href"] = resolve_url(a["href"])
            else:
                row[key] = td.get_text(" ", strip=True)
        rows.append(row)

    return pd.DataFrame(rows) if rows else pd.DataFrame()


# ---------------------------------------------------------------------------
# Adaptive Boxscore & Linescore table parsing
# ---------------------------------------------------------------------------

def parse_linescore_table(soup_box: BeautifulSoup) -> list[tuple[str, int]]:
    """
    Locate and parse the linescore table on a boxscore page to extract [(mascot, final_score), ...].
    Handles regulation (4 quarters) and any number of overtimes (OT, 2OT, 3OT, ...).
    """
    linescore_table = None
    for t in soup_box.find_all("table"):
        headers = [normalize_header_key(h) for h in extract_table_headers(t)]
        has_quarters = "1" in headers and "2" in headers and ("3" in headers or "4" in headers)
        has_final = any(h in ("final", "t", "tot", "total") for h in headers)
        if has_quarters or (has_final and len(headers) >= 5):
            linescore_table = t
            break

    # Fallback to the very first table on the page if header structure changed
    if linescore_table is None:
        linescore_table = soup_box.find("table")
    if linescore_table is None:
        return []

    team_scores: list[tuple[str, int]] = []
    for tr in iter_table_body_rows(linescore_table):
        cells = [c.get_text(" ", strip=True) for c in tr.find_all(["th", "td"])]
        if len(cells) < 5:
            continue
        team_raw = cells[0].split("(")[0].strip()
        final_score = parse_int(cells[-1], default=-1)
        if final_score < 0:
            # Scan backwards for the last integer score cell
            for c in reversed(cells[1:]):
                val = parse_int(c, default=-1)
                if val >= 0:
                    final_score = val
                    break
        if final_score >= 0:
            team_scores.append((clean_mascot(team_raw), final_score))

    return team_scores


def is_boxscore_player_table(headers: list[str]) -> bool:
    """
    Identify a team player statistics table in a boxscore regardless of exact column order,
    casing, or newly added columns (e.g. +/-, GmSc, split FGM/FGA vs combined FGM-A).
    """
    norm = {normalize_header_key(h) for h in headers if h}
    has_player = any(a in norm for a in BOX_PLAYER_ALIASES)
    has_pts = any(a in norm for a in BOX_PTS_ALIASES)
    has_shooting_or_min = any(
        a in norm for a in (*BOX_MIN_ALIASES, *BOX_FGM_A_ALIASES, *BOX_FGM_ALIASES)
    )
    return has_player and has_pts and has_shooting_or_min


def _extract_teams_from_box_url(box_url: str) -> tuple[str, str]:
    """Fallback extraction of (away_mascot, home_mascot) from a RealGM boxscore URL slug."""
    m = re.search(r"/nba/boxscore/[^/]+/([^/]+)-at-([^/]+)/", box_url or "", flags=re.I)
    if m:
        return clean_mascot(m.group(1)), clean_mascot(m.group(2))
    return "", ""


def _resolve_table_team_name(table: Tag, fallback_mascot: str = "") -> str:
    """Resolve the standardized team mascot associated with a boxscore player table."""
    caption = table.find("caption")
    if caption:
        mascot = clean_mascot(caption.get_text(" ", strip=True))
        if mascot in KNOWN_MASCOTS:
            return mascot

    prev = table.find_previous(["h1", "h2", "h3", "h4"])
    if prev:
        raw = prev.get_text(" ", strip=True)
        mascot = clean_mascot(raw)
        if mascot in KNOWN_MASCOTS:
            return mascot
        if raw and not fallback_mascot:
            return mascot

    return fallback_mascot


def _resolve_win_loss(
    mascot1: str,
    mascot2: str,
    team_scores: list[tuple[str, int]],
) -> tuple[str, str]:
    """Match linescore scores to the two teams by mascot name, falling back to table order."""
    score_map = {m: s for m, s in team_scores if m}
    s1 = score_map.get(mascot1)
    s2 = score_map.get(mascot2)

    if s1 is None or s2 is None:
        if len(team_scores) >= 2:
            s1, s2 = team_scores[0][1], team_scores[1][1]
        else:
            return "W", "L"

    if s1 > s2:
        return "W", "L"
    if s2 > s1:
        return "L", "W"
    return "W", "L"


def _extract_shooting_split(
    cell_map: dict[str, Tag],
    combined_aliases: tuple[str, ...],
    made_aliases: tuple[str, ...],
    att_aliases: tuple[str, ...],
    pct_aliases: tuple[str, ...],
) -> tuple[int, int, float]:
    """
    Extract (made, attempted, pct) supporting BOTH combined 'M-A' columns (e.g. 'FGM-A')
    and separate 'M', 'A', '%' columns (e.g. 'FGM', 'FGA', 'FG%').
    """
    combined_txt = get_text_by_aliases(cell_map, combined_aliases)
    if combined_txt and ("-" in combined_txt or "/" in combined_txt):
        return split_made_attempted(combined_txt)

    made_td = get_cell_by_aliases(cell_map, made_aliases)
    att_td = get_cell_by_aliases(cell_map, att_aliases)
    if made_td is not None or att_td is not None:
        made = parse_int(made_td.get_text(strip=True) if made_td else "0")
        att = parse_int(att_td.get_text(strip=True) if att_td else "0")
        pct_td = get_cell_by_aliases(cell_map, pct_aliases)
        if pct_td is not None:
            pct = parse_float(pct_td.get_text(strip=True))
            if pct > 1.0:
                pct = round(pct / 100.0, 3)
        else:
            pct = round(made / att, 3) if att > 0 else 0.0
        return made, att, pct

    return 0, 0, 0.0


def parse_boxscore_player_table(
    table: Tag,
    team: str,
    opp: str,
    wl: str,
    date_str: str,
    season: Optional[str],
    game_type: str,
) -> list[dict]:
    """
    Parse a single team's boxscore table into standardized player stat dictionaries
    using dynamic header/data-th lookup instead of fixed column indices.
    """
    headers = extract_table_headers(table)
    t_rows = []

    for tr in iter_table_body_rows(table):
        cell_map, tds = row_cells_to_map(tr, headers)

        # Locate player cell (prefer header match; fall back to any anchor with /player/)
        player_td = get_cell_by_aliases(cell_map, BOX_PLAYER_ALIASES)
        a = player_td.find("a") if player_td is not None else None
        if a is None or "/player/" not in a.get("href", ""):
            a = tr.find("a", href=re.compile(r"/player/", re.I))
        if a is None:
            continue

        p_name = a.get_text(" ", strip=True)
        p_href = a.get("href", "")
        pid = extract_player_id(p_href)
        if not p_name or pid is None:
            continue

        # Skip summary/total rows or explicit DNP/Inactive rows if present
        status = get_text_by_aliases(cell_map, BOX_STATUS_ALIASES)
        mins_raw = get_text_by_aliases(cell_map, BOX_MIN_ALIASES)
        row_check = f"{status} {mins_raw}".lower()
        if any(marker in row_check for marker in DNP_MARKERS):
            continue

        # If a row has very few stat cells (e.g. a colspan DNP banner), skip it
        if len(tds) < 6:
            continue

        pos = get_text_by_aliases(cell_map, BOX_POS_ALIASES)
        mins = normalize_minutes(mins_raw)

        fgm, fga, fg_pct = _extract_shooting_split(
            cell_map, BOX_FGM_A_ALIASES, BOX_FGM_ALIASES, BOX_FGA_ALIASES, BOX_FGP_ALIASES
        )
        tpm, tpa, tp_pct = _extract_shooting_split(
            cell_map, BOX_3PM_A_ALIASES, BOX_3PM_ALIASES, BOX_3PA_ALIASES, BOX_3PP_ALIASES
        )
        ftm, fta, ft_pct = _extract_shooting_split(
            cell_map, BOX_FTM_A_ALIASES, BOX_FTM_ALIASES, BOX_FTA_ALIASES, BOX_FTP_ALIASES
        )

        fic = parse_float(get_text_by_aliases(cell_map, BOX_FIC_ALIASES))
        orb = parse_int(get_text_by_aliases(cell_map, BOX_ORB_ALIASES))
        drb = parse_int(get_text_by_aliases(cell_map, BOX_DRB_ALIASES))
        reb_txt = get_text_by_aliases(cell_map, BOX_REB_ALIASES)
        reb = parse_int(reb_txt) if reb_txt else (orb + drb)
        ast = parse_int(get_text_by_aliases(cell_map, BOX_AST_ALIASES))
        pf = parse_int(get_text_by_aliases(cell_map, BOX_PF_ALIASES))
        stl = parse_int(get_text_by_aliases(cell_map, BOX_STL_ALIASES))
        blk = parse_int(get_text_by_aliases(cell_map, BOX_BLK_ALIASES))
        tov = parse_int(get_text_by_aliases(cell_map, BOX_TOV_ALIASES))
        pts = parse_int(get_text_by_aliases(cell_map, BOX_PTS_ALIASES))

        gamelogs_href = p_href.replace("/Summary/", "/GameLogs/")
        gamelogs_url = f"{resolve_url(gamelogs_href)}/NBA/All"

        t_rows.append(
            {
                "Player": p_name,
                "PlayerID": pid,
                "SummaryHref": p_href,
                "GameLogsURL": gamelogs_url,
                "GameType": game_type,
                "Season": season,
                "Date": date_str,
                "Team": team,
                "Opponent": opp,
                "WL": wl,
                "Status": status,
                "Pos": pos,
                "MIN": mins,
                "PTS": pts,
                "FGM": fgm,
                "FGA": fga,
                "FGPercent": fg_pct,
                "TPM": tpm,
                "TPA": tpa,
                "TPPercent": tp_pct,
                "FTM": ftm,
                "FTA": fta,
                "FTPercent": ft_pct,
                "ORB": orb,
                "DRB": drb,
                "REB": reb,
                "AST": ast,
                "STL": stl,
                "BLK": blk,
                "TOV": tov,
                "PF": pf,
                "FIC": fic,
            }
        )

    return t_rows


def _count_scoreboard_games(soup: BeautifulSoup) -> tuple[int, int]:
    """
    Inspect RealGM scoreboard HTML to count (total_game_cards, unplayed_game_cards).
    Returns (0, 0) if the page has no games or if RealGM changes the scoreboard table classes.
    """
    game_cards = soup.select("table.game")
    unplayed_cards = soup.select("table.game.unplayed")
    return len(game_cards), len(unplayed_cards)


def scrape_boxscores_for_date(date_str: str, session=None) -> pd.DataFrame:
    """Scrape all completed boxscores for a specific date from RealGM's daily scoreboard."""
    client = session if isinstance(session, RealGMClient) else None
    if client is None and session is None:
        client = RealGMClient(timeout=20, max_retries=3)

    def _fetch_html(url: str) -> str:
        if client is not None:
            return client.get_html(url, timeout=20)
        try:
            r = session.get(url, timeout=20)
            if r.status_code == 200:
                return r.text
        except Exception:
            pass
        # Transparent fallback to RealGMClient if a passed raw session hit 403/timeout
        return RealGMClient(timeout=20, max_retries=2).get_html(url, timeout=20)

    url = f"{BASE}/nba/scores/{date_str}"
    print(f"Fetching scoreboard for {date_str}: {url}")
    html = _fetch_html(url)
    if not html:
        print(f"Failed to fetch scoreboard for {date_str}")
        return pd.DataFrame()

    soup = BeautifulSoup(html, "lxml")
    total_scheduled, unplayed_count = _count_scoreboard_games(soup)
    box_links = list(dict.fromkeys([a["href"] for a in soup.find_all("a", href=re.compile(r"/nba/boxscore/"))]))

    az_tz = timezone(timedelta(hours=-7))
    today_az_str = datetime.now(az_tz).strftime("%Y-%m-%d")

    if not box_links:
        print(f"No completed boxscores found on RealGM for {date_str}.")
        df_empty = pd.DataFrame()
        # Only mark an empty date complete if it's in the past AND has zero unplayed games scheduled
        if date_str < today_az_str and unplayed_count == 0 and total_scheduled == 0:
            df_empty.attrs["is_complete"] = True
            df_empty.attrs["parsed_games_count"] = 0
            df_empty.attrs["total_box_links"] = 0
        else:
            df_empty.attrs["is_complete"] = False
        return df_empty

    print(f"Found {len(box_links)} completed boxscores for {date_str}. Parsing games...")
    parsed_rows = []

    dt = datetime.strptime(date_str, "%Y-%m-%d")
    season = calc_season(dt)
    game_type = classify_game_type(dt, season)

    parsed_games_count = 0
    for b_link in box_links:
        full_url = resolve_url(b_link)
        box_html = _fetch_html(full_url)
        if not box_html:
            print(f"Warning: Failed to fetch boxscore {full_url}")
            continue

        soup_box = BeautifulSoup(box_html, "lxml")
        team_scores = parse_linescore_table(soup_box)

        # Locate player statistics tables dynamically using normalized headers
        player_tables = [
            t for t in soup_box.find_all("table")
            if is_boxscore_player_table(extract_table_headers(t))
        ]

        if len(player_tables) >= 2:
            t1, t2 = player_tables[0], player_tables[1]
            url_away, url_home = _extract_teams_from_box_url(b_link)
            mascot1 = _resolve_table_team_name(t1, fallback_mascot=url_away)
            mascot2 = _resolve_table_team_name(t2, fallback_mascot=url_home)
            wl1, wl2 = _resolve_win_loss(mascot1, mascot2, team_scores)

            rows1 = parse_boxscore_player_table(t1, mascot1, mascot2, wl1, date_str, season, game_type)
            rows2 = parse_boxscore_player_table(t2, mascot2, mascot1, wl2, date_str, season, game_type)
            if rows1 or rows2:
                parsed_rows.extend(rows1)
                parsed_rows.extend(rows2)
                parsed_games_count += 1
        else:
            print(f"Warning: Expected 2 player stat tables in {full_url}, found {len(player_tables)}")

    df = pd.DataFrame(parsed_rows)
    # Date is complete only when all boxscore links parsed AND no scheduled games remain unplayed
    all_links_parsed = len(box_links) > 0 and parsed_games_count == len(box_links)
    all_scheduled_finished = unplayed_count == 0 and (
        total_scheduled == 0 or parsed_games_count >= total_scheduled
    )
    df.attrs["is_complete"] = all_links_parsed and all_scheduled_finished
    df.attrs["parsed_games_count"] = parsed_games_count
    df.attrs["total_box_links"] = len(box_links)
    return df


# ---------------------------------------------------------------------------
# Player-by-player scraper (season / full historical backfill)
# ---------------------------------------------------------------------------

def _expand_combined_shooting_columns(df: pd.DataFrame) -> pd.DataFrame:
    """If a player game logs table uses combined 'FGM-A'/'3PM-A'/'FTM-A' columns, split them into standard columns."""
    mappings = (
        (("FGM-A", "FG"), ("FGM", "FGA", "FGPercent")),
        (("3PM-A", "3P", "3PT"), ("TPM", "TPA", "TPPercent")),
        (("FTM-A", "FT"), ("FTM", "FTA", "FTPercent")),
    )
    for src_names, (m_col, a_col, p_col) in mappings:
        for src in src_names:
            if src in df.columns and m_col not in df.columns:
                splits = df[src].apply(split_made_attempted)
                df[m_col] = [s[0] for s in splits]
                df[a_col] = [s[1] for s in splits]
                df[p_col] = [s[2] for s in splits]
                break
    return df


def process_player(
    player_name: str,
    summary_href: str,
    out_dir: str,
    season_year: str = "All",
) -> pd.DataFrame:
    """Scrape game logs for a specific player (single season or full career history)."""
    gamelogs_url = build_gamelogs_url(summary_href, season_year=season_year)
    if not gamelogs_url:
        return pd.DataFrame()

    suffixes = ["Reg", "Playoffs", "Play-In", "Preseason"]
    game_types = ["Regular Season", "Playoffs", "Play-In", "Preseason"]
    urls = [f"{gamelogs_url}/{s}" for s in suffixes]

    htmls = fetch_htmls_curl_cffi(urls)
    if not any(htmls):
        htmls = fetch_htmls_selenium(urls)

    dfs = []
    for gt, html in zip(game_types, htmls):
        if not html:
            continue
        df_parsed = parse_gamelogs_table(html)
        if df_parsed.empty:
            continue
        df_parsed["GameType"] = gt
        dfs.append(df_parsed)

    if not dfs:
        return pd.DataFrame()

    df = pd.concat(dfs, ignore_index=True)

    date_col = next((c for c in df.columns if str(c).strip().lower() == "date"), df.columns[0])
    parsed_dates = parse_flexible_dates(df[date_col])
    df["Date_Parsed"] = parsed_dates
    df = df.dropna(subset=["Date_Parsed"]).copy()
    if df.empty:
        return pd.DataFrame()

    if season_year == "All":
        df = df[df["Date_Parsed"] >= datetime(2015, 10, 27)].copy()
        if df.empty:
            return pd.DataFrame()

    df["Season"] = df["Date_Parsed"].apply(calc_season)

    # Enforce official 2026-27 schedule boundaries (Oct 20, 2026 to Apr 11, 2027)
    mask_early_2026 = (
        (df["Season"] == "2026-27")
        & (df["GameType"] == "Regular Season")
        & (df["Date_Parsed"] < datetime(2026, 10, 20))
    )
    df.loc[mask_early_2026, "GameType"] = "Preseason"

    mask_late_2026 = (
        (df["Season"] == "2026-27")
        & (df["GameType"] == "Regular Season")
        & (df["Date_Parsed"] > datetime(2027, 4, 11))
    )
    df.loc[mask_late_2026, "GameType"] = "Playoffs"

    df["Date"] = df["Date_Parsed"].dt.strftime("%Y-%m-%d")
    df.drop(columns=["Date_Parsed"], inplace=True, errors="ignore")

    pid = extract_player_id(summary_href)
    df.insert(0, "Player", player_name)
    df.insert(1, "PlayerID", pid)
    df.insert(2, "SummaryHref", summary_href)
    df.insert(3, "GameLogsURL", gamelogs_url)

    df = _expand_combined_shooting_columns(df)

    rename_map = {
        "W/L": "WL",
        "W / L": "WL",
        "W-L": "WL",
        "FG%": "FGPercent",
        "3PM": "TPM",
        "3PA": "TPA",
        "3P%": "TPPercent",
        "FT%": "FTPercent",
        "Min": "MIN",
        "MIN": "MIN",
        "MP": "MIN",
        "Off": "ORB",
        "Def": "DRB",
        "Reb": "REB",
        "Ast": "AST",
        "TO": "TOV",
        "Opp": "Opponent",
        "GameLogsUrl": "GameLogsURL",
    }
    df = df.rename(columns=rename_map)

    if "MIN" in df.columns:
        df["MIN"] = df["MIN"].apply(normalize_minutes)
    if "Team" in df.columns:
        df["Team"] = df["Team"].apply(clean_mascot)
    if "Opponent" in df.columns:
        df["Opponent"] = df["Opponent"].apply(clean_mascot)

    int_cols = ["PTS", "FGM", "FGA", "TPM", "TPA", "FTM", "FTA", "ORB", "DRB", "REB", "AST", "STL", "BLK", "TOV", "PF"]
    for c in int_cols:
        if c in df.columns:
            df[c] = pd.to_numeric(df[c], errors="coerce").fillna(0).astype(int)

    float_cols = ["FGPercent", "TPPercent", "FTPercent", "FIC"]
    for c in float_cols:
        if c in df.columns:
            df[c] = pd.to_numeric(df[c], errors="coerce").fillna(0.0).astype(float)

    return df


# ---------------------------------------------------------------------------
# Database persistence & self-healing season sync audit
# ---------------------------------------------------------------------------

def _normalize_id_str(series: pd.Series) -> pd.Series:
    """Normalize PlayerID values to clean integer strings (avoiding '41396.0' mismatches)."""
    return (
        series.astype(str)
        .str.strip()
        .str.replace(r"\.0$", "", regex=True)
        .replace({"nan": "", "None": ""})
    )


def merge_player_positions(merged: pd.DataFrame, out_dir: str = None) -> pd.DataFrame:
    """Merge verified player positions from players roster file into game logs."""
    out_dir = out_dir or os.path.dirname(os.path.abspath(__file__))
    players_csv = os.path.join(out_dir, "players.csv")
    players_xlsx = os.path.join(out_dir, "players.xlsx")
    players_file = players_csv if os.path.exists(players_csv) else players_xlsx

    if not os.path.exists(players_file):
        return merged

    try:
        players_df = pd.read_csv(players_file) if players_file.endswith(".csv") else pd.read_excel(players_file)
        if "Pos" not in players_df.columns:
            return merged

        if "PlayerID" not in players_df.columns and "PlayerHref" in players_df.columns:
            players_df["PlayerID"] = (
                players_df["PlayerHref"].astype(str).str.extract(r"/Summary/(\d+)", expand=False).fillna("")
            )

        if "PlayerID" in players_df.columns and "PlayerID" in merged.columns:
            players_df["PlayerID_str"] = _normalize_id_str(players_df["PlayerID"])
            merged["PlayerID_str"] = _normalize_id_str(merged["PlayerID"])

            pos_lookup = players_df[["PlayerID_str", "Pos"]].dropna(subset=["PlayerID_str"])
            pos_lookup = pos_lookup[pos_lookup["PlayerID_str"] != ""].drop_duplicates(subset=["PlayerID_str"])

            joined = merged.merge(pos_lookup, on="PlayerID_str", how="left", suffixes=("", "_from_players"))
            if "Pos_from_players" in joined.columns:
                joined["Pos"] = joined["Pos_from_players"].fillna(joined["Pos"])
                joined.drop(columns=["Pos_from_players", "PlayerID_str"], inplace=True, errors="ignore")
                return joined

        merged.drop(columns=["PlayerID_str"], inplace=True, errors="ignore")
    except Exception:
        pass
    return merged


def upsert_to_database(merged: pd.DataFrame, out_dir: str = None) -> int:
    """Upsert clean game logs into SQLite database with compound primary key."""
    if merged.empty:
        print("No game logs to write to database.")
        return 0

    out_dir = out_dir or os.path.dirname(os.path.abspath(__file__))
    db_path = os.path.join(out_dir, "gamelogs.db")

    merged = merged.copy()
    merged.columns = [clean_header(c) for c in merged.columns]
    if "Date" in merged.columns:
        merged["Date"] = parse_flexible_dates(merged["Date"]).dt.strftime("%Y-%m-%d")

    # Drop invalid records missing primary key components
    merged = merged.dropna(subset=["PlayerID", "Date", "Opponent", "GameType"])
    if merged.empty:
        print("No valid game logs with complete primary keys to write.")
        return 0

    merged = merge_player_positions(merged, out_dir=out_dir)
    merged_deduped = merged.drop_duplicates(subset=["PlayerID", "Date", "Opponent", "GameType"]).reset_index(drop=True)

    for col in DB_COLS:
        if col not in merged_deduped.columns:
            merged_deduped[col] = None

    to_write = merged_deduped[DB_COLS]
    records = to_write.to_numpy().tolist()

    conn = sqlite3.connect(db_path)
    cur = conn.cursor()

    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS gamelogs (
            Player TEXT,
            PlayerID INTEGER,
            SummaryHref TEXT,
            GameLogsURL TEXT,
            GameType TEXT,
            Season TEXT,
            Date TEXT,
            Team TEXT,
            Opponent TEXT,
            WL TEXT,
            Status TEXT,
            Pos TEXT,
            MIN TEXT,
            PTS INTEGER,
            FGM INTEGER,
            FGA INTEGER,
            FGPercent REAL,
            TPM INTEGER,
            TPA INTEGER,
            TPPercent REAL,
            FTM INTEGER,
            FTA INTEGER,
            FTPercent REAL,
            ORB INTEGER,
            DRB INTEGER,
            REB INTEGER,
            AST INTEGER,
            STL INTEGER,
            BLK INTEGER,
            TOV INTEGER,
            PF INTEGER,
            FIC REAL,
            PRIMARY KEY (PlayerID, Date, Opponent, GameType)
        )
        """
    )

    placeholders = ", ".join(["?"] * len(DB_COLS))
    query = f"INSERT OR REPLACE INTO gamelogs ({', '.join(DB_COLS)}) VALUES ({placeholders})"

    cur.executemany(query, records)
    conn.commit()
    conn.close()

    print(f"Successfully upserted {len(records)} game logs into {db_path}.")
    return len(records)


def init_sync_tables(db_path: str):
    """Initialize sync audit tables and seed completed historical dates if newly created."""
    try:
        conn = sqlite3.connect(db_path)
        cur = conn.cursor()
        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS sync_completed_dates (
                Date TEXT PRIMARY KEY,
                GamesCount INTEGER,
                VerifiedAt TEXT
            )
            """
        )
        count = cur.execute("SELECT COUNT(*) FROM sync_completed_dates").fetchone()[0]
        if count == 0:
            az_tz = timezone(timedelta(hours=-7))
            cutoff = (datetime.now(az_tz).date() - timedelta(days=3)).strftime("%Y-%m-%d")
            now_iso = datetime.now(timezone.utc).isoformat()
            cur.execute(
                """
                INSERT OR IGNORE INTO sync_completed_dates (Date, GamesCount, VerifiedAt)
                SELECT Date, COUNT(DISTINCT Team) / 2, ?
                FROM gamelogs
                WHERE Date <= ? AND Season = (SELECT MAX(Season) FROM gamelogs)
                GROUP BY Date
                HAVING COUNT(DISTINCT Team) >= 2 AND (COUNT(DISTINCT Team) % 2) = 0
                """,
                (now_iso, cutoff),
            )
            conn.commit()
        conn.close()
    except Exception as e:
        print(f"init_sync_tables error: {e}")


def get_missing_sync_dates(db_path: str, recent_days_lookback: int = 3) -> list[str]:
    """Determine missing sync dates by checking recent days and auditing the season for unverified dates."""
    az_tz = timezone(timedelta(hours=-7))
    now_az = datetime.now(az_tz)
    today_az = now_az.date()
    yesterday_az = today_az - timedelta(days=1)

    if not os.path.exists(db_path):
        return [yesterday_az.strftime("%Y-%m-%d")]

    init_sync_tables(db_path)

    # 1. Always re-sync the sliding recent window to catch late West Coast games and stat corrections
    target_dates_set = {
        (yesterday_az - timedelta(days=offset)).strftime("%Y-%m-%d")
        for offset in range(recent_days_lookback)
    }

    # If running in evening (>= 18:00 MST / 20:00 EST), also check today's completed games
    if now_az.hour >= 18:
        target_dates_set.add(today_az.strftime("%Y-%m-%d"))

    # 2. Audit the current season to detect any missing or previously unverified dates
    season_start = None
    verified_dates = set()
    try:
        conn = sqlite3.connect(db_path)
        cur = conn.cursor()

        res_min = cur.execute(
            "SELECT MIN(Date) FROM gamelogs WHERE Season = (SELECT MAX(Season) FROM gamelogs)"
        ).fetchone()
        if res_min and res_min[0]:
            season_start = datetime.strptime(res_min[0], "%Y-%m-%d").date()

        res_ver = cur.execute("SELECT Date FROM sync_completed_dates").fetchall()
        verified_dates = {r[0] for r in res_ver if r[0]}
        conn.close()
    except Exception as e:
        print(f"Error checking season sync status: {e}")

    if not season_start:
        season_start = datetime(2026, 10, 20).date()

    # 3. Queue any unverified dates in the season up to yesterday for automatic self-healing
    curr = season_start
    while curr <= yesterday_az:
        curr_str = curr.strftime("%Y-%m-%d")
        if curr_str not in verified_dates:
            target_dates_set.add(curr_str)
        curr += timedelta(days=1)

    return sorted(target_dates_set)


def sync_daily_stats(target_dates: list[str] = None, out_dir: str = None) -> int:
    """Fast incremental daily stats sync using RealGM daily scoreboard boxscores with self-healing audit."""
    out_dir = out_dir or os.path.dirname(os.path.abspath(__file__))
    db_path = os.path.join(out_dir, "gamelogs.db")

    init_sync_tables(db_path)

    if not target_dates:
        target_dates = get_missing_sync_dates(db_path)

    if not target_dates:
        print("All dates in season are verified complete. Database is up to date.")
        return 0

    print(f"--- Starting daily incremental stats refresh for dates: {target_dates} ---")
    all_frames = []
    client = RealGMClient(timeout=20, max_retries=3)

    az_tz = timezone(timedelta(hours=-7))
    today_str = datetime.now(az_tz).strftime("%Y-%m-%d")

    completed_to_record = []
    for date_str in target_dates:
        df_day = scrape_boxscores_for_date(date_str, session=client)
        if not df_day.empty:
            all_frames.append(df_day)

        if df_day.attrs.get("is_complete", False) and date_str < today_str:
            num_games = df_day.attrs.get("parsed_games_count", 0)
            completed_to_record.append((date_str, num_games))

    count = 0
    if all_frames:
        combined = pd.concat(all_frames, ignore_index=True)
        count = upsert_to_database(combined, out_dir=out_dir)
    else:
        print("No new game logs collected for target date(s). Database is up to date.")

    if completed_to_record:
        try:
            conn = sqlite3.connect(db_path)
            cur = conn.cursor()
            verified_at = datetime.now(timezone.utc).isoformat()
            cur.executemany(
                "INSERT OR REPLACE INTO sync_completed_dates (Date, GamesCount, VerifiedAt) VALUES (?, ?, ?)",
                [(d, n, verified_at) for d, n in completed_to_record],
            )
            conn.commit()
            conn.close()
        except Exception as e:
            print(f"Warning: Failed to update sync_completed_dates: {e}")

    return count


def sync_players_scrape(
    players_file: str = None,
    workers: int = 6,
    limit: int = None,
    season_filter: str = None,
    all_history: bool = False,
):
    """Fallback player-by-player scraper orchestration for specific season or full historical backfill."""
    out_dir = os.path.dirname(os.path.abspath(__file__))
    if not players_file:
        default_csv = os.path.join(out_dir, "players.csv")
        default_xlsx = os.path.join(out_dir, "players.xlsx")
        players_file = default_csv if os.path.exists(default_csv) else default_xlsx

    if not os.path.exists(players_file):
        print(f"File not found: {players_file}")
        return

    try:
        players_df = pd.read_csv(players_file) if players_file.endswith(".csv") else pd.read_excel(players_file)
    except Exception as e:
        print(f"Error reading {players_file}: {e}")
        return

    if "PlayerHref" not in players_df.columns and "Player" not in players_df.columns:
        print("Required columns missing from players file.")
        return

    season_year = "All" if all_history else (season_label_to_year(season_filter) if season_filter else "2027")

    def player_row_to_args(row, idx):
        player = row.get("Player", "")
        href = row.get("PlayerHref", "")
        if not href and isinstance(player, str) and (player.startswith("http") or player.startswith("/")):
            href = player
        if not href:
            return None
        return (player or f"player_{idx}", href, out_dir, season_year)

    player_args = [a for idx, row in players_df.iterrows() if (a := player_row_to_args(row, idx)) is not None]

    if limit:
        player_args = player_args[:limit]
        print(f"Limiting scrape to first {limit} players.")

    all_frames = []
    max_workers = min(workers, len(player_args)) if player_args else 1
    total_players = len(player_args)
    completed = 0

    mode_desc = f"season {season_year}" if season_year != "All" else "full career history (2015-present)"
    print(f"Starting player stats collection for {total_players} players ({mode_desc}) with {max_workers} concurrent workers...")

    with ThreadPoolExecutor(max_workers=max_workers) as executor:
        futures = {executor.submit(process_player, *args): args[0] for args in player_args}
        for future in as_completed(futures):
            p_name = futures[future]
            completed += 1
            try:
                df = future.result()
                if not df.empty:
                    if season_filter and season_year == "All":
                        df = df[df["Season"] == season_filter]
                    if not df.empty:
                        all_frames.append(df)
                        print(f"[{completed}/{total_players}] {p_name}: {len(df)} games collected")
                    else:
                        print(f"[{completed}/{total_players}] {p_name}: 0 games for season {season_filter}")
                else:
                    print(f"[{completed}/{total_players}] {p_name}: 0 games found")
            except Exception as e:
                print(f"[{completed}/{total_players}] {p_name}: Error {e}")

    if not all_frames:
        print("No games collected to write.")
        return

    combined = pd.concat(all_frames, ignore_index=True)
    upsert_to_database(combined, out_dir=out_dir)


def main():
    """CLI entry point for daily boxscore refresh, targeted date backfill, or full player sync."""
    import argparse

    parser = argparse.ArgumentParser(
        description="NBA Game Logs scraper: Fast daily incremental boxscore refresh (default) or player-by-player sync."
    )
    parser.add_argument("--date", "-d", type=str, default=None, help="Sync boxscores for specific date (YYYY-MM-DD)")
    parser.add_argument("--days", type=int, default=None, help="Sync boxscores for the last N days")
    parser.add_argument("--season", "-s", type=str, default=None, help="Sync specific season for all players (e.g. 2026-27)")
    parser.add_argument("--all-history", action="store_true", help="Perform full historical backfill from 2015 for all players (slow)")
    parser.add_argument("--players", "-p", help="Path to players.csv or players.xlsx (optional)", default=None)
    parser.add_argument("--workers", "-w", type=int, default=6, help="Number of concurrent workers for player sync (default: 6)")
    parser.add_argument("--limit", "-l", type=int, default=None, help="Limit number of players scraped in player mode (optional)")

    args = parser.parse_args()

    if args.all_history or args.season:
        sync_players_scrape(
            players_file=args.players,
            workers=args.workers,
            limit=args.limit,
            season_filter=args.season,
            all_history=args.all_history,
        )
    elif args.date:
        sync_daily_stats(target_dates=[args.date])
    elif args.days:
        az_tz = timezone(timedelta(hours=-7))
        yesterday_az = datetime.now(az_tz).date() - timedelta(days=1)
        target_dates = [(yesterday_az - timedelta(days=i)).strftime("%Y-%m-%d") for i in range(args.days)][::-1]
        sync_daily_stats(target_dates=target_dates)
    else:
        sync_daily_stats()


if __name__ == "__main__":
    main()
