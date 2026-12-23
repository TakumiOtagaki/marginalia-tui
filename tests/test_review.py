import json
import os
import sys
import time

import pexpect
import pymupdf as pdf
import pytest
from pypdf import PdfReader

from marginalia.graphics import Viewport, kitty
from marginalia.review import Review


def paper(path, lines=("New method is fast.", "Second line.")):
    with pdf.open() as d:
        for s in lines:
            page = d.new_page()
            page.insert_text((40, 70), s)
        d.save(path)
    return path


def test_review(tmp_path):
    path = paper(tmp_path / "test.pdf")
    original = path.read_bytes()
    r = Review(path)
    with pytest.raises(ValueError, match="already open"):
        Review(path)
    r.add(0, "comment", "要出典\n検証", (1, 0))
    r.add(0, "box", "図を追加", point=[110, 140])
    r.add(1, "mark", span=(0, 0))
    assert r.export() == 3
    assert path.read_bytes() == original
    assert "New method" in r.md.read_text()
    pdfnotes = [a.get_object() for a in PdfReader(r.output).pages[0]["/Annots"]]
    assert [a["/Contents"] for a in pdfnotes] == ["要出典\n検証", "図を追加"]
    assert all("/AP" in a for a in pdfnotes)
    with pytest.raises(FileExistsError):
        r.export()
    paper(path, ("A new page.", "New method is fast.", "Second line.", "Second line."))
    assert r.load()
    assert r.notes[0]["page"] == 1 and not r.notes[0]["stale"]
    assert r.notes[1]["stale"] and r.notes[2]["stale"]
    assert r.export(True) == 1
    r.lock.close()
    assert Review(path).notes == r.notes


def test_viewport(tmp_path):
    r = Review(paper(tmp_path / "demo.pdf"))
    v = Viewport(r.doc[0], 80, 30, 1, 0, 0, (9, 18))
    x, y = v.screen([50, 66])
    assert v.point(x, y) == pytest.approx([50, 66], abs=9)
    png = v.render([], [[40, 60, 85, 72]])
    assert png.startswith(b"\x89PNG")
    assert "a=T" in kitty(png, 80, 30)


def test_terminal(tmp_path):
    path = paper(tmp_path / "test.pdf")

    def start():
        child = pexpect.spawn(
            sys.executable,
            ["-m", "marginalia.cli", str(path), "--view", "text"],
            dimensions=(24, 100),
            env={**os.environ, "TERM": "xterm-256color", "PROMPT_TOOLKIT_NO_CPR": "1"},
            encoding="utf8",
            timeout=4,
        )
        child.expect("Marginalia")
        return child

    child = start()
    child.send("a1\rc日本語の指示\r")
    child.expect("保存済み")
    child.kill(9)
    child.close()
    child = start()
    child.expect("日本語の指示")
    child.send("\x1b[<0;8;2M\x1b[<32;14;2M\x1b[<0;14;2mh")
    time.sleep(0.25)
    child.send("eq")
    child.expect(pexpect.EOF)
    child.close()
    assert child.exitstatus == 0
    notes = json.loads(path.with_suffix(".review.json").read_text())["notes"]
    assert notes[0]["quote"] == "New method is fast."
    assert notes[1]["quote"] == "New method"
    assert path.with_suffix(".annotated.pdf").exists()


def test_graphics_terminal(tmp_path):
    path = paper(tmp_path / "figure.pdf")
    child = pexpect.spawn(
        sys.executable,
        ["-m", "marginalia.cli", str(path), "--view", "kitty"],
        dimensions=(24, 100),
        env={**os.environ, "TERM": "xterm-256color", "PROMPT_TOOLKIT_NO_CPR": "1"},
        encoding="utf8",
        timeout=5,
    )
    child.expect_exact("\x1b_Ga=T")
    child.send("\x1b[<0;16;11M\x1b[<0;16;11mt図の説明を追加\r")
    child.expect("保存済み")
    child.expect_exact("\x1b_Ga=T")
    child.send("eq")
    child.expect(pexpect.EOF)
    child.close()
    assert child.exitstatus == 0
    a = (
        PdfReader(path.with_suffix(".annotated.pdf"))
        .pages[0]["/Annots"][0]
        .get_object()
    )
    assert a["/Subtype"] == "/FreeText"
    assert a["/Contents"] == "図の説明を追加"


