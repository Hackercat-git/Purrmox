"""Generated PWA assets (app icon and web manifest), so the dashboard can be added to a phone's home screen."""
import struct
import zlib

ICON_SVG = """<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 100 100"><defs><linearGradient id="g" x1="0" y1="0" x2="1" y2="1">
<stop offset="0" stop-color="#4c9aff"/><stop offset="1" stop-color="#7c5cff"/></linearGradient></defs>
<rect width="100" height="100" rx="22" fill="url(#g)"/><text x="50" y="68" font-size="58" font-weight="700" text-anchor="middle"
fill="#fff" font-family="system-ui,sans-serif">P</text></svg>"""

# 5x7 bitmap of the letter "P"
_P = ["1111.", "1...1", "1...1", "1111.", "1....", "1....", "1...."]


def icon_png(size):
    """A gradient square with a white 'P', as PNG bytes (pure Python, no imaging library needed)."""
    cell = max(1, size // 12)
    glyph_w, glyph_h = 5 * cell, 7 * cell
    x0, y0 = (size - glyph_w) // 2, (size - glyph_h) // 2
    rows = []
    for y in range(size):
        row = bytearray([0])
        for x in range(size):
            gx, gy = x - x0, y - y0
            on = 0 <= gx < glyph_w and 0 <= gy < glyph_h and _P[gy // cell][gx // cell] == "1"
            if on:
                row += b"\xff\xff\xff"
            else:
                t = (x + y) / (2 * size)
                row += bytes((int(76 + (124 - 76) * t), int(154 + (92 - 154) * t), int(255 + (255 - 255) * t)))
        rows.append(bytes(row))
    raw = b"".join(rows)

    def chunk(tag, data):
        c = struct.pack(">I", len(data)) + tag + data
        return c + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)

    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", size, size, 8, 2, 0, 0, 0)) +
            chunk(b"IDAT", zlib.compress(raw, 9)) + chunk(b"IEND", b""))


MANIFEST = {
    "name": "Purrmox", "short_name": "Homelab", "start_url": "/", "display": "standalone",
    "background_color": "#0b0f14", "theme_color": "#0b0f14",
    "icons": [{"src": "/icon-192.png", "sizes": "192x192", "type": "image/png"},
              {"src": "/icon-512.png", "sizes": "512x512", "type": "image/png"},
              {"src": "/icon.svg", "sizes": "any", "type": "image/svg+xml"}],
}
