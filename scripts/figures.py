#!/usr/bin/env python3
"""Draw the figures of the README in assets/, for light and dark pages.

Text becomes outlines, because GitHub loads no fonts for an image. This needs
fontTools and the variable fonts Geist.ttf and GeistMono.ttf (OFL):

    python3 scripts/figures.py --fonts DIRECTORY

The chart reads bench/results. The session is copied from a real one.
"""
import argparse
import json
import re
import statistics
from pathlib import Path

from fontTools.pens.svgPathPen import SVGPathPen
from fontTools.pens.transformPen import TransformPen
from fontTools.ttLib import TTFont
from fontTools.varLib.instancer import instantiateVariableFont

ROOT = Path(__file__).resolve().parents[1]
RED = "#dc1f3a"
THEMES = {
    "light": dict(ink="#0c0c0c", muted="#69635c", quiet="#b8b1a8", line="#ddd7cf", card="#faf8f5"),
    "dark": dict(ink="#f4f1ec", muted="#a8a29a", quiet="#615c56", line="#34312e", card="#141312"),
}

SESSION = (
    (">>> ", 'vm = Box("alpine")'),
    (">>> ", 'vm.shell("x=41")'),
    (">>> ", "copy = vm.fork()", "copies the running shell too"),
    (">>> ", 'copy.shell("x=$((x+1)); echo $x")["stdout"]'),
    ("", r"'42\n'"),
    (">>> ", 'vm.shell("echo $x")["stdout"]'),
    ("", r"'41\n'"),
    None,
    (">>> ", 'vm.write("notes", "keep me")'),
    (">>> ", 'vm.trial("rm -rf * && ls | wc -l")["stdout"]', "always undone"),
    ("", r"'0\n'"),
    (">>> ", 'vm.read("notes")'),
    ("", "'keep me'"),
)

RUNTIMES = (("bloodbox", "Bloodbox"), ("cloud-hypervisor", "Cloud Hypervisor"), ("qemu", "QEMU"),
            ("firecracker", "Firecracker"), ("libkrun", "libkrun"))
PANELS = (("cold_us", 1000, "Launch", "ms, to the first output", "{:.0f}"),
          ("idle_pss_kib", 1024, "Idle memory", "MiB, one VM", "{:.0f}"),
          ("agent_us", 1000, "Coding loop", "ms, five commands", "{:.1f}"))


class Canvas:
    def __init__(self, fonts, theme):
        self.fonts, self.theme = fonts, theme
        self.glyphs, self.body = {}, []

    def add(self, text):
        self.body.append(text)

    def text(self, x, y, text, size=15, weight=400, color="ink", mono=False, anchor="start"):
        font, scale = self.fonts[mono, weight], size / 1000
        glyphs, names = font.getGlyphSet(), font.getBestCmap()
        advances = [glyphs[names[ord(c)]].width * 1000 / font["head"].unitsPerEm for c in text]
        width = sum(advances) * scale
        x -= {"start": 0, "middle": width / 2, "end": width}[anchor]
        used, at = [], 0
        for char, advance in zip(text, advances, strict=True):
            if char != " ":
                key = f"{'m' if mono else 's'}{weight}-{ord(char):x}"
                if key not in self.glyphs:
                    pen, unit = SVGPathPen(glyphs, ntos=lambda v: f"{v:.0f}"), 1000 / font["head"].unitsPerEm
                    glyphs[names[ord(char)]].draw(TransformPen(pen, (unit, 0, 0, -unit, 0, 0)))
                    self.glyphs[key] = pen.getCommands()
                used.append(f'<use href="#{key}" x="{at:.0f}"/>')
            at += advance
        fill = self.theme.get(color, color)
        self.add(f'<g fill="{fill}" transform="translate({x:.1f} {y:.1f}) scale({scale:g})">{"".join(used)}</g>')
        return width

    def line(self, path, color="quiet", width=2, more=""):
        self.add(f'<path d="{path}" fill="none" stroke="{self.theme.get(color, color)}" '
                 f'stroke-width="{width}" stroke-linecap="round" stroke-linejoin="round"{more}/>')

    def dot(self, x, y, color="ink", r=6):
        self.add(f'<circle cx="{x}" cy="{y}" r="{r}" fill="{self.theme.get(color, color)}"/>')

    def svg(self, width, height, label):
        defs = "".join(f'<path id="{k}" d="{d}"/>' for k, d in self.glyphs.items())
        return (f'<svg xmlns="http://www.w3.org/2000/svg" width="{width}" height="{height}" '
                f'viewBox="0 0 {width} {height}" role="img" aria-label="{label}">'
                f'<defs>{defs}</defs>{"".join(self.body)}</svg>\n')


