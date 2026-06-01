#!/usr/bin/env python3
"""Generate invoice + receipt for Gregoria Fermin car detailing."""
from fpdf import FPDF
from datetime import datetime

class Invoice(FPDF):
    def header(self):
        self.set_font('Helvetica', 'B', 22)
        self.set_text_color(25, 25, 112)
        self.cell(0, 12, 'INVOICE  /  RECEIPT', 0, 1, 'R')
        self.set_draw_color(25, 25, 112)
        self.line(10, 22, 200, 22)
        self.ln(5)

    def footer(self):
        self.set_y(-20)
        self.set_font('Helvetica', 'I', 8)
        self.set_text_color(128)
        self.cell(0, 10, 'Page %s / {nb}' % self.page_no(), 0, 0, 'C')

pdf = Invoice()
pdf.alias_nb_pages()
pdf.add_page()

# --- FROM / TO ---
pdf.set_font('Helvetica', 'B', 12)
pdf.set_text_color(25, 25, 112)
pdf.cell(95, 7, 'FROM:', 0, 0)
pdf.cell(95, 7, 'TO:', 0, 1)
pdf.ln(1)

pdf.set_font('Helvetica', '', 10)
pdf.set_text_color(0)
# Left column
pdf.cell(95, 5, 'Seminole Mobile Auto Detailing', 0, 0)
pdf.cell(95, 5, 'Gregoria Fermin', 0, 1)
pdf.cell(95, 5, '', 0, 0)
pdf.cell(95, 5, 'Tallahassee, FL', 0, 1)
pdf.cell(95, 5, '(448) 200-8435', 0, 0)
pdf.cell(95, 5, '', 0, 1)
pdf.cell(95, 5, 'info@tallahasseecardetailing.com', 0, 0)
pdf.cell(95, 5, '', 0, 1)
pdf.ln(3)

# --- Invoice Header ---
pdf.set_draw_color(200)
pdf.line(10, pdf.get_y(), 200, pdf.get_y())
pdf.ln(3)

info = [
    ('Invoice #:', 'INV-2026-0601-001'),
    ('Date Issued:', 'May 31, 2026'),
    ('Date of Service:', 'May 31, 2026'),
    ('Payment Terms:', 'Due upon receipt'),
    ('Service Type:', 'Mobile Auto Detailing'),
]
for label, val in info:
    pdf.set_font('Helvetica', 'B', 10)
    pdf.set_text_color(25, 25, 112)
    pdf.cell(40, 6, label, 0, 0)
    pdf.set_font('Helvetica', '', 10)
    pdf.set_text_color(0)
    pdf.cell(0, 6, val, 0, 1)
pdf.ln(2)

# --- Vehicle Info ---
pdf.set_draw_color(200)
pdf.line(10, pdf.get_y(), 200, pdf.get_y())
pdf.ln(2)
pdf.set_font('Helvetica', 'B', 11)
pdf.set_text_color(25, 25, 112)
pdf.cell(0, 6, 'Vehicle Information', 0, 1)
pdf.ln(1)

veh = [
    ('Make / Model:', '2020 Honda CR-V'),
    ('Color:', 'White'),
    ('Service Location:', 'Mobile - Tallahassee, FL'),
]
for label, val in veh:
    pdf.set_font('Helvetica', 'B', 9)
    pdf.set_text_color(60)
    pdf.cell(35, 5, label, 0, 0)
    pdf.set_font('Helvetica', '', 9)
    pdf.set_text_color(0)
    pdf.cell(0, 5, val, 0, 1)
pdf.ln(3)

# --- Services Table ---
pdf.set_draw_color(200)
pdf.line(10, pdf.get_y(), 200, pdf.get_y())
pdf.ln(2)
pdf.set_font('Helvetica', 'B', 11)
pdf.set_text_color(25, 25, 112)
pdf.cell(0, 6, 'Services Rendered', 0, 1)
pdf.ln(2)

# Table header
h = 7
pdf.set_fill_color(25, 25, 112)
pdf.set_text_color(255)
pdf.set_font('Helvetica', 'B', 9)
col_w = [8, 80, 32, 22, 48]
pdf.cell(col_w[0], h, '#', 1, 0, 'C', True)
pdf.cell(col_w[1], h, 'Service Description', 1, 0, 'C', True)
pdf.cell(col_w[2], h, 'Category', 1, 0, 'C', True)
pdf.cell(col_w[3], h, 'Price', 1, 0, 'C', True)
pdf.cell(col_w[4], h, 'Amount', 1, 1, 'C', True)

services = [
    ('1', 'Exterior Wash & Hand Dry', 'Exterior', 25.00),
    ('2', 'Clay Bar Treatment (decontamination)', 'Exterior', 35.00),
    ('3', 'Machine Polish & Paint Sealant', 'Exterior', 55.00),
    ('4', 'Wheel & Tire Clean + Dressing', 'Exterior', 20.00),
    ('5', 'Interior Vacuum (seats, carpets, trunk)', 'Interior', 25.00),
    ('6', 'Dashboard & Console Wipe-Down', 'Interior', 10.00),
    ('7', 'Windows Cleaned (in & out)', 'Interior', 10.00),
    ('8', 'Door Jambs Cleaned', 'Interior', 10.00),
    ('9', 'Trim & Plastic Restore', 'Exterior', 10.00),
]

