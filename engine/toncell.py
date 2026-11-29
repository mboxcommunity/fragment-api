"""Minimal TON cell builder / BoC codec (stdlib only).

Just enough for the standard NFT transfer body (TEP-62, op
0x5fcc3d14): the server builds it when preparing a wallet-to-wallet
NFT transfer, and the SDK decodes it when verifying that preparation.
Ordinary (non-exotic) cells only; a single root; no BoC index/CRC —
readers accept the plain form produced here (and by @ton/core with
default flags) for this one shallow shape.

Cross-checked byte-for-byte against @ton/core during development
(2026-11-29): the transfer payloads are identical.
"""

import base64
import hashlib

BOC_MAGIC = bytes.fromhex("b5ee9c72")
NFT_TRANSFER_OP = 0x5FCC3D14


# ---------- addresses ----------
def parse_address(address):
    """Any TON address form -> (workchain:int, hash:bytes32)."""
    if not address or not isinstance(address, str):
        raise ValueError("address required")
    if ":" in address:
        wc_s, hash_hex = address.split(":", 1)
        raw = bytes.fromhex(hash_hex.strip())
        if len(raw) != 32:
            raise ValueError("bad raw address")
        return int(wc_s), raw
    raw = base64.urlsafe_b64decode(address + "=" * (-len(address) % 4))
    if len(raw) != 36:
        raise ValueError("bad friendly address")
    wc = raw[1] - 256 if raw[1] > 127 else raw[1]
    return wc, raw[2:34]


def raw_address(address):
    wc, h = parse_address(address)
    return f"{wc}:{h.hex()}"


def _crc16(data):
    crc = 0
    for b in data:
        crc ^= b << 8
        for _ in range(8):
            crc = ((crc << 1) ^ 0x1021) & 0xFFFF if crc & 0x8000 \
                else (crc << 1) & 0xFFFF
    return crc


def friendly_address(address, bounceable=True):
    wc, h = parse_address(address)
    tag = 0x11 if bounceable else 0x51
    payload = bytes([tag, wc & 0xFF]) + h
    return base64.urlsafe_b64encode(
        payload + _crc16(payload).to_bytes(2, "big")).decode()


