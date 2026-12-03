"""Render an asciinema v2 cast (from scripts/record.py) as an animated GIF for the README. Needs Pillow.

    python scripts/cast2gif.py demo.cast docs/images/demo.gif [--font path/to/mono.ttf]

A small terminal: newlines, carriage returns and bold (SGR 1/0); long lines wrap. Headings are bold blue, a paused run
amber, a finished one green. Long pauses are shortened so the GIF stays short."""

from __future__ import annotations

import argparse
import json
import re
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

BG, FG, HEAD, WAIT, OK = (13, 17, 23), (201, 209, 217), (88, 166, 255), (227, 179, 65), (63, 185, 80)
CSI = re.compile(r"\x1b\[([0-9;]*)([A-Za-z])")


def screens(events, width):
    """(time, lines) after each event; a line is [(text, bold)]."""
    lines, bold = [[]], False
    for t, _, data in events:
        pos = 0
        for m in [*CSI.finditer(data), None]:
            text = data[pos:m.start()] if m else data[pos:]
            for ch in text:
                if ch == "\n":
                    lines.append([])
                elif ch == "\r":
                    lines[-1] = []
                elif ch.isprintable():
                    if sum(len(s) for s, _ in lines[-1]) >= width:
                        lines.append([])
                    if lines[-1] and lines[-1][-1][1] == bold:
                        lines[-1][-1] = (lines[-1][-1][0] + ch, bold)
                    else:
                        lines[-1].append((ch, bold))
            if m:
                if m.group(2) == "m":
                    codes = m.group(1).split(";")
                    bold = "1" in codes and "0" not in codes[-1:]
                pos = m.end()
        yield t, [list(l) for l in lines]


def color(line_text: str, is_bold: bool):
    if is_bold:
        return HEAD
    if "PAUSED" in line_text or "WAITING FOR APPROVAL" in line_text:
        return WAIT
    if line_text.lstrip().startswith("DONE") or "demo-app: ok" in line_text:
        return OK
    return FG


def render(lines, width, height, font, bold_font, cw, lh, pad=16):
    im = Image.new("RGB", (pad * 2 + cw * width, pad * 2 + lh * height), BG)
    d = ImageDraw.Draw(im)
    for row, line in enumerate(lines[-height:]):
        x, text = pad, "".join(s for s, _ in line)
        for s, b in line:
            d.text((x, pad + row * lh), s, font=bold_font if b else font, fill=color(text, b))
            x += cw * len(s)
    return im


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("cast")
    ap.add_argument("gif")
    ap.add_argument("--font", default="C:/Windows/Fonts/consola.ttf")
    ap.add_argument("--bold-font", default="C:/Windows/Fonts/consolab.ttf")
    ap.add_argument("--size", type=int, default=15)
    ap.add_argument("--max-pause", type=float, default=2.5)
    a = ap.parse_args()
    rows = Path(a.cast).read_text(encoding="utf-8").splitlines()
    header, events = json.loads(rows[0]), [json.loads(r) for r in rows[1:]]
    width, height = header["width"], header["height"]
    font, bold_font = ImageFont.truetype(a.font, a.size), ImageFont.truetype(a.bold_font, a.size)
    cw, lh = round(font.getlength("M")), round(a.size * 1.45)
    shots = list(screens(events, width))
    frames, durations = [], []
    for i, (t, lines) in enumerate(shots):
        nxt = shots[i + 1][0] if i + 1 < len(shots) else t + 5
        gap = nxt - t
        if gap < 0.05 and i + 1 < len(shots):
            continue  # merge bursts into the next frame
        frames.append(render(lines, width, height, font, bold_font, cw, lh).convert("P", palette=Image.ADAPTIVE, colors=32))
        durations.append(int(1000 * (5 if i + 1 == len(shots) else min(max(gap, 0.08), a.max_pause))))
    frames[0].save(a.gif, save_all=True, append_images=frames[1:], duration=durations, loop=0, optimize=True)
    print(f"{a.gif}: {len(frames)} frames, {sum(durations) / 1000:.0f} s, {Path(a.gif).stat().st_size // 1024} KB")


if __name__ == "__main__":
    main()
