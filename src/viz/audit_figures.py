"""Checks saved figures: both formats, 300 DPI, size, content, nothing cut off at the edge, and greyscale legibility.

Usage: ``python -m src.viz.audit_figures``
"""

from __future__ import annotations

import argparse
from itertools import combinations
from pathlib import Path

import numpy as np
from matplotlib.colors import to_rgb
from PIL import Image

from src.viz.make_figures import DPI, ROOT, STYLE

MIN_INCHES, MAX_INCHES = (6.0, 4.0), (12.0, 10.0)
MIN_INK = 0.01  # share of clearly dark pixels in each quadrant-sized region that must hold content
MIN_GREY_STEP = 0.10


def luminance(color: str) -> float:
    """Relative luminance from 0 (black) to 1 (white), WCAG definition."""
    channels = [c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4 for c in to_rgb(color)]
    return float(np.dot(channels, (0.2126, 0.7152, 0.0722)))


def audit_styles() -> list[str]:
    """Monitors whose colours look alike in greyscale must differ in both marker and line style."""
    problems = []
    for (a, one), (b, two) in combinations(STYLE.items(), 2):
        close = abs(luminance(one["color"]) - luminance(two["color"])) < MIN_GREY_STEP
        if close and (one["marker"] == two["marker"] or one["linestyle"] == two["linestyle"]):
            problems.append(f"{a} and {b} are hard to tell apart in greyscale")
    return problems


def audit_png(path: Path) -> list[str]:
    """Problems with one PNG."""
    problems = []
    with Image.open(path) as image:
        dpi = image.info.get("dpi", (0, 0))
        grey = np.asarray(image.convert("L"), dtype=float) / 255
    if any(abs(d - DPI) > 1 for d in dpi):
        problems.append(f"resolution is {dpi[0]:.0f} DPI, not {DPI}")
    height, width = (n / DPI for n in grey.shape)
    if not (MIN_INCHES[0] <= width <= MAX_INCHES[0] and MIN_INCHES[1] <= height <= MAX_INCHES[1]):
        problems.append(f"size {width:.1f} x {height:.1f} in is outside the allowed range")
    dark = grey < 0.5
    rows, columns = np.array_split(dark, 2), 2
    if any(part.mean() < MIN_INK / 4 for row in rows for part in np.array_split(row, columns, axis=1)):
        problems.append("a quarter of the figure is almost empty")
    if dark.mean() < MIN_INK:
        problems.append("almost nothing is dark enough to read in greyscale")
    edge = np.concatenate([dark[:3].ravel(), dark[-3:].ravel(), dark[:, :3].ravel(), dark[:, -3:].ravel()])
    if edge.any():
        problems.append("content touches the edge and may be cut off")
    return problems


def audit(directory: Path) -> dict[str, list[str]]:
    """Problems per figure name. Every figure needs both formats."""
    names = sorted({p.stem for p in directory.glob("fig*") if p.suffix in (".pdf", ".png")})
    if not names:
        return {"figures": [f"none found in {directory}"]}
    report = {"styles": audit_styles()}
    for name in names:
        pdf, png = directory / f"{name}.pdf", directory / f"{name}.png"
        problems = [] if pdf.exists() and pdf.read_bytes()[:5] == b"%PDF-" else ["PDF is missing or invalid"]
        report[name] = problems + (audit_png(png) if png.exists() else ["PNG is missing"])
    return report


def main() -> None:
    parser = argparse.ArgumentParser(description="Audit saved figures")
    parser.add_argument("--figures", default=ROOT / "figures", type=Path)
    report = audit(parser.parse_args().figures)
    for name, problems in report.items():
        print(f"{name}: {'; '.join(problems) or 'ok'}")
    if any(report.values()):
        raise SystemExit(1)


if __name__ == "__main__":
    main()
