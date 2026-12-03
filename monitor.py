"""
Client Site Monitor
--------------------
Checks uptime (every run) and, in "full" mode, SSL certificate expiry and
domain (WHOIS) expiry for every enabled site listed in the "Monitors" tab of
the Google Sheet.

The Sheet is the single source of truth for:
  - Which sites are monitored (the "Monitors" tab -- add/remove/pause rows
    there, no code or GitHub changes needed)
  - Who gets alerted (the "Settings" tab)
  - Current + historical state (the "Status" tab), which is what lets alerts
    persist across GitHub Actions runs, since each run starts on a fresh
    machine with nothing saved locally.
  - Open/closed outages (the "Incidents" tab), which powers the dashboard's
    incident history and per-site uptime % /history bar.

Alerts go to:
  - Email (Gmail/Workspace SMTP), to every address listed in the Sheet's
    "Settings" tab
  - Slack, via two Zapier webhook URLs (one for downtime, one for expiry)

On the very first run for a given site, we just record its current state as
the baseline -- we don't fire an alert, since we have nothing to compare
against yet.
"""

import os
import re
import json
import socket
import ssl
import smtplib
import time
from datetime import datetime, timezone, timedelta
from email.mime.text import MIMEText
from zoneinfo import ZoneInfo

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry
import gspread
from google.oauth2.service_account import Credentials

try:
    import whois  # python-whois
except ImportError:
    whois = None

# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------

SPREADSHEET_ID = "1kGXRxCouDyVG_I_FNn0ERpTnsoxgKSjKfdUoDQ6i_ns"
MONITORS_SHEET_NAME = "Monitors"
STATUS_SHEET_NAME = "Status"
SETTINGS_SHEET_NAME = "Settings"
HISTORY_SHEET_NAME = "History"
INCIDENTS_SHEET_NAME = "Incidents"

MAINTENANCE_SHEET_NAME = "Maintenance"

STATUS_HEADERS = [
    "Name", "URL", "Status", "Last Checked (UTC)", "Consecutive Fails",
    "SSL Expiry Date", "SSL Days Left", "Domain Expiry Date", "Domain Days Left",
    "Alerted Thresholds", "Response (ms)", "Slow Streak", "Detail", "SSL Issuer",
]

# Optional per-site columns on the Monitors tab (added to the header row
# automatically if missing; blank = feature off for that site).
MONITOR_OPTIONAL_HEADERS = ["Must Contain", "Must Not Contain", "Slow Above (ms)"]

MAINTENANCE_HEADERS = [
    "Site (exact name, or ALL)", "Start (UK time, YYYY-MM-DD HH:MM)",
    "End (UK time, YYYY-MM-DD HH:MM)", "Note",
]

# One row per site per check -- a human-readable log in the Sheet. The
# dashboard's history now comes from the Worker's D1 database instead.
# Pruned back to HISTORY_RETENTION_DAYS once a day (in "full" mode).
HISTORY_HEADERS = ["Name", "Timestamp (UTC)", "Status", "Detail", "Response (ms)"]
HISTORY_RETENTION_DAYS = 35
# Closed incidents are kept a year (a few hundred rows), so the dashboard can
# show yearly incident counts and the Sheet doubles as a Google copy.
INCIDENT_RETENTION_DAYS = 365

# One row per outage. Opened when a site first goes DOWN, closed when it
# recovers. Open incidents (no End date yet) are always kept regardless of
# age; only closed ones get pruned.
INCIDENTS_HEADERS = ["Name", "Start (UTC)", "End (UTC)", "Duration (min)", "Detail"]

EXPIRY_THRESHOLDS = [30, 14, 7, 1]  # days -- alert once when crossing each of these

# Checks run every 3 minutes. How many consecutive failed checks before we
# send a repeat "still down" reminder, so a long outage doesn't go silent.
# 80 * 3min = ~4 hours between reminders.
STILL_DOWN_REPEAT_EVERY = 80

CHECK_MODE = os.environ.get("CHECK_MODE", "full")  # "uptime" or "full"

# UK second-level domains where the "registrable domain" is 3 labels, not 2
# (e.g. jacksonelectrical.co.uk, not just electrical.co.uk)
UK_SLDS = {"co.uk", "org.uk", "gov.uk", "ac.uk", "net.uk", "sch.uk", "me.uk"}

# fetch_site() retry tuning: a few attempts with a short pause, so a single
# dropped connection/DNS hiccup on our end doesn't trigger a false DOWN
# alert that would've self-resolved by the next cycle anyway.
HTTP_CHECK_ATTEMPTS = 3
HTTP_RETRY_DELAY_SECONDS = 5

# Detail string check_site() returns for a SiteGround bot-block (counted as
# UP). main() and the dashboard both key off this exact text.
SG_BLOCK_DETAIL = "HTTP 403 (SiteGround bot block)"

# Sites whose host blocks generic "datacenter-class" traffic aggressively
# enough to drop the connection outright (not just serve a 403) -- confirmed
# on MZR from both the TrueNAS and GitHub Actions. UptimeRobot's checks
# aren't blocked there, so for these we ask UptimeRobot's API what it saw
# instead of making our own HTTP request. Map: our Monitors-tab name ->
# UptimeRobot monitor ID.
UPTIMEROBOT_UNKNOWN_DETAIL = "UptimeRobot monitor paused -- status unknown"

UPTIMEROBOT_MONITOR_IDS = {
    "MZR (Blocked Drains Birmingham)": 795514069,
}

# Minimum pause between two RDAP queries to the same registry server.
# Nominet starts refusing connections after ~8 back-to-back lookups.
RDAP_MIN_GAP_SECONDS = 3

