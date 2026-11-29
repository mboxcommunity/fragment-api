"""Parsers for Fragment's HTML surfaces (stdlib only).

Fragment exposes NO JSON catalogue: search results and item state are
HTML (see docs/research-auctions.md). These regex parsers extract the
fields our API serves, mirroring the class markers the reference
client (fragment-api-py, utils/html.py) keys on:

- search rows:   <tr class="tm-row-selectable"> with an item link,
                 a .tm-value name, a status label, an .icon-ton price
- gift cards:    <a class="tm-grid-item"> with .item-name / .item-num,
                 .tm-grid-item-status, .tm-grid-item-value.icon-ton
- item pages:    ajInit({...state...}), .tm-section-header-status,
                 .tm-section-bid-info label/value table, countdown
                 <time datetime>, "Bid History" rows

Markup can change upstream; parsers return None/empty rather than
guessing, and callers surface what was actually found.
"""

import html as _html
import json
import re
from decimal import Decimal, InvalidOperation

_TAG_RE = re.compile(r"<[^>]+>")
_WS_RE = re.compile(r"\s+")


def _text(fragment):
    if not fragment:
        return ""
    return _WS_RE.sub(" ", _html.unescape(
        _TAG_RE.sub(" ", fragment))).strip()


def _price(fragment):
    """An .icon-ton element's text -> normalized decimal string."""
    if not fragment:
        return None
    raw = _text(fragment).replace(",", "").replace("~", "").strip()
    m = re.search(r"[0-9]+(?:\.[0-9]+)?", raw)
    if not m:
        return None
    try:
        return str(Decimal(m.group(0)))
    except InvalidOperation:
        return None


def _ton_price_in(scope_html):
    m = re.search(r'icon-ton[^>]*>([^<]+)', scope_html or "")
    return _price(m.group(1)) if m else None


# ---------- page state ----------
def parse_state(page_html):
    """The ajInit({...}) state object embedded in Fragment pages."""
    m = re.search(r"ajInit\(", page_html or "")
    if not m:
        return {}
    try:
        embedded, _ = json.JSONDecoder().raw_decode(
            page_html[m.end():].lstrip())
        state = embedded.get("state") or {}
        return state if isinstance(state, dict) else {}
    except (ValueError, AttributeError):
        return {}


# ---------- search results ----------
def parse_auction_rows(html, prefix):
    """Username/number search rows for one item-page prefix."""
    items = []
    for row in re.findall(r'<tr class="tm-row-selectable[^"]*">.*?</tr>',
                          html or "", re.S):
        m = re.search(rf'href="/{prefix}/([^"?]+)', row)
        if not m:
            continue
        slug = m.group(1)
        name_m = re.search(
            r'table-cell-value tm-value[^>]*>(.*?)</div>', row, re.S)
        status_m = re.search(r'table-cell-status-thin">([^<]+)', row) \
            or re.search(r'tm-status-[a-z]+\b[^>]*>([^<]+)', row)
        date_m = re.search(r'<time[^>]*datetime="([^"]+)"', row)
        items.append({
            "slug": slug,
            "name": _text(name_m.group(1)) if name_m else slug,
            "status": _text(status_m.group(1)) if status_m else None,
            "price_ton": _ton_price_in(row),
            "date": date_m.group(1) if date_m else None,
        })
    return items


def parse_gift_items(html):
    """Gift search cards."""
    items = []
    for card in re.findall(
            r'<a href="/gift/([^"?]+)[^"]*" class="tm-grid-item[^"]*">'
            r"(.*?)</a>", html or "", re.S):
        slug, body = card
        name_m = re.search(r'item-name">(.*?)</span>', body, re.S)
        num_m = re.search(r'item-num">\s*&nbsp;#?([0-9]+)', body) \
            or re.search(r'item-num[^>]*>\s*#?([0-9]+)', body)
        status_m = re.search(r'tm-grid-item-status[^>]*>([^<]+)', body)
        date_m = re.search(r'<time[^>]*datetime="([^"]+)"', body)
        name = _text(name_m.group(1)) if name_m else slug
        if num_m and not name.rstrip().endswith("#" + num_m.group(1)):
            name = f"{name} #{num_m.group(1)}"
        items.append({
            "slug": slug,
            "name": name,
            "status": _text(status_m.group(1)) if status_m else None,
            "price_ton": _price(_first_icon_ton(body)),
            "date": date_m.group(1) if date_m else None,
        })
    return items


