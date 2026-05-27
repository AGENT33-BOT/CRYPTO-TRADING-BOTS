#!/usr/bin/env python3
"""Generate a clean PDF of the Kalshi Crypto Trader guide using fpdf2."""
import os
import re

from fpdf import FPDF

# ──────────────────────────────────────────────
# Read the markdown file
# ──────────────────────────────────────────────
md_path = r"C:\Users\digim\kalshi-autopilot\kalshi_crypto_trader_guide.md"
lines = open(md_path, encoding="utf-8").read().splitlines()

# ──────────────────────────────────────────────
# Custom PDF class
# ──────────────────────────────────────────────
class KalshiPDF(FPDF):
    def __init__(self):
        super().__init__("P", "mm", "A4")
        self.set_auto_page_break(auto=True, margin=20)
        # Add a Unicode font
        font_file = r"C:\Windows\Fonts\DejaVuSans.ttf"
        bold_file = r"C:\Windows\Fonts\DejaVuSans-Bold.ttf"
        italic_file = r"C:\Windows\Fonts\DejaVuSans-Oblique.ttf"
        if os.path.exists(font_file):
            self.add_font("UniSans", "", font_file)
            if os.path.exists(bold_file):
                self.add_font("UniSans", "B", bold_file)
        else:
            # Fallback to Arial
            font_file = r"C:\Windows\Fonts\arial.ttf"
            if os.path.exists(font_file):
                self.add_font("UniSans", "", font_file)
                bold_file = r"C:\Windows\Fonts\arialbd.ttf"
                if os.path.exists(bold_file):
                    self.add_font("UniSans", "B", bold_file)
            else:
                self.add_font("UniSans", "", r"C:\Windows\Fonts\segoeui.ttf")
                bold_file = r"C:\Windows\Fonts\segoeuib.ttf"
                if os.path.exists(bold_file):
                    self.add_font("UniSans", "B", bold_file)

    def header(self):
        if self.page_no() > 1:
            self.set_font("UniSans", "", 8)
            self.set_text_color(80, 80, 80)
            self.cell(0, 8, "Kalshi Crypto Prediction Trader \u2014 Technical Guide", align="L")
            self.cell(0, 8, f"Page {self.page_no()}", align="R", new_x="LMARGIN", new_y="NEXT")
            self.set_draw_color(200, 200, 200)
            self.line(10, 14, 200, 14)
            self.ln(4)

    def footer(self):
        pass

    def chapter_title(self, title, level=1):
        self.ln(4)
        if level == 1:
            self.set_font("UniSans", "B", 18)
            self.set_text_color(20, 60, 120)
            self.multi_cell(0, 10, title)
            self.set_draw_color(20, 60, 120)
            self.line(10, self.get_y(), 200, self.get_y())
            self.ln(4)
        elif level == 2:
            self.set_font("UniSans", "B", 13)
            self.set_text_color(40, 80, 140)
            self.multi_cell(0, 8, title)
            self.ln(2)
        elif level == 3:
            self.set_font("UniSans", "B", 10.5)
            self.set_text_color(60, 60, 60)
            self.multi_cell(0, 7, title)
            self.ln(1)
        else:
            self.set_font("UniSans", "B", 10)
            self.set_text_color(60, 60, 60)
            self.multi_cell(0, 6, title)
            self.ln(1)

    def body_text(self, text):
        self.set_font("UniSans", "", 9.5)
        self.set_text_color(30, 30, 30)
        self.multi_cell(0, 5, text)
        self.ln(0.5)

    def code_block(self, text):
        self.set_fill_color(240, 240, 245)
        self.set_font("UniSans", "", 7.5)
        self.set_text_color(40, 40, 60)
        safe = text.replace("\u2014", "--").replace("\u2013", "-").replace("\u2026", "...").replace("\u2018", "'").replace("\u2019", "'").replace("\u201c", '"').replace("\u201d", '"').replace("\u2022", "*")
        self.multi_cell(0, 4, safe, fill=True)
        self.ln(2)

    def bullet(self, text, indent=8):
        self.set_font("UniSans", "", 9.5)
        self.set_text_color(30, 30, 30)
        x0 = self.get_x()
        self.set_x(x0 + indent)
        self.multi_cell(0, 5, "\u2022 " + text)
        self.ln(0.3)

    def table_of(self, rows, header=False):
        """Draw a table with auto-spacing. rows = [[col1, col2, ...], ...]"""
        if not rows:
            return
        num_cols = len(rows[0])
        # Calculate column widths with weights
        col_widths = []
        for ci in range(num_cols):
            max_w = max(len(str(r[ci])) for r in rows) + 2
            col_widths.append(min(max_w * 3, 60))
        # Scale to fit page
        total = sum(col_widths)
        if total > 190:
            col_widths = [int(w * 190 / total) for w in col_widths]
        # Adjust last column
        col_widths[-1] = 190 - sum(col_widths[:-1])

        self.set_font("UniSans", "B", 8.5)
        self.set_fill_color(20, 60, 120)
        self.set_text_color(255, 255, 255)
        for ci, col in enumerate(rows[0]):
            self.cell(col_widths[ci], 6.5, str(col), border=1, fill=True, align="C")
        self.ln()

        self.set_text_color(30, 30, 30)
        start = 1 if header else 0
        for ri, row in enumerate(rows[start:], start=start):
            if ri % 2 == 0:
                self.set_fill_color(245, 245, 250)
            else:
                self.set_fill_color(255, 255, 255)
            self.set_font("UniSans", "", 8)
            self.set_fill_color(245, 245, 250) if ri % 2 == 0 else None
            for ci, col in enumerate(row):
                self.cell(col_widths[ci], 5.5, str(col), border=1, fill=(ri % 2 == 0 and header == False), align="C")
            self.ln()
        self.ln(3)

    def hrule(self):
        self.set_draw_color(180, 180, 180)
        self.line(10, self.get_y(), 200, self.get_y())
        self.ln(3)


