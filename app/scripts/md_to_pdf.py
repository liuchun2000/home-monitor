"""把 Markdown 报告转为可交付 PDF：Markdown -> 带样式的 HTML -> Chrome headless 打印。

用法：
    .venv/bin/python scripts/md_to_pdf.py docs/ANALYSIS_REPORT_2026-12-12.md
输出同名 .pdf，放在源文件同目录。
"""
from __future__ import annotations

import subprocess
import sys
import tempfile
from pathlib import Path

import markdown

CHROME = "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"

CSS = """
@page { size: A4; margin: 18mm 16mm; }
body { font-family: "PingFang SC", "STHeiti", "Heiti SC", sans-serif; color: #1a1a1a;
       font-size: 10.5pt; line-height: 1.65; }
h1 { font-size: 20pt; border-bottom: 2px solid #333; padding-bottom: 8px; margin-top: 0; }
h2 { font-size: 15pt; border-bottom: 1px solid #ddd; padding-bottom: 5px; margin-top: 22px; }
h3 { font-size: 12.5pt; margin-top: 16px; }
p { margin: 8px 0; }
table { border-collapse: collapse; width: 100%; margin: 12px 0; font-size: 9.5pt; }
th, td { border: 1px solid #bbb; padding: 6px 8px; text-align: left; vertical-align: top; }
th { background: #f0f0f0; font-weight: 600; }
tr:nth-child(even) td { background: #fafafa; }
code { font-family: "Menlo", "Consolas", monospace; background: #f4f4f4; padding: 1px 4px;
       border-radius: 3px; font-size: 9pt; }
pre { background: #f6f6f6; border: 1px solid #e0e0e0; border-radius: 5px; padding: 10px 12px;
      overflow-x: auto; font-size: 8.5pt; line-height: 1.45; }
pre code { background: none; padding: 0; }
blockquote { border-left: 3px solid #888; margin: 10px 0; padding: 4px 12px; color: #444;
             background: #fafafa; }
ul, ol { margin: 8px 0; padding-left: 24px; }
li { margin: 3px 0; }
strong { font-weight: 600; }
hr { border: none; border-top: 1px solid #ddd; margin: 18px 0; }
"""


def main() -> None:
    if len(sys.argv) < 2:
        print("用法: md_to_pdf.py <file.md>")
        sys.exit(1)
    src = Path(sys.argv[1]).resolve()
    text = src.read_text(encoding="utf-8")
    body = markdown.markdown(text, extensions=["tables", "fenced_code", "sane_lists"])
    html = f"<!DOCTYPE html><html><head><meta charset='utf-8'><style>{CSS}</style></head><body>{body}</body></html>"

    with tempfile.TemporaryDirectory() as td:
        html_path = Path(td) / "report.html"
        html_path.write_text(html, encoding="utf-8")
        pdf_path = src.with_suffix(".pdf")
        cmd = [
            CHROME,
            "--headless",
            "--disable-gpu",
            "--no-sandbox",
            "--no-pdf-header-footer",
            f"--print-to-pdf={pdf_path}",
            html_path.as_uri(),
        ]
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=120)
        if not pdf_path.exists():
            print("PDF 生成失败:", proc.stderr[-500:])
            sys.exit(1)
        print(f"OK: {pdf_path} ({pdf_path.stat().st_size} bytes)")


if __name__ == "__main__":
    main()
