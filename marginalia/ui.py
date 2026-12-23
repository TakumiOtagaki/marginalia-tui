# SPDX-License-Identifier: AGPL-3.0-only
import asyncio
import os
import re
import time
from collections import OrderedDict, deque
from copy import deepcopy

from prompt_toolkit import Application
from prompt_toolkit.filters import Condition
from prompt_toolkit.key_binding import KeyBindings
from prompt_toolkit.layout import ConditionalContainer, HSplit, Layout, Window
from prompt_toolkit.layout.controls import FormattedTextControl, UIContent, UIControl
from prompt_toolkit.mouse_events import MouseEventType as Mouse
from prompt_toolkit.widgets import TextArea
from wcwidth import wcwidth

from .graphics import Viewport, cell_size, delete, hide, kitty, place
from .review import box_rect, selection

BG = "bg:#101922 #dbe5ea"
BAR = "bg:#193040 #a5bdcc"
ACCENT = "bg:#193040 #64e3c2 bold"
DIM = "bg:#101922 #819aa9"
FOCUS = "bg:#64e3c2 #10242a bold"
GOLD = "bg:#fac76d #18232b"
SIDE = "bg:#15242f #cedee6"


def clean(s):
    return re.sub(r"[\x00-\x1f\x7f-\x9f]", " ", s)


def fit(s, w):
    out = ""
    for ch in clean(s):
        size = max(0, wcwidth(ch))
        if size > w:
            break
        out += ch
        w -= size
    return out + " " * w


def flow(words, width):
    rows = []
    x = 0
    prev = None
    for i, word in enumerate(words):
        token = clean(word[4])
        size = sum(max(0, wcwidth(c)) for c in token)
        if prev != word[5:7] or x + size > width:
            rows.append([])
            x = 0
        rows[-1].append(
            (
                i,
                x,
                min(width, size),
                fit(token, width).rstrip() if size > width else token,
            )
        )
        x += size + 1
        prev = word[5:7]
    return rows