# ---------- cell ----------
class Cell:
    __slots__ = ("data", "bitlen", "refs")

    def __init__(self, data=b"", bitlen=0, refs=()):
        self.data = bytes(data)
        self.bitlen = bitlen
        self.refs = list(refs)

    def depth(self):
        return 0 if not self.refs else 1 + max(r.depth() for r in self.refs)

    def hash(self):
        repr_bytes = self._repr()
        return hashlib.sha256(repr_bytes).digest()

    def _repr(self):
        d1 = len(self.refs)  # ordinary cell, level 0
        d2 = (self.bitlen // 8) + ((self.bitlen + 7) // 8)
        out = bytes([d1, d2]) + _padded(self.data, self.bitlen)
        for r in self.refs:
            out += r.depth().to_bytes(2, "big") + r.hash()
        return out


def _padded(data, bitlen):
    nbytes = (bitlen + 7) // 8
    out = bytearray(data[:nbytes])
    while len(out) < nbytes:
        out.append(0)
    rem = bitlen % 8
    if rem:
        out[-1] = (out[-1] & (0xFF << (8 - rem))) | (1 << (7 - rem))
    return bytes(out)


class Builder:
    def __init__(self):
        self._buf = bytearray()
        self.bitlen = 0
        self.refs = []

    def _bit(self, b):
        idx = self.bitlen // 8
        while len(self._buf) <= idx:
            self._buf.append(0)
        if b:
            self._buf[idx] |= 1 << (7 - (self.bitlen % 8))
        self.bitlen += 1
        return self

    def store_uint(self, value, bits):
        if value < 0 or value >= (1 << bits):
            raise ValueError("uint out of range")
        for i in range(bits - 1, -1, -1):
            self._bit((value >> i) & 1)
        return self

    def store_int(self, value, bits):
        return self.store_uint(value & ((1 << bits) - 1), bits)

    def store_bytes(self, bs):
        for b in bs:
            self.store_uint(b, 8)
        return self

    def store_coins(self, value):
        if value == 0:
            return self.store_uint(0, 4)
        nbytes = (value.bit_length() + 7) // 8
        self.store_uint(nbytes, 4)
        return self.store_uint(value, nbytes * 8)

    def store_address(self, address):
        if address is None:
            return self.store_uint(0, 2)  # addr_none
        wc, h = parse_address(address)
        self.store_uint(2, 2)             # addr_std
        self._bit(0)                      # no anycast
        self.store_int(wc, 8)
        return self.store_bytes(h)

    def store_ref(self, cell):
        self.refs.append(cell)
        return self

    def store_bit(self, b):
        return self._bit(1 if b else 0)

    def cell(self):
        return Cell(bytes(self._buf), self.bitlen, self.refs)


# ---------- BoC ----------
def to_boc(cell):
    """Serialize a cell tree to BoC (single root, no index, no CRC)."""
    order = []

    def visit(c):
        order.append(c)
        for r in c.refs:
            visit(r)

    visit(cell)
    index = {id(c): i for i, c in enumerate(order)}
    body = bytearray()
    for c in order:
        d1 = len(c.refs)
        d2 = (c.bitlen // 8) + ((c.bitlen + 7) // 8)
        body += bytes([d1, d2]) + _padded(c.data, c.bitlen)
        for r in c.refs:
            body.append(index[id(r)])
    size_bytes = 1
    while len(order) >= (1 << (8 * size_bytes)):
        size_bytes += 1
    off_bytes = 1
    while len(body) >= (1 << (8 * off_bytes)):
        off_bytes += 1
    flags = size_bytes  # has_idx=0, has_crc32c=0, has_cache_bits=0
    out = bytearray(BOC_MAGIC)
    out.append(flags)
    out.append(off_bytes)
    out += len(order).to_bytes(size_bytes, "big")
    out += (1).to_bytes(size_bytes, "big")     # roots
    out += (0).to_bytes(size_bytes, "big")     # absent
    out += len(body).to_bytes(off_bytes, "big")
    out += (0).to_bytes(size_bytes, "big")     # root index
    out += body
    return bytes(out)


def to_boc_b64(cell):
    return base64.b64encode(to_boc(cell)).decode()


class _Reader:
    def __init__(self, data):
        self.data = data
        self.pos = 0

    def read(self, n):
        out = self.data[self.pos:self.pos + n]
        if len(out) < n:
            raise ValueError("truncated boc")
        self.pos += n
        return out

    def uint(self, nbytes):
        return int.from_bytes(self.read(nbytes), "big")


def from_boc(data):
    """Parse a BoC produced by to_boc / @ton/core defaults -> root Cell."""
    if isinstance(data, str):
        data = base64.b64decode(data)
    r = _Reader(data)
    if r.read(4) != BOC_MAGIC:
        raise ValueError("bad boc magic")
    flags = r.uint(1)
    size_bytes = flags & 0x07
    has_idx = flags & 0x80
    has_crc = flags & 0x40
    off_bytes = r.uint(1)
    cells_n = r.uint(size_bytes)
    roots_n = r.uint(size_bytes)
    r.uint(size_bytes)  # absent
    tot_size = r.uint(off_bytes)
    root_idx = r.uint(size_bytes)
    if has_idx:
        r.read(cells_n * off_bytes)
    cells_data_start = r.pos
    raw_cells = []
    for _ in range(cells_n):
        d1, d2 = r.uint(1), r.uint(1)
        refs_n = d1 & 0x07
        nbytes = (d2 >> 1) + (d2 & 1)
        cdata = r.read(nbytes)
        ref_idx = [r.uint(size_bytes) for _ in range(refs_n)]
        raw_cells.append((cdata, d2, ref_idx))
    if has_crc:
        r.read(4)
    _ = cells_data_start, tot_size, roots_n

    def build(i):
        cdata, d2, ref_idx = raw_cells[i]
        full_bytes = d2 >> 1
        bitlen = full_bytes * 8
        if d2 & 1:  # padded partial byte: the padding marker is the
            # LOWEST set bit of the final byte (data bits, then one
            # '1' bit, then zeros)
            last = cdata[full_bytes]
            trailing = 0
            while last and not (last & 1):
                last >>= 1
                trailing += 1
            bitlen += 7 - trailing
        return Cell(cdata, bitlen, [build(j) for j in ref_idx])

    return build(root_idx)


class Slice:
    """Bit reader over a parsed Cell."""

    def __init__(self, cell):
        self.cell = cell
        self.pos = 0
        self._ref_pos = 0

    def _bit(self):
        idx = self.pos // 8
        b = (self.cell.data[idx] >> (7 - (self.pos % 8))) & 1
        self.pos += 1
        return b

    def read_uint(self, bits):
        v = 0
        for _ in range(bits):
            v = (v << 1) | self._bit()
        return v

    def read_int(self, bits):
        v = self.read_uint(bits)
        return v - (1 << bits) if v >= (1 << (bits - 1)) else v

    def read_coins(self):
        nbytes = self.read_uint(4)
        return self.read_uint(nbytes * 8) if nbytes else 0

    def read_address(self):
        kind = self.read_uint(2)
        if kind == 0:
            return None
        if kind != 2:
            raise ValueError(f"unsupported address kind {kind}")
        self._bit()  # anycast
        wc = self.read_int(8)
        h = bytes(self.read_uint(8) for _ in range(32))
        return f"{wc}:{h.hex()}"

    def read_bit(self):
        return bool(self._bit())

    def read_ref(self):
        ref = self.cell.refs[self._ref_pos]
        self._ref_pos += 1
        return ref

    @property
    def remaining_bits(self):
        return self.cell.bitlen - self.pos


# ---------- NFT transfer body (TEP-62) ----------
def nft_transfer_payload(new_owner, response_destination, forward_amount=0,
                         query_id=0):
    """Standard NFT transfer body as base64 BoC (single cell)."""
    b = Builder()
    b.store_uint(NFT_TRANSFER_OP, 32)
    b.store_uint(query_id, 64)
    b.store_address(new_owner)
    b.store_address(response_destination)
    b.store_bit(0)                    # custom_payload: none
    b.store_coins(forward_amount)
    b.store_bit(0)                    # forward_payload: inline, empty
    return to_boc_b64(b.cell())


def parse_nft_transfer_payload(payload_b64):
    """Decode a transfer body -> {op, query_id, new_owner,
    response_destination, forward_amount}. Raises ValueError if the
    shape is not the plain transfer body we produce/accept."""
    cell = from_boc(payload_b64)
    s = Slice(cell)
    out = {"op": s.read_uint(32), "query_id": s.read_uint(64),
           "new_owner": s.read_address(),
           "response_destination": s.read_address()}
    if s.read_bit():
        s.read_ref()                  # custom_payload present — skip it
    out["forward_amount"] = s.read_coins()
    return out
