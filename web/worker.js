// Fragment API — public web (fragment.mboxcommunity.org)
// Serves the static landing + docs pages (injected at deploy time).
const INDEX_B64 = "__INDEX_B64__";
const DOCS_B64 = "__DOCS_B64__";
const SDK_B64 = "__SDK_B64__";
const PRIVACY_B64 = "__PRIVACY_B64__";
const TERMS_B64 = "__TERMS_B64__";
const STATS_B64 = "__STATS_B64__";
const SITEMAP_B64 = "__SITEMAP_B64__";

function page(b64) {
  const bin = atob(b64);
  const bytes = new Uint8Array(bin.length);
  for (let i = 0; i < bin.length; i++) bytes[i] = bin.charCodeAt(i);
  return new Response(bytes, {
    headers: {
      "Content-Type": "text/html; charset=utf-8",
      "Cache-Control": "no-cache",
      "Content-Security-Policy": "default-src 'self'; script-src 'self' 'unsafe-inline'; style-src 'self' 'unsafe-inline'; img-src 'self' data:; connect-src 'self' https://fragment-api.mboxcommunity.org; font-src 'self' data:; object-src 'none'; base-uri 'self'; frame-ancestors 'self'",
      "X-Content-Type-Options": "nosniff",
      "X-Frame-Options": "SAMEORIGIN",
      "Referrer-Policy": "strict-origin-when-cross-origin",
      "Permissions-Policy": "camera=(), microphone=(), geolocation=(), payment=()",
      "Strict-Transport-Security": "max-age=63072000; includeSubDomains",
    },
  });
}

function xml(b64) {
  const bin = atob(b64);
  const bytes = new Uint8Array(bin.length);
  for (let i = 0; i < bin.length; i++) bytes[i] = bin.charCodeAt(i);
  return new Response(bytes, {
    headers: {
      "Content-Type": "application/xml; charset=utf-8",
      "Cache-Control": "no-cache",
    },
  });
}

export default {
  async fetch(request) {
    const url = new URL(request.url);
    // Clean URLs are canonical — .html addresses redirect to them.
    if (url.pathname === "/index.html") {
      return Response.redirect(url.origin + "/", 301);
    }
    if (url.pathname === "/docs.html") {
      return Response.redirect(url.origin + "/docs", 301);
    }
    if (url.pathname === "/sdk.html") {
      return Response.redirect(url.origin + "/sdk", 301);
    }
    if (url.pathname === "/privacy.html") {
      return Response.redirect(url.origin + "/privacy", 301);
    }
    if (url.pathname === "/terms.html") {
      return Response.redirect(url.origin + "/terms", 301);
    }
    if (url.pathname === "/stats.html") {
      return Response.redirect(url.origin + "/stats", 301);
    }
    if (url.pathname === "/") {
      return page(INDEX_B64);
    }
    if (url.pathname === "/docs") {
      return page(DOCS_B64);
    }
    if (url.pathname === "/sdk") {
      return page(SDK_B64);
    }
    if (url.pathname === "/privacy") {
      return page(PRIVACY_B64);
    }
    if (url.pathname === "/terms") {
      return page(TERMS_B64);
    }
    if (url.pathname === "/stats") {
      return page(STATS_B64);
    }
    if (url.pathname === "/sitemap.xml") {
      return xml(SITEMAP_B64);
    }
    return new Response("Not found", { status: 404 });
  },
};
