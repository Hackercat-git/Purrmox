"""A small QR code encoder (byte mode, error correction L, versions 1-6) that renders SVG. No dependencies."""

# version -> (data codewords, error correction codewords per block, blocks)
VERSIONS = {1: (19, 7, 1), 2: (34, 10, 1), 3: (55, 15, 1), 4: (80, 20, 1), 5: (108, 26, 1), 6: (136, 18, 2)}
MAX_BYTES = VERSIONS[6][0] - 2

_EXP, _LOG = [0] * 512, [0] * 256
_x = 1
for _i in range(255):
    _EXP[_i] = _x
    _LOG[_x] = _i
    _x <<= 1
    if _x & 0x100:
        _x ^= 0x11D
for _i in range(255, 512):
    _EXP[_i] = _EXP[_i - 255]


def _mul(a, b):
    return _EXP[_LOG[a] + _LOG[b]] if a and b else 0


def _ecc(data, count):
    """Reed-Solomon error correction codewords."""
    gen = [1]
    for i in range(count):
        nxt = gen + [0]
        for j, g in enumerate(gen):
            nxt[j + 1] ^= _mul(g, _EXP[i])
        gen = nxt
    rest = list(data) + [0] * count
    for i in range(len(data)):
        factor = rest[i]
        if factor:
            for j, g in enumerate(gen):
                rest[i + j] ^= _mul(g, factor)
    return rest[len(data):]


def _codewords(payload, version):
    size, per_block, blocks = VERSIONS[version]
    bits = "0100" + format(len(payload), "08b") + "".join(format(b, "08b") for b in payload)
    bits += "0" * min(4, size * 8 - len(bits))
    bits += "0" * (-len(bits) % 8)
    data = [int(bits[i:i + 8], 2) for i in range(0, len(bits), 8)]
    pads = (0xEC, 0x11)
    data += [pads[i % 2] for i in range(size - len(data))]
    step = size // blocks
    parts = [data[i * step:(i + 1) * step] for i in range(blocks)]
    checks = [_ecc(p, per_block) for p in parts]
    return [p[i] for i in range(step) for p in parts] + [c[i] for i in range(per_block) for c in checks]


def _format_bits(mask):
    value = (1 << 3) | mask   # 01 = error correction level L
    rest = value << 10
    for i in range(14, 9, -1):
        if rest >> i & 1:
            rest ^= 0x537 << (i - 10)
    return ((value << 10) | rest) ^ 0x5412


def matrix(text):
    """Return the QR modules as a list of rows of booleans (mask pattern 0)."""
    payload = text.encode("utf-8")
    version = next((v for v, (size, _e, _b) in VERSIONS.items() if len(payload) + 2 <= size), None)
    if version is None:
        raise ValueError(f"text too long for a QR code (at most {MAX_BYTES} bytes)")
    n = 17 + 4 * version
    m = [[None] * n for _ in range(n)]

    def put(r, c, dark):
        if 0 <= r < n and 0 <= c < n:
            m[r][c] = dark

    for top, left in ((0, 0), (0, n - 7), (n - 7, 0)):
        for r in range(-1, 8):
            for c in range(-1, 8):
                ring = max(abs(r - 3), abs(c - 3))
                put(top + r, left + c, ring in (0, 1, 3))
    if version > 1:
        for r in range(-2, 3):
            for c in range(-2, 3):
                put(n - 7 + r, n - 7 + c, max(abs(r), abs(c)) != 1)
    for i in range(8, n - 8):
        put(6, i, i % 2 == 0)
        put(i, 6, i % 2 == 0)

    bits = _format_bits(0)
    for i in range(15):
        dark = bool(bits >> i & 1)
        if i < 6:
            put(i, 8, dark)
        elif i < 8:
            put(i + 1, 8, dark)
        else:
            put(n - 15 + i, 8, dark)
        if i < 8:
            put(8, n - 1 - i, dark)
        elif i < 9:
            put(8, 7, dark)
        else:
            put(8, 14 - i, dark)
    put(n - 8, 8, True)

    stream = [bool(w >> (7 - i) & 1) for w in _codewords(payload, version) for i in range(8)]
    pos, upward, col = 0, True, n - 1
    while col > 0:
        if col == 6:
            col -= 1
        for r in range(n - 1, -1, -1) if upward else range(n):
            for c in (col, col - 1):
                if m[r][c] is None:
                    bit = stream[pos] if pos < len(stream) else False
                    m[r][c] = bit != ((r + c) % 2 == 0)
                    pos += 1
        upward = not upward
        col -= 2
    return m


def svg(text, border=4):
    m = matrix(text)
    n = len(m) + 2 * border
    path = "".join(f"M{c + border} {r + border}h1v1h-1z" for r, row in enumerate(m) for c, dark in enumerate(row)
                   if dark)
    return (f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {n} {n}" shape-rendering="crispEdges">'
            f'<rect width="{n}" height="{n}" fill="#fff"/><path d="{path}" fill="#000"/></svg>')
