import base64
import os
import re
import shutil
import sys

import pexpect
import pymupdf as pdf
import pytest

from marginalia.graphics import kitty


def test_passthrough(monkeypatch):
    monkeypatch.setenv("TMUX", "test")
    monkeypatch.setattr("marginalia.graphics.pane_origin", lambda: (24, 3))
    data = os.urandom(1200000)
    chunks = kitty(data, 40, 30).split("\033Ptmux;")[1:]
    assert len(chunks) > 300
    assert all(c.endswith("\033\\") and len(c) < 4300 for c in chunks)
    assert "\033\033[5;25H" in chunks[-1]
    assert (
        base64.b64decode("".join(re.search(r"m=[01];([^\033]+)", c)[1] for c in chunks))
        == data
    )


@pytest.mark.skipif(not shutil.which("tmux"), reason="requires tmux")
def test_actual_tmux(tmp_path):
    path = tmp_path / "sample.pdf"
    with pdf.open() as doc:
        page = doc.new_page()
        for y in range(20, 500, 20):
            page.insert_text((40, y), f"Review the data series {y}")
        doc.save(path)
    config = tmp_path / "tmux.conf"
    config.write_text("set -g status off\nset -gq allow-passthrough on\n")
    env = {**os.environ, "TERM": "xterm-256color", "PROMPT_TOOLKIT_NO_CPR": "1"}
    env.pop("TMUX", None)
    child = pexpect.spawn(
        "tmux",
        [
            "-L",
            f"marginalia-{os.getpid()}",
            "-f",
            str(config),
            "new-session",
            sys.executable,
            "-m",
            "marginalia.cli",
            "--view",
            "kitty",
            str(path),
        ],
        env=env,
        dimensions=(25, 100),
        timeout=8,
    )
    try:
        parts = []
        while True:
            child.expect(rb"\x1b_G[^;]*?m=([01]);([A-Za-z0-9+/=]+)\x1b\\")
            parts.append(child.match[2])
            if child.match[1] == b"0":
                break
        assert len(parts) > 1
        assert pdf.Pixmap(base64.b64decode(b"".join(parts))).width > 100
        child.send("j")
        child.expect_exact(b"\x1b_Ga=p,")
        assert b"\x1b_Ga=T" not in child.before
        child.send("v")
        child.expect_exact(b"\x1b_Ga=d,d=I")
        child.send("q")
        child.expect(pexpect.EOF)
    finally:
        child.close(force=True)
