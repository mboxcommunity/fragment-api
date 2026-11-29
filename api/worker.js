// Fragment API — public proxy (fragment-api.mboxcommunity.org)
// Forwards to the VPS backend through its Cloudflare quick tunnel.
// NOTE: the tunnel URL changes when fragtunnel.service restarts —
// update ORIGIN and redeploy (same pattern as the MyanDigit API).
const ORIGIN = "__ORIGIN__";

export default {
  async fetch(request) {
    const url = new URL(request.url);
    const target = ORIGIN + url.pathname + url.search;
    const init = {
      method: request.method,
      headers: new Headers(request.headers),
    };
    if (request.method !== "GET" && request.method !== "HEAD") {
      init.body = await request.arrayBuffer();
    }
    try {
      const resp = await fetch(target, init);
      return new Response(resp.body, {
        status: resp.status,
        headers: { "Content-Type": resp.headers.get("Content-Type") || "application/json" },
      });
    } catch (e) {
      return new Response(JSON.stringify({
        success: false,
        error: { error_code: "BACKEND_UNREACHABLE", message: String(e).slice(0, 120) },
      }), { status: 502, headers: { "Content-Type": "application/json" } });
    }
  },
};
