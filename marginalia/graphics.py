# SPDX-License-Identifier: AGPL-3.0-only
"""Kitty graphics protocol, with a fixed image ID in the alternate screen."""

import base64
import fcntl
import os
import struct
import subprocess
import termios
import time
from functools import lru_cache

import pymupdf as pdf

from .review import draw_box


def cell_size():
    rows, cols, w, h = struct.unpack(
        "HHHH", fcntl.ioctl(1, termios.TIOCGWINSZ, bytes(8))
    )
    return (w / cols, h / rows) if w and h and cols and rows else (9, 18)


def supported():
    return not os.getenv("TMUX") and any(
        name in (os.getenv("TERM", "") + os.getenv("TERM_PROGRAM", "")).lower()
        for name in ("kitty", "ghostty")
    )


def passthrough(command):
    if not os.getenv("TMUX"):
        return command
    return "\033Ptmux;" + command.replace("\033", "\033\033") + "\033\\"


def pane_origin():
    if not os.getenv("TMUX"):
        return 0, 0
    return _pane_origin(os.getenv("TMUX_PANE"), int(time.monotonic() * 2))


@lru_cache(maxsize=1)
def _pane_origin(pane, tick):
    try:
        output = subprocess.check_output(
            [
                "tmux",
                "display-message",
                "-p",
                "-t",
                os.environ["TMUX_PANE"],
                "#{pane_left} #{pane_top} #{status-position} #{status}",
            ],
            text=True,
            stderr=subprocess.DEVNULL,
            timeout=1,
        )
        left, top, position, status = output.split()
        extra = {"off": "0", "on": "1"}.get(status, status)
        return int(left), int(top) + (int(extra) if position == "top" else 0)
    except (KeyError, ValueError, OSError, subprocess.SubprocessError):
        return 0, 0


IMAGE_ID = 73451 + 1024 * os.getpid() if os.getenv("TMUX") else 73451


def kitty(png, cols, rows, x=0, y=0, *, slot=0, crop=""):
    data = base64.b64encode(png).decode()
    left, top = pane_origin()
    packets = []
    params = f"a=T,f=100,i={IMAGE_ID + slot},z={2 if slot in (2, 3) else 1},q=2,C=1,c={cols},r={rows},{crop}"
    for i in range(0, len(data), 4096):
        chunk = (
            f"\033_G{params}m={int(i + 4096 < len(data))};{data[i : i + 4096]}\033\\"
        )
        # tmux may move the cursor between packets. Position on placement.
        if i + 4096 >= len(data):
            chunk = f"\0337\033[{top + 2 + y};{left + x + 1}H" + chunk + "\0338"
        packets.append(passthrough(chunk))
        params = ""
    return "".join(packets)


def place(slot, cols, rows, crop, x=0, y=0):
    left, top = pane_origin()
    return passthrough(
        f"\0337\033[{top + 2 + y};{left + x + 1}H\033_Ga=p,i={IMAGE_ID + slot},q=2,z=1,C=1,c={cols},r={rows},{crop.rstrip(',')};\033\\\0338"
    )


def hide(slot):
    # Lowercase i removes placements but retains the pixels for reuse.
    return passthrough(f"\033_Ga=d,d=i,i={IMAGE_ID + slot},q=2\033\\")


def delete(slot):
    return passthrough(f"\033_Ga=d,d=I,i={IMAGE_ID + slot},q=2\033\\")


