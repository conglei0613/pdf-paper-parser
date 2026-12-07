# 输出契约

`parse_pdf.py` 产出一份 JSON 与两份 Markdown：`<name>.md` 是干净正文（可直接当论文读），
`<name>.evidence.md` 是同一内容加证据标记与核对附录。JSON 是权威结果，两份 Markdown 都必须与它一致。
图区另外渲染成 `figures/*.png`。

## 顶层字段

| 字段 | 含义 |
|---|---|
| `schema_version` | 输出格式版本，当前 `1.0` |
| `parser` | 顺序模型标识，当前 `column-band-v1` |
| `document` | 文件名、sha256、页数、标题、作者/单位、DOI、语言猜测、正文字号 |
| `parse_status` | 状态机结果，见下 |
| `reading_order` | 每页栏数 `columns_per_page`；逐页文字覆盖率 `page_text_coverage`（无序字符召回，<0.95 的页在 `pages_below_0.95`）|
| `blocks` | 正文块数组，阅读顺序即数组顺序；一块对应 PDF 里的一处版式切口，不等于一段 |
| `flow` | 阅读流：把切口重新接回的段落、图区位置、题注与表格的统一输出序列，见下 |
| `block_lines` | 每个块的行级文本与 bbox，用于逐行核对 |
| `sections` | 章节树（扁平数组，靠 `level` 表示层级） |
| `tables` | 表格数组，含单元格坐标与 Markdown |
| `formulas` | 公式数组，含编号与符号丢失标记 |
| `figures` | 图区数组：`bbox`、`kind`（raster/vector）、`caption_block`、`inner_text`（图内刻度/面板字母，已与正文分离）、`image`（渲染后的 PNG 与裁剪框）|
| `page_furniture` | 已剔除的页眉/页脚/页码；`kind` 另含 `decorative`（条形码条、装饰符号）|
| `references` | 参考文献条目 |
| `uncertainties` | 不确定项，必须原样转述给用户 |

## 阅读流对象

`flow` 是给渲染与 Agent 直接用的顺序视图，元素按阅读顺序排列：

```json
{"kind": "para", "text": "……", "block_ids": ["p0b9", "p0b10", "p1b12"], "page": 0}
{"kind": "heading", "level": 1, "text": "Results", "block_ids": ["p1b14"], "page": 1}
{"kind": "figure", "figure_id": "fig1-0", "page": 1, "image": "figures/fig1.png",
 "bbox": [...], "inner_text_count": 41}
{"kind": "caption", "text": "Fig. 1 | ……", "block_ids": ["p1b17", "p1b22"], "page": 1}
```

`kind` 取值：`title` `meta` `banner` `toc` `heading` `para` `caption` `figure` `figure_note`
`footnote` `formula` `reference` `table` `table_text`。

约定：

- 一个 `para` 的 `block_ids` 可能有多块：版式在栏缝、页边或图注处把同一段切开，这里已接回一段。
  `blocks` 保持切开的状态与各自 bbox，供逐块核对；`flow` 是接回后的读法。两者不冲突。
- `figure` 紧跟它上方的正文，之后才是 `figure_note` 与 `caption`：文 → 图 → 题注。
- `figure.image` 为相对 Markdown 的路径；`--no-figures` 时为 `null`，此时 Markdown 输出图区位置说明。

## 块对象

```json
{
  "id": "p3b12",
  "page": 3,
  "order": 12,
  "type": "paragraph",
  "text": "……",
  "bbox": [56.0, 218.0, 286.0, 230.0],
  "size": 8.5,
  "bold": false,
  "fonts": ["TimesNewRomanPSMT"],
  "section_id": "sec-4",
  "in_table": false,
  "evidence": {"page": 3, "bbox": [56.0, 218.0, 286.0, 230.0], "src_block": 12, "line_count": 6}
}
```

