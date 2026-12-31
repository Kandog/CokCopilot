"""Word, Excel, PowerPoint and RTF files read as Markdown / text."""

import zipfile

import pytest

from cokcopilot import office
from cokcopilot.docx_writer import write_docx
from cokcopilot.parsers import extract_document_text, is_document

REL = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
W = f'xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main" xmlns:r="{REL}"'
S = f'xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" xmlns:r="{REL}"'
P = f'xmlns:p="urn:p" xmlns:a="urn:a" xmlns:r="{REL}"'


def _zip(path, parts):
    with zipfile.ZipFile(path, "w") as z:
        for name, xml in parts.items():
            z.writestr(name, xml)
    return path


def _rels(**targets):
    """``id=(type, target)``; http targets are external."""
    items = "".join(f'<Relationship Id="{i}" Type="{REL}/{kind}" Target="{t}"'
                    f'{" TargetMode=" + chr(34) + "External" + chr(34) if t.startswith("http") else ""}/>'
                    for i, (kind, t) in targets.items())
    return f"<Relationships>{items}</Relationships>"


def _p(text, props=""):
    return f"<w:p><w:pPr>{props}</w:pPr><w:r><w:t>{text}</w:t></w:r></w:p>"


def _num(num_id, level=0):
    return f'<w:numPr><w:ilvl w:val="{level}"/><w:numId w:val="{num_id}"/></w:numPr>'


def test_docx_structure(tmp_path):
    body = "".join([
        _p("Guide", '<w:pStyle w:val="Mine"/>'),
        '<w:p><w:r><w:t xml:space="preserve">Go to </w:t></w:r><w:hyperlink r:id="r1"><w:r><w:t>the site</w:t></w:r></w:hyperlink>'
        '<w:r><w:rPr><w:b/></w:rPr><w:t xml:space="preserve"> now </w:t></w:r><w:del><w:r><w:delText>gone</w:delText></w:r></w:del>'
        '<w:ins><w:r><w:t>please</w:t></w:r></w:ins></w:p>',
        _p("One", _num(1)), _p("Sub", _num(2, 1)), _p("Two", _num(1)), _p("Between"), _p("Three", _num(1)),
        _p("Restarted", _num(3)),
        "<w:tbl><w:tr><w:tc>" + _p("Fee | type") + "</w:tc><w:tc>" + _p("Cost") + "</w:tc><w:tc>" + _p("Note")
        + '</w:tc></w:tr><w:tr><w:tc><w:tcPr><w:gridSpan w:val="2"/></w:tcPr>' + _p("a") + _p("b") + "</w:tc><w:tc>"
        + _p("c") + "</w:tc></w:tr></w:tbl>",
    ])
    level = '<w:lvl w:ilvl="{}"><w:start w:val="1"/><w:numFmt w:val="{}"/></w:lvl>'
    p = _zip(tmp_path / "a.docx", {
        "_rels/.rels": _rels(r1=("officeDocument", "word/document2.xml")),
        "word/document2.xml": f"<w:document {W}><w:body>{body}</w:body></w:document>",
        "word/_rels/document2.xml.rels": _rels(r1=("hyperlink", "https://x.test/a"), r2=("styles", "styles.xml"),
                                               r3=("numbering", "numbering.xml")),
        "word/styles.xml": f'<w:styles {W}><w:style w:type="paragraph" w:styleId="Mine"><w:basedOn w:val="H2"/></w:style>'
                           '<w:style w:type="paragraph" w:styleId="H2"><w:name w:val="heading 2"/></w:style></w:styles>',
        "word/numbering.xml": f'<w:numbering {W}><w:abstractNum w:abstractNumId="0">{level.format(0, "decimal")}</w:abstractNum>'
                              f'<w:abstractNum w:abstractNumId="1">{level.format(1, "bullet")}</w:abstractNum>'
                              '<w:num w:numId="1"><w:abstractNumId w:val="0"/></w:num>'
                              '<w:num w:numId="2"><w:abstractNumId w:val="1"/></w:num>'
                              '<w:num w:numId="3"><w:abstractNumId w:val="0"/><w:lvlOverride w:ilvl="0">'
                              '<w:startOverride w:val="1"/></w:lvlOverride></w:num></w:numbering>',
    })
    assert extract_document_text(p) == (
        "## Guide\n\nGo to [the site](https://x.test/a) **now** please\n\n"
        "1. One\n    - Sub\n2. Two\n\nBetween\n\n3. Three\n1. Restarted\n\n"
        "| Fee \\| type | Cost | Note |\n| --- | --- | --- |\n| a<br>b |  | c |")


def test_our_own_docx_reads_back(tmp_path):
    p = tmp_path / "a.docx"
    write_docx(p, "# Title\n\n## Part\n\nSome **bold** text\n\n| x | y |\n|--|--|\n| 1 | 2 |")
    assert extract_document_text(p) == "# Title\n\n## Part\n\nSome **bold** text\n\n| **x** | **y** |\n| --- | --- |\n| 1 | 2 |"


