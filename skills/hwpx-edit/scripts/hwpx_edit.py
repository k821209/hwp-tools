#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""hwpx_edit — edit a Hangul .hwpx in place, without Hangul or LibreOffice.

A .hwpx is a zip of OWPML XML. This copies the original archive and swaps only
`Contents/section0.xml` (+ `header.xml` when styles change), so formatting and
BinData (images) survive byte-for-byte.

The rules below are not style preferences; each one is a failure that was hit
in practice. See reference/OWPML-NOTES.md for the evidence.

    doc = Hwpx("in.hwpx")
    pink = doc.pick_unused_color()              # never reuse a colour the file uses
    doc.append_run("...수행중", " 추가 문장.", color=pink)
    doc.add_memo("3,500천원", "집계표의 합계와 맞지 않습니다.", author="me")
    doc.strip_linesegarray()                    # REQUIRED, and last
    doc.save("out.hwpx")
    print(doc.verify(baseline="in.hwpx"))

Python 3.8+, standard library only.
"""

from __future__ import annotations

import html
import math
import re
import shutil
import sys
import tempfile
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path

__all__ = ["Hwpx", "HwpxError"]

SECTION = "Contents/section0.xml"
HEADER = "Contents/header.xml"
HPF = "Contents/content.hpf"

#: 1 mm in HWPUNIT (1/7200 inch).
MM = 7200 / 25.4


def _builder():
    """hwpx_build, for the picture XML. Shared rather than copied, so a picture
    inserted here is exactly the one hwpx-build writes and confirmed in Hangul."""
    here = Path(__file__).resolve().parents[2] / "hwpx-build" / "scripts"
    if str(here) not in sys.path:
        sys.path.insert(0, str(here))
    try:
        import hwpx_build
    except ImportError as e:
        raise HwpxError(f"pictures need hwpx-build beside hwpx-edit ({here}): {e}")
    return hwpx_build

#: Colours that are rarely present in an ordinary document, offered in order.
CANDIDATE_COLORS = ["#FF00FF", "#00B050", "#7030A0", "#00B0F0", "#E36C0A", "#C00000"]

_RUN = '<hp:run charPrIDRef="{cp}"><hp:t>{t}</hp:t></hp:run>'
_PARA = (
    '<hp:p id="2147483648" paraPrIDRef="{pp}" styleIDRef="{sid}" pageBreak="0" '
    'columnBreak="0" merged="0">{body}</hp:p>'
)
_LINESEG_END = "</hp:linesegarray></hp:p>"


def _drop_lineseg(para: str) -> str:
    """The paragraph without its own line cache — the LAST one in it.

    A paragraph holding a table has one per cell paragraph before its own; a
    regex from the first to the end took the table's cells along with it.
    """
    if not para.endswith(_LINESEG_END):
        return para
    return para[:para.rindex("<hp:linesegarray>")] + "</hp:p>"


def _own(para: str) -> str:
    """A paragraph without what is nested in it — memo bodies and tables —
    so its runs are its own."""
    para = re.sub(r"<hp:fieldBegin\b.*?</hp:fieldBegin>", "", para, flags=re.S)
    for a, b in reversed(_top_spans(para, "<hp:tbl ", "</hp:tbl>")):
        para = para[:a] + para[b:]
    return para


def _top_spans(s: str, open_tok: str, close_tok: str):
    """Spans of the TOP-LEVEL `open_tok`…`close_tok` pairs in `s`.

    A cell may hold another table, so `re.findall` over `<hp:tc .*?</hp:tc>`
    would return the inner cells as if they were the row's own.
    """
    out, i, depth, start = [], 0, 0, 0
    while i < len(s):
        no, nc = s.find(open_tok, i), s.find(close_tok, i)
        if nc < 0:
            break
        if 0 <= no < nc:
            if depth == 0:
                start = no
            depth += 1
            i = no + len(open_tok)
        else:
            depth -= 1
            i = nc + len(close_tok)
            if depth == 0:
                out.append((start, i))
    return out


def _controls_outside_run(section: str) -> dict:
    """How many hp:tbl / hp:pic have an hp:p, not an hp:run, as the nearest of
    the two above them. None when the section does not parse."""
    try:
        root = ET.fromstring(section.encode())
    except ET.ParseError:
        return None
    hp = "{http://www.hancom.co.kr/hwpml/2011/paragraph}"
    parent = {c: p for p in root.iter() for c in p}
    out = {"tbl": 0, "pic": 0}
    for kind in out:
        for el in root.iter(hp + kind):
            up = parent.get(el)
            while up is not None and up.tag not in (hp + "run", hp + "p"):
                up = parent.get(up)
            if up is None or up.tag == hp + "p":
                out[kind] += 1
    return out


class HwpxError(RuntimeError):
    pass


#: What a form leaves for its filler to overwrite, by kind. Read off the forms
#: on hand: 112 files, "OO학부(과)", "○○○○장 귀하", "202X. XX. XX.", "(예시)",
#: "(표준안 예시)", "<예시: 사업자 등록증>", "가칭", "【작성방법】", "제출 전 삭제".
#: One ○ is a bullet, so a circle counts only when doubled.
FORM_PLACEHOLDERS = {
    "blank_name": r"(?<![A-Za-z0-9])(?:O{2,}|X{2,})(?![A-Za-z0-9])|20(?:\dX|XX)(?![A-Za-z0-9])"
                  r"|[○〇◯]{2,}"
                  # spaced out, "O  O  O" for a name: three, as "O X" is a choice
                  r"|(?<![A-Za-z0-9])[OＯ](?:\s+[OＯ]){2,}(?![A-Za-z0-9])|[○〇◯](?:\s+[○〇◯]){2,}",
    # "2026년     월     일"; "년 월 일" with single spaces is a column heading
    # ("2026.   .   ." is the same date in dots)
    "blank_date": r"(?:20\d{0,2}\s*)?년\s{2,}월\s{2,}일|20\d{0,2}\s*\.\s+\.\s+\.",
    "example": r"[(（<〈\[][^()（）<>〈〉\[\]\n]{0,8}예시\s*[)）>〉\]:]|^\s*예시\s*[):]",
    "tentative": r"가칭",
    # only with a name in front ("OO학부(과)"): official prose says "학과(부)
    # 사정에 따라" and means it
    "choose_one": r"(?<=[가-힣A-Z○〇◯])학(?:부\s*\(과\)|과\s*\(부\))",
    "instruction": r"【작성[^】\n]*】|\[작성\s*(?:방법|요령)\]|삭제\s*후\s*제출|제출\s*(?:전|시)[^.\n]{0,20}삭제",
}

#: What form_placeholders() and verify() do not look for, said in their output:
#: a count of 0 must not read as "nothing is left to fill".
NOT_ASSESSED = [
    "blank lines (empty_after() lists them under a heading)",
    "blank cells in a row with no text at all (a table whose only text is its header)",
    "a value written after a prefix in a cell (\"-(항목) \" with nothing after it)",
    "example words a form writes as ordinary text (\"과목명\") — pass them as extra=",
    "example rows marked only by their colour",
    "whether the 목차 page numbers are the right ones — page_map() reads pages from a copy "
    "Hangul saved; nothing here lays them out",
]


def _para_runs(section: str):
    """Each hp:p of the section in order, as the list of its own runs' text.

    From the tree: text in a nested paragraph (a cell, a caption, a text box)
    belongs to that paragraph, and a memo's body to none. None if the section
    does not parse."""
    try:
        root = ET.fromstring(section.encode())
    except ET.ParseError:
        return None
    hp = "{http://www.hancom.co.kr/hwpml/2011/paragraph}"
    memo = {id(p) for f in root.iter(hp + "fieldBegin") for p in f.iter(hp + "p")}
    between = {hp + "tab": "\t", hp + "lineBreak": "\n", hp + "nbSpace": " ", hp + "fwSpace": " "}
    out = []
    for p in root.iter(hp + "p"):
        if id(p) in memo:
            continue
        runs = []
        for r in p.findall(hp + "run"):
            t = ""
            for el in r.findall(hp + "t"):
                t += el.text or ""
                for c in el:
                    t += between.get(c.tag, "") + (c.tail or "")
            runs.append(t)
        out.append(runs)
    return out


_CAPTION = re.compile(r"<hp:caption\b.*?</hp:caption>", re.S)
#: How a caption's title opens: "[표Ⅱ-3.2] …", "<표 1> …", "그림 2. …".
_TITLE = re.compile(r"[\[<〈【(]?\s*(?:표|그림|Table|Fig)", re.I)


_NUM = r"[\dⅠ-Ⅻ]+(?:\s*[-–.]\s*[\dⅠ-Ⅻ]+)*"
#: A paragraph that IS a table's title: "[표Ⅱ-4.2] 과정 …", "표 3-1. 정렬 …",
#: "Table 5-1. …" — the number closed by its bracket or a full stop.
_TITLE_PARA = re.compile(r"(?:[\[<〈【(]\s*(?:표|Table)\s*%s\s*[\]>〉】)]|(?:표|Table)\s*%s\s*[.:])(?=\s|$)"
                         % (_NUM, _NUM), re.I)
#: One that may be: "표 3은 …다" is a sentence, "[표 1]제목" a title.
_TITLE_MAYBE = re.compile(r"[\[<〈【(]?\s*(?:표|Table)\s*[\dⅠ-Ⅻ]", re.I)


def _captions(section: str) -> dict:
    """Captions of more than one paragraph, and those of them with two titles.

    Two titles is the next table's, put there by an insert anchored on the
    caption. More than one paragraph alone may be meant: a form on hand keeps
    its "* / ** / ***" notes in one."""
    multi = []
    caps = _CAPTION.findall(section)
    for c in caps:
        lines = [t for t in (" ".join(_plain(p + "</hp:p>").split())
                             for p in c.split("</hp:p>")[:-1]) if t]
        if len(lines) > 1:
            multi.append([t[:60] for t in lines])
    return {"count": len(caps), "multi_paragraph": multi,
            "two_titles": [m for m in multi if sum(bool(_TITLE.match(t)) for t in m) > 1]}


def _form_placeholders(section: str, extra=()):
    paras = _para_runs(section)
    if paras is None:
        return None
    pats = dict(FORM_PLACEHOLDERS)
    if extra:
        # spaces inside a word do not hide it: a cover says "( 교 과 목 명 )"
        pats["extra"] = "|".join(r"\s*".join(re.escape(c) for c in x if not c.isspace())
                                 for x in extra if x.strip())
    out = []
    for runs in paras:
        text = "".join(runs)
        for kind, pat in pats.items():
            for m in re.finditer(pat, text):
                at, across = 0, []
                for r in runs:
                    if at < m.end() and at + len(r) > m.start():
                        across.append(r)
                    at += len(r)
                out.append({"kind": kind, "text": m.group(0).strip(), "runs": across,
                            "where": " ".join(text.split())[:60]})
    return out


#: How much too tall _cell_need() can be: its estimate over the height Hangul
#: recorded, at the 90th percentile of 1,809 cells (check/need_accuracy.py).
OVERESTIMATE = 1.47

#: Below this a letter cannot be read (5 pt). Forms give a blank cell a 1 pt
#: shape to squeeze its row; text written there takes it (issue #35).
HAIRLINE = 500

_HP = "{http://www.hancom.co.kr/hwpml/2011/paragraph}"


def _charpr_heights(header: str) -> dict:
    """{charPr id: letter height}, 1000 = 10 pt."""
    out = {}
    for tag in re.findall(r"<hh:charPr\b[^>]*>", header):
        i, h = re.search(r'\bid="(\d+)"', tag), re.search(r'\bheight="(\d+)"', tag)
        if i and h:
            out[i.group(1)] = int(h.group(1))
    return out


def _hairline_text(section: str, header: str):
    """Text too small to read, as [{"where", "height", "text"}]; None if the
    section does not parse. Blanks do not count: there it is the form's device."""
    try:
        root = ET.fromstring(section.encode())
    except ET.ParseError:
        return None
    small = {i for i, h in _charpr_heights(header).items() if h < HAIRLINE}
    if not small:
        return []
    size = _charpr_heights(header)
    parent = {c: p for p in root.iter() for c in p}
    nth = {t: n for n, t in enumerate(root.iter(_HP + "tbl"), 1)}
    memo = {r for f in root.iter(_HP + "fieldBegin") for r in f.iter(_HP + "run")}
    out, last = [], None
    for run in root.iter(_HP + "run"):
        if run.get("charPrIDRef") not in small or run in memo:
            continue
        text = " ".join("".join("".join(t.itertext()) for t in run.findall(_HP + "t")).split())
        if not re.search(r"\w", text):
            continue
        up, para = parent.get(run), parent.get(run)
        while up is not None and up.tag != _HP + "tc":
            up = parent.get(up)
        if up is None:
            where = "본문"
        else:
            at, tbl = up.find(_HP + "cellAddr"), parent[up]
            while tbl.tag != _HP + "tbl":
                tbl = parent[tbl]
            where = f"표{nth[tbl]} 행{at.get('rowAddr')} 열{at.get('colAddr')}"
        if last is para:                       # one paragraph cut into runs
            out[-1]["text"] = (out[-1]["text"] + " " + text)[:60]
        else:
            out.append({"where": where, "height": size[run.get("charPrIDRef")], "text": text[:60]})
        last = para
    return out


def _looks(section: str, header: str):
    """{paragraph text: set of looks}, a look being the paragraph's shape and
    its text runs' character shapes, each read as what it sets — ids differ
    between two files — with the colour left out (a mark, not the form's
    look) and neighbours of the same shape taken as one. None if the section
    does not parse."""
    try:
        root = ET.fromstring(section.encode())
    except ET.ParseError:
        return None
    def norm(kind):
        out = {}
        for m in re.finditer(r"<hh:%s\b.*?</hh:%s>" % (kind, kind), header, re.S):
            i = re.search(r'\bid="(\d+)"', m.group(0)).group(1)
            out[i] = re.sub(r'\s(?:id|textColor)="[^"]*"', "", m.group(0))
        return out
    cps, pps = norm("charPr"), norm("paraPr")
    memo = {id(p) for f in root.iter(_HP + "fieldBegin") for p in f.iter(_HP + "p")}
    out = {}
    for p in root.iter(_HP + "p"):
        if id(p) in memo:
            continue
        text, seq = "", []
        for r in p.findall(_HP + "run"):
            t = "".join("".join(x.itertext()) for x in r.findall(_HP + "t"))
            text += t
            if t.strip():
                look = cps.get(r.get("charPrIDRef"), r.get("charPrIDRef"))
                if not seq or seq[-1] != look:
                    seq.append(look)
        text = " ".join(text.split())
        if text:
            out.setdefault(text, set()).add((pps.get(p.get("paraPrIDRef")), tuple(seq)))
    return out


def _page_box(section: str, at: int = 0):
    """(paper height, top, bottom, header, footer) of the page the first secPr
    from `at` sets, in HWPUNIT; None without one. A "NARROWLY" page is the
    paper turned on its side: its height is the width written there."""
    page = re.search(r"<hp:pagePr\b[^>]*>", section[at:])
    marg = re.search(r"<hp:margin\b[^>]*/>", section[at + page.start():]) if page else None
    if not marg:
        return None
    side = "width" if 'landscape="NARROWLY"' in page.group(0) else "height"
    m = dict(re.findall(r'\b(top|bottom|header|footer)="(\d+)"', marg.group(0)))
    return (int(re.search(r'\b%s="(\d+)"' % side, page.group(0)).group(1)),
            *(int(m.get(k, 0)) for k in ("top", "bottom", "header", "footer")))


def _lines(para: str):
    """[(top, height, gap below)] of a paragraph's own lines as Hangul laid
    them out; [] when it carries no record. Its record is the LAST one in it:
    tables and text boxes inside bring their own before it."""
    if not para.endswith(_LINESEG_END):
        return []
    return [tuple(int(v) for v in m) for m in re.findall(
        r'<hp:lineseg\b[^>]*?\bvertpos="(-?\d+)" vertsize="(\d+)"[^>]*?\bspacing="(-?\d+)"',
        para[para.rindex("<hp:linesegarray>"):])]


def _tables_in(block: str):
    """The tables a body paragraph holds — not those inside its text boxes."""
    boxes = _top_spans(block, "<hp:drawText ", "</hp:drawText>")
    return [(a, b) for a, b in _top_spans(block, "<hp:tbl ", "</hp:tbl>")
            if not any(x < a < y for x, y in boxes)]


