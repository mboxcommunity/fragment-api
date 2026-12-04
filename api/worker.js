// Fragment API — public proxy (fragment-api.mboxcommunity.org)
// Forwards to the VPS backend through its Cloudflare quick tunnel.
// NOTE: the tunnel URL changes when fragtunnel.service restarts —
// update ORIGIN and redeploy (same pattern as the MyanDigit API).
const ORIGIN = "__ORIGIN__";

export default {
  async fetch(request, env) {
    if (request.method === "OPTIONS") {
      return new Response(null, {
        status: 204,
        headers: {
          "Access-Control-Allow-Origin": "*",
          "Access-Control-Allow-Methods": "GET, POST, OPTIONS",
          "Access-Control-Allow-Headers": "Authorization, Content-Type",
          "Access-Control-Max-Age": "86400",
        },
      });
    }
    const url = new URL(request.url);
    const target = ORIGIN + url.pathname + url.search;
    const fwd = new Headers(request.headers);
    if (env && env.ORIGIN_AUTH) {
      fwd.set("X-Origin-Auth", env.ORIGIN_AUTH);
    }
    const init = {
      method: request.method,
      headers: fwd,
    };
    if (request.method !== "GET" && request.method !== "HEAD") {
      init.body = await request.arrayBuffer();
    }
    try {
      const resp = await fetch(target, init);
      return new Response(resp.body, {
        status: resp.status,
        headers: {
          "Content-Type": resp.headers.get("Content-Type") || "application/json",
          "Access-Control-Allow-Origin": "*",
          "X-Content-Type-Options": "nosniff",
          "X-Frame-Options": "DENY",
          "Referrer-Policy": "no-referrer",
          "Strict-Transport-Security": "max-age=63072000; includeSubDomains",
        },
      });
    } catch (e) {
      return new Response(JSON.stringify({
        success: false,
        error: { error_code: "BACKEND_UNREACHABLE", message: String(e).slice(0, 120) },
      }), { status: 502, headers: { "Content-Type": "application/json", "Access-Control-Allow-Origin": "*" } });
    }
  },
};