# Cloudflare Worker: second check location + D1 history store. If either env
# var is missing, the monitor still works -- just without confirmation and
# without sending history to the dashboard.
WORKER_URL = os.environ.get("WORKER_URL", "https://client-site-monitor-worker.john-7d8.workers.dev")
PROBE_KEY = os.environ.get("PROBE_KEY", "")

# Response time above this (unless the site sets "Slow Above (ms)") counts
# as slow; SLOW_STREAK_ALERT slow checks in a row (5 x 3 min = 15 min) posts a quiet note.
DEFAULT_SLOW_MS = 10000
SLOW_STREAK_ALERT = 5

# Text that only appears on a host's "account suspended" placeholder page.
SUSPENDED_MARKERS = (
    "/cgi-sys/suspendedpage", "this account has been suspended",
    "account suspended", "this website is currently suspended",
)

BROWSER_HEADERS = {
    # A realistic browser UA -- some WAFs (Wordfence, Cloudflare bot rules)
    # return 403 to anything that self-identifies as a bot/monitor.
    "User-Agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                   "AppleWebKit/537.36 (KHTML, like Gecko) "
                   "Chrome/126.0.0.0 Safari/537.36"),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-GB,en;q=0.9",
}


# ---------------------------------------------------------------------------
# Google Sheets helpers
# ---------------------------------------------------------------------------

def get_sheets_client():
    creds_json = json.loads(os.environ["GOOGLE_SERVICE_ACCOUNT_KEY"])
    scopes = ["https://www.googleapis.com/auth/spreadsheets"]
    creds = Credentials.from_service_account_info(creds_json, scopes=scopes)
    return gspread.authorize(creds)


def ensure_worksheets(spreadsheet):
    titles = [ws.title for ws in spreadsheet.worksheets()]

    if MONITORS_SHEET_NAME not in titles:
        ws = spreadsheet.add_worksheet(title=MONITORS_SHEET_NAME, rows=200, cols=3)
        ws.append_row(["Name", "URL", "Enabled"])
        # One-time migration: seed from monitors.json if it exists, so the
        # existing site list doesn't need retyping into the Sheet.
        if os.path.exists("monitors.json"):
            with open("monitors.json") as f:
                seed = json.load(f)
            rows = [[m["name"], m["url"], "TRUE" if m.get("enabled", True) else "FALSE"] for m in seed]
            if rows:
                ws.append_rows(rows)

    if STATUS_SHEET_NAME not in titles:
        ws = spreadsheet.add_worksheet(title=STATUS_SHEET_NAME, rows=200, cols=len(STATUS_HEADERS))
        ws.append_row(STATUS_HEADERS)

    if SETTINGS_SHEET_NAME not in titles:
        ws = spreadsheet.add_worksheet(title=SETTINGS_SHEET_NAME, rows=50, cols=2)
        ws.append_row(["Alert Emails (one per row, add/remove any time)"])
        default_email = os.environ.get("ALERT_EMAIL", "")
        if default_email:
            ws.append_row([default_email])

    if HISTORY_SHEET_NAME not in titles:
        ws = spreadsheet.add_worksheet(title=HISTORY_SHEET_NAME, rows=1000, cols=len(HISTORY_HEADERS))
        ws.append_row(HISTORY_HEADERS)

    if INCIDENTS_SHEET_NAME not in titles:
        ws = spreadsheet.add_worksheet(title=INCIDENTS_SHEET_NAME, rows=500, cols=len(INCIDENTS_HEADERS))
        ws.append_row(INCIDENTS_HEADERS)

    if MAINTENANCE_SHEET_NAME not in titles:
        ws = spreadsheet.add_worksheet(title=MAINTENANCE_SHEET_NAME, rows=100, cols=len(MAINTENANCE_HEADERS))
        ws.append_row(MAINTENANCE_HEADERS)

    # Columns added after the tabs were first created: extend header rows
    # (never reorder or overwrite headers someone already has).
    extend_header_row(spreadsheet.worksheet(STATUS_SHEET_NAME), STATUS_HEADERS)
    extend_header_row(spreadsheet.worksheet(HISTORY_SHEET_NAME), HISTORY_HEADERS)
    extend_header_row(spreadsheet.worksheet(MONITORS_SHEET_NAME), MONITOR_OPTIONAL_HEADERS)


def extend_header_row(ws, wanted):
    """Appends any header in `wanted` that row 1 doesn't have yet."""
    current = [h.strip() for h in ws.row_values(1)]
    missing = [h for h in wanted if h not in current]
    if not missing:
        return
    start = len(current) + 1
    if ws.col_count < start + len(missing) - 1:
        ws.add_cols(start + len(missing) - 1 - ws.col_count)
    ws.update(range_name=gspread.utils.rowcol_to_a1(1, start), values=[missing])
    print(f"{ws.title}: added column(s) {', '.join(missing)}")


def _int_or_none(value):
    try:
        return int(str(value).replace(",", "").strip())
    except ValueError:
        return None


def load_monitors(spreadsheet):
    ws = spreadsheet.worksheet(MONITORS_SHEET_NAME)
    records = ws.get_all_records()
    monitors = []
    for row in records:
        name = str(row.get("Name", "")).strip()
        url = str(row.get("URL", "")).strip()
        if not name or not url:
            continue
        enabled = str(row.get("Enabled", "TRUE")).strip().upper() != "FALSE"
        monitors.append({
            "name": name, "url": url, "enabled": enabled,
            # Several phrases can be separated with ";" -- all must match.
            "must_contain": [p.strip() for p in str(row.get("Must Contain", "")).split(";") if p.strip()],
            "must_not_contain": [p.strip() for p in str(row.get("Must Not Contain", "")).split(";") if p.strip()],
            "slow_ms": _int_or_none(row.get("Slow Above (ms)", "")) or DEFAULT_SLOW_MS,
        })
    return monitors  # disabled ones included; main() filters them