def test_xlsx_values_and_formats(tmp_path):
    sheet = ('<row><c r="B2" t="s"><v>0</v></c><c r="D2" t="inlineStr"><is><t>When</t></is></c></row>'
             '<row><c r="B3" s="1"><v>0.125</v></c><c r="D3" s="2"><v>46000</v></c></row>'
             '<row><c r="B4"><v>0.30000000000000004</v></c><c r="D4" s="3"><v>42</v></c><c r="E4" t="b"><v>1</v></c></row>')
    p = _zip(tmp_path / "a.xlsx", {
        "xl/workbook.xml": f'<workbook {S}><sheets><sheet name="Fees" r:id="r1"/><sheet name="Old" state="hidden" r:id="r2"/>'
                           "</sheets></workbook>",
        "xl/_rels/workbook.xml.rels": _rels(r1=("worksheet", "worksheets/sheet1.xml"), r2=("worksheet", "/xl/worksheets/s2.xml"),
                                            r3=("sharedStrings", "sharedStrings.xml"), r4=("styles", "styles.xml")),
        "xl/worksheets/sheet1.xml": f"<worksheet {S}><sheetData>{sheet}</sheetData></worksheet>",
        "xl/worksheets/s2.xml": f"<worksheet {S}><sheetData/></worksheet>",
        "xl/sharedStrings.xml": f"<sst {S}><si><r><t>Ra</t></r><r><t>te</t></r><rPh><t>no</t></rPh></si></sst>",
        "xl/styles.xml": f'<styleSheet {S}><numFmts><numFmt numFmtId="170" formatCode="00000"/></numFmts><cellXfs><xf numFmtId="0"/>'
                         '<xf numFmtId="10"/><xf numFmtId="14"/><xf numFmtId="170"/></cellXfs></styleSheet>',
    })
    assert extract_document_text(p) == (
        "## Sheet: Fees\n\n| Rate | When |  |\n| --- | --- | --- |\n| 12.5% | 2025-12-09 |  |\n| 0.3 | 00042 | TRUE |\n\n"
        "## Sheet: Old (hidden)\n\n(empty sheet)")


@pytest.mark.parametrize("code, kind", [
    ("General", ""), ("#,##0.00", ""), ("[Red]0.0", ""), ('"day" 0', ""), ("mmm yyyy", "date"), ("mmmm", "date"),
    ("mm:ss", "time"), ("yyyy-mm-dd hh:mm", "datetime"), ("[h]:mm", "elapsed"), ("0%", "percent"),
])
def test_number_format_kinds(code, kind):
    assert office._format_kind(code) == kind


def test_pptx_slides_in_order_with_notes(tmp_path):
    def shape(kind, *paras):
        ph = f'<p:nvPr><p:ph type="{kind}"/></p:nvPr>' if kind else ""
        return (f"<p:sp><p:nvSpPr>{ph}</p:nvSpPr><p:txBody>"
                + "".join(f'<a:p><a:pPr lvl="{lvl}"/><a:r><a:t>{t}</a:t></a:r></a:p>' for lvl, t in paras) + "</p:txBody></p:sp>")

    def slide(*shapes):
        return f'<p:sld {P}><p:cSld><p:spTree>{"".join(shapes)}</p:spTree></p:cSld></p:sld>'

    p = _zip(tmp_path / "a.pptx", {
        "ppt/presentation.xml": f'<p:presentation {P}><p:sldIdLst><p:sldId id="256" r:id="r2"/><p:sldId id="257" r:id="r1"/>'
                                "</p:sldIdLst></p:presentation>",
        "ppt/_rels/presentation.xml.rels": _rels(r1=("slide", "slides/slide1.xml"), r2=("slide", "slides/slide2.xml")),
        "ppt/slides/slide1.xml": slide(shape("", (0, "Loose")), shape("sldNum", (0, "2"))),
        "ppt/slides/slide2.xml": slide(shape("title", (0, "Plan")), shape("body", (0, "One"), (1, "Two"))),
        "ppt/slides/_rels/slide2.xml.rels": _rels(r1=("notesSlide", "../notesSlides/n.xml")),
        "ppt/notesSlides/n.xml": slide(shape("body", (0, "Say hello"))),
    })
    assert extract_document_text(p) == (
        "## Slide 1: Plan\n\n- One\n    - Two\n\n**Speaker notes:** Say hello\n\n## Slide 2\n\nLoose")


def test_rtf_and_unreadable_files(tmp_path):
    p = tmp_path / "a.rtf"
    p.write_bytes(rb"{\rtf1\ansi\ansicpg1252{\fonttbl{\f0 Arial;}}{\*\generator X;}Caf\'e9 \u8364?5\par Next}")
    assert extract_document_text(p) == "Café €5\n\nNext"
    for name, data, message in [
        ("a.xls", b"x", "save it as .xlsx"), ("locked.docx", b"\xd0\xcf\x11\xe0" + b"\0" * 600, "password-protected"),
        ("bad.pptx", b"nope", "damaged"), ("a.bin", b"MZ\0\0", "isn't a text file"),
    ]:
        (tmp_path / name).write_bytes(data)
        with pytest.raises(ValueError, match=message):
            extract_document_text(tmp_path / name)
    assert is_document("a.XLSX") and is_document("a.pptx") and not is_document("a.xls")
