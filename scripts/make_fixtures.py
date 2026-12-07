#!/usr/bin/env python3
"""Build synthetic scientific PDFs whose ground truth is known by construction.

Three fixtures are produced:
  fx_two_column.pdf  - two-column body, running head/footer, figure caption,
                       table with a merged header, numbered equations, references
  fx_tables.pdf      - one wide table with merged cells plus a continued table
  fx_scanned.pdf     - the first page of fx_two_column rasterised, no text layer

Ground truth is written next to the PDFs so accuracy can be measured instead of
asserted. Fonts fall back to the built-in Times if the Windows fonts are absent.
"""
from __future__ import annotations

import json
import os

import pymupdf

HERE = os.path.dirname(os.path.abspath(__file__))
FIXTURES = os.path.normpath(os.path.join(HERE, "..", "fixtures"))

FONT_CANDIDATES = {
    "regular": ["C:/Windows/Fonts/times.ttf", "/usr/share/fonts/truetype/dejavu/DejaVuSerif.ttf"],
    "bold": ["C:/Windows/Fonts/timesbd.ttf", "/usr/share/fonts/truetype/dejavu/DejaVuSerif-Bold.ttf"],
    "sans": ["C:/Windows/Fonts/arial.ttf", "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"],
}


def load_fonts() -> dict:
    out = {}
    for role, paths in FONT_CANDIDATES.items():
        for path in paths:
            if os.path.isfile(path):
                try:
                    out[role] = pymupdf.Font(fontfile=path)
                    break
                except Exception:
                    continue
    if "regular" not in out:
        out["regular"] = pymupdf.Font("tiro")
    out.setdefault("bold", out["regular"])
    out.setdefault("sans", out["regular"])
    return out


def write_line(page: pymupdf.Page, fonts: dict, point, text: str, size: float = 8.5,
               role: str = "regular") -> None:
    tw = pymupdf.TextWriter(page.rect)
    tw.append(point, text, font=fonts[role], fontsize=size)
    tw.write_text(page)


def draw_rules(page: pymupdf.Page, xs: list[float], ys: list[float]) -> None:
    shape = page.new_shape()
    for y in ys:
        shape.draw_line((xs[0], y), (xs[-1], y))
    for x in xs:
        shape.draw_line((x, ys[0]), (x, ys[-1]))
    shape.finish(color=(0, 0, 0), width=0.6)
    shape.commit()


def two_column_page(page: pymupdf.Page, fonts: dict, page_no: int, body_left: list[str],
                    body_right: list[str], tail: list[str]) -> None:
    write_line(page, fonts, (56, 40), "Journal of Layout-Aware Parsing 12 (2026) 1-9", 7.5)
    write_line(page, fonts, (295, 818), str(page_no), 8, "sans")
    y = 210
    for sentence in body_left:
        write_line(page, fonts, (56, y), sentence, 8.5)
        y += 11.5
    y = 210
    for sentence in body_right:
        write_line(page, fonts, (306, y), sentence, 8.5)
        y += 11.5
    y = 520
    for sentence in tail:
        write_line(page, fonts, (56, y), sentence, 8.5)
        y += 11.5


def grey_image(page: pymupdf.Page, rect: pymupdf.Rect) -> None:
    pix = pymupdf.Pixmap(pymupdf.csRGB, pymupdf.IRect(0, 0, 240, 120), False)
    pix.clear_with(210)
    page.insert_image(rect, pixmap=pix)