def load_maintenance(spreadsheet, now_utc):
    """Names of sites in a maintenance window right now ("ALL" = every
    site), plus every window that hasn't ended yet (for the dashboard)."""
    try:
        ws = spreadsheet.worksheet(MAINTENANCE_SHEET_NAME)
    except gspread.WorksheetNotFound:
        return set(), []
    uk = ZoneInfo("Europe/London")
    active, windows = set(), []
    for row in ws.get_all_values()[1:]:
        row = (row + [""] * 4)[:4]
        site, start_s, end_s, note = (c.strip() for c in row)
        if not site:
            continue
        try:
            start = datetime.strptime(start_s, "%Y-%m-%d %H:%M").replace(tzinfo=uk)
            end = datetime.strptime(end_s, "%Y-%m-%d %H:%M").replace(tzinfo=uk)
        except ValueError:
            print(f"Maintenance row for '{site}' skipped: dates must look like 2026-12-24 22:00")
            continue
        if end <= now_utc:
            continue
        windows.append({"site": site, "start": start.astimezone(timezone.utc).isoformat(),
                        "end": end.astimezone(timezone.utc).isoformat(), "note": note})
        if start <= now_utc:
            active.add(site)
    return active, windows


def load_alert_emails(spreadsheet):
    ws = spreadsheet.worksheet(SETTINGS_SHEET_NAME)
    values = ws.col_values(1)[1:]  # skip header row
    emails = [v.strip() for v in values if v.strip() and "@" in v]
    if not emails:
        fallback = os.environ.get("ALERT_EMAIL")
        emails = [fallback] if fallback else []
    return emails


def load_previous_status(spreadsheet):
    ws = spreadsheet.worksheet(STATUS_SHEET_NAME)
    records = ws.get_all_records()
    # Map monitor name -> (row number in sheet, record dict)
    # Row 1 is the header, so first data row is row 2.
    return ws, {row["Name"]: (i + 2, row) for i, row in enumerate(records)}


def load_open_incidents(spreadsheet):
    """Returns (worksheet, {name: (row_num, start_str)}) for incidents with
    no End (UTC) value yet -- i.e. still ongoing. Row 1 is the header."""
    ws = spreadsheet.worksheet(INCIDENTS_SHEET_NAME)
    all_values = ws.get_all_values()
    open_incidents = {}
    for i, row in enumerate(all_values[1:], start=2):
        if len(row) < 3:
            continue
        name, start_str, end_str = row[0], row[1], row[2]
        if name and not end_str:
            open_incidents[name] = (i, start_str, row[4] if len(row) > 4 else "")
    return ws, open_incidents


