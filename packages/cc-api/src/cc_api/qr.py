"""QR codes as inline SVG (setup card, TOTP setup)."""

import segno


def qr_svg(data: str, scale: int = 4) -> str:
    return segno.make(data, error="m").svg_inline(scale=scale, border=2)