class Viewport:
    def __init__(self, page, cols, rows, zoom, scroll, pan, cell):
        cw, ch = cell
        self.x = self.y = 0
        self.page = page
        self.scale = cols * zoom / page.rect.width
        self.sy = self.scale * cw / ch
        self.width = min(cols, max(1, round(cols * zoom)))
        self.total = int(page.rect.height * self.sy + 0.999)
        self.height = min(rows, self.total)
        self.scroll = min(max(scroll, 0), self.total - self.height)
        self.pan = min(max(pan, 0), max(0, int(cols * (zoom - 1))))
        self.factor = min(4, self.scale * max(cw, 14))

    def cell_metrics(self):
        # The final partial row is stretched by the terminal to a whole cell.
        rect = self.page.rect
        dx = (
            min(self.width / self.scale, rect.width - self.pan / self.scale)
            / self.width
        )
        dy = (
            min(self.height / self.sy, rect.height - self.scroll / self.sy)
            / self.height
        )
        return dx, dy

    def point(self, x, y):
        dx, dy = self.cell_metrics()
        return list(
            pdf.Point(
                self.pan / self.scale + (x + 0.5) * dx,
                self.scroll / self.sy + (y + 0.5) * dy,
            )
            * self.page.derotation_matrix
        )

    def nearest_word(self, words, x, y, dragging=False):
        px, py = self.point(x, y)
        dx, dy = self.cell_metrics()
        if self.page.rotation in (90, 270):
            dx, dy = dy, dx
        best = None
        rank = None
        for i, w in enumerate(words):
            left, top, right, bottom = w[:4]
            height = max(1, bottom - top)
            gap_y = max(top - py, py - bottom, 0)
            if gap_y > dy * 0.5 + min(4, height * 0.22):
                continue
            gap_x = max(left - px, px - right, 0)
            tolerance = min(14, height) if dragging else min(6, height * 0.4)
            if gap_x > dx * 0.5 + tolerance:
                continue
            # Prefer a direct hit, then a nearby word on the same line.
            score = (
                bool(gap_x or gap_y),
                (gap_x / dx) ** 2 + 4 * (gap_y / dy) ** 2,
                abs(py - (top + bottom) / 2) / height,
                abs(px - (left + right) / 2),
            )
            if rank is None or score < rank:
                best, rank = i, score
        return best

    def screen(self, point):
        pt = pdf.Point(point) * self.page.rotation_matrix
        return int(pt.x * self.scale), int(pt.y * self.sy)

    def crop(self):
        unit = self.factor / self.scale
        vertical = self.factor / self.sy
        x, y = round(self.pan * unit), round(self.scroll * vertical)
        w = min(int(self.page.rect.width * self.factor) - x, round(self.width * unit))
        h = min(
            int(self.page.rect.height * self.factor) - y, round(self.height * vertical)
        )
        return f"p=1,x={x},y={y},w={max(1, w)},h={max(1, h)},"

    def render(self, notes, selected, *, overlay=False, full=False):
        # Draw only in a temporary single-page document. Never mutate the source.
        with pdf.open() as work:
            if overlay:
                bounds = self.page.rect * self.page.derotation_matrix
                page = work.new_page(width=bounds.width, height=bounds.height)
                page.set_rotation(self.page.rotation)
            elif not notes and not selected:
                page = self.page
            else:
                work.insert_pdf(
                    self.page.parent,
                    from_page=self.page.number,
                    to_page=self.page.number,
                )
                page = work[0]
            for n in notes:
                for rect in n["rects"]:
                    if n.get("kind") == "strikeout":
                        x0, y0, x1, y1 = rect
                        y = (y0 + y1) / 2
                        page.draw_line(
                            (x0, y),
                            (x1, y),
                            color=(0.94, 0.13, 0.17),
                            width=max(1, (y1 - y0) * 0.09),
                        )
                        continue
                    page.draw_rect(
                        rect, color=None, fill=(1, 0.78, 0.12), fill_opacity=0.38
                    )
                if n.get("kind") == "box":
                    draw_box(page, n)
                elif n.get("point"):
                    page.draw_circle(
                        n["point"], 5, color=(1, 1, 1), fill=(0.9, 0.32, 0.15)
                    )
            for rect in selected:
                page.draw_rect(
                    rect, color=None, fill=(0.12, 0.72, 1), fill_opacity=0.38
                )
            clip = pdf.Rect(
                self.pan / self.scale,
                self.scroll / self.sy,
                (self.pan + self.width) / self.scale,
                (self.scroll + self.height) / self.sy,
            )
            scale = min(self.factor, self.scale * 5) if overlay else self.factor
            return page.get_pixmap(
                matrix=pdf.Matrix(scale, scale),
                clip=None if full else clip,
                alpha=overlay,
            ).tobytes("png")