pdf.set_font('Helvetica', '', 9)
fill = False
for num, desc, cat, price in services:
    if fill:
        pdf.set_fill_color(242, 242, 255)
    else:
        pdf.set_fill_color(255)
    pdf.set_text_color(0)
    pdf.cell(col_w[0], 6, num, 1, 0, 'C', fill)
    pdf.cell(col_w[1], 6, desc, 1, 0, 'L', fill)
    pdf.cell(col_w[2], 6, cat, 1, 0, 'C', fill)
    pdf.cell(col_w[3], 6, '$%.2f' % price, 1, 0, 'R', fill)
    pdf.cell(col_w[4], 6, '$%.2f' % price, 1, 1, 'R', fill)
    fill = not fill

# Totals
pdf.set_font('Helvetica', '', 9)
pdf.cell(col_w[0], 6, '', 0, 0)
pdf.cell(col_w[1], 6, '', 0, 0)
pdf.cell(col_w[2], 6, '', 0, 0)
pdf.set_font('Helvetica', 'B', 9)
pdf.cell(col_w[3], 6, 'SUBTOTAL:', 1, 0, 'R')
pdf.cell(col_w[4], 6, '$200.00', 1, 1, 'R')

pdf.cell(col_w[0], 6, '', 0, 0)
pdf.cell(col_w[1], 6, '', 0, 0)
pdf.cell(col_w[2], 6, '', 0, 0)
pdf.cell(col_w[3], 6, 'Tax (0%):', 1, 0, 'R')
pdf.cell(col_w[4], 6, '$0.00', 1, 1, 'R')

pdf.cell(col_w[0], 6, '', 0, 0)
pdf.cell(col_w[1], 6, '', 0, 0)
pdf.cell(col_w[2], 6, '', 0, 0)
pdf.set_fill_color(25, 25, 112)
pdf.set_text_color(255)
pdf.set_font('Helvetica', 'B', 11)
pdf.cell(col_w[3], 8, 'TOTAL:', 1, 0, 'R', True)
pdf.cell(col_w[4], 8, '$200.00', 1, 1, 'R', True)
pdf.set_text_color(0)

pdf.ln(5)

# --- Payment Info ---
pdf.set_draw_color(200)
pdf.line(10, pdf.get_y(), 200, pdf.get_y())
pdf.ln(3)
pdf.set_font('Helvetica', 'B', 11)
pdf.set_text_color(25, 25, 112)
pdf.cell(0, 6, 'Payment Information', 0, 1)
pdf.ln(1)
pdf.set_font('Helvetica', '', 9)
pdf.set_text_color(0)
pdf.cell(0, 5, 'Methods: Cash, Credit/Debit, Zelle, Venmo', 0, 1)
pdf.cell(0, 5, 'Payable to: Seminole Mobile Auto Detailing', 0, 1)
pdf.cell(0, 5, 'Due: Upon completion of service', 0, 1)

pdf.ln(5)

# ===== RECEIPT SECTION =====
pdf.set_draw_color(0, 128, 0)
pdf.line(10, pdf.get_y(), 200, pdf.get_y())
pdf.ln(4)

pdf.set_font('Helvetica', 'B', 16)
pdf.set_text_color(0, 128, 0)
pdf.cell(0, 8, 'RECEIPT OF PAYMENT', 0, 1, 'C')
pdf.ln(2)

pdf.set_draw_color(0, 128, 0)
pdf.line(60, pdf.get_y(), 150, pdf.get_y())
pdf.ln(4)

pdf.set_font('Helvetica', '', 10)
pdf.set_text_color(0)
pdf.cell(0, 5, 'This certifies that the following services have been', 0, 1, 'C')
pdf.cell(0, 5, 'paid in full by:', 0, 1, 'C')
pdf.ln(2)
pdf.set_font('Helvetica', 'B', 14)
pdf.set_text_color(25, 25, 112)
pdf.cell(0, 7, 'Gregoria Fermin', 0, 1, 'C')
pdf.ln(3)

pdf.set_font('Helvetica', '', 10)
pdf.set_text_color(0)
pdf.cell(95, 5, 'Service: Car Detailing', 0, 0)
pdf.cell(95, 5, 'Vehicle: 2020 Honda CR-V', 0, 1)
pdf.cell(95, 5, 'Amount Paid: $200.00', 0, 0)
pdf.cell(95, 5, 'Date: May 31, 2026', 0, 1)
pdf.cell(95, 5, 'Method: _______________', 0, 0)
pdf.cell(95, 5, 'Balance: $0.00', 0, 1)
pdf.ln(1)
pdf.cell(95, 5, 'Invoice Ref: INV-2026-0601-001', 0, 0)
pdf.cell(95, 5, '', 0, 1)

pdf.ln(5)

# Signature lines
pdf.set_draw_color(150)
pdf.cell(95, 5, '_________________________', 0, 0)
pdf.cell(95, 5, '_________________________', 0, 1)
pdf.set_font('Helvetica', 'I', 8)
pdf.set_text_color(120)
pdf.cell(95, 5, 'Seminole Mobile Auto Detailing', 0, 0)
pdf.cell(95, 5, 'Customer Signature', 0, 1)
pdf.cell(95, 5, 'Authorized Signature', 0, 0)
pdf.cell(95, 5, '', 0, 1)

pdf.ln(5)
pdf.set_font('Helvetica', '', 7)
pdf.set_text_color(150)
pdf.cell(0, 4, 'Seminole Mobile Auto Detailing | (448) 200-8435 | info@tallahasseecardetailing.com', 0, 1, 'C')
pdf.cell(0, 4, 'Invoice #INV-2026-0601-001 | Thank you for your business!', 0, 1, 'C')

output_path = 'C:/Users/digim/kalshi-autopilot/gregoria_fermin_detailing_invoice.pdf'
pdf.output(output_path)
print('OK saved to', output_path)

import os
print('Size:', os.path.getsize(output_path), 'bytes')