def _recorded_rows(tbl: str, need=None):
    """(row heights, blank room at the foot of the last row) of a table Hangul
    laid out.

    hp:sz cannot be read for this: of a table running over a page Hangul
    writes there the part on its first page. A cell cut by a page starts its
    lines over at the top, so each piece is added up.

    `need(cell)`, when given, answers for a cell whose paragraphs carry no
    record (written here since Hangul saved it); the rows are then marked
    estimated: (rows, foot, estimated)."""
    head = tbl[:tbl.index("<hp:tr>")]
    m = re.search(r'<hp:inMargin\b[^>]*\btop="(\d+)" bottom="(\d+)"', head)
    pad0 = int(m.group(1)) + int(m.group(2)) if m else 0
    trs = _top_spans(tbl, "<hp:tr>", "</hp:tr>")
    rows, wide, foot, estimated = [0] * len(trs), [], 0, False
    for k, (a, b) in enumerate(trs):
        for x, y in _top_spans(tbl[a:b], "<hp:tc ", "</hp:tc>"):
            tc = tbl[a:b][x:y]
            r, _, span, _, h = Hwpx._geom(tc)
            pad = pad0
            if 'hasMargin="1"' in tc[:tc.index(">")]:
                cm = re.findall(r'<hp:cellMargin\b[^>]*\btop="(\d+)" bottom="(\d+)"', tc)[-1]
                pad = int(cm[0]) + int(cm[1])
            whole = piece = 0
            top = None
            for p, q in _top_spans(tc, "<hp:p ", "</hp:p>"):
                for v, size, _gap in _lines(tc[p:q]):
                    if top is not None and v < top - 100:
                        whole, piece = whole + piece, 0
                    piece, top = max(piece, v + size), v
            paras = _top_spans(tc, "<hp:p ", "</hp:p>")
            if need and any(not tc[p:q].endswith(_LINESEG_END) for p, q in paras):
                cell_need, guessed = need(tc), True
            else:
                cell_need, guessed = whole + piece + pad, False
            estimated = estimated or guessed
            if span == 1 and r < len(rows):
                rows[r] = max(rows[r], h, cell_need)
            elif span > 1:
                wide.append((span, r, h))
            if k == len(trs) - 1:
                foot = max(foot, cell_need)
    for span, r, h in sorted(wide):
        last = min(r + span, len(rows)) - 1
        rows[last] += max(0, h - sum(rows[r:r + span]))
    foot = max(0, rows[-1] - foot) if rows else 0
    return (rows, foot, estimated) if need else (rows, foot)


def _append_id(header_part: str, kind: str, pending=()) -> int:
    """The id a new `kind` entry must carry: its list's first id plus its
    position. Hangul looks entries up by position (a paraPr given id 60 at
    position 51 was not applied), so the next free number is not enough when
    the ids do not already follow their order — that raises instead."""
    ids = [int(x) for x in re.findall(r'<hh:%s\b[^>]*?\bid="(\d+)"' % kind, header_part)]
    ids += [int(p) for p in pending]
    if not ids:
        return 0
    if ids != list(range(ids[0], ids[0] + len(ids))):
        raise HwpxError(f"this file's {kind} ids do not follow their order; Hangul looks entries "
                        "up by position, so a new one cannot be added safely")
    return ids[0] + len(ids)


def _plain(xml: str) -> str:
    """The text of an XML fragment as a reader sees it: memo bodies (the
    fieldBegin subtrees) left out, one line per paragraph, entities decoded."""
    xml = re.sub(r"<hp:fieldBegin\b.*?</hp:fieldBegin>", "", xml, flags=re.S)
    lines = []
    for part in re.split(r"</hp:p>", xml):
        t = "".join(re.findall(r"<hp:t(?:\s[^>]*)?>(.*?)</hp:t>", part, re.S))
        t = re.sub(r"<[^>]+>", "", t)
        if t or lines:
            lines.append(html.unescape(t))
    return "\n".join(lines).strip("\n")


def _esc(s: str) -> str:
    return s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