class Reader(UIControl):
    def __init__(self, review, graphics):
        self.r = review
        self.graphics = graphics
        self.p = self.top = review.data["page"]
        self.layout_mode = review.data.get("layout", "continuous")
        self.visible_slots = set()
        self.views = {}
        self.scroll = self.pan = 0
        self.spread_fit = 1.0
        self.span = self.point = self.active = self.mode = self.confirm = None
        self.show_side = True
        self.drag = self.follow = self.help = False
        self.editor_anchor = None
        self.status = "1 単ページ   2 見開き   3 連続表示   ? 操作ガイド"
        self.query = ""
        self.last_frame = self.frame = None
        self.serial = 0
        self.undo = deque(maxlen=200)
        self.redo = deque(maxlen=200)
        self.last_motion = -1.0
        self.motion_key = None
        self.ticks = 0
        self.skimming = False
        self.settle = None
        self.next_preview = 0.0
        self.page_heights = {}
        self.base_slot = 0
        self.overlay_slot = None
        self.cache = OrderedDict()
        self.resident = OrderedDict()
        self.streaming = os.getenv("MARGINALIA_STREAM") == "1"
        self.dirty = False
        self.editor = TextArea(multiline=True, height=3, style="bg:#223949 #ffffff")
        self.kb = KeyBindings()
        self.bind()
        panel = ConditionalContainer(
            HSplit(
                [
                    Window(
                        FormattedTextControl(
                            lambda: (
                                "  "
                                + str(self.mode)
                                + "    Enter 確定   Ctrl-J 改行   Esc 取消"
                            )
                        ),
                        height=1,
                        style=ACCENT,
                    ),
                    self.editor,
                ]
            ),
            filter=Condition(lambda: bool(self.mode)),
        )
        self.layout = Layout(HSplit([Window(self, style=BG), panel]))

    def run(self):
        self.app = Application(
            layout=self.layout,
            key_bindings=self.kb,
            full_screen=True,
            mouse_support=True,
            after_render=self.paint,
            refresh_interval=1,
            min_redraw_interval=1 / 60,
        )
        self.app.ttimeoutlen = 0.05
        self.app.timeoutlen = 0.25
        self.app.run()

    def is_focusable(self):
        return True

    @property
    def words(self):
        return self.r.page_words(self.p)

    def current(self, page=None):
        if page is None:
            page = self.p
        return [
            n
            for n in self.r.notes
            if not (n["stale"] or n["done"]) and n["page"] == page
        ]

    def create_content(self, width, height):
        self.frame = None
        self.targets = {}
        if width < 48 or height < 7:
            return UIContent(
                get_line=lambda i: [
                    (GOLD, fit("Resize terminal · 48 × 11 minimum", width))
                ],
                line_count=1,
                show_cursor=False,
            )
        try:
            if self.r.changed():
                self.status = "PDF changed  ·  r 再読込"
        except OSError:
            self.status = "Waiting for PDF…"
        side = min(38, width // 3) if self.show_side and width >= 78 else 0
        self.paper_cols = width - side
        self.h = height - 3
        if self.graphics and self.layout_mode == "spread":
            self.spread_fit = self.fit_pair()
        if self.graphics and side and self.zoom < 1:
            spare = round(self.paper_cols * (1 - self.zoom))
            side += min(spare // 2, max(0, min(66, width * 2 // 5) - side))
        self.w = width - side
        layout_name = (
            {"single": "1", "spread": "2", "continuous": "↕"}[self.layout_mode]
            if self.graphics
            else ""
        )
        label = f" {layout_name} {self.p + 1}/{len(self.r.doc)}  {'PDF ' + str(int(self.zoom * 100)) + '%' if self.graphics else 'TEXT'}  {len(self.r.notes)} notes  "
        lines = [
            [
                (ACCENT, " ◆ Marginalia "),
                (BAR, fit(self.r.path.name, width - 14 - len(label))),
                (BAR, label),
            ]
        ]
        body = [[] for _ in range(self.h)]
        if self.help:
            for i, s in enumerate(
                [
                    "  1 単ページ   2 見開き   3 連続表示",
                    "  Drag 選択   h マーカー   S 取り消し線   c コメント   t テキスト枠",
                    "  u 取り消し   U やり直し",
                    "  j/k スクロール   ←/→ 前後ページ   g ページ指定",
                    "  / 検索   n 次の一致   v 表示切替   +/- 拡大縮小",
                    "  [ ] 注釈移動   i 編集   d 削除   x 解決 / 再開",
                    "  b 一覧切替   Esc 選択解除   r PDF再読込",
                    "  e 注釈PDF出力   s 保存   q 終了   ? 閉じる",
                    "  0 自動調整  R 互換表示  H/L 左右  J/K 半画面",
                    "  TEXT: 単語クリック → c   a 行番号で選択",
                    "  CHECK: 再選択して m で引用を付け直す",
                    "  Enter 確定  Ctrl-J 改行  Esc 取消",
                ][: self.h]
            ):
                body[i] = [(ACCENT if i == 0 else BG, fit(s, width))]
            side = 0
        elif self.graphics:
            self.arrange()
            if self.skimming:
                for i, v in self.views.items():
                    if not any(
                        key[:3] == (self.r.digest, i, v.factor) for key in self.resident
                    ):
                        v.factor = min(
                            v.factor, 280 / max(v.page.rect.width, v.page.rect.height)
                        )
            self.frame = (
                self.serial,
                self.p,
                self.layout_mode,
                self.zoom,
                self.streaming,
                tuple(
                    (i, v.x, v.y, v.width, v.height, v.scroll, v.pan, v.factor, v.sy)
                    for i, v in self.views.items()
                ),
                self.span,
            )
        else:
            self.rows = flow(self.words, self.w - 7)
            self.limit = max(0, len(self.rows) - self.h)
            if self.follow and self.span:
                self.scroll = (
                    next(
                        (
                            i
                            for i, row in enumerate(self.rows)
                            if row[0][0] <= min(self.span) <= row[-1][0]
                        ),
                        0,
                    )
                    - self.h // 3
                )
            self.scroll = max(0, min(self.limit, self.scroll))
            struck = {
                i
                for n in self.current()
                if n["kind"] == "strikeout" and n["rects"]
                for i in range(n["start"], n["end"] + 1)
            }
            marked = {
                i
                for note in self.current()
                if note["rects"]
                for i in range(note["start"], note["end"] + 1)
            }
            for y, row in enumerate(self.rows[self.scroll : self.scroll + self.h]):
                body[y] = [(DIM, f"{self.scroll + y + 1:4}  ")]
                for i, _, _, token in row:
                    style = (
                        FOCUS
                        if self.span and min(self.span) <= i <= max(self.span)
                        else "bg:#442531 #ff9898 strike"
                        if i in struck
                        else GOLD
                        if i in marked
                        else BG
                    )
                    body[y].extend([(style, token), (BG, " ")])
            if not self.rows:
                body[0] = [(DIM, "  No text layer · v for PDF in Kitty/Ghostty")]
        self.follow = False
        right = self.sidebar(side) if side else []
        for i, line in enumerate(body):
            if side:
                used = sum(max(0, wcwidth(c)) for _, s in line for c in s)
                color, s = right[i] if i < len(right) else (SIDE, "")
                line.extend([(BG, " " * max(0, self.w - used)), (color, fit(s, side))])
            lines.append(line)
        lines.append(
            [
                (
                    GOLD if self.confirm or self.dirty else ACCENT,
                    fit(
                        f"  ▶▶  {self.p + 1} / {len(self.r.doc)}   高速スクロール"
                        if self.skimming
                        else "  " + self.status,
                        width,
                    ),
                )
            ]
        )
        lines.append(
            [
                (
                    BAR,
                    fit(
                        "  c Note  h Mark  S Strike  u Undo  U Redo  t Box  / Find  e Export  ? Help  q Quit",
                        width,
                    ),
                )
            ]
        )
        return UIContent(
            get_line=lines.__getitem__, line_count=len(lines), show_cursor=False
        )

    def sidebar(self, side):
        entries = self.r.notes
        start = entries.index(self.active) if self.active in entries else 0
        right = [(ACCENT, "  REVIEW   [ ] 移動")]
        if not entries:
            right.extend([(SIDE, "  No notes yet"), (SIDE, "  本文を選択 → c")])
        for note in entries[start:]:
            if len(right) >= self.h:
                break
            current = note == self.active
            style = FOCUS if current else SIDE
            state = (
                "CHECK" if note["stale"] else "DONE" if note["done"] else note["kind"]
            )
            parts = [f"  R{note['id']:03}   p.{note['page'] + 1}   {state}"]
            detail = clean(note["body"] or note["quote"])
            while detail and len(parts) < (self.h if current else 3):
                line = fit(detail, side - 4).rstrip()
                parts.append("  " + line)
                detail = detail[max(1, len(line)) :].lstrip()
            for s in parts:
                self.targets[len(right)] = note
                right.append((style, s))
            right.append((SIDE, ""))
        return right

    levels = (0.5, 0.625, 0.75, 0.875, 1, 1.125, 1.25, 1.5, 1.75, 2, 2.5, 3, 4)

    def fit_pair(self):
        cols = (self.paper_cols - 2) // 2
        cw, ch = cell_size()
        start = self.p // 2 * 2
        rects = [
            self.r.doc[i].rect for i in range(start, min(start + 2, len(self.r.doc)))
        ]
        tallest = max(rect.height / rect.width for rect in rects)
        return min(1.0, self.h * ch / (cols * cw * tallest))

    @property
    def zoom(self):
        if self.layout_mode == "spread":
            return self.r.data.get("spread_zoom", self.spread_fit)
        return self.r.data.get("page_zoom", 1.0)

    def arrange(self):
        spread = self.layout_mode == "spread"
        continuous = self.layout_mode == "continuous"
        cols = (self.paper_cols - 2) // 2 if spread else self.paper_cols
        cell = cell_size()

        def make(i, scroll):
            v = Viewport(self.r.doc[i], cols, self.h, self.zoom, scroll, self.pan, cell)
            if not self.streaming:
                rect = v.page.rect
                # Two narrower columns share the normal three-page pixel budget.
                if spread:
                    pixels = max(640, cols * max(14, cell[0]))
                    budget = 2800000
                else:
                    pixels = max(1200, cols * 14)
                    budget = 5600000
                v.factor = min(
                    4, pixels / rect.width, (budget / rect.get_area()) ** 0.5
                )
            return v

        if self.follow:
            self.top = self.p
            point = self.point or (self.words[self.span[0]][:2] if self.span else None)
            if point:
                x, y = make(self.p, 0).screen(point)
                self.scroll, self.pan = max(0, y - self.h // 3), max(0, x - cols // 3)
        if self.editor_anchor is not None:
            # The editor occupies the bottom rows. Shift only if it would
            # cover the selection, and restore the reading position on close.
            self.top, self.scroll, self.pan = self.editor_anchor
            target = self.point
            if self.span:
                target = self.words[min(self.span)][:2]
            if target is not None or self.p != self.top:
                y = make(self.p, 0).screen(target)[1] if target is not None else 0
                for i in range(self.top, self.p):
                    y += make(i, 0).total + 1
                self.scroll = max(self.scroll, y - self.h + 1)
                while self.top < self.p:
                    stride = make(self.top, 0).total + 1
                    if self.scroll < stride:
                        break
                    self.top += 1
                    self.scroll -= stride
        start = self.top if continuous else self.p // 2 * 2 if spread else self.p
        self.views = {}
        bottom = 0
        for i in range(start, len(self.r.doc)):
            v = make(i, self.scroll if i == start or spread else 0)
            if continuous:
                v.y = bottom
                if i == start:
                    self.limit = (
                        v.total if i + 1 < len(self.r.doc) else v.total - v.height
                    )
                    self.scroll = v.scroll = min(self.scroll, self.limit)
                v.height = min(self.h - bottom, v.total - v.scroll)
                bottom += v.height + 1
            count = min(2, len(self.r.doc) - start) if spread else 1
            gap = 2
            v.x = (self.w - count * v.width - (count - 1) * gap) // 2
            if spread:
                v.x += (i - start) * (v.width + gap)
            if v.height:
                self.views[i] = v
            if continuous and bottom < self.h:
                continue
            if spread and i == start:
                continue
            break
        if (
            continuous
            and bottom <= self.h
            and self.scroll
            and start + 1 < len(self.r.doc)
        ):
            # Keep the tail of the document against the viewport bottom.
            adjust = min(self.scroll, self.h - bottom + 1)
            self.scroll -= adjust
            for sub in self.views.values():
                sub.y += adjust
            first = make(start, self.scroll)
            first.scroll = self.scroll
            first.height = first.total - self.scroll
            first.x = (self.w - first.width) // 2
            self.views[start] = first
        if self.p not in self.views:
            self.clear()
            self.p = self.r.data["page"] = next(iter(self.views))
        self.view = self.views[self.p]
        self.pan = self.view.pan
        if not continuous:
            self.limit = max(v.total - v.height for v in self.views.values())
            self.scroll = min(self.scroll, self.limit)

    def page_command(self, frame):
        # Reserve every visible page before evicting old terminal images.
        commands = []
        active = set()
        used = set(self.resident.values()) | self.visible_slots | {2, 3}
        for i, v in self.views.items():
            notes = self.current(i)
            full = (
                not self.streaming and v.page.rect.get_area() * v.factor**2 <= 6_000_000
            )
            key = (
                self.r.digest,
                i,
                v.factor,
                repr(notes),
                None if full else (v.width, v.height, v.scroll, v.pan, v.sy),
            )
            crop = v.crop() if full else ""
            if full and key in self.resident:
                slot = self.resident[key]
                self.resident.move_to_end(key)
                commands.append(place(slot, v.width, v.height, crop, v.x, v.y))
            else:
                png = self.cache.pop(key, None)
                if png is None:
                    png = v.render(notes, [], full=full)
                self.cache[key] = png
                while (
                    len(self.cache) > 12
                    or sum(map(len, self.cache.values())) > 32 * 1024**2
                ):
                    self.cache.popitem(last=False)
                slot = next(n for n in range(1024) if n not in used)
                used.add(slot)
                if full:
                    self.resident[key] = slot
                commands.append(
                    kitty(png, v.width, v.height, v.x, v.y, slot=slot, crop=crop)
                )
            active.add(slot)
            if i == self.p:
                base = slot
        retired = self.visible_slots - active
        discarded = set()
        capacity = 6 if self.layout_mode == "spread" else 3
        while len(self.resident) > max(capacity, len(active)):
            _, slot = self.resident.popitem(last=False)
            discarded.add(slot)
        cleanup = "".join(
            hide(s) if s in self.resident.values() else delete(s)
            for s in retired | discarded
        )
        self.visible_slots = active
        return "".join(commands), base, cleanup

    def paint(self, app):
        frame = None if app.is_done else self.frame
        if frame and self.skimming:
            now = time.monotonic()
            if now < self.next_preview:
                return
            self.next_preview = now + 0.045
        if frame == self.last_frame:
            return
        command = ""
        retire = delete(self.overlay_slot) if self.overlay_slot is not None else ""
        next_overlay = None
        next_base = self.base_slot
        if frame:
            try:
                # Retain the visible image until its replacement is fully sent.
                if not self.last_frame or frame[:-1] != self.last_frame[:-1]:
                    command, next_base, cleanup = self.page_command(frame)
                    retire += cleanup
                if self.span:
                    selected = selection(self.words, *self.span)["rects"]
                    next_overlay = 3 if self.overlay_slot == 2 else 2
                    layer = self.view.render([], selected, overlay=True)
                    command += kitty(
                        layer,
                        self.view.width,
                        self.view.height,
                        self.view.x,
                        self.view.y,
                        slot=next_overlay,
                    )
                self.base_slot = next_base
            except (
                OSError,
                ValueError,
                RuntimeError,
                IndexError,
                OverflowError,
            ) as exc:
                self.graphics = False
                self.status = str(exc)
                app.invalidate()
                frame = None
        if not frame:
            command = "".join(
                delete(slot)
                for slot in set(self.resident.values()) | self.visible_slots
            )
            self.resident.clear()
            self.visible_slots.clear()
            next_overlay = None
        command += retire
        self.overlay_slot = next_overlay
        # tmux 3.2a discards queued output above eight bytes per screen cell.
        # Flush complete DCS packets separately so the outer client can drain.
        if command.startswith("\033Ptmux;"):
            for packet in command.split("\033Ptmux;")[1:]:
                if len(packet) > 1024:
                    time.sleep(0.003)
                app.output.write_raw("\033Ptmux;" + packet)
                app.output.flush()
        else:
            app.output.write_raw(command)
            app.output.flush()
        self.last_frame = frame

    def hit(self, x, y):
        if self.graphics:
            return self.view.nearest_word(
                self.words, x, y, dragging=self.drag and self.span is not None
            )
        elif 0 <= self.scroll + y < len(self.rows):
            row = self.rows[self.scroll + y]
            return min(
                row, key=lambda item: max(item[1] + 6 - x, x - item[1] - 5 - item[2])
            )[0]

    def focus_annotation(self, word):
        # Prefer visible boxes and pins over text behind them, and comments
        # over plain marks. Do not jump: the clicked page is already visible.
        matches = []
        for n in reversed(self.current()):
            if self.point and n.get("point"):
                px, py = self.point
                if n["kind"] == "box":
                    rect = box_rect(self.view.page, n)
                    if rect.x0 <= px <= rect.x1 and rect.y0 <= py <= rect.y1:
                        matches.append((0, n))
                else:
                    dx, dy = self.view.cell_metrics()
                    x, y = n["point"]
                    if (
                        max(0, abs(px - x) - dx / 2) ** 2
                        + max(0, abs(py - y) - dy / 2) ** 2
                        <= 25
                    ):
                        matches.append((0, n))
            elif word is not None and n["rects"] and n["start"] <= word <= n["end"]:
                matches.append((1 if n["body"] else 2, n))
        if not matches:
            return
        self.active = min(matches, key=lambda item: item[0])[1]
        self.show_side = True
        self.status = f"R{self.active['id']:03}  ·  i 編集   " + (
            self.active["body"] or self.active["quote"]
        )

    def mouse_handler(self, event):
        if self.mode or self.help or not hasattr(self, "w"):
            return
        x, y = event.position.x, event.position.y - 1
        action = event.event_type
        if action in (Mouse.SCROLL_DOWN, Mouse.SCROLL_UP):
            direction = 1 if action == Mouse.SCROLL_DOWN else -1
            self.move(direction * self.motion(action))
            self.app.invalidate()
            return
        if self.skimming:
            self.finish_motion()
            # Never select on a page that hasn't reached the screen yet.
            if action != Mouse.MOUSE_DOWN or self.frame != self.last_frame:
                return
        if x >= self.w:
            if action == Mouse.MOUSE_DOWN and y in self.targets:
                self.jump(self.targets[y])
        elif 0 <= y < self.h:
            if self.graphics:
                item = next(
                    (
                        (i, v)
                        for i, v in self.views.items()
                        if v.x <= x < v.x + v.width and v.y <= y < v.y + v.height
                    ),
                    None,
                )
                if item is None or (action != Mouse.MOUSE_DOWN and item[0] != self.p):
                    if action == Mouse.MOUSE_UP:
                        self.drag = False
                    return
                self.p, self.view = item
                self.r.data["page"] = self.p
                x -= self.view.x
                y -= self.view.y
            if action == Mouse.MOUSE_DOWN:
                self.clear()
                self.press_cell = (self.p, x, y)
                i = self.hit(x, y)
                self.drag = i is not None or self.graphics
                if self.graphics:
                    self.point = self.view.point(x, y) if y < self.view.height else None
                if i is not None:
                    self.span = (i, i)
                self.status = "c コメント   h マーカー   S 取り消し線   t テキスト枠"
            elif self.drag:
                i = self.hit(x, y)
                if i is not None:
                    if self.span is None:
                        self.span = (i, i)
                        self.point = self.view.point(x, y)
                    else:
                        self.span = (self.span[0], i)
                if action == Mouse.MOUSE_UP:
                    if self.press_cell == (self.p, x, y):
                        self.focus_annotation(i)
                    self.drag = False
        if action == Mouse.MOUSE_UP:
            self.drag = False
        self.app.invalidate()

    def clear(self):
        self.span = self.point = self.active = self.confirm = None
        self.drag = False

    def page(self, p):
        self.clear()
        self.top = self.p = self.r.data["page"] = max(0, min(p, len(self.r.doc) - 1))
        self.scroll = self.pan = 0
        self.status = f"Page {self.p + 1}  ·  ? Help"

    def turn(self, delta):
        spread = self.graphics and self.layout_mode == "spread"
        target = (self.p // 2 + delta) * 2 if spread else self.p + delta
        if 0 <= target < len(self.r.doc):
            self.page(target)
            return True
        return False

    def finish_motion(self):
        if self.settle:
            self.settle.cancel()
            self.settle = None
        self.skimming = False
        self.ticks = 0
        self.next_preview = 0.0
        self.app.invalidate()

    def motion(self, key):
        """Keep slow input precise. Accelerate sustained, same-direction input."""
        if not self.graphics:
            return 1
        now = time.monotonic()
        turning = self.layout_mode == "spread" and key in (
            "right",
            "left",
            " ",
            "pagedown",
            "pageup",
        )
        if key != self.motion_key or now - self.last_motion > (
            0.18 if turning else 0.095
        ):
            # Reversing is still motion. Let the first reverse frame through
            # immediately, without triggering a full-resolution upload.
            self.next_preview = 0.0
            self.ticks = 0
        self.motion_key = key
        self.last_motion = now
        self.ticks += 1
        if self.ticks < (2 if turning else 4) and not self.skimming:
            return 1
        self.skimming = True
        if self.settle:
            self.settle.cancel()
        self.settle = asyncio.get_running_loop().call_later(
            0.19 if turning else 0.13, self.finish_motion
        )
        return min(max(2, self.h // 4), 2 ** min(4, self.ticks // 4))

    def move(self, amount):
        if self.graphics and self.layout_mode == "continuous" and self.views:
            if (
                amount > 0
                and self.top in self.views
                and self.scroll == self.views[self.top].scroll
            ):
                tail = self.views.get(len(self.r.doc) - 1)
                if tail and tail.scroll + tail.height >= tail.total:
                    return
            cell = cell_size()

            def stride(i):
                key = (self.r.digest, i, self.paper_cols, self.zoom, cell)
                if key not in self.page_heights:
                    if len(self.page_heights) >= 2048:
                        self.page_heights.clear()
                    self.page_heights[key] = (
                        Viewport(
                            self.r.doc[i],
                            self.paper_cols,
                            self.h,
                            self.zoom,
                            0,
                            0,
                            cell,
                        ).total
                        + 1
                    )
                return self.page_heights[key]

            original = self.top
            offset = self.scroll + amount
            while offset < 0 and self.top:
                self.top -= 1
                offset += stride(self.top)
            while self.top + 1 < len(self.r.doc) and offset >= stride(self.top):
                offset -= stride(self.top)
                self.top += 1
            # Clamp each input, not just the next paint. Several wheel events
            # may arrive together before prompt_toolkit redraws the viewport.
            if amount > 0:
                remaining = stride(self.top) - 1 - offset
                i = self.top
                while remaining < self.h and i + 1 < len(self.r.doc):
                    i += 1
                    remaining += stride(i)
                if remaining < self.h:
                    offset -= self.h - remaining
                    while offset < 0 and self.top > original:
                        self.top -= 1
                        offset += stride(self.top)
                    if self.top == original:
                        offset = max(offset, self.scroll)
            self.scroll = max(0, offset)
            if self.top != original and self.top != self.p:
                self.clear()
                self.p = self.r.data["page"] = self.top
            return
        if amount > 0 and self.scroll >= getattr(self, "limit", 0):
            self.turn(1)
        elif amount < 0 and self.scroll == 0:
            if self.turn(-1):
                self.scroll = 10**8
        else:
            self.scroll = max(0, min(self.scroll + amount, getattr(self, "limit", 0)))

    def jump(self, n):
        self.page(n["page"])
        self.active = n
        self.status = f"R{n['id']:03}  " + (n["body"] or n["quote"])
        if n["stale"]:
            self.status = "CHECK · " + n["quote"] + " · m で再指定"
            return
        self.point = n.get("point")
        if n["rects"]:
            self.span = n["start"], n["end"]
        self.follow = True

    def ask(self, mode, value=""):
        if (
            self.graphics
            and self.layout_mode == "continuous"
            and mode in ("comment", "box", "Edit")
        ):
            self.editor_anchor = (self.top, self.scroll, self.pan)
            self.follow = False
        self.mode = mode
        self.editor.text = value
        self.editor.buffer.cursor_position = len(value)
        self.layout.focus(self.editor)

    def close_editor(self):
        if self.editor_anchor is not None:
            self.top, self.scroll, self.pan = self.editor_anchor
            self.editor_anchor = None
        self.mode = None
        self.layout.focus(self)

    def save(self):
        self.dirty = True
        self.serial += 1
        self.r.save()
        self.dirty = False
        self.status = "✓ 保存済み  ·  " + self.r.md.name

    def remember(self, note, added=False):
        # Store just the affected annotation. IDs are never reused after undo.
        self.undo.append(
            (self.r.notes.index(note), note["id"], None if added else deepcopy(note))
        )
        self.redo.clear()

    def restore(self, redo):
        src, dst = (self.redo, self.undo) if redo else (self.undo, self.redo)
        label = "やり直し" if redo else "取り消し"
        if not src:
            self.status = label + "できる操作がありません"
            return
        index, ident, previous = src.pop()
        notes = self.r.notes
        current = (
            notes.pop(index)
            if index < len(notes) and notes[index]["id"] == ident
            else None
        )
        dst.append((index, ident, current))
        if previous is not None:
            notes.insert(index, previous)
        self.clear()
        self.active = previous
        self.save()
        self.status = f"✓ {label} R{ident:03}  ·  保存済み"

    def add(self, kind, body):
        span = self.span if kind != "box" else None
        point = None if span else self.point
        if kind == "box" and not point:
            point = list(self.words[self.span[0]][:2]) if self.span else [24, 24]
        self.dirty = True
        self.serial += 1
        note = self.r.add(self.p, kind, body, span, point)
        self.remember(note, added=True)
        self.dirty = False
        self.clear()
        self.active = note
        self.status = f"✓ R{note['id']:03} 保存済み  ·  " + self.r.md.name

    def submit(self):
        mode = self.mode
        body = self.editor.text.strip()
        if not body:
            return
        if mode == "Page":
            if not 1 <= int(body) <= len(self.r.doc):
                raise ValueError("Invalid page")
            self.page(int(body) - 1)
        elif mode == "Lines 例 3-5":
            bounds = [int(x) - 1 for x in body.split("-")]
            if not 0 <= bounds[0] <= bounds[-1] < len(self.rows):
                raise ValueError("Invalid line range")
            self.clear()
            self.span = self.rows[bounds[0]][0][0], self.rows[bounds[-1]][-1][0]
            self.follow = True
            self.status = "c コメント   h マーカー"
        elif mode == "Search":
            self.query = body.casefold()
            self.find()
        elif mode.startswith("Repair"):
            n = next((item for item in self.repair if item["id"] == int(body)), None)
            if not n:
                raise ValueError("Unknown CHECK ID")
            if n["kind"] == "strikeout" and not self.span:
                raise ValueError("取り消し線の範囲を選択してください")
            if n["kind"] == "box" or not self.span:
                if not self.point and not self.span:
                    raise ValueError("Select a position first")
                self.remember(n)
                n.update(
                    point=self.point or list(self.words[self.span[0]][:2]),
                    rects=[],
                    quote="",
                )
            else:
                self.remember(n)
                n.update(point=None, **selection(self.words, *self.span))
            n.update(page=self.p, stale=False)
            self.save()
            self.jump(n)
        elif mode == "Edit":
            if body != self.active["body"]:
                self.remember(self.active)
            self.active["body"] = body
            self.save()
        else:
            self.add(mode, body)
        self.close_editor()

    def find(self):
        if not self.query:
            return self.ask("Search")
        start = max(self.span) + 1 if self.span else 0
        for offset in range(len(self.r.doc) + 1):
            p = (self.p + offset) % len(self.r.doc)
            words = self.r.page_words(p)
            first = 0 if offset else start
            casefolded = [w[4].casefold() for w in words[first:]]
            text = " ".join(casefolded)
            pos = text.find(self.query)
            if pos >= 0:
                i = first + text.count(" ", 0, pos)
                self.page(p)
                self.span = i, i + self.query.count(" ")
                self.follow = True
                self.status = "n 次の一致  ·  " + self.query
                return
        self.status = "No match"

    def command(self, key):
        if self.skimming and key not in (
            "j",
            "k",
            "down",
            "up",
            "J",
            "K",
            "right",
            "left",
            "pageup",
            "pagedown",
            " ",
        ):
            self.finish_motion()
        pending, self.confirm = self.confirm, None
        if self.help:
            self.help = False
            return
        if key == "q":
            self.save()
            self.app.exit()
        elif key == "escape":
            self.clear()
            self.status = "? Help"
        elif key == "?":
            self.help = True
        elif key in ("1", "2", "3"):
            self.layout_mode = self.r.data["layout"] = {
                "1": "single",
                "2": "spread",
                "3": "continuous",
            }[key]
            self.top = self.p
            self.scroll = self.pan = 0
            self.follow = True
            self.status = (
                "1 単ページ   2 見開き   3 連続表示"
                if self.graphics
                else "v で紙面表示"
            )
        elif key == "b":
            self.show_side = not self.show_side
        elif key in ("right", "pagedown", " "):
            self.motion(key)
            self.turn(1)
        elif key in ("left", "pageup"):
            self.motion(key)
            self.turn(-1)
        elif key in ("j", "down", "k", "up"):
            self.move((2 if key in ("j", "down") else -2) * self.motion(key))
        elif key in ("H", "L"):
            self.pan = max(0, self.pan + (8 if key == "L" else -8))
        elif key in ("+", "-", "=", "0"):
            if not self.graphics or not hasattr(self, "view"):
                self.status = "v で紙面表示に切り替えてください"
                return
            old = self.zoom
            spread = self.layout_mode == "spread"
            pref = "spread_zoom" if spread else "page_zoom"
            if key == "0":
                self.r.data.pop(pref, None)
                self.scroll = self.pan = 0
                self.status = "見開き全体に合わせる" if spread else "幅に合わせる"
                return
            levels = (0.125, 0.25, 0.375, *self.levels) if spread else self.levels
            if key == "-":
                new = max((z for z in levels if z < old - 1e-6), default=old)
            else:
                new = min((z for z in levels if z > old + 1e-6), default=old)
            if new != old:
                self.r.data[pref] = new
            cols = (
                (self.paper_cols - 2) // 2
                if self.layout_mode == "spread"
                else self.paper_cols
            )
            ratio = self.zoom / old
            self.pan = max(
                0,
                round(
                    (self.pan + cols * min(old, 1) / 2) * ratio
                    - cols * min(self.zoom, 1) / 2
                ),
            )
            self.scroll = max(0, round((self.scroll + self.h / 2) * ratio - self.h / 2))
            self.status = "＋ / − ズーム   0 自動調整   H/L 左右移動"
        elif key in ("J", "K"):
            self.motion(key)
            self.move(max(1, self.h // 2) * (1 if key == "J" else -1))
        elif key == "R":
            self.streaming = not self.streaming
            self.status = "互換表示" if self.streaming else "高速表示"
            self.serial += 1
        elif key == "v":
            self.top = self.p
            self.graphics = not self.graphics
            self.scroll = 0
            self.follow = True
        elif key == "g":
            self.ask("Page")
        elif key == "a" and not self.graphics:
            self.ask("Lines 例 3-5")
        elif key == "/":
            self.ask("Search")
        elif key == "n":
            self.find()
        elif key in ("u", "U"):
            self.restore(key == "U")
        elif key in ("h", "S"):
            if self.span:
                self.add("strikeout" if key == "S" else "mark", "")
            else:
                self.status = "先に本文を選択してください"
        elif key == "c":
            self.ask("comment")
        elif key == "t":
            self.ask("box")
        elif key == "s":
            self.save()
        elif key == "r":
            self.save()
            if self.r.load():
                self.undo.clear()
                self.redo.clear()
            self.page(min(self.p, len(self.r.doc) - 1))
            self.status = "Reloaded · CHECK " + str(
                sum(n["stale"] for n in self.r.notes)
            )
        elif key == "e":
            self.save()
            try:
                total = self.r.export(force=pending == "e")
                self.status = f"✓ {total} notes → {self.r.output.name}"
            except FileExistsError:
                self.confirm = "e"
                self.status = "e でもう一度書き出し（既存の注釈PDFを上書き）"
        elif key in ("[", "]") and self.r.notes:
            notes = self.r.notes
            i = notes.index(self.active) if self.active else (-1 if key == "]" else 0)
            self.jump(notes[(i + (1 if key == "]" else -1)) % len(notes)])
        elif key == "m":
            stale = [n for n in self.r.notes if n["stale"]]
            if not stale:
                self.status = "No CHECK entries"
            else:
                self.repair = stale
                self.ask("Repair ID (R番号)", str(stale[0]["id"]))
        elif key in ("i", "x", "d"):
            if not self.active:
                self.status = "[ ] で注釈を選択"
            elif key == "i":
                self.ask("Edit", self.active["body"])
            elif key == "x":
                self.remember(self.active)
                self.active["done"] = not self.active["done"]
                self.save()
            elif pending == "d":
                self.remember(self.active)
                self.r.notes.remove(self.active)
                self.clear()
                self.save()
            else:
                self.confirm = "d"
                self.status = f"R{self.active['id']:03} 削除するには d をもう一度押す"

    def bind(self):
        editing = Condition(lambda: bool(self.mode))

        def safe(fn):
            try:
                fn()
            except (
                OSError,
                ValueError,
                RuntimeError,
                IndexError,
                OverflowError,
            ) as exc:
                self.status = ("未保存 · s で再試行 · " if self.dirty else "") + str(
                    exc
                )

        def register(key):
            @self.kb.add(key, filter=~editing, eager=True)
            def act(event):
                safe(lambda: self.command(key))

        for key in list("SuU1230JKRq?b jkhctgsrenv/+-=[]aixdmHL") + [
            "right",
            "left",
            "up",
            "down",
            "pageup",
            "pagedown",
            "escape",
        ]:
            register(key)

        @self.kb.add("c-m", filter=editing, eager=True)
        def submit(event):
            safe(self.submit)

        @self.kb.add("c-j", filter=editing, eager=True)
        def newline(event):
            self.editor.buffer.insert_text("\n")

        @self.kb.add("escape", filter=editing, eager=True)
        def cancel(event):
            self.close_editor()

        @self.kb.add("c-c", eager=True)
        def interrupt(event):
            if self.mode:
                self.close_editor()
            else:
                safe(lambda: self.command("q"))
