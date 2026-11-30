"""Build stats.html for the Fragment API web, reusing the docs.html
shell (head/style/nav) so the design matches exactly.

The page is the owner's usage window: it renders nothing until the
admin key is entered, then fetches /api/v1/admin/stats from the API
with the key as a Bearer token. The key is kept in sessionStorage
only (gone when the tab closes)."""
import os

HERE = os.path.dirname(os.path.abspath(__file__))
docs = open(os.path.join(HERE, "docs.html")).read()

marker = '<div class="wrap">'
head = docs.split(marker)[0] + marker + "\n"
head = head.replace("<title>Docs — Fragment API</title>",
                    "<title>Stats — Fragment API</title>")
head = head.replace(
    '<meta name="description" content="Fragment API documentation: '
    'authentication, endpoints, errors, and the local-signing Python SDK.">',
    '<meta name="description" content="Fragment API service statistics (owner only).">')
head = head.replace("</style>", """
  .cards{display:grid;grid-template-columns:repeat(4,1fr);gap:12px;margin:18px 0}
  .card{background:var(--panel);border:1px solid var(--line);border-radius:12px;padding:16px}
  .card .n{font-size:26px;font-weight:800;color:var(--text)}
  .card .c{font-size:13px;color:var(--muted);margin-top:2px}
  .keyrow{display:flex;gap:10px;margin:16px 0;max-width:560px}
  .keyrow input{flex:1;background:#0a0e13;border:1px solid var(--line);border-radius:8px;color:var(--text);padding:10px 12px;font-size:15px}
  .keyrow button,.ghost{background:transparent;border:1px solid var(--accent);color:var(--accent);border-radius:8px;padding:10px 18px;font-size:15px;cursor:pointer}
  .ghost{border-color:var(--line);color:var(--muted);padding:6px 12px;font-size:13.5px}
  .chip{display:inline-block;border:1px solid var(--line);border-radius:999px;padding:2px 10px;margin:0 6px 6px 0;font-size:13.5px;color:var(--muted)}
  .chip b{color:var(--text)}
  #err{color:#ff7b72;min-height:24px}
  .hidden{display:none}
</style>""")

FOOTER = ('<footer>© 2026 MBOX Community. All rights reserved. '
          'Fragment API by MBOX Community. Independent service — not '
          'affiliated with Telegram or Fragment. · '
          '<a href="/privacy">Privacy</a> · <a href="/terms">Terms</a>'
          '</footer>\n</div>\n</body>\n</html>\n')

