#!/usr/bin/env python3
"""Deterministic layout-aware parser for scientific PDFs.

Pipeline: text lines -> page furniture removal -> column (gutter) detection
-> column-band reading order -> block typing -> sections / tables / formulas /
figures / references -> evidence-tagged JSON + human-readable Markdown.

Every emitted unit carries page number, block id and bbox so any statement can be
traced back to the source page.
"""
from __future__ import annotations

import argparse
import collections
import difflib
import hashlib
import json
import os
import re
import statistics
import sys
from typing import Any

import pymupdf

SCHEMA_VERSION = "1.0"
PARSER_ID = "column-band-v1"

MATH_FONT_HINTS = (
    "cmmi", "cmsy", "cmex", "cmmib", "stix", "symbol", "mtextra", "mt extra",
    "cambria math", "math", "lmroman", "texgyre", "euler",
)
MATH_CHARS = set("=<>±×÷∑∏∫√∞≈≠≤≥∂∇→←↔⇒⇔∈∉⊂⊃∪∩αβγδεζηθλμνξπρστυφχψωΓΔΘΛΞΠΣΦΨΩ")
CAPTION_MARK_RE = re.compile(
    r"^\s*(?:fig(?:ure)?|tab(?:le)?|scheme|chart|algorithm|exhibit|图|表)\.?\s*"
    r"\d+[A-Za-z]?(?:\s*\(?\s*(?:continued|cont\.?|续)\s*\)?|\s*[|.:：—–-])\s*",
    re.IGNORECASE,
)
CAPTION_RE = re.compile(
    r"^\s*(fig(?:ure)?\.?|tab(?:le)?\.?|scheme|chart|algorithm|exhibit|图|表|附图)\s*"
    r"([0-9]+[A-Za-z]?(?:[.\-][0-9]+)?)\b",
    re.IGNORECASE,
)
HEADING_NUM_RE = re.compile(r"^\s*(\d+(?:\.\d+){0,3})\.?\s+\S")
EQ_NUM_RE = re.compile(r"\(\s*(\d{1,3}[a-z]?)\s*\)\s*$")
REF_ENTRY_RE = re.compile(r"^\s*(\[\d{1,3}\]|\d{1,3}\.)\s+\S")
YEAR_RE = re.compile(r"\b(19|20)\d{2}\b")
DOI_RE = re.compile(r"\b10\.\d{4,9}/[-._;()/:A-Za-z0-9]+\b")
PAGE_NUM_RE = re.compile(r"^\s*(?:page\s*)?[-–—]?\s*\d{1,4}\s*[-–—]?\s*$", re.IGNORECASE)
TOC_LINE_RE = re.compile(r"(?:\.\s?){3,}")
REF_HEADINGS = {"references", "bibliography", "literature cited", "works cited", "参考文献"}
FRONT_LABELS = {"contents", "目录", "highlights", "graphical abstract", "article info", "articleinfo",
                "keywords", "author contributions", "declaration of competing interest"}
CJK_RE = re.compile(r"[\u3400-\u9fff\u3040-\u30ff]")
LATIN_RE = re.compile(r"[A-Za-z]")
PUA_RE = re.compile(r"[\ue000-\uf8ff\ufffd]")


# --------------------------------------------------------------------------- #
# small helpers
# --------------------------------------------------------------------------- #
def norm_text(s: str) -> str:
    s = s.replace("\u00a0", " ").replace("\u3000", " ")
    s = s.replace("\u00ad", "-")
    s = re.sub(r"(?<=[0-9A-Za-z\u3400-\u9fff])[\u2010\u2011\u2012\u2013](?=[0-9A-Za-z\u3400-\u9fff])", "-", s)
    s = re.sub(r"[ \t]+", " ", s)
    return s.strip()


def text_recall(got: str, want: str) -> float:
    """Order-insensitive completeness: how many of the page's characters made it out.

    Multiset recall, not SequenceMatcher: a correct two-column reading order is a
    legitimate permutation of the raw text layer and would score as 0 under a
    sequence comparison.
    """
    a = collections.Counter(clean_for_match(got))
    b = collections.Counter(clean_for_match(want))
    total = sum(b.values())
    if not total:
        return 1.0
    return sum(min(a[k], b[k]) for k in b) / total


def clean_for_match(s: str) -> str:
    s = norm_text(s).lower()
    s = re.sub(r"\d+", "#", s)
    return re.sub(r"[^0-9a-z#\u3400-\u9fff]", "", s)