def close_incident(ws, row_num, start_str, end_str):
    """Fills in the End (UTC) and Duration (min) columns for an incident row."""
    try:
        start = datetime.strptime(start_str, "%Y-%m-%d %H:%M UTC").replace(tzinfo=timezone.utc)
        end = datetime.strptime(end_str, "%Y-%m-%d %H:%M UTC").replace(tzinfo=timezone.utc)
        duration = str(int((end - start).total_seconds() // 60))
    except ValueError:
        duration = ""
    ws.update(range_name=f"C{row_num}:D{row_num}", values=[[end_str, duration]])


def prune_history(spreadsheet, retention_days=HISTORY_RETENTION_DAYS):
    """Deletes History rows older than retention_days. Runs once a day (full
    mode only) since it re-reads and rewrites the whole tab -- no need to pay
    that cost on every 3-min uptime check."""
    ws = spreadsheet.worksheet(HISTORY_SHEET_NAME)
    all_values = ws.get_all_values()
    if len(all_values) <= 1:
        return  # just the header, nothing to prune

    header, rows = all_values[0], all_values[1:]
    cutoff = datetime.now(timezone.utc) - timedelta(days=retention_days)

    kept = []
    for row in rows:
        timestamp = row[1] if len(row) > 1 else ""
        try:
            row_time = datetime.strptime(timestamp, "%Y-%m-%d %H:%M UTC").replace(tzinfo=timezone.utc)
        except ValueError:
            kept.append(row)  # can't parse it -- keep it rather than risk losing data
            continue
        if row_time >= cutoff:
            kept.append(row)

    if len(kept) != len(rows):
        ws.clear()
        ws.append_row(header)
        if kept:
            ws.append_rows(kept)
        print(f"History pruned: {len(rows) - len(kept)} rows older than {retention_days} days removed")


def prune_incidents(spreadsheet, retention_days=INCIDENT_RETENTION_DAYS):
    """Deletes CLOSED incidents (End (UTC) set) older than retention_days.
    Open incidents are kept regardless of age -- we never want to lose track
    of an outage that's still ongoing."""
    ws = spreadsheet.worksheet(INCIDENTS_SHEET_NAME)
    all_values = ws.get_all_values()
    if len(all_values) <= 1:
        return

    header, rows = all_values[0], all_values[1:]
    cutoff = datetime.now(timezone.utc) - timedelta(days=retention_days)

    kept = []
    for row in rows:
        end_str = row[2] if len(row) > 2 else ""
        if not end_str:
            kept.append(row)  # still open -- always keep
            continue
        try:
            end_time = datetime.strptime(end_str, "%Y-%m-%d %H:%M UTC").replace(tzinfo=timezone.utc)
        except ValueError:
            kept.append(row)  # can't parse it -- keep it rather than risk losing data
            continue
        if end_time >= cutoff:
            kept.append(row)

    if len(kept) != len(rows):
        ws.clear()
        ws.append_row(header)
        if kept:
            ws.append_rows(kept)
        print(f"Incidents pruned: {len(rows) - len(kept)} closed rows older than {retention_days} days removed")


def format_duration(delta):
    """'3h 20m' / '2d 4h' style text for alert messages."""
    mins = int(delta.total_seconds() // 60)
    if mins < 60:
        return f"{mins}m"
    hrs, mins = divmod(mins, 60)
    if hrs < 24:
        return f"{hrs}h {mins}m"
    days, hrs = divmod(hrs, 24)
    return f"{days}d {hrs}h"


def keep_last_good(result, prev_date):
    """(date_str, days_left) from a fresh SSL/domain check. If the lookup
    failed (ERROR/UNKNOWN) but an earlier run stored a real date, keep that
    date and recount the days from it, so one failed lookup doesn't wipe the
    expiry date and silence the warnings."""
    date_str, days_left = result
    if days_left is not None or date_str is None:
        return result
    try:
        prev = datetime.strptime(str(prev_date), "%Y-%m-%d").replace(tzinfo=timezone.utc)
    except ValueError:
        return result
    return prev.strftime("%Y-%m-%d"), (prev - datetime.now(timezone.utc)).days


def get_hostname(url):
    return re.sub(r"^https?://", "", url).split("/")[0]


def get_registrable_domain(hostname):
    parts = hostname.split(".")
    if len(parts) >= 3 and ".".join(parts[-2:]) in UK_SLDS:
        return ".".join(parts[-3:])
    return ".".join(parts[-2:])


# ---------------------------------------------------------------------------
# Checks
# ---------------------------------------------------------------------------

def build_http_session():
    """A shared Session (connection pooling) with a second-line retry for
    transient 5xx responses from the target server.

    Note: this urllib3-level Retry does NOT reliably cover DNS-resolution
    failures -- those raise immediately and bypass it. That's why
    fetch_site() below has its own retry loop on top of this; the two work
    together rather than one replacing the other.
    """
    session = requests.Session()
    retry_strategy = Retry(
        total=2,
        backoff_factor=0.5,
        status_forcelist=[500, 502, 503, 504],
    )
    adapter = HTTPAdapter(max_retries=retry_strategy)
    session.mount("http://", adapter)
    session.mount("https://", adapter)
    return session


def check_siteground_403(url):
    """Second opinion on a 403 served by SiteGround's CDN (X-SG-CDN header).

    SiteGround's bot protection intermittently 403s the monitor (seen on
    MZR from Oct 2026 -- blocks start ~03:30 UTC and last hours) while the
    same URL loads fine for browsers/curl from the same IP. Retry once on a
    fresh connection with a plain monitor UA; if SiteGround still returns
    its own 403 page, the host is clearly up and answering, so count it as
    UP rather than raising a false DOWN alert.
    """
    print(f"SiteGround 403 for {url} -- retrying on a fresh connection")
    time.sleep(HTTP_RETRY_DELAY_SECONDS)
    try:
        r = requests.get(
            url, timeout=(5, 15), allow_redirects=True,
            headers={"User-Agent": "Mozilla/5.0 (compatible; ClientSiteMonitor/1.0)",
                     "Accept": "*/*"},
        )
    except requests.RequestException as e:
        return False, type(e).__name__
    if r.status_code == 403 and r.headers.get("X-SG-CDN"):
        return True, SG_BLOCK_DETAIL
    return r.status_code < 400, f"HTTP {r.status_code}"


def check_uptimerobot(monitor_id):
    """Returns (is_up, detail_string) using UptimeRobot's own check result
    instead of making our own HTTP request. UptimeRobot status codes: 0 =
    paused, 1 = not checked yet, 2 = up, 8 = seems down, 9 = down. Paused/
    not-checked-yet counts as up so an unrelated UptimeRobot account change
    doesn't trigger a false DOWN alert here.
    """
    try:
        r = requests.post(
            "https://api.uptimerobot.com/v2/getMonitors",
            data={
                "api_key": os.environ["UPTIMEROBOT_API_KEY"],
                "format": "json",
                "monitors": str(monitor_id),
            },
            timeout=15,
        )
        data = r.json()
        if data.get("stat") != "ok" or not data.get("monitors"):
            return False, "UptimeRobot API error"
        status = data["monitors"][0]["status"]
        if status in (8, 9):
            return False, "UptimeRobot: down"
        if status in (0, 1):
            # Paused / not checked yet on UptimeRobot's side: we genuinely
            # don't know. Not raised as DOWN, but the detail text makes the
            # dashboard show it as "Unknown" instead of a reassuring "Up".
            return True, UPTIMEROBOT_UNKNOWN_DETAIL
        return True, "UptimeRobot: up"
    except (requests.RequestException, ValueError, KeyError, IndexError) as e:
        return False, f"UptimeRobot check failed: {type(e).__name__}"


def fetch_site(url, session):
    """GETs the page, retrying connection-level failures a few times (a
    single dropped connection/DNS hiccup on our side used to raise false
    DOWN alerts). Returns the Response, or the last exception's name."""
    last_error = "Unknown error"
    for attempt in range(1, HTTP_CHECK_ATTEMPTS + 1):
        try:
            return session.get(url, timeout=(5, 15), allow_redirects=True, headers=BROWSER_HEADERS)
        except requests.RequestException as e:
            last_error = type(e).__name__
            if attempt < HTTP_CHECK_ATTEMPTS:
                time.sleep(HTTP_RETRY_DELAY_SECONDS)
    return last_error


def response_ms(r):
    """Time to response headers, summed over any redirects."""
    total = r.elapsed.total_seconds() + sum(h.elapsed.total_seconds() for h in r.history)
    return int(total * 1000)


def evaluate_response(m, r):
    """Returns (is_up, detail, kind). kind is "ok", "http" (4xx/5xx) or
    "content" (page loaded but is wrong: suspended, redirected away,
    keyword rule failed). Content failures are never overridden by the
    second-location check -- the page really is wrong."""
    if r.status_code >= 400:
        return False, f"HTTP {r.status_code}", "http"

    text = r.text[:500_000].lower() if "html" in r.headers.get("Content-Type", "html") else ""
    if any(marker in text or marker in r.url.lower() for marker in SUSPENDED_MARKERS):
        return False, "Host's 'account suspended' page", "content"

    expected = get_registrable_domain(get_hostname(m["url"]).lower())
    landed = get_registrable_domain(get_hostname(r.url).lower())
    if landed != expected:
        return False, f"Redirects to another domain ({landed})", "content"

    for phrase in m.get("must_contain", []):
        if phrase.lower() not in text:
            return False, f'Expected text missing: "{phrase}"', "content"
    for phrase in m.get("must_not_contain", []):
        if phrase.lower() in text:
            return False, f'Unwanted text found: "{phrase}"', "content"

    return True, f"HTTP {r.status_code}", "ok"


def probe_from_worker(url):
    """Second opinion from Cloudflare's network (a different provider and
    location from GitHub). Returns (is_up, detail, ms) or None if the probe
    itself couldn't be reached -- in which case we fall back to our own
    result rather than guess."""
    if not PROBE_KEY:
        return None
    try:
        r = requests.post(f"{WORKER_URL}/probe", json={"urls": [url]}, timeout=30,
                          headers={"Authorization": f"Bearer {PROBE_KEY}"})
        r.raise_for_status()
        res = r.json()["results"][0]
    except (requests.RequestException, ValueError, KeyError, IndexError) as e:
        print(f"Second-location probe unavailable: {type(e).__name__}")
        return None
    status = res.get("status")
    if status is None:
        return False, res.get("error") or "Unreachable", res.get("ms")
    return status < 400, f"HTTP {status}", res.get("ms")


def check_site(m, session):
    """Returns (is_up, detail, ms).

    A failure is only accepted if Cloudflare's network sees it too: a 403
    from one host's firewall to GitHub's IP range (seen across four Krystal
    sites at once on 1 Dec 2026) or a network blip on GitHub's side isn't a
    client outage. Pages that load but are wrong (suspended, keyword rules)
    are failures regardless of where they're checked from.
    """
    url = m["url"]
    r = fetch_site(url, session)
    if isinstance(r, str):
        is_up, detail, kind, ms = False, r, "network", None
    else:
        if r.status_code == 403 and r.headers.get("X-SG-CDN"):
            is_up, detail = check_siteground_403(url)
            return is_up, detail, response_ms(r)
        ms = response_ms(r)
        is_up, detail, kind = evaluate_response(m, r)

    if is_up or kind == "content":
        return is_up, detail, ms

    second = probe_from_worker(url)
    if second is None:
        return False, detail, ms
    cf_up, cf_detail, cf_ms = second
    if cf_up:
        print(f"{m['name']}: GitHub saw {detail}, Cloudflare saw {cf_detail} -- counted as UP")
        return True, f"{cf_detail} (from Cloudflare; GitHub got {detail})", cf_ms
    return False, f"{detail} (Cloudflare: {cf_detail})", ms


ssl_issuers = {}  # url -> certificate issuer org, filled by check_ssl_expiry()


def check_ssl_expiry(url):
    """Returns (expiry_date_str, days_left) or (None, None) if not https."""
    if not url.lower().startswith("https://"):
        return None, None
    hostname = get_hostname(url)
    try:
        ctx = ssl.create_default_context()
        with socket.create_connection((hostname, 443), timeout=10) as sock:
            with ctx.wrap_socket(sock, server_hostname=hostname) as ssock:
                cert = ssock.getpeercert()
        expiry = datetime.strptime(cert["notAfter"], "%b %d %H:%M:%S %Y %Z").replace(tzinfo=timezone.utc)
        days_left = (expiry - datetime.now(timezone.utc)).days
        issuer = dict(item for rdn in cert.get("issuer", ()) for item in rdn)
        ssl_issuers[url] = issuer.get("organizationName") or issuer.get("commonName") or ""
        return expiry.strftime("%Y-%m-%d"), days_left
    except Exception:
        return "ERROR", None


_rdap_bootstrap = None
_rdap_last_call = {}


def rdap_base_url(domain):
    """RDAP server for this domain's TLD, from IANA's bootstrap file (fetched
    once per run). Returns None for TLDs with no RDAP service (e.g. .ae)."""
    global _rdap_bootstrap
    if _rdap_bootstrap is None:
        _rdap_bootstrap = {}
        try:
            data = requests.get("https://data.iana.org/rdap/dns.json", timeout=15).json()
            for tlds, urls in data.get("services", []):
                for tld in tlds:
                    _rdap_bootstrap[tld.lower()] = urls[0]
        except (requests.RequestException, ValueError) as e:
            print(f"RDAP bootstrap fetch failed: {type(e).__name__}")
    return _rdap_bootstrap.get(domain.rsplit(".", 1)[-1].lower())


def parse_rdap_expiry(data):
    """Pulls the expiration datetime out of an RDAP domain response."""
    for event in data.get("events", []):
        if event.get("eventAction") == "expiration" and event.get("eventDate"):
            return datetime.fromisoformat(event["eventDate"].replace("Z", "+00:00"))
    return None


def rdap_expiry(domain):
    """Returns the expiry datetime via RDAP, or None if RDAP can't answer.

    Nominet (.uk) drops connections when queried in quick succession, so
    calls to the same RDAP server are spaced RDAP_MIN_GAP_SECONDS apart,
    with a few retries on connection errors.
    """
    base = rdap_base_url(domain)
    if not base:
        return None
    host = get_hostname(base)
    for attempt in range(3):
        gap = time.monotonic() - _rdap_last_call.get(host, 0)
        if gap < RDAP_MIN_GAP_SECONDS:
            time.sleep(RDAP_MIN_GAP_SECONDS - gap)
        _rdap_last_call[host] = time.monotonic()
        try:
            r = requests.get(base.rstrip("/") + "/domain/" + domain, timeout=15,
                             headers={"Accept": "application/rdap+json"})
            if r.status_code == 404:
                return None
            r.raise_for_status()
            return parse_rdap_expiry(r.json())
        except (requests.RequestException, ValueError) as e:
            print(f"RDAP lookup for {domain} failed (attempt {attempt + 1}): {type(e).__name__}")
            time.sleep(5 * (attempt + 1))
    return None


def whois_expiry(domain):
    """Fallback for TLDs without RDAP. Returns a datetime or None."""
    if whois is None:
        return None
    w = whois.whois(domain)
    exp = w.expiration_date
    if isinstance(exp, list):
        exp = exp[0]
    return exp


def check_domain_expiry(url):
    """Returns (expiry_date_str, days_left). RDAP first (the official
    replacement for WHOIS, and the only thing that works reliably for .uk
    now), WHOIS as a fallback. "UNKNOWN" means the registry doesn't publish
    an expiry date (e.g. .ae); "ERROR" means every lookup failed."""
    domain = get_registrable_domain(get_hostname(url))
    try:
        exp = rdap_expiry(domain)
        if exp is None:
            exp = whois_expiry(domain)
    except Exception as e:
        print(f"Domain expiry lookup for {domain} failed: {type(e).__name__}")
        return "ERROR", None
    if exp is None:
        return "UNKNOWN", None
    if exp.tzinfo is None:
        exp = exp.replace(tzinfo=timezone.utc)
    days_left = (exp - datetime.now(timezone.utc)).days
    return exp.strftime("%Y-%m-%d"), days_left


# ---------------------------------------------------------------------------
# Alerting
# ---------------------------------------------------------------------------

def clean_app_password(value):
    """Gmail shows app passwords as 'abcd efgh ijkl mnop'; copies can also
    pick up a byte-order mark or a trailing newline. Keep the letters only."""
    return "".join(ch for ch in value if ch.isascii() and not ch.isspace())


def send_email(subject, body, recipients):
    if not recipients:
        return
    sender = os.environ["ALERT_EMAIL"]
    password = clean_app_password(os.environ["GMAIL_APP_PASSWORD"])
    msg = MIMEText(body)
    msg["Subject"] = subject
    msg["From"] = sender
    msg["To"] = ", ".join(recipients)
    try:
        with smtplib.SMTP("smtp.gmail.com", 587, timeout=20) as server:
            server.starttls()
            server.login(sender, password)
            server.sendmail(sender, recipients, msg.as_string())
    except Exception as e:
        print(f"Email send failed: {e}")


def send_zapier(webhook_url, message):
    if not webhook_url:
        return
    try:
        requests.post(webhook_url, json={"message": message}, timeout=10)
    except requests.RequestException as e:
        print(f"Zapier post failed: {e}")


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def main():
    gc = get_sheets_client()
    spreadsheet = gc.open_by_key(SPREADSHEET_ID)
    ensure_worksheets(spreadsheet)

    now = datetime.now(timezone.utc)
    recipients = load_alert_emails(spreadsheet)
    status_ws, previous = load_previous_status(spreadsheet)
    history_ws = spreadsheet.worksheet(HISTORY_SHEET_NAME)
    incidents_ws, open_incidents = load_open_incidents(spreadsheet)
    all_monitors = load_monitors(spreadsheet)
    monitors = [m for m in all_monitors if m["enabled"]]
    in_maintenance, maintenance_windows = load_maintenance(spreadsheet, now)

    ctx = {
        "previous": previous,
        "open_incidents": open_incidents,
        "incidents_ws": incidents_ws,
        "http_session": build_http_session(),
        "recipients": recipients,
        "down_webhook": os.environ.get("ZAPIER_WEBHOOK_DOWNTIME"),
        "expiry_webhook": os.environ.get("ZAPIER_WEBHOOK_EXPIRY"),
        "now": now,
        "now_str": now.strftime("%Y-%m-%d %H:%M UTC"),
        # UK local time, only for alert messages. The Sheet stays in UTC so
        # durations are unaffected by clock changes.
        "uk_time_str": now.astimezone(ZoneInfo("Europe/London")).strftime("%Y-%m-%d %H:%M %Z"),
        "in_maintenance": in_maintenance,
        "history_rows": [],
        "checks": [],          # same data as history_rows, for the Worker/D1
        "status_updates": [],  # existing Status rows, written in one batch at the end
        "status_appends": [],  # first-run sites, appended in one call at the end
    }

    for m in monitors:
        try:
            process_site(m, ctx)
        except Exception as e:
            # One bad site (odd Sheet value, unexpected exception in a check)
            # must not stop every other site from being checked.
            print(f"{m['name']}: check failed with {type(e).__name__}: {e}")

    if ctx["status_updates"]:
        status_ws.batch_update(ctx["status_updates"])
    if ctx["status_appends"]:
        status_ws.append_rows(ctx["status_appends"])
    if ctx["history_rows"]:
        history_ws.append_rows(ctx["history_rows"])

    cleanup_inactive_sites(all_monitors, previous, status_ws, incidents_ws, open_incidents)

    if CHECK_MODE == "full":
        prune_history(spreadsheet)
        prune_incidents(spreadsheet)

    send_to_worker(ctx["checks"], status_ws, incidents_ws, maintenance_windows)


def send_to_worker(checks, status_ws, incidents_ws, maintenance_windows):
    """Hands this run's results to the Worker, which stores them in D1 and
    rebuilds the dashboard's summary. Best effort: a failure here never
    affects checking or alerting."""
    if not PROBE_KEY:
        return
    payload = {
        "mode": CHECK_MODE,
        "checks": checks,
        "status": status_ws.get_all_records(),
        "incidents": incidents_ws.get_all_records(),
        "maintenance": maintenance_windows,
    }
    try:
        r = requests.post(f"{WORKER_URL}/ingest", json=payload, timeout=60,
                          headers={"Authorization": f"Bearer {PROBE_KEY}"})
        r.raise_for_status()
        print(f"Dashboard data updated ({len(checks)} checks stored)")
    except requests.RequestException as e:
        print(f"Dashboard data update failed: {type(e).__name__}: {e}")


def cleanup_inactive_sites(all_monitors, previous, status_ws, incidents_ws, open_incidents):
    """Tidies up after sites that aren't being checked any more.

    - Paused (Enabled = FALSE): Status row kept, marked PAUSED.
    - Deleted from the Monitors tab: Status row removed.
    - Either way, an incident they left open is closed, ending at their last
      real check (not now, which would invent a months-long outage).
    """
    enabled = {m["name"] for m in all_monitors if m["enabled"]}
    listed = {m["name"] for m in all_monitors}

    for name in [n for n in open_incidents if n not in enabled]:
        inc_row, start_str = open_incidents.pop(name)[:2]
        rec = previous.get(name, (None, {}))[1]
        end_str = str(rec.get("Last Checked (UTC)") or "") or start_str
        close_incident(incidents_ws, inc_row, start_str, end_str)
        print(f"{name}: closed an incident left open after monitoring stopped")

    paused = [{"range": f"C{row_num}", "values": [["PAUSED"]]}
              for name, (row_num, rec) in previous.items()
              if name in listed and name not in enabled and rec.get("Status") != "PAUSED"]
    if paused:
        status_ws.batch_update(paused)
        print(f"Marked {len(paused)} paused site(s) as PAUSED")

    # Delete bottom-up so earlier row numbers stay valid.
    for row_num, name in sorted(((r, n) for n, (r, _) in previous.items() if n not in listed), reverse=True):
        status_ws.delete_rows(row_num)
        print(f"{name}: removed from Status (no longer in Monitors)")


def alert(ctx, webhook_key, subject, msg, email=True):
    send_zapier(ctx[webhook_key], msg)
    if email:
        send_email(subject, msg, ctx["recipients"])


def process_site(m, ctx):
    name, url = m["name"], m["url"]
    prev_row, prev = ctx["previous"].get(name, (None, {}))
    is_first_run = prev_row is None
    open_incidents = ctx["open_incidents"]
    now_str, uk_time_str = ctx["now_str"], ctx["uk_time_str"]
    maintenance = name in ctx["in_maintenance"] or "ALL" in ctx["in_maintenance"]

    prev_status = prev.get("Status", "")
    prev_fails = _int_or_none(prev.get("Consecutive Fails") or 0) or 0
    prev_slow = _int_or_none(prev.get("Slow Streak") or 0) or 0
    alerted = set(t for t in str(prev.get("Alerted Thresholds") or "").split(",") if t)
    prev_ssl_days = prev.get("SSL Days Left")
    prev_domain_days = prev.get("Domain Days Left")

    # --- Uptime check (every run) ---
    if name in UPTIMEROBOT_MONITOR_IDS:
        is_up, detail = check_uptimerobot(UPTIMEROBOT_MONITOR_IDS[name])
        ms = None
    else:
        is_up, detail, ms = check_site(m, ctx["http_session"])

    if maintenance:
        # Checked and recorded, but no alerts and it doesn't count as down.
        fails = 0
        new_status = "MAINTENANCE"
        history_status = "MAINT"
    elif is_up:
        fails = 0
        new_status = history_status = "UP"
    else:
        fails = prev_fails + 1
        # Require 2 consecutive failures before calling it DOWN, so a
        # single network blip doesn't trigger a false alarm.
        new_status = "DOWN" if fails >= 2 else (prev_status if prev_status in ("UP", "DOWN") else "UP")
        history_status = new_status

    ctx["history_rows"].append([name, now_str, history_status, detail, ms if ms is not None else ""])
    ctx["checks"].append({"site": name, "ts": int(ctx["now"].timestamp()),
                          "status": history_status, "detail": detail, "ms": ms})

    if not is_first_run and not maintenance:
        if prev_status != "DOWN" and new_status == "DOWN":
            msg = (f"<!here> \U0001F534 DOWN: {name} ({url}) -- {detail}. "
                   f"Detected: {uk_time_str}")
            alert(ctx, "down_webhook", f"[Site Monitor] DOWN: {name}", msg)
            if name not in open_incidents:
                ctx["incidents_ws"].append_row([name, now_str, "", "", detail])
        elif prev_status == "DOWN" and new_status == "UP":
            down_for, cause = "", ""
            if name in open_incidents:
                inc = open_incidents[name]
                try:
                    start = datetime.strptime(inc[1], "%Y-%m-%d %H:%M UTC").replace(tzinfo=timezone.utc)
                    down_for = f" -- down for {format_duration(ctx['now'] - start)}"
                except ValueError:
                    pass
                if inc[2]:
                    cause = f" (cause: {inc[2]})"
            msg = f"✅ RECOVERED: {name} ({url}) is back up as of {uk_time_str}{down_for}{cause}"
            alert(ctx, "down_webhook", f"[Site Monitor] Recovered: {name}", msg)
        elif prev_status == "DOWN" and new_status == "DOWN":
            # Periodic reminder rather than staying silent for the whole outage.
            if fails >= 2 and (fails - 2) % STILL_DOWN_REPEAT_EVERY == 0:
                # Timed from the incident's start, not fails x 3 min:
                # delayed or skipped runs would make that undercount.
                down_for = "a while"
                if name in open_incidents:
                    try:
                        start = datetime.strptime(open_incidents[name][1], "%Y-%m-%d %H:%M UTC").replace(tzinfo=timezone.utc)
                        down_for = format_duration(ctx["now"] - start)
                    except ValueError:
                        pass
                msg = (f"<!here> \U0001F534 STILL DOWN: {name} ({url}) has been down "
                       f"for {down_for} -- {detail}")
                alert(ctx, "down_webhook", f"[Site Monitor] Still down: {name}", msg)

    # Close the incident once the site is up (also quietly at the end of a
    # maintenance window it was down going into).
    if is_up and name in open_incidents and (new_status == "UP" or maintenance):
        row_num, start_str = open_incidents.pop(name)[:2]
        close_incident(ctx["incidents_ws"], row_num, start_str, now_str)

    # --- Slow responses: quiet Slack note (no @here, no email) ---
    slow = is_up and ms is not None and ms > m.get("slow_ms", DEFAULT_SLOW_MS)
    slow_streak = prev_slow + 1 if slow else 0
    if not maintenance and not is_first_run:
        if slow_streak >= SLOW_STREAK_ALERT and "slow" not in alerted:
            alert(ctx, "down_webhook", "", (
                f"\U0001F422 SLOW: {name} ({url}) has taken over "
                f"{m.get('slow_ms', DEFAULT_SLOW_MS) / 1000:g}s to respond for "
                f"{slow_streak * 5} minutes (latest {ms / 1000:.1f}s). It is up, just slow."), email=False)
            alerted.add("slow")
        elif slow_streak == 0 and "slow" in alerted and is_up:
            alert(ctx, "down_webhook", "", (
                f"{name} ({url}) is responding normally again "
                f"({ms / 1000:.1f}s) as of {uk_time_str}"), email=False)
            alerted.discard("slow")

    # --- SSL / domain expiry checks (only in "full" mode, once a day) ---
    if CHECK_MODE == "full":
        ssl_date, ssl_days = keep_last_good(check_ssl_expiry(url), prev.get("SSL Expiry Date"))
        domain_date, domain_days = keep_last_good(check_domain_expiry(url), prev.get("Domain Expiry Date"))
    else:
        ssl_date, ssl_days = prev.get("SSL Expiry Date"), prev_ssl_days
        domain_date, domain_days = prev.get("Domain Expiry Date"), prev_domain_days

    # SiteGround bot-block notices: one quiet Slack message (no @here, no
    # email) when a block starts and one when it lifts. The "sgblock"
    # token in Alerted Thresholds remembers we're mid-block between runs.
    if detail == SG_BLOCK_DETAIL:
        if "sgblock" not in alerted:
            if not is_first_run:
                alert(ctx, "down_webhook", "", (
                    f"\U0001F7E0 BLOCKED: {name} ({url}) is being blocked by its host's "
                    f"bot protection (SiteGround) -- the site is up, this is not an "
                    f"outage. Detected: {uk_time_str}"), email=False)
            alerted.add("sgblock")
    elif "sgblock" in alerted:
        if is_up:
            alert(ctx, "down_webhook", "", (
                f"{name} ({url}) is no longer being blocked by its host's "
                f"bot protection as of {uk_time_str}"), email=False)
        alerted.discard("sgblock")

    if CHECK_MODE == "full":
        for label, days_left, prior_days, date_str in (
            ("ssl", ssl_days, prev_ssl_days, ssl_date),
            ("domain", domain_days, prev_domain_days, domain_date),
        ):
            if days_left is None or days_left == "":
                continue
            days_left = int(days_left)

            # If days-left jumped up significantly, treat it as renewed
            # and clear any thresholds we'd previously alerted on.
            try:
                if prior_days not in (None, "") and days_left > int(prior_days) + 5:
                    alerted = {t for t in alerted if not t.startswith(label)}
            except (ValueError, TypeError):
                pass

            # Thresholds crossed since the last alert. If several were
            # crossed at once (e.g. a date we only just learned is 14 days
            # out), send one warning and mark them all as done.
            crossed = [t for t in EXPIRY_THRESHOLDS
                       if days_left <= t and f"{label}{t}" not in alerted]
            if crossed and not is_first_run:
                msg = (f"⏰ EXPIRY WARNING: {name} ({url}) {label.upper()} "
                       f"expires in {days_left} days ({date_str})")
                alert(ctx, "expiry_webhook", f"[Site Monitor] {label.upper()} expiry warning: {name}", msg)
            alerted.update(f"{label}{t}" for t in crossed)

    row_data = [
        name, url, new_status, now_str, fails,
        ssl_date or "", ssl_days if ssl_days not in (None, "") else "",
        domain_date or "", domain_days if domain_days not in (None, "") else "",
        ",".join(sorted(alerted)),
        ms if ms is not None else "", slow_streak, detail,
        ssl_issuers.get(url) or prev.get("SSL Issuer") or "",
    ]

    if prev_row:
        ctx["status_updates"].append({"range": f"A{prev_row}:N{prev_row}", "values": [row_data]})
    else:
        ctx["status_appends"].append(row_data)

    print(f"{name}: {new_status} {detail} {ms if ms is not None else '-'}ms "
          f"(SSL {ssl_days if ssl_days not in (None, '') else '-'}d, "
          f"Domain {domain_days if domain_days not in (None, '') else '-'}d)")


if __name__ == "__main__":
    main()
