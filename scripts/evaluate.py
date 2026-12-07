#!/usr/bin/env python3
"""Measure the parser against known ground truth and against two baselines.

Baselines:
  pymupdf_blocks - PyMuPDF's own block order and text (what an agent gets when it
                   just calls a text extractor)
  pymupdf4llm    - the popular Markdown converter, text metrics only

Every number here comes from an actual run on the fixtures in ../fixtures, whose
ground truth is known by construction.
"""
from __future__ import annotations

import argparse
import difflib
import json
import os
import re
import sys
import threading

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import pymupdf  # noqa: E402
import parser_core as core  # noqa: E402

HERE = os.path.dirname(os.path.abspath(__file__))
SKILL_ROOT = os.path.normpath(os.path.join(HERE, ".."))
FIXTURES = os.path.join(SKILL_ROOT, "fixtures")
BODY_TYPES = {"paragraph", "heading", "caption", "formula", "reference", "references_heading", "meta"}


def canon(text: str) -> str:
    return re.sub(r"\s+", "", (text or "").lower())


def similarity(a: str, b: str) -> float:
    if not a or not b:
        return 0.0
    return difflib.SequenceMatcher(None, canon(a), canon(b)).ratio()


def lcs_ratio(sequence: list[int], n_truth: int) -> float:
    if n_truth == 0:
        return 1.0
    if not sequence:
        return 0.0
    # longest increasing subsequence gives the order agreement
    tail: list[int] = []
    for value in sequence:
        lo, hi = 0, len(tail)
        while lo < hi:
            mid = (lo + hi) // 2
            if tail[mid] < value:
                lo = mid + 1
            else:
                hi = mid
        if lo == len(tail):
            tail.append(value)
        else:
            tail[lo] = value
    return len(tail) / n_truth


def match_order(blocks: list[dict], truth_items: list[dict]) -> list[int]:
    used: set[int] = set()
    seq: list[int] = []
    for block in blocks:
        best = (-1, 0.0)
        for idx, item in enumerate(truth_items):
            if idx in used:
                continue
            score = similarity(block.get("text", ""), item.get("text", ""))
            if score > best[1]:
                best = (idx, score)
        if best[0] >= 0 and best[1] >= 0.55:
            used.add(best[0])
            seq.append(best[0])
    return seq


def truth_plain_text(truth_items: list[dict]) -> str:
    parts = []
    for item in truth_items:
        if item.get("text"):
            parts.append(item["text"])
        for row in item.get("cells", []) or []:
            parts.extend(str(c) for c in row if c)
    return " ".join(parts)


def text_fidelity(all_text: str, truth_text: str) -> float:
    if not truth_text:
        return 1.0
    return difflib.SequenceMatcher(None, canon(truth_text), canon(all_text)).ratio()


def verbatim_rate(all_text: str, truth_items: list[dict]) -> float:
    items = [i for i in truth_items if i.get("type") not in ("furniture", "table")]
    if not items:
        return 1.0
    haystack = canon(all_text)
    hits = sum(1 for item in items if canon(item["text"]) and canon(item["text"]) in haystack)
    return hits / len(items)


def furniture_leak(all_text: str, furniture: list[str]) -> int:
    hay = canon(all_text)
    return sum(1 for text in furniture if canon(text) and canon(text) in hay)


def table_scores(result: dict, truth: dict) -> dict:
    truth_table = truth.get("table")
    if not truth_table:
        return {"precision": 1.0, "recall": 1.0, "f1": 1.0, "applicable": False}
    expected = {canon(c) for row in truth_table["cells"] for c in row if canon(c)}
    flat = {canon(c["text"]) for t in result["tables"] for c in t["cells"] if canon(c["text"])}
    hit = len(expected & flat)
    precision = hit / len(flat) if flat else 0.0
    recall = hit / len(expected) if expected else 0.0
    f1 = 0.0 if precision + recall == 0 else 2 * precision * recall / (precision + recall)
    return {"precision": round(precision, 3), "recall": round(recall, 3),
            "f1": round(f1, 3), "applicable": True,
            "expected_cells": len(expected), "parsed_cells": len(flat), "matched": hit}


