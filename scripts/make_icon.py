"""Generate multi-size Windows .ico icon for AI-Monitor.exe."""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from PIL import Image, ImageDraw


def build_hi_res_icon(size: int = 256) -> Image.Image:
    fg = "#10b981"
    ring = "#064e3b"
    img = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)
    s = size / 64.0
    draw.rounded_rectangle(
        (int(3 * s), int(3 * s), int(61 * s), int(61 * s)),
        radius=int(14 * s),
        fill="#0f172a",
        outline=fg,
        width=max(2, int(4 * s)),
    )
    draw.ellipse(
        (int(15 * s), int(15 * s), int(49 * s), int(49 * s)),
        outline=ring,
        width=max(2, int(3 * s)),
    )
    draw.ellipse((int(24 * s), int(24 * s), int(40 * s), int(40 * s)), fill=fg)
    draw.ellipse((int(45 * s), int(11 * s), int(53 * s), int(19 * s)), fill="#38bdf8")
    return img


def main() -> None:
    out = ROOT / "assets" / "app.ico"
    out.parent.mkdir(parents=True, exist_ok=True)
    img = build_hi_res_icon(256)
    img.save(out, format="ICO", sizes=[(16, 16), (24, 24), (32, 32), (48, 48), (64, 64), (128, 128), (256, 256)])
    print(f"Generated {out}")


if __name__ == "__main__":
    main()