`type` 取值：`title` `meta` `banner` `heading` `references_heading` `paragraph` `caption`
`footnote` `formula` `reference` `toc` `table_text`。引用时只用 `id`，不要用序号位置——序号会随重跑变化。

## 状态机

```json
"parse_status": {
  "status": "success | partial | cannot_determine | refused",
  "reasons": ["pages_needing_ocr:4,5"],
  "pages_ok": 8,
  "pages_needs_ocr": [4, 5],
  "glyph_loss_blocks": ["p2b7"],
  "text_chars": 41230
}
```

判定规则：

- 全部页无文字层 → `cannot_determine`，`reasons` 含 `no_text_layer_all_pages`
- 部分页无文字层、存在私有区/替换字符、正文少于 200 字符 → `partial`
- 加密且需要密码 → `cannot_determine`，`reasons` 含 `encrypted_pdf_requires_password`
- 其余 → `success`

`success` 不等于"完美"：它只表示没有触发上述降级条件。表格结构性缺陷仍会出现在 `uncertainties`。

## 表格对象

```json
{
  "id": "t2-0",
  "page": 2,
  "bbox": [46.0, 566.0, 549.0, 739.0],
  "n_rows": 21,
  "n_cols": 8,
  "cells": [{"text": "Isolation Method", "bbox": [46.0, 566.0, 170.6, 573.2],
             "row": 0, "col": 0, "rowspan": 1, "colspan": 1}],
  "caption": "Table 1 Comparison of performance metrics …",
  "caption_block": "p2b41",
  "markdown": "| … |",
  "continues_table_id": null,
  "status": "parsed | partial"
}
```

块级续接同理：题注被排成左右两半、段落跨栏续接时，后半块带 `continues_block_id`
（题注另有 `caption_part: 2`）。`blocks` 里只链接不拼接，`flow` 里才接回一段——
原文边界不能被改写，阅读体验也不该被版式切口打断。

跨页续表只做链接（`continues_table_id`），不合并单元格内容。链接条件是：同页宽、列数一致、
续表无独立题注且位于下一页顶部。列宽不一致时不链接——仅列数相同不足以证明是同一张表。

## 公式对象

```json
{"id": "eq-p4b9", "block_id": "p4b9", "page": 4, "bbox": [...],
 "text": "P (x) = α x + β", "equation_number": "1", "glyph_loss": false, "source": "text_layer"}
```

`glyph_loss: true` 表示该块文字层里含私有区字符（U+E000–U+F8FF）或替换字符（U+FFFD），
即该处符号无法映射成 Unicode。这种情况一律标为"不可读"，不得猜测补全。

## 不确定项

```json
{"scope": "page", "page": 4, "issue": "该页没有可用文字层（疑似扫描件）",
 "action": "如需该页内容，请接入 OCR 后重跑，或由人工核对页面图像"}
```

`scope`：`document` / `page` / `block` / `table`。回答用户时必须逐条转述 `issue` 与 `action`。

## Markdown 约定

两份文件正文相同，差别只在标记与附录：

| | `<name>.md`（干净正文） | `<name>.evidence.md`（核对版） |
|---|---|---|
| 段落 | 纯文本 | 段尾 `` `[pX·bY]` ``，跨块段写作 `` `[p0·b9]`…`[p1·b12]` `` |
| 解析状态 | 不输出 | 文件头输出 |
| 图区 | `![Fig. 1](figures/fig1.png)` + 题注 | 同左，另在附录列 bbox 与图内文字行数 |
| 页眉/不确定项 | 不输出 | 末尾固定两节 |

共同约定：

- 章节标题用 `##` 起（`level+1`）
- 公式写作 `$$ … $$`，符号丢失时追加 `⚠️符号丢失`
- 表格题注只随表格出现一次，不重复成独立段落
- 干净正文不出现任何定位标记：定位信息只在 `evidence.md` 与 JSON 里

## 兼容性

字段只增不改。新增字段必须带默认值，旧读取方忽略未知字段即可。`schema_version` 在主版本变更时递增。