def section_recall(result: dict, truth: dict) -> float:
    expected = [s for s in truth.get("expected_sections", []) if s]
    if not expected:
        return 1.0
    parsed = [s["title"] for s in result["sections"]]
    hits = 0
    for title in expected:
        if any(similarity(title, p) >= 0.7 for p in parsed):
            hits += 1
    return hits / len(expected)


def equation_recall(result: dict, truth: dict) -> float:
    expected = truth.get("expected_equations", [])
    if not expected:
        return 1.0
    found = {f["equation_number"] for f in result["formulas"] if f["equation_number"]}
    return len(set(expected) & found) / len(expected)


def evaluate_skill(pdf_path: str, truth: dict) -> dict:
    result = core.parse_pdf(pdf_path)
    cell_text = " ".join(
        c["text"]
        for tb in result["tables"]
        for c in sorted(tb["cells"], key=lambda x: (x["row"], x["col"]))
        if c["text"]
    )
    body_text = "\n".join(b["text"] for b in result["blocks"] if b["type"] in BODY_TYPES) + " " + cell_text
    truth_items = [i for i in truth.get("expected_order", []) if i.get("type") not in ("furniture", "table")]
    order_seq = match_order([b for b in result["blocks"] if b["type"] in BODY_TYPES], truth_items)
    metrics = {
        "order_accuracy": round(lcs_ratio(order_seq, len(truth_items)), 3),
        "text_fidelity": round(text_fidelity(body_text, truth_plain_text(truth.get("expected_order", []))), 3),
        "verbatim_paragraph_rate": round(verbatim_rate(body_text, truth_items), 3),
        "furniture_leak": furniture_leak(body_text, truth.get("furniture_texts", [])),
        "section_recall": round(section_recall(result, truth), 3),
        "equation_recall": round(equation_recall(result, truth), 3),
        "table": table_scores(result, truth),
        "status": result["parse_status"]["status"],
        "needs_ocr_pages": result["parse_status"]["pages_needs_ocr"],
        "columns_per_page": result["reading_order"]["columns_per_page"],
    }
    if truth.get("expect_no_text_layer"):
        metrics["no_text_layer_flagged"] = bool(result["parse_status"]["pages_needs_ocr"])
    return metrics


def evaluate_baseline(pdf_path: str, truth: dict) -> dict:
    doc = pymupdf.open(pdf_path)
    blocks = []
    all_text = []
    for page in doc:
        for block in page.get_text("blocks"):
            text = core.norm_text(block[4].replace("\n", " "))
            if not text:
                continue
            blocks.append({"text": text, "bbox": list(block[:4])})
            all_text.append(text)
    doc.close()
    truth_items = [i for i in truth.get("expected_order", []) if i.get("type") not in ("furniture", "table")]
    body_text = "\n".join(all_text)
    order_seq = match_order(blocks, truth_items)
    metrics = {
        "order_accuracy": round(lcs_ratio(order_seq, len(truth_items)), 3),
        "text_fidelity": round(text_fidelity(body_text, truth_plain_text(truth.get("expected_order", []))), 3),
        "verbatim_paragraph_rate": round(verbatim_rate(body_text, truth_items), 3),
        "furniture_leak": furniture_leak(body_text, truth.get("furniture_texts", [])),
        "section_recall": 0.0,
        "equation_recall": 0.0,
        "table": {"precision": 0.0, "recall": 0.0, "f1": 0.0, "applicable": bool(truth.get("table"))},
        "status": "n/a",
        "needs_ocr_pages": [],
        "columns_per_page": {},
    }
    eqs = truth.get("expected_equations", [])
    if eqs:
        metrics["equation_recall"] = round(
            sum(1 for e in eqs if f"({e})" in body_text) / len(eqs), 3)
    if truth.get("expect_no_text_layer"):
        metrics["no_text_layer_flagged"] = len(all_text) == 0
    return metrics