def session(c):
    width, step, top = 860, 27, 78
    height = top + step * len(SESSION) + 6
    t = c.theme
    c.add(f'<rect x=".5" y=".5" width="{width - 1}" height="{height - 1}" rx="12" fill="{t["card"]}" '
          f'stroke="{t["line"]}"/><path d="M0 44.5H{width}" stroke="{t["line"]}"/>')
    c.text(24, 28, "python3", 14, 400, "muted", mono=True)
    for i, row in enumerate(SESSION):
        if row is None:
            continue
        y = top + i * step
        x = 24
        if row[0]:
            c.text(x, y, row[0].strip(), 15, 400, RED, mono=True)
            x += 36
        c.text(x, y, row[1], 15, 400, "ink" if row[0] else "muted", mono=True)
        if len(row) > 2:
            c.text(width - 24, y, row[2], 14, 400, "muted", anchor="end")
    return c.svg(width, height, "A Python session that forks a virtual machine and undoes a command")


def branches(c):
    base, up, down = 190, 70, 290
    c.line(f"M50 {base}H820", "ink", 2.5)
    c.line(f"M330 {base}C365 {base} 365 {up} 400 {up}H590", RED, 2.5)
    c.line(f"M330 {base}C365 {base} 365 {up + 60} 400 {up + 60}H520", "quiet", 2.5)
    # A trial leaves the line and returns to the point where it began.
    c.line(f"M560 {base}C545 {base + 62} 655 {base + 62} 640 {base}", "quiet", 2.5, ' stroke-dasharray="1 7"')
    c.line(f"M190 {base}V{down - 14}", "quiet", 2.5)
    for x, name in ((50, "boot"), (190, "install"), (330, "fork"), (600, "trial"), (820, "continue")):
        if name != "trial":
            c.dot(x, base)
    c.text(50, base + 30, "New VM", 15, 600)
    c.text(50, base + 50, "own Linux kernel", 13, 400, "muted")
    c.text(204, base + 30, "Prepared", 15, 600)
    c.text(204, base + 50, "files, packages", 13, 400, "muted")
    c.text(330, base + 30, "Fork", 15, 600)
    c.text(330, base + 50, "files, memory, processes", 13, 400, "muted")
    c.dot(590, up, RED)
    c.text(608, up - 1, "Tests pass", 15, 600)
    c.text(608, up + 18, "keep this copy, or export its patch", 13, 400, "muted")
    c.line(f"M514 {up + 54}l12 12m0 -12l-12 12", "muted", 2.5)
    c.text(544, up + 65, "Tests fail, discard it", 13, 400, "muted")
    c.text(600, base + 72, "Trial", 15, 600, anchor="middle")
    c.text(600, base + 92, "one command, always undone", 13, 400, "muted", anchor="middle")
    c.text(820, base + 30, "Your VM goes on", 15, 600, anchor="end")
    c.text(820, base + 50, "unchanged by all of this", 13, 400, "muted", anchor="end")
    c.add(f'<rect x="181" y="{down - 14}" width="18" height="18" rx="3" fill="{c.theme["ink"]}"/>')
    c.text(212, down, "Snapshot on disk", 15, 600)
    c.text(212, down + 20, "open it as often as you like, also after a restart", 13, 400, "muted")
    return c.svg(860, 330, "A virtual machine that is prepared, saved, forked twice and used for a trial")


def benchmarks(c):
    data = {name: json.loads((ROOT / f"bench/results/{name}-alpine.json").read_text()) for name, _ in RUNTIMES}
    left, panel, gap, top, step, bar = 150, 196, 44, 78, 34, 16
    for row, (name, label) in enumerate(RUNTIMES):
        c.text(0, top + row * step + 13, label, 15, 600 if name == "bloodbox" else 400)
    for i, (key, divisor, title, unit, form) in enumerate(PANELS):
        x = left + i * (panel + gap)
        c.text(x, 20, title, 16, 600)
        c.text(x, 41, unit, 13, 400, "muted")
        values = [statistics.median(data[name][key]) / divisor for name, _ in RUNTIMES]
        longest = panel - 36
        for row, value in enumerate(values):
            y, w = top + row * step, max(5, longest * value / max(values))
            color = RED if row == 0 else c.theme["quiet"]
            c.add(f'<path fill="{color}" d="M{x} {y}h{w - 4:.1f}a4 4 0 0 1 4 4v{bar - 8}a4 4 0 0 1-4 4h{4 - w:.1f}z"/>')
            c.text(x + w + 8, y + 13, form.format(value), 14, 600 if row == 0 else 400,
                   "ink" if row == 0 else "muted")
        c.line(f"M{x} {top - 8}V{top + 5 * step - 10}", "line", 1)
    return c.svg(860, top + 5 * step, "Median launch time, idle memory and coding loop time of five virtual machine monitors")


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--fonts", type=Path, required=True)
    folder = parser.parse_args().fonts
    fonts = {(mono, weight): instantiateVariableFont(TTFont(folder / file), {"wght": weight})
             for mono, file in ((False, "Geist.ttf"), (True, "GeistMono.ttf")) for weight in (400, 600)}
    for theme, colors in THEMES.items():
        for draw in (session, branches, benchmarks):
            image = draw(Canvas(fonts, colors))
            (ROOT / f"assets/{draw.__name__}-{theme}.svg").write_text(re.sub(r"\s+\n", "\n", image))


if __name__ == "__main__":
    main()