def build_two_column(fonts: dict) -> tuple[str, dict]:
    path = os.path.join(FIXTURES, "fx_two_column.pdf")
    doc = pymupdf.open()
    order: list[dict] = []

    page = doc.new_page(width=595, height=842)
    head = "Journal of Layout-Aware Parsing 12 (2026) 1-9"
    write_line(page, fonts, (56, 40), head, 7.5)
    write_line(page, fonts, (295, 818), "1", 8, "sans")
    order.append({"type": "furniture", "text": head})
    order.append({"type": "furniture", "text": "1"})

    write_line(page, fonts, (56, 92), "Column-Aware Reading Order Recovery for Scientific PDFs", 16, "bold")
    order.append({"type": "title", "text": "Column-Aware Reading Order Recovery for Scientific PDFs"})
    # Letterhead: a narrow date sidebar beside the author block. Reading it by y
    # gives Received / authors / Accepted; the correct order is column by column,
    # so this little strip is the regression test for the side-by-side rule.
    write_line(page, fonts, (56, 114), "Received: 2 March 2026", 8.5)
    write_line(page, fonts, (56, 128), "Accepted: 9 March 2026", 8.5)
    write_line(page, fonts, (168, 114), "Alice Brown & Bob Chen", 9)
    write_line(page, fonts, (168, 128), "Dept. of Layout Science", 8.5)
    order.append({"type": "meta", "text": "Received: 2 March 2026"})
    order.append({"type": "meta", "text": "Accepted: 9 March 2026"})
    order.append({"type": "meta", "text": "Alice Brown & Bob Chen"})
    order.append({"type": "meta", "text": "Dept. of Layout Science"})
    write_line(page, fonts, (56, 152), "Abstract", 9, "bold")
    order.append({"type": "heading", "text": "Abstract"})
    abstract = ("Two-column papers break naive extractors because the text layer stores reading order by drawing "
                "position, not by column. We recover order with a gutter model and band splitting.")
    write_line(page, fonts, (56, 166), "Two-column papers break naive extractors because the text layer stores reading order by drawing", 8.5)
    write_line(page, fonts, (56, 180), "position, not by column. We recover order with a gutter model and band splitting.", 8.5)
    order.append({"type": "paragraph", "text": abstract})

    write_line(page, fonts, (56, 210), "1 Introduction", 10, "bold")
    order.append({"type": "heading", "text": "1 Introduction"})
    left = ["Order errors survive into every downstream task:",
            "translation, retrieval and question answering all",
            "inherit the splice. A passage assembled from two",
            "columns reads fluently enough to escape review,",
            "which is why order must be checked against the",
            "page image rather than the extracted string."]
    right = ["That check needs a model of the page, not a",
             "heuristic over the string. We model each page as",
             "text lines with geometry, find the vertical",
             "corridor that no narrow line crosses, and read",
             "each column top to bottom inside the bands set",
             "by full-width elements."]
    order.append({"type": "paragraph", "text": " ".join(left)})
    y = 226
    for sentence in left:
        write_line(page, fonts, (56, y), sentence, 8.5)
        y += 11.5
    y = 226
    for sentence in right:
        write_line(page, fonts, (306, y), sentence, 8.5)
        y += 11.5

    grey_image(page, pymupdf.Rect(70, 310, 278, 400))
    write_line(page, fonts, (70, 414), "Fig. 1. Gutter detection on a synthetic two-column page.", 8)
    order.append({"type": "caption", "text": "Fig. 1. Gutter detection on a synthetic two-column page."})

    write_line(page, fonts, (70, 440), "Table 1. Parser settings and measured order accuracy.", 8)
    order.append({"type": "caption", "text": "Table 1. Parser settings and measured order accuracy."})
    xs = [70, 160, 250, 320]
    ys = [452, 468, 484, 500]
    draw_rules(page, xs, ys)
    cells = [["Setting", "Gutter", "Accuracy"], ["two-column", "auto", "0.94"], ["single-column", "off", "0.99"]]
    for r, row in enumerate(cells):
        for c, value in enumerate(row):
            write_line(page, fonts, (xs[c] + 3, ys[r] + 12), value, 8)
    order.append({"type": "table", "cells": cells})
    order.append({"type": "paragraph", "text": " ".join(right)})

    write_line(page, fonts, (250, 540), "P (x) = α x + β (1)", 9)
    order.append({"type": "formula", "text": "P (x) = α x + β", "number": "1"})

    write_line(page, fonts, (306, 570), "2 Method", 10, "bold")
    order.append({"type": "heading", "text": "2 Method"})
    method_r = ["We treat a page as a set of lines with geometry",
                "and detect the corridor from the lines themselves.",
                "Full-width elements split the page into bands, and",
                "each band is read column by column, top to bottom."]
    order.append({"type": "paragraph", "text": " ".join(method_r)})
    y = 586
    for sentence in method_r:
        write_line(page, fonts, (306, y), sentence, 8.5)
        y += 11.5

    write_line(page, fonts, (306, 680), "References", 10, "bold")
    order.append({"type": "heading", "text": "References"})
    refs = ["[1] Brown A. Reading order recovery. J Layout 2026;12:1-9.",
            "[2] Chen B. Table structure parsing. J Layout 2025;11:20-31."]
    y = 696
    for ref in refs:
        write_line(page, fonts, (306, y), ref, 7.5)
        y += 11
        order.append({"type": "reference", "text": ref})

    page2 = doc.new_page(width=595, height=842)
    write_line(page2, fonts, (56, 40), head, 7.5)
    write_line(page2, fonts, (295, 818), "2", 8, "sans")
    order.append({"type": "furniture", "text": head})
    order.append({"type": "furniture", "text": "2"})
    left2 = ["Across a column break a paragraph continues in the",
             "next column, and merging the halves by vertical",
             "position would reverse them. Keeping separate",
             "blocks with a continuation link preserves both",
             "order and boundary, so a reader can rejoin them",
             "deliberately instead of inheriting a splice."]
    right2 = ["Cross-page continuation is detected from the",
              "first line of the next page when it starts in",
              "lower case and the previous block has no stop.",
              "The same rule applies to tables: a continuation",
              "is linked only when column widths agree, since",
              "a column count alone is too weak to justify it."]
    order.append({"type": "paragraph", "text": " ".join(left2)})
    order.append({"type": "paragraph", "text": " ".join(right2)})
    y = 70
    for sentence in left2:
        write_line(page2, fonts, (56, y), sentence, 8.5)
        y += 11.5
    y = 70
    for sentence in right2:
        write_line(page2, fonts, (306, y), sentence, 8.5)
        y += 11.5
    write_line(page2, fonts, (306, 160), "Q = γ · R (2)", 9)
    order.append({"type": "formula", "text": "Q = γ · R", "number": "2"})

    doc.subset_fonts()
    doc.save(path, deflate=True, garbage=3)
    doc.close()
    return path, {
        "name": "fx_two_column",
        "pages": 2,
        "expected_order": order,
        "expected_equations": ["1", "2"],
        "expected_sections": ["Abstract", "1 Introduction", "2 Method", "References"],
        "table": {"cells": cells, "rows": 4, "cols": 3},
        "furniture_texts": [head],
        "columns_per_page": {"0": 2, "1": 2},
    }


