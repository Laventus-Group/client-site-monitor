// Cloudflare Worker: reads the "Status" tab from the Client Site Monitor
// Google Sheet and serves it as JSON, so the dashboard page never needs
// direct access to Google credentials.
//
// Set these as Worker secrets/variables (Cloudflare dashboard -> your Worker
// -> Settings -> Variables):
//   GOOGLE_SERVICE_ACCOUNT_KEY  (secret) - paste the full JSON key content,
//                                the same one already used in GitHub Actions
//   SPREADSHEET_ID              (variable) - 1kGXRxCouDyVG_I_FNn0ERpTnsoxgKSjKfdUoDQ6i_ns
//   ALLOWED_ORIGIN               (variable) - your Cloudflare Pages URL, e.g.
//                                https://client-site-monitor.pages.dev
//                                (fill in once you know it; "*" works too but
//                                is less strict)

export default {
  async fetch(request, env) {
    const corsHeaders = {
      "Access-Control-Allow-Origin": env.ALLOWED_ORIGIN || "*",
      "Access-Control-Allow-Methods": "GET, OPTIONS",
      "Access-Control-Allow-Headers": "Content-Type",
    };

    if (request.method === "OPTIONS") {
      return new Response(null, { headers: corsHeaders });
    }

    const path = new URL(request.url).pathname;
    const json = (obj, status = 200, extra = {}) => new Response(JSON.stringify(obj), {
      status, headers: { ...corsHeaders, "Content-Type": "application/json", ...extra },
    });

    // Dashboard data: one precomputed row from D1 (rebuilt on every monitor
    // run), instead of shipping the whole History tab to the browser.
    if (path === "/summary") {
      const row = await env.DB.prepare("SELECT json FROM snapshot WHERE id = 1").first();
      if (!row) return json({ error: "No data yet" }, 503);
      return new Response(row.json, {
        headers: { ...corsHeaders, "Content-Type": "application/json", "Cache-Control": "public, max-age=30" },
      });
    }

    // One site's detail data, fetched when its page is opened.
    if (path === "/site") {
      const name = new URL(request.url).searchParams.get("name");
      if (!name) return json({ error: "name required" }, 400);
      return json(await siteDetail(env, name), 200, { "Cache-Control": "public, max-age=60" });
    }

    // Called by monitor.py only (shared PROBE_KEY).
    if (path === "/probe" || path === "/ingest") {
      if (request.method !== "POST" || !env.PROBE_KEY
          || request.headers.get("Authorization") !== `Bearer ${env.PROBE_KEY}`) {
        return json({ error: "Unauthorized" }, 401);
      }
      try {
        const body = await request.json();
        if (path === "/probe") return json({ results: await probeUrls(body.urls || []) });
        return json(await ingest(env, body));
      } catch (e) {
        return json({ error: e.message }, 500);
      }
    }

    // Read-only view of what the watchdog sees (never sends anything).
    if (path === "/watchdog") {
      try {
        const result = await runWatchdog(env, { dryRun: true });
        return new Response(JSON.stringify(result), {
          headers: { ...corsHeaders, "Content-Type": "application/json" },
        });
      } catch (e) {
        return new Response(JSON.stringify({ error: e.message }), {
          status: 500,
          headers: { ...corsHeaders, "Content-Type": "application/json" },
        });
      }
    }

    try {
      const accessToken = await getGoogleAccessToken(env.GOOGLE_SERVICE_ACCOUNT_KEY);

      // Status: current state of every monitor (one row per site).
      const statusUrl = `https://sheets.googleapis.com/v4/spreadsheets/${env.SPREADSHEET_ID}/values/${encodeURIComponent("Status!A:J")}`;
      // History: one row per site per check (last ~3 days), used for the 24h
      // summary and per-site uptime %/history bar.
      const historyUrl = `https://sheets.googleapis.com/v4/spreadsheets/${env.SPREADSHEET_ID}/values/${encodeURIComponent("History!A:D")}`;
      // Incidents: one row per outage (kept ~60 days), used for the
      // Incidents page.
      const incidentsUrl = `https://sheets.googleapis.com/v4/spreadsheets/${env.SPREADSHEET_ID}/values/${encodeURIComponent("Incidents!A:E")}`;

      const [statusRes, historyRes, incidentsRes] = await Promise.all([
        fetch(statusUrl, { headers: { Authorization: `Bearer ${accessToken}` } }),
        fetch(historyUrl, { headers: { Authorization: `Bearer ${accessToken}` } }),
        fetch(incidentsUrl, { headers: { Authorization: `Bearer ${accessToken}` } }),
      ]);

      if (!statusRes.ok) {
        const errText = await statusRes.text();
        return new Response(JSON.stringify({ error: errText }), {
          status: 500,
          headers: { ...corsHeaders, "Content-Type": "application/json" },
        });
      }

      const statusData = await statusRes.json();
      const statusRowsRaw = statusData.values || [];
      const statusHeaders = statusRowsRaw[0] || [];
      const records = statusRowsRaw.slice(1).map((row) => {
        const obj = {};
        statusHeaders.forEach((h, i) => { obj[h] = row[i] ?? ""; });
        return obj;
      });

      // History and Incidents are best-effort: if a tab doesn't exist yet
      // (e.g. before monitor.py has run once with the new code), don't fail
      // the whole response -- just return an empty array for it.
      const parseTab = async (res) => {
        if (!res.ok) return [];
        const data = await res.json();
        const raw = data.values || [];
        const headers = raw[0] || [];
        return raw.slice(1).map((row) => {
          const obj = {};
          headers.forEach((h, i) => { obj[h] = row[i] ?? ""; });
          return obj;
        });
      };

      const history = await parseTab(historyRes);
      const incidents = await parseTab(incidentsRes);

      return new Response(JSON.stringify({ rows: records, history, incidents }), {
        headers: { ...corsHeaders, "Content-Type": "application/json" },
      });
    } catch (e) {
      return new Response(JSON.stringify({ error: e.message }), {
        status: 500,
        headers: { ...corsHeaders, "Content-Type": "application/json" },
      });
    }
  },

  // Cron trigger (every 10 min): the monitor's own dead-man's switch.
  async scheduled(event, env, ctx) {
    ctx.waitUntil(runWatchdog(env, { dryRun: false }));
  },
};

