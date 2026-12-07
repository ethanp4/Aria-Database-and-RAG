"""Build the Word version of the Phase 4 technical report from its Markdown source.

	technical_report.md  ->  Aria_Phase4_Technical_Report.docx

The Markdown is the source of truth (it renders on GitHub with the same images). This script
sizes the images for the page, converts with pandoc, and styles the result (Letter, 1 in margins,
11 pt body). Needs pandoc on PATH and python-docx:

	pip install python-docx
	python build_report.py
"""

import re
import subprocess
import sys
import tempfile
from pathlib import Path

from docx import Document
from docx.enum.table import WD_TABLE_ALIGNMENT
from docx.oxml import OxmlElement
from docx.oxml.ns import qn
from docx.shared import Inches, Pt, RGBColor

HERE = Path(__file__).resolve().parent
SOURCE = HERE / "technical_report.md"
OUTPUT = HERE / "Aria_Phase4_Technical_Report.docx"
FONT = "Calibri"
ACCENT = RGBColor(0x1F, 0x4E, 0x79)

# width per image, by file name; anything else gets FULL
FULL = "6.5in"
WIDTHS = {
	"warehouse_schema.png": "4.0in",
	"architecture.png": "3.2in",
	"1_monthly_revenue.png": "3.0in",
	"2_category_refunds.png": "3.0in",
	"3_delivery_time.png": "3.0in",
	"4_carrier_refunds.png": "3.0in",
	"2_backup.png": "6.5in",
	"3_run_after_backup.png": "3in",
	"4_failure.png": "4.5in",
	"5_restore.png": "6.5in",
	"6_compare.png": "6.5in",
	"1_before.png": "6in",
}


def prepare_markdown(text):
	"""Add pandoc width attributes, and start the appendices on a new page."""
	def size(m):
		name = Path(m.group(2)).name
		return f"![{m.group(1)}]({m.group(2)}){{width={WIDTHS.get(name, FULL)}}}"
	text = re.sub(r"!\[([^\]]*)\]\(([^)]+)\)", size, text)
	text = text.replace(
		"## Appendix A", '```{=openxml}\n<w:p><w:r><w:br w:type="page"/></w:r></w:p>\n```\n\n## Appendix A', 1
	)
	return text


def set_cell_border(cell, color="BFBFBF"):
	tc_pr = cell._tc.get_or_add_tcPr()
	borders = OxmlElement("w:tcBorders")
	for edge in ("top", "left", "bottom", "right"):
		el = OxmlElement(f"w:{edge}")
		el.set(qn("w:val"), "single")
		el.set(qn("w:sz"), "4")
		el.set(qn("w:color"), color)
		borders.append(el)
	tc_pr.append(borders)


def shade(cell, fill):
	shd = OxmlElement("w:shd")
	shd.set(qn("w:val"), "clear")
	shd.set(qn("w:color"), "auto")
	shd.set(qn("w:fill"), fill)
	cell._tc.get_or_add_tcPr().append(shd)


def style_document(path):
	doc = Document(path)
	for section in doc.sections:
		section.page_width, section.page_height = Inches(8.5), Inches(11)
		section.left_margin = section.right_margin = Inches(1)
		section.top_margin = section.bottom_margin = Inches(0.9)

	styles = {s.name: s for s in doc.styles}
	for name in ("Normal", "Body Text", "First Paragraph", "Compact"):
		if name in styles:
			st = styles[name]
			st.font.name, st.font.size = FONT, Pt(11)
			st.paragraph_format.space_after = Pt(6)
			st.paragraph_format.space_before = Pt(0)
	for name, size in (("Heading 1", 18), ("Heading 2", 14), ("Heading 3", 12)):
		if name in styles:
			st = styles[name]
			st.font.name, st.font.size, st.font.bold = FONT, Pt(size), True
			st.font.color.rgb = ACCENT
			st.paragraph_format.space_before = Pt(12 if name != "Heading 1" else 0)
			st.paragraph_format.space_after = Pt(4)
			st.paragraph_format.keep_with_next = True
			rpr = st.element.get_or_add_rPr()
			fonts = rpr.find(qn("w:rFonts"))
			if fonts is None:
				fonts = OxmlElement("w:rFonts")
				rpr.append(fonts)
			for attr in ("w:ascii", "w:hAnsi", "w:cs", "w:eastAsia"):
				fonts.set(qn(attr), FONT)
			for attr in ("w:asciiTheme", "w:hAnsiTheme", "w:cstheme", "w:eastAsiaTheme"):
				if fonts.get(qn(attr)) is not None:
					del fonts.attrib[qn(attr)]
	if "Source Code" in styles:
		styles["Source Code"].font.size = Pt(7.5)

	# keep short bold labels ("Grain", "Recommendations" ...) with what follows
	for p in doc.paragraphs:
		runs = [r for r in p.runs if r.text.strip()]
		if runs and len(p.text) < 60 and all(r.bold for r in runs):
			p.paragraph_format.keep_with_next = True

	for table in doc.tables:
		table.alignment = WD_TABLE_ALIGNMENT.CENTER
		has_image = bool(table._tbl.xpath(".//w:drawing"))
		for r, row in enumerate(table.rows):
			tr_pr = row._tr.get_or_add_trPr()
			cant_split = OxmlElement("w:cantSplit")
			tr_pr.append(cant_split)
			for cell in row.cells:
				if not has_image:
					set_cell_border(cell)
					if r == 0:
						shade(cell, "E8EEF5")
				for p in cell.paragraphs:
					p.paragraph_format.space_after = Pt(2)
					for run in p.runs:
						run.font.size = Pt(9.5)
	doc.save(path)


def main():
	md = prepare_markdown(SOURCE.read_text(encoding="utf-8"))
	with tempfile.NamedTemporaryFile("w", suffix=".md", delete=False, encoding="utf-8", dir=HERE) as tmp:
		tmp.write(md)
	try:
		subprocess.run(
			["pandoc", tmp.name, "-f", "markdown-implicit_figures+raw_attribute", "-o", str(OUTPUT),
				"--resource-path", str(HERE)],
			check=True,
		)
	except FileNotFoundError:
		sys.exit("pandoc is not installed or not on PATH: https://pandoc.org/installing.html")
	finally:
		Path(tmp.name).unlink()
	style_document(OUTPUT)
	print(f"Wrote {OUTPUT}")


if __name__ == "__main__":
	main()