def build_tables(fonts: dict) -> tuple[str, dict]:
    path = os.path.join(FIXTURES, "fx_tables.pdf")
    doc = pymupdf.open()
    page = doc.new_page(width=595, height=842)
    write_line(page, fonts, (56, 70), "3 Results", 10, "bold")
    write_line(page, fonts, (56, 90), "Table 2. Isolation methods with a merged header row.", 8)

    xs = [56, 150, 240, 330, 420, 500]
    ys = [100, 116, 132, 150, 168, 186, 204, 222]
    shape = page.new_shape()
    for y in ys:
        shape.draw_line((xs[0], y), (xs[-1], y))
    for x in xs:                        # data rows keep every column line
        shape.draw_line((x, ys[2]), (x, ys[-1]))
    for x in [56, 150, 330, 500]:       # header keeps its merged groups only
        shape.draw_line((x, ys[0]), (x, ys[2]))
    shape.finish(color=(0, 0, 0), width=0.6)
    shape.commit()

    write_line(page, fonts, (153, 112), "Method parameters", 8)
    write_line(page, fonts, (333, 112), "Measured outcome", 8)
    header = ["Method", "Type", "Volume", "Time", "Score"]
    for c, value in enumerate(header):
        write_line(page, fonts, (xs[c] + 3, 128), value, 8)
    rows = [["Ultracentrifugation", "Density", "mL", "Hours", "0.71"],
            ["Immuno-affinity", "Antibody", "uL", "Minutes", "0.83"],
            ["Microfluidics", "Combinatorial", "uL", "Minutes", "0.66"],
            ["Field flow", "Diffusion", "mL", "Hours", "0.59"],
            ["Size exclusion", "Pore size", "mL", "Minutes", "0.62"]]
    for r, row in enumerate(rows):
        for c, value in enumerate(row):
            write_line(page, fonts, (xs[c] + 3, ys[r + 2] + 13), value, 8)
    write_line(page, fonts, (56, 245), "Each method was scored on the same sample set, so the last column is comparable.", 8.5)

    page2 = doc.new_page(width=595, height=842)
    write_line(page2, fonts, (56, 70), "Table 2 (continued).", 8)
    xs2 = [56, 150, 240, 330, 420, 500]
    ys2 = [80, 96, 114, 132, 150]
    draw_rules(page2, xs2, ys2)
    rows2 = [["Method", "Type", "Volume", "Time", "Score"],
             ["Precipitation", "Polymer", "mL", "Hours", "0.55"],
             ["Ultrafiltration", "Membrane", "mL", "Minutes", "0.68"],
             ["Affinity column", "Ligand", "uL", "Minutes", "0.79"]]
    for r, row in enumerate(rows2):
        for c, value in enumerate(row):
            write_line(page2, fonts, (xs2[c] + 3, ys2[r] + 12), value, 8)
    write_line(page2, fonts, (56, 180), "The continued table repeats the header so that each page stays readable.", 8.5)

    doc.subset_fonts()
    doc.save(path, deflate=True, garbage=3)
    doc.close()
    truth_cells = [header] + rows
    return path, {
        "name": "fx_tables",
        "pages": 2,
        "expected_order": [
            {"type": "heading", "text": "3 Results"},
            {"type": "caption", "text": "Table 2. Isolation methods with a merged header row."},
            {"type": "table", "cells": truth_cells},
            {"type": "caption", "text": "Table 2 (continued)."},
            {"type": "table", "cells": rows2},
        ],
        "expected_equations": [],
        "expected_sections": ["3 Results"],
        "table": {"cells": truth_cells, "rows": 6, "cols": 5,
                  "merged_header": True,
                  "continued_cells": rows2},
        "furniture_texts": [],
    }