// ---------------------------------------------------------------------------
// Second check location
// ---------------------------------------------------------------------------
// monitor.py asks for this when its own check of a site fails, so a block
// or network blip on GitHub's side isn't reported as a client outage.
const PROBE_HEADERS = {
  "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36",
  "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
  "Accept-Language": "en-GB,en;q=0.9",
};

async function probeUrls(urls) {
  return Promise.all(urls.slice(0, 10).map(async (url) => {
    if (!/^https?:\/\//i.test(url)) return { url, status: null, error: "Bad URL" };
    const started = Date.now();
    const controller = new AbortController();
    const timer = setTimeout(() => controller.abort(), 15000);
    try {
      const r = await fetch(url, { redirect: "follow", signal: controller.signal, headers: PROBE_HEADERS });
      const ms = Date.now() - started;
      if (r.body) await r.body.cancel();
      return { url, status: r.status, ms, finalUrl: r.url };
    } catch (e) {
      return { url, status: null, ms: Date.now() - started, error: e.name === "AbortError" ? "Timeout" : (e.name || "Error") };
    } finally {
      clearTimeout(timer);
    }
  }));
}

// ---------------------------------------------------------------------------
// History (D1) + dashboard snapshot
// ---------------------------------------------------------------------------
// Tables: checks (raw, 35 days), buckets (30-min rollups, 8 days), daily
// (per-day rollups, 400 days), incidents (copy of the Sheet's Incidents
// tab, 400 days), snapshot (the dashboard's JSON, one row).
// Rollup rows carry checks/down/maint counts and response-time sum/count/
// min/max, so averages and ranges can be shown at any zoom level.
const SLOT_SECONDS = 1800;
const RAW_KEEP_DAYS = 35;
const BUCKET_KEEP_DAYS = 8;
const DAILY_KEEP_DAYS = 400;
const WEEK_BLOCK_SECONDS = 6 * 3600;
const INCIDENT_KEEP_DAYS = 400;
const SUMMARY_INCIDENT_DAYS = 35;   // the main page only needs recent ones

async function ingest(env, body) {
  const checks = (body.checks || []).filter((c) => c && c.site && Number.isFinite(c.ts));
  const stmts = [];
  for (const c of checks) {
    const down = c.status === "DOWN" ? 1 : 0;
    const maint = c.status === "MAINT" ? 1 : 0;
    const ms = Number.isFinite(c.ms) ? Math.round(c.ms) : null;
    const slot = Math.floor(c.ts / SLOT_SECONDS) * SLOT_SECONDS;
    const day = new Date(c.ts * 1000).toISOString().slice(0, 10);
    // INSERT OR IGNORE + the rollups only when the raw row is new, so a
    // retried ingest can't double-count.
    stmts.push(env.DB.prepare(
      "INSERT OR IGNORE INTO checks (site, ts, status, detail, ms) VALUES (?, ?, ?, ?, ?)"
    ).bind(c.site, c.ts, c.status, String(c.detail || "").slice(0, 300), ms));
    for (const [table, key] of [["buckets", "slot"], ["daily", "day"]]) {
      stmts.push(env.DB.prepare(
        `INSERT INTO ${table} (site, ${key}, checks, down, maint, ms_sum, ms_n, ms_min, ms_max)
         SELECT ?, ?, 1, ?, ?, ?, ?, ?, ? WHERE changes() > 0
         ON CONFLICT (site, ${key}) DO UPDATE SET
           checks = checks + 1, down = down + excluded.down, maint = maint + excluded.maint,
           ms_sum = ms_sum + excluded.ms_sum, ms_n = ms_n + excluded.ms_n,
           ms_min = CASE WHEN excluded.ms_min IS NULL THEN ms_min WHEN ms_min IS NULL THEN excluded.ms_min ELSE MIN(ms_min, excluded.ms_min) END,
           ms_max = CASE WHEN excluded.ms_max IS NULL THEN ms_max WHEN ms_max IS NULL THEN excluded.ms_max ELSE MAX(ms_max, excluded.ms_max) END`
      ).bind(c.site, table === "buckets" ? slot : day, down, maint, ms ?? 0, ms === null ? 0 : 1, ms, ms));
    }
  }
  if (stmts.length) await env.DB.batch(stmts);
  if (Array.isArray(body.incidents)) await storeIncidents(env, body.incidents);

  const now = Math.floor(Date.now() / 1000);
  if (body.mode === "full" || body.prune) {
    await env.DB.batch([
      env.DB.prepare("DELETE FROM checks WHERE ts < ?").bind(now - RAW_KEEP_DAYS * 86400),
      env.DB.prepare("DELETE FROM buckets WHERE slot < ?").bind(now - BUCKET_KEEP_DAYS * 86400),
      env.DB.prepare("DELETE FROM daily WHERE day < ?").bind(new Date((now - DAILY_KEEP_DAYS * 86400) * 1000).toISOString().slice(0, 10)),
      env.DB.prepare("DELETE FROM incidents WHERE end_utc != '' AND end_utc < ?").bind(sheetTime(now - INCIDENT_KEEP_DAYS * 86400)),
    ]);
  }

  if (body.status) await buildSnapshot(env, body, now);
  return { stored: checks.length };
}

// "YYYY-MM-DD HH:MM UTC", the format the Sheet uses (sorts as text).
const sheetTime = (sec) => new Date(sec * 1000).toISOString().slice(0, 16).replace("T", " ") + " UTC";

// Upserts every incident the Sheet sent, so D1 keeps its own copy even if
// rows are later removed from the Sheet. An open incident the Sheet no longer
// has open (row deleted with a removed site) is dropped so it can't stay
// "ongoing" forever.
async function storeIncidents(env, incidents) {
  // Only new or changed rows are written: D1's free plan allows 100k writes
  // a day, and rewriting a year of incidents every 5 minutes would pass that.
  const { results } = await env.DB.prepare("SELECT site, start_utc, end_utc, minutes, detail FROM incidents").all();
  const have = new Map(results.map((r) => [r.site + "|" + r.start_utc, r]));
  const stmts = [], openNow = new Set();
  for (const i of incidents) {
    if (!i || !i["Name"] || !i["Start (UTC)"]) continue;
    const site = String(i["Name"]), start = String(i["Start (UTC)"]), end = String(i["End (UTC)"] || "");
    const mins = i["Duration (min)"] !== "" && Number.isFinite(+i["Duration (min)"]) ? +i["Duration (min)"] : null;
    const detail = String(i["Detail"] || "").slice(0, 300);
    if (!end) openNow.add(site + "|" + start);
    const cur = have.get(site + "|" + start);
    if (cur && cur.end_utc === end && cur.minutes === mins && cur.detail === detail) continue;
    stmts.push(env.DB.prepare(
      `INSERT INTO incidents (site, start_utc, end_utc, minutes, detail) VALUES (?, ?, ?, ?, ?)
       ON CONFLICT (site, start_utc) DO UPDATE SET end_utc = excluded.end_utc, minutes = excluded.minutes, detail = excluded.detail`
    ).bind(site, start, end, mins, detail));
  }
  for (const r of results) {
    if (r.end_utc === "" && !openNow.has(r.site + "|" + r.start_utc)) {
      stmts.push(env.DB.prepare("DELETE FROM incidents WHERE site = ? AND start_utc = ? AND end_utc = ''").bind(r.site, r.start_utc));
    }
  }
  for (let i = 0; i < stmts.length; i += 100) await env.DB.batch(stmts.slice(i, i + 100));
  return stmts.length;
}

const avgOf = (r) => (r.ms_n ? Math.round(r.ms_sum / r.ms_n) : null);
// Compact rollup row: [key, checks, down, maint, avgMs, minMs, maxMs]
const packRow = (key, r) => [key, r.checks, r.down, r.maint, avgOf(r), r.ms_min ?? null, r.ms_max ?? null];

// Merges rollup rows into bigger blocks (e.g. 30-min -> 6-hour).
function mergeRows(rows, keyFn) {
  const out = new Map();
  for (const r of rows) {
    const k = keyFn(r);
    const m = out.get(k) || { checks: 0, down: 0, maint: 0, ms_sum: 0, ms_n: 0, ms_min: null, ms_max: null };
    m.checks += r.checks; m.down += r.down; m.maint += r.maint; m.ms_sum += r.ms_sum; m.ms_n += r.ms_n;
    if (r.ms_min != null) m.ms_min = m.ms_min == null ? r.ms_min : Math.min(m.ms_min, r.ms_min);
    if (r.ms_max != null) m.ms_max = m.ms_max == null ? r.ms_max : Math.max(m.ms_max, r.ms_max);
    out.set(k, m);
  }
  return [...out.entries()].sort((a, b) => (a[0] < b[0] ? -1 : 1)).map(([k, m]) => packRow(k, m));
}

async function buildSnapshot(env, body, now) {
  const since7d = Math.floor((now - 7 * 86400) / WEEK_BLOCK_SECONDS) * WEEK_BLOCK_SECONDS;
  const since24h = Math.floor((now - 86400) / SLOT_SECONDS) * SLOT_SECONDS;
  const since90d = new Date((now - 90 * 86400) * 1000).toISOString().slice(0, 10);
  const [b, d] = await env.DB.batch([
    env.DB.prepare("SELECT * FROM buckets WHERE slot >= ?").bind(since7d),
    env.DB.prepare("SELECT * FROM daily WHERE day >= ?").bind(since90d),
  ]);
  const bySite = (rows) => rows.reduce((acc, r) => ((acc[r.site] ||= []).push(r), acc), {});
  const buckets = {}, week = {}, daily = {};
  for (const [site, rows] of Object.entries(bySite(b.results))) {
    buckets[site] = rows.filter((r) => r.slot >= since24h).map((r) => packRow(r.slot, r));
    week[site] = mergeRows(rows, (r) => Math.floor(r.slot / WEEK_BLOCK_SECONDS) * WEEK_BLOCK_SECONDS);
  }
  for (const [site, rows] of Object.entries(bySite(d.results))) daily[site] = rows.map((r) => packRow(r.day, r));

  const snapshot = {
    generatedAt: new Date(now * 1000).toISOString(),
    slotSeconds: SLOT_SECONDS,
    weekBlockSeconds: WEEK_BLOCK_SECONDS,
    status: body.status,
    incidents: (body.incidents || []).filter((i) => !i["End (UTC)"] || String(i["End (UTC)"]) >= sheetTime(now - SUMMARY_INCIDENT_DAYS * 86400)),
    maintenance: body.maintenance || [],
    // Rollup rows: [key, checks, down, maint, avgMs, minMs, maxMs]
    buckets,  // 30-min slots, last 24h
    week,     // 6-hour blocks, last 7 days
    daily,    // days, last 90 days
  };
  await env.DB.prepare("INSERT OR REPLACE INTO snapshot (id, json, updated_at) VALUES (1, ?, ?)")
    .bind(JSON.stringify(snapshot), snapshot.generatedAt).run();
}

// One site's detail page: raw checks for the last 7 days (for the
// last-hour/24h/7d charts and percentiles) and a year of daily rollups.
async function siteDetail(env, name) {
  const now = Math.floor(Date.now() / 1000);
  const since365 = new Date((now - 365 * 86400) * 1000).toISOString().slice(0, 10);
  const [raw, d, inc, ev] = await env.DB.batch([
    env.DB.prepare("SELECT ts, status, ms, detail FROM checks WHERE site = ? AND ts >= ? ORDER BY ts").bind(name, now - 7 * 86400),
    env.DB.prepare("SELECT * FROM daily WHERE site = ? AND day >= ? ORDER BY day").bind(name, since365),
    env.DB.prepare("SELECT start_utc, end_utc, minutes, detail FROM incidents WHERE site = ? ORDER BY start_utc DESC").bind(name),
    env.DB.prepare("SELECT ts, status, detail FROM checks WHERE site = ? AND ts >= ? ORDER BY ts").bind(name, now - RAW_KEEP_DAYS * 86400),
  ]);
  return {
    // Same shape as the Sheet's Incidents tab, newest first, up to 400 days.
    incidents: inc.results.map((r) => ({ "Name": name, "Start (UTC)": r.start_utc, "End (UTC)": r.end_utc,
                                          "Duration (min)": r.minutes, "Detail": r.detail })),
    events: statusEvents(ev.results),
    site: name,
    generatedAt: new Date(now * 1000).toISOString(),
    // [ts, status, ms, detail] -- detail only kept for non-UP checks
    checks: raw.results.map((r) => [r.ts, r.status, r.ms, r.status === "UP" ? null : r.detail]),
    daily: d.results.map((r) => packRow(r.day, r)),
  };
}

// Status changes and single failed checks, newest first, from raw checks.
// A "blip" is a check that failed from both GitHub and Cloudflare but wasn't
// confirmed by the next check, so no alert went out (recorded as UP with the
// failure in its detail). Runs of blips are merged into one event.
const OK_DETAIL = /^(HTTP [23]\d\d|UptimeRobot)|bot block/i;
function statusEvents(rows) {
  const ev = [];
  let prev = null;
  for (const r of rows) {
    const s = r.status;
    if (prev !== null && s !== prev) {
      ev.push({ ts: r.ts, type: s === "DOWN" ? "down" : s === "MAINT" ? "maint" : prev === "MAINT" ? "maint-end" : "up",
                detail: s === "DOWN" ? r.detail : "" });
    }
    if (s === "UP" && r.detail && !OK_DETAIL.test(r.detail)) {
      const last = ev[ev.length - 1];
      if (last && last.type === "blip" && last.detail === r.detail && r.ts - last.lastTs <= 20 * 60) { last.count++; last.lastTs = r.ts; }
      else ev.push({ ts: r.ts, type: "blip", detail: r.detail, count: 1, lastTs: r.ts });
    }
    prev = s;
  }
  return ev.reverse().slice(0, 300).map(({ lastTs, ...e }) => e);
}

// ---------------------------------------------------------------------------
// Watchdog
// ---------------------------------------------------------------------------
// The monitor runs on GitHub Actions, kicked every 5 min by cron-job.org. If
// either of those stops, or a run keeps crashing, no checks happen and no
// alerts go out -- silently. This runs on Cloudflare (a different network
// and provider) and alerts the same Slack channel, through the same Zapier
// downtime webhook, when the newest "Last Checked" in the Status tab is
// older than WATCHDOG_STALE_MINUTES. State lives in D1 so it alerts once,
// reminds every WATCHDOG_REMIND_MINUTES, and says when checks resume.
const WATCHDOG_STALE_MINUTES = 20;
const WATCHDOG_REMIND_MINUTES = 120;

async function runWatchdog(env, { dryRun }) {
  const accessToken = await getGoogleAccessToken(env.GOOGLE_SERVICE_ACCOUNT_KEY);
  const url = `https://sheets.googleapis.com/v4/spreadsheets/${env.SPREADSHEET_ID}/values/${encodeURIComponent("Status!A:D")}`;
  const res = await fetch(url, { headers: { Authorization: `Bearer ${accessToken}` } });
  if (!res.ok) throw new Error(`Sheet read failed: HTTP ${res.status}`);
  const values = (await res.json()).values || [];
  const header = values[0] || [];
  const statusIdx = header.indexOf("Status");
  const checkedIdx = header.indexOf("Last Checked (UTC)");

  // Newest check across sites that are still being monitored.
  let newest = null;
  for (const row of values.slice(1)) {
    if ((row[statusIdx] || "") === "PAUSED") continue;
    const t = parseSheetTime(row[checkedIdx]);
    if (t && (!newest || t > newest)) newest = t;
  }

  const now = new Date();
  const ageMin = newest ? Math.floor((now - newest) / 60000) : null;
  const isStale = ageMin === null || ageMin >= WATCHDOG_STALE_MINUTES;

  const state = (await env.DB.prepare("SELECT stale, alerted_at FROM watchdog_state WHERE id = 1").first())
    || { stale: 0, alerted_at: null };
  const lastAlert = state.alerted_at ? new Date(state.alerted_at) : null;
  const fmt = (d) => d.toLocaleString("en-GB", { timeZone: "Europe/London", dateStyle: "medium", timeStyle: "short" });
  const lastSeen = newest ? fmt(newest) : "never";

  let message = null;
  let newState = { stale: state.stale, alerted_at: state.alerted_at };
  if (isStale && !state.stale) {
    message = `<!here> :warning: SITE MONITOR STOPPED: no checks have run for ${ageMin ?? "?"} minutes `
      + `(last check ${lastSeen}). Client sites are NOT being monitored until this is fixed. `
      + `Check GitHub Actions and cron-job.org.`;
    newState = { stale: 1, alerted_at: now.toISOString() };
  } else if (isStale && lastAlert && now - lastAlert >= WATCHDOG_REMIND_MINUTES * 60000) {
    message = `<!here> :warning: SITE MONITOR STILL STOPPED: no checks for ${ageMin ?? "?"} minutes (last check ${lastSeen}).`;
    newState = { stale: 1, alerted_at: now.toISOString() };
  } else if (!isStale && state.stale) {
    message = `:white_check_mark: Site monitor is running again as of ${fmt(now)} (latest check ${lastSeen}).`;
    newState = { stale: 0, alerted_at: null };
  }

  if (!dryRun) {
    if (message) {
      const hook = await fetch(env.ZAPIER_WEBHOOK_DOWNTIME, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ message }),
      });
      if (!hook.ok) throw new Error(`Zapier webhook failed: HTTP ${hook.status}`);
    }
    await env.DB.prepare("UPDATE watchdog_state SET stale = ?, alerted_at = ?, last_seen = ? WHERE id = 1")
      .bind(newState.stale, newState.alerted_at, newest ? newest.toISOString() : null)
      .run();
  }

  return {
    newestCheck: newest ? newest.toISOString() : null,
    ageMinutes: ageMin,
    stale: isStale,
    wouldSend: message,
    webhookConfigured: Boolean(env.ZAPIER_WEBHOOK_DOWNTIME),
  };
}