def test_click_and_page_swap(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from marginalia import ui
    from marginalia.graphics import delete, hide

    monkeypatch.delenv("TMUX", raising=False)
    monkeypatch.setattr(ui, "cell_size", lambda: (10, 20))
    reader = ui.Reader(Review(paper(tmp_path / "test.pdf")), True)
    commands = []
    app = SimpleNamespace(
        is_done=False,
        output=SimpleNamespace(write_raw=commands.append, flush=lambda: None),
    )

    def paint():
        reader.create_content(100, 25)
        reader.paint(app)
        return commands[-1]

    first = paint()
    base = reader.base_slot
    reader.point = [120, 160]
    before = len(commands)
    paint()
    assert len(commands) == before
    reader.add("comment", "余白のコメント")
    assert reader.r.notes[-1]["point"] == [120, 160]
    reader.command("u")
    paint()
    base = reader.base_slot
    reader.span = (0, 1)
    click = paint()
    assert "z=2," in click and "z=1," not in click
    assert delete(base) not in click and len(click) < len(first)
    reader.span = (0, 2)
    drag = paint()
    assert drag.index("a=T") < drag.index("a=d")
    reader.page(1)
    switch = paint()
    assert switch.index("a=T") < switch.index(hide(base))
    reader.page(0)
    monkeypatch.setattr(Viewport, "render", lambda *a: pytest.fail("page not cached"))
    assert "a=p," in paint()
    reader.scroll = 2
    update = paint()
    assert "a=p," in update and "a=T," not in update and len(update) < 160


@pytest.mark.parametrize("ssh", [False, True])
def test_fast_zoom(tmp_path, monkeypatch, ssh):
    from marginalia import ui

    monkeypatch.delenv("SSH_CLIENT", raising=False)
    monkeypatch.delenv("SSH_CONNECTION", raising=False)
    if ssh:
        monkeypatch.setenv("SSH_CONNECTION", "example")
    monkeypatch.setattr(ui, "cell_size", lambda: (10, 20))
    reader = ui.Reader(Review(paper(tmp_path / "zoom.pdf")), True)
    reader.scroll = 8
    reader.create_content(120, 24)
    before = reader.view.point(41, 10)
    factor = reader.view.factor
    reader.page_command(reader.frame)
    for key in "++++":
        reader.command(key)
        reader.create_content(120, 24)
        assert "a=p," in reader.page_command(reader.frame)[0]
        assert reader.view.factor == factor
    assert reader.view.point(41, 10) == pytest.approx(before, abs=24)
    reader.command("0")
    reader.command("-")
    reader.create_content(120, 24)
    assert reader.view.width < reader.w and reader.pan == 0


@pytest.mark.parametrize("mode", ["2", "3"])
def test_multi_page(tmp_path, monkeypatch, mode):
    from types import SimpleNamespace

    from marginalia import ui

    monkeypatch.setattr(ui, "cell_size", lambda: (10, 20))
    r = Review(paper(tmp_path / "pages.pdf", ("One", "Two", "Three")))
    reader = ui.Reader(r, True)
    reader.app = SimpleNamespace(invalidate=lambda: None)
    reader.command(mode)

    def draw():
        reader.create_content(130, 30)

    draw()
    if mode == "3":
        reader.scroll = reader.view.total - 8
        draw()
    left, right = reader.views.values()
    assert right.x == left.x + left.width + 2 if mode == "2" else right.y == 9
    cmd = reader.page_command(reader.frame)[0]
    assert cmd.count("a=T") == 2
    assert f"[{right.y + 2};{right.x + 1}H" in cmd
    reader.mouse_handler(
        SimpleNamespace(
            position=SimpleNamespace(x=right.x + 3, y=right.y + 4),
            event_type=ui.Mouse.MOUSE_DOWN,
        )
    )
    assert reader.p == 1
    assert reader.point == pytest.approx(right.point(3, 3))
    reader.ask("comment")
    reader.create_content(130, 26)
    reader.add("comment", "二枚目")
    assert r.notes[0]["page"] == 1
    reader.close_editor()
    reader.command("1")
    draw()
    assert list(reader.views) == [1]
    reader.command("2")
    reader.command("right")
    draw()
    assert list(reader.views) == [2]
    reader.command("left")
    reader.command("-")
    draw()
    a, b = reader.views.values()
    assert reader.w < 92 and a.x > 0
    assert b.x == a.x + a.width + 2
    assert abs(a.x - (reader.w - b.x - b.width)) <= 1
    reader.save()
    r.lock.close()
    assert ui.Reader(Review(r.path), True).layout_mode == "spread"


def test_continuous_boundary(tmp_path, monkeypatch):
    from marginalia import ui

    monkeypatch.setattr(ui, "cell_size", lambda: (10, 20))
    reader = ui.Reader(Review(paper(tmp_path / "scroll.pdf")), True)

    def draw():
        reader.create_content(110, 26)

    draw()
    reader.scroll = reader.view.total - 2
    draw()
    for y in [3, 2, 1, 0]:
        assert reader.views[1].y == y
        reader.move(1)
        draw()
    assert reader.p == 1 and reader.view.scroll == 1
    reader.move(-4)
    draw()
    assert reader.p == 0 and reader.views[1].y == 3


def test_spread_fit_and_zoom_memory(tmp_path, monkeypatch):
    from marginalia import ui

    monkeypatch.setattr(ui, "cell_size", lambda: (10, 20))
    path = tmp_path / "mixed.pdf"
    with pdf.open() as doc:
        doc.new_page(width=600, height=400)
        doc.new_page(width=400, height=800)
        doc.save(path)
    reader = ui.Reader(Review(path), True)

    def draw(height=25):
        reader.create_content(160, height)

    draw()
    reader.command("+")
    regular = reader.zoom
    reader.command("2")
    draw()
    assert reader.zoom == pytest.approx(22 / 60)
    assert all(v.height == v.total for v in reader.views.values())
    draw(40)
    assert reader.zoom == pytest.approx(37 / 60)
    reader.command("+")
    manual = reader.zoom
    assert manual > 37 / 60
    reader.command("1")
    draw()
    assert reader.zoom == regular
    reader.command("2")
    draw()
    assert reader.zoom == manual
    reader.save()
    reader.r.lock.close()
    reader = ui.Reader(Review(path), True)
    draw()
    assert reader.zoom == manual
    reader.command("0")
    draw()
    assert reader.zoom == pytest.approx(22 / 60)
    reader.command("3")
    assert reader.zoom == regular


def test_fast_scroll_settles(tmp_path, monkeypatch):
    import asyncio
    from types import SimpleNamespace

    from marginalia import ui

    monkeypatch.setattr(ui, "cell_size", lambda: (10, 20))
    r = Review(paper(tmp_path / "many.pdf", [f"Page {n}" for n in range(24)]))
    reader = ui.Reader(r, True)
    sent = []
    reader.app = SimpleNamespace(
        invalidate=lambda: None,
        is_done=False,
        output=SimpleNamespace(write_raw=sent.append, flush=lambda: None),
    )

    def draw():
        reader.create_content(110, 27)
        reader.paint(reader.app)

    async def burst():
        draw()
        event = SimpleNamespace(
            position=SimpleNamespace(x=12, y=6), event_type=ui.Mouse.SCROLL_DOWN
        )
        for _ in range(3):
            reader.mouse_handler(event)
        assert reader.scroll == 3 and not reader.skimming
        for _ in range(37):
            reader.mouse_handler(event)
        draw()
        assert reader.skimming and reader.top >= 3
        assert reader.view.factor * reader.view.page.rect.height <= 281
        page = reader.top
        await asyncio.sleep(0.17)
        draw()
        assert not reader.skimming and reader.top == page
        assert reader.view.factor * reader.view.page.rect.height > 1000
        assert "a=T" in sent[-1]
        event.event_type = ui.Mouse.SCROLL_UP
        assert reader.motion(event.event_type) == 1

    asyncio.run(burst())


def test_reverse_before_next_frame(tmp_path, monkeypatch):
    import asyncio
    from types import SimpleNamespace

    from marginalia import ui

    monkeypatch.setattr(ui, "cell_size", lambda: (10, 20))
    reader = ui.Reader(Review(paper(tmp_path / "reverse.pdf")), True)
    sent = []
    reader.app = SimpleNamespace(
        invalidate=lambda: None,
        is_done=False,
        output=SimpleNamespace(write_raw=sent.append, flush=lambda: None),
    )

    def draw():
        reader.create_content(110, 27)
        reader.paint(reader.app)

    async def burst():
        draw()
        for _ in range(100):
            reader.move(reader.motion(ui.Mouse.SCROLL_DOWN))
        end = reader.view.total - reader.h
        assert reader.scroll == end
        draw()
        reader.move(-reader.motion(ui.Mouse.SCROLL_UP))
        draw()
        assert reader.scroll == end - 1
        assert reader.skimming
        assert "a=p," in sent[-1] and "a=T," not in sent[-1]
        await asyncio.sleep(0.17)
        draw()
        assert not reader.skimming and reader.scroll == end - 1

    asyncio.run(burst())


def test_spread_round_trip(tmp_path, monkeypatch):
    from marginalia import ui

    monkeypatch.setattr(ui, "cell_size", lambda: (10, 20))
    monkeypatch.delenv("MARGINALIA_STREAM", raising=False)
    r = Review(paper(tmp_path / "pairs.pdf", [str(i) for i in range(10)]))
    reader = ui.Reader(r, True)
    reader.command("2")
    for i in (0, 2, 4, 6, 8):
        reader.page(i)
        reader.create_content(130, 35)
        cmd, _, _ = reader.page_command(reader.frame)
        assert len(reader.resident) <= 6
        assert len(reader.visible_slots) == 2
    for i in (6, 4, 6, 8):
        reader.page(i)
        reader.create_content(130, 35)
        cmd, _, _ = reader.page_command(reader.frame)
        assert cmd.count("a=p,") == 2 and "a=T," not in cmd
    reader.page(6)
    r.add(6, "comment", "check", span=(0, 0))
    reader.create_content(130, 35)
    cmd, _, _ = reader.page_command(reader.frame)
    assert cmd.count("a=T,") == 1 and cmd.count("a=p,") == 1


def test_strike_and_history(tmp_path):
    from marginalia.ui import Reader

    r = Review(paper(tmp_path / "notes.pdf"))
    reader = Reader(r, False)
    reader.span = (0, 1)
    reader.command("S")
    assert "strikeout" in r.md.read_text() and "New method" in r.md.read_text()
    assert reader.create_content(100, 24).get_line(1)[1][0].endswith("strike")
    assert r.export() == 1
    a = PdfReader(r.output).pages[0]["/Annots"][0].get_object()
    assert a["/Subtype"] == "/StrikeOut" and a["/AP"]
    reader.command("i")
    reader.editor.text = "重複なので削除"
    reader.submit()
    reader.command("x")
    reader.command("d")
    reader.command("d")
    assert not r.notes
    for body, done in [
        ("重複なので削除", True),
        ("重複なので削除", False),
        ("", False),
    ]:
        reader.command("u")
        assert r.notes[0]["done"] == done and r.notes[0]["body"] == body
        assert json.loads(r.json.read_text())["notes"] == r.notes
    reader.command("u")
    assert not r.notes and "New method" not in r.md.read_text()
    for _ in range(4):
        reader.command("U")
    assert not r.notes
    reader.command("u")
    reader.span = (1, 2)
    reader.command("h")
    reader.command("U")
    assert [n["id"] for n in r.notes] == [1, 2]
    reader.active = r.notes[0]
    reader.command("d")
    reader.command("d")
    reader.command("u")
    assert [n["id"] for n in r.notes] == [1, 2]


def test_snap_word_edges(tmp_path):
    r = Review(paper(tmp_path / "snap.pdf"))
    v = Viewport(r.doc[0], 100, 25, 1, 0, 0, (10, 20))
    px, py = v.point(20, 8)

    def word(x, y, width=12):
        return (px + x, py + y, px + x + width, py + y + 10)

    words = [word(-15, -4), word(2, -4)]
    assert v.nearest_word(words, 20, 8) == 1
    assert v.nearest_word([word(-4, 5)], 20, 8) == 0
    assert v.nearest_word([word(1, -4), word(-4, -3)], 20, 8) == 1
    assert v.nearest_word([word(10, -4)], 20, 8) is None
    assert v.nearest_word([word(10, -4)], 20, 8, True) == 0
    assert v.nearest_word([word(36, -4)], 20, 8, True) is None
    assert v.nearest_word([], 20, 8) is None


@pytest.mark.parametrize("rotation", [0, 90, 180, 270])
def test_drag_from_margin(tmp_path, monkeypatch, rotation):
    from types import SimpleNamespace

    from marginalia import ui

    monkeypatch.setattr(ui, "cell_size", lambda: (10, 20))
    path = tmp_path / "drag.pdf"
    with pdf.open() as d:
        page = d.new_page(width=400, height=400)
        page.insert_text((80, 120), "First second third", fontsize=18)
        page.set_rotation(rotation)
        d.save(path)
    reader = ui.Reader(Review(path), True)
    reader.app = SimpleNamespace(invalidate=lambda: None)
    reader.create_content(140, 60)
    v = reader.view

    def mouse(action, pt):
        x, y = v.screen(pt)
        reader.mouse_handler(
            SimpleNamespace(
                position=SimpleNamespace(x=x + v.x, y=y + 1 + v.y), event_type=action
            )
        )

    mouse(ui.Mouse.MOUSE_DOWN, (20, 110))
    mouse(ui.Mouse.MOUSE_UP, (20, 110))
    assert reader.span is None and reader.point
    mouse(ui.Mouse.MOUSE_DOWN, (20, 110))
    mouse(ui.Mouse.MOUSE_MOVE, (90, 110))
    mouse(ui.Mouse.MOUSE_UP, (199, 110))
    assert reader.span == (0, 2)


def test_click_after_fast_scroll(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from marginalia import ui

    monkeypatch.setattr(ui, "cell_size", lambda: (10, 20))
    reader = ui.Reader(Review(paper(tmp_path / "stop.pdf")), True)
    reader.app = SimpleNamespace(invalidate=lambda: None)
    reader.create_content(120, 30)
    x, y = reader.view.screen((50, 65))
    click = SimpleNamespace(
        position=SimpleNamespace(x=x, y=y + 1), event_type=ui.Mouse.MOUSE_DOWN
    )
    reader.skimming = True
    reader.mouse_handler(click)
    assert reader.span is None
    reader.skimming = True
    reader.last_frame = reader.frame
    reader.mouse_handler(click)
    assert reader.span == (0, 0)


@pytest.mark.parametrize("mode", ["1", "2", "3"])
def test_click_annotation_in_pdf(tmp_path, monkeypatch, mode):
    from types import SimpleNamespace

    from marginalia import ui

    monkeypatch.setattr(ui, "cell_size", lambda: (10, 20))
    r = Review(paper(tmp_path / "focus.pdf"))
    for _ in range(10):
        r.add(0, "comment", "elsewhere", point=[220, 250])
    note = r.add(1, "comment", "この箇所を修正", (0, 1))
    r.add(1, "mark", span=(0, 1))
    box = r.add(1, "box", "box", point=[70, 140])
    pin = r.add(1, "comment", "pin", point=[250, 210])
    reader = ui.Reader(r, True)
    reader.app = SimpleNamespace(invalidate=lambda: None)
    reader.command(mode)
    if mode == "1":
        reader.page(1)

    def draw():
        reader.create_content(160, 48)

    draw()
    if mode == "3":
        reader.scroll = reader.view.total - 7
        draw()

    def mouse(action, pt):
        v = reader.views[1]
        x, y = v.screen(pt)
        reader.mouse_handler(
            SimpleNamespace(
                position=SimpleNamespace(x=x + v.x, y=y + 1 + v.y), event_type=action
            )
        )

    for pt, target in [((50, 65), note), ((150, 155), box), ((250, 210), pin)]:
        mouse(ui.Mouse.MOUSE_DOWN, pt)
        mouse(ui.Mouse.MOUSE_UP, pt)
        draw()
        assert reader.active == target
        assert reader.targets[1] == target
        assert reader.sidebar(38)[1][0] == ui.FOCUS
    mouse(ui.Mouse.MOUSE_DOWN, (50, 65))
    mouse(ui.Mouse.MOUSE_UP, (105, 65))
    assert reader.active is None and reader.span == (0, 1)


@pytest.mark.parametrize("tail_rows", [9, 21])
@pytest.mark.parametrize("cancel", [False, True])
def test_comment_keeps_previous_page(tmp_path, monkeypatch, tail_rows, cancel):
    from marginalia import ui

    monkeypatch.setattr(ui, "cell_size", lambda: (10, 20))
    reader = ui.Reader(Review(paper(tmp_path / "boundary.pdf")), True)
    reader.create_content(110, 30)
    reader.scroll = reader.view.total - tail_rows
    reader.create_content(110, 30)
    reader.p = reader.r.data["page"] = 1
    reader.span = (0, 1)
    before = (reader.top, reader.scroll, reader.pan)
    reader.command("c")
    reader.create_content(110, 26)
    assert list(reader.views) == [0, 1]
    assert reader.span == (0, 1) and reader.p == 1
    if tail_rows == 9:
        assert (reader.top, reader.scroll, reader.pan) == before
    else:
        assert reader.views[0].height >= tail_rows - 4
    if cancel:
        reader.close_editor()
        assert not reader.r.notes
    else:
        reader.editor.text = "前ページとのつながりを確認"
        reader.submit()
        assert reader.r.notes[0]["page"] == 1
        assert reader.r.notes[0]["quote"] == "Second line."
    reader.create_content(110, 30)
    assert (reader.top, reader.scroll, reader.pan) == before
