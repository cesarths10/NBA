"""Shared RealGM HTTP client, team normalization, and adaptive HTML table parsing utilities."""

import re
import time
from typing import Iterable, Optional
from urllib.parse import urljoin

import pandas as pd
import requests
from bs4 import BeautifulSoup, Tag

BASE_URL = "https://basketball.realgm.com"

# Ordered list of curl_cffi browser fingerprints to try against Cloudflare protection
IMPERSONATE_TARGETS = ("chrome", "safari", "chrome136", "chrome131")

# Default fallback desktop User-Agent for standard requests and Selenium
DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/136.0.0.0 Safari/537.36"
)

# Master mapping of NBA franchise full names to standardized short mascot names in database
TEAM_MASCOT_MAP = {
    "Atlanta Hawks": "Hawks",
    "Boston Celtics": "Celtics",
    "Brooklyn Nets": "Nets",
    "Charlotte Hornets": "Hornets",
    "Chicago Bulls": "Bulls",
    "Cleveland Cavaliers": "Cavaliers",
    "Dallas Mavericks": "Mavericks",
    "Denver Nuggets": "Nuggets",
    "Detroit Pistons": "Pistons",
    "Golden State Warriors": "Warriors",
    "Houston Rockets": "Rockets",
    "Indiana Pacers": "Pacers",
    "Los Angeles Clippers": "Clippers",
    "LA Clippers": "Clippers",
    "L.A. Clippers": "Clippers",
    "Los Angeles Lakers": "Lakers",
    "LA Lakers": "Lakers",
    "L.A. Lakers": "Lakers",
    "Memphis Grizzlies": "Grizzlies",
    "Miami Heat": "Heat",
    "Milwaukee Bucks": "Bucks",
    "Minnesota Timberwolves": "Timberwolves",
    "New Orleans Pelicans": "Pelicans",
    "New York Knicks": "Knicks",
    "Oklahoma City Thunder": "Thunder",
    "Orlando Magic": "Magic",
    "Philadelphia 76ers": "Sixers",
    "Philadelphia Sixers": "Sixers",
    "Phoenix Suns": "Suns",
    "Portland Trail Blazers": "Trail Blazers",
    "Sacramento Kings": "Kings",
    "San Antonio Spurs": "Spurs",
    "Toronto Raptors": "Raptors",
    "Utah Jazz": "Jazz",
    "Washington Wizards": "Wizards",
}

# Additional city-name, abbreviation, and URL-slug aliases mapped to standardized mascots
TEAM_ALIAS_MAP = {
    "atlanta": "Hawks",
    "atl": "Hawks",
    "boston": "Celtics",
    "bos": "Celtics",
    "brooklyn": "Nets",
    "bkn": "Nets",
    "brk": "Nets",
    "charlotte": "Hornets",
    "cha": "Hornets",
    "cho": "Hornets",
    "chicago": "Bulls",
    "chi": "Bulls",
    "cleveland": "Cavaliers",
    "cle": "Cavaliers",
    "dallas": "Mavericks",
    "dal": "Mavericks",
    "denver": "Nuggets",
    "den": "Nuggets",
    "detroit": "Pistons",
    "det": "Pistons",
    "golden state": "Warriors",
    "gsw": "Warriors",
    "gos": "Warriors",
    "gs": "Warriors",
    "houston": "Rockets",
    "hou": "Rockets",
    "indiana": "Pacers",
    "ind": "Pacers",
    "la clippers": "Clippers",
    "l.a. clippers": "Clippers",
    "los angeles clippers": "Clippers",
    "lac": "Clippers",
    "la lakers": "Lakers",
    "l.a. lakers": "Lakers",
    "los angeles lakers": "Lakers",
    "lal": "Lakers",
    "memphis": "Grizzlies",
    "mem": "Grizzlies",
    "miami": "Heat",
    "mia": "Heat",
    "milwaukee": "Bucks",
    "mil": "Bucks",
    "minnesota": "Timberwolves",
    "min": "Timberwolves",
    "new orleans": "Pelicans",
    "nop": "Pelicans",
    "noh": "Pelicans",
    "no": "Pelicans",
    "new york": "Knicks",
    "nyk": "Knicks",
    "ny": "Knicks",
    "oklahoma city": "Thunder",
    "okc": "Thunder",
    "orlando": "Magic",
    "orl": "Magic",
    "philadelphia": "Sixers",
    "phila": "Sixers",
    "phi": "Sixers",
    "76ers": "Sixers",
    "phoenix": "Suns",
    "phx": "Suns",
    "pho": "Suns",
    "portland": "Trail Blazers",
    "por": "Trail Blazers",
    "blazers": "Trail Blazers",
    "sacramento": "Kings",
    "sac": "Kings",
    "san antonio": "Spurs",
    "sas": "Spurs",
    "san": "Spurs",
    "sa": "Spurs",
    "toronto": "Raptors",
    "tor": "Raptors",
    "utah": "Jazz",
    "uta": "Jazz",
    "uth": "Jazz",
    "washington": "Wizards",
    "was": "Wizards",
    "wsh": "Wizards",
}

