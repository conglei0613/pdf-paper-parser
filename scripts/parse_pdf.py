#!/usr/bin/env python3
"""CLI for the deterministic PDF parser.

Usage:
  python parse_pdf.py INPUT.pdf --out OUTDIR
  python parse_pdf.py INPUT.pdf --out OUTDIR --question "论文用的学习率是多少？"

Writes <stem>.parsed.json (structured, evidence-tagged), <stem>.md (clean
document: text, figures, captions) and <stem>.evidence.md (same content with
[p<page>·b<block>] citations and the audit appendices). Figures are rendered to
OUTDIR/figures/*.png. Exit codes:
0 success, 2 partial, 3 cannot determine, 4 input error.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import parser_core as core  # noqa: E402

EXIT = {"success": 0, "partial": 2, "cannot_determine": 3, "refused": 3}

BLOCK_ID_RE = re.compile(r"^p(\d+)b(\d+)$")


def block_mark(block_id: str) -> str:
    m = BLOCK_ID_RE.match(block_id)
    return f"`[p{m.group(1)}·b{m.group(2)}]`" if m else f"`[{block_id}]`"


def marks(item: dict, evidence: bool) -> str:
    if not evidence:
        return ""
    ids = item.get("block_ids") or []
    if not ids:
        return ""
    if len(ids) == 1:
        return " " + block_mark(ids[0])
    return f" {block_mark(ids[0])}…{block_mark(ids[-1])}"


def figure_alt(item: dict, figures: dict) -> str:
    fig = figures.get(item["figure_id"]) or {}
    m = re.match(r"^(Fig(?:ure)?\.?\s*\d+[a-z]?)", fig.get("caption") or "")
    if m:
        return m.group(1)
    return f"{item['figure_id']} (p{item['page'] + 1})"


def status_header(result: dict) -> list[str]:
    doc = result["document"]
    status = result["parse_status"]
    out = ["## 解析状态", f"- 状态：**{status['status']}**"]
    if status["reasons"]:
        out.append(f"- 原因：{'; '.join(status['reasons'])}")
    out.append(f"- 页数：{doc['pages_parsed']}/{doc['n_pages']}；正文块：{len(result['blocks'])}；"
               f"表格：{len(result['tables'])}；公式：{len(result['formulas'])}；"
               f"图区：{len(result['figures'])}")
    out.append(f"- 阅读顺序模型：{result['reading_order']['model']}；"
               f"每页栏数：{result['reading_order']['columns_per_page']}")
    cov = result["reading_order"].get("page_text_coverage") or {}
    if cov:
        worst = min(cov.items(), key=lambda kv: kv[1])
        out.append(f"- 页面文字覆盖率（无序字符召回）：最低 p{worst[0]}={worst[1]}；"
                   f"{'全部 ≥0.99' if worst[1] >= 0.99 else '存在缺字页，见不确定项'}")
    if doc.get("doi"):
        out.append(f"- DOI：{doc['doi']}")
    return out


def render_markdown(result: dict, evidence: bool = False) -> str:
    """Render the reading flow; evidence mode adds citations and audit sections."""
    doc = result["document"]
    stem = os.path.splitext(doc["path"])[0]
    tables = {t["id"]: t for t in result["tables"]}
    figures = {f["id"]: f for f in result["figures"]}
    out: list[str] = [f"# {doc.get('title') or stem}", ""]
    if evidence:
        out.extend(status_header(result))
        out.append("")
    elif result["parse_status"]["status"] != "success":
        reasons = "；".join(result["parse_status"]["reasons"]) or "见证据版附录"
        out.extend([f"> ⚠️ 解析状态：{result['parse_status']['status']}（{reasons}），"
                    f"本文件内容不完整，核对请见 {stem}.evidence.md", ""])
    banners: list[dict] = []
    last_kind = ""
    for item in result.get("flow") or []:
        kind = item["kind"]
        text = item.get("text") or ""
        mark = marks(item, evidence)
        if last_kind in ("formula", "reference") and kind not in ("formula", "reference"):
            out.append("")
        last_kind = kind if kind not in ("banner", "title") else last_kind
        if kind == "title":
            continue
        if kind == "banner":
            banners.append(item)
            continue
        if kind == "meta":
            out.extend([f"*{text}*{mark}", ""])
            continue
        if kind == "heading":
            out.extend([f"{'#' * (item['level'] + 1)} {text}{mark}", ""])
            continue
        if kind == "para":
            out.extend([f"{text}{mark}", ""])
            continue
        if kind == "caption":
            out.extend([f"**{text}**{mark}", ""])
            continue
        if kind == "figure":
            alt = figure_alt(item, figures)
            if item.get("image"):
                out.append(f"![{alt}]({item['image']})")
            else:
                out.append(f"> 图区 {item['figure_id']} p{item['page'] + 1} "
                           f"bbox={item['bbox']}（图像未渲染）")
            out.append("")
            continue
        if kind == "figure_note":
            out.extend([f"*{text}*{mark}", ""])
            continue
        if kind == "footnote":
            out.extend([f"> 脚注：{text} {mark}".rstrip(), ""])
            continue
        if kind == "formula":
            numbered = re.search(r"\(\s*\d+[a-z]?\s*\)\s*$", text)
            number = (f"  ({item['equation_number']})"
                      if item.get("equation_number") and not numbered else "")
            flag = " ⚠️符号丢失" if item.get("glyph_loss") else ""
            out.append(f"$$ {text} $${number}{flag}{mark}")
            continue
        if kind == "reference":
            entries = core.split_reference_block(text, min_entries=2)
            out.extend(f"- {entry}{mark}" for entry in entries)
            continue
        if kind == "table":
            table = tables.get(item["table_id"]) or {}
            cap = table.get("caption") or ""
            if cap:
                out.extend([f"**{cap}**{mark}", ""])
            elif evidence:
                out.extend([f"**表格（无识别到题注）** `[p{table.get('page')}·table:{table.get('id')}]`", ""])
            if table.get("markdown"):
                out.extend([table["markdown"], ""])
            else:
                out.extend(["（表格结构未还原，单元格为空）", ""])
            continue
        if kind == "table_text":
            continue
        out.extend([f"{text}{mark}", ""])
    if evidence:
        out.extend(audit_appendix(result, banners))
    while out and not out[-1].strip():
        out.pop()
    rendered = sum(1 for f in result.get("figures") or [] if (f.get("image") or {}).get("path"))
    if evidence:
        tail = "；每个 `[pX·bY]` 可定位到原文页码与文本块。*"
    elif rendered:
        tail = f"；{rendered} 个图区已渲染到 figures/，插在正文对应位置。*"
    elif result.get("figures"):
        tail = "；图区未渲染（--no-figures），位置见 evidence 版附录。*"
    else:
        tail = "。*"
    out.extend(["", "---", f"*由 {result['parser']} 生成；sha256={doc['sha256'][:16]}…" + tail])
    return "\n".join(out)


def audit_appendix(result: dict, banners: list[dict]) -> list[str]:
    out: list[str] = []
    if banners:
        out.extend(["", "## 封面与目录元素（不计入正文顺序）"])
        for block in banners:
            out.append(f"- 刊头/声明：{block['text']} {marks(block, True).strip()}")
    if result.get("figures"):
        out.extend(["", "## 图区（按页面坐标，图内文字已与正文分离）"])
        for fig in sorted(result["figures"], key=lambda f: (f["page"], f["bbox"][1])):
            cap = (fig.get("caption") or "").split(".")[0][:70]
            image = (fig.get("image") or {}).get("path") or "未渲染"
            out.append(f"- {fig['id']} p{fig['page']} {fig['kind']} bbox={fig['bbox']} "
                       f"图像={image} 图内文字行={fig.get('inner_text_count') or 0} "
                       f"题注块={fig.get('caption_block')} | {cap}")
    if result["page_furniture"]:
        out.extend(["", "## 已剔除的页眉 / 页脚 / 页码"])
        for item in result["page_furniture"]:
            out.append(f"- p{item['page']} [{item['kind']}] {item['text']!r} bbox={item['bbox']}")
    if result["uncertainties"]:
        out.extend(["", "## 不确定与未报告项"])
        for item in result["uncertainties"]:
            loc = f"p{item.get('page')}" if item.get("page") is not None else "全文"
            target = f" {item.get('block_id') or item.get('table_id') or ''}".rstrip()
            out.append(f"- [{loc}{target}] {item['issue']} → {item['action']}")
    return out


def retrieve(result: dict, question: str, top_k: int = 6) -> list[dict]:
    tokens = [t for t in re.findall(r"[0-9a-zA-Z\u3400-\u9fff]+", question.lower()) if len(t) > 1]
    if not tokens:
        return []
    scored = []
    for block in result["blocks"]:
        if block["type"] in ("table_text",):
            continue
        text = block["text"].lower()
        hits = sum(1 for t in tokens if t in text)
        if not hits:
            continue
        score = hits / len(tokens) + 0.3 * (hits / max(1, len(text) / 180))
        scored.append((score, block))
    scored.sort(key=lambda x: -x[0])
    picked = [b for _, b in scored[:top_k]]
    for table in result["tables"]:
        if any(t in (table.get("caption") or "").lower() for t in tokens):
            picked.append({"id": table["id"], "page": table["page"], "type": "table",
                           "text": table.get("caption") or "", "bbox": table["bbox"]})
    return picked


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Layout-aware scientific PDF parser")
    ap.add_argument("pdf", nargs="?", default=None)
    ap.add_argument("--out", default="out")
    ap.add_argument("--max-pages", type=int, default=None)
    ap.add_argument("--no-tables", action="store_true")
    ap.add_argument("--question", default=None)
    ap.add_argument("--quiet", action="store_true")
    ap.add_argument("--no-figures", action="store_true",
                    help="不渲染图区 PNG，只在 Markdown 里留位置说明")
    ap.add_argument("--md-style", choices=("clean", "evidence", "both"), default="both",
                    help="clean=纯文档正文；evidence=带 [pX·bY] 标记与核对附录；both=两份都写")
    ap.add_argument("--version-check", action="store_true",
                    help="打印依赖版本与可用性后退出")
    args = ap.parse_args(argv)

    if args.version_check:
        import pymupdf
        info = {"python": sys.version.split()[0], "pymupdf": pymupdf.__version__}
        try:
            import pymupdf4llm  # noqa: F401
            info["pymupdf4llm"] = "available (baseline only)"
        except Exception:
            info["pymupdf4llm"] = "missing (optional)"
        try:
            import rapidocr_onnxruntime  # noqa: F401
            info["ocr"] = "rapidocr available"
        except Exception:
            info["ocr"] = "missing (scanned pages will be flagged, not read)"
        print(json.dumps(info, ensure_ascii=False))
        return 0
    if not os.path.isfile(args.pdf):
        print(f"输入文件不存在: {args.pdf}", file=sys.stderr)
        return 4
    os.makedirs(args.out, exist_ok=True)
    figure_dir = None if args.no_figures else os.path.join(args.out, "figures")
    try:
        result = core.parse_pdf(args.pdf, max_pages=args.max_pages, want_tables=not args.no_tables,
                                figure_dir=figure_dir, figure_rel="figures")
    except Exception as exc:  # keep the failure visible instead of guessing
        print(f"解析失败: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 4

    stem = os.path.splitext(os.path.basename(args.pdf))[0]
    json_path = os.path.join(args.out, f"{stem}.parsed.json")
    md_path = os.path.join(args.out, f"{stem}.md")
    evidence_path = os.path.join(args.out, f"{stem}.evidence.md")
    if args.question:
        result["evidence_for_question"] = {
            "question": args.question,
            "answer": None,
            "note": "候选证据由脚本检索给出；答案措辞必须由 Agent 依据这些 block 组织，"
                    "每个结论都要附 block_id，材料未覆盖时写“材料未报告”。",
            "candidates": [
                {"block_id": b["id"], "page": b["page"], "type": b["type"],
                 "quote": b["text"][:600], "bbox": b.get("bbox")}
                for b in retrieve(result, args.question)
            ],
        }
    with open(json_path, "w", encoding="utf-8") as fh:
        json.dump(result, fh, ensure_ascii=False, indent=1)
    if args.md_style in ("clean", "both"):
        with open(md_path, "w", encoding="utf-8") as fh:
            fh.write(render_markdown(result, evidence=False))
    if args.md_style in ("evidence", "both"):
        with open(evidence_path, "w", encoding="utf-8") as fh:
            fh.write(render_markdown(result, evidence=True))

    status = result["parse_status"]["status"]
    if not args.quiet:
        print(json.dumps({
            "status": status,
            "pages": result["document"]["pages_parsed"],
            "blocks": len(result["blocks"]),
            "tables": len(result["tables"]),
            "formulas": len(result["formulas"]),
            "sections": len(result["sections"]),
            "figures": len(result["figures"]),
            "figure_images": sum(1 for f in result["figures"] if (f.get("image") or {}).get("path")),
            "columns_per_page": result["reading_order"]["columns_per_page"],
            "json": json_path,
            "markdown": md_path if args.md_style in ("clean", "both") else None,
            "evidence_markdown": evidence_path if args.md_style in ("evidence", "both") else None,
        }, ensure_ascii=False))
    return EXIT.get(status, 3)


if __name__ == "__main__":
    raise SystemExit(main())