# ──────────────────────────────────────────────
# Parse markdown and build PDF
# ──────────────────────────────────────────────
pdf = KalshiPDF()
pdf.add_page()

# ---- Title Page ----
pdf.set_font("UniSans", "B", 26)
pdf.set_text_color(20, 60, 120)
pdf.ln(30)
pdf.cell(0, 15, "Kalshi Crypto Prediction Trader", align="C", new_x="LMARGIN", new_y="NEXT")
pdf.set_font("UniSans", "", 13)
pdf.set_text_color(80, 80, 80)
pdf.cell(0, 10, "Complete Technical Guide", align="C", new_x="LMARGIN", new_y="NEXT")
pdf.ln(5)
pdf.set_font("UniSans", "", 10)
pdf.set_text_color(100, 100, 100)
pdf.cell(0, 8, "BTC / ETH / SOL / XRP - Daily & Hourly Prediction Markets", align="C", new_x="LMARGIN", new_y="NEXT")
pdf.ln(5)
pdf.set_draw_color(20, 60, 120)
pdf.line(60, pdf.get_y(), 150, pdf.get_y())
pdf.ln(10)
pdf.set_font("UniSans", "", 10)
pdf.set_text_color(80, 80, 80)
pdf.cell(0, 7, "Python-powered autonomous trading bot", align="C", new_x="LMARGIN", new_y="NEXT")
pdf.cell(0, 7, "Multi-source spot consensus + z-score probability model + guarded executor", align="C", new_x="LMARGIN", new_y="NEXT")
pdf.ln(20)
pdf.set_font("UniSans", "", 8)
pdf.set_text_color(140, 140, 140)
pdf.cell(0, 6, "Confidential - Internal Trading Bot", align="C", new_x="LMARGIN", new_y="NEXT")