def build_scanned(fonts: dict, source: str) -> tuple[str, dict]:
    path = os.path.join(FIXTURES, "fx_scanned.pdf")
    src = pymupdf.open(source)
    page = src[0]
    pix = page.get_pixmap(dpi=150)
    out = pymupdf.open()
    new_page = out.new_page(width=page.rect.width, height=page.rect.height)
    new_page.insert_image(new_page.rect, pixmap=pix)
    out.save(path, deflate=True)
    out.close()
    src.close()
    return path, {
        "name": "fx_scanned",
        "pages": 1,
        "expected_order": [],
        "expected_equations": [],
        "expected_sections": [],
        "table": None,
        "furniture_texts": [],
        "expect_no_text_layer": True,
    }


def main() -> int:
    os.makedirs(FIXTURES, exist_ok=True)
    fonts = load_fonts()
    a_path, a_truth = build_two_column(fonts)
    b_path, b_truth = build_tables(fonts)
    c_path, c_truth = build_scanned(fonts, a_path)
    truth = {"fixtures": [a_truth, b_truth, c_truth],
             "fonts_used": {role: (f.name if hasattr(f, "name") else "builtin") for role, f in fonts.items()}}
    with open(os.path.join(FIXTURES, "ground_truth.json"), "w", encoding="utf-8") as fh:
        json.dump(truth, fh, ensure_ascii=False, indent=1)
    print(json.dumps({"created": [a_path, b_path, c_path], "truth": os.path.join(FIXTURES, "ground_truth.json")},
                     ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
