// Fragment API — public web (fragment.mboxcommunity.org)
// Serves the static landing + docs pages (injected at deploy time).
const INDEX_B64 = "__INDEX_B64__";
const DOCS_B64 = "__DOCS_B64__";
const SDK_B64 = "__SDK_B64__";

function page(b64) {
  const bin = atob(b64);
  const bytes = new Uint8Array(bin.length);
  for (let i = 0; i < bin.length; i++) bytes[i] = bin.charCodeAt(i);
  return new Response(bytes, {
    headers: {
      "Content-Type": "text/html; charset=utf-8",
      "Cache-Control": "no-cache",
    },
  });
}

export default {
  async fetch(request) {
    const url = new URL(request.url);
    if (url.pathname === "/" || url.pathname === "/index.html") {
      return page(INDEX_B64);
    }
    if (url.pathname === "/docs" || url.pathname === "/docs.html") {
      return page(DOCS_B64);
    }
    if (url.pathname === "/sdk" || url.pathname === "/sdk.html") {
      return page(SDK_B64);
    }
    return new Response("Not found", { status: 404 });
  },
};