def _first_icon_ton(scope_html):
    m = re.search(r'icon-ton[^>]*>([^<]+)', scope_html or "")
    return m.group(1) if m else None


def parse_next_offset(html):
    m = re.search(r'data-next-offset="([^"]+)"', html or "")
    return m.group(1) if m else None


# ---------- item pages ----------
_AUCTION_LABELS = {
    "highest bid": "highest_bid",
    "current bid": "highest_bid",
    "bid step": "bid_step",
    "minimum bid": "minimum_bid",
    "min bid": "minimum_bid",
    "sell price": "sell_price",
    "sale price": "sell_price",
    "buy now": "buy_now_price",
    "buy now price": "buy_now_price",
}


def parse_item_status(page_html):
    m = re.search(r'tm-section-header-status[^>]*>([^<]+)', page_html or "")
    return _text(m.group(1)) if m else None


def parse_bid_info(page_html):
    """The .tm-section-bid-info pricing table -> {label_key: price_ton}
    plus owner wallet / purchased datetime when present (sold items)."""
    out = {}
    i = (page_html or "").find("tm-section-bid-info")
    if i < 0:
        return out
    scope = page_html[i:i + 4000]
    head_m = re.search(r"<thead>(.*?)</thead>", scope, re.S)
    body_m = re.search(r"<tbody>(.*?)</tbody>", scope, re.S)
    if head_m and body_m:
        labels = [_text(x).rstrip(":").lower() for x in
                  re.findall(r"<th[^>]*>(.*?)</th>", head_m.group(1),
                             re.S)]
        cells = re.findall(r"<td[^>]*>(.*?)</td>", body_m.group(1),
                           re.S)
        for label, cell in zip(labels, cells):
            key = _AUCTION_LABELS.get(label)
            if key:
                out[key] = _ton_price_in(cell)
            elif label == "owner":
                w = re.search(
                    r'(?:gram\.org/address/|tonviewer\.com/)'
                    r"([A-Za-z0-9_:\-]+)", cell)
                if w:
                    out["owner_wallet"] = w.group(1)
    pm = re.search(r'Purchased on\s*<time[^>]*datetime="([^"]+)"', scope)
    if pm:
        out["purchased_at"] = pm.group(1)
    return out


def parse_auction_end(page_html):
    m = re.search(r'tm-countdown-timer[^>]*datetime="([^"]+)"',
                  page_html or "") \
        or re.search(r'tm-section-countdown.*?<time[^>]*datetime='
                     r'"([^"]+)"', page_html or "", re.S)
    return m.group(1) if m else None


def parse_bid_history(page_html, limit=10):
    """Rows of the 'Bid History' section: {price_ton, date, wallet}."""
    entries = []
    i = (page_html or "").find("Bid History")
    if i < 0:
        return entries
    scope = page_html[i:i + 20000]
    end = scope.find("Ownership History")
    if end > 0:
        scope = scope[:end]
    for row in re.findall(r"<tr>(.*?)</tr>", scope, re.S):
        if "<td" not in row:
            continue
        date_m = re.search(r'<time[^>]*datetime="([^"]+)"', row)
        wallet_m = re.search(
            r'(?:gram\.org/address/|tonviewer\.com/)([A-Za-z0-9_:\-]+)',
            row)
        price = _ton_price_in(row)
        if price is None and date_m is None and wallet_m is None:
            continue
        entries.append({"price_ton": price,
                        "date": date_m.group(1) if date_m else None,
                        "wallet": wallet_m.group(1) if wallet_m else None})
        if len(entries) >= limit:
            break
    return entries
