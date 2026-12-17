# OWPML notes — writing a body

What `hwpx-build` had to get right, as observed in documents produced by Hangul
2024 and by reading back what this library writes. Nothing here is from the
published spec. `../../hwpx-edit/reference/OWPML-NOTES.md` covers the structures
you meet when *editing*; these are the ones you only meet when *building*.

## Which parts must agree

Four places describe the same document and all four have to say the same thing:

```
Contents/section0.xml   body — references charPr/paraPr/borderFill ids and
                        binaryItemIDRef image ids
Contents/header.xml     the tables those ids index into, each wrapped in a
                        container carrying itemCnt
Contents/content.hpf    the package manifest — one opf:item per BinData file
BinData/*               the image bytes
```

A `binaryItemIDRef` with no matching `opf:item` is the quiet failure: the XML
parses, the structure checks out, and the figure is simply absent when the file
opens. `verify()` resolves every reference against the manifest for that reason.

`itemCnt` is not decorative either. Append a `charPr` without bumping
`<hh:charProperties itemCnt="…">` and the trailing entries are ignored, so a run
pointing at one falls back to something else — a size and colour you did not ask
for, with no error.

## `hp:secPr` lives in the first paragraph

Page size and margins are not a child of `hs:sec`. They sit inside the first
run of the first paragraph of the section:

```xml
<hs:sec …>
  <hp:p …><hp:run charPrIDRef="…"><hp:secPr …>…</hp:secPr>
       <hp:ctrl><hp:colPr id="" type="NEWSPAPER" layout="LEFT" colCount="1"
                          sameSz="1" sameGap="0"/></hp:ctrl></hp:run>
     <hp:run …><hp:t>first line of text</hp:t></hp:run></hp:p>
```

**The `colPr` is not optional.** Every Hangul-made file carries it right after
`secPr`, in the same run. Without it the file still opens and every structural
check passes, but Hangul throws the page setup away and lays the body out with
its own defaults — 30 mm sides, 20 mm top plus a 15 mm header. Measured on a
probe page set to 20 mm sides: the left margin came out at 30.2 mm, the body
148.5 mm instead of 170, and a 168 mm table Hangul had made itself, copied in
verbatim, overran the right margin by 21 mm. With the `colPr` back: 20.4 mm,
and the table inside. Until 2026-11-14 this builder wrote `secPr` alone, so
every margin passed to `page()` before then was silently dropped.

So a document cannot be empty: there has to be a paragraph for the section
properties to ride in. `_section_xml()` injects it into whatever the first block
turns out to be.

`hp:pagePr` width/height and `hp:margin` are HWPUNIT (1/7200 inch; 1 mm =
7200/25.4 ≈ 283.46). A4 is `59528 × 84186`.

## `hh:paraPr` states its margins twice

```xml
<hh:paraPr id="23" …>
  <hh:align horizontal="CENTER" vertical="BASELINE"/>
  …
  <hp:switch>
    <hp:case hp:required-namespace="…/HwpUnitChar">
      <hh:margin><hc:intent …/><hc:left …/><hc:right …/><hc:prev …/><hc:next …/></hh:margin>
      <hh:lineSpacing type="PERCENT" value="160" unit="HWPUNIT"/>
    </hp:case>
    <hp:default>
      … the same two elements again …
    </hp:default>
  </hp:switch>
  <hh:border borderFillIDRef="1" offsetLeft="0" … />
```

The `hp:switch` picks a branch by namespace support. Replace only the first
`hh:margin` — the obvious thing a `re.sub(..., count=1)` does — and a reader
taking the `hp:default` branch sees the template's values. The symptom is an
indent or line spacing that "did not take", with nothing wrong in the file.

`hc:intent` is the first-line indent; negative gives a hanging indent.
`hc:prev` / `hc:next` are space before/after in 1/100 pt.

## `hh:charPr`

`height` is points × 100. Bold and italic are empty elements, not attributes,
and they sit between `hh:offset` and `hh:underline`:

```xml
<hh:charPr id="8" height="2000" textColor="#000000" … borderFillIDRef="1">
  <hh:fontRef hangul="4" latin="4" …/><hh:ratio …/><hh:spacing …/>
  <hh:relSz …/><hh:offset …/>
  <hh:bold/><hh:italic/>
  <hh:underline …/><hh:strikeout …/><hh:outline …/><hh:shadow …/>
```

`fontRef` values are ids into `hh:fontfaces`, which is per language
(`HANGUL`, `LATIN`, …) with its own id space per `hh:fontface`. Setting all
seven slots to the same id works when the two tables list the same faces in the
same order, which is what Hangul writes.

`borderFillIDRef` on a `charPr` is character shading; on a `paraPr`'s
`hh:border` it is paragraph shading and borders.

`hh:border`'s `offsetLeft/Right/Top/Bottom` are the box's **inner** margin —
how far the shading and the rules sit outside the text. The **outer** margin,
the gap to the neighbouring paragraph, is `hc:prev` / `hc:next` in `hh:margin`.
Reaching for the offsets to push a heading away from the body is the natural
mistake and makes the box fatter instead.

## `hh:borderFill`

One element carries both the four edges and the fill:

```xml
<hh:borderFill id="2" …>
  <hh:slash …/><hh:backSlash …/>
  <hh:leftBorder type="NONE" width="0.1 mm" color="#000000"/>
  … right, top, bottom …
  <hh:diagonal …/>
  <hc:fillBrush><hc:winBrush faceColor="none" hatchColor="#999999" alpha="0"/></hc:fillBrush>
```

`faceColor="none"` is no fill. A table needs at least two: one with all four
edges `SOLID` for the grid, one with a `faceColor` for the header row.

