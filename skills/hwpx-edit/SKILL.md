---
name: hwpx-edit
description: Edit a Hangul .hwpx document in place without Hangul or LibreOffice — insert paragraphs, append runs, add table rows, mark revisions in colour, attach margin memos. Use when asked to revise, annotate or mark up a .hwpx/.hwp file, when a Korean report or form has to be updated programmatically, or when a hwpx you produced is rejected by Hangul as "문서가 손상되었거나 변조되었을 가능성이 있습니다".
---

# hwpx-edit

A `.hwpx` is a zip of OWPML XML. Copy the archive, swap only
`Contents/section0.xml` (and `header.xml` when styles change), and formatting
plus BinData images survive byte-for-byte — no Hangul, no LibreOffice, no
conversion loss.

`scripts/hwpx_edit.py` is the library. Standard library only, Python 3.8+.

## The five rules

Each one is a failure that shipped before it was understood. Breaking any of
them produces a file that passes every structural check and still fails.

**1. Strip `hp:linesegarray` from every paragraph you touch, and strip it last.**
It caches where each line of a paragraph breaks. Edit the text and leave it, and
Hangul refuses the file: *"문서가 손상되었거나 변조되었을 가능성이 있습니다. 이
문서를 불러오려면 [문서 보안 설정]을 [낮음]으로 설정해야 합니다."* Filling the
gap with a copy from a sibling paragraph is the same error. Remove it and Hangul
lays the paragraph out afresh on open, giving the paragraph as many lines as its
text now needs. Adding a memo makes its paragraph a touched one,
so `strip_linesegarray()` runs **after** `add_memo()`, never before.
([Hancom forum](https://forum.developer.hancom.com/t/hwpx-section0-xml/2414))

Each edit now drops the cache of the paragraph it changes, as it changes it.
Found afterwards — by colour, by memo, by `extra_needles` — an edit in the
paragraph's original colour was missed, and `append_run()` without `color` left
exactly the stale cache this rule is about. Only the paragraph's own cache
goes, the last in it: matching from the first one cut a table out of the
paragraph holding it. `strip_linesegarray()` stays, last, for the rest.

**2. Find the innermost paragraph, not the outermost.**
`hp:p` nests — table cells and memo subLists hold their own — so
`<hp:p .*?</hp:p>` cannot find a boundary, and a depth scan that returns the
*outermost* match makes a paragraph holding a table swallow the entire table —
stripping the line cache from every cell in it. `_para_span()` returns
the innermost, and only the tail `linesegarray` (after all runs, before
`</hp:p>`) is removed.

**3. Count the colours already in the document before choosing one.**
`color_usage()` first, then `pick_unused_color()`. Reusing a colour the file
already carries does more than blur the distinction: if the charPr you clone is
already that colour, the clone is a no-op and Hangul merges your run into the
neighbouring original on its next save, concatenating both into a single
`<hp:t>` — after which the two cannot be separated.

**4. Rebuild a cloned table cell as exactly one paragraph.**
A template cell may hold several. Replace only the first and the rest survive,
their text running straight on from the value you wrote. `fill_cell()` follows
the same rule when it writes into an empty form cell: the cell's subList is
rebuilt as exactly one paragraph per item you pass, whatever empty paragraphs
the form left in it.

**5. Never append to a copied archive with `ZipFile(..., "a")`.**
zipfile appends a *second* entry under the same name rather than replacing, and
a reader may take the stale one. `save()` rewrites the archive, carrying every
untouched entry over with its original `ZipInfo`.

## Use

```python
from hwpx_edit import Hwpx

doc = Hwpx("report.hwpx")
doc.color_usage()                      # {'#000000': {...}, '#FF0000': {...}}
mark = doc.pick_unused_color()         # '#FF00FF'

doc.runs_in("공동연구 수행중")          # see run boundaries before anchoring
doc.append_run("공동연구 수행중", " 후속 논문 1편을 게재하였음.", color=mark)
doc.insert_paragraph_after("향후 계획", "신규 항목.", "231", "20", "67", color=mark)
doc.split_run("111", "논문 ", "10", "편임. ", color=mark)   # recolour one value
doc.add_table_row("기존 셀 텍스트", ["11", "값", ...], color=mark)
doc.fill_cell("온라인프로그램 대체 가능 여부",       # a form: the cell beside a label
              ["○ 대체 불가함. …", "○ 포스터 세션 …"])  # one paragraph per item
doc.fill_empty_after("목적", ["첫 줄", "둘째 줄"], accept=(26, 27))   # blank lines under a heading
doc.fill_table_row("일자", 1, ["1주차", "도착", "안전교육", "본부"])      # a row with no label
doc.insert_table_row_after("기존 과업", {0: "새 과업", 25: "담당"})      # mid-table, merges kept
doc.shade_cells("기존 과업", range(13, 19), "#FFA500", row_offset=2)     # a Gantt bar
doc.insert_image_after("결과 요약", "fig1.png", width_mm=150)   # a picture after a paragraph
doc.fill_cell_image("첨부 그림", "fig2.png", col=1)             # an empty cell, at its width
doc.delete_block("긴 서술형")                    # a form's 【작성방법】 box, table and all
doc.replace_table("[표Ⅰ-2]", [["단계", "교과목"], ["기초", "…"]])  # any shape; caption kept
doc.insert_table_after("[표Ⅰ-2]", rows, like="[표Ⅰ-2]", caption="[표Ⅰ-3] …")  # titled, same look
doc.replace_text("(예시)", "", within="[표Ⅰ-2]")   # text inside one run, that caption only
doc.form_placeholders()                          # what the form still leaves to fill
doc.cells("교과목명")                             # a table's cells: row, col, text, blank
doc.page_map()                                   # pages, from a copy Hangul saved
doc.set_toc_pages([1, 1, 2, 4])                  # 목차 pages, as read in Hangul or page_map()
doc.add_memo("3,500천원", "집계표의 합계와 맞지 않습니다.", author="reviewer")

doc.strip_linesegarray()               # REQUIRED, last
doc.save("report_revised.hwpx")
Hwpx.verify("report_revised.hwpx", expect_memos=1, against="report.hwpx")
```

An anchor must lie inside a single `<hp:t>`. Call `runs_in()` when a match
fails — the string probably straddles two runs.

## Filling a form

A form is filled, not extended: its cells exist and are empty, and what it
needs is the cell beside a label. `fill_cell(label, text, col=1)` finds the row
whose cell holds `label` and writes into the cell at column `col`.

- **The column is the cell's `hp:cellAddr colAddr`**, not its position among
  the row's cells, so a row with a merged cell still resolves. A cell's own
  address is the *last* `cellAddr` inside it — any earlier one belongs to a
  table nested in the cell — and its subList closes last for the same reason.
- **A list is one paragraph per item**, each taking the paragraph and character
  properties of the cell's first paragraph, so the form's own alignment and
  face carry over.
- **A cell that already has text is refused** unless `overwrite=True`. A form
  is filled once; quietly replacing an answer is worse than failing.
- **A blank cell in a 1 pt letter shape is written in a readable one.** Forms
  squeeze a blank row with an empty paragraph in a 100-height (1 pt) charPr;
  the syllabus form has 58 such cells and not one holds text. Text written
  there came out 1 pt — 42 cells of a submission — and passed `verify()` and
  `pdftotext` alike, since every letter was there (#35). A cell whose charPr is
  under 5 pt now takes the charPr the row's other value cells use (else the
  table's blank cells, else its cells, labels last: a row's first cell and
  bold text). `char_pr=` on `fill_cell`, `fill_table_row`, `add_table_row`,
  `insert_table_row_after` names one outright; `fill_empty_after` raises
  instead of guessing, and takes `char_pr=` too. Seen in the Android Hancom
  viewer by a person (2027-01-01): the blank syllabus form with all 85 blank
  cells filled through `form_placeholders()`, the 51 that were 1 pt printed at
  the size of the cells around them, and the squeezed rows grown to their
  text with no row height set here. The same run shows what the blank-cell
  list is not: a spacer cell beside a section title is in it ("1. 강좌 및
  담당교수" → a cell to fill), and the empty rows under a header are not.
- **A cell in more than one look is not rebuilt unless `restyle=True`.** A
  value line in 11 pt bold over the form's own "※ … 참고" note in 9 pt (three
  runs) came back as four paragraphs in 11 pt bold: the cell is rebuilt in its
  first paragraph's look, and not one letter changed, so no check saw it
  (#37). Overwriting such a cell raises and lists its lines with their
  shapes. Add to the value line with `append_run()` instead — the note stays
  as it was — or pass `restyle=True` when one look is what you want.
- Rows and cells are found by depth, not by regex: a cell can hold a table, so
  `<hp:tr>.*?</hp:tr>` finds the wrong boundary.

Confirmed in Hangul 2024 by a person (2026-11-16): a 6 × 3 form
(「공무국외출장 관련 자료 제출」) with five cells filled, two to four `○`
items each — opens without a dialog, every item on its own line, the form's
justified 11 pt 맑은 고딕 kept, borders and shading unchanged.

### Blanks with no label beside them

- **Empty lines under a heading.** `empty_after(heading)` lists them with their
  `paraPr` and automatic bullet; `fill_empty_after(heading, lines, accept)`
  writes into those whose paraPr is in `accept`, keeping the bullet, the indent
  and the number of lines the form allows. `accept` is required: spacer
  paragraphs sit among the body ones and would take the first line.
- **A table whose only text is its header.** `fill_table_row(needle, index,
  values)` — one value per cell, or `{colAddr: text}`.

Both refuse what already has text, and write nothing if anything is refused.

### Which cells, at which address

`doc.cells(needle_in_table)` — every table's with no needle — lists the cells
as `{"table", "row", "col", "rowspan", "colspan", "text", "blank"}`. `row` and
`col` are the cell's own address, what `fill_cell(col=)` and
`fill_table_row(row_index)` take; `table` counts from 1 in document order,
nested tables included. Reading a form's grid took a session three round trips
of its own script before this (#38).

### A paragraph shape the form does not have

`clone_parapr(src_id, left_mm=…, first_mm=…, align=…, heading=…)` copies a
paraPr and changes only what is given — a hanging indent, most often, when the
form has none to reuse. `left_mm`/`first_mm` follow Word's convention (first
line at left + first, the rest at left) and are written as Hangul encodes
them, in `hp:case` and doubled in `hp:default`. Pass the id to
`insert_paragraph_after()`. The copy goes at the end of the list with its
position as its id: Hangul finds paraPrs by position, and a shape inserted
mid-list or given another number is read as a different one — the paragraph
looks as if its indent was ignored. `verify()["header_id_order"]` names a list
where that has happened.

### Rows and shading

`add_table_row()` appends after the last row; `insert_table_row_after(needle,
values)` copies the row holding `needle` in right after it. When that row's
label spans several rows — a Gantt task over a plan row and an actual row — the
whole block is copied, so no merge is cut, and a wider merge grows over the
copy. `rows=` sets the block where a wider merge starts in the same row.

`shade_cells(label, cols, color, row_offset=…)` changes only the fill: each
cell's borderFill is copied and its borders kept. `color=None` clears; a copied
row brings its shading along, so clear it first.

A label that occurs in several tables needs `occurrence=`: the first match may
be in another table.

### Whole blocks: delete, insert, replace a table

The row tools above only ever change a table that is already there and already
the right width. Filling an official form needs three more things, and without
them the work ends in **redrawing the form by hand** — which passes every check
here and differs only when someone holds it beside the original (issue #28).

```python
doc.delete_block("긴 서술형")                    # the 【작성방법】 box, table and all
doc.replace_table("[표Ⅰ-2]", rows)              # a "(예시)" table → yours, any shape
doc.replace_text("(예시)", "", within="[표Ⅰ-2]")   # …its caption without "(예시)"
doc.insert_table_after("1.1. 교과목 기본 정보", rows)  # a table where the form left room
```

- `delete_block(needle)` removes the **body-level** paragraph holding `needle`,
  so a box whose text sits inside a cell goes with its table. When that
  paragraph holds anything else — the page setup (`hp:secPr`), another
  control, text of its own, a second table — only the table goes and the
  rest stays. What was removed is listed in `doc.deleted`, so read it: a
  needle that also occurs on the cover deletes the cover's table.
- `replace_table(needle, rows)` swaps the **`hp:tbl` only**. The new table
  keeps the old one's id, placement (글자처럼 취급, alignment, outer margins)
  and **caption**: a form's "[표Ⅰ-2] … (예시)" is usually a real table caption
  (`hp:caption`), not a first row — the needle may be in it, and
  `replace_text()` edits it afterwards. Without `widths_mm` the new table
  takes the old one's width, which is also what fits a table inside a cell.
  The shape may differ: that is the one change `add_table_row()` cannot make.
- `insert_table_after()` puts an anchored table after the block holding the
  needle, across the document's own text width (its own page size and
  margins — not A4).
- The table XML is **hwpx-build's**, imported rather than reimplemented. The
  builder is handed this header as it stands (clones waiting for `save()`
  written in first), so the ids it gives its new charPr/paraPr/borderFill are
  the positions they take here. Pasted with a source's own ids, a table points
  at whatever the target holds under those numbers — other borders, other
  fonts — and every structural check still passes.
- **The look is the form's.** `replace_table()` dresses the new cells in the
  old table's: the head row in the old head row's font, paragraph shape,
  borders and shading, body rows in a body row's (`keep_look=False` for the
  builder's own look). Each is read per column — first, middle and last
  cell — not once per row: a form's label column is often a bullet-less,
  bold paragraph beside bulleted text columns, and one shape for the whole
  row put a bullet on every label (#30). A bullet paragraph the form drew
  without a hanging indent comes across as it is — its wrapped lines start
  at the cell's left edge, as in the form. The last row takes only the old table's **bottom
  rule**, not its last row's borders: that row is often one boxed "합계"
  cell, and copied whole it drew side rules the rows above did not have.
  `insert_table_after(..., like="[표Ⅱ-1.1]")` does the same from any table
  already in the document. Without either the table is in the builder's look —
  함초롬바탕 against a form drawn in 휴먼명조, a difference only someone
  holding the two side by side sees. (The Android viewer has no 휴먼명조 and
  draws the form's tables in a Gothic, so there the difference looked like
  serif against sans.)
- **The text colour is not part of the look.** A form writes its "(예시)" rows
  in blue to mark them as something to replace, and wearing the sample's charPr
  unchanged published OUR content in placeholder blue — every body row of a
  replaced [표Ⅰ-2] came out `#0000FF`, caught by a person in the viewer.
  `keep_look`/`like=` recolour to black; `text_color="#RRGGBB"` picks another,
  `text_color=None` inherits the sample's.
- **Row heights follow the text in the look it wears.** The form's 160% line
  spacing makes a two-line cell about 10 mm tall, not the 7 mm the builder
  writes for every row, and the row is not grown to its text on open: in the
  Android Hancom viewer the replaced rubric's two-line cells printed over
  their top and bottom rules (the author finds the viewer and desktop Hangul
  normally agree). After the look is applied, each row's
  height is estimated from its cells' text, font size and line spacing (rows
  only grow, never below 7 mm).
- **A needle must say which one it means.** `delete_block`, `replace_table`,
  `insert_table_after` (and its `like=`) and `replace_text` raise when the
  needle occurs more than once, and list each place — a 목차 line is marked
  `← 목차로 보임`:

  ```
  '2. 학과 AI 융합 교육 로드맵' occurs 2 times; pass occurrence= or within= to say which:
    occurrence=0: 2. 학과 AI 융합 교육 로드맵 0  ← 목차로 보임
    occurrence=1: 2. 학과 AI 융합 교육 로드맵 (이수 체계)
  ```

  Taking the first match put a table into the table of contents and took
  "(예시)" off the wrong caption, three times in one session (#29). Pass
  `occurrence=` from that list, or `within=` (below). To delete every box,
  repeat `delete_block("【작성방법】", occurrence=0)`. Check `doc.deleted`.
- `replace_text(needle, new)` changes text inside the one run that holds it,
  keeping the run's look; a needle across two runs raises (see `runs_in()`).
  **Scope it with `within=`, not by counting.** `within=` looks only inside
  the body-level block holding THAT needle, so
  `replace_text("(예시)", "", within="[표Ⅰ-2]")` takes that table's caption
  whatever its number in the file; the block tools take `within=` too. (A
  caption is often three runs — the title, a space, "(예시)" — so the needle
  is `"(예시)"`, not `" (예시)"`.)
- `verify()` guards these: `controls_outside_run` (a table or picture whose
  nearest `hp:run`/`hp:p` above it is a paragraph, read from the XML tree) and
  `build_sentinels_left` (a builder value such as the gap under a table,
  `bottom="@@GAP@@"`, that reached the file unfilled — the first version of
  these tools wrote exactly that, and every other check passed).

- **A table's title is its caption, not a paragraph near it.** On a form the
  "[표Ⅱ-3.2] …" line is an `hp:caption` inside the table:

  ```python
  doc.insert_table_after("[표Ⅱ-3.2] AI-X", rows, like="[표Ⅱ-3.2] AI-X",
                         caption="[표Ⅱ-3.3] 검증 항목의 자동화")   # a second table, titled
  doc.set_caption("재현성", "[표Ⅱ-3.3] 새 제목")     # the table holding that cell text
  doc.insert_paragraph_after("[표Ⅱ-3.3] 검증", text, pp, sid, cp, after_block=True)
  ```

  `insert_paragraph_after()` goes next to the innermost paragraph: in a cell,
  that cell. In a caption it raises — the title of the next table went in as
  the second line of this one's, and a later replace then hit the wrong one
  (#32). `after_block=True` (also on `insert_image_after`) goes after the
  whole table. Anything put straight under an anchored table raises that
  table's bottom margin to 3 mm: the form keeps 0 there and relies on a blank
  line, and the new caption printed over the old table's bottom rule. Use
  `set_caption()`, not a regex over "[표…]": the same text
  can stand in the body or the 목차.
- **`set_caption()` also finds a title that is a paragraph above its table**
  ("[표Ⅱ-4.2] …" on the AI-X form, "표 3-1. …") and rewrites it there instead
  of adding a second title as a caption (#33). When that paragraph only might
  be the title ("표 3은 …") it raises: `above="absorb"` takes it,
  `above="ignore"` leaves it and adds a caption.
- **A new table sits the way `like`'s does** (글자처럼 취급 or anchored). An
  anchored table with no room at the foot of a page moves to the next one and
  the text after it prints ahead of it: a "※" note about the table above came
  between the two. An inline table keeps its place but never splits, so one
  taller than half a page is anchored anyway; `inline=True/False` decides it.
- `verify()["captions"]` lists captions of several paragraphs, and as
  `two_titles` those holding two tables' titles — that accident — and as
  `title_above` the tables with both a title paragraph and a caption. Several
  paragraphs alone may be meant (a form keeps its "* / **" notes in one).

### What the form still leaves to fill

Run `doc.form_placeholders()` first, as the work list, and read
`verify()["placeholders_left"]` last. A report went out four times with page
`0` on all 16 of its 목차 lines while that key said 0: it only counted the
builder's own sentinels (#31).

```python
for p in doc.form_placeholders(extra=["과목명"]):   # words this form uses as samples
    print(p["kind"], p["text"], p["runs"], p["where"])
doc.replace_text("OO", "자연과학", within="대학장 귀하", color="#000000")
doc.toc_page_slots()                    # [{"title": "Ⅰ. 총괄 개요 …", "page": "0"}, …]
doc.set_toc_pages({"Ⅰ. 총괄 개요": 1, "Ⅱ.": 4})     # or a list, one per line
doc.clear_toc_pages()                   # keep the dots, blank the numbers
```

- **Blank cells** (#38): `blank_cell` is an empty cell in a row that has text,
  with the nearest text cell to its left (else right) as its `label` and the
  `occurrence` that brings `fill_cell` to that row:
  `doc.fill_cell(p["label"], text, col=p["col"], occurrence=p["occurrence"])`.
  `label` is None when no single run holds the label's first line. Not every
  blank is to be filled — a seal box or a spacer is one too — so
  `verify()["blank_cells"]` counts them apart from `placeholders_left`, and
  `form_placeholders(blank_cells=False)` leaves them out. On the syllabus form
  all 85 reached the cell they name. On a code list of 2,500 blank cells with
  codes for labels the listing takes a minute: a label in ASCII may also sit
  in an attribute, where `fill_cell` would find it too, so it is counted in
  the whole section.
- Kinds: `blank_name` (OO, ○○, "O  O  O", 202X), `blank_date`
  ("2026년   월   일", "2026.   .   ."), `example` ((예시), <예시: …>),
  `tentative` (가칭), `choose_one` (OO학부(과)), `instruction` (【작성방법】,
  "제출 전 삭제"), `toc_page` (a page still 0), and your `extra` (found even
  spaced out, "교 과 목 명").
- **A finding is for a person to judge, and 0 is not "nothing left".** "가칭"
  may be meant. Blank lines, blank cells in a row with no text, a value due
  after a prefix ("-(항목) "), sample words in ordinary text and rows marked
  only by colour are not looked for; `verify()["placeholders_not_assessed"]`
  says so in the output. Tell the user what is left rather than deleting it.
- **목차 page numbers are plain text, not a field** — opening the file in
  Hangul does not fill them in. Nothing here lays out pages, so never invent
  them: read them with `page_map()` from a copy Hangul saved (below), ask for
  them as read in Hangul, or `clear_toc_pages()` and say they are blank.
  `verify()["toc_pages"]` counts lines, zeros, blanks.
- A form's "OO" is often a blue run of its own. `within=` picks it
  ("OO대학장" spans two runs and cannot be one needle), and `color=` stops the
  real name coming out in the sample's blue.

Seen in the Android Hancom viewer by a person (2026-12-20), on the AI-X form:
목차 numbers set (right-aligned at the end of the dots, one and two digits),
others blanked with the dots kept, and "OO"/"○○" replaced in another colour
with the text around them unchanged.

Seen there the same day: a second table inserted under a replaced one with its
own caption in the form's font, 3 mm clear of the table above, and a body
paragraph put after it with `after_block=True`; and two tables inserted
`like=` an inline one, in order across a page break, the notes after them
still after them; and a title in the paragraph above its table rewritten
there, leaving one title.

Seen in the Android Hancom viewer by a person (2026-12-17), on the AI-X
report form: two instruction boxes deleted, an inline captioned table and an
anchored one replaced with tables of another shape in the form's look, a
table inserted `like=` another, a picture inserted — the file opened and each
sat where it was put. Not yet opened in desktop Hangul.

Confirmed in desktop Hangul by a person (2026-12-04): a Hangul-saved form with
blank lines filled (automatic bullets kept), a header-only table filled, three
coloured rows added and text appended in the original colour — the edit that
used to leave a stale line cache — opened; a Gantt bar and a three-row task
inserted mid-table, merges intact.

## Pages

A `.hwpx` says nothing about pages, but a file Hangul saved carries each
line's place on its page (`hp:linesegarray`), and `doc.page_map()` reads the
pages from that (#34):

```python
m = Hwpx("saved_in_hangul.hwpx").page_map()
m["pages"]            # sheets; None when a stretch could not be settled
m["by_page"]          # [{"page": 6, "number": 1, "hidden": False, "first": "Ⅰ. 총괄 개요 …"}, …]
m["blocks"]           # each body paragraph with text: page, number, between, text
m["unsure"]           # what could not be settled, and why
```

- **It raises on a file Hangul did not save last.** Every paragraph Hangul
  saves carries a line record; one built or edited here does not, and a page
  count read from part of them would be wrong without saying so. So the order
  is: finish the edits, open and save in Hangul, read the pages from that
  copy, write them into the 목차 (`set_toc_pages`), which touches only the 목차
  lines.
- `page` counts sheets from 1; `number` is what is printed, following each
  `newNum` restart (the AI-X form restarts at sheet 6); `hidden` is a page
  whose number is hidden.
- **A table running over pages is the hard part.** Of such a table Hangul
  keeps in `hp:sz` only the part on its first page; the rows hold the whole.
  How many pages it took is read from where the next paragraph sits. When the
  next paragraph starts a new page of its own, that cannot be read: `page`
  and `number` are None from there on, `between` gives the lowest and highest,
  and `unsure` says which table. Never write a 목차 from a None.
- Checked against pages a person read: on the AI-X form the three tables
  seen in the Android viewer on printed pages 2, 4 and 16 come out there —
  counting only where the line positions fall back gives 15 for the last,
  missing a table that runs over three pages. On the 224-page NICS roadmap,
  every chapter in its typed 목차 comes out on its page up to the one table
  whose end cannot be read (page 151, 244 mm of rest on a 246 mm page) and
  is reported there.
- Raises on text in several columns. A section starting on an odd or even
  page adds an `unsure`.

## Pictures

`insert_image_after(needle, png, width_mm=…)` puts a PNG in a new paragraph
after the one holding `needle` — inside a table cell if that paragraph is in
one — taking the anchor's paragraph, style and character properties unless
given (pass a centred paragraph's `para_pr` to centre it).
`fill_cell_image(label, png, col=…)` is fill_cell() for a picture: the cell is
found by `colAddr`, refused if it has text or a picture unless `overwrite`, and
the picture is as wide as the cell inside its margins unless `width_mm` says.

A picture is three things, and these keep them together:

- **the `hp:pic`**, inside an `hp:run` (hwpx-build's rule 4) — the same XML
  `hwpx_build.pic_xml()` writes, imported rather than copied, so hwpx-build has
  to sit beside hwpx-edit;
- **the file, `BinData/imageN.png`**, with an id no existing item uses (a form
  with `image1`–`image4` gets `image5`);
- **the manifest item in `Contents/content.hpf`**.

`save()` writes the files and the manifest in the same rewrite as the section,
so nothing has to reopen the saved archive — which is where rule 5's
`ZipFile(..., "a")` failure waits. Each picture's object id is one above every
object id in the section; Hangul's own are large and a duplicate is the kind of
thing it resolves by dropping one. PNG only — the size is read from the IHDR.

`verify()` reports `images`: files, manifest items, referenced ids, pictures,
any reference not in the manifest, any manifest item without its file, any
picture outside a run, and `ok`. A picture missing one of its three parts
passes every other check here.

Confirmed in Hangul 2024 by a person (2026-11-22): a 2:1 PNG put after a body
paragraph, under the text in a table cell, and into an empty merged cell at the
cell's width — the form opened without a dialog, all three at the right
proportions, the tables intact.

## Memos

A memo is not an `hp:memo` element. It is `hp:fieldBegin type="MEMO"` carrying
its text in a subList, with `fieldBegin … anchor … fieldEnd` wrapping the span,
all inside one `hp:run`. With `MemoShapeIDRef=65535` (the default shape) no
`hh:memoProperties` is needed, so header styles stay untouched. The memo body
paragraph uses `paraPrIDRef=44 / styleIDRef=13 ("메모") / charPrIDRef=64`.

### Reading them

`memos()` is the other half: every memo in document order, as a dict —
`number`, `author`, `created`, `body`, `anchor` (the text it marks), `para` (the
paragraph it sits in), `id`, `problem`. `python3 hwpx_edit.py file.hwpx --memos`
prints them as JSON. Both `anchor` and `para` are there because a short anchor
("세 라벨") can occur in many places and a paragraph alone does not say which
part is meant.

Three things about Hangul's own memo markup that a hand-written reader gets
wrong, each found on a reviewer's file:

- **The span is paired by id.** `fieldEnd` carries `beginIDRef` and no `id` of
  its own, and every memo in a file may share one `fieldid`. A pattern
  expecting `<hp:fieldEnd id="…" beginIDRef=…` matches nothing — and because the
  bodies still read fine, every span silently came back empty.
- **Memos nest.** One memo's span can hold another memo whole; the outer
  anchor leaves out the inner memo's body and keeps the text the inner marks.
- **Text in a memo body is not the document.** A note quoting the phrase it
  marks would be found first by a plain search; `_find()` — and so every edit
  that takes a needle — skips memo bodies, and `runs_in()` and `append_run()`
  look only at the paragraph's own runs.

A memo whose span cannot be read gets `anchor: None` and the reason in
`problem` (no fieldEnd, two, or one before its fieldBegin) — never an empty
string, which would read as "a memo on nothing" when the reading failed.

Needles are matched as the reader types them: `"R&D"` finds `R&amp;D` in the
XML, and `add_memo`, `split_run` and the rest write text back escaped.

## Verifying

`Hwpx.verify()` checks: zip integrity, both XML parse, `charProperties itemCnt`
against the real count, duplicate charPr ids, duplicate zip entries, memo
field/end pairing, stale `linesegarray` on memo paragraphs, that every
picture has its file, its manifest item and a run around it, that every
borderFill, charPr and paraPr the body refers to is in the header
(`unresolved_refs`), that every table's merges cover its grid (`table_grid`),
that each header list's ids follow their order (`header_id_order`), and that
paraPr margins are doubled in `hp:default` (`parapr_branch_mismatch`) — the last
three None when hwpx-build is not beside this skill.

Three more look at what a reader would see rather than at structure:

- `hairline_text` — text in a letter shape under 5 pt, as
  `[{"where": "표1 행4 열12", "height": 100, "text": …}]` (table counted from
  1, row and column as `cells()` gives them). Blank paragraphs in such a shape
  are a form's device and are not counted. A text extract cannot see this:
  the letters are all there (#35).
- `blank_cells` — the count of `form_placeholders()`'s `blank_cell`.
- `layout` (#36) — two ways a table leaves the page, found without laying
  anything out:
  - `pinned_past_page`: a table placed on the paper or the page
    (`vertRelTo="PAPER"`/`"PAGE"`, not in the text) that is taller than the
    room below it. It cannot move on to the next page; what does not fit runs
    into the margin or off the sheet. The syllabus form is one such table: as
    filled, about 345–447 mm against 287 mm of room.
  - `cannot_split`: a table treated as one letter (`treatAsChar="1"`) or set
    not to split, taller than a page's text area.

  Heights come from Hangul's line records where a cell has them and from a
  letter-count estimate where it does not (a cell written here). That
  estimate was exact at the median of 1,809 cells Hangul laid out and 1.47
  times too tall at the 90th percentile, so an estimated finding carries
  `height_mm_low` (estimated cells divided by 1.47) and `certain`: True when
  even that does not fit. Overruns of 5 mm or less are not reported —
  Hangul-saved forms have tables 1–3.5 mm taller than their page body.
  `layout_not_assessed` lists what is not looked at: page breaks, text cut in
  a fixed-height cell, pictures and text boxes.
- `restyled` — with `against=` the file it was made from: paragraphs whose
  words are the same in both and whose look is not — paragraph shape and the
  sequence of character shapes, read as what they set (ids differ between the
  two files), colour left out, so marking a run in colour is not reported.
  Without `against` it is None, which means "not looked at" (#37).

Diff the
extracted text against a baseline too — `scripts/hwpx_text.py` renders body and
tables, so `diff` shows exactly which lines moved.

**Passing all of it does not mean the file opens.** LibreOffice cannot load
`.hwpx` (`soffice --convert-to pdf` → `source file could not be loaded`), so
nothing here can render or open the result. `verify()` returns
`opens_in_hangul: None` on purpose — that question is answered by a person
opening it in Hangul, and a structural pass must never be reported as "it
opens".

## Also here

- `scripts/hwpx_text.py` — `.hwpx` → body and table text (tables as pipe rows).
  For locating anchors and as a diff baseline. Also runnable: `hwpx_text.py f.hwpx`.
  `--with-style` prefixes each paragraph and cell with its size, face,
  weight and super/subscript (`[13.0pt 함초롬바탕]`) and puts footnotes on their own lines, so an
  edit that changed formatting but not text shows up in the diff. Without the
  flag the output is byte-for-byte what it was.
- `scripts/hwp5_text.py` — `.hwp` 5.x → text (olefile + zlib, `HWPTAG_PARA_TEXT`).
  Needs `olefile`; the rest of this skill needs nothing.
- `reference/OWPML-NOTES.md` — the structures these rules come from.
