"""Write a simple Word document (.docx) from Markdown, with no extra dependencies.

Covers what a report needs: headings, paragraphs, bullet and numbered lists, **bold**,
*italic*, `code`, fenced code blocks and pipe tables. Anything else is kept as plain text.
"""

from __future__ import annotations

import re
import zipfile
from pathlib import Path
from xml.sax.saxutils import escape

_CONTENT_TYPES = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">
<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>
<Default Extension="xml" ContentType="application/xml"/>
<Override PartName="/word/document.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/>
<Override PartName="/word/styles.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.styles+xml"/>
</Types>"""

_RELS = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">
<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="word/document.xml"/>
</Relationships>"""

_DOC_RELS = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">
<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/styles" Target="styles.xml"/>
</Relationships>"""


def _heading_style(level: int, size: int) -> str:
    return (f'<w:style w:type="paragraph" w:styleId="Heading{level}"><w:name w:val="heading {level}"/>'
            f'<w:basedOn w:val="Normal"/><w:next w:val="Normal"/><w:qFormat/>'
            f'<w:pPr><w:keepNext/><w:spacing w:before="240" w:after="80"/><w:outlineLvl w:val="{level - 1}"/></w:pPr>'
            f'<w:rPr><w:b/><w:color w:val="1F3864"/><w:sz w:val="{size}"/></w:rPr></w:style>')


_STYLES = (
    '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
    '<w:styles xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
    '<w:docDefaults><w:rPrDefault><w:rPr><w:rFonts w:ascii="Calibri" w:hAnsi="Calibri" w:eastAsia="Microsoft YaHei" w:cs="Calibri"/>'
    '<w:sz w:val="22"/></w:rPr></w:rPrDefault>'
    '<w:pPrDefault><w:pPr><w:spacing w:after="120" w:line="276" w:lineRule="auto"/></w:pPr></w:pPrDefault></w:docDefaults>'
    '<w:style w:type="paragraph" w:default="1" w:styleId="Normal"><w:name w:val="Normal"/><w:qFormat/></w:style>'
    '<w:style w:type="paragraph" w:styleId="Title"><w:name w:val="Title"/><w:basedOn w:val="Normal"/><w:qFormat/>'
    '<w:pPr><w:spacing w:after="200"/></w:pPr><w:rPr><w:sz w:val="48"/><w:color w:val="1F3864"/></w:rPr></w:style>'
    + _heading_style(1, 32) + _heading_style(2, 28) + _heading_style(3, 24)
    + '<w:style w:type="paragraph" w:styleId="Code"><w:name w:val="Code"/><w:basedOn w:val="Normal"/>'
    '<w:pPr><w:spacing w:after="0" w:line="240" w:lineRule="auto"/><w:shd w:val="clear" w:color="auto" w:fill="F2F2F2"/></w:pPr>'
    '<w:rPr><w:rFonts w:ascii="Consolas" w:hAnsi="Consolas"/><w:sz w:val="19"/></w:rPr></w:style>'
    '<w:style w:type="table" w:styleId="TableGrid"><w:name w:val="Table Grid"/><w:tblPr><w:tblBorders>'
    + "".join(f'<w:{s} w:val="single" w:sz="4" w:space="0" w:color="A6A6A6"/>'
              for s in ("top", "left", "bottom", "right", "insideH", "insideV"))
    + '</w:tblBorders><w:tblCellMar><w:left w:w="100" w:type="dxa"/><w:right w:w="100" w:type="dxa"/></w:tblCellMar>'
    '</w:tblPr></w:style></w:styles>'
)

INLINE = re.compile(r"(\*\*\*[^*]+\*\*\*|\*\*[^*]+\*\*|__[^_]+__|`[^`]+`|\*[^*\s][^*]*\*|\[[^\]]+\]\([^)]+\))")


def clean(text: str) -> str:
    """``text`` without the control characters XML can't hold (Office refuses a file that has them)."""
    return re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f\ud800-\udfff\ufffe\uffff]", "", text)


def _run(text: str, bold: bool = False, italic: bool = False, code: bool = False) -> str:
    props = ("<w:b/>" if bold else "") + ("<w:i/>" if italic else "")
    if code:
        props += '<w:rFonts w:ascii="Consolas" w:hAnsi="Consolas"/><w:shd w:val="clear" w:color="auto" w:fill="F2F2F2"/>'
    rpr = f"<w:rPr>{props}</w:rPr>" if props else ""
    lines = (f'<w:t xml:space="preserve">{escape(t)}</w:t>' for t in re.split(r"<br\s*/?>", clean(text)))
    return f"<w:r>{rpr}{'<w:br/>'.join(lines)}</w:r>"


def _runs(text: str, bold: bool = False) -> str:
    out = []
    for part in INLINE.split(text):
        if not part:
            continue
        if part.startswith("***") and part.endswith("***") and len(part) > 6:
            out.append(_run(part[3:-3], bold=True, italic=True))
        elif (part.startswith("**") and part.endswith("**")) or (part.startswith("__") and part.endswith("__")):
            out.append(_run(part[2:-2], bold=True))
        elif part.startswith("`") and part.endswith("`"):
            out.append(_run(part[1:-1], bold=bold, code=True))
        elif part.startswith("*") and part.endswith("*") and len(part) > 2:
            out.append(_run(part[1:-1], bold=bold, italic=True))
        elif part.startswith("[") and "](" in part:
            label, url = part[1:-1].split("](", 1)
            out.append(_run(f"{label} ({url})", bold=bold))
        else:
            out.append(_run(part, bold=bold))
    return "".join(out)


