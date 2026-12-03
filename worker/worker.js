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
};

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