class Hwpx:
    def __init__(self, path):
        self.src = Path(path)
        with zipfile.ZipFile(self.src) as z:
            names = set(z.namelist())
            for part in (SECTION, HEADER):
                if part not in names:
                    raise HwpxError(f"{self.src.name}: {part} missing — not a .hwpx?")
            self.section = z.read(SECTION).decode("utf-8")
            self.header = z.read(HEADER).decode("utf-8")
            self.hpf = z.read(HPF).decode("utf-8") if HPF in names else None
            self._names = names
        self._new_bins: list[tuple[str, Path]] = []   # (item id, png) added this session
        self._clones: dict[tuple[str, str], str] = {}
        self._new_charpr: list[str] = []
        self._new_parapr: list[str] = []   # paraPr clones, merged at save()
        self._marked: set[str] = set()  # charPr ids this session created
        self._fills: dict = {}          # (borderFill id, colour) → its shaded copy
        self._dropped = 0               # paragraphs whose line cache an edit removed

    # ------------------------------------------------------------------ colour

    def color_usage(self) -> dict[str, dict]:
        """Which text colours the document ACTUALLY uses, with volume.

        Check this before choosing a colour to mark edits with. Reusing a colour
        the document already carries does not merely blur the distinction: if the
        charPr you clone is already that colour, the clone is a no-op and Hangul
        merges your run into the neighbouring original on its next save, after
        which the two cannot be told apart.
        """
        by_id = {}
        for blk in re.findall(r"<hh:charPr\b.*?</hh:charPr>", self.header, re.S):
            pid = re.match(r'<hh:charPr\b[^>]*?id="(\d+)"', blk).group(1)
            m = re.search(r'<hh:charPr\b[^>]*?textColor="([^"]*)"', blk)
            by_id[pid] = (m.group(1).upper() if m else "?")
        out: dict[str, dict] = {}
        for cp, t in re.findall(
            r'<hp:run charPrIDRef="(\d+)"><hp:t>(.*?)</hp:t></hp:run>', self.section, re.S
        ):
            c = by_id.get(cp, "?")
            e = out.setdefault(c, {"runs": 0, "chars": 0})
            e["runs"] += 1
            e["chars"] += len(t)
        return dict(sorted(out.items(), key=lambda kv: -kv[1]["chars"]))

    def pick_unused_color(self, candidates=None) -> str:
        used = set(self.color_usage())
        for c in candidates or CANDIDATE_COLORS:
            if c.upper() not in used:
                return c
        raise HwpxError("every candidate colour is already used; pass your own")

    def clone_charpr(self, src_id, text_color) -> str:
        """Clone a charPr, changing only textColor. Returns the new id.

        Keeps the surrounding size/face, so marked text differs from its
        neighbours in colour alone.
        """
        key = (str(src_id), text_color.upper())
        if key in self._clones:
            return self._clones[key]
        # Clones join the header only at save(), so look at the pending ones
        # too: a row added in colour is the template for the next row.
        m = re.search(r'<hh:charPr\b[^>]*?\bid="%s".*?</hh:charPr>' % re.escape(str(src_id)),
                      self.header + "".join(self._new_charpr), re.S)
        if not m:
            raise HwpxError(f"charPr id={src_id} not found")
        blk = m.group(0)
        if str(src_id) in self._marked and f'textColor="{text_color}"'.upper() in \
                blk[:blk.index(">")].upper():
            return str(src_id)          # already our copy in this colour
        open_tag = re.match(r"<hh:charPr\b[^>]*>", blk).group(0)
        new_id = str(self._next_charpr_id())
        nt = re.sub(r'\bid="\d+"', f'id="{new_id}"', open_tag, count=1)
        if "textColor=" in nt:
            nt = re.sub(r'\btextColor="[^"]*"', f'textColor="{text_color}"', nt, count=1)
        else:
            nt = nt[:-1] + f' textColor="{text_color}">'
        self._new_charpr.append(nt + blk[len(open_tag):])
        self._clones[key] = new_id
        self._marked.add(new_id)
        return new_id

    def clone_parapr(self, src_id, left_mm=None, first_mm=None, right_mm=None,
                     prev_pt=None, next_pt=None, align=None, heading=None) -> str:
        """Clone a paraPr, changing only what is given. Returns the new id.

        For a paragraph shape the form does not have — a hanging indent, most
        often. `left_mm`/`first_mm` mean what they mean in hwpx_build: the first
        line starts at left + first, the lines after it at left (Word's
        convention), translated to Hangul's, where a negative intent pushes the
        lines after the first further in. Each margin is written in hp:case and
        twice over in hp:default, as Hangul writes them. `align` is "LEFT",
        "JUSTIFY", …; `heading="NONE"` drops an automatic bullet or number
        (the copy keeps its source's otherwise). Use the id with
        insert_paragraph_after().
        """
        hay = self.header + "".join(self._new_parapr)
        m = re.search(r'<hh:paraPr\b[^>]*?\bid="%s".*?</hh:paraPr>' % re.escape(str(src_id)), hay, re.S)
        if not m:
            raise HwpxError(f"paraPr id={src_id} not found")
        blk = m.group(0)
        cs = re.search(r"<hp:case\b.*?</hp:case>", blk, re.S) or re.search(r"<hh:margin>.*?</hh:margin>", blk, re.S)
        cur = {k: int(v) for k, v in re.findall(r'<hc:(intent|left|right|prev|next) value="(-?\d+)"', cs.group(0))}
        if left_mm is not None or first_mm is not None:
            first = first_mm if first_mm is not None else cur["intent"] / MM
            left = left_mm if left_mm is not None else cur["left"] / MM - min(cur["intent"] / MM, 0)
            cur["intent"], cur["left"] = round(first * MM), round((left + min(first, 0)) * MM)
        if right_mm is not None:
            cur["right"] = round(right_mm * MM)
        if prev_pt is not None:
            cur["prev"] = round(prev_pt * 100)
        if next_pt is not None:
            cur["next"] = round(next_pt * 100)
        branch = iter((1, 2))                  # hp:case, then hp:default

        def margins(mm):
            k = next(branch, 2)
            return re.sub(r'<hc:(intent|left|right|prev|next) value="-?\d+"',
                          lambda t: f'<hc:{t.group(1)} value="{cur[t.group(1)] * k}"', mm.group(0))
        blk = re.sub(r"<hh:margin>.*?</hh:margin>", margins, blk, flags=re.S)
        if align:
            blk = re.sub(r'(<hh:align\b[^>]*\bhorizontal=")\w+', r"\g<1>" + align, blk, count=1)
        if heading == "NONE":
            blk = re.sub(r'<hh:heading type="\w+" idRef="\d+"', '<hh:heading type="NONE" idRef="0"', blk, count=1)
        new = _append_id(hay, "paraPr")
        self._new_parapr.append(re.sub(r'\bid="\d+"', f'id="{new}"', blk, count=1))
        return str(new)

    def _next_charpr_id(self) -> int:
        return _append_id(self.header + "".join(self._new_charpr), "charPr")

    # ----------------------------------------------------------------- locate

    def _span(self, open_tok, close_tok, pos):
        """(start, end) of the INNERMOST `open_tok`…`close_tok` around `pos`.

        Every container in OWPML nests — a table cell holds paragraphs, a
        paragraph can hold a table, and a cell can hold another table. So a
        non-greedy regex cannot find any of their boundaries, and the
        OUTERMOST match is the wrong one: it makes a paragraph that holds a
        table swallow the whole table. This scans depth both ways.
        """
        s, depth, i = self.section, 0, pos
        while True:
            po, pc = s.rfind(open_tok, 0, i), s.rfind(close_tok, 0, i)
            if po < 0:
                raise HwpxError(f"no enclosing {open_tok.strip('<> ')}")
            if pc > po:
                depth += 1
                i = pc
            elif depth == 0:
                a = po
                break
            else:
                depth -= 1
                i = po
        depth, j = 0, a
        while True:
            no, nc = s.find(open_tok, j + 1), s.find(close_tok, j + 1)
            if nc < 0:
                raise HwpxError(f"unterminated {open_tok.strip('<> ')}")
            if 0 <= no < nc:
                depth += 1
                j = no
            elif depth == 0:
                return a, nc + len(close_tok)
            else:
                depth -= 1
                j = nc

    def _para_span(self, pos):
        """(start, end) of the INNERMOST hp:p containing `pos`."""
        return self._span("<hp:p ", "</hp:p>", pos)

    def _touch(self, pos):
        """Drop the line cache of the innermost paragraph around `pos`. Every
        edit that changes an existing paragraph calls this: found afterwards by
        its text or colour, an edit in the original colour was missed, and a
        stale cache is what makes Hangul refuse the file (rule 1)."""
        a, b = self._para_span(pos)
        new = _drop_lineseg(self.section[a:b])
        if len(new) != b - a:
            self.section = self.section[:a] + new + self.section[b:]
            self._dropped += 1

    def _find(self, needle, occurrence=0):
        """Position of the `occurrence`-th `needle` in the section's text.

        The section holds text escaped, so "R&D" is "R&amp;D" there; the
        needle is looked for in that form, as the reader typed it."""
        xn, pos = _esc(needle), -1
        # Memo bodies are not the document: a reviewer's note quoting the very
        # phrase it marks would otherwise be found first, and the edit land in
        # the note.
        memos = [(m.start(), m.end()) for m in
                 re.finditer(r"<hp:fieldBegin\b.*?</hp:fieldBegin>", self.section, re.S)]
        k = 0
        while k <= occurrence:
            pos = self.section.find(xn, pos + 1)
            if pos < 0:
                raise HwpxError(f"{needle!r} not found" + (f" (occurrence {occurrence})" if k else "")
                                + " — it may straddle two runs; see runs_in()")
            if not any(a <= pos < b for a, b in memos):
                k += 1
        return pos

    def runs_in(self, needle, occurrence=0):
        """The (charPrIDRef, text) runs of the paragraph holding `needle`.

        Use it to pick the charPr to clone, and to see where a run boundary
        falls — an anchor that straddles two runs cannot be matched as one
        string.
        """
        a, b = self._para_span(self._find(needle, occurrence))
        # A memo sits inside a run, with runs of its own in its body: take the
        # memo bodies out first, then each run's text. Text as the reader sees
        # it ("R&D", not "R&amp;D"), which is also what split_run() takes.
        para = _own(self.section[a:b])
        return [(cp, html.unescape(re.sub(r"<[^>]+>", "", "".join(
                    re.findall(r"<hp:t(?:\s[^>]*)?>(.*?)</hp:t>", body or "", re.S)))))
                for cp, body in re.findall(
                    r'<hp:run charPrIDRef="(\d+)"(?:\s[^>]*)?(?:/>|>(.*?)</hp:run>)', para, re.S)]

    # ------------------------------------------------------------------ edits

    def append_run(self, needle, text, color=None, occurrence=0):
        """Add a run after the last run of the paragraph holding `needle`.

        The original runs are untouched, so the addition stays separable.
        """
        a, b = self._para_span(self._find(needle, occurrence))
        blk = self.section[a:b]
        # The paragraph's own runs only: a memo's body has runs of its own.
        cps = re.findall(r'<hp:run charPrIDRef="(\d+)">', _own(blk))
        if not cps:
            raise HwpxError(f"no run in the paragraph holding {needle!r}")
        cp = self.clone_charpr(cps[-1], color) if color else cps[-1]
        cut = blk.rindex("</hp:run>") + len("</hp:run>")
        run = _RUN.format(cp=cp, t=_esc(text))
        self.section = self.section[:a] + blk[:cut] + run + blk[cut:] + self.section[b:]
        self._touch(a + 6)
        return self

    def _hits(self, needle, start=0, end=None):
        """Every position of `needle` in [start, end), memo bodies left out."""
        xn, end = _esc(needle), len(self.section) if end is None else end
        memos = [(m.start(), m.end()) for m in
                 re.finditer(r"<hp:fieldBegin\b.*?</hp:fieldBegin>", self.section, re.S)]
        out, i = [], self.section.find(xn, start, end)
        while i >= 0:
            if not any(x <= i < y for x, y in memos):
                out.append(i)
            i = self.section.find(xn, i + len(xn), end)
        return out

    def _locate(self, needle, occurrence=None, within=None, within_occurrence=None):
        """Position of `needle`, for the tools that cut, insert or replace.

        `occurrence=None` means the needle must be there ONCE. On a form a
        heading's text is in the 목차 too, and " (예시)" is in every caption
        and in the 【작성방법】 boxes, so counting to the right one is
        knowable only by trying — three edits landed elsewhere that way, one
        a table put into the table of contents. An ambiguous needle raises
        and lists where each one is; pass `occurrence=` to pick one, or
        `within=` to look only inside the body-level block holding THAT
        needle (the caption of the table that holds "생물빅데이터통계").
        """
        a, b = 0, len(self.section)
        if within is not None:
            a, b = self._block_span(self._locate(within, within_occurrence))
        hits = self._hits(needle, a, b)
        where = f" inside the block holding {within!r}" if within is not None else ""
        if not hits:
            raise HwpxError(f"{needle!r} not found{where} — it may straddle two runs; "
                            "see runs_in()")
        if occurrence is None:
            if len(hits) == 1:
                return hits[0]
            lines = []
            for k, h in enumerate(hits[:8]):
                x, y = self._block_span(h)
                blk = self.section[x:y]
                toc = "  ← 목차로 보임" if re.search(r'<hp:tab\b[^>]*\bleader="[1-9]', _own(blk)) else ""
                text = " ".join(_plain(blk).split())[:50]
                lines.append(f"  occurrence={k}: {text}{toc}")
            if len(hits) > 8:
                lines.append(f"  … and {len(hits) - 8} more")
            raise HwpxError(f"{needle!r} occurs {len(hits)} times{where}; pass occurrence= "
                            "or within= to say which:\n" + "\n".join(lines))
        if not 0 <= occurrence < len(hits):
            raise HwpxError(f"{needle!r} occurs {len(hits)} times{where}; "
                            f"no occurrence {occurrence}")
        return hits[occurrence]

    def replace_text(self, needle, new, occurrence=None, within=None, within_occurrence=None,
                     color=None):
        """Replace `needle` with `new` inside the one run that holds it.

        The run keeps its look, its colour too: a form's "OO" is often a blue
        run of its own, and "자연과학" put in its place is blue as well.
        `color="#000000"` puts the new text in that colour (the run is split
        when the needle is only part of it). For a form's own words — "(예시)" in a table
        caption, "OO학부(과)" on the cover. `new=""` removes the needle. A
        needle that straddles two runs raises; runs_in() shows the boundary.

        A needle found more than once raises with the list of where (see
        `_locate`); `within=` scopes the search to the body-level block holding
        THAT needle — `replace_text("(예시)", "", within="생물빅데이터통계")`
        takes the caption of the table that holds that text, whatever its
        number in the file. A caption is often three runs (the title, a space,
        "(예시)"), so the needle is "(예시)", not " (예시)".
        """
        xn = _esc(needle)
        pos = self._locate(needle, occurrence, within, within_occurrence)
        ts = self.section.rfind("<hp:t", 0, pos)
        te = self.section.find("</hp:t>", pos)
        if self.section.rfind("</hp:t>", 0, pos) > ts or pos + len(xn) > te:
            raise HwpxError(f"{needle!r} is not inside one run's text; see runs_in()")
        end = pos + len(xn)
        if color and new:
            rs = self.section.rfind("<hp:run ", 0, pos)
            tag = self.section[rs:self.section.index(">", rs) + 1]
            cp = re.search(r'charPrIDRef="(\d+)"', tag).group(1)
            if (self._charpr_color(cp) or "").upper() != color.upper():
                # Cut the run at the needle: the text before and after keeps
                # its own charPr, and a half left with no text is dropped.
                before = self.section[rs:pos] + "</hp:t></hp:run>"
                after = tag + "<hp:t>" + self.section[end:]
                if re.fullmatch(r"<hp:run [^>]*><hp:t></hp:t></hp:run>", before):
                    before = ""
                after = re.sub(r"^<hp:run [^>]*><hp:t></hp:t></hp:run>", "", after)
                mid = _RUN.format(cp=self.clone_charpr(cp, color), t=_esc(new))
                self.section = self.section[:rs] + before + mid + after
                self._touch(rs + len(before) + 1)
                return self
        self.section = self.section[:pos] + _esc(new) + self.section[end:]
        self._touch(pos)
        return self

    # ------------------------------------------------------------- pages

    def _sections(self):
        """[(name, xml)] of every section in order, section0 as edited here."""
        with zipfile.ZipFile(self.src) as z:
            names = sorted((n for n in z.namelist() if re.fullmatch(r"Contents/section\d+\.xml", n)),
                           key=lambda n: int(re.search(r"\d+", n.rsplit("/", 1)[1]).group()))
            return [(n, self.section if n == SECTION else z.read(n).decode("utf-8")) for n in names]

    def page_map(self):
        """Which page each paragraph is on, read from the line records Hangul
        saved (#34). Nothing here lays out a page: a file Hangul did not save
        last — built here, or edited here — has no records to read, and this
        raises rather than answer.

        Returns {"source": "linesegarray", "pages", "pages_between", "blocks",
        "by_page", "unsure", "restarts"}. `blocks` holds each body paragraph
        with text: {"section", "page", "number", "between", "text"} — `page`
        counts sheets from 1, `number` is the page number printed on it (it
        restarts where the file says so). Where the records do not settle a
        page — a table running over pages whose last page cannot be told
        from the next paragraph — `page` and `number` are None from there on,
        `between` is [lowest, highest] and `unsure` says why. `pages` is None
        then too. Never fill a 목차 from a None.
        """
        blocks, unsure, restarts, hidden = [], [], [], set()
        lo = hi = 0
        for k, (name, sec) in enumerate(self._sections()):
            if sec.count("<hp:p ") != sec.count("<hp:linesegarray>"):
                raise HwpxError(
                    f"{name}: {sec.count('<hp:p ') - sec.count('<hp:linesegarray>')} of "
                    f"{sec.count('<hp:p ')} paragraphs carry no line record — this file was not "
                    "saved by Hangul after its last edit, so its pages cannot be read here. "
                    "Open and save it in Hangul, then read the saved copy")
            if re.search(r'<hp:colPr\b[^>]*\bcolCount="(?!1")\d+"', sec):
                raise HwpxError(f"{name}: text in more than one column; pages are not read here")
            box = _page_box(sec)
            if not box:
                raise HwpxError(f"{name}: no page size (hp:pagePr with hp:margin)")
            H = box[0] - sum(box[1:])
            start = re.search(r'<hp:startNum\b[^>]*>', sec)
            lo, hi = lo + 1, hi + 1                  # a section starts a page
            if k and start and 'pageStartsOn="BOTH"' not in start.group(0):
                hi += 1
                unsure.append({"text": name, "why": "the section starts on an odd or even "
                               "page; whether a blank page is put before it is not read here",
                               "between": [lo, hi]})
            if start and re.search(r'\bpage="(\d+)"', start.group(0)).group(1) != "0":
                restarts.append({"page": [lo, hi], "number": int(
                    re.search(r'\bpage="(\d+)"', start.group(0)).group(1))})
            spans = _top_spans(sec, "<hp:p ", "</hp:p>")
            paras = [sec[a:b] for a, b in spans]
            lines = [_lines(p) for p in paras]
            brk = [' pageBreak="1"' in p[:p.index(">")] for p in paras]
            end, c_lo, c_hi, moved = None, 0, 0, None
            for i, p in enumerate(paras):
                v = lines[i]
                if end is not None:
                    drop = bool(v) and v[0][0] < end - 100
                    if moved and (brk[i] or (drop and v[0][0] < moved)):
                        hi += 1
                        unsure.append({"text": " ".join(_plain(paras[i - 1]).split())[:40] or name,
                                       "why": "a table too tall for the room left on its page "
                                       "moved to the next one; where the text after it went is "
                                       "not in the records", "between": [lo, hi]})
                    moved = None
                    if brk[i]:
                        lo, hi = lo + 1 + c_lo, hi + 1 + c_hi
                    elif drop:
                        lo, hi = lo + max(1, c_lo), hi + max(1, c_hi)
                    else:
                        lo, hi = lo + c_lo, hi + c_hi
                c_lo = c_hi = 0
                if "<hp:newNum " in p:
                    for m in re.finditer(r'<hp:newNum\b[^>]*\bnum="(\d+)"[^>]*numType="PAGE"', p):
                        restarts.append({"page": [lo, hi], "number": int(m.group(1))})
                if re.search(r'<hp:pageHiding\b[^>]*hidePageNum="1"', p) and lo == hi:
                    hidden.add(lo)
                text = " ".join(_plain(p).split())
                if text:
                    blocks.append({"section": k, "between": [lo, hi], "text": text[:60]})
                for q, r in zip(v, v[1:]):            # a paragraph running over a page
                    if r[0] < q[0] - 100:
                        lo, hi = lo + 1, hi + 1
                for x, y in _tables_in(p):
                    t = p[x:y]
                    head = t[:t.index("<hp:tr>")]
                    if 'treatAsChar="1"' in re.search(r"<hp:pos\b[^>]*>", head).group(0):
                        continue                      # one letter: it cannot split
                    h = int(re.search(r'<hp:sz\b[^>]*\bheight="(\d+)"', head).group(1))
                    rows, foot = _recorded_rows(t)
                    # Of a table running over a page Hangul keeps in hp:sz the
                    # part on its first page; the rows hold all of it. A rest
                    # inside the last row's blank foot is no page: the cut
                    # fell below every line.
                    rest = sum(rows) - h
                    if rest <= max(300, foot):
                        top = v[0][0] if v else 0
                        if top + h > H + 300 and 'vertRelTo="PARA"' in head:
                            moved = h
                        continue
                    nxt = i + 1 < len(paras) and not brk[i + 1] and lines[i + 1]
                    if nxt:
                        n_lo = n_hi = 1 + max(0, math.ceil((rest - lines[i + 1][0][0] - 50) / H))
                    else:
                        hdr = rows[0] if 'repeatHeader="1"' in head and re.search(
                            r'<hp:tc\b[^>]*\bheader="1"', t[:t.index("</hp:tr>")]) else 0
                        loss = max(rows) if 'pageBreak="TABLE"' in head else 3000
                        n_lo = max(1, math.ceil((rest - 50) / H))
                        n_hi = max(n_lo, math.ceil((rest + n_lo * (hdr + loss)) / H))
                        if n_hi > n_lo:
                            unsure.append({"text": text[:40] or "(a table)", "why":
                                           f"a table runs {rest / MM:.0f} mm onto the next pages "
                                           f"({H / MM:.0f} mm each) and nothing after it on the "
                                           "same page says where it ended", "between": [lo + n_lo, lo + n_hi]})
                    c_lo, c_hi = max(c_lo, n_lo), max(c_hi, n_hi)
                if v:
                    end = v[-1][0] + v[-1][1] + max(0, v[-1][2])
            lo, hi = lo + c_lo, hi + c_hi
        restarts.sort(key=lambda r: r["page"][0])

        def number(b):
            before = [r for r in restarts if r["page"][1] <= b[0]]
            straddle = [r for r in restarts if r["page"][0] <= b[1] and r["page"][1] > b[0]]
            if b[0] != b[1] or straddle:
                return None
            if not before:
                return b[0]
            r = before[-1]
            return None if r["page"][0] != r["page"][1] else r["number"] + b[0] - r["page"][0]
        for b in blocks:
            b["page"] = b["between"][0] if b["between"][0] == b["between"][1] else None
            b["number"] = number(b["between"])
        by_page = []
        for b in blocks:
            if b["page"] is not None and (not by_page or by_page[-1]["page"] != b["page"]):
                by_page.append({"page": b["page"], "number": b["number"],
                                "hidden": b["page"] in hidden, "first": b["text"]})
        return {"source": "linesegarray", "pages": lo if lo == hi else None,
                "pages_between": [lo, hi], "blocks": blocks, "by_page": by_page,
                "unsure": unsure, "restarts": restarts}

    def _layout(self):
        """Three things a page shows that no structural check does (#36),
        each with the table's first words, its height and the room it has.
        Heights are read from Hangul's line records where a cell has them and
        estimated from letter counts where it does not (a cell written here):
        `estimated` says which."""
        hb = _builder()
        out = {"pinned_past_page": [], "cannot_split": []}
        for n, (ta, tb) in enumerate(self._tables(), 1):
            here = self.section[:ta]
            if here.rfind("<hp:tc ") > here.rfind("</hp:tc>"):
                continue                          # a table in a cell flows with it
            t = self.section[ta:tb]
            head = t[:t.index("<hp:tr>")]
            im = re.search(r'<hp:inMargin left="(\d+)" right="(\d+)" top="(\d+)" bottom="(\d+)"', head)
            tmarg = tuple(int(x) for x in im.groups()) if im else (510, 510, 141, 141)
            rows, _, guessed = _recorded_rows(t, lambda tc: self._cell_need(tc, tmarg, hb))
            sz = int(re.search(r'<hp:sz\b[^>]*\bheight="(\d+)"', head).group(1))
            height = max(sum(rows), sz)
            # The estimate runs high: against 1,809 cells Hangul laid out it
            # was right at the median and 1.47 times too tall at the 90th
            # percentile. `low` takes that off the estimated cells.
            low = height if not guessed else max(sz, sum(_recorded_rows(
                t, lambda tc: self._cell_need(tc, tmarg, hb) / OVERESTIMATE)[0]))
            pos = re.search(r"<hp:pos\b[^>]*>", head).group(0)
            box = _page_box(self.section, self.section.rfind("<hp:secPr", 0, ta)
                            if "<hp:secPr" in here else 0)
            if not box:
                continue
            paper, top_m, bottom_m, head_m, foot_m = box
            body = paper - top_m - bottom_m - head_m - foot_m
            words = " ".join(_plain(t).split())[:40]
            rel = re.search(r'vertRelTo="(\w+)"', pos).group(1)
            if 'treatAsChar="1"' not in pos and rel in ("PAPER", "PAGE"):
                off = int(re.search(r'vertOffset="(-?\d+)"', pos).group(1))
                align = re.search(r'vertAlign="(\w+)"', pos).group(1)
                area, start = (paper, 0) if rel == "PAPER" else (body, top_m + head_m)
                top = start + (off if align == "TOP" else area - height - off if align == "BOTTOM"
                               else (area - height) / 2 + off)
                room = paper - bottom_m - foot_m - top
                if height - room > 5 * MM:
                    out["pinned_past_page"].append({
                        "table": n, "text": words, "height_mm": round(height / MM, 1),
                        "room_mm": round(room / MM, 1), "over_mm": round((height - room) / MM, 1),
                        "estimated": guessed, "height_mm_low": round(low / MM, 1),
                        "certain": low - room > 5 * MM,
                        "why": f"placed on the {'paper' if rel == 'PAPER' else 'page'}, not in the "
                               "text: it cannot move on to the next page, and what does not fit "
                               "runs into the margin or off the sheet"})
            elif 'treatAsChar="1"' in pos or 'pageBreak="NONE"' in head:
                if height - body > 5 * MM:
                    out["cannot_split"].append({
                        "table": n, "text": words, "height_mm": round(height / MM, 1),
                        "room_mm": round(body / MM, 1), "over_mm": round((height - body) / MM, 1),
                        "estimated": guessed, "height_mm_low": round(low / MM, 1),
                        "certain": low - body > 5 * MM,
                        "why": "set to be treated as one letter" if 'treatAsChar="1"' in pos
                               else "set not to split across pages"})
        return out

    # ------------------------------------------- what a form leaves to fill

    def _memo_spans(self):
        return [(m.start(), m.end()) for m in
                re.finditer(r"<hp:fieldBegin\b.*?</hp:fieldBegin>", self.section, re.S)]

    def _tables(self):
        """(start, end) of every table, nested ones too, outside memos, in
        the order they open. One pass: a form of 18,000 paragraphs holds
        thousands of tables, and finding each one's end from its start
        scanned the section once per table."""
        memos, out, stack = self._memo_spans(), [], []
        for m in re.finditer(r"<hp:tbl |</hp:tbl>", self.section):
            if m.group(0) != "</hp:tbl>":
                stack.append(len(out))
                out.append([m.start(), None])
            elif stack:
                out[stack.pop()][1] = m.end()
        return [tuple(x) for x in out if x[1] is not None
                and not any(a <= x[0] < b for a, b in memos)]

    def _text_index(self):
        """What _label_needle() counts in: the text nodes alone, joined, with
        where each starts in the section and in the join, and the rest of the
        section — the tags — to tell when a needle could be found there too."""
        import bisect
        raw, joined, tags, last, at = [], [], [], 0, 0
        for m in re.finditer(r"(<hp:t(?:\s[^>]*)?>)([^<]*)", self.section):
            raw.append(m.start(2))
            joined.append(at)
            at += len(m.group(2)) + 1
            tags.append(self.section[last:m.start(2)])
            last = m.end(2)
        tags.append(self.section[last:])
        text = "\x00".join(m.group(1) for m in re.finditer(r"<hp:t(?:\s[^>]*)?>([^<]*)", self.section))
        tags = "".join(tags)
        # Kept small: an attribute in Hangul made the whole 14 MB of tags a
        # wide string, and looking in it once per label cost a minute.
        return {"raw": raw, "joined": joined, "text": text,
                "tags_ascii": tags.encode("ascii", "ignore").decode(),
                "tags_wide": "\x00".join(re.findall(r'[^<>"]*[^\x00-\x7f][^<>"]*', tags)),
                "memos": self._memo_spans(), "bisect": bisect.bisect_right}

    def _label_needle(self, cell_at, text, ix):
        """(needle, occurrence) that fill_cell() resolves to the label cell
        spanning `cell_at`: the label's first line, if one run holds it."""
        line = next((ln.strip() for ln in text.split("\n") if ln.strip()), "")
        xn = _esc(line)
        at = self.section.find(xn, cell_at[0], cell_at[1]) if line else -1
        if at < 0:
            return None, None
        # Could it be in a tag too? An ASCII needle is looked for in the tags
        # with their wide letters dropped (a false yes only costs time), a
        # wide one in the runs of the tags that hold wide letters.
        if '"' in xn or xn in (ix["tags_ascii"] if xn.isascii() else ix["tags_wide"]):
            # where it can only be counted in the whole section: rare
            k = self.section.count(xn, 0, at)
        else:
            # Counting in the whole section from the top, once per label, took
            # 35 s on a form of 2,500 labels; the text nodes are a fraction of it.
            i = ix["bisect"](ix["raw"], at) - 1
            k = ix["text"].count(xn, 0, ix["joined"][i] + at - ix["raw"][i])
        k -= sum(self.section.count(xn, a, min(b, at)) for a, b in ix["memos"] if a < at)
        return line, k

    def cells(self, needle_in_table=None, occurrence=0):
        """The cells of the table holding `needle_in_table` — of every table
        when None — as [{"table", "row", "col", "rowspan", "colspan", "text",
        "blank"}]. `row`/`col` are the cell's own address (its hp:cellAddr),
        which is what fill_cell(col=) and fill_table_row() take; `table`
        counts from 1 in document order, nested tables included. `text` is the
        cell's own, without a table inside it."""
        return [{k: v for k, v in c.items() if not k.startswith("_")}
                for c in self._cells(needle_in_table, occurrence)]

    def _cells(self, needle_in_table=None, occurrence=0):
        every = self._tables()
        spans = every
        if needle_in_table is not None:
            spans = [self._span("<hp:tbl ", "</hp:tbl>", self._find(needle_in_table, occurrence))]
        number = {sp: n for n, sp in enumerate(every, 1)}
        out = []
        for ta, tb in spans:
            t = self.section[ta:tb]
            for ra, rb in _top_spans(t, "<hp:tr>", "</hp:tr>"):
                row = t[ra:rb]
                for x, y in _top_spans(row, "<hp:tc ", "</hp:tc>"):
                    tc = row[x:y]
                    r, c, rs, cs, _ = self._geom(tc)
                    own = tc
                    for a, b in reversed(_top_spans(tc, "<hp:tbl ", "</hp:tbl>")):
                        own = own[:a] + own[b:]
                    text = _plain(own).strip()
                    out.append({"table": number[(ta, tb)], "row": r, "col": c,
                                "rowspan": rs, "colspan": cs, "text": text,
                                "blank": not text and "<hp:pic " not in tc and "<hp:tbl " not in tc,
                                "_tr": ta + ra, "_at": (ta + ra + x, ta + ra + y)})
        return out

    def _blank_cells(self, labels=True):
        """Blank cells in a row that has text: what a form leaves to fill in
        a table. The label is the nearest text cell to the left (else to the
        right) in the same row, with the needle and occurrence that bring
        fill_cell() to that row."""
        out, rows = [], {}
        ix = self._text_index() if labels else None
        for c in self._cells():
            rows.setdefault((c["table"], c["_tr"]), []).append(c)
        for (tn, tr), row in rows.items():
            texts = [c for c in row if c["text"]]
            for c in row:
                if not c["blank"] or not texts:
                    continue
                left = [x for x in texts if x["col"] < c["col"]]
                lab = max(left, key=lambda x: x["col"]) if left else \
                    min(texts, key=lambda x: x["col"])
                needle, occ = self._label_needle(lab["_at"], lab["text"], ix) if labels else (None, None)
                out.append({"kind": "blank_cell", "text": "", "runs": [],
                            "where": " ".join(lab["text"].split())[:60], "label": needle,
                            "occurrence": occ, "table": tn, "row": c["row"], "col": c["col"]})
        return out

    def form_placeholders(self, extra=(), blank_cells=True):
        """What this form still holds for its filler to overwrite.

        A list of {"kind", "text", "where", "runs"}: kind is a key of
        FORM_PLACEHOLDERS ("blank_name" OO/○○/202X, "blank_date"
        2026년   월   일, "example" (예시),
        "tentative" 가칭, "choose_one" 학부(과), "instruction" 【작성방법】 and
        "제출 전 삭제"), "extra" for the words you pass in `extra`, or
        "toc_page" for a 목차 line whose page is still 0. `where` is the
        paragraph's text. `runs` are the runs the text lies in — one, and
        replace_text() can take it; two or more, and it cannot.

        "blank_cell" is an empty cell in a table row that has text (#38), with
        `label` and `occurrence` to pass to fill_cell(label, text, col=col,
        occurrence=occurrence) — `label` None when no single run holds the
        label's first line — and its `table`, `row` and `col`. Not every one
        is to be filled: a seal or signature box is a blank cell too.
        `blank_cells=False` leaves them out.

        A finding is for a person to judge: "가칭" may be meant. An empty list
        is not "nothing left" — see NOT_ASSESSED.
        """
        found = _form_placeholders(self.section, extra)
        if found is None:
            raise HwpxError("the section does not parse as XML")
        return found + [{"kind": "toc_page", "text": s["page"], "runs": [s["page"]],
                         "where": s["title"]}
                        for s in self.toc_page_slots() if s["page"].strip("0") == "" and s["page"]] \
            + (self._blank_cells() if blank_cells else [])

    def _toc_spans(self):
        """(title, page, [(start, end) of each text stretch after the tab]).

        A 목차 line is a paragraph whose last LEADER tab (the dots) has nothing
        after it but a page number or nothing. The number is plain text, not a
        field: Hangul does not fill it in on open."""
        memos = [(m.start(), m.end()) for m in
                 re.finditer(r"<hp:fieldBegin\b.*?</hp:fieldBegin>", self.section, re.S)]
        last = {}
        for m in re.finditer(r"<hp:tab\b[^>]*/>", self.section):
            if re.search(r'\bleader="(?!0"|NONE")[^"]+"', m.group(0)) and \
                    not any(x <= m.start() < y for x, y in memos):
                last[self._para_span(m.start())] = m.end()
        out = []
        for (a, b), t in last.items():
            tail = self.section[t:b]
            if "<hp:p " in tail or "<hp:tab" in tail:
                continue
            parts = [(t, t + tail.index("</hp:t>"))]
            parts += [(t + m.start(1), t + m.end(1))
                      for m in re.finditer(r"<hp:t(?:\s[^>]*)?>(.*?)</hp:t>", tail, re.S)]
            page = "".join(self.section[x:y] for x, y in parts).strip()
            if not re.fullmatch(r"\d*|[ivxIVXⅰ-ⅿⅠ-Ⅿ]+", page):
                continue
            title = " ".join(_plain(self.section[a:t] + "</hp:t></hp:run></hp:p>").split())
            out.append((title, page, parts))
        return out

    def toc_page_slots(self):
        """The 목차 lines, in order: [{"title", "page"}], page "" when blank."""
        return [{"title": t, "page": p} for t, p, _ in self._toc_spans()]

    def set_toc_pages(self, pages):
        """Write page numbers into the 목차 lines.

        `pages` is a list, one per line in toc_page_slots() order (None leaves
        a line as it is), or a dict from a line's title — the whole of it, or
        a part only one line has — to its page. "" blanks a page. The numbers
        are yours: nothing here lays out pages, so read them in Hangul.
        """
        spans = self._toc_spans()
        if isinstance(pages, dict):
            want = [None] * len(spans)
            for key, page in pages.items():
                k = " ".join(str(key).split())
                hits = ([i for i, x in enumerate(spans) if x[0] == k]
                        or [i for i, x in enumerate(spans) if k in x[0]])
                if len(hits) != 1:
                    raise HwpxError(f"{key!r} matches {len(hits)} 목차 lines, need one; they are:\n"
                                    + "\n".join("  " + x[0] for x in spans))
                if want[hits[0]] is not None:
                    raise HwpxError(f"two keys name the 목차 line {spans[hits[0]][0]!r}")
                want[hits[0]] = page
        else:
            want = list(pages)
            if len(want) != len(spans):
                raise HwpxError(f"{len(want)} pages for {len(spans)} 목차 lines")
        for (title, old, parts), page in reversed(list(zip(spans, want))):
            if page is None:
                continue
            page = str(page).strip()
            # The number goes where the old one was (it may be a run of its
            # own), with the space the form put before it.
            at = next((i for i, (x, y) in enumerate(parts) if self.section[x:y].strip()), 0)
            for i, (x, y) in reversed(list(enumerate(parts))):
                was = self.section[x:y]
                lead = was[:len(was) - len(was.lstrip())]
                self.section = (self.section[:x] + (lead + page if i == at and page else "")
                                + self.section[y:])
            self._touch(parts[0][0])
        return self

    def clear_toc_pages(self):
        """Blank every 목차 page number, leaving the dots: for a document whose
        pages will be read in Hangul and typed there. Better than a wrong 0."""
        return self.set_toc_pages([""] * len(self._toc_spans()))

    def insert_paragraph_after(self, needle, text, para_pr, style_id, char_pr,
                               color=None, occurrence=0, after_block=False):
        """Insert a new paragraph after the one holding `needle`.

        With the needle in a table cell the paragraph goes into that cell;
        `after_block=True` puts it in the body, after the whole table (the
        place insert_table_after() uses). A needle in a CAPTION needs it: next
        to that paragraph is still inside the caption, and a heading for the
        next table became the second line of this one's (#32).

        Copy `para_pr`/`style_id`/`char_pr` from a sibling so the new paragraph
        inherits its look. No linesegarray is written: strip_linesegarray()
        would remove it anyway, and Hangul lays the paragraph out on open.
        """
        _, b = self._after(self._find(needle, occurrence), needle, after_block)
        cp = self.clone_charpr(char_pr, color) if color else str(char_pr)
        body = _RUN.format(cp=cp, t=_esc(text))
        self.section = (self.section[:b]
                        + _PARA.format(pp=para_pr, sid=style_id, body=body)
                        + self.section[b:])
        return self

    def _block_with_gap(self, pos):
        """The body-level block around `pos`, its table given 3 mm below when
        something is about to go straight under it.

        Under a table anchored to its paragraph the only space is the table's
        own bottom outMargin; the next paragraph's space-before is ignored. A
        form keeps 0 there and puts a blank line after the table, and what is
        inserted goes in front of that line: the new table's caption printed
        over the old one's bottom rule. 850 is what hwpx-build gives its own.
        A block whose text runs on under the table is left as it is."""
        a, b = self._block_span(pos)
        block = self.section[a:b]
        tbls = _top_spans(block, "<hp:tbl ", "</hp:tbl>")
        if not tbls or _plain(_own(block)).strip():
            return a, b
        x, y = tbls[-1]
        head = block[x:y][:block[x:y].index("<hp:tr>")]
        m = re.search(r'(<hp:outMargin\b[^>]*\bbottom=")(\d+)', head)
        if not m or int(m.group(2)) >= 850 or 'treatAsChar="0"' not in head:
            return a, b
        at = a + x + m.start(2)
        self.section = self.section[:at] + "850" + self.section[a + x + m.end(2):]
        self._touch(a + x)
        return self._block_span(a + 1)

    def _after(self, pos, needle, after_block):
        """The paragraph a new one goes after: the innermost around `pos`, or
        the body-level one. Refuses the inside of a caption."""
        if after_block:
            return self._block_with_gap(pos)
        if any(m.start() < pos < m.end() for m in _CAPTION.finditer(self.section)):
            raise HwpxError(f"{needle!r} is in a caption, and the new paragraph would become part "
                            "of it; pass after_block=True to put it after the table, or use "
                            "insert_table_after(caption=) for a new table's title")
        return self._para_span(pos)

    def split_run(self, char_pr, before, middle, after, color=None):
        """Re-colour `middle` inside one run by splitting it into three.

        For changing a single value in a sentence — the figure becomes its own
        run and only it carries the mark.
        """
        old = _RUN.format(cp=char_pr, t=_esc(before + middle + after))
        if self.section.count(old) != 1:
            raise HwpxError(f"run is not unique ({self.section.count(old)} matches)")
        cp = self.clone_charpr(char_pr, color) if color else str(char_pr)
        at = self.section.index(old)
        self.section = self.section.replace(
            old,
            _RUN.format(cp=char_pr, t=_esc(before))
            + _RUN.format(cp=cp, t=_esc(middle))
            + _RUN.format(cp=char_pr, t=_esc(after)),
        )
        self._touch(at)
        return self

    @staticmethod
    def _geom(cell):
        """(rowAddr, colAddr, rowSpan, colSpan, height) of a cell. Its own
        address follows its subList, so it is the last in the cell; an earlier
        one belongs to a table nested inside."""
        tail = cell[cell.rindex("<hp:cellAddr "):]
        g = lambda n: int(re.search(r'\b%s="(\d+)"' % n, tail).group(1))
        return g("rowAddr"), g("colAddr"), g("rowSpan"), g("colSpan"), g("height")

    @staticmethod
    def _regeom(cell, row, span, height):
        i = cell.rindex("<hp:cellAddr ")
        tail = cell[i:]
        for n, v in (("rowAddr", row), ("rowSpan", span), ("height", height)):
            tail = re.sub(r'\b%s="\d+"' % n, f'{n}="{v}"', tail, count=1)
        return cell[:i] + tail

    def _table(self, pos):
        """(start, end, rows) of the innermost table around `pos`; rows are
        (start, end) within it. By depth: a cell can hold a table."""
        a, b = self._span("<hp:tbl ", "</hp:tbl>", pos)
        return a, b, _top_spans(self.section[a:b], "<hp:tr>", "</hp:tr>")

    def _readable_near(self, tbl, row_index, where):
        """The charPr to write with in a cell whose own is a 1 pt squeezer.

        The one most cells agree on among, in this order: the row's other
        value cells, the table's blank cells, all its cells. Labels come last
        — a row's first cell and bold text are them — and a colour this
        session added is a mark, not the form's look."""
        size = _charpr_heights(self.header + "".join(self._new_charpr))
        near, blank, rest = [], [], []
        for k, (a, b) in enumerate(_top_spans(tbl, "<hp:tr>", "</hp:tr>")):
            for n, (x, y) in enumerate(_top_spans(tbl[a:b], "<hp:tc ", "</hp:tc>")):
                tc = tbl[a:b][x:y]
                m = re.search(r'<hp:run charPrIDRef="(\d+)"', tc)
                if not m or size.get(m.group(1), 0) < HAIRLINE or m.group(1) in self._marked:
                    continue
                cp = m.group(1)
                empty = not _plain(tc).strip()
                label = not empty and (n == 0 or "<hh:bold/>" in (self._shape_block("charPr", cp) or ""))
                if k == row_index and not label:
                    near.append(cp)
                if empty:
                    blank.append(cp)
                rest.append(cp)
        for pool in (near, blank, rest):
            if pool:
                return max(sorted(set(pool), key=int), key=pool.count)
        raise HwpxError(f"{where} is written in letters under {HAIRLINE / 100:g} pt and no cell of "
                        "its table has a readable shape to take instead; pass char_pr=")

    def _known_charpr(self, char_pr):
        if char_pr is not None and not self._shape_block("charPr", char_pr):
            raise HwpxError(f"this file has no charPr {char_pr}")
        return None if char_pr is None else str(char_pr)

    def _set_cell(self, cell, text, color=None, overwrite=False, where="cell",
                  char_pr=None, near=None, restyle=False):
        """`cell` with its subList rebuilt as one paragraph per line of `text`
        (rule 4), in the look of its first paragraph — or in `char_pr`.

        `near` is (table, row index): where to take a readable charPr from when
        the cell's own is one no text was meant to be written in. A cell whose
        text is in more than one look is refused unless `restyle` (#37)."""
        lines = text.split("\n") if isinstance(text, str) else [str(x) for x in text]
        if not lines:
            raise HwpxError("no text to write")
        # The cell's own subList opens first and closes last; a nested table's
        # cells close theirs in between.
        sl = cell.index(">", cell.index("<hp:subList")) + 1
        se = cell.rindex("</hp:subList>")
        inner = cell[sl:se]
        if not overwrite:
            had = "".join(re.findall(r"<hp:t>(.*?)</hp:t>", inner, re.S)).strip()
            if had or "<hp:pic " in inner or "<hp:tbl " in inner:
                raise HwpxError(f"{where} is not empty ({(had or 'a picture or table')[:30]!r}); "
                                "pass overwrite=True to replace it")
        elif not restyle:
            # The form's own note under a value line ("※ … 참고", 9 pt, three
            # runs) took the value line's 11 pt bold when the cell was rebuilt,
            # and no check saw it: not one letter of the text changed (#37).
            looks = []
            for a, b in _top_spans(inner, "<hp:p ", "</hp:p>"):
                p = _own(inner[a:b])
                cps = [c for c, t in re.findall(
                    r'<hp:run charPrIDRef="(\d+)"[^>]*>(.*?)</hp:run>', p, re.S)
                       if _plain("<hp:t>" + re.sub(r"<(?!/?hp:t\b)[^>]+>", "", t) + "</hp:t>").strip()]
                if cps:
                    looks.append((re.search(r'paraPrIDRef="(\d+)"', p).group(1), cps,
                                  " ".join(_plain(p).split())[:30]))
            if len({c for _, cps, _ in looks for c in cps}) > 1 or len({pp for pp, _, _ in looks}) > 1:
                raise HwpxError(
                    f"{where} holds text in more than one look, and rebuilding it writes every "
                    "line in the first one's — a form's own note (※ …) would change with it:\n"
                    + "\n".join(f"  paraPr {pp}, charPr {'/'.join(c)}: {t!r}" for pp, c, t in looks)
                    + "\nAdd to a line of it with append_run(), or pass restyle=True to rebuild "
                    "it in one look")
        pr = re.search(r'paraPrIDRef="(\d+)" styleIDRef="(\d+)"', inner)
        cp0 = re.search(r'<hp:run charPrIDRef="(\d+)"', inner)   # an empty run is self-closing
        if not (pr and cp0):
            raise HwpxError(f"{where} has no paragraph to copy its look from")
        cp = self._known_charpr(char_pr) or cp0.group(1)
        if char_pr is None and any(ln.strip() for ln in lines) and near and \
                _charpr_heights(self._shape_block("charPr", cp) or "").get(cp, HAIRLINE) < HAIRLINE:
            cp = self._readable_near(*near, where)
        if color and any(lines):
            cp = self.clone_charpr(cp, color)
        body = "".join(
            _PARA.format(pp=pr.group(1), sid=pr.group(2), body=_RUN.format(cp=cp, t=_esc(ln)))
                 .replace('id="2147483648"', f'id="{n}"')
            for n, ln in enumerate(lines))
        return cell[:sl] + body + cell[se:]

    @staticmethod
    def _by_col(values, cols, what):
        """{colAddr: text} from a list (one per cell) or a dict; unknown columns raise."""
        if not isinstance(values, dict):
            values = list(values)
            if len(values) != len(cols):
                raise HwpxError(f"{what} has {len(cols)} cells, got {len(values)} values "
                                "— or pass {colAddr: text}")
            return dict(zip(cols, values))
        bad = sorted(set(values) - set(cols))
        if bad:
            raise HwpxError(f"{what} has no cell at colAddr {bad}; it has {cols}")
        return values

    def _insert_rows(self, pos, r0, n, values, color, char_pr=None):
        """Copy rows r0…r0+n-1 of the table around `pos` in after themselves."""
        ta, tb, spans = self._table(pos)
        t = self.section[ta:tb]
        rows = [[t[a:b][x:y] for x, y in _top_spans(t[a:b], "<hp:tc ", "</hp:tc>")]
                for a, b in spans]
        if r0 < 0 or r0 + n > len(rows):
            raise HwpxError(f"the table has {len(rows)} rows; cannot copy {n} from row {r0}")
        end = r0 + n - 1
        add_h = sum(max([self._geom(c)[4] for c in rows[y] if self._geom(c)[2] == 1] or [0])
                    for y in range(r0, end + 1))
        out, copies = [], [[] for _ in range(n)]
        for y, row in enumerate(rows):
            new = []
            for c in row:
                r, col, rs, _, h = self._geom(c)
                last = r + rs - 1
                if r > end:
                    c = self._regeom(c, r + n, rs, h)
                elif r >= r0 and last <= end:
                    copies[r - r0].append((col, self._regeom(c, r + n, rs, h)))
                elif last >= end and r <= r0:          # a wider merge: it grows over the copy
                    c = self._regeom(c, r, rs + n, h + add_h)
                elif last >= r0:
                    raise HwpxError(f"the merged cell at row {r}, column {col} crosses rows "
                                    f"{r0}–{end}; choose `rows` so that no merge is cut")
                new.append(c)
            out.append("<hp:tr>" + "".join(new) + "</hp:tr>")
        vals = self._by_col(values, [c for c, _ in copies[0]], f"row {r0}")
        fresh = []
        for k, row in enumerate(copies):
            if not row:
                raise HwpxError(f"row {r0 + k} has no cell of its own to copy")
            fresh.append("<hp:tr>" + "".join(
                self._set_cell(c, str(vals.get(col, "") if k == 0 else ""), color, overwrite=True,
                               where=f"row {r0 + k}, column {col}", near=(t, r0 + k),
                               char_pr=char_pr if k == 0 and vals.get(col) not in (None, "") else None,
                               restyle=True)
                for col, c in row) + "</hp:tr>")
        out[end + 1:end + 1] = fresh
        head = re.sub(r'rowCnt="\d+"', f'rowCnt="{len(rows) + n}"', t[:spans[0][0]], count=1)
        self.section = (self.section[:ta] + head + "".join(out) + t[spans[-1][1]:]
                        + self.section[tb:])
        return self

    def add_table_row(self, needle_in_table, values, color=None, char_pr=None):
        """Append a row to the table holding `needle_in_table`.

        The last row is the template. Each cell's subList is rebuilt as one
        paragraph per line: a template cell may hold several, and replacing
        only the first leaves the rest behind, concatenated onto the new value.
        """
        pos = self._find(needle_in_table)
        return self._insert_rows(pos, len(self._table(pos)[2]) - 1, 1, values, color, char_pr)

    def insert_table_row_after(self, needle_in_row, values, rows=None, color=None, occurrence=0,
                               char_pr=None):
        """Insert a copy of a row — with the rows merged to it — right after it.

        The template is the row holding `needle_in_row`, not the table's last.
        When its label cells span several rows (a Gantt task is a label over a
        plan row and an actual row), that whole block is copied, so no merge is
        cut; `rows` sets the block's height where a wider merge starts in the
        same row. A merge reaching over the block from outside grows to cover
        the copy. `values` fills the first new row — one per cell, or
        {colAddr: text}; every other cell is blank. Shading is copied with the
        cells: clear it with shade_cells(…, color=None).
        """
        pos = self._find(needle_in_row, occurrence)
        ta, _, spans = self._table(pos)
        r0 = next(y for y, (a, b) in enumerate(spans) if a <= pos - ta < b)
        if rows is None:
            row = self.section[ta + spans[r0][0]:ta + spans[r0][1]]
            rows = max(self._geom(row[x:y])[2] for x, y in _top_spans(row, "<hp:tc ", "</hp:tc>"))
        return self._insert_rows(pos, r0, rows, values, color, char_pr)

    # -------------------------------------------------- blocks: delete, insert, replace
    #
    # Issue #28. Filling an official form needs three things the row/cell tools
    # above cannot do: DELETE the 【작성방법】 boxes the form tells you to remove,
    # INSERT a table where the form left an empty paragraph, and REPLACE a
    # "(예시)" table with one of a different shape (its column count differs, not
    # just its rows). Without them the work ends in redrawing the form by hand,
    # which passes every structural check and differs only when someone holds it
    # beside the original.

    def _block_span(self, pos):
        """(start, end) of the OUTERMOST hp:p around `pos` — the body-level block.

        `_para_span` gives the innermost one, and the text of a 【작성방법】 box
        sits inside a cell, so the innermost paragraph around it is the cell's.
        Deleting that leaves the table standing with a hole in it.

        Found by scanning the section's top-level paragraphs, not by walking
        outwards from the innermost one: `_span` expects a position INSIDE its
        construct, and called just before a paragraph's open tag it runs on
        past the sibling tables to the section's FIRST paragraph — which is the
        one carrying hp:secPr, so deleting it took the page setup with it.
        """
        for a, b in _top_spans(self.section, "<hp:p ", "</hp:p>"):
            if a <= pos < b:
                return a, b
        raise HwpxError("position is not inside a body-level paragraph")

    def _flush_pending(self) -> None:
        """Move the charPr/paraPr clones waiting for save() into the header now.

        A builder's new ids are positional: it counts the clones as already
        there. Its blocks have to land AFTER them, or each list holds ids out
        of order — the state in which Hangul applies the wrong entry (#27).
        """
        if self._new_charpr:
            self.header = re.sub(r'(<hh:charProperties itemCnt=")(\d+)',
                                 lambda k: k.group(1) + str(int(k.group(2)) + len(self._new_charpr)),
                                 self.header, count=1)
            self.header = self.header.replace(
                "</hh:charProperties>", "".join(self._new_charpr) + "</hh:charProperties>", 1)
            self._new_charpr = []
        if self._new_parapr:
            self.header = re.sub(r'(<hh:paraProperties itemCnt=")(\d+)',
                                 lambda k: k.group(1) + str(int(k.group(2)) + len(self._new_parapr)),
                                 self.header, count=1)
            self.header = self.header.replace(
                "</hh:paraProperties>", "".join(self._new_parapr) + "</hh:paraProperties>", 1)
            self._new_parapr = []

    def _merge_header_blocks(self, new: dict) -> None:
        """Append hwpx-build's new header entries to this document's header,
        each at the END of its list with the itemCnt bumped — as the builder's
        own _header_xml does."""
        for kind, plural in (("charPr", "charProperties"),
                             ("paraPr", "paraProperties"),
                             ("borderFill", "borderFills"),
                             ("tabPr", "tabProperties")):
            blocks = new.get(kind) or []
            if not blocks:
                continue
            m = re.search(r'<hh:%s itemCnt="(\d+)">' % plural, self.header)
            if not m:
                raise HwpxError(f"this header has no hh:{plural}")
            self.header = self.header.replace(
                m.group(0), '<hh:%s itemCnt="%d">' % (plural, int(m.group(1)) + len(blocks)), 1)
            self.header = self.header.replace(
                f"</hh:{plural}>", "".join(blocks) + f"</hh:{plural}>", 1)

    def _new_tbl(self, rows, width=None, widths_mm=None, header=True, size=10.0,
                 face=None, head_fill="#EAEAEA", align="LEFT", page_break="TABLE"):
        """(paragraph, tbl) for a NEW table built by hwpx-build, with its header
        entries already merged into this document.

        The table XML is hwpx-build's, not a second implementation of it: that
        one is the one confirmed in desktop Hangul, and two generators of the
        same thing drift. The builder is handed THIS header (pending clones
        flushed first), so the ids it gives its new charPr/paraPr/borderFill
        are exactly the positions they take when appended here. Pasted with a
        source's own ids, a table points at whatever the target holds under
        those numbers — other borders, other fonts — and every check passes.

        The page geometry is the document's own: the builder reads it from the
        secPr of the snapshot it is given. `width` (HWPUNIT) narrows the body
        to that, so an automatic layout fills the space of the table it
        replaces — a table inside a cell, or one the form drew narrower.

        Built from a snapshot of three parts written beside, not via save():
        save() writes pictures added this session into the file it writes and
        then forgets them, so a snapshot through it lost them from the real one.
        """
        hb_mod = _builder()
        self._flush_pending()
        with tempfile.TemporaryDirectory() as d:
            base = Path(d) / "base.hwpx"
            with zipfile.ZipFile(base, "w", zipfile.ZIP_DEFLATED) as z:
                z.writestr(SECTION, self.section)
                z.writestr(HEADER, self.header)
                z.writestr(HPF, self.hpf or "<opf:package/>")
            hb = hb_mod.HwpxBuilder(str(base))
        if width is not None and widths_mm in (None, "auto", "equal"):
            g = hb._page_geom()
            hb.secpr = re.sub(r'(<hp:margin\b[^>]*\bright=")\d+',
                              r"\g<1>%d" % (g["width"] - g["left"] - int(width)),
                              hb.secpr, count=1)
        try:
            hb.table(rows, widths_mm=widths_mm, header=header, size=size, face=face,
                     head_fill=head_fill, align=align, page_break=page_break)
        except hb_mod.HwpxBuildError as e:
            raise HwpxError(str(e))
        # The space under an anchored table is filled in by the builder when it
        # writes its own section; this paragraph never goes through that, and
        # left alone it carried bottom="@@GAP@@" into the file.
        para = hb._table_gaps(hb._body[-1:])[0]
        self._merge_header_blocks(hb._new)
        notes = list(hb.copy_notes) + [f"font {k!r} not in this file; used {v!r}"
                                       for k, v in hb.font_fallbacks.items()]
        self.table_notes = getattr(self, "table_notes", []) + notes
        # Hangul gives every table its own instance id; the builder numbers from
        # a fixed start, so two inserted tables would share one.
        used = [int(x) for x in re.findall(r'<hp:(?:tbl|pic|rect|line|ellipse|container) id="(\d+)"',
                                           self.section)]
        new_id = max(used + [1000000]) + 1
        para = re.sub(r'(<hp:tbl id=")\d+', r"\g<1>%d" % new_id, para, count=1)
        a, b = _top_spans(para, "<hp:tbl ", "</hp:tbl>")[0]
        return _drop_lineseg(para), para[a:b]

    def delete_block(self, needle, occurrence=None, within=None, within_occurrence=None):
        """Remove the body-level paragraph holding `needle`, table and all.

        For the 【작성방법】/【작성 개요】 boxes a form tells you to delete before
        submitting. A paragraph that holds anything besides that table — the
        page setup (hp:secPr), another control, text of its own, a second
        table — keeps all of that and loses only the table, so a box sharing
        the document's first paragraph cannot take the page setup with it.
        What was removed is appended to `self.deleted`, as plain text.
        """
        pos = self._locate(needle, occurrence, within, within_occurrence)
        a, b = self._block_span(pos)
        para = self.section[a:b]
        tbls = [(a + x, a + y) for x, y in _top_spans(para, "<hp:tbl ", "</hp:tbl>")]
        hit = [(x, y) for x, y in tbls if x <= pos < y]
        rest = _own(para)
        alone = (hit and len(tbls) == 1 and "<hp:secPr" not in rest and "<hp:ctrl>" not in rest
                 and not "".join(re.findall(r"<hp:t>(.*?)</hp:t>", rest, re.S)).strip())
        if hit and not alone:
            x, y = hit[0]
            # The table sits in a run of its own (rule: a control lives in a
            # run); cut the table and leave the run, now empty, in its place.
            gone = self.section[x:y]
            self.section = self.section[:x] + self.section[y:]
            self._touch(x)
        else:
            if "<hp:secPr" in para:
                raise HwpxError("that paragraph carries the page setup (hp:secPr); "
                                "it cannot be deleted")
            gone = para
            self.section = self.section[:a] + self.section[b:]
        self.deleted = getattr(self, "deleted", []) + [_plain(gone).strip()[:80]]
        return self

    @staticmethod
    def _look_of(tbl):
        """The look of a table's cells, to dress a new table in: for the head
        row and for a body row, the borderFill of the first, a middle and the
        last cell, and the charPr and paraPr most of its text uses; and the
        borderFills of the last row, which carries the table's bottom rule.

        The body sample is the body row with the most cells — a form's first
        body row is often one merged group label."""
        from collections import Counter
        cap = re.search(r"<hp:caption\b.*?</hp:caption>", tbl, re.S)
        body = tbl.replace(cap.group(0), "") if cap else tbl
        inner = body[body.index(">") + 1:body.rindex("</hp:tbl>")]
        rows = [inner[a:b] for a, b in _top_spans(inner, "<hp:tr>", "</hp:tr>")]
        if not rows:
            raise HwpxError("the table to copy the look of has no rows")

        def edges(xs):
            return (xs[0], xs[len(xs) // 2] if len(xs) > 2 else xs[-1], xs[-1])

        def common(pattern, text):
            c = Counter(re.findall(pattern, text))
            return c.most_common(1)[0][0] if c else None

        cp_pat, pp_pat = r'<hp:run charPrIDRef="(\d+)"', r'paraPrIDRef="(\d+)"'

        def sample(row):
            # Per column, like the borders: a form's label column is often
            # another paragraph shape (no bullet) and font (bold) than the
            # columns beside it, and one shape for the row put a bullet on
            # every label (#30). An empty cell takes the row's.
            cells = [row[a:b] for a, b in _top_spans(row, "<hp:tc ", "</hp:tc>")]
            bfs = [re.search(r'borderFillIDRef="(\d+)"', c).group(1) for c in cells]
            own = [_own(c) for c in cells]
            row_cp, row_pp = common(cp_pat, "".join(own)), common(pp_pat, "".join(own))
            cps = [common(cp_pat, o) or row_cp for o in own]
            pps = [common(pp_pat, o) or row_pp for o in own]
            return {"bf": edges(bfs),
                    "cp": edges(cps) if row_cp else None,
                    "pp": edges(pps) if row_pp else None,
                    "n": len(cells)}
        looks = [sample(r) for r in rows]
        rest = looks[1:] or looks
        body = max(rest, key=lambda x: x["n"])
        return {"head": looks[0], "body": body, "body_is_last": body is looks[-1],
                "last": looks[-1], "tbl_bf": re.search(r'borderFillIDRef="(\d+)"',
                                                       tbl[:tbl.index(">")]).group(1)}

    def _with_bottom(self, bf_id, like_id):
        """Id of a borderFill like `bf_id` whose bottom border is `like_id`'s.

        The last row of a form's table is often of another kind — one merged
        "합계" cell boxed on every side — so its borderFills cannot stand in for
        a body row's: the new last row came out with outer side rules the rows
        above did not have. Only its BOTTOM rule is the table's. An existing
        entry is reused when the header has one."""
        def blk(i):
            m = re.search(r'<hh:borderFill\b[^>]*?\bid="%s".*?</hh:borderFill>' % i,
                          self.header, re.S)
            if not m:
                raise HwpxError(f"borderFill id={i} not found")
            return m.group(0)
        bottom = re.search(r"<hh:bottomBorder\b[^>]*/>", blk(like_id)).group(0)
        want = re.sub(r"<hh:bottomBorder\b[^>]*/>", bottom, blk(bf_id), count=1)
        if want == blk(bf_id):
            return bf_id
        bare = lambda b: re.sub(r'\bid="\d+"', "", b, count=1)
        for m in re.finditer(r'<hh:borderFill\b[^>]*?\bid="(\d+)".*?</hh:borderFill>',
                             self.header, re.S):
            if bare(m.group(0)) == bare(want):
                return m.group(1)
        new = _append_id(self.header, "borderFill")
        want = re.sub(r'\bid="\d+"', f'id="{new}"', want, count=1)
        self.header = re.sub(r'(<hh:borderFills itemCnt=")(\d+)',
                             lambda k: k.group(1) + str(int(k.group(2)) + 1), self.header, count=1)
        self.header = self.header.replace("</hh:borderFills>", want + "</hh:borderFills>", 1)
        return str(new)

    def _charpr_color(self, cp):
        m = re.search(r'<hh:charPr\b[^>]*?\bid="%s"[^>]*' % re.escape(str(cp)),
                      self.header + "".join(self._new_charpr))
        if not m:
            return None
        c = re.search(r'textColor="([^"]+)"', m.group(0))
        return c.group(1) if c else None

    def _wear(self, tbl, look, header=True, text_color="#000000"):
        """`tbl` (a table hwpx-build made) in the look `_look_of` read.

        `text_color` is NOT part of the look. A form writes its "(예시)" rows
        in blue to mark them as something to replace, so wearing the sample's
        charPr unchanged published our own content in placeholder blue — seen
        on the AI-X form, where every body row of the replaced [표Ⅰ-2] came out
        #0000FF. The face, size and weight are the look and are kept; the
        colour is recoloured to `text_color`, or inherited when it is None.
        """
        def recolor(sample):
            cps = sample.get("cp")
            if cps is None or text_color is None:
                return sample
            done = {}
            for cp in cps:
                if cp not in done:
                    cur = self._charpr_color(cp)
                    done[cp] = (cp if cur and cur.upper() == text_color.upper()
                                else self.clone_charpr(cp, text_color))
            return {**sample, "cp": tuple(done[cp] for cp in cps)}

        look = {**look, "head": recolor(look["head"]), "body": recolor(look["body"])}

        def dress(cell, sample, edge_bf, col, ncol):
            k = 0 if col == 0 else 2 if col == ncol - 1 else 1
            cell = re.sub(r'borderFillIDRef="\d+"', f'borderFillIDRef="{edge_bf[k]}"', cell, count=1)
            if sample["pp"]:
                cell = re.sub(r'paraPrIDRef="\d+"', f'paraPrIDRef="{sample["pp"][k]}"', cell)
            if sample["cp"]:
                cell = re.sub(r'<hp:run charPrIDRef="\d+"',
                              f'<hp:run charPrIDRef="{sample["cp"][k]}"', cell)
            return cell

        inner_a = tbl.index(">") + 1
        spans = _top_spans(tbl, "<hp:tr>", "</hp:tr>")
        out, last = [], 0
        for r, (a, b) in enumerate(spans):
            row = tbl[a:b]
            cells = _top_spans(row, "<hp:tc ", "</hp:tc>")
            sample = look["head"] if header and r == 0 else look["body"]
            edge = sample["bf"]
            if r == len(spans) - 1 and not (header and r == 0):
                edge = tuple(self._with_bottom(b, look["last"]["bf"][0]) for b in edge)
            elif look["body_is_last"] and not (header and r == 0):
                # The sample row closes its table, so its bottom is the heavy
                # rule of the table's edge, and every row came out ruled like a
                # last one. Between rows goes the line under the head row.
                edge = tuple(self._with_bottom(b, look["head"]["bf"][0]) for b in edge)
            new, c0 = [], 0
            for c, (x, y) in enumerate(cells):
                new.append(row[c0:x] + dress(row[x:y], sample, edge, c, len(cells)))
                c0 = y
            out.append(tbl[last:a] + "".join(new) + row[c0:])
            last = b
        tbl = "".join(out) + tbl[last:]
        return re.sub(r'(<hp:tbl\b[^>]*?\bborderFillIDRef=")\d+', r"\g<1>" + look["tbl_bf"],
                      tbl, count=1)

    def _shape_block(self, kind, id_):
        """The hh:charPr / hh:paraPr block `id_`, pending clones included."""
        pend = self._new_charpr if kind == "charPr" else self._new_parapr
        m = re.search(r'<hh:%s\b[^>]*?\bid="%s".*?</hh:%s>' % (kind, re.escape(str(id_)), kind),
                      self.header + "".join(pend), re.S)
        return m.group(0) if m else None

    def _cell_need(self, tc, tmarg, hb):
        """Height a cell's text takes in the font and spacing it wears, with
        its margins: an estimate from letter counts (hwpx_build), not a
        layout. `tmarg` is the table's cell margins (l, r, t, b)."""
        w = int(re.search(r'<hp:cellSz width="(\d+)"', tc).group(1))
        l, r, t, bt = tmarg
        if 'hasMargin="1"' in tc[:tc.index(">")]:
            cm = re.search(r'<hp:cellMargin left="(\d+)" right="(\d+)" top="(\d+)" '
                           r'bottom="(\d+)"', tc)
            l, r, t, bt = (int(v) for v in cm.groups())
        h, last_gap = 0.0, 0.0
        for p in re.findall(r"<hp:p\b.*?</hp:p>", tc, re.S):
            cpb = self._shape_block("charPr", re.search(r'charPrIDRef="(\d+)"', p).group(1)
                                    if 'charPrIDRef="' in p else "0") or ""
            ppb = self._shape_block("paraPr", re.search(r'paraPrIDRef="(\d+)"', p).group(1)) or ""
            em = float(re.search(r'\bheight="(\d+)"', cpb).group(1)) if cpb else 1000.0
            ls = re.search(r'<hh:lineSpacing type="(\w+)" value="(\d+)"', ppb)
            kind, val = (ls.group(1), int(ls.group(2))) if ls else ("PERCENT", 160)
            pitch = (em * val / 100.0 if kind == "PERCENT" else
                     max(em, val) if kind == "AT_LEAST" else
                     em + val if kind == "BETWEEN_LINES" else float(val))
            mg = {}
            for k, v in re.findall(r'<hc:(intent|left|right|prev|next) value="(-?\d+)"', ppb):
                mg.setdefault(k, int(v))         # the hp:case branch comes first
            cap = (w - l - r - mg.get("left", 0) - mg.get("right", 0)
                   - max(0, -mg.get("intent", 0))) / em
            # What takes room on the first line before the text: a
            # positive first-line indent, and an automatic bullet or
            # number — on the AI-X form a bullet glyph plus a 50% gap,
            # 1.5 em, which wrapped "단계별 실습으로 보완한다" in a
            # row sized for one line.
            lead = max(0, mg.get("intent", 0)) / em
            hd = re.search(r'<hh:heading type="(\w+)"', ppb)
            if hd and hd.group(1) in ("BULLET", "NUMBER"):
                lead += 1.5
            text = "가" * int(lead) + " " * int(round((lead - int(lead)) * 2)) + _plain(p)
            n = hb._cell_lines(text, cap, "<hh:bold/>" in cpb)
            h += mg.get("prev", 0) + n * pitch + mg.get("next", 0)
            last_gap = pitch - em + mg.get("next", 0)
        return int(round(h - last_gap)) + t + bt

    def _fit_rows(self, tbl):
        """Row heights of a NEW table, from the text its cells now hold in the
        font and line spacing they now wear.

        hwpx-build writes the height for its own 10 pt / 130% cells; dressed in
        a form's look the cells are another size and spacing (160% on the AI-X
        form), and two-line cells printed over their top and bottom rules in
        the Android Hancom viewer: a row is not grown to its text on open.
        The height is the one Hangul itself gives a row — the tallest cell's
        lines less the spacing under its last, plus the cell margins (exact on
        338 of 904 rows read from Hangul-saved files, against 107 counting the
        last spacing). Rows only grow here, and never below 7 mm. Cells
        spanning rows are left alone (a new table has none)."""
        hb = _builder()
        head = tbl[:tbl.index("<hp:tr>")]
        im = re.search(r'<hp:inMargin left="(\d+)" right="(\d+)" top="(\d+)" bottom="(\d+)"', head)
        tmarg = tuple(int(x) for x in im.groups()) if im else (510, 510, 141, 141)
        spans = _top_spans(tbl, "<hp:tr>", "</hp:tr>")
        out, last, total = [], 0, 0
        for a, b in spans:
            row = tbl[a:b]
            cells = _top_spans(row, "<hp:tc ", "</hp:tc>")
            need = 0
            for x, y in cells:
                tc = row[x:y]
                if 'rowSpan="1"' not in tc:
                    continue
                need = max(need, self._cell_need(tc, tmarg, hb))
            cur = int(re.search(r'<hp:cellSz width="\d+" height="(\d+)"', row).group(1))
            hgt = max(cur, 2000, need)
            total += hgt
            out.append(tbl[last:a] + re.sub(r'(<hp:cellSz width="\d+" height=")\d+',
                                            r"\g<1>%d" % hgt, row))
            last = b
        tbl = "".join(out) + tbl[last:]
        return re.sub(r'(<hp:sz width="\d+" widthRelTo="\w+" height=")\d+',
                      r"\g<1>%d" % total, tbl, count=1)

    def _body_height(self):
        """Height of the page's text area in HWPUNIT, from the first secPr."""
        box = _page_box(self.section)
        return box[0] - sum(box[1:]) if box else 60000     # about A4 with ordinary margins

    def _para_above(self, tbl_at):
        """Span of the paragraph right before the one holding the table that
        starts at `tbl_at` — its sibling, in the body or in the same cell."""
        a, _ = self._para_span(tbl_at)
        if not self.section[:a].endswith("</hp:p>"):
            return None
        x, y = self._para_span(a - 1)
        return (x, y) if y == a else None

    def _retitle(self, span, text, text_color):
        """The paragraph at `span` with `text` for its words: in the look of
        its first run that has any, the other text runs dropped. What is not
        text (a bookmark) stays."""
        a, b = span
        para = self.section[a:b]
        if "<hp:autoNum" in para or "<hp:tbl " in para:
            raise HwpxError("the title above that table is not plain text (it numbers itself, or "
                            "holds a table); change its words with replace_text()")
        if "\n" in str(text):
            raise HwpxError("the title above that table is one paragraph; give one line")
        done = False

        def run(m):
            nonlocal done
            if re.sub(r"<hp:t(?:\s[^>]*)?>.*?</hp:t>|<hp:t/>", "", m.group(2), flags=re.S).strip():
                return m.group(0)                # holds something besides text
            if done or not _plain(m.group(2)).strip():
                return ""
            done = True
            cp = m.group(1)
            if text_color and (self._charpr_color(cp) or "").upper() != text_color.upper():
                cp = self.clone_charpr(cp, text_color)
            return _RUN.format(cp=cp, t=_esc(str(text)))
        new = re.sub(r'<hp:run charPrIDRef="(\d+)"[^>]*(?<!/)>(.*?)</hp:run>', run, para, flags=re.S)
        if not done:
            raise HwpxError("the title above that table is not in plain text runs; "
                            "change its words with replace_text()")
        self.section = self.section[:a] + new + self.section[b:]
        self._touch(a + len("<hp:p "))
        return self

    def _titled_twice(self):
        """[title paragraph, caption] of each table that has both."""
        out = []
        for m in _CAPTION.finditer(self.section):
            cap = " ".join(_plain(m.group(0)).split())
            at = self.section.rfind("<hp:tbl ", 0, m.start())
            if not cap or at < 0 or "<hp:tr>" in self.section[at:m.start()]:
                continue                         # a picture's caption
            over = self._para_above(at)
            words = " ".join(_plain(_own(self.section[over[0]:over[1]])).split()) if over else ""
            if _TITLE_PARA.match(words):
                out.append([words[:60], cap[:60]])
        return out

    @staticmethod
    def _caption_of(tbl):
        """(start, end) of the table's own caption in `tbl`, or None."""
        m = _CAPTION.search(tbl[:tbl.index("<hp:tr>")])
        return m.span() if m else None

    def _with_caption(self, tbl, text, sample=None, text_color="#000000"):
        """`tbl` with `text` as its caption, a real hp:caption shaped like
        `sample`'s (a caption; default the first in the document).

        Position, gap and paragraph are the sample's, and the font is that of
        the first run of its title: a form's caption is often three runs, the
        last a blue "(예시)"."""
        if sample is None:
            sample = next((c for c in _CAPTION.findall(self.section) if "<hp:autoNum" not in c
                           and re.search(r"<hp:t>[^<]*\S", c)), None)
        if sample is None:
            raise HwpxError("no table here has a caption to copy the shape of; put the title in "
                            "a paragraph of its own with insert_paragraph_after()")
        if "<hp:autoNum" in sample:
            raise HwpxError("that caption numbers itself (hp:autoNum), and plain text would break "
                            "the numbering; change its words with replace_text()")
        para = sample[sample.index("<hp:p "):sample.index("</hp:p>")]
        pr = re.search(r'paraPrIDRef="(\d+)" styleIDRef="(\d+)"', para)
        runs = re.findall(r'<hp:run charPrIDRef="(\d+)"[^>]*>(.*?)</hp:run>', para, re.S)
        cp = next((c for c, body in runs if _plain(body).strip()), runs[0][0] if runs else None)
        if not pr or cp is None:
            raise HwpxError("the caption to copy has no text to take the font of")
        if text_color and (self._charpr_color(cp) or "").upper() != text_color.upper():
            cp = self.clone_charpr(cp, text_color)
        body = "".join(_PARA.format(pp=pr.group(1), sid=pr.group(2),
                                    body=_RUN.format(cp=cp, t=_esc(ln)))
                       for ln in str(text).split("\n"))
        new = sample[:sample.index("<hp:p ")] + body + "</hp:subList></hp:caption>"
        width = re.search(r'<hp:sz width="(\d+)"', tbl).group(1)
        new = re.sub(r'\blastWidth="\d+"', f'lastWidth="{width}"', new, count=1)
        old = self._caption_of(tbl)
        if old:
            return tbl[:old[0]] + new + tbl[old[1]:]
        i = tbl.index("/>", tbl.index("<hp:outMargin")) + 2
        return tbl[:i] + new + tbl[i:]

    def set_caption(self, needle_in_table, text, occurrence=None, within=None,
                    within_occurrence=None, text_color="#000000", above="auto"):
        """Give the table holding `needle_in_table` the caption `text`, the
        whole of it, in the font its title had.

        The needle may be in the caption or in any cell; a cell's text is the
        safer one, as the title may stand in the body too.

        A table with no caption may have its title in the paragraph right
        above it: one of the 19 on the AI-X form does, and a caption made
        there left the table with two titles, the old one still saying
        "(예시)" (#33). `above="auto"` rewrites that paragraph when it opens
        like a title ("[표Ⅱ-4.2] …", "표 3-1. …"), raises when it only might
        ("표 3은 …"), and otherwise gives the table a caption shaped like the
        document's first. `above="absorb"` takes the paragraph above for the
        title whatever it says; `above="ignore"` leaves it and makes a
        caption."""
        if above not in ("auto", "absorb", "ignore"):
            raise HwpxError('above is "auto", "absorb" or "ignore"')
        pos = self._locate(needle_in_table, occurrence, within, within_occurrence)
        try:
            a, b, _ = self._table(pos)
        except HwpxError:
            raise HwpxError(f"{needle_in_table!r} is not inside a table") from None
        tbl = self.section[a:b]
        old = self._caption_of(tbl)
        if not old and above != "ignore":
            over = self._para_above(a)
            words = " ".join(_plain(_own(self.section[over[0]:over[1]])).split()) if over else ""
            if above == "absorb" and not words:
                raise HwpxError("there is no paragraph with text right above that table")
            if above == "absorb" or _TITLE_PARA.match(words):
                return self._retitle(over, text, text_color)
            if _TITLE_MAYBE.match(words):
                raise HwpxError(f"the paragraph above that table may be its title: {words[:60]!r}; "
                                'pass above="absorb" to rewrite it, above="ignore" to leave it and '
                                "add a caption")
        new = self._with_caption(tbl, text, tbl[old[0]:old[1]] if old else None, text_color)
        self.section = self.section[:a] + new + self.section[b:]
        self._touch(a)
        return self

    def insert_table_after(self, needle, rows, occurrence=None, like=None, like_occurrence=None,
                           within=None, within_occurrence=None, caption=None, inline=None,
                           **kw):
        """Put a new table right after the body-level block holding `needle`.

        `rows` is a list of lists of strings, as hwpx-build's table() takes it;
        "\\n" inside a cell starts a new paragraph there. Keyword arguments are
        passed through (widths_mm, header, size, face, head_fill, align,
        page_break). The table spans the document's own text width.

        `like` names a table already in the document (a needle in it, or in
        its caption) whose look the new one takes — fonts, cell paragraphs,
        borders and shading, read from its head row and a body row. Without
        it the look is hwpx-build's (함초롬바탕 or whatever the header's first
        first font is), which beside a form's own tables is a different font.

        `caption` is the new table's title, as a real table caption
        (hp:caption) in the shape of `like`'s — or, without one there, of the
        first caption in the document. Not a paragraph above the table: the
        form's titles are captions, and one that is not looks the same until
        the table moves.

        `inline` is 글자처럼 취급. An anchored table that does not fit at the
        foot of a page moves to the next, and the text AFTER it fills the space
        and prints ahead of it; an inline one keeps its place, but is never
        split. By default the table is what `like`'s is, unless it is taller
        than half a page, and anchored without `like`.
        """
        if inline not in (None, True, False):
            raise HwpxError("inline is True, False or None")
        text_color = kw.pop("text_color", "#000000")
        _, b = self._block_with_gap(self._locate(needle, occurrence, within, within_occurrence))
        look = sample = None
        if like is not None:
            la, lb, _ = self._table(self._locate(like, like_occurrence))
            model = self.section[la:lb]
            look, cap = self._look_of(model), self._caption_of(model)
            sample = model[cap[0]:cap[1]] if cap else None
        para, tbl = self._new_tbl(rows, **kw)
        new = tbl
        if look:
            new = self._fit_rows(self._wear(tbl, look, kw.get("header", True), text_color))
        if caption is not None:
            new = self._with_caption(new, caption, sample, text_color)
        if inline is None and like is not None:
            pos = re.search(r"<hp:pos\b[^>]*/>", model)
            tall = int(re.search(r'<hp:sz [^>]*\bheight="(\d+)"', new).group(1))
            inline = bool(pos and 'treatAsChar="1"' in pos.group(0)
                          and tall <= self._body_height() / 2)
        if inline:
            # The paragraph's space-after counts under an inline table, so the
            # outer margin goes back to the 1 mm hwpx-build gives one.
            new = new.replace('treatAsChar="0"', 'treatAsChar="1"', 1)
            new = re.sub(r'(<hp:outMargin\b[^>]*\bbottom=")\d+', r"\g<1>283", new, count=1)
        para = para.replace(tbl, new, 1)
        self.section = self.section[:b] + para + self.section[b:]
        return self

    def replace_table(self, needle_in_table, rows, occurrence=None, keep_look=True,
                      within=None, within_occurrence=None, **kw):
        """Swap the table holding `needle_in_table` for a new one, in place.

        The shape may differ — the one change the row tools cannot make, since
        `add_table_row` only ever adds a row of the same width. Only the
        hp:tbl is swapped: the paragraph around it stays, and the new table
        keeps the old one's id, placement (글자처럼 취급, alignment, outer
        margins) and CAPTION. A form's "[표Ⅰ-2] … (예시)" is usually a real
        table caption (hp:caption), not a first row; the needle may be in it,
        and its text is edited afterwards like any other (drop the "(예시)").
        Without `widths_mm` the new table takes the old one's width.

        With `keep_look` (the default) the new cells wear the old table's look:
        the head row the old head row's font, paragraph shape, borders and
        shading; body rows a body row's, the last of them with the old table's
        bottom rule (and nothing else of its last row, which is often a boxed
        "합계" cell).
        `size`/`face`/`head_fill` then have no effect. `keep_look=False` gives
        hwpx-build's look instead.
        """
        text_color = kw.pop("text_color", "#000000")
        pos = self._locate(needle_in_table, occurrence, within, within_occurrence)
        try:
            ta, tb, _ = self._table(pos)
        except HwpxError:
            raise HwpxError(f"{needle_in_table!r} is not inside a table") from None
        old = self.section[ta:tb]
        head = old[:old.index("<hp:inMargin")] if "<hp:inMargin" in old else old[:200]
        width = int(re.search(r'<hp:sz width="(\d+)"', head).group(1))
        _, tbl = self._new_tbl(rows, width=width, **kw)
        if keep_look:
            tbl = self._fit_rows(self._wear(tbl, self._look_of(old), kw.get("header", True),
                                            text_color))
        oid = re.match(r'<hp:tbl id="(\d+)"', old).group(1)
        tbl = re.sub(r'(<hp:tbl id=")\d+', r"\g<1>" + oid, tbl, count=1)
        for attr in ("zOrder", "textWrap", "textFlow"):
            m = re.search(r'\b%s="[^"]*"' % attr, old[:old.index(">")])
            if m:
                tbl = re.sub(r'\b%s="[^"]*"' % attr, m.group(0), tbl, count=1)
        for tag in ("hp:pos", "hp:outMargin"):
            m = re.search(r"<%s\b[^>]*/>" % tag, head)
            if m:
                tbl = re.sub(r"<%s\b[^>]*/>" % tag, m.group(0), tbl, count=1)
        cap = re.search(r"<hp:caption\b.*?</hp:caption>", head, re.S)
        if cap:
            new_w = re.search(r'<hp:sz width="(\d+)"', tbl).group(1)
            c = re.sub(r'\blastWidth="\d+"', f'lastWidth="{new_w}"', cap.group(0), count=1)
            i = tbl.index("/>", tbl.index("<hp:outMargin")) + 2
            tbl = tbl[:i] + c + tbl[i:]
        self.section = self.section[:ta] + tbl + self.section[tb:]
        self._touch(ta)
        return self

    def _edit_row(self, pos, index, fn):
        """Replace row `index` of the table around `pos`: fn(col, cell) → cell."""
        ta, _, spans = self._table(pos)
        if not 0 <= index < len(spans):
            raise HwpxError(f"the table has {len(spans)} rows; no row {index}")
        a, b = (ta + x for x in spans[index])
        row = self.section[a:b]
        for x, y in reversed(_top_spans(row, "<hp:tc ", "</hp:tc>")):
            row = row[:x] + fn(self._geom(row[x:y])[1], row[x:y]) + row[y:]
        self.section = self.section[:a] + row + self.section[b:]
        return self

    def _row_cols(self, pos, index):
        ta, _, spans = self._table(pos)
        if not 0 <= index < len(spans):
            raise HwpxError(f"the table has {len(spans)} rows; no row {index}")
        row = self.section[ta + spans[index][0]:ta + spans[index][1]]
        return [self._geom(row[x:y])[1] for x, y in _top_spans(row, "<hp:tc ", "</hp:tc>")]

    def fill_table_row(self, needle_in_table, row_index, values, color=None,
                       overwrite=False, occurrence=0, char_pr=None, restyle=False):
        """Fill row `row_index` (0 is the first) of the table holding the needle.

        For a table whose only text is its header: there is no label beside the
        blanks for fill_cell() to find. `values` is one per cell, or
        {colAddr: text}; "\\n" starts a new paragraph. A cell that has text is
        refused unless `overwrite`, and nothing is written if any is.

        Text takes the charPr the blank cell holds. Where that is a 1 pt
        squeezer (issue #35) it takes the row's other value cells' instead;
        `char_pr` names one outright.

        Overwriting a cell whose text is in more than one look — a value line
        and the form's own "※" note under it — is refused unless `restyle`:
        the rebuilt cell is in one look, the first line's (#37). append_run()
        adds to a line and leaves the note as it is.
        """
        pos = self._find(needle_in_table, occurrence)
        vals = self._by_col(values, self._row_cols(pos, row_index), f"row {row_index}")
        ta, tb, _ = self._table(pos)
        near = (self.section[ta:tb], row_index)
        return self._edit_row(pos, row_index, lambda col, c: self._set_cell(
            c, vals[col], color, overwrite, f"row {row_index}, column {col}", char_pr, near,
            restyle)
            if vals.get(col) not in (None, "") else c)

    def fill_cell(self, label, text, col=1, color=None, occurrence=0,
                  overwrite=False, char_pr=None, restyle=False):
        """Write `text` into column `col` of the row whose label cell holds `label`.

        Filling a FORM is not adding a row. The cells already exist and are
        empty, and what a form needs is the cell BESIDE a label — which is why
        `add_table_row` does not cover it. Pass a list for several paragraphs
        in the one cell.

        The cell is chosen by its `hp:cellAddr colAddr`, not by its position
        among the row's cells, so a row carrying a merged cell still resolves.
        Its subList is rebuilt as exactly ONE paragraph per item: a blank
        template cell may already hold several empty paragraphs, and writing
        into only the first leaves the others sitting under the text (rule 4).

        Refuses a cell that already has text unless `overwrite=True` — a form
        is filled once, and silently replacing an answer is worse than failing.

        `char_pr` and the 1 pt blanks, `restyle` and a cell in more than one
        look: as in fill_table_row().
        """
        ra, rb = self._span("<hp:tr>", "</hp:tr>", self._find(label, occurrence))
        row = self.section[ra:rb]
        for ca, cb in _top_spans(row, "<hp:tc ", "</hp:tc>"):
            if self._geom(row[ca:cb])[1] == col:
                break
        else:
            raise HwpxError(f"the row holding {label!r} has no cell at colAddr={col}")
        ta, tb, spans = self._table(ra + 1)
        index = next(y for y, (a, _) in enumerate(spans) if ta + a == ra)
        cell = self._set_cell(row[ca:cb], text, color, overwrite, f"cell at colAddr={col}",
                              char_pr, (self.section[ta:tb], index), restyle)
        self.section = self.section[:ra] + row[:ca] + cell + row[cb:] + self.section[rb:]
        return self

    # ---------------------------------------------------------------- shading

    def _shaded(self, bf_id, color):
        """Id of a borderFill like `bf_id` with only its fill changed."""
        key = (bf_id, color and color.upper())
        if key not in self._fills:
            m = re.search(r'<hh:borderFill\b[^>]*?\bid="%s".*?</hh:borderFill>' % bf_id,
                          self.header, re.S)
            if not m:
                raise HwpxError(f"borderFill id={bf_id} not found")
            new = _append_id(self.header, "borderFill")
            blk = re.sub(r'\bid="\d+"', f'id="{new}"', m.group(0), count=1)
            blk = re.sub(r"<hc:fillBrush>.*?</hc:fillBrush>", "", blk, flags=re.S)
            if color:
                blk = blk.replace("</hh:borderFill>",
                                  f'<hc:fillBrush><hc:winBrush faceColor="{color}" hatchColor="#999999" '
                                  'alpha="0"/></hc:fillBrush></hh:borderFill>')
            self.header = re.sub(r'(<hh:borderFills itemCnt=")(\d+)',
                                 lambda k: k.group(1) + str(int(k.group(2)) + 1), self.header, count=1)
            self.header = self.header.replace("</hh:borderFills>", blk + "</hh:borderFills>", 1)
            self._fills[key] = str(new)
        return self._fills[key]

    def shade_cells(self, label, cols, color, row_offset=0, occurrence=0):
        """Shade cells of the row `row_offset` below the one holding `label`.

        A Gantt bar is cell shading, not text. `cols` are colAddr values
        (`range(12, 18)`), `color` "#RRGGBB" or None to clear. Each cell keeps
        its own borders: its borderFill is copied with only the fill changed,
        as clone_charpr() does for a text colour.
        """
        pos = self._find(label, occurrence)
        ta, _, spans = self._table(pos)
        index = next(y for y, (a, b) in enumerate(spans) if a <= pos - ta < b) + row_offset
        cols, have = set(cols), self._row_cols(pos, index)
        if cols - set(have):
            raise HwpxError(f"row {index} has no cell at colAddr {sorted(cols - set(have))}; it has {have}")

        def paint(col, cell):
            if col not in cols:
                return cell
            return re.sub(r'\bborderFillIDRef="(\d+)"',
                          lambda m: f'borderFillIDRef="{self._shaded(m.group(1), color)}"', cell, count=1)
        return self._edit_row(pos, index, paint)

    # -------------------------------------------------------- empty paragraphs

    def empty_after(self, heading, occurrence=0):
        """The empty paragraphs a form left under `heading`, in order.

        Dicts of start, end, paraPr, charPr and `bullet` (the automatic head
        their shape gives them: BULLET, NUMBER, OUTLINE or NONE). Stops at the first
        paragraph with text, a table or a picture — the next section.
        """
        s, out = self.section, []
        _, pos = self._para_span(self._find(heading, occurrence))
        while s.startswith("<hp:p ", pos):
            a, b = self._para_span(pos + 6)
            para, pos = s[a:b], b
            if _plain(para).strip() or "<hp:tbl " in para or "<hp:pic " in para:
                break
            run = re.search(r'<hp:run charPrIDRef="(\d+)"', para)
            if not run or "<hp:ctrl>" in para or "<hp:secPr" in para:
                continue
            pp = re.search(r'paraPrIDRef="(\d+)"', para).group(1)
            m = re.search(r'<hh:paraPr\b[^>]*?\bid="%s".*?</hh:paraPr>' % pp, self.header, re.S)
            head = re.search(r'<hh:heading type="(\w+)"', m.group(0)) if m else None
            out.append({"start": a, "end": b, "paraPr": pp, "charPr": run.group(1),
                        "bullet": head.group(1) if head else "NONE"})
        return out

    def fill_empty_after(self, heading, lines, accept, color=None, occurrence=0,
                         char_pr=None):
        """Write `lines` into the empty paragraphs a form left under `heading`.

        Writing into them keeps the automatic bullet, the indent and the number
        of lines the form's author chose. `accept` lists the paraPr ids to fill
        — see empty_after() — because spacer paragraphs sit among the body ones
        and would take the first line. Raises, writing nothing, if there are
        fewer such paragraphs than lines, or if those lines are under 5 pt
        (issue #35) and `char_pr` does not say what to write them in.
        """
        lines, accept = list(lines), {str(x) for x in accept}
        found = self.empty_after(heading, occurrence)
        slots = [x for x in found if x["paraPr"] in accept]
        if len(slots) < len(lines):
            raise HwpxError(f"{len(lines)} lines for {len(slots)} empty paragraphs under {heading!r} "
                            f"with paraPr in {sorted(accept)}; there are "
                            f"{[(x['paraPr'], x['bullet']) for x in found]}")
        char_pr, size = self._known_charpr(char_pr), _charpr_heights(self.header)
        tiny = sorted({x["charPr"] for x in slots[:len(lines)]
                       if size.get(x["charPr"], HAIRLINE) < HAIRLINE})
        if tiny and char_pr is None:
            raise HwpxError(f"the empty paragraphs under {heading!r} hold charPr {tiny}, under "
                            f"{HAIRLINE / 100:g} pt; pass char_pr= with one that can be read")
        for x, text in reversed(list(zip(slots, lines))):
            para = self.section[x["start"]:x["end"]]
            cp = char_pr or x["charPr"]
            cp = self.clone_charpr(cp, color) if color else cp
            new = para[:para.index(">") + 1] + _RUN.format(cp=cp, t=_esc(text)) + "</hp:p>"
            self._dropped += para.endswith(_LINESEG_END)
            self.section = self.section[:x["start"]] + new + self.section[x["end"]:]
        return self

    # --------------------------------------------------------------- pictures

    def _next_item_id(self) -> str:
        """An `imageN` id no BinData file or manifest item already uses."""
        used = set(re.findall(r'<opf:item id="([^"]+)"', self.hpf or ""))
        used |= {Path(n).stem for n in self._names if n.startswith("BinData/")}
        used |= {i for i, _ in self._new_bins}
        n = 1 + max((int(m.group(1)) for u in used
                     for m in [re.fullmatch(r"image(\d+)", u)] if m), default=0)
        return f"image{n}"

    def _next_inst_id(self) -> int:
        """One above every object id and instid in the section.

        Hangul gives each table, picture and control a large id of its own; a
        duplicate passes every check here and is the kind of thing Hangul
        resolves by dropping one of the two.
        """
        # Object ids only: a paragraph's id is a different counter, and new
        # paragraphs carry 2147483648 (2^31), which would push the maximum
        # out of range.
        ids = {int(x) for x in re.findall(
            r'<hp:(?!p\b)\w+\b[^>]*?\b(?:id|instid|instId)="(\d+)"', self.section)}
        ids = {i for i in ids if i < 2 ** 31 - 1}
        n = max(ids, default=1000000) + 1
        while n >= 2 ** 31 - 1 or n in ids:      # at the top of the range: find a gap
            n = (n + 7919) % (2 ** 31 - 1) or 1000000
        return n

    def _pic_run(self, png, width_mm, char_pr) -> str:
        hb = _builder()
        if self.hpf is None:
            raise HwpxError(f"{self.src.name}: no {HPF} to register a picture in")
        png = Path(png)
        if not png.exists():
            raise HwpxError(f"image not found: {png}")
        px_w, px_h = hb.png_size(png)          # raises on anything but PNG
        w = int(round(width_mm * MM))
        h = int(round(w * px_h / px_w))
        item = self._next_item_id()
        self._new_bins.append((item, png))
        pic = hb.pic_xml(self._next_inst_id(), item, w, h, png.name)
        return f'<hp:run charPrIDRef="{char_pr}">{pic}</hp:run>'   # rule 4: in a run

    def insert_image_after(self, needle, png, width_mm=120, para_pr=None,
                           style_id=None, char_pr=None, occurrence=0, after_block=False):
        """Put a PNG in a new paragraph after the one holding `needle`.

        Inside a table cell the paragraph goes into that cell;
        `after_block=True` puts it after the whole table instead, and a needle
        in a caption needs that. Its paragraph,
        style and character properties are the anchor paragraph's unless given
        — pass the paraPr of a centred paragraph to centre the picture. The
        image file and its manifest entry are written by save().
        """
        pos = self._find(needle, occurrence)
        _, end = self._after(pos, needle, after_block)
        a, b = self._para_span(self._find(needle, occurrence))
        anchor = self.section[a:b]
        m = re.match(r'<hp:p\b[^>]*paraPrIDRef="(\d+)"[^>]*styleIDRef="(\d+)"', anchor)
        cp = re.search(r'<hp:run charPrIDRef="(\d+)"', anchor)
        pp = para_pr or (m.group(1) if m else "0")
        sid = style_id or (m.group(2) if m else "0")
        run = self._pic_run(png, width_mm, char_pr or (cp.group(1) if cp else "0"))
        self.section = (self.section[:end] + _PARA.format(pp=pp, sid=sid, body=run)
                        + self.section[end:])
        return self

    def fill_cell_image(self, label, png, col=1, width_mm=None, occurrence=0,
                        overwrite=False):
        """Put a PNG into column `col` of the row whose label cell holds `label`.

        The form-filling counterpart of fill_cell(): the cell is chosen by its
        colAddr, refused if it already has text unless `overwrite`, and its
        subList rebuilt as one paragraph holding the picture. Without
        `width_mm` the picture is as wide as the cell inside its margins.
        """
        ra, rb = self._span("<hp:tr>", "</hp:tr>", self._find(label, occurrence))
        row = self.section[ra:rb]
        for ca, cb in _top_spans(row, "<hp:tc ", "</hp:tc>"):
            addrs = re.findall(r'<hp:cellAddr colAddr="(\d+)"', row[ca:cb])
            if addrs and int(addrs[-1]) == col:
                break
        else:
            raise HwpxError(f"the row holding {label!r} has no cell at colAddr={col}")
        cell = row[ca:cb]
        sl = cell.index(">", cell.index("<hp:subList")) + 1
        se = cell.rindex("</hp:subList>")
        inner = cell[sl:se]
        if not overwrite:
            had = "".join(re.findall(r"<hp:t>(.*?)</hp:t>", inner, re.S)).strip()
            if had or "<hp:pic" in inner:
                raise HwpxError(f"cell at colAddr={col} is not empty; pass overwrite=True")
        pr = re.search(r'paraPrIDRef="(\d+)" styleIDRef="(\d+)"', inner)
        cp0 = re.search(r'<hp:run charPrIDRef="(\d+)"', inner)
        if not (pr and cp0):
            raise HwpxError("cell has no paragraph to copy its look from")
        if width_mm is None:
            cw = int(re.findall(r'<hp:cellSz width="(\d+)"', cell)[-1])
            mg = re.findall(r'<hp:cellMargin left="(\d+)" right="(\d+)"', cell)
            pad = sum(map(int, mg[-1])) if mg else 1020
            width_mm = max(cw - pad - 100, 100) / MM    # 100 HU short of the margin
        run = self._pic_run(png, width_mm, cp0.group(1))
        body = _PARA.format(pp=pr.group(1), sid=pr.group(2), body=run)
        row = row[:ca] + cell[:sl] + body + cell[se:] + row[cb:]
        self.section = self.section[:ra] + row + self.section[rb:]
        return self

    def add_memo(self, anchor, body, author="", number=None, shape_id="65535",
                 created="2026-01-01T00:00:00Z"):
        """Attach a margin memo to `anchor`.

        A memo is NOT an `hp:memo` element: it is an `hp:fieldBegin type="MEMO"`
        carrying the text in a subList, with `fieldBegin … anchor … fieldEnd`
        wrapping the span, all inside one `hp:run`. With shape_id 65535 (the
        default shape) no `hh:memoProperties` is needed, so header styles are
        untouched.

        `anchor` must sit inside a single `<hp:t>`; check with runs_in() first.
        """
        n = number if number is not None else self._next_memo_number()
        fid, fieldid = 1238470000 + n, 623209000 + n
        memo = (
            f'<hp:ctrl><hp:fieldBegin id="{fid}" type="MEMO" name="" editable="1" '
            f'dirty="1" zorder="{n}" fieldid="{fieldid}" metaTag="">'
            '<hp:parameters cnt="7" name="">'
            '<hp:integerParam name="Prop">0</hp:integerParam>'
            f'<hp:stringParam name="Command">MEMO/{shape_id}/{n}/0/0/{author}/\\;;</hp:stringParam>'
            f'<hp:stringParam name="ID">memo{n}</hp:stringParam>'
            f'<hp:integerParam name="Number">{n}</hp:integerParam>'
            f'<hp:stringParam name="Author">{author}</hp:stringParam>'
            f'<hp:stringParam name="MemoShapeIDRef">{shape_id}</hp:stringParam>'
            f'<hp:stringParam name="CreateDateTime">{created}</hp:stringParam>'
            '</hp:parameters>'
            '<hp:subList id="" textDirection="HORIZONTAL" lineWrap="BREAK" vertAlign="TOP" '
            'linkListIDRef="0" linkListNextIDRef="0" textWidth="0" textHeight="0" '
            'hasTextRef="0" hasNumRef="0">'
            '<hp:p id="0" paraPrIDRef="44" styleIDRef="13" pageBreak="0" columnBreak="0" '
            f'merged="0"><hp:run charPrIDRef="64"><hp:t>{_esc(body)}</hp:t></hp:run></hp:p>'
            '</hp:subList></hp:fieldBegin></hp:ctrl>'
        )
        end = f'<hp:ctrl><hp:fieldEnd beginIDRef="{fid}" fieldid="{fieldid}"/></hp:ctrl>'
        # The section holds the text escaped ("&lt;", "&amp;"), so the anchor is
        # looked for, and written back, in that form — unescaped, an anchor
        # with "&" or "<" was not found, or was written as broken XML.
        xa = _esc(anchor)
        m = re.search(r"<hp:t>([^<]*?)%s([^<]*?)</hp:t>" % re.escape(xa), self.section)
        if not m:
            raise HwpxError(f"{anchor!r} is not inside a single <hp:t> — see runs_in()")
        pre = f"<hp:t>{m.group(1)}</hp:t>" if m.group(1) else ""
        post = f"<hp:t>{m.group(2)}</hp:t>" if m.group(2) else ""
        self.section = (self.section[:m.start()]
                        + pre + memo + f"<hp:t>{xa}</hp:t>" + end + post
                        + self.section[m.end():])
        self._touch(m.start())
        return self

    def memos(self):
        """Every margin memo, in document order — the reading side of add_memo().

        Each is a dict: number, author, created, body (paragraphs joined with
        "\n"), anchor (the text the memo marks), para (the paragraph it sits
        in), id, and problem. Hangul's own markup, as a reviewer leaves it:

        - the span is `fieldBegin … fieldEnd beginIDRef="<id>"`, paired by id
          — every memo in one file can carry the same `fieldid`, and Hangul
          writes no `id` on fieldEnd;
        - memos nest: one memo's span can hold another memo whole, so the
          anchor leaves out the inner memo's body but keeps the text it marks.

        A memo whose span cannot be found gets anchor None and says why in
        `problem`, never an empty string — an empty anchor would read as "a
        memo on nothing" when the reading itself failed.
        """
        s, out = self.section, []
        for m in re.finditer(r'<hp:fieldBegin\b[^>]*\btype="MEMO"[^>]*>', s):
            fid = re.search(r'\bid="([^"]*)"', m.group(0)).group(1)
            close = s.index("</hp:fieldBegin>", m.end()) + len("</hp:fieldBegin>")
            head = s[m.end():close]
            param = lambda n: (re.search(r'<hp:\w+Param name="%s">([^<]*)</hp:\w+Param>' % n, head)
                               or [None, None])[1]
            sub = re.search(r"<hp:subList\b.*</hp:subList>", head, re.S)
            body = _plain(sub.group(0)) if sub else ""
            num = param("Number")
            item = {"number": int(num) if num and num.isdigit() else num,
                    "author": html.unescape(param("Author") or ""),
                    "created": param("CreateDateTime"), "body": body,
                    "anchor": None, "para": None, "id": fid, "problem": None}
            ends = [e for e in re.finditer(
                r'<hp:fieldEnd\b[^>]*\bbeginIDRef="%s"[^>]*/>' % re.escape(fid), s)]
            if not ends:
                item["problem"] = f"no fieldEnd with beginIDRef={fid}"
            elif len(ends) > 1:
                item["problem"] = f"{len(ends)} fieldEnds with beginIDRef={fid}"
            elif ends[0].start() < m.start():
                item["problem"] = "fieldEnd comes before its fieldBegin"
            else:
                item["anchor"] = _plain(s[close:ends[0].start()])
            a, b = self._para_span(m.start())
            item["para"] = _plain(s[a:b])
            out.append(item)
        return out

    def _next_memo_number(self):
        ns = [int(x) for x in re.findall(r'<hp:stringParam name="ID">memo(\d+)</hp:stringParam>',
                                         self.section)]
        return max(ns, default=0) + 1

    # ---------------------------------------------------------------- finish

    def strip_linesegarray(self, extra_needles=()):
        """Drop the stale line-layout cache from every paragraph touched. REQUIRED.

        `hp:linesegarray` records where each line of a paragraph breaks. Edit the
        paragraph and leave it, and Hangul refuses the file with *"문서가 손상되었거나
        변조되었을 가능성이 있습니다 / [문서 보안 설정]을 [낮음]으로 설정해야 합니다"*.
        Copying one from a sibling to fill the gap is the same error. Removing it
        makes Hangul lay the paragraph out afresh on open.

        Run this LAST — after memos. A memo turns its paragraph into a touched
        one, so stripping before inserting leaves exactly those paragraphs stale.

        Each edit already drops the cache of the paragraph it changes; this
        sweeps up anything marked in colour, memo paragraphs, and paragraphs
        holding `extra_needles`. Returns how many were dropped this session.
        """
        targets = [m.start() for cid in self._marked
                   for m in re.finditer(f'charPrIDRef="{cid}"', self.section)]
        targets += [m.start() for m in re.finditer('type="MEMO"', self.section)]
        for needle in extra_needles:
            targets += [m.start() for m in re.finditer(re.escape(_esc(needle)), self.section)]
        spans = sorted({self._para_span(p) for p in targets})
        for a, b in reversed(spans):
            self._touch(a + 6)
        return self._dropped

    def save(self, out_path):
        """Rewrite the archive, replacing only the parts that changed.

        Every other entry — BinData images, Preview, META-INF — is carried over
        with its original ZipInfo, so nothing but the edited XML differs.

        Do NOT append to a copy with ZipFile(..., "a"): zipfile APPENDS a second
        entry under the same name instead of replacing, leaving the stale copy
        in the archive for a reader to find first.
        """
        out = Path(out_path)
        if out.resolve() == self.src.resolve():
            raise HwpxError("refusing to overwrite the source; write to a new path")
        self._flush_pending()
        replaced = {SECTION: self.section.encode("utf-8"),
                    HEADER: self.header.encode("utf-8")}
        # Pictures added this session: their files and manifest entries go in
        # the same rewrite, never in a second pass over the saved archive.
        if self._new_bins:
            items = "".join(
                f'<opf:item id="{i}" href="BinData/{i}.png" media-type="image/png" '
                'isEmbeded="1"/>' for i, _ in self._new_bins)
            self.hpf = self.hpf.replace("</opf:manifest>", items + "</opf:manifest>", 1)
            replaced[HPF] = self.hpf.encode("utf-8")
        with zipfile.ZipFile(self.src) as zin, \
                zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as zout:
            for info in zin.infolist():
                data = replaced.get(info.filename)
                zout.writestr(info, zin.read(info.filename) if data is None else data)
            for i, png in self._new_bins:
                zout.writestr(f"BinData/{i}.png", png.read_bytes())
        self._names |= {f"BinData/{i}.png" for i, _ in self._new_bins}
        self._new_bins = []
        return out

    @staticmethod
    def verify(path, expect_memos=None, against=None):
        """Structural checks. Passing them does NOT mean Hangul will open it.

        LibreOffice cannot load .hwpx, so there is no way to render or open the
        result here. Report these as structural checks, never as "it opens".

        `against` is the file this one was made from. Given it, "restyled"
        lists the paragraphs whose words are the same in both and whose look
        is not (#37) — a file alone cannot say what it looked like before.
        Without it "restyled" is None: not looked at, not clean.
        """
        path = Path(path)
        r = {"zip_ok": None, "xml_ok": None, "charpr_count_match": None,
             "charpr_dup_ids": None, "stale_linesegarray": None, "memos": None,
             "images": None, "opens_in_hangul": None}
        with zipfile.ZipFile(path) as z:
            r["zip_ok"] = z.testzip() is None
            names = z.namelist()
            section = z.read(SECTION).decode("utf-8")
            header = z.read(HEADER).decode("utf-8")
            hpf = z.read(HPF).decode("utf-8") if HPF in names else ""
            others = {n: z.read(n).decode("utf-8") for n in names
                      if re.fullmatch(r"Contents/section\d+\.xml", n) and n != SECTION}
            try:
                ET.fromstring(section.encode())
                ET.fromstring(header.encode())
                r["xml_ok"] = True
            except ET.ParseError as e:
                r["xml_ok"] = f"ParseError: {e}"
        # A table or a picture has to sit inside an hp:run. delete_block() and
        # replace_table() cut and paste whole paragraphs, and a cut that left a
        # control behind outside a run passed every other check here while
        # Hangul read the file as damaged (issue #28). Read from the tree: the
        # nearest hp:run or hp:p above each control must be a run. A regex
        # over runs cannot do it — a run holding a grouped object or a table
        # holds runs of its own, and Hangul's own files were flagged.
        r["controls_outside_run"] = _controls_outside_run(section)
        # A value hwpx-build fills in only when it writes its own section
        # (the gap under a table). Copied out of the builder without that step
        # it reached the file as bottom="@@GAP@@" and passed every check here.
        # What a FORM leaves to fill is another matter, and for a filled form
        # the one that counts: this key used to be the line above alone, and
        # answered 0 for a report whose 16 목차 lines all said page 0 (#31).
        bodies = [section, *others.values()]
        # One table's title inside another's caption: every other check passed
        # it, and it showed only on the page (#32).
        caps = [_captions(b) for b in bodies]
        r["captions"] = {"count": sum(c["count"] for c in caps),
                         "multi_paragraph": [m for c in caps for m in c["multi_paragraph"]],
                         "two_titles": [m for c in caps for m in c["two_titles"]],
                         "title_above": []}
        r["build_sentinels_left"] = sum(len(re.findall(r'="@@\w+@@"', b)) for b in bodies)
        found, toc, probes = [], {"lines": 0, "zero": 0, "blank": 0}, []
        for b in bodies:
            probe = Hwpx.__new__(Hwpx)
            probe.section = b
            probes.append(probe)
            # The same accident in its other shape: the old title left in the
            # paragraph above, the new one made a caption (#33).
            r["captions"]["title_above"] += probe._titled_twice()
            try:
                found += probe.form_placeholders(blank_cells=False)
            except HwpxError:
                found = None
                break
            for slot in probe.toc_page_slots():
                toc["lines"] += 1
                toc["blank"] += slot["page"] == ""
                toc["zero"] += slot["page"] != "" and slot["page"].strip("0") == ""
        r["form_placeholders"] = found
        r["toc_pages"] = toc if found is not None else None
        r["placeholders_left"] = (None if found is None else
                                  len(found) + r["build_sentinels_left"])
        r["placeholders_not_assessed"] = list(NOT_ASSESSED)
        # Text in a letter shape too small to read: the form's 1 pt blanks,
        # written into. The words are all there, so a text extract passes it
        # too (#35).
        hair = [_hairline_text(b, header) for b in bodies]
        r["hairline_text"] = None if None in hair else [h for x in hair for h in x]
        # Empty cells beside a label: counted apart, as a form may leave some
        # blank on purpose (#38).
        try:
            r["blank_cells"] = sum(len(p._blank_cells(labels=False)) for p in probes)
        except HwpxError:
            r["blank_cells"] = None
        # What the page would show and no structural check sees (#36):
        # a table fixed to the paper that grew past it, a table that cannot
        # split and is taller than a page.
        try:
            doc = Hwpx(path)
            lay = {"pinned_past_page": [], "cannot_split": []}
            for b in bodies:
                doc.section = b
                for k, v in doc._layout().items():
                    lay[k] += v
            r["layout"] = lay
        except (HwpxError, ET.ParseError, AttributeError, ValueError):
            r["layout"] = None
        r["layout_not_assessed"] = [
            "where pages break and what page a paragraph is on — page_map() reads that from "
            "a file Hangul saved",
            "text cut off inside a cell of fixed height",
            "a picture or text box past the page",
            "overruns of 5 mm or less (Hangul-saved forms have tables 1–3.5 mm taller than "
            "their page body)"]
        r["restyled"] = None
        if against is not None:
            with zipfile.ZipFile(against) as z:
                old_h = z.read(HEADER).decode("utf-8")
                old = [z.read(n).decode("utf-8") for n in sorted(z.namelist())
                       if re.fullmatch(r"Contents/section\d+\.xml", n)]
            was, now = {}, {}
            for b in old:
                for k, v in (_looks(b, old_h) or {}).items():
                    was.setdefault(k, set()).update(v)
            for b in bodies:
                for k, v in (_looks(b, header) or {}).items():
                    now.setdefault(k, set()).update(v)
            r["restyled"] = [{"text": k[:60], "new_looks": len(now[k] - was[k])}
                             for k in now if k in was and now[k] - was[k]]
        blocks = re.findall(r"<hh:charPr\b.*?</hh:charPr>", header, re.S)
        cnt = int(re.search(r'<hh:charProperties itemCnt="(\d+)">', header).group(1))
        ids = [re.match(r'<hh:charPr\b[^>]*?id="(\d+)"', b).group(1) for b in blocks]
        r["charpr_count_match"] = (cnt == len(blocks))
        r["charpr_dup_ids"] = len(ids) - len(set(ids))
        begins = [re.search(r'\bid="(\d+)"', t).group(1) for t in
                  re.findall(r'<hp:fieldBegin\b[^>]*\btype="MEMO"[^>]*>', section)]
        r["memos"] = {"count": len(begins),
                      # paired by beginIDRef wherever it sits among the attributes
                      "all_paired": all(re.search(r'<hp:fieldEnd\b[^>]*\bbeginIDRef="%s"' % b,
                                                  section) for b in begins)}
        if expect_memos is not None:
            r["memos"]["expected"] = expect_memos
            r["memos"]["ok"] = (len(begins) == expect_memos)
        # A memo paragraph that still carries a line cache is the state Hangul
        # rejects. Other edited paragraphs cannot be identified from the file
        # alone, so this checks the ones that can be.
        probe = Hwpx.__new__(Hwpx)
        probe.section = section
        stale = 0
        for m in re.finditer('type="MEMO"', section):
            a, b = probe._para_span(m.start())
            if section[a:b].endswith(_LINESEG_END):
                stale += 1
        r["stale_linesegarray"] = stale
        r["duplicate_zip_entries"] = len(names) - len(set(names))
        # Pictures: the file, its manifest item and the body's reference are
        # three separate things, and a picture missing any one of them passes
        # every other check here and fails only in Hangul.
        files = {n for n in names if n.startswith("BinData/")}
        manifest = dict(re.findall(r'<opf:item id="([^"]+)" href="(BinData/[^"]+)"', hpf))
        refs = set(re.findall(r'binaryItemIDRef="([^"]+)"', section))
        r["images"] = {
            "files": len(files), "manifest": len(manifest), "referenced": len(refs),
            "pictures": len(re.findall(r"<hp:pic\b", section)),
            "ref_not_in_manifest": sorted(refs - set(manifest)),
            "manifest_without_file": sorted(i for i, h in manifest.items() if h not in files),
            # Counted structurally (see controls_outside_run). Counting pictures
            # that open right after a run's tag flagged Hangul's own forms,
            # where a run holds text before its picture.
            "pic_outside_run": (r["controls_outside_run"] or {}).get("pic"),
        }
        # A reference to an id the header lacks, or a merge that leaves a hole,
        # passes every check above.
        r["unresolved_refs"] = {}
        for kind in ("borderFill", "charPr", "paraPr"):
            have = set(re.findall(r'<hh:%s\b[^>]*?\bid="(\d+)"' % kind, header))
            miss = set(re.findall(r'\b%sIDRef="(\d+)"' % kind, section)) - have
            if miss:
                r["unresolved_refs"][kind] = sorted(miss, key=int)
        n = re.search(r'<hh:borderFills itemCnt="(\d+)"', header)
        r["borderfill_count_match"] = None if not n else (
            int(n.group(1)) == len(re.findall(r"<hh:borderFill ", header)))
        try:
            hb = _builder()
            r["table_grid"] = hb.HwpxBuilder._grid_report(section)
            r["parapr_branch_mismatch"] = hb._branch_mismatch(header)
            r["header_id_order"] = hb._id_order(header)
        except HwpxError:               # hwpx-build is not beside this skill: not checked
            r["table_grid"] = r["parapr_branch_mismatch"] = r["header_id_order"] = None
        r["images"]["ok"] = not (r["images"]["ref_not_in_manifest"]
                                 or r["images"]["manifest_without_file"]
                                 or r["images"]["pic_outside_run"])
        return r


if __name__ == "__main__":
    import json
    args = [a for a in sys.argv[1:] if not a.startswith("--")]
    if len(args) != 1:
        sys.exit("usage: hwpx_edit.py <file.hwpx> [--memos]   # colour usage, or the memos")
    if "--memos" in sys.argv:
        print(json.dumps(Hwpx(args[0]).memos(), ensure_ascii=False, indent=1))
    else:
        for color, use in Hwpx(args[0]).color_usage().items():
            print(f"{color:10s} runs {use['runs']:5d}  chars {use['chars']:7d}")