def _para(text: str, style: str = "", indent: int = 0, prefix: str = "") -> str:
    ppr = ""
    if style or indent:
        ppr = "<w:pPr>" + (f'<w:pStyle w:val="{style}"/>' if style else "")
        if indent:
            ppr += f'<w:ind w:left="{indent}" w:hanging="300"/>'
        ppr += "</w:pPr>"
    return f"<w:p>{ppr}{_run(prefix) if prefix else ''}{_runs(text)}</w:p>"


def _table(rows: list[list[str]]) -> str:
    cols = max(len(r) for r in rows)
    out = ['<w:tbl><w:tblPr><w:tblStyle w:val="TableGrid"/><w:tblW w:w="5000" w:type="pct"/></w:tblPr><w:tblGrid>']
    out += ['<w:gridCol/>'] * cols
    out.append("</w:tblGrid>")
    for i, row in enumerate(rows):
        out.append("<w:tr>")
        for c in range(cols):
            cell = row[c] if c < len(row) else ""
            shade = '<w:tcPr><w:shd w:val="clear" w:color="auto" w:fill="DEEAF6"/></w:tcPr>' if i == 0 else ""
            out.append(f'<w:tc>{shade}<w:p><w:pPr><w:spacing w:after="0"/></w:pPr>{_runs(cell, bold=i == 0)}</w:p></w:tc>')
        out.append("</w:tr>")
    out.append("</w:tbl><w:p/>")
    return "".join(out)


def split_row(line: str) -> list[str]:
    """The cells of a Markdown table row; ``\\|`` is a literal bar."""
    line = line.strip().removeprefix("|")
    if line.endswith("|") and not line.endswith("\\|"):
        line = line[:-1]
    return [c.strip().replace("\\|", "|") for c in re.split(r"(?<!\\)\|", line)]


def is_table_rule(line: str) -> bool:
    """Whether this is the ``|---|---|`` line under a table's header."""
    return "-" in line and re.fullmatch(r"\|?[\s:|-]+\|?", line.strip()) is not None


def markdown_to_body(md: str) -> str:
    lines = md.replace("\r\n", "\n").split("\n")
    out: list[str] = []
    i = 0
    while i < len(lines):
        line = lines[i]
        stripped = line.strip()
        if stripped.startswith("```"):
            i += 1
            while i < len(lines) and not lines[i].strip().startswith("```"):
                out.append(f'<w:p><w:pPr><w:pStyle w:val="Code"/></w:pPr>{_run(lines[i])}</w:p>')
                i += 1
            out.append("<w:p/>")
        elif stripped.startswith("|"):
            rows, start = [], i
            while i < len(lines) and lines[i].strip().startswith("|"):
                if i != start + 1 or not is_table_rule(lines[i]):  # later rows may hold only dashes
                    rows.append(split_row(lines[i]))
                i += 1
            if rows:
                out.append(_table(rows))
            continue
        elif m := re.match(r"(#{1,6})\s+(.*)", stripped):
            level = len(m.group(1))
            style = "Title" if level == 1 and not out else f"Heading{min(level, 3)}"
            out.append(_para(m.group(2), style))
        elif m := re.match(r"(\s*)[-*+]\s+(.*)", line):
            depth = len(m.group(1).expandtabs(4)) // 2
            out.append(_para(m.group(2), indent=360 + 360 * depth, prefix="•  "))
        elif m := re.match(r"(\s*)(\d+)[.)]\s+(.*)", line):
            depth = len(m.group(1).expandtabs(4)) // 2
            out.append(_para(m.group(3), indent=360 + 360 * depth, prefix=f"{m.group(2)}.  "))
        elif re.fullmatch(r"[-*_]{3,}", stripped):
            out.append('<w:p><w:pPr><w:pBdr><w:bottom w:val="single" w:sz="6" w:space="1" w:color="A6A6A6"/></w:pBdr></w:pPr></w:p>')
        elif stripped.startswith(">"):
            out.append(_para(stripped.lstrip("> "), indent=500))
        elif stripped:
            out.append(_para(stripped))
        i += 1
    return "".join(out)


def write_docx(path: Path, markdown: str) -> None:
    body = markdown_to_body(markdown)
    doc = ('<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
           '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"><w:body>'
           f'{body}<w:sectPr><w:pgSz w:w="11906" w:h="16838"/>'
           '<w:pgMar w:top="1200" w:right="1200" w:bottom="1200" w:left="1200" w:header="708" w:footer="708" w:gutter="0"/>'
           '</w:sectPr></w:body></w:document>')
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("[Content_Types].xml", _CONTENT_TYPES)
        z.writestr("_rels/.rels", _RELS)
        z.writestr("word/_rels/document.xml.rels", _DOC_RELS)
        z.writestr("word/styles.xml", _STYLES)
        z.writestr("word/document.xml", doc)