def evaluate_pymupdf4llm(pdf_path: str, truth: dict) -> dict | None:
    try:
        import pymupdf4llm
    except Exception:
        return None
    # pymupdf4llm shells out to a layout helper that writes CJK diagnostics in the
    # ANSI codepage; on Windows its own reader thread then dies on a UnicodeDecode
    # error and dumps a traceback into our log. The text still comes back, so the
    # failure is decoration — keep it out of the transcript instead of letting it
    # look like our parser broke.
    prev_hook = threading.excepthook

    def quiet(args: threading.ExceptHookArgs) -> None:
        if args.exc_type is UnicodeDecodeError:
            return
        prev_hook(args)

    threading.excepthook = quiet
    try:
        text = pymupdf4llm.to_markdown(pdf_path)
    except Exception:
        return None
    finally:
        threading.excepthook = prev_hook
    truth_items = truth.get("expected_order", [])
    return {
        "text_fidelity": round(text_fidelity(text, truth_plain_text(truth.get("expected_order", []))), 3),
        "furniture_leak": furniture_leak(text, truth.get("furniture_texts", [])),
        "verbatim_paragraph_rate": round(verbatim_rate(text, truth_items), 3),
    }


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Fixture-based accuracy measurement")
    ap.add_argument("--out", default=os.path.normpath(os.path.join(SKILL_ROOT, "..", "results")))
    args = ap.parse_args(argv)

    os.makedirs(args.out, exist_ok=True)
    with open(os.path.join(FIXTURES, "ground_truth.json"), encoding="utf-8") as fh:
        truth_all = json.load(fh)

    report = {"fixtures": [], "summary": {}}
    for truth in truth_all["fixtures"]:
        pdf = os.path.join(FIXTURES, f"{truth['name']}.pdf")
        if not os.path.isfile(pdf):
            continue
        entry = {
            "name": truth["name"],
            "skill": evaluate_skill(pdf, truth),
            "baseline_pymupdf_blocks": evaluate_baseline(pdf, truth),
        }
        p4l = evaluate_pymupdf4llm(pdf, truth)
        if p4l:
            entry["baseline_pymupdf4llm"] = p4l
        report["fixtures"].append(entry)

    def mean(key: str, which: str) -> float:
        values = [f[which].get(key) for f in report["fixtures"]
                  if isinstance(f[which].get(key), (int, float))]
        return round(sum(values) / len(values), 3) if values else 0.0

    report["summary"] = {
        "skill_order_accuracy": mean("order_accuracy", "skill"),
        "baseline_order_accuracy": mean("order_accuracy", "baseline_pymupdf_blocks"),
        "skill_text_fidelity": mean("text_fidelity", "skill"),
        "baseline_text_fidelity": mean("text_fidelity", "baseline_pymupdf_blocks"),
        "skill_furniture_leak": mean("furniture_leak", "skill"),
        "baseline_furniture_leak": mean("furniture_leak", "baseline_pymupdf_blocks"),
        "skill_section_recall": mean("section_recall", "skill"),
        "skill_table_f1": round(sum(f["skill"]["table"]["f1"] for f in report["fixtures"]
                                    if f["skill"]["table"]["applicable"]) /
                                max(1, sum(1 for f in report["fixtures"] if f["skill"]["table"]["applicable"])), 3),
    }

    with open(os.path.join(args.out, "metrics.json"), "w", encoding="utf-8") as fh:
        json.dump(report, fh, ensure_ascii=False, indent=1)

    rows = ["| Fixture | Metric | Skill | PyMuPDF blocks | pymupdf4llm |",
            "|---|---|---|---|---|"]
    for fixture in report["fixtures"]:
        s = fixture["skill"]
        b = fixture["baseline_pymupdf_blocks"]
        p = fixture.get("baseline_pymupdf4llm", {})
        for key, label in (("order_accuracy", "阅读顺序一致率"), ("text_fidelity", "正文保真度"),
                           ("verbatim_paragraph_rate", "逐字段落命中率"), ("furniture_leak", "页眉页脚混入数"),
                           ("section_recall", "章节召回"), ("equation_recall", "公式编号召回")):
            rows.append(f"| {fixture['name']} | {label} | {s.get(key)} | {b.get(key)} | {p.get(key, '—')} |")
        table = s["table"]
        if table["applicable"]:
            rows.append(f"| {fixture['name']} | 表格单元格 F1 | {table['f1']} | 0.0 | — |")
    with open(os.path.join(args.out, "metrics.md"), "w", encoding="utf-8") as fh:
        fh.write("\n".join(rows) + "\n")
    print(json.dumps(report["summary"], ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