// "YYYY-MM-DD HH:MM UTC" -> Date
function parseSheetTime(str) {
  if (!str) return null;
  const d = new Date(str.replace(" UTC", "Z").replace(" ", "T"));
  return isNaN(d.getTime()) ? null : d;
}

// Exchanges the Google service account key for a short-lived access token,
// using the standard JWT-bearer flow. No external libraries needed --
// Cloudflare Workers' built-in WebCrypto API handles the RS256 signing.
async function getGoogleAccessToken(serviceAccountKeyJson) {
  const key = JSON.parse(serviceAccountKeyJson);
  const now = Math.floor(Date.now() / 1000);

  const header = { alg: "RS256", typ: "JWT" };
  const claimSet = {
    iss: key.client_email,
    scope: "https://www.googleapis.com/auth/spreadsheets.readonly",
    aud: "https://oauth2.googleapis.com/token",
    exp: now + 3600,
    iat: now,
  };

  const encoder = new TextEncoder();
  const base64urlFromBytes = (bytes) =>
    btoa(String.fromCharCode(...new Uint8Array(bytes)))
      .replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/, "");
  const base64urlFromString = (str) =>
    btoa(str).replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/, "");

  const headerEncoded = base64urlFromString(JSON.stringify(header));
  const claimEncoded = base64urlFromString(JSON.stringify(claimSet));
  const signingInput = `${headerEncoded}.${claimEncoded}`;

  const pemContents = key.private_key
    .replace("-----BEGIN PRIVATE KEY-----", "")
    .replace("-----END PRIVATE KEY-----", "")
    .replace(/\s/g, "");
  const binaryDer = Uint8Array.from(atob(pemContents), (c) => c.charCodeAt(0));

  const cryptoKey = await crypto.subtle.importKey(
    "pkcs8",
    binaryDer.buffer,
    { name: "RSASSA-PKCS1-v1_5", hash: "SHA-256" },
    false,
    ["sign"]
  );

  const signature = await crypto.subtle.sign(
    "RSASSA-PKCS1-v1_5",
    cryptoKey,
    encoder.encode(signingInput)
  );

  const jwt = `${signingInput}.${base64urlFromBytes(signature)}`;

  const tokenRes = await fetch("https://oauth2.googleapis.com/token", {
    method: "POST",
    headers: { "Content-Type": "application/x-www-form-urlencoded" },
    body: new URLSearchParams({
      grant_type: "urn:ietf:params:oauth:grant-type:jwt-bearer",
      assertion: jwt,
    }),
  });

  if (!tokenRes.ok) {
    throw new Error(`Token exchange failed: ${await tokenRes.text()}`);
  }

  const tokenData = await tokenRes.json();
  return tokenData.access_token;
}