KNOWN_MASCOTS = set(TEAM_MASCOT_MAP.values())


def clean_mascot(name: str) -> str:
    """Normalize a full team name, city name, abbreviation, or URL slug to its standard NBA mascot."""
    if name is None:
        return ""
    raw = str(name).strip()
    if not raw:
        return ""

    # Strip trailing record/annotations like "San Antonio Spurs (12-5)" or "Depth Chart"
    cleaned = re.sub(r"\s*\([^)]*\)\s*", " ", raw)
    cleaned = re.sub(r"\s*Depth Chart\s*$", "", cleaned, flags=re.I)
    cleaned = cleaned.replace("-", " ")
    cleaned = re.sub(r"\s+", " ", cleaned).strip()

    if cleaned in TEAM_MASCOT_MAP:
        return TEAM_MASCOT_MAP[cleaned]

    lowered = cleaned.lower()
    if lowered in TEAM_ALIAS_MAP:
        return TEAM_ALIAS_MAP[lowered]

    # Match against full franchise names or mascots (case-insensitive)
    for full, mascot in TEAM_MASCOT_MAP.items():
        if full.lower() == lowered or mascot.lower() == lowered:
            return mascot

    # Substring fallback for headings containing franchise names (e.g. "Houston Rockets Box Score")
    for full, mascot in TEAM_MASCOT_MAP.items():
        if full.lower() in lowered:
            return mascot

    # Exact word-boundary mascot fallback (e.g. "Spurs" inside heading)
    for mascot in KNOWN_MASCOTS:
        if re.search(rf"\b{re.escape(mascot.lower())}\b", lowered):
            return mascot

    return raw


def is_cloudflare_challenge(html: str) -> bool:
    """Detect Cloudflare interstitial challenge pages that should trigger a fingerprint retry."""
    if not html:
        return True
    head = html[:4000].lower()
    markers = (
        "<title>just a moment...</title>",
        "cf-browser-verification",
        "challenge-platform",
        "attention required! | cloudflare",
    )
    return any(m in head for m in markers)