## Control objects live in a run

`hp:tbl` and `hp:pic` are not paragraph-level elements. They sit where a run of
text would sit:

```xml
<hp:p …>
  <hp:run charPrIDRef="12"><hp:t>표 3-1. 설명</hp:t></hp:run>
  <hp:run charPrIDRef="13"><hp:tbl …>…</hp:tbl></hp:run>
</hp:p>
```

Put one directly under `hp:p` and nothing complains — the XML is well-formed,
the element is present, and a reader walking the tree for `hp:tbl` finds it and
prints its rows. Hangul drops it silently on open. It was a missing table in a
document whose every check passed that turned this up.

## Tables

With `treatAsChar="1"` the table flows as a character in its paragraph — far
less to get right than anchoring it.

```xml
<hp:tbl rowCnt="3" colCnt="4" cellSpacing="0" borderFillIDRef="…" …>
  <hp:sz width="…" widthRelTo="ABSOLUTE" height="…" heightRelTo="ABSOLUTE" protect="0"/>
  <hp:pos treatAsChar="1" …/><hp:outMargin …/><hp:inMargin …/>
  <hp:tr>
    <hp:tc … borderFillIDRef="…">
      <hp:subList …><hp:p …>…</hp:p></hp:subList>
      <hp:cellAddr colAddr="0" rowAddr="0"/>
      <hp:cellSpan colSpan="1" rowSpan="1"/>
      <hp:cellSz width="…" height="…"/>
      <hp:cellMargin left="510" right="510" top="141" bottom="141"/>
```

`cellAddr` is zero-based and must be dense and correct — it is the grid, not a
hint. `cellSz height` and the column widths are layout; widths should sum to the
table's `hp:sz width`. A row is NOT reliably grown to its text on open: in the
Android Hancom viewer (which the author finds normally agrees with desktop
Hangul) two-line cells at 160% line spacing in 7 mm rows printed over both
rules, 2026-12-17. So `table()` writes
each row's height from its text — n lines × size × spacing, less the spacing
under the last line, plus the top and bottom cell margins, never below 2000 —
and the table's `hp:sz height` as their sum.

## Images

Inline is much simpler than floating. `treatAsChar="1"` on `hp:pos`, and the
offset/wrap/rendering matrices can all be identity:

```xml
<hp:run charPrIDRef="…">
  <hp:pic id="…" zOrder="0" numberingType="PICTURE" …>
    <hp:offset x="0" y="0"/>
    <hp:orgSz width="W" height="H"/><hp:curSz width="W" height="H"/>
    <hp:flip …/><hp:rotationInfo …/>
    <hp:renderingInfo><hc:transMatrix e1="1" e2="0" e3="0" e4="0" e5="1" e6="0"/>…</hp:renderingInfo>
    <hc:img binaryItemIDRef="image1" bright="0" contrast="0" effect="REAL_PIC" alpha="0"/>
    <hp:imgRect>… four corners at 0,0 → W,H …</hp:imgRect>
    <hp:imgClip left="0" right="W" top="0" bottom="H"/>
    <hp:inMargin …/><hp:imgDim dimwidth="W" dimheight="H"/><hp:effects/>
    <hp:sz width="W" height="H" …/>
    <hp:pos treatAsChar="1" …/><hp:outMargin …/><hp:shapeComment>…</hp:shapeComment>
```

`W`/`H` are HWPUNIT, so the pixel size of the file only matters for keeping the
aspect ratio. PNG dimensions come out of the IHDR at bytes 16–24 — no imaging
library needed.

The manifest entry is separate and easy to forget:

```xml
<opf:item id="image1" href="BinData/image1.png" media-type="image/png" isEmbeded="1"/>
```

(`isEmbeded`, with one `d` — that is how Hangul spells it.)

## Starting from a template

Dropping the template's own `BinData/` and `Preview/` matters. Carrying its
images over leaves files nothing references, and carrying its `Preview/` leaves
a thumbnail and preview text describing a document that no longer exists —
which is what a file manager and Hangul's own open dialog show.

## Header entries are found by position

A paragraph whose paraPr carried id 60 but sat at position 51 of
`hh:paraProperties` lost its formatting, while the identical shape at the
position its id named worked. Every list in a Hangul-made header numbers its
entries from a fixed first id (0; 1 for borderFill, numbering, bullet) without
gaps, so the id and the position agree there and the difference never shows —
until something inserts an entry mid-list or appends one with the next free
number in a file whose ids have gaps. Five files on this machine have such
gaps; none was saved by Hangul.

## `hp:default` holds twice `hp:case`

In `hh:paraPr`'s `hp:switch`, the `hp:case` (required namespace
`…/2016/HwpUnitChar`) and the `hp:default` both carry a full `hh:margin`; in
Hangul's files the default's values are twice the case's. Desktop Hangul and
its Android viewer read the case. Writing the default at twice the case, as
`parapr()` now does, left a builder document's hanging bullet and numbered
items as they were, in the Android viewer and in desktop Hangul (2026-12-17).

## `hc:intent` negative is 내어쓰기, not a pulled-out first line

Measured on a cell whose lines were written `left = 5.6 mm, intent = -5.6 mm`
(Word's reading: first line at 0, the rest at 5.6): Hangul drew the first line
at about 5 mm and the rest at about 10 mm — the first line at the left margin,
the others |intent| further in. Hangul-made files agree: of the hanging
paragraphs on this machine the most common shapes are `left=0` with
`intent=-3600`, `-2600`, `-2800`. So a hanging indent of H starting at L is
written `left = L, intent = -H`, and `parapr()` converts from Word's
convention (`left_mm` = where the second line starts) to that.
