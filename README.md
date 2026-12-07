# 文献提取 Skill · pdf-paper-parser

一个可直接装载的 Agent Skill：把科研 PDF 还原成**能直接读的正文 + 能逐句核对的证据**，
而不是一段"看起来像全文"的文本。

> 双栏/多栏阅读顺序还原 · 跨栏跨页断段接回 · 页眉页脚剔除 · 章节层级 · 表格行列 ·
> 公式编号 · 图区裁切成 PNG 并按"文→图→题注"排版 · 扫描件如实标注而非编造。

## 它解决什么

科研 PDF 的文字层按绘制坐标存放，没有"栏""段落""表格"的概念。直接 `get_text()` 会得到四类硬伤，本 Skill 逐条对治：

| 问题 | 表现 | 本 Skill 的做法 |
|---|---|---|
| 提得全 | 页眉页脚混进正文、漏段 | 顶/底带 + 跨页重复判定，剔除结果单列 `page_furniture` |
| 排得对 | 双栏串行、错行 | 栏缝（gutter）检测 + 通栏元素分带，带内按栏、栏内按 y |
| 拆得清 | 章节层级丢失、表格拍平、公式丢符号 | 字号层级 + 编号正则建章节树；`find_tables` 还原行列与跨行跨列 |
| 核得回 | 结论无出处、正文被版式切口打断 | `blocks` 每块带 `id/page/bbox`；`flow` 把切口接回成段 |

## 安装

Skill 目录约 580 KB，无网络、无外部服务、不调模型，同一输入永远得到同一输出。

```bash
git clone https://github.com/conglei0613/pdf-paper-parser.git
cp -r pdf-paper-parser ~/.dsh/skills/          # Windows: 复制到 %USERPROFILE%\.dsh\skills\
```

依赖：Python ≥ 3.9、`pymupdf` ≥ 2.1,<3。可选 `pymupdf4llm`（对照基线）、`rapidocr_onnxruntime`（扫描页 OCR 兜底），缺失时自动降级。

```bash
python scripts/parse_pdf.py --version-check    # 装完先自检
```

## 使用

```bash
# 结构化解析：JSON + 干净正文 + 证据版 Markdown + figures/ 图片
python scripts/parse_pdf.py paper.pdf --out out/

# 长文档先拿前 5 页确认版式判断正确
python scripts/parse_pdf.py paper.pdf --out out/ --max-pages 5

# 带问题取候选证据块（只给证据，不下结论）
python scripts/parse_pdf.py paper.pdf --out out/ --question "论文用的学习率是多少？"
```

退出码：`0` 成功 / `2` 部分完成 / `3` 无法判断 / `4` 输入错误。**非 0 不是失败，是状态**——按状态处置，不要重试。

| 产物 | 内容 |
|---|---|
| `<name>.parsed.json` | 权威结构化结果：`flow / blocks / sections / tables / formulas / figures / references / page_furniture / uncertainties` |
| `<name>.md` | **干净正文**，无任何定位标记，图以 `![](figures/fig1.png)` 插回原位 |
| `<name>.evidence.md` | 同一内容，段尾加 ``[p3·b12]``，文末附"已剔除页眉""不确定项"两节 |
| `figures/*.png` | 图区裁切图，300 dpi，文件名取题注编号 |

## 实测（可复核）

三个测试件的标准答案由构造过程直接得出，不靠人工标注：

```bash
python scripts/make_fixtures.py     # 重建三个答案已知的测试 PDF
python scripts/evaluate.py          # 出 metrics.md / metrics.json
```

| 测试件 | 指标 | 本 Skill | PyMuPDF 原生块顺序 |
|---|---|---|---|
| fx_two_column（双栏 + 刊头并排组） | 阅读顺序一致率 | 0.905 | 0.905 |
| | 正文保真度 | 0.909 | 0.877 |
| | 表格单元格 F1 | 0.778 | 0.0 |
| | 章节召回 | 1.0 | 0.0 |
| fx_tables（宽表 + 跨页续表） | 表格单元格 F1 | 0.623 | 0.0 |
| fx_scanned（无文字层） | 是否正确标注 `needs_ocr` | ✅ | — |
| 汇总 | 页眉页脚混入数 | 0 | 0.333 |

本机环境：Python 3.13.9 / PyMuPDF 2.1。数字随版本浮动，以 `evaluate.py` 现场输出为准。

## 目录

```
SKILL.md            技能入口（触发条件、回答规矩、状态处置、七个版面判据）
说明书.md            逐文件说明：每个部分是干什么的、能不能改、改完要做什么
scripts/
  parse_pdf.py      命令行入口
  parser_core.py    版面解析内核（1600 行，全部算法）
  make_fixtures.py  造答案已知的测试 PDF
  evaluate.py       算准确率，并与两个基线对照
references/         reading-order（顺序算法与失效版式）· output-contract（字段契约）· troubleshooting（异常处置）
assets/             output.schema.json（字段机器约束）
fixtures/           三个测试 PDF + ground_truth.json
```

## 已知边界

- 竖排/混排/旋转 90° 页面按水平文本处理，会错；四栏及以上不保证正确
- 无线框三线表可能漏检；符号丢失（ToUnicode 映射错）**只标注不修正**，绝不猜字母补全
- 通篇无显示公式的期刊（如 Nature 系）`formulas` 为 0 是正常结果，不是漏检
- 页码一律是 **PDF 物理页索引（从 0 开始）**，与印刷页码可能相差偏移

细节见 [`说明书.md`](说明书.md) 与 `references/`。

## License

未声明许可证。若计划让他人自由复用，建议补一个 MIT License。