class RealGMClient:
    """Cloudflare-resilient HTTP client wrapping curl_cffi with automatic fingerprint rotation."""

    def __init__(
        self,
        targets: Iterable[str] = IMPERSONATE_TARGETS,
        timeout: int = 20,
        max_retries: int = 2,
    ):
        self.targets = list(targets)
        self.timeout = timeout
        self.max_retries = max_retries
        self._target_idx = 0
        self._cffi_available = False
        self._cffi_requests = None
        try:
            from curl_cffi import requests as cffi_requests

            self._cffi_requests = cffi_requests
            self._cffi_available = True
        except ImportError:
            self._cffi_available = False

        self.session = self._build_session(self._target_idx)

    def _build_session(self, target_idx: int):
        if self._cffi_available and self.targets:
            target = self.targets[target_idx % len(self.targets)]
            return self._cffi_requests.Session(impersonate=target)
        s = requests.Session()
        s.headers.update({"User-Agent": DEFAULT_USER_AGENT})
        return s

    @property
    def current_target(self) -> str:
        if self._cffi_available and self.targets:
            return self.targets[self._target_idx % len(self.targets)]
        return "requests"

    def _rotate_session(self) -> bool:
        """Advance to the next browser fingerprint if available."""
        if not self._cffi_available or len(self.targets) <= 1:
            return False
        self._target_idx = (self._target_idx + 1) % len(self.targets)
        self.session = self._build_session(self._target_idx)
        return True

    def get(
        self,
        url: str,
        timeout: Optional[int] = None,
        require_table: bool = False,
    ) -> Optional[requests.Response]:
        """Fetch a URL with automatic retry and browser fingerprint rotation on 403/Cloudflare."""
        req_timeout = timeout or self.timeout
        attempts = max(self.max_retries, len(self.targets)) if self._cffi_available else self.max_retries

        last_resp = None
        for attempt in range(attempts):
            try:
                resp = self.session.get(url, timeout=req_timeout)
                last_resp = resp
                if resp.status_code == 200 and not is_cloudflare_challenge(resp.text):
                    if not require_table or "<table" in resp.text.lower():
                        return resp
                if resp.status_code in (403, 429, 503) or (
                    resp.status_code == 200 and is_cloudflare_challenge(resp.text)
                ):
                    self._rotate_session()
                    time.sleep(0.4 * (attempt + 1))
                elif resp.status_code >= 500:
                    time.sleep(0.5 * (attempt + 1))
                else:
                    return resp
            except Exception:
                self._rotate_session()
                time.sleep(0.5 * (attempt + 1))
        return last_resp

    def get_html(
        self,
        url: str,
        timeout: Optional[int] = None,
        require_table: bool = False,
    ) -> str:
        """Return page HTML string if successfully fetched, otherwise empty string."""
        resp = self.get(url, timeout=timeout, require_table=require_table)
        if resp is not None and resp.status_code == 200 and not is_cloudflare_challenge(resp.text):
            return resp.text
        return ""


def fetch_htmls_selenium(
    urls: list[str],
    timeout: int = 30,
    wait_selector: str = "table tbody tr",
    wait_seconds: int = 8,
) -> list[str]:
    """Fallback headless Chrome scraper using Selenium when HTTP fetching fails."""
    try:
        from selenium import webdriver
        from selenium.common.exceptions import TimeoutException, WebDriverException
        from selenium.webdriver.chrome.options import Options
        from selenium.webdriver.chrome.service import Service as ChromeService
        from selenium.webdriver.common.by import By
        from selenium.webdriver.support import expected_conditions as EC
        from selenium.webdriver.support.ui import WebDriverWait
        from webdriver_manager.chrome import ChromeDriverManager
    except ImportError:
        return [""] * len(urls)

    chrome_options = Options()
    chrome_options.add_argument("--incognito")
    chrome_options.add_argument("--headless=new")
    chrome_options.add_argument("--no-sandbox")
    chrome_options.add_argument("--disable-dev-shm-usage")
    chrome_options.add_argument("--disable-gpu")
    chrome_options.add_argument("--disable-blink-features=AutomationControlled")
    chrome_options.add_experimental_option("excludeSwitches", ["enable-automation"])
    chrome_options.add_experimental_option("useAutomationExtension", False)
    chrome_options.add_argument(f"user-agent={DEFAULT_USER_AGENT}")

    driver = None
    results = []
    try:
        driver = webdriver.Chrome(
            service=ChromeService(ChromeDriverManager().install()),
            options=chrome_options,
        )
        driver.set_page_load_timeout(timeout)
        driver.implicitly_wait(2)

        for url in urls:
            try:
                driver.get(url)
                if wait_selector:
                    try:
                        WebDriverWait(driver, wait_seconds).until(
                            EC.presence_of_element_located((By.CSS_SELECTOR, wait_selector))
                        )
                    except TimeoutException:
                        pass
                results.append(driver.page_source or "")
            except Exception:
                results.append("")
            time.sleep(0.5)
    except WebDriverException:
        results = [""] * len(urls)
    finally:
        if driver is not None:
            try:
                driver.quit()
            except Exception:
                pass
    return results