# New page for TOC
pdf.add_page()
pdf.chapter_title("Table of Contents", 1)
toc_items = [
    "1. Overview",
    "2. The Trading Pipeline",
    "3. Core Components",
    "4. Risk Management",
    "5. Guarded Executor",
    "6. Hourly Trading (Special Case)",
    "7. Output Format",
    "8. Architecture Diagram",
    "9. Security & Safety Layers",
    "10. Config Quick Reference",
]
for item in toc_items:
    pdf.bullet(item)

pdf.ln(5)

# ---- Parse and render content ----
in_code = False
code_lines = []

# Collect all tables from markdown
all_tables = []
current_table = []

for i, line in enumerate(lines):
    stripped = line.strip()
    
    # Code blocks
    if stripped.startswith("```") or stripped.startswith("~~~"):
        if in_code:
            pdf.code_block("\n".join(code_lines))
            code_lines = []
            in_code = False
        else:
            in_code = True
            code_lines = []
        continue
    
    if in_code:
        code_lines.append(line)
        continue
    
    # Skip TOC placeholder, title page content
    if stripped.startswith("~~~mermaid"):
        continue
    if any(k in stripped for k in ["flowchart", "-->", "|>"]) and stripped.startswith("flowchart"):
        # Skip mermaid diagrams (can't render in simple PDF)
        continue
    
    if not stripped:
        continue
    
    # Separator
    if stripped == "---" or stripped.startswith("---"):
        pdf.hrule()
        continue
    
    # Headers
    if stripped.startswith("## "):
        # Attempt to render any pending table
        pdf.chapter_title(stripped[3:].strip(), 2)
        continue
    
    if stripped.startswith("# ") and len(stripped) > 2:
        pdf.chapter_title(stripped[2:].strip(), 1)
        continue
    
    # Horizontal rule / separator
    if re.match(r"^[-=]{3,}$", stripped):
        continue

    # Tables
    if "|" in stripped and stripped.startswith("|"):
        parts = [p.strip() for p in stripped.split("|")[1:-1]]
        if all(re.match(r"^[-:]+$", p) for p in parts if p):
            continue  # skip separator
        if parts:
            current_table.append(parts)
        continue
    elif current_table:
        # End of table, render it
        if len(current_table) > 1:
            pdf.table_of(current_table, header=True)
        current_table = []
    
    # Bold items (titles in bold on their own line)
    if stripped.startswith("**") and stripped.endswith("**"):
        t = stripped.strip("*").strip()
        if t and not t.endswith("**"):  # not some weird mid-line bold
            pdf.chapter_title(t, 4)
            continue
    
    # Bullet lists
    if stripped.startswith("- ") or stripped.startswith("* "):
        text = stripped[2:].strip()
        pdf.bullet(text)
        continue
    
    # Numbered items
    if re.match(r"^\d+\. ", stripped):
        # Check if it's a step in a sequence
        num = stripped.split(".")[0]
        if num.isdigit():
            pdf.set_font("UniSans", "B", 9.5)
            pdf.set_text_color(30, 30, 30)
            pdf.multi_cell(0, 5, stripped.replace("`", ""))
            pdf.ln(0.3)
            continue
    
    # Inline code with backticks
    if "`" in stripped:
        pdf.set_font("UniSans", "", 8.5)
        pdf.set_text_color(40, 40, 80)
        pdf.multi_cell(0, 4.5, stripped.replace("\u2014", "--").replace("\u2013", "-").replace("\u2026", "..."))
        pdf.ln(0.3)
        continue
    
    # Regular text
    pdf.body_text(stripped)

# Flush any remaining table
if current_table and len(current_table) > 1:
    pdf.table_of(current_table, header=True)

# ---- Save ----
out_path = r"C:\Users\digim\kalshi-autopilot\Kalshi_Crypto_Trader_Guide.pdf"
pdf.output(out_path)
print(f"PDF written to: {out_path}")
size = os.path.getsize(out_path)
print(f"Size: {size:,} bytes ({size/1024:.1f} KB)")
print(f"Pages: {pdf.page_no()}")
