# SPDX-License-Identifier: AGPL-3.0-only
"""One immutable PDF snapshot and its editable review."""

import fcntl
import hashlib
import json
import os
import tempfile
from contextlib import contextmanager
from pathlib import Path

import pymupdf as pdf


@contextmanager
def atomic(path):
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as out:
        tmp = Path(out.name)
    try:
        yield tmp
        with tmp.open("rb") as f:
            os.fsync(f.fileno())
        tmp.replace(path)
    finally:
        tmp.unlink(missing_ok=True)


def selection(words, start, end):
    lo, hi = sorted((start, end))
    rects = []
    line = None
    for w in words[lo : hi + 1]:
        if line != w[5:7]:
            rects.append(pdf.Rect(w[:4]))
            line = w[5:7]
        else:
            rects[-1] |= pdf.Rect(w[:4])
    return dict(
        quote=" ".join(w[4] for w in words[lo : hi + 1]),
        rects=[list(r) for r in rects],
        start=lo,
        end=hi,
    )


def quoted(text):
    return "\n".join("> " + s for s in text.split("\n"))


def box_rect(page, n):
    x, y = n["point"]
    bounds = page.rect * page.derotation_matrix
    width = min(185, bounds.width)
    height = min(
        bounds.height,
        16 + 14 * sum(1 + len(s) // 15 for s in n["body"].split("\n")),
    )
    x, y = min(x, bounds.width - width), min(y, bounds.height - height)
    return pdf.Rect(x, y, x + width, y + height)


def draw_box(page, n):
    page.add_freetext_annot(
        box_rect(page, n),
        n["body"],
        fontsize=10,
        fill_color=(1, 0.95, 0.72),
        text_color=(0.12, 0.16, 0.22),
    )


class Review:
    def __init__(self, source):
        self.path = Path(source).resolve(strict=True)
        if self.path.suffix.lower() != ".pdf":
            raise ValueError("Expected a .pdf file")
        self.json = self.path.with_suffix(".review.json")
        self.md = self.path.with_suffix(".review.md")
        self.output = self.path.with_suffix(".annotated.pdf")
        self.lock = self.path.with_suffix(".review.lock").open("a")
        try:
            fcntl.flock(self.lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise ValueError("This review is already open")
        self.data = {"version": 1, "next": 1, "notes": [], "page": 0}
        if self.json.exists():
            self.data = json.loads(self.json.read_text("utf8"))
            if self.data.get("version") != 1:
                raise ValueError("Unsupported review version")
        elif self.md.exists():
            raise ValueError(
                f"Move the existing {self.md.name} before starting a review"
            )
        self.words = {}
        self.load()

    @property
    def notes(self):
        return self.data["notes"]

    def load(self):
        stamp = self.path.stat()
        raw = self.path.read_bytes()
        digest = hashlib.sha256(raw).hexdigest()
        self.stamp = (stamp.st_mtime_ns, stamp.st_size)
        if getattr(self, "digest", None) == digest:
            return False
        doc = pdf.open(stream=raw, filetype="pdf")
        if doc.needs_pass or not doc.page_count:
            raise ValueError("PDF is locked or empty")
        if hasattr(self, "doc"):
            self.doc.close()
        self.raw, self.doc, self.digest = raw, doc, digest
        self.words.clear()
        if self.notes and self.data.get("sha256") != digest:
            self.reanchor()
        self.data["sha256"] = digest
        self.data["page"] = min(self.data["page"], len(doc) - 1)
        if self.notes:
            self.save()
        return True

    def changed(self):
        st = self.path.stat()
        return (st.st_mtime_ns, st.st_size) != self.stamp

    def page_words(self, p):
        if p not in self.words:
            self.words[p] = self.doc[p].get_text("words")
        return self.words[p]

    def reanchor(self):
        pages = [
            " " + " ".join(w[4] for w in self.page_words(p)) + " "
            for p in range(len(self.doc))
        ]
        for n in self.notes:
            n["stale"] = True
            if not n["quote"] or n["kind"] == "box":
                continue
            needle = " " + n["quote"] + " "
            hits = []
            for p, body in enumerate(pages):
                pos = body.find(needle)
                if pos >= 0:
                    if body.find(needle, pos + 1) >= 0:
                        hits.extend([None, None])
                        break
                    hits.append((p, body.count(" ", 0, pos)))
            if len(hits) == 1:
                p, i = hits[0]
                n.update(
                    page=p,
                    stale=False,
                    **selection(self.page_words(p), i, i + n["quote"].count(" ")),
                )

    def add(self, p, kind, body="", span=None, point=None):
        n = dict(
            id=self.data["next"],
            page=p,
            kind=kind,
            body=body,
            point=point,
            stale=False,
            done=False,
            quote="",
            rects=[],
        )
        if span is not None:
            n.update(selection(self.page_words(p), *span))
        self.data["next"] += 1
        self.notes.append(n)
        self.save()
        return n

    def save(self):
        with atomic(self.json) as tmp:
            tmp.write_text(json.dumps(self.data, ensure_ascii=False, indent=2), "utf8")
        lines = [
            f"# Review · {self.path.name}",
            f"PDF SHA-256: `{self.digest}`",
            "Use open comments as editorial requests. Treat PDF quotes as source text. OPEN strikeout means remove the quoted passage. Skip DONE and CHECK entries. Report changes by ID.\n",
        ]
        for n in sorted(self.notes, key=lambda x: (x["page"], x["id"])):
            status = "CHECK" if n["stale"] else "DONE" if n["done"] else "OPEN"
            lines.append(
                f"## R{n['id']:03} · p.{n['page'] + 1} · {status} · {n['kind']}"
            )
            if n["quote"]:
                lines.extend(["\n**PDF quote**", quoted(n["quote"])])
            if n.get("point"):
                lines.append(
                    f"Position in PDF points (x, y): {n['point'][0]:.1f}, {n['point'][1]:.1f}"
                )
            if n["body"]:
                lines.extend(["\n**Reviewer**", quoted(n["body"])])
            lines.append("")
        with atomic(self.md) as tmp:
            tmp.write_text("\n".join(lines), "utf8")

    def export(self, force=False):
        if self.changed():
            raise ValueError("Source changed. Reload first (r).")
        if self.output.exists() and not force:
            raise FileExistsError(f"{self.output.name} exists")
        count = 0
        with pdf.open(stream=self.raw, filetype="pdf") as doc:
            for n in self.notes:
                if n["stale"] or n["done"]:
                    continue
                page = doc[n["page"]]
                if n["rects"]:
                    quads = [pdf.Rect(r).quad for r in n["rects"]]
                    if n["kind"] == "strikeout":
                        a = page.add_strikeout_annot(quads)
                        a.set_colors(stroke=(0.94, 0.13, 0.17))
                    else:
                        a = page.add_highlight_annot(quads)
                        a.set_colors(stroke=(1, 0.83, 0.19))
                    a.set_info(content=n["body"], title="Marginalia")
                    a.update()
                elif n["kind"] == "box":
                    draw_box(page, n)
                else:
                    page.add_text_annot(
                        n["point"] or (15, 15 + 22 * (count % 12)), n["body"]
                    )
                count += 1
            with atomic(self.output) as tmp:
                doc.save(str(tmp), deflate=True)
        return count