# ---------------------------------------------------------------------------
# Adaptive HTML table extraction & stat normalization helpers
# ---------------------------------------------------------------------------

def normalize_header_key(text: str) -> str:
    """Normalize a table header or data-th label for case- and punctuation-insensitive matching."""
    if text is None:
        return ""
    s = str(text).strip().lower()
    s = re.sub(r"\s+", " ", s)
    return s


def extract_table_headers(table: Tag) -> list[str]:
    """
    Extract column headers from a BeautifulSoup <table> robustly across layout variants:
    1. Multi-row or single-row <thead> (uses the leaf header row with the most columns).
    2. First <tr> containing <th> cells when <thead> is omitted.
    3. Fallback to data-th attributes on the first data row's <td> cells.
    """
    thead = table.find("thead")
    if thead:
        header_rows = thead.find_all("tr")
        if header_rows:
            # Prefer the last header row (leaf headers in grouped tables), or the widest row
            best_row = max(
                header_rows,
                key=lambda r: (len(r.find_all(["th", "td"])), header_rows.index(r)),
            )
            headers = [cell.get_text(" ", strip=True) for cell in best_row.find_all(["th", "td"])]
            if any(headers):
                return headers

    # Fallback: check the first few rows for header-only <th> rows
    for tr in table.find_all("tr")[:3]:
        ths = tr.find_all("th")
        tds = tr.find_all("td")
        if ths and not tds:
            headers = [th.get_text(" ", strip=True) for th in ths]
            if any(headers):
                return headers

    # Fallback: infer headers from responsive td[data-th] attributes on first data row
    tbody = table.find("tbody") or table
    for tr in tbody.find_all("tr"):
        tds = tr.find_all("td")
        if tds:
            data_ths = [td.get("data-th", "").strip() for td in tds]
            if any(data_ths):
                return data_ths
            return [f"col_{i}" for i in range(len(tds))]

    return []


def iter_table_body_rows(table: Tag) -> list[Tag]:
    """Return data <tr> elements from a table, skipping <thead>, <tfoot>, and header-only rows."""
    tbody = table.find("tbody")
    if tbody:
        candidate_rows = tbody.find_all("tr")
    else:
        tfoot = table.find("tfoot")
        tfoot_trs = set(tfoot.find_all("tr")) if tfoot else set()
        thead = table.find("thead")
        thead_trs = set(thead.find_all("tr")) if thead else set()
        candidate_rows = [
            tr for tr in table.find_all("tr")
            if tr not in thead_trs and tr not in tfoot_trs
        ]

    data_rows = []
    for tr in candidate_rows:
        tds = tr.find_all("td")
        if not tds:
            continue
        data_rows.append(tr)
    return data_rows


def row_cells_to_map(tr: Tag, headers: list[str]) -> tuple[dict[str, Tag], list[Tag]]:
    """
    Build a normalized lookup map from column name -> <td> Tag for a single table row.
    Combines positional header mapping AND responsive td[data-th] attributes so either
    format (or a mix of both) resolves cleanly.
    """
    tds = tr.find_all("td")
    cell_map: dict[str, Tag] = {}

    for idx, td in enumerate(tds):
        if idx < len(headers):
            h_key = normalize_header_key(headers[idx])
            if h_key and h_key not in cell_map:
                cell_map[h_key] = td

        data_th = td.get("data-th")
        if data_th:
            dt_key = normalize_header_key(data_th)
            if dt_key and dt_key not in cell_map:
                cell_map[dt_key] = td

    return cell_map, tds