BODY = """
  <h1>Service Stats</h1>
  <p>Owner only. Enter the admin key to load live usage data — who is
  using the API, how many orders, and what fees were booked. Times are
  shown in Asia/Yangon; daily rows are UTC days.</p>

  <div class="keyrow" id="keyrow">
    <input type="password" id="key" placeholder="Admin key (fadm_…)" autocomplete="off">
    <button id="load">Load stats</button>
  </div>
  <p id="err"></p>

  <div id="stats" class="hidden">
    <div class="cards">
      <div class="card"><div class="n" id="c-customers">–</div><div class="c">Customers seen</div></div>
      <div class="card"><div class="n" id="c-orders">–</div><div class="c">Orders total</div></div>
      <div class="card"><div class="n" id="c-success">–</div><div class="c">Successful orders</div></div>
      <div class="card"><div class="n" id="c-requests">–</div><div class="c">API requests (14 days)</div></div>
    </div>
    <p><button class="ghost" id="refresh">Refresh</button>
       <button class="ghost" id="forget">Forget key on this device</button></p>

    <h2>Orders by status</h2>
    <p id="by-status"></p>

    <h2>Fees booked</h2>
    <p id="fees"></p>

    <h2>Customers</h2>
    <table><thead><tr><th>Customer</th><th>Orders</th><th>Success</th><th>Requests</th><th>First seen</th><th>Last seen</th></tr></thead>
    <tbody id="customers"></tbody></table>

    <h2>Daily usage (UTC)</h2>
    <table><thead><tr><th>Day</th><th>Requests</th><th>Customers</th><th>Sessions</th></tr></thead>
    <tbody id="days"></tbody></table>

    <h2>Recent orders</h2>
    <table><thead><tr><th>Order</th><th>Customer</th><th>Product</th><th>Currency</th><th>Status</th><th>Cost</th><th>When</th></tr></thead>
    <tbody id="recent"></tbody></table>
  </div>

<script>
const API = "https://fragment-api.mboxcommunity.org/api/v1/admin/stats";
const $ = id => document.getElementById(id);
function fmtTime(ts) {
  if (!ts) return "–";
  return new Date(ts * 1000).toLocaleString("en-GB", { timeZone: "Asia/Yangon", hour12: false });
}
function fmtAmt(v, cur) {
  if (v === null || v === undefined) return "–";
  if (cur === "TON") return (v / 1e9).toFixed(4).replace(/0+$/, "").replace(/\\.$/, "") + " TON";
  if (cur === "USDT") return (v / 1e6).toFixed(2) + " USDT";
  return String(v);
}
async function load() {
  const key = $("key").value.trim() || sessionStorage.getItem("fadm_key") || "";
  if (!key) { $("err").textContent = "Enter the admin key first."; return; }
  $("err").textContent = "Loading…";
  try {
    const r = await fetch(API, { headers: { "Authorization": "Bearer " + key } });
    const d = await r.json();
    if (!r.ok || !d.success) throw new Error(d.error && d.error.message || ("HTTP " + r.status));
    sessionStorage.setItem("fadm_key", key);
    render(d.stats);
    $("err").textContent = "";
  } catch (e) {
    $("err").textContent = "Could not load stats: " + e.message;
  }
}
function render(s) {
  $("stats").classList.remove("hidden");
  $("c-customers").textContent = s.customers.length;
  $("c-orders").textContent = s.orders_total;
  $("c-success").textContent = s.orders_by_status.success || 0;
  $("c-requests").textContent = s.days.reduce((a, d) => a + d.requests, 0);
  $("by-status").innerHTML = Object.keys(s.orders_by_status).sort()
    .map(k => '<span class="chip">' + k + ": <b>" + s.orders_by_status[k] + "</b></span>").join("");
  const fees = Object.keys(s.fees_booked);
  $("fees").innerHTML = fees.length
    ? fees.map(c => '<span class="chip">' + c + ": <b>" + fmtAmt(s.fees_booked[c].total, c) + "</b> (" + s.fees_booked[c].entries + " entries)</span>").join("")
    : "No fees booked yet.";
  $("customers").innerHTML = s.customers.map(c =>
    "<tr><td><code>" + c.customer_id + "</code></td><td>" + c.orders + "</td><td>" + c.successes +
    "</td><td>" + c.requests + "</td><td>" + fmtTime(c.first_seen) + "</td><td>" + fmtTime(c.last_seen) + "</td></tr>").join("");
  $("days").innerHTML = s.days.map(d =>
    "<tr><td>" + d.day + "</td><td>" + d.requests + "</td><td>" + d.customers + "</td><td>" + d.sessions + "</td></tr>").join("");
  $("recent").innerHTML = s.recent_orders.map(o =>
    "<tr><td><code>" + o.id.slice(0, 13) + "…</code></td><td><code>" + o.customer_id.slice(0, 13) +
    "…</code></td><td>" + o.product + "</td><td>" + o.currency + "</td><td>" + o.status +
    "</td><td>" + fmtAmt(o.cost_amount, o.currency) + "</td><td>" + fmtTime(o.created_at) + "</td></tr>").join("");
}
$("load").onclick = load;
$("key").addEventListener("keydown", e => { if (e.key === "Enter") load(); });
$("refresh").onclick = load;
$("forget").onclick = () => { sessionStorage.removeItem("fadm_key"); $("key").value = ""; $("stats").classList.add("hidden"); };
if (sessionStorage.getItem("fadm_key")) { $("key").value = sessionStorage.getItem("fadm_key"); load(); }
</script>
"""

html = head + BODY + FOOTER
with open(os.path.join(HERE, "stats.html"), "w") as f:
    f.write(html)
print("stats.html written:", len(html), "bytes")
