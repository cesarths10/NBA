# NBA Stats Project — Execution & Architecture Guide

This project scrapes NBA player rosters, daily boxscores, and career game logs from RealGM into a local SQLite database (`gamelogs.db`) and powers the **PropPulse NBA** Streamlit analytics dashboard (`app.py`).

## Prerequisites

Install all required Python packages:

```bash
pip install -r requirements.txt
```

## Project Architecture

| File | Purpose |
| :--- | :--- |
| `realgm_client.py` | Shared Cloudflare-resilient HTTP client (`curl_cffi` TLS fingerprint rotation + Selenium fallback), team mascot/abbreviation normalization, and adaptive HTML table parsers. |
| `players.py` | Scrapes the active NBA roster from RealGM into `players.csv` using atomic writes. |
| `stats.py` | Incrementally syncs daily boxscores (or full player career logs) into `gamelogs.db` with a self-healing season audit. |
| `app.py` | Streamlit web application (**PropPulse NBA**) for player logs, multi-horizon prop hit rates (L5/L10/L20/Season), and leaderboards. |
| `generate_schedule.py` | Standalone utility to scrape NBA team schedules into Excel. |
| `run_daily_update.bat` | End-to-end daily automation script (roster refresh → stats sync → Git commit & push) used by Windows Task Scheduler. |
| `run_players.bat` / `run_stats.bat` | Standalone Windows batch wrappers with automatic Python executable resolution. |
| `commit_db.bat` | Commits and pushes `gamelogs.db` and `players.csv` when changes are detected. |

---

## Execution Order

### 1. Player Data Collection

**Script:** `players.py` (or `run_players.bat`)

Scrapes the latest active NBA player roster from RealGM and writes `players.csv` atomically. Used to enrich game logs with verified player positions, rookies (`YOS = 0`), and current team metadata.

```bash
python players.py
```

**Output:** `players.csv`

---

### 2. Game Logs & Stats Collection

**Script:** `stats.py` (or `run_stats.bat`)

Synchronizes player game logs into `gamelogs.db` (`PRIMARY KEY (PlayerID, Date, Opponent, GameType)`).

- **Default Execution (Daily Incremental Refresh + Self-Healing Audit):**
  Automatically syncs a sliding 3-day lookback window (plus today if run at or after 18:00 MST) **and** audits the entire active season against `sync_completed_dates` to backfill any missed or incomplete game days automatically.
  ```bash
  python stats.py
  ```

- **Sync Specific Date or Past N Days:**
  ```bash
  python stats.py --date 2026-12-19
  python stats.py --days 5
  ```

- **Current Season Sync for All Players (Player-by-Player):**
  Fetches `Reg`, `Playoffs`, `Play-In`, and `Preseason` logs for every player in `players.csv` for the specified season:
  ```bash
  python stats.py --season 2026-27
  ```

- **Full Career Historical Backfill (2015–Present):**
  Only needed when rebuilding `gamelogs.db` from scratch:
  ```bash
  python stats.py --all-history
  ```

**Output:** `gamelogs.db`

---

### 3. Visualization Application

**Script:** `app.py`

Reads `gamelogs.db` and `players.csv` (with automatic cache invalidation on file modification) and launches the interactive PropPulse NBA dashboard.

```bash
streamlit run app.py
```

**Output:** Opens in your browser at `http://localhost:8501`.

---

### 4. Automated Daily Pipeline (Windows Task Scheduler)

**Script:** `run_daily_update.bat`

Runs all three stages in sequence:
1. Refreshes `players.csv` (`players.py`)
2. Runs incremental + self-healing game log sync (`stats.py`)
3. Commits and pushes `gamelogs.db` / `players.csv` to GitHub (`commit_db.bat`)

All `.bat` wrappers automatically resolve a real Python executable (`%LOCALAPPDATA%\Python\bin\python.exe` → `py` → `python`) to avoid Windows App Execution Alias stubs, and propagate non-zero exit codes on failure so Task Scheduler never reports silent failures as success.

---

### Optional: Schedule Generation

**Script:** `generate_schedule.py`

Scrapes NBA team schedules from RealGM using the shared Cloudflare-resilient client and adaptive column detection:

```bash
python generate_schedule.py --year 2027 --verbose
```

**Output:** `2027-Schedules-Extracted.xlsx`

---

## Scraping Resilience & Data Integrity Logic

### Cloudflare Bypass & Fingerprint Rotation (`realgm_client.py`)
- Uses `curl_cffi` with automatic browser TLS fingerprint rotation (`chrome`, `safari`, `chrome136`, `chrome131`).
- Detects both HTTP `403`/`429`/`503` responses and Cloudflare interstitial challenge pages (`Just a moment...`) and automatically rotates fingerprints with backoff before falling back to headless Selenium when needed.

### Adaptive HTML Table Parsing
RealGM periodically alters table CSS classes, column order, or column sets across roster, boxscore, and game log pages. All scrapers avoid hardcoded column indices and instead use adaptive header resolution:
- **Header & `data-th` Dual Lookup:** Reads leaf headers from `<thead>` (including multi-row headers), first-row `<th>` headers, and responsive `td[data-th]` attributes simultaneously.
- **Boxscore Format Tolerance:** Dynamically matches column aliases (e.g., `Min`/`MIN`/`MP`, `Off`/`ORB`, `Def`/`DRB`, `TO`/`TOV`, `Status`/`Role`), supports **both** combined shooting columns (`FGM-A`, `3PM-A`, `FTM-A`) and split shooting columns (`FGM`/`FGA`/`FG%`), safely ignores extra columns (e.g., `+/-`, `GmSc`), and filters out `DNP`/inactive and `<tfoot>` total rows.
- **Linescore & Overtime Support:** Dynamically detects linescore tables across regulation and multi-overtime games (`OT`, `2OT`, etc.) and matches `W`/`L` outcomes by normalized team mascot with URL-slug fallback.
- **Flexible Date & Team Normalization:** Parses multiple date formats (`MM/DD/YYYY`, `YYYY-MM-DD`, `Mon DD, YYYY`) and normalizes full franchise names, city names, URL slugs, and 3-letter abbreviations to standard NBA mascots.

### Self-Healing Season Audit (`sync_completed_dates`)
- Tracks verified complete game dates in the `sync_completed_dates` SQLite table.
- On every scoreboard fetch, compares parsed boxscores against both the scoreboard boxscore links and unplayed game cards (`table.game.unplayed`). A past date is only marked complete when **zero** unplayed games remain and every boxscore parses cleanly.
- If a scheduled run fails, runs while late West Coast games are still in progress, or misses a multi-day window, the next run automatically detects and backfills all unverified dates from the start of the active season.