def get_cell_by_aliases(cell_map: dict[str, Tag], aliases: Iterable[str]) -> Optional[Tag]:
    """Return the first matching <td> Tag from cell_map for any of the provided header aliases."""
    for alias in aliases:
        key = normalize_header_key(alias)
        if key in cell_map:
            return cell_map[key]
    return None


def get_text_by_aliases(cell_map: dict[str, Tag], aliases: Iterable[str], default: str = "") -> str:
    """Return stripped text of the first matching column alias, or default if absent."""
    td = get_cell_by_aliases(cell_map, aliases)
    return td.get_text(" ", strip=True) if td is not None else default


def split_made_attempted(val: str) -> tuple[int, int, float]:
    """Parse 'M-A' shooting strings (e.g. '8-15') into (made, attempted, pct)."""
    if not val:
        return 0, 0, 0.0
    m = re.match(r"^\s*(\d+)\s*[-/]\s*(\d+)\s*$", str(val))
    if not m:
        return 0, 0, 0.0
    made = int(m.group(1))
    att = int(m.group(2))
    pct = round(made / att, 3) if att > 0 else 0.0
    return made, att, pct


def parse_int(val, default: int = 0) -> int:
    """Safely coerce a table cell string to int."""
    if val is None:
        return default
    s = str(val).strip().replace(",", "")
    if not s or s in ("-", "--", "N/A"):
        return default
    try:
        return int(float(s))
    except (ValueError, TypeError):
        return default


def parse_float(val, default: float = 0.0) -> float:
    """Safely coerce a table cell string to float (handles leading-dot percentages like '.500')."""
    if val is None:
        return default
    s = str(val).strip().replace(",", "").replace("%", "")
    if not s or s in ("-", "--", "N/A"):
        return default
    try:
        return float(s)
    except (ValueError, TypeError):
        return default


def normalize_minutes(val: str) -> str:
    """Normalize minutes format (e.g. '06:20' -> '6:20', '34:05' -> '34:05')."""
    if val is None:
        return ""
    s = str(val).strip()
    return re.sub(r"^0(\d:)", r"\1", s)


def extract_player_id(href: str) -> Optional[int]:
    """Extract numeric RealGM PlayerID from a player Summary or GameLogs href."""
    if not href:
        return None
    m = re.search(r"/(?:Summary|GameLogs)/(\d+)", href, flags=re.I)
    if m:
        return int(m.group(1))
    # Fallback: trailing numeric segment
    m_end = re.search(r"/(\d+)/?$", href)
    if m_end:
        return int(m_end.group(1))
    return None


def parse_flexible_dates(series: pd.Series) -> pd.Series:
    """
    Parse date strings across multiple common RealGM formats:
    MM/DD/YYYY, YYYY-MM-DD, 'Oct 21, 2026', etc.
    """
    # Try MM/DD/YYYY first (RealGM's primary GameLogs format)
    parsed = pd.to_datetime(series, errors="coerce", format="%m/%d/%Y")
    missing = parsed.isna()
    if missing.any():
        for fmt in ("%Y-%m-%d", "%b %d, %Y", "%B %d, %Y", "%m-%d-%Y"):
            still_missing = parsed.isna()
            if not still_missing.any():
                break
            parsed.loc[still_missing] = pd.to_datetime(
                series.loc[still_missing], errors="coerce", format=fmt
            )
    still_missing = parsed.isna()
    if still_missing.any():
        parsed.loc[still_missing] = pd.to_datetime(series.loc[still_missing], errors="coerce")
    return parsed


def resolve_url(href: str, base: str = BASE_URL) -> str:
    """Convert relative RealGM URLs to absolute URLs."""
    if not href:
        return ""
    return urljoin(base, href) if href.startswith("/") else href