def short_hash(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def bbox_of(item: dict) -> list[float]:
    return [round(v, 2) for v in item["bbox"]]


def overlap_ratio(a: list[float], other: pymupdf.Rect) -> float:
    r = pymupdf.Rect(a)
    inter = pymupdf.Rect(r)
    inter.intersect(other)
    area = abs(r)
    return 0.0 if area <= 0 else abs(inter) / area


def style_of(span: dict) -> dict:
    flags = int(span.get("flags", 0))
    font = str(span.get("font", ""))
    return {
        "font": font,
        "size": float(span.get("size", 0)),
        "bold": bool(flags & 16) or "bold" in font.lower() or "black" in font.lower() or "heavy" in font.lower(),
        "italic": bool(flags & 2) or "italic" in font.lower() or "oblique" in font.lower(),
        "superscript": bool(flags & 1),
    }


# --------------------------------------------------------------------------- #
# line extraction
# --------------------------------------------------------------------------- #
def join_spans(spans: list[dict], size: float) -> str:
    """Concatenate runs, inserting a space only where the glyph gap asks for one."""
    out = ""
    prev = None
    limit = 0.06 * max(size, 1.0)
    for span in spans:
        text = span["text"]
        if prev is not None and text and out and not out[-1].isspace() and not text[0].isspace():
            gap = span["bbox"][0] - prev["bbox"][2]
            cjk_pair = CJK_RE.match(text[0]) and CJK_RE.match(out[-1])
            if gap > limit and not cjk_pair:
                out += " "
        out += text
        prev = span
    return out


def span_text_with_gaps(span: dict, size: float) -> str:
    """Rebuild a run's text, restoring spaces that exist only as glyph offsets.

    Some publisher fonts encode the word space as a positioning adjustment with
    no space glyph at all, so the extracted run reads "detectrare". The x gap
    between glyphs is the only surviving evidence, and it is unambiguous:
    in-word gaps stay near zero or negative, a word space is ~0.15 em.
    """
    chars = span.get("chars") or []
    if not chars:
        return span.get("text", "")
    limit = 0.06 * max(size, 1.0)
    out: list[str] = []
    prev = None
    for ch in chars:
        c = ch["c"]
        if prev is not None and c != " " and prev["c"] != " ":
            gap = ch["bbox"][0] - prev["bbox"][2]
            cjk_pair = CJK_RE.match(c) and CJK_RE.match(prev["c"])
            if gap > limit and not cjk_pair:
                out.append(" ")
        out.append(c)
        prev = ch
    return "".join(out)


def extract_lines(page: pymupdf.Page, pno: int) -> list[dict]:
    """Return one record per text line with geometry, style and span detail."""
    data = page.get_text("rawdict")
    lines: list[dict] = []
    for b_idx, block in enumerate(data.get("blocks", [])):
        if block.get("type") != 0:
            continue
        for l_idx, line in enumerate(block.get("lines", [])):
            spans = []
            for s in line.get("spans", []):
                rebuilt = span_text_with_gaps(s, style_of(s)["size"])
                if not rebuilt:
                    continue
                spans.append({**s, "text": rebuilt})
            visible = [s for s in spans if s["text"].strip()]
            if not visible:
                continue
            weights = [max(1, len(s["text"].strip())) for s in visible]
            size = sum(style_of(s)["size"] * w for s, w in zip(visible, weights)) / sum(weights)
            text = join_spans(spans, size)
            styled = [style_of(s) for s in visible]
            dominant = max(visible, key=lambda s: len(s["text"].strip()))
            lines.append({
                "page": pno,
                "block_no": b_idx,
                "line_no": l_idx,
                "bbox": list(line["bbox"]),
                "text": norm_text(text),
                "size": round(size, 2),
                "base_size": round(style_of(dominant)["size"], 2),
                "bold": all(s["bold"] for s in styled),
                "italic": all(s["italic"] for s in styled),
                "fonts": sorted({s["font"] for s in styled}),
                "spans": [{**style_of(s), "text": s["text"], "bbox": list(s["bbox"]),
                           "origin": list(s.get("origin", (0, 0)))} for s in spans],
                "dir": line.get("dir", (1, 0)),
            })
    return lines


def page_text_chars(page: pymupdf.Page) -> int:
    return len(page.get_text("text").strip())


def image_coverage(page: pymupdf.Page) -> float:
    area = abs(page.rect)
    if not area:
        return 0.0
    covered = 0.0
    try:
        infos = page.get_image_info()
    except Exception:
        infos = []
    for info in infos:
        r = pymupdf.Rect(info["bbox"])
        covered += abs(r)
    return min(1.0, covered / area)


def figure_regions(page: pymupdf.Page, page_rect: pymupdf.Rect) -> list[pymupdf.Rect]:
    """Regions owned by artwork, so chart axis text never enters the body stream.

    Raster images and vector fragments are clustered together; full-width and
    full-height rules are dropped first, because a page rule touching a figure
    would otherwise drag the whole page into one box.
    """
    rects: list[pymupdf.Rect] = []
    try:
        for info in page.get_image_info():
            r = pymupdf.Rect(info["bbox"])
            if abs(r) >= 0.004 * abs(page_rect):
                rects.append(r)
    except Exception:
        pass
    frag: list[pymupdf.Rect] = []
    try:
        drawings = page.get_drawings()
    except Exception:
        drawings = []
    for item in drawings:
        r = pymupdf.Rect(item["rect"])
        if r.width >= 0.7 * page_rect.width and r.height <= 3:
            continue
        if r.height >= 0.7 * page_rect.height and r.width <= 3:
            continue
        if abs(r) < 1.5:
            continue
        frag.append(r)
    if len(frag) < 8 and not rects:
        return []

    boxes = [pymupdf.Rect(r.x0 - 3, r.y0 - 3, r.x1 + 3, r.y1 + 3) for r in frag + rects]

    def merge(items: list[pymupdf.Rect], max_gap: float) -> list[pymupdf.Rect]:
        changed = True
        while changed:
            changed = False
            merged: list[pymupdf.Rect] = []
            for box in items:
                for i, cluster in enumerate(merged):
                    x_overlap = min(cluster.x1, box.x1) - max(cluster.x0, box.x0)
                    gap = max(box.y0 - cluster.y1, cluster.y0 - box.y1)
                    if cluster.intersects(box) or (x_overlap > 0.2 * min(cluster.width, box.width)
                                                   and gap <= max_gap):
                        merged[i] = cluster | box
                        changed = True
                        break
                else:
                    merged.append(box)
            items = merged
        return items

    # Panels of one figure sit a few points apart; merge them into a page band
    # before judging size, or every small plot is dropped on its own.
    bands = merge(merge(boxes, 4), 60)

    out: list[pymupdf.Rect] = []
    for band in bands:
        if abs(band) < 0.04 * abs(page_rect) or band.height < 60:
            continue
        if band.y1 < page_rect.y0 + 0.06 * page_rect.height:
            continue                      # masthead decorations
        out.append(pymupdf.Rect(band.x0 + 3, band.y0 + 3, band.x1 - 3, band.y1 - 3))
    return out


def is_decorative(line: dict, body_size: float) -> bool:
    """Barcode strips, rotated margin marks and stray digits inside artwork.

    Only fires on short, small, letter-free runs, so real text is never dropped.
    """
    text = line["text"].strip()
    if not text or len(text) > 48:
        return False
    dir_x = (line.get("dir") or (1, 0))[0]
    if abs(dir_x) < 0.85:
        return line["size"] < body_size * 0.95
    if line["size"] >= body_size * 0.95:
        return False
    if re.search(r"[A-Za-z\u3400-\u9fff]{2,}", text):
        return False
    return bool(re.fullmatch(r"[\d\s():,;.\-+*/=%°\[\]]+", text))


def _has_no_word(text: str) -> bool:
    """Panel letters, tick values and unit runs: short, letter-free or single glyph."""
    t = text.strip()
    if not t or len(t) > 12:
        return False
    return bool(re.fullmatch(r"[A-Za-z]|[-−+×÷=<>≈~.,;:()\[\]\d\s%°/·]+", t))


def _has_superscript(line: dict) -> bool:
    sizes = [s["size"] for s in line.get("spans", []) if s["text"].strip()]
    return bool(sizes) and min(sizes) <= 0.82 * max(sizes)


def merge_row_scripts(lines: list[dict]) -> list[dict]:
    """Rejoin lines the PDF split at one visual row (superscript runs, author marks).

    Nature-style author blocks emit every superscript as its own text run and
    therefore its own "line". Sorting those runs by x restores typographic order
    without inventing text. Lines are only merged inside one PDF block, so the
    two body columns are never glued together.
    """
    by_block: dict[tuple, list[dict]] = {}
    for line in lines:
        by_block.setdefault((line["page"], line["block_no"]), []).append(line)

    out: list[dict] = []
    for group in by_block.values():
        group.sort(key=lambda l: ((l["bbox"][1] + l["bbox"][3]) / 2, l["bbox"][0]))
        rows: list[list[dict]] = []
        for line in group:
            if rows:
                last = rows[-1]
                cy = (line["bbox"][1] + line["bbox"][3]) / 2
                ly = statistics.mean((l["bbox"][1] + l["bbox"][3]) / 2 for l in last)
                if abs(cy - ly) <= 0.45 * max(line["size"], *(l["size"] for l in last)):
                    last.append(line)
                    continue
            rows.append([line])

        for row in rows:
            row.sort(key=lambda l: l["bbox"][0])
            width = max(l["bbox"][2] for l in row) - min(l["bbox"][0] for l in row)
            contiguous = all(
                -3 <= b["bbox"][0] - a["bbox"][2] <= 3.0 * max(a["size"], b["size"])
                for a, b in zip(row, row[1:])
            )
            same_size = (max(l["size"] for l in row) - min(l["size"] for l in row)) <= 0.02 * max(l["size"] for l in row)
            mergeable = (
                len(row) > 1
                and contiguous
                and width < 0.8 * 595.0          # a run spanning both columns is not a row
                and (any(_has_superscript(l) for l in row) or same_size)
            )
            if not mergeable:
                out.extend(row)
                continue
            spans = [s for line in row for s in (line.get("spans") or [])]
            spans.sort(key=lambda s: (round(s["bbox"][0], 1), s["origin"][1]))
            base = max(row, key=lambda l: l["size"])
            base_size = max(s["size"] for s in spans)
            out.append({
                **base,
                "bbox": [min(l["bbox"][0] for l in row), min(l["bbox"][1] for l in row),
                         max(l["bbox"][2] for l in row), max(l["bbox"][3] for l in row)],
                "text": norm_text(join_spans(spans, base_size)),
                "spans": spans,
                "size": round(base_size, 2),
                "merged_rows": len(row),
            })
    out.sort(key=lambda l: (l["page"], l["bbox"][1], l["bbox"][0]))
    return out


# --------------------------------------------------------------------------- #
# page furniture (running head, footer, page numbers)
# --------------------------------------------------------------------------- #
def detect_furniture(pages_lines: list[list[dict]], page_rects: list[pymupdf.Rect]) -> tuple[dict, dict]:
    """Identify running heads / footers / page numbers by band + repetition."""
    n = len(pages_lines)
    candidates: list[dict] = []
    for pno, lines in enumerate(pages_lines):
        rect = page_rects[pno]
        h = rect.height
        for line in lines:
            y0, y1 = line["bbox"][1], line["bbox"][3]
            if y1 <= rect.y0 + 0.075 * h:
                band = "header"
            elif y0 >= rect.y1 - 0.065 * h:
                band = "footer"
            else:
                continue
            line = dict(line)
            line["band"] = band
            line["key"] = clean_for_match(line["text"])
            candidates.append(line)

    counters: dict[str, set] = {}
    for line in candidates:
        if len(line["key"]) >= 2:
            counters.setdefault(line["key"], set()).add(line["page"])
    need = max(2, int(round(0.4 * n))) if n >= 2 else 10 ** 9

    furniture: dict[str, dict] = {}
    kept_ids: set[tuple] = set()
    for line in candidates:
        key = line["key"]
        repeated = len(counters.get(key, ())) >= need
        page_number = bool(PAGE_NUM_RE.match(line["text"])) and len(line["text"]) <= 12
        if repeated or page_number:
            fid = f"f{pno if False else line['page']}-{line['block_no']}-{line['line_no']}"
            furniture[fid] = {
                "id": fid,
                "page": line["page"],
                "bbox": bbox_of(line),
                "text": line["text"],
                "kind": "page_number" if page_number else line["band"],
            }
            kept_ids.add((line["page"], line["block_no"], line["line_no"]))
    return furniture, {"dropped": kept_ids}


def strip_furniture(lines: list[dict], dropped: set[tuple]) -> list[dict]:
    return [l for l in lines if (l["page"], l["block_no"], l["line_no"]) not in dropped]


# --------------------------------------------------------------------------- #
# column detection
# --------------------------------------------------------------------------- #
def content_rect(lines: list[dict], page_rect: pymupdf.Rect) -> pymupdf.Rect:
    if not lines:
        return page_rect
    x0 = min(l["bbox"][0] for l in lines)
    y0 = min(l["bbox"][1] for l in lines)
    x1 = max(l["bbox"][2] for l in lines)
    y1 = max(l["bbox"][3] for l in lines)
    return pymupdf.Rect(x0, y0, x1, y1)


def is_spanning(line: dict, rect: pymupdf.Rect, gutters: list[float] | None = None) -> bool:
    width = line["bbox"][2] - line["bbox"][0]
    if rect.width <= 0:
        return False
    if gutters:
        return any(line["bbox"][0] < g - 1 and line["bbox"][2] > g + 1 for g in gutters)
    return width >= 0.58 * rect.width


def find_gutter(lines: list[dict], rect: pymupdf.Rect, min_share: float = 0.10,
                max_cross_ratio: float = 0.05) -> float | None:
    """Return the x of the column corridor, or None.

    A corridor is a vertical strip that no narrow line crosses: text either stops
    to its left or starts to its right. Lines wider than half the content area
    (titles, abstracts, display equations, captions) are allowed to cross it,
    because those are exactly the elements that separate reading bands.
    """
    if len(lines) < 6 or rect.width < 100:
        return None
    n = len(lines)
    lo, hi = int(rect.x0 + 0.12 * rect.width), int(rect.x1 - 0.12 * rect.width)
    runs: list[list[int]] = []
    run: list[int] = []
    for x in range(lo, hi + 1):
        crossing = [l for l in lines if l["bbox"][0] < x - 1 and l["bbox"][2] > x + 1]
        narrow_cross = sum(1 for l in crossing if (l["bbox"][2] - l["bbox"][0]) < 0.5 * rect.width)
        left = sum(1 for l in lines if l["bbox"][2] <= x - 1)
        right = sum(1 for l in lines if l["bbox"][0] >= x + 1)
        ok = (
            narrow_cross <= max(0, int(max_cross_ratio * n))
            and left >= max(2, int(min_share * n))
            and right >= max(2, int(min_share * n))
        )
        if ok:
            run.append(x)
        else:
            if run:
                runs.append(run)
            run = []
    if run:
        runs.append(run)
    best: tuple[int, float] | None = None
    for r in runs:
        if len(r) < 5:
            continue
        mid = (r[0] + r[-1]) / 2
        if best is None or len(r) > best[0]:
            best = (len(r), mid)
    return None if best is None else best[1]


def detect_columns(lines: list[dict], rect: pymupdf.Rect, max_cols: int = 3) -> list[float]:
    """Return sorted gutter x positions (0 gutters == single column)."""
    gutters: list[float] = []
    region = pymupdf.Rect(rect)
    min_share = 0.10
    for _ in range(max_cols - 1):
        inner = [l for l in lines if l["bbox"][0] >= region.x0 - 1 and l["bbox"][2] <= region.x1 + 1]
        g = find_gutter(inner, region, min_share=min_share)
        if g is None:
            break
        gutters.append(g)
        right_lines = [l for l in inner if l["bbox"][0] >= g + 1]
        left_lines = [l for l in inner if l["bbox"][2] <= g - 1]
        if len(right_lines) < 4 or len(left_lines) < 2:
            gutters.pop()
            break
        region = pymupdf.Rect(g + 1, region.y0, region.x1, region.y1)
        min_share = 0.35
    return sorted(gutters)


def column_of(line: dict, gutters: list[float]) -> int:
    col = 0
    for g in gutters:
        if line["bbox"][0] >= g - 1:
            col += 1
    return col


def toc_regions(lines: list[dict], rect: pymupdf.Rect) -> list[pymupdf.Rect]:
    """Dot-leader table-of-contents bands, which must not shape the column model."""
    cand = [l for l in lines if is_toc_line(l["text"])]
    if len(cand) < 3:
        return []
    cand.sort(key=lambda l: l["bbox"][1])
    bands: list[list[dict]] = []
    current = [cand[0]]
    for line in cand[1:]:
        if line["bbox"][1] - current[-1]["bbox"][3] <= 18:
            current.append(line)
        else:
            bands.append(current)
            current = [line]
    bands.append(current)
    out: list[pymupdf.Rect] = []
    for band in bands:
        if len(band) < 3:
            continue
        out.append(pymupdf.Rect(rect.x0, min(l["bbox"][1] for l in band) - 2,
                                rect.x1, max(l["bbox"][3] for l in band) + 2))
    return out


# --------------------------------------------------------------------------- #
# reading order
# --------------------------------------------------------------------------- #
def emit_band(lines: list[dict], gutters: list[float]) -> list[dict]:
    if not gutters:
        return sorted(lines, key=lambda l: (round(l["bbox"][1], 1), l["bbox"][0]))
    out: list[dict] = []
    buckets: dict[int, list[dict]] = {}
    for line in lines:
        buckets.setdefault(column_of(line, gutters), []).append(line)
    for col in sorted(buckets):
        out.extend(sorted(buckets[col], key=lambda l: (round(l["bbox"][1], 1), l["bbox"][0])))
    return out
    for col in sorted(buckets):
        out.extend(sorted(buckets[col], key=lambda l: (round(l["bbox"][1], 1), l["bbox"][0])))
    return out


def order_lines(lines: list[dict], rect: pymupdf.Rect, gutters: list[float]) -> list[dict]:
    """Column-band ordering: full-width items split the page into horizontal bands.

    Consecutive full-width lines form ONE separator band. Treating each line as
    its own separator fits a lone title but shreds a wide abstract into
    single-line bands, which then interleave with the sidebar text beside it.
    """
    spanning = [l for l in lines if is_spanning(l, rect, gutters)]
    body = [l for l in lines if not is_spanning(l, rect, gutters)]
    spanning.sort(key=lambda l: (l["bbox"][1], l["bbox"][0]))

    separators: list[list[dict]] = []
    for line in spanning:
        if separators:
            last = separators[-1]
            gap = line["bbox"][1] - max(l["bbox"][3] for l in last)
            if gap <= 0.75 * max(line["size"], 1):
                last.append(line)
                continue
        separators.append([line])

    remaining = list(body)
    ordered: list[dict] = []
    for sep in separators:
        cut = max(l["bbox"][3] for l in sep) + 0.5
        above = [l for l in remaining if l["bbox"][3] <= cut]
        remaining = [l for l in remaining if l["bbox"][3] > cut]
        ordered.extend(emit_band(above, gutters))
        ordered.extend(sorted(sep, key=lambda l: (l["bbox"][1], l["bbox"][0])))
    ordered.extend(emit_band(remaining, gutters))
    return ordered


# --------------------------------------------------------------------------- #
# block assembly
# --------------------------------------------------------------------------- #
TERMINAL = tuple(".!?:;。！？：；”’\")]")
MATH_FONT_HINTS_SET = tuple(MATH_FONT_HINTS)


def is_math_line(line: dict) -> bool:
    fonts = " ".join(line["fonts"]).lower()
    if any(h in fonts for h in MATH_FONT_HINTS_SET):
        return True
    text = line["text"]
    if len(text) < 3:
        return False
    math_count = sum(1 for ch in text if ch in MATH_CHARS)
    if math_count / len(text) >= 0.18:
        return True
    if EQ_NUM_RE.search(text) and len(text) <= 120:
        return True
    return False


def build_blocks(ordered: list[dict], page_width: float, gutters: list[float] | None = None) -> list[dict]:
    """Group consecutive ordered lines that share a PDF block into paragraphs.

    A PDF text block can straddle two columns, so a column change or an upward
    jump in y always starts a new paragraph even when block_no is unchanged.
    """
    blocks: list[dict] = []
    current: dict | None = None
    prev_line: dict | None = None
    prev_col = 0
    for line in ordered:
        col = column_of(line, gutters) if gutters else 0
        cur_base = (current or {}).get("base_size") or 0.0
        line_base = line.get("base_size") or line["size"]
        size_step = (
            current is not None
            and bool(current["lines"])
            and cur_base > 0.5
            and abs(line_base - cur_base) / cur_base >= 0.04
            and (len(line["text"]) <= 60 or len(current["lines"]) <= 2)
        )
        new_block = (
            current is None
            or line["block_no"] != current["src_block"]
            or line["page"] != current["page"]
            or col != prev_col
            or size_step
            or (prev_line is not None and line["bbox"][1] < prev_line["bbox"][1] - 1)
        )
        if new_block:
            current = {
                "src_block": line["block_no"],
                "page": line["page"],
                "bbox": list(line["bbox"]),
                "lines": [],
                "size": line["size"],
                "bold": True,
                "italic": True,
                "fonts": set(),
                "column": col,
            }
            blocks.append(current)
        current["lines"].append(line)
        prev_line = line
        prev_col = col
        b = current["bbox"]
        current["bbox"] = [min(b[0], line["bbox"][0]), min(b[1], line["bbox"][1]),
                           max(b[2], line["bbox"][2]), max(b[3], line["bbox"][3])]
        current["bold"] = current["bold"] and line["bold"]
        current["italic"] = current["italic"] and line["italic"]
        current["fonts"] |= set(line["fonts"])
        sizes = [l["size"] for l in current["lines"]]
        current["size"] = round(statistics.median(sizes), 2)
        current["base_size"] = round(statistics.median(
            [l.get("base_size") or l["size"] for l in current["lines"]]), 2)
    for block in blocks:
        text, notes = join_lines(block["lines"])
        block["raw_text"] = " ".join(l["text"] for l in block["lines"])
        block["text"] = text
        block["fonts"] = sorted(block["fonts"])
        if notes:
            block["flags"] = {"transformations": notes}
    return blocks


def join_lines(lines: list[dict]) -> tuple[str, list[str]]:
    """Join wrapped lines; report de-hyphenation count instead of hiding it."""
    out = ""
    notes: list[str] = []
    dehyphenated = 0
    for i, line in enumerate(lines):
        text = line["text"]
        if i == 0:
            out = text
            continue
        prev = out.rstrip()
        if prev.endswith("-") and text[:1].islower():
            out = prev[:-1] + text
            dehyphenated += 1
            continue
        if prev.endswith(("-", "‐", "–")) and text[:1].isalpha():
            out = prev[:-1] + text
            dehyphenated += 1
            continue
        if prev and prev[-1] in TERMINAL:
            out = prev + " " + text
        else:
            out = prev + " " + text
    if dehyphenated:
        notes.append(f"dehyphenated:{dehyphenated}")
    return norm_text(out), notes


# --------------------------------------------------------------------------- #
# typology
# --------------------------------------------------------------------------- #
def is_toc_line(text: str) -> bool:
    return bool(TOC_LINE_RE.search(text)) and text.count(".") >= 4


def body_font_size(lines: list[dict]) -> float:
    """Character-weighted mode of font sizes, ignoring dot-leader TOC lines.

    Long table-of-contents lines carry far more characters than body text and
    would otherwise drag the baseline down to the wrong size.
    """
    hist: dict[float, int] = {}
    for line in lines:
        if is_toc_line(line["text"]):
            continue
        bucket = round(line["size"] * 2) / 2
        hist[bucket] = hist.get(bucket, 0) + max(1, len(line["text"]))
    if not hist:
        return 10.0
    return max(hist.items(), key=lambda kv: kv[1])[0]


def collapse_letterspacing(text: str) -> tuple[str, bool]:
    """Undo the 'a r t i c l e i n f o' treatment used by some front matter."""
    tokens = text.split()
    if len(tokens) < 4:
        return text, False
    single = sum(1 for t in tokens if len(t) == 1)
    if single >= 0.7 * len(tokens) and all(len(t) <= 2 for t in tokens):
        return "".join(tokens), True
    return text, False


def classify_block(block: dict, ctx: dict) -> dict:
    text = block.get("text") or norm_text(" ".join(l["text"] for l in block["lines"]))
    text, _ = collapse_letterspacing(text)
    size = block["size"]
    body = ctx.get("page_sizes", {}).get(block["page"], ctx["body_size"])
    page = block["page"]
    rect = ctx["rect"]
    text_len = len(text)
    lower = text.lower().rstrip(" .")
    math_lines = sum(1 for l in block["lines"] if is_math_line(l))
    title_y = ctx.get("title_y")
    looks_like_publisher_banner = bool(re.search(r"journal homepage|contents lists available|sciencedirect|www\.", lower))
    is_title_block = title_y is not None and abs(block["bbox"][1] - title_y) < 1.5
    toc_lines = sum(1 for l in block["lines"] if is_toc_line(l["text"]))

    kind = "paragraph"
    if page == 0 and (looks_like_publisher_banner or (title_y is not None and block["bbox"][1] < title_y - 2)
                      or re.fullmatch(r"check for updates", lower)):
        kind = "banner"
    elif text[:1] in "※" or re.match(r"^[※†‡]\s*[A-Za-z]{2,6}\s*[:：]", text) and text_len < 120:
        kind = "figure_note"
    elif toc_lines >= max(1, len(block["lines"]) * 0.5):
        kind = "toc"
    elif math_lines >= max(1, len(block["lines"]) // 2) and text_len < 240:
        kind = "formula"
    elif (CAPTION_MARK_RE.match(text) or re.match(r"^\s*[图表]\s*\d", text)) and text_len < 1600:
        kind = "caption"
    elif page == 0 and is_title_block and ctx["title_id"] is None:
        kind = "title"
    elif page == 0 and ctx["title_id"] is not None and ctx["abstract_seen"] is False \
            and size <= body * 2.2 and text_len <= 320 \
            and block["bbox"][1] < rect.y0 + 0.55 * rect.height \
            and not HEADING_NUM_RE.match(text) and lower not in ("abstract", "摘要", "contents", "目录"):
        kind = "meta"
    elif lower in FRONT_LABELS:
        kind = "meta"
    elif lower in REF_HEADINGS or (lower.rstrip(":") in REF_HEADINGS):
        kind = "heading"
    elif ctx.get("in_references") and REF_ENTRY_RE.match(text):
        kind = "reference"
    elif block["bbox"][1] >= rect.y1 - 0.14 * rect.height and size <= body * 0.96 and text_len < 1500:
        kind = "footnote"
    elif text_len <= 140 and text.count(" ") <= 14 and not text.endswith((",", ";", "，")):
        if size >= body * 1.08 and not text.endswith("."):
            kind = "heading"
        elif block["bold"] and size >= body * 1.02 and not text.endswith("."):
            kind = "heading"
        elif HEADING_NUM_RE.match(text) and text_len <= 90:
            kind = "heading"

    if kind == "heading" and lower.rstrip(":").strip() in REF_HEADINGS:
        kind = "references_heading"
    return {**block, "type": kind, "text": text}


def heading_level(text: str, size: float, size_rank: dict[float, int]) -> int:
    m = HEADING_NUM_RE.match(text)
    if m:
        return min(4, m.group(1).count(".") + 1)
    return min(4, size_rank.get(round(size, 1), 1))


# --------------------------------------------------------------------------- #
# tables
# --------------------------------------------------------------------------- #
def as_cell_matrix(cells: Any, n_rows: int, n_cols: int) -> list[list[Any]]:
    """Normalise Table.cells into a row-major grid; PyMuPDF versions disagree.

    Some releases expose a flat list of bboxes, others a list of rows.
    """
    if not cells:
        return [[None] * n_cols for _ in range(n_rows)]
    first = cells[0]
    flat = (
        isinstance(first, (list, tuple))
        and len(first) == 4
        and all(isinstance(v, (int, float)) for v in first)
    )
    if flat:
        grid = [[None] * n_cols for _ in range(n_rows)]
        for idx, bbox in enumerate(cells[: n_rows * n_cols]):
            if bbox is None:
                continue
            grid[idx // n_cols][idx % n_cols] = bbox
        return grid
    return list(cells)


def table_grid_bounds(cells: list[list[Any]]) -> tuple[list[float], list[float]]:
    xs: set[float] = set()
    ys: set[float] = set()
    for row in cells:
        for cell in row:
            if cell is None:
                continue
            r = pymupdf.Rect(cell)
            xs.update({round(r.x0, 1), round(r.x1, 1)})
            ys.update({round(r.y0, 1), round(r.y1, 1)})
    return sorted(xs), sorted(ys)


def nearest_index(bounds: list[float], value: float) -> int:
    return min(range(len(bounds)), key=lambda i: abs(bounds[i] - value)) if bounds else 0


def span_of(value: float, bounds: list[float]) -> int:
    idx = 0
    for b in bounds:
        if value > b + 0.5:
            idx += 1
    return idx


def collect_tables(page: pymupdf.Page) -> list[Any]:
    """Find and lightly validate candidate tables on a page."""
    out: list[Any] = []
    try:
        found = page.find_tables()
    except Exception:
        return out
    for table in getattr(found, "tables", []):
        try:
            rows = table.extract()
        except Exception:
            continue
        if not rows or len(rows) < 2:
            continue
        non_empty = [c for row in rows for c in row if c not in (None, "") and str(c).strip()]
        if len(non_empty) < 4:
            continue
        toc_cells = sum(1 for c in non_empty if TOC_LINE_RE.search(str(c)))
        if toc_cells >= 0.4 * len(non_empty):
            continue
        if abs(pymupdf.Rect(table.bbox)) / max(1e-6, abs(page.rect)) > 0.85:
            continue
        out.append(table)
    return out


def parse_tables(page: pymupdf.Page, pno: int, captions: list[dict],
                 table_objs: list[Any] | None = None) -> list[dict]:
    tables: list[dict] = []
    objs = collect_tables(page) if table_objs is None else table_objs
    for t_idx, table in enumerate(objs):
        try:
            rows = table.extract()
        except Exception:
            continue
        non_empty = [str(c).strip() for row in rows for c in row if c not in (None, "")]
        if len(non_empty) < 4:
            continue
        area = abs(pymupdf.Rect(table.bbox)) / max(1e-6, abs(page.rect))
        if area > 0.85:
            continue
        n_rows = max(1, int(table.row_count))
        n_cols = max(1, int(table.col_count))
        matrix = as_cell_matrix(table.cells, n_rows, n_cols)
        bboxes = [b for row in matrix for b in row if b is not None]
        col_starts = sorted({round(pymupdf.Rect(b).x0, 1) for b in bboxes})
        row_starts = sorted({round(pymupdf.Rect(b).y0, 1) for b in bboxes})
        cells_out = []
        for b in bboxes:
            r = pymupdf.Rect(b)
            c_i = nearest_index(col_starts, r.x0)
            r_i = nearest_index(row_starts, r.y0)
            col_span = 1 + sum(1 for cs in col_starts if r.x0 + 0.5 < cs < r.x1 - 0.5)
            row_span = 1 + sum(1 for rs in row_starts if r.y0 + 0.5 < rs < r.y1 - 0.5)
            text = ""
            if r_i < len(rows) and c_i < len(rows[r_i]) and rows[r_i][c_i] is not None:
                text = norm_text(str(rows[r_i][c_i]))
            cells_out.append({
                "text": text,
                "bbox": [round(v, 2) for v in r],
                "row": r_i,
                "col": c_i,
                "rowspan": max(1, row_span),
                "colspan": max(1, col_span),
            })
        bbox = [round(v, 2) for v in table.bbox]
        caption = nearest_caption(bbox, captions, pno)
        md = table_to_markdown(cells_out, max(1, table.row_count), max(1, table.col_count))
        tables.append({
            "id": f"t{pno}-{t_idx}",
            "page": pno,
            "bbox": bbox,
            "n_rows": int(table.row_count),
            "n_cols": int(table.col_count),
            "cells": cells_out,
            "caption": caption.get("text") if caption else None,
            "caption_block": caption.get("id") if caption else None,
            "markdown": md,
            "continues_table_id": None,
            "status": "parsed" if len(non_empty) >= 0.5 * max(1, table.row_count * table.col_count) else "partial",
        })
    return tables


def nearest_caption(bbox: list[float], captions: list[dict], page: int | None = None) -> dict | None:
    r = pymupdf.Rect(bbox)
    best = None
    for cap in captions:
        if page is not None and cap.get("page") != page:
            continue
        c = pymupdf.Rect(cap["bbox"])
        gap = max(0.0, max(c.y0 - r.y1, r.y0 - c.y1))
        if gap <= 46 and min(c.x1, r.x1) > max(c.x0, r.x0):
            if best is None or gap < best[0]:
                best = (gap, cap)
    return None if best is None else best[1]


def table_to_markdown(cells: list[dict], n_rows: int, n_cols: int) -> str:
    grid = [["" for _ in range(n_cols)] for _ in range(n_rows)]
    for cell in cells:
        r, c = cell["row"], cell["col"]
        if 0 <= r < n_rows and 0 <= c < n_cols:
            grid[r][c] = cell["text"].replace("|", "\\|")
    for r in range(1, n_rows):
        filled = [c for c in range(n_cols) if grid[r][c]]
        if len(filled) == 1:
            c = filled[0]
            for above in range(r - 1, -1, -1):
                if grid[above][c]:
                    grid[above][c] = f"{grid[above][c]} {grid[r][c]}".strip()
                    grid[r][c] = ""
                    break
    if not any(any(row) for row in grid):
        return ""
    lines = ["| " + " | ".join(grid[0]) + " |", "|" + "---|" * n_cols]
    for row in grid[1:]:
        lines.append("| " + " | ".join(row) + " |")
    return "\n".join(lines)


def link_cross_page_tables(tables: list[dict]) -> None:
    for i, table in enumerate(tables):
        if table["page"] == 0:
            continue
        prev = [t for t in tables if t["page"] == table["page"] - 1]
        if not prev:
            continue
        prev = prev[-1]
        if prev["n_cols"] != table["n_cols"] or table["caption"]:
            continue
        if table["bbox"][1] > 260 or prev["bbox"][3] < 500:
            continue
        prev_widths = [round(c["bbox"][2] - c["bbox"][0], 0) for c in prev["cells"] if c["row"] == 0]
        cur_widths = [round(c["bbox"][2] - c["bbox"][0], 0) for c in table["cells"] if c["row"] == 0]
        if prev_widths and cur_widths and len(prev_widths) == len(cur_widths):
            table["continues_table_id"] = prev["id"]


# --------------------------------------------------------------------------- #
# formulas / figures / references
# --------------------------------------------------------------------------- #
def extract_formulas(blocks: list[dict]) -> list[dict]:
    formulas = []
    for block in blocks:
        if block["type"] != "formula":
            continue
        text = block["text"]
        m = EQ_NUM_RE.search(text)
        number = m.group(1) if m else None
        body = EQ_NUM_RE.sub("", text).strip() if m else text
        glyph_loss = bool(PUA_RE.search(text))
        formulas.append({
            "id": f"eq-{block['id']}",
            "block_id": block["id"],
            "page": block["page"],
            "bbox": [round(v, 2) for v in block["bbox"]],
            "text": body,
            "equation_number": number,
            "glyph_loss": glyph_loss,
            "source": "text_layer",
        })
    return formulas


def extract_figures(page: pymupdf.Page, pno: int, captions: list[dict],
                    regions: list[pymupdf.Rect] | None = None,
                    inner_text: list[dict] | None = None) -> list[dict]:
    """Describe artwork regions; vector figures carry their own label text."""
    figures: list[dict] = []
    try:
        infos = page.get_image_info()
    except Exception:
        infos = []
    image_boxes = [pymupdf.Rect(info["bbox"]) for info in infos
                   if abs(pymupdf.Rect(info["bbox"])) >= 0.004 * abs(page.rect)]
    # Each artwork line belongs to exactly one region: the padded box with the
    # largest overlap. Panel labels sit outside the stroked area, so the tight
    # box alone would drop them from every figure and lose the text.
    owned: list[list[dict]] = [[] for _ in regions or []]
    if regions:
        padded = [pymupdf.Rect(r.x0 - 14, r.y0 - 35, r.x1 + 14, r.y1 + 40) for r in regions]
        for item in inner_text or []:
            scores = [overlap_ratio(item["bbox"], r) for r in padded]
            if not scores:
                continue
            best = max(range(len(scores)), key=lambda k: scores[k])
            if scores[best] > 0.5:
                owned[best].append(item)

    for i, r in enumerate(regions or []):
        bbox = [round(v, 2) for v in r]
        cap = nearest_caption(bbox, captions, pno)
        inside = owned[i]
        figures.append({
            "id": f"fig{pno}-{i}",
            "page": pno,
            "bbox": bbox,
            "kind": "raster" if any(b.intersects(r) for b in image_boxes) else "vector",
            "caption": cap.get("text") if cap else None,
            "caption_block": cap.get("id") if cap else None,
            "inner_text_count": len(inside),
            "inner_text": [t["text"] for t in inside][:200],
        })
    if regions:
        return figures
    for i, r in enumerate(image_boxes):
        bbox = [round(v, 2) for v in r]
        cap = nearest_caption(bbox, captions, pno)
        figures.append({
            "id": f"fig{pno}-{i}",
            "page": pno,
            "bbox": bbox,
            "kind": "raster",
            "caption": cap.get("text") if cap else None,
            "caption_block": cap.get("id") if cap else None,
        })
    return figures


ASIDE_TYPES = ("caption", "figure_note", "footnote", "table_text", "banner", "toc")
# A sentence cannot end on one of these; a cut after them is always a layout cut,
# whatever the first letter of the next fragment happens to be.
FUNCTION_WORDS = {"the", "a", "an", "of", "and", "or", "in", "on", "to", "for", "with", "by",
                  "as", "at", "from", "that", "which", "this", "these", "those", "its", "their",
                  "between", "into", "than", "is", "are", "was", "were", "be", "not", "but",
                  "such", "we", "our", "per", "via", "under", "over", "during", "where", "when"}


def last_word(text: str) -> str:
    words = re.findall(r"[A-Za-z]+", text[-40:])
    return words[-1].lower() if words else ""


def link_continuations(blocks: list[dict], page_rects: list | None = None) -> None:
    """Chain the pieces one paragraph was cut into by the layout.

    A paragraph that runs past the bottom of a column resumes at the top of the
    next column, or at the top of the next page; a caption or footnote printed
    between the two halves belongs to the figure, not to the sentence. Only
    geometry decides where the cut happened — a mid-sentence ending plus a lower
    case resumption is not enough, or two separate paragraphs that happen to
    share a page would be glued together.
    """
    for i, prev in enumerate(blocks):
        if prev["type"] != "paragraph" or prev["text"].rstrip().endswith(TERMINAL):
            continue
        j, bridged = i + 1, 0
        while j < len(blocks) and blocks[j]["type"] in ASIDE_TYPES and bridged < 4:
            j += 1
            bridged += 1
        if j >= len(blocks):
            continue
        nxt = blocks[j]
        if nxt["type"] != "paragraph" or nxt.get("continues_block_id"):
            continue
        head = nxt["text"][:1]
        hanging = last_word(prev["text"]) in FUNCTION_WORDS
        if not (head.islower() or head.isdigit() or head in "([" or hanging):
            continue
        if abs(nxt["size"] - prev["size"]) > 0.35:
            continue
        if nxt["page"] > prev["page"] + 1 or nxt["page"] < prev["page"]:
            continue
        same_page = nxt["page"] == prev["page"]
        new_column = same_page and nxt.get("column") != prev.get("column")
        next_page_top = False
        if not same_page and page_rects:
            page = page_rects[nxt["page"]]
            next_page_top = nxt["bbox"][1] <= page.y0 + 0.45 * page.height
        next_line = (same_page and nxt.get("column") == prev.get("column")
                     and nxt["bbox"][1] - prev["bbox"][3] <= 0.6 * max(prev["size"], 1.0))
        if not (new_column or next_page_top or next_line):
            continue
        nxt["continues_block_id"] = prev["id"]


def link_caption_parts(blocks: list[dict]) -> None:
    """A caption that wraps into the next column is two blocks: link, never merge.

    Nature sets a full-width figure caption in two halves; the second half is
    small type that starts mid-sentence, so it is retyped as a caption part and
    annotated, never silently glued to the first half.
    """
    for i, prev in enumerate(blocks):
        if prev["type"] != "caption" or prev["text"].rstrip().endswith(TERMINAL):
            continue
        if prev.get("continues_block_id"):
            continue
        for nxt in blocks[i + 1:]:
            if nxt["page"] != prev["page"] or nxt["type"] == "caption":
                break                        # next page, or the next figure's caption
            if nxt["type"] not in ("footnote", "figure_note", "paragraph", "table_text"):
                continue
            if nxt.get("continues_block_id") or not nxt["text"][:1].islower():
                continue
            if nxt["size"] > prev["size"] * 1.06:
                continue
            if abs(nxt["bbox"][1] - prev["bbox"][1]) > 60:
                continue                     # the halves sit side by side, same band
            nxt["type"] = "caption"
            nxt["continues_block_id"] = prev["id"]
            nxt["caption_part"] = 2
            break


SIDE_BY_SIDE_SKIP = ("banner", "toc", "title")


def same_row_group(block: dict, group: list[dict]) -> bool:
    """Is this block part of the same visual row band as the group so far?"""
    y0, y1 = block["bbox"][1], block["bbox"][3]
    gy0 = min(b["bbox"][1] for b in group)
    gy1 = max(b["bbox"][3] for b in group)
    height = max(y1 - y0, 0.1)
    overlap = min(y1, gy1) - max(y0, gy0)
    if overlap >= 0.25 * height:
        return True
    return max(0.0, y0 - gy1, gy0 - y1) <= 0.9 * max(block.get("size") or 0, 1)


def column_major(blocks: list[dict]) -> list[dict]:
    """Sort left column top-down, then the next column, keeping clusters intact.

    Clusters are grown by x-interval adjacency, so a block that reaches across the
    corridor (a full-width caption, a spanning heading) fuses the clusters and the
    function returns the input untouched — the layout is not side-by-side after all.
    """
    clusters: list[dict] = []
    for block in sorted(blocks, key=lambda b: b["bbox"][0]):
        x0, x1 = block["bbox"][0], block["bbox"][2]
        if clusters and x0 <= clusters[-1]["x1"] + 2.0:
            clusters[-1]["items"].append(block)
            clusters[-1]["x1"] = max(clusters[-1]["x1"], x1)
        else:
            clusters.append({"x1": x1, "items": [block]})
    if len(clusters) < 2:
        return blocks
    out: list[dict] = []
    for cluster in clusters:
        out.extend(sorted(cluster["items"], key=lambda b: (b["bbox"][1], b["bbox"][0])))
    return out


def reorder_side_by_side(blocks: list[dict]) -> None:
    """Read a row band column by column instead of sweeping left to right by y.

    A letterhead puts Received/Accepted in a narrow sidebar beside the author
    block; a framed table puts row labels outside the frame. Both are one visual
    row split into columns, so ordering by y interleaves them (Received, author,
    Accepted). Consecutive blocks that share a row band are regrouped: left
    cluster first, top to bottom, then the right cluster — but only when the
    clusters genuinely separate, which the x-interval adjacency check enforces.
    """
    i, n = 0, len(blocks)
    while i < n:
        group = [blocks[i]]
        j = i + 1
        while (j < n
               and blocks[j]["page"] == blocks[i]["page"]
               and blocks[j]["type"] not in SIDE_BY_SIDE_SKIP
               and same_row_group(blocks[j], group)):
            group.append(blocks[j])
            j += 1
        if len(group) >= 2:
            blocks[i:j] = column_major(group)
        i = j


def join_fragment(left: str, right: str) -> str:
    """Glue two fragments of one paragraph without inventing a sentence break."""
    left = left.rstrip()
    if not left:
        return right
    if left.endswith(("-", "‐", "–", "/")):
        return left + right
    return f"{left} {right}"


# --------------------------------------------------------------------------- #
# figure images
# --------------------------------------------------------------------------- #
FIG_DPI = 300


def art_extent(page: pymupdf.Page, region: pymupdf.Rect,
               pad: float = 18.0, labels: list[dict] | None = None) -> pymupdf.Rect:
    """Union of every raster and vector mark that belongs to the artwork.

    The clustered region can clip a panel label or a margin-anchored axis title;
    the marks and the figure's own label text say where the drawing really ends.
    Zero-area strokes count: a one-point-wide line is still a drawn line.
    """
    box = pymupdf.Rect(region.x0 - pad, region.y0 - pad, region.x1 + pad, region.y1 + pad)
    rects: list[pymupdf.Rect] = []
    for item in labels or []:
        r = pymupdf.Rect(item["bbox"])
        if r.intersects(box):
            rects.append(r)
    try:
        for info in page.get_image_info():
            r = pymupdf.Rect(info["bbox"])
            if r.intersects(box) and abs(r) >= 2:
                rects.append(r)
    except Exception:
        pass
    try:
        for item in page.get_drawings():
            r = pymupdf.Rect(item["rect"])
            if r.width >= 0.7 * page.rect.width and r.height <= 3:
                continue
            if r.height >= 0.7 * page.rect.height and r.width <= 3:
                continue
            if max(r.width, r.height) < 3:
                continue
            if r.intersects(box):
                rects.append(r)
    except Exception:
        pass
    if not rects:
        return pymupdf.Rect(region)
    union = pymupdf.Rect(rects[0])
    for r in rects[1:]:
        union |= r
    return pymupdf.Rect(max(union.x0, box.x0), max(union.y0, box.y0),
                        min(union.x1, box.x1), min(union.y1, box.y1))


def figure_crop_rect(fig: dict, page: pymupdf.Page, lines: list[dict],
                     page_rect: pymupdf.Rect, labels: list[dict] | None = None) -> pymupdf.Rect:
    """Crop box for one figure: the artwork, bounded by the text around it.

    A full-width figure is cropped to the content width so panel letters and
    axis titles outside the drawing stay in the picture, and the crop stops at
    the last body line above and the caption below — never at an arbitrary pad.
    """
    region = pymupdf.Rect(fig["bbox"])
    art = art_extent(page, region, labels=labels)
    full_width = region.width >= 0.5 * page_rect.width
    above = [l["bbox"][3] for l in lines if l["bbox"][3] <= art.y0 + 2]
    below = [l["bbox"][1] for l in lines if l["bbox"][1] >= art.y1 - 2]
    top_limit = max(above) + 2 if above else page_rect.y0 + 0.03 * page_rect.height
    bottom_limit = min(below) - 2 if below else page_rect.y1 - 0.03 * page_rect.height
    y0 = max(art.y0 - 6, top_limit)
    y1 = min(art.y1 + 6, bottom_limit)
    if y1 - y0 < 0.6 * region.height:                 # a text line cut into the art
        y0, y1 = art.y0 - 4, art.y1 + 4
    if full_width:
        xs = [l["bbox"][0] for l in lines] or [region.x0 - 6]
        xe = [l["bbox"][2] for l in lines] or [region.x1 + 6]
        x0, x1 = min(xs) - 2, max(xe) + 2
    else:
        x0, x1 = art.x0 - 6, art.x1 + 6
    return pymupdf.Rect(x0, y0, x1, y1)


def link_cross_page_captions(figures: list[dict], captions: list[dict],
                             page_rects: list[pymupdf.Rect]) -> None:
    """A figure at the foot of a page can have its caption on the next page."""
    for fig in figures:
        if fig.get("caption_block"):
            continue
        nxt = fig["page"] + 1
        if nxt >= len(page_rects):
            continue
        for cap in captions:
            if cap["page"] != nxt:
                continue
            if cap["bbox"][1] > page_rects[nxt].y0 + 0.35 * page_rects[nxt].height:
                continue
            if not re.match(r"^(Fig(?:ure)?\.?|Table)\s*\d", cap["text"]):
                continue
            fig["caption"] = cap["text"]
            fig["caption_block"] = cap["id"]
            break


def export_figure_images(doc: pymupdf.Document, figures: list[dict], page_lines: list[list[dict]],
                         page_rects: list[pymupdf.Rect], out_dir: str,
                         rel_prefix: str = "figures",
                         page_labels: dict[int, list[dict]] | None = None) -> int:
    """Render each figure region to PNG so the picture itself reaches the output."""
    os.makedirs(out_dir, exist_ok=True)
    used: set[str] = set()
    written = 0
    for fig in figures:
        pno = fig["page"]
        try:
            rect = figure_crop_rect(fig, doc[pno], page_lines[pno], page_rects[pno],
                                    (page_labels or {}).get(pno))
            pix = doc[pno].get_pixmap(dpi=FIG_DPI, clip=rect)
        except Exception as exc:
            fig["image"] = {"path": None, "error": f"{type(exc).__name__}: {exc}"}
            continue
        m = re.match(r"^Fig(?:ure)?\.?\s*(\d+)", fig.get("caption") or "")
        name = f"fig{m.group(1)}.png" if m else f"p{pno + 1}-{fig['id'].split('-')[-1]}.png"
        stem, ext = os.path.splitext(name)
        k = 2
        while name in used:
            name = f"{stem}-{k}{ext}"
            k += 1
        used.add(name)
        path = os.path.join(out_dir, name)
        pix.save(path)
        written += 1
        fig["image"] = {
            "path": f"{rel_prefix}/{name}",
            "file": path,
            "width": pix.width,
            "height": pix.height,
            "dpi": FIG_DPI,
            "crop_bbox": [round(v, 2) for v in rect],
        }
    return written


# --------------------------------------------------------------------------- #
# reading flow
# --------------------------------------------------------------------------- #
def build_flow(blocks: list[dict], figures: list[dict], tables: list[dict],
               levels: dict[str, int], formulas: list[dict]) -> list[dict]:
    """Emit the document once, in reading order, with figures where they belong.

    Text that the layout split is joined back into one paragraph; each figure is
    placed after the text printed above it, followed by its own notes and
    caption, so a reader meets the picture before the sentence that describes
    it. Every item keeps the block ids it came from.
    """
    by_id = {b["id"]: b for b in blocks}
    parts: dict[str, dict] = {}
    consumed: set[str] = set()
    for fig in figures:
        caps: list[str] = []
        cap_id = fig.get("caption_block")
        if cap_id and cap_id in by_id:
            caps.append(cap_id)
            caps.extend(b["id"] for b in blocks if b.get("continues_block_id") == cap_id)
        notes = [b["id"] for b in blocks
                 if b["type"] == "figure_note" and b["page"] == fig["page"]
                 and fig["bbox"][1] - 20 <= b["bbox"][1] <= fig["bbox"][3] + 130]
        parts[fig["id"]] = {"captions": caps, "notes": notes}
        consumed.update(caps)
        consumed.update(notes)
    for table in tables:
        if table.get("caption_block"):
            consumed.add(table["caption_block"])      # rendered with the table itself

    def anchor_before(page: int, y: float) -> str | None:
        """Id of the first block printed below (page, y); None means page end."""
        anchor = -1
        for i, block in enumerate(blocks):
            if block["page"] != page or block["id"] in consumed:
                continue
            if block["bbox"][3] <= y + 1.0:
                anchor = max(anchor, i)
        if anchor < 0:
            first = next((b["id"] for b in blocks if b["page"] == page), None)
            return first
        nxt = anchor + 1
        while nxt < len(blocks) and blocks[nxt].get("continues_block_id"):
            nxt += 1                      # the line below the figure was pulled up
        return blocks[nxt]["id"] if nxt < len(blocks) else None

    inserts: dict[str | None, list[tuple[str, dict]]] = {}
    for fig in figures:
        inserts.setdefault(anchor_before(fig["page"], fig["bbox"][1]), []).append(("figure", fig))
    for table in tables:
        inserts.setdefault(anchor_before(table["page"], table["bbox"][1]), []).append(("table", table))

    formula_of = {f["block_id"]: f for f in formulas}
    flow: list[dict] = []
    unit_at: dict[str, int] = {}
    last_heading = -1

    def emit_figure(fig: dict) -> None:
        flow.append({"kind": "figure", "figure_id": fig["id"], "page": fig["page"],
                     "image": (fig.get("image") or {}).get("path"),
                     "bbox": fig["bbox"], "inner_text_count": fig.get("inner_text_count")})
        for nid in parts[fig["id"]]["notes"]:
            flow.append({"kind": "figure_note", "text": by_id[nid]["text"], "block_ids": [nid]})
        caps = [by_id[c] for c in parts[fig["id"]]["captions"] if c in by_id]
        if caps:
            text = caps[0]["text"]
            for cap in caps[1:]:
                text = join_fragment(text, cap["text"])
            flow.append({"kind": "caption", "text": text,
                         "block_ids": [c["id"] for c in caps], "page": caps[0]["page"]})

    for block in blocks:
        for kind, payload in inserts.pop(block["id"], []):
            if kind == "figure":
                emit_figure(payload)
            else:
                flow.append({"kind": "table", "table_id": payload["id"], "page": payload["page"]})
        if block["id"] in consumed:
            continue
        btype = block["type"]
        ids = [block["id"]]
        if btype == "paragraph":
            target = unit_at.get(block.get("continues_block_id") or "")
            if target is not None and target > last_heading and flow[target]["kind"] == "para":
                flow[target]["text"] = join_fragment(flow[target]["text"], block["text"])
                flow[target]["block_ids"].append(block["id"])
                unit_at[block["id"]] = target
                continue
            flow.append({"kind": "para", "text": block["text"], "block_ids": ids, "page": block["page"]})
            unit_at[block["id"]] = len(flow) - 1
            continue
        if btype in ("heading", "references_heading"):
            level = max(1, min(6, levels.get(block["id"], 1)))
            flow.append({"kind": "heading", "level": level, "text": block["text"],
                         "block_ids": ids, "page": block["page"]})
            last_heading = len(flow) - 1
            continue
        if btype == "formula":
            formula = formula_of.get(block["id"]) or {}
            flow.append({"kind": "formula", "text": block["text"], "block_ids": ids,
                         "equation_number": formula.get("equation_number"),
                         "glyph_loss": bool(formula.get("glyph_loss")), "page": block["page"]})
            continue
        kind = {"caption": "caption", "figure_note": "figure_note", "footnote": "footnote",
                "meta": "meta", "banner": "banner", "toc": "toc", "reference": "reference",
                "title": "title", "table_text": "table_text"}.get(btype, "para")
        flow.append({"kind": kind, "text": block["text"], "block_ids": ids, "page": block["page"]})
    for kind, payload in inserts.pop(None, []):
        if kind == "figure":
            emit_figure(payload)
        else:
            flow.append({"kind": "table", "table_id": payload["id"], "page": payload["page"]})
    return flow


def split_reference_block(text: str, min_entries: int = 3) -> list[str]:
    """Split one merged bibliography paragraph back into numbered entries."""
    matches = list(re.finditer(r"(?:\[(\d{1,3})\]|(?<![\[\d])(\d{1,3})\.)\s+(?=[A-ZÀ-Ý])", text))
    starts: list[int] = []
    expected = None
    for m in matches:
        n = int(m.group(1) or m.group(2))
        if expected is None or n == expected:
            starts.append(m.start())
            expected = n + 1
    if len(starts) >= min_entries:
        parts = []
        for i, pos in enumerate(starts):
            end = starts[i + 1] if i + 1 < len(starts) else len(text)
            parts.append(text[pos:end].strip())
        return [p for p in parts if p]
    return [text]


def parse_reference_entries(blocks: list[dict]) -> list[dict]:
    refs = []
    for block in blocks:
        if not block.get("in_references") or block["type"] == "references_heading":
            continue
        for entry in split_reference_block(block["text"]):
            if len(entry) < 12:
                continue
            refs.append(_reference_record(block, entry))
    return refs


def _reference_record(block: dict, text: str) -> dict:
    year = YEAR_RE.search(text)
    doi = DOI_RE.search(text)
    label = REF_ENTRY_RE.match(text)
    return {
        "id": f"ref-{block['id']}-{abs(hash(text)) % 1000}",
        "block_id": block["id"],
        "page": block["page"],
        "raw_text": text,
        "label": label.group(1).strip(" .[]") if label else None,
        "year": year.group(0).strip("()") if year else None,
        "doi": doi.group(0) if doi else None,
    }


# --------------------------------------------------------------------------- #
# main per-document driver
# --------------------------------------------------------------------------- #
def parse_pdf(path: str, max_pages: int | None = None, want_tables: bool = True,
              figure_dir: str | None = None, figure_rel: str = "figures") -> dict:
    doc = pymupdf.open(path)
    if doc.needs_pass:
        return {
            "schema_version": SCHEMA_VERSION,
            "parser": PARSER_ID,
            "document": {"path": os.path.basename(path), "sha256": short_hash(path),
                         "n_pages": doc.page_count, "encrypted": True},
            "parse_status": {"status": "cannot_determine", "reasons": ["encrypted_pdf_requires_password"],
                             "pages_ok": 0, "pages_needs_ocr": 0, "glyph_loss_blocks": 0},
            "blocks": [], "sections": [], "tables": [], "formulas": [], "figures": [],
            "page_furniture": [], "references": [], "uncertainties": [
                {"scope": "document", "issue": "PDF 已加密，无法读取文字层", "action": "需要提供密码或解密副本"}],
        }

    n_pages = doc.page_count if max_pages is None else min(max_pages, doc.page_count)
    page_rects = [doc[i].rect for i in range(n_pages)]
    pages_lines = [merge_row_scripts(extract_lines(doc[i], i)) for i in range(n_pages)]
    pages_chars = [page_text_chars(doc[i]) for i in range(n_pages)]
    pages_cov = [image_coverage(doc[i]) for i in range(n_pages)]

    furniture, meta = detect_furniture(pages_lines, page_rects)
    dropped = meta["dropped"]

    # Artwork owns its own text: chart ticks, panel labels and axis units would
    # otherwise enter the body stream and even fake section headings.
    page_figures: dict[int, list[pymupdf.Rect]] = {}
    for pno in range(n_pages):
        page_figures[pno] = figure_regions(doc[pno], page_rects[pno])

    def body_lines_of(pno: int) -> list[dict]:
        """Lines outside artwork: the only honest sample for a body font size."""
        box = page_figures.get(pno) or []
        return [l for l in strip_furniture(pages_lines[pno], dropped)
                if not any(overlap_ratio(l["bbox"], r) > 0.5 for r in box)]

    body_size = body_font_size([l for p in range(n_pages) for l in body_lines_of(p)])
    page_sizes = {p: body_font_size(body_lines_of(p)) or body_size for p in range(n_pages)}

    # Tables are found before column detection: cell text would otherwise look
    # like narrow lines crossing the gutter and destroy the column model.
    page_tables: dict[int, list[Any]] = {}
    page_carveouts: dict[int, list[pymupdf.Rect]] = {}
    if want_tables:
        for pno in range(n_pages):
            objs = collect_tables(doc[pno])
            page_tables[pno] = objs
            boxes = [pymupdf.Rect(o.bbox) for o in objs]
            try:
                for info in doc[pno].get_image_info():
                    r = pymupdf.Rect(info["bbox"])
                    if abs(r) >= 0.004 * abs(page_rects[pno]):
                        boxes.append(r)
            except Exception:
                pass
            page_carveouts[pno] = boxes
    for pno in range(n_pages):
        page_carveouts.setdefault(pno, []).extend(page_figures[pno])

    all_blocks: list[dict] = []
    column_report: dict[str, int] = {}
    uncertainties: list[dict] = []
    figure_text: dict[int, list[dict]] = {}

    for pno in range(n_pages):
        lines = strip_furniture(pages_lines[pno], dropped)
        fig_boxes = page_figures.get(pno, [])
        page_body = page_sizes.get(pno) or body_size
        caption_like = CAPTION_MARK_RE
        # Padded boxes only for deciding ownership of text: rotated axis titles and
        # tick rows sit a few points outside the artwork itself.
        fig_text_boxes = [pymupdf.Rect(r.x0 - 14, r.y0 - 10, r.x1 + 14, r.y1 + 8) for r in fig_boxes]
        # A near-full-width figure owns its whole horizontal band: panel letters
        # and margin-anchored axis titles sit outside the artwork itself.
        for r in fig_boxes:
            page = page_rects[pno]
            top_anchored = r.y0 <= page.y0 + 0.18 * page.height
            if (r.x1 - r.x0) >= 0.55 * page.width and top_anchored:
                # Full-page artwork: its labels start above the first stroked
                # element, so the whole top band belongs to the figure.
                fig_text_boxes.append(pymupdf.Rect(page.x0 + 20, r.y0 - 35,
                                                    page.x1 - 20, r.y1 + 40))
        inside_fig = [l for l in lines
                      if any(overlap_ratio(l["bbox"], r) > 0.5 for r in fig_text_boxes)
                      and (l["size"] <= 0.9 * page_body or _has_no_word(l["text"]))
                      and len(l["text"]) <= 220
                      and not caption_like.match(l["text"])]
        if inside_fig:
            figure_text[pno] = [{"text": l["text"], "bbox": bbox_of(l), "size": l["size"]}
                                for l in inside_fig]
        # Remove exactly the lines claimed as artwork text. Removing everything
        # inside the box would also delete a caption that happens to sit there.
        fig_line_ids = {(l["page"], l["block_no"], l["line_no"]) for l in inside_fig}
        lines = [l for l in lines if (l["page"], l["block_no"], l["line_no"]) not in fig_line_ids]
        carve = [r for r in page_carveouts.get(pno, []) if r not in fig_boxes]
        lines = [l for l in lines if not any(overlap_ratio(l["bbox"], r) > 0.6 for r in carve)]

        decorative = [l for l in lines if is_decorative(l, page_sizes.get(pno) or body_size)]
        for line in decorative:
            fid = f"d{line['page']}-{line['block_no']}-{line['line_no']}"
            furniture[fid] = {"id": fid, "page": line["page"], "bbox": bbox_of(line),
                              "text": line["text"], "kind": "decorative"}
        lines = [l for l in lines if l not in decorative]

        if not lines:
            continue
        rect0 = content_rect(lines, page_rects[pno])
        toc_boxes = toc_regions(lines, rect0)
        col_lines = [l for l in lines if not any(overlap_ratio(l["bbox"], r) > 0.5 for r in toc_boxes)]
        if len(col_lines) < 5:
            col_lines = lines
        rect = content_rect(col_lines, page_rects[pno])
        gutters = detect_columns(col_lines, rect)
        column_report[str(pno)] = len(gutters) + 1
        ordered = order_lines(lines, rect, gutters)
        blocks = build_blocks(ordered, page_rects[pno].width, gutters)
        for block in blocks:
            block["_rect"] = rect
        all_blocks.extend(blocks)

    ctx = {"body_size": body_size, "page_sizes": page_sizes,
           "rect": page_rects[0] if page_rects else pymupdf.Rect(0, 0, 595, 842),
           "title_id": None, "abstract_seen": False, "meta_lines": 0, "in_references": False}

    title_y = None
    if all_blocks:
        page0 = [b for b in all_blocks if b["page"] == 0]
        cands = [b for b in page0
                 if b["bbox"][1] >= page_rects[0].height * 0.05
                 and b["bbox"][3] <= page_rects[0].height * 0.62
                 and len(b["text"]) >= 15
                 and b["size"] >= (page_sizes.get(0) or body_size) * 1.3
                 and not re.search(r"journal homepage|contents lists available|sciencedirect|www\.", b["text"].lower())]
        if cands:
            best = max(cands, key=lambda b: (b["size"] * (len(b["text"]) ** 0.5), -b["bbox"][1]))
            if best["size"] >= body_size * 1.2:
                title_y = best["bbox"][1]
    ctx["title_y"] = title_y

    typed: list[dict] = []
    order = 0
    for block in all_blocks:
        block["_rect"] = block["_rect"]
        ctx["rect"] = block["_rect"]
        typed_block = classify_block(block, ctx)
        typed_block["order"] = order
        typed_block["in_references"] = bool(ctx["in_references"])
        order += 1
        if typed_block["type"] == "title":
            ctx["title_id"] = typed_block
        if typed_block["type"] == "meta":
            ctx["meta_lines"] += 1
        if "abstract" in typed_block["text"].lower()[:14]:
            ctx["abstract_seen"] = True
        if typed_block["type"] == "references_heading":
            ctx["in_references"] = True
        typed.append(typed_block)

    reorder_side_by_side(typed)      # letterhead sidebars: read the column, not the y sweep
    for i, block in enumerate(typed):
        block["id"] = f"p{block['page']}b{i}"
        block["order"] = i
        block["evidence"] = {"page": block["page"], "bbox": [round(v, 2) for v in block["bbox"]],
                             "src_block": block["src_block"], "line_count": len(block["lines"])}
    link_caption_parts(typed)
    captions = [b for b in typed if b["type"] == "caption"]
    link_continuations(typed, page_rects)

    tables: list[dict] = []
    if want_tables:
        for pno in range(n_pages):
            tables.extend(parse_tables(doc[pno], pno, captions, page_tables.get(pno)))
        link_cross_page_tables(tables)

    table_boxes = [(t["page"], pymupdf.Rect(t["bbox"])) for t in tables]
    for block in typed:
        inside = any(block["page"] == pg and pymupdf.Rect(block["bbox"]) in r for pg, r in table_boxes)
        block["in_table"] = bool(inside)
        if inside and block["type"] == "paragraph":
            block["type"] = "table_text"

    # ---- de-duplicate text that already lives inside a parsed table ----
    table_cell_texts = {c["text"] for t in tables for c in t["cells"] if c["text"]}
    for block in typed:
        if block["type"] == "table_text" and block["text"] in table_cell_texts:
            block["type"] = "table_text"

    # ---- sections ----
    headings = [b for b in typed if b["type"] in ("heading", "references_heading", "title")]
    sizes = sorted({round(b["size"], 1) for b in headings if b["type"] != "title"}, reverse=True)
    size_rank: dict[float, int] = {}
    rank, last = 1, None
    for size in sizes:                  # near-equal display sizes share a level
        if last is not None and size <= 0.93 * last:
            rank += 1
        size_rank[size] = rank
        last = size if last is None else max(last, size)
    sections: list[dict] = []
    current_section = None
    for block in typed:
        if block["type"] == "title":
            current_section = {"id": "sec-title", "level": 0, "number": None, "title": block["text"],
                               "page": block["page"], "block_id": block["id"], "blocks": []}
            sections.append(current_section)
            continue
        if block["type"] in ("heading", "references_heading"):
            m = HEADING_NUM_RE.match(block["text"])
            current_section = {
                "id": f"sec-{len(sections)}",
                "level": heading_level(block["text"], block["size"], size_rank),
                "number": m.group(1) if m else None,
                "title": block["text"],
                "page": block["page"],
                "block_id": block["id"],
                "blocks": [],
            }
            sections.append(current_section)
            block["section_id"] = current_section["id"]
            continue
        block["section_id"] = current_section["id"] if current_section else None
        if current_section is not None:
            current_section["blocks"].append(block["id"])

    formulas = extract_formulas(typed)
    figures = []
    for pno in range(n_pages):
        figures.extend(extract_figures(doc[pno], pno, captions,
                                       page_figures.get(pno), figure_text.get(pno)))
    link_cross_page_captions(figures, captions, page_rects)
    if figure_dir:
        body_lines = [strip_furniture(pages_lines[p], dropped) for p in range(n_pages)]
        export_figure_images(doc, figures, body_lines, page_rects, figure_dir, figure_rel,
                             figure_text)
    refs = parse_reference_entries(typed)

    # ---- coverage audit: what share of each page's text layer reached the output ----
    by_page: dict[int, list[str]] = {}
    for block in typed:
        by_page.setdefault(block["page"], []).append(block["text"])
    for pno, items in figure_text.items():
        by_page.setdefault(pno, []).extend(t["text"] for t in items)
    for item in furniture.values():
        if item["text"].strip():
            by_page.setdefault(item["page"], []).append(item["text"])
    coverage: dict[str, float] = {}
    for pno in range(n_pages):
        page_text = doc[pno].get_text("text")
        got = " ".join(by_page.get(pno, []))
        if not page_text.strip():
            continue
        coverage[str(pno)] = round(text_recall(got, page_text), 3)
    lost = {p: v for p, v in coverage.items() if v < 0.95}

    # ---- symbol substitution: ToUnicode defects masquerading as letters ----
    odd = []
    for block in typed:
        hits = re.findall(r"[A-Za-z][ðþýß¬]|[ðþýß¬][A-Za-z]", block["text"])
        if hits:
            odd.append({"block_id": block["id"], "page": block["page"], "samples": hits[:4]})
    for item in odd:
        uncertainties.append({
            "scope": "block", "page": item["page"], "block_id": item["block_id"],
            "issue": f"出现可疑字符 {item['samples']}，疑似 PDF 的 ToUnicode 映射把数学括号/符号替换成了拉丁字母",
            "action": "按原样保留，未做替换猜测；该处符号语义需对照页面图像确认",
        })

    body_chars = sum(len(b["text"]) for b in typed if b["type"] == "paragraph")
    needs_ocr_pages = [p for p in range(n_pages) if pages_chars[p] < 30 and pages_cov[p] > 0.5]
    for p in needs_ocr_pages:
        uncertainties.append({
            "scope": "page", "page": p,
            "issue": "该页没有可用文字层（疑似扫描件或图片版），文本与表格未经 OCR",
            "action": "如需该页内容，请接入 OCR 后重跑，或由人工核对页面图像",
        })

    glyph_loss = [b["id"] for b in typed if PUA_RE.search(b["text"])]
    for bid in glyph_loss:
        blk = next((b for b in typed if b["id"] == bid), None)
        uncertainties.append({
            "scope": "block", "page": blk["page"] if blk else None, "block_id": bid,
            "issue": "文字层含私有区/替换字符，部分符号无法映射为 Unicode",
            "action": "该处内容标记为不可读，不做猜测补全；可对页面图像做人工核对",
        })
    for t in tables:
        if t["status"] != "parsed":
            uncertainties.append({"scope": "table", "page": t["page"], "table_id": t["id"],
                                  "issue": "表格存在空单元格或结构不完整，行列归属可能不精确",
                                  "action": "对照页面图像复核该表"})
    if not headings:
        uncertainties.append({"scope": "document", "issue": "未识别到任何章节标题，按段落顺序输出",
                              "action": "人工确认版式或检查字体信息"})
    if body_chars < 200 and not needs_ocr_pages:
        uncertainties.append({"scope": "document", "issue": "正文提取字符数异常少",
                              "action": "检查是否为图片型 PDF 或字体缺少 ToUnicode 映射"})

    if needs_ocr_pages and len(needs_ocr_pages) == n_pages:
        status, reasons = "cannot_determine", ["no_text_layer_all_pages"]
    elif needs_ocr_pages or glyph_loss or (body_chars < 200):
        status, reasons = "partial", []
        if needs_ocr_pages:
            reasons.append(f"pages_needing_ocr:{','.join(map(str, needs_ocr_pages))}")
        if glyph_loss:
            reasons.append(f"glyph_loss_blocks:{len(glyph_loss)}")
        if body_chars < 200:
            reasons.append("very_low_text_volume")
    else:
        status, reasons = "success", []

    level_map = {s["block_id"]: s["level"] for s in sections if s.get("block_id")}
    flow = build_flow(typed, figures, tables, level_map, formulas)

    title_block = next((b for b in typed if b["type"] == "title"), None)
    meta_blocks = [b for b in typed if b["type"] == "meta"]
    first_text = "\n".join(pages_lines[0][i]["text"] for i in range(min(6, len(pages_lines[0])))) if pages_lines else ""
    cjk = len(CJK_RE.findall(first_text))
    latin = len(LATIN_RE.findall(first_text))
    language = "zh" if cjk > latin else ("en" if latin else "unknown")
    doi = DOI_RE.search("\n".join(l["text"] for p in pages_lines[:2] for l in p))

    result = {
        "schema_version": SCHEMA_VERSION,
        "parser": PARSER_ID,
        "document": {
            "path": os.path.basename(path),
            "sha256": short_hash(path),
            "n_pages": doc.page_count,
            "pages_parsed": n_pages,
            "encrypted": False,
            "title": title_block["text"] if title_block else None,
            "meta": [b["text"] for b in meta_blocks],
            "doi": doi.group(0) if doi else None,
            "language_guess": language,
            "body_font_size": round(body_size, 2),
        },
        "parse_status": {
            "status": status,
            "reasons": reasons,
            "pages_ok": n_pages - len(needs_ocr_pages),
            "pages_needs_ocr": needs_ocr_pages,
            "glyph_loss_blocks": glyph_loss,
            "text_chars": sum(pages_chars),
        },
        "reading_order": {"model": PARSER_ID, "columns_per_page": column_report,
                          "page_text_coverage": coverage, "pages_below_0.95": lost},
        "blocks": [{k: v for k, v in b.items() if not k.startswith("_") and k not in ("lines",)}
                   for b in typed],
        "block_lines": [
            {"block_id": b["id"], "page": b["page"],
             "lines": [{"text": l["text"], "bbox": bbox_of(l)} for l in b["lines"]]}
            for b in typed
        ],
        "sections": [{k: v for k, v in s.items()} for s in sections],
        "flow": flow,
        "tables": tables,
        "formulas": formulas,
        "figures": figures,
        "page_furniture": list(furniture.values()),
        "references": refs,
        "uncertainties": uncertainties,
    }
    doc.close()
    return result
