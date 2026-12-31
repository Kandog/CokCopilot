"""Write Excel (.xlsx) and PowerPoint (.pptx) files from Markdown, with no extra dependencies.

Both writers return warnings: things in the content that couldn't be used as written.
"""

from __future__ import annotations

import csv
import io
import math
import re
import unicodedata
import zipfile
from datetime import datetime
from pathlib import Path
from xml.sax.saxutils import escape, quoteattr

from .docx_writer import INLINE, clean, is_table_rule, split_row

_XML = '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
_REL = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
_PKG = "http://schemas.openxmlformats.org/package/2006"


def _rels(*items: tuple[str, str]) -> str:
    """Relationships rId1, rId2, ... from ``(type, target)``; web targets are external."""
    out = []
    for i, (kind, target) in enumerate(items, 1):
        mode = ' TargetMode="External"' if kind == "hyperlink" else ""
        out.append(f'<Relationship Id="rId{i}" Type="{_REL}/{kind}" Target={quoteattr(target)}{mode}/>')
    return f'{_XML}<Relationships xmlns="{_PKG}/relationships">{"".join(out)}</Relationships>'


def _content_types(overrides: dict[str, str]) -> str:
    items = "".join(f'<Override PartName="/{name}" ContentType="application/vnd.openxmlformats-officedocument.{kind}+xml"/>'
                    for name, kind in overrides.items())
    return (f'{_XML}<Types xmlns="{_PKG}/content-types"><Default Extension="rels" '
            'ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
            f'<Default Extension="xml" ContentType="application/xml"/>{items}</Types>')


def _save(path: Path, parts: dict[str, str]) -> None:
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as z:
        for name, xml in parts.items():
            z.writestr(name, xml)


def _inline(text: str) -> list[tuple[str, bool, bool, bool, str]]:
    """``(text, bold, italic, code, url)`` runs."""
    out = []
    for part in INLINE.split(re.sub(r"!\[([^\]]*)\]\([^)]*\)", r"(image: \1)", text)):
        if not part:
            continue
        if part.startswith("***") and part.endswith("***") and len(part) > 6:
            out.append((part[3:-3], True, True, False, ""))
        elif part[:2] in ("**", "__") and part.endswith(part[:2]) and len(part) > 4:
            out.append((part[2:-2], True, False, False, ""))
        elif part.startswith("`") and part.endswith("`") and len(part) > 2:
            out.append((part[1:-1], False, False, True, ""))
        elif part.startswith("*") and part.endswith("*") and len(part) > 2:
            out.append((part[1:-1], False, True, False, ""))
        elif part.startswith("[") and part.endswith(")") and "](" in part:
            label, url = part[1:-1].split("](", 1)
            out.append((label, False, False, False, url))
        else:
            out.append((part, False, False, False, ""))
    return out


def _plain(text: str) -> str:
    text = re.sub(r"<br\s*/?>", "\n", text)
    return "".join(f"{t} ({url})" if url else t for t, *_, url in _inline(text)).strip()


def _width(text: str) -> float:
    """Rough width in average Latin characters; East Asian characters take two."""
    return sum(2 if unicodedata.east_asian_width(ch) in "WF" else 1 for ch in text)


# -- Excel ---------------------------------------------------------------------------------

_SS = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
_MAX_CELL = 32_767
_MAX_ROWS, _MAX_COLS = 1_048_576, 16_384
# Functions that fetch from or link to somewhere else: never written from a model's output.
_OUTSIDE = re.compile(r"\b(WEBSERVICE|HYPERLINK|IMAGE|RTD|CALL|REGISTER(\.ID)?|FILTERXML|IMPORTDATA|STOCKHISTORY)\s*\(", re.I)
# Newer functions are stored with a prefix; without it Excel shows #NAME?.
_PREFIXED = re.compile(r"(?<![\w.])(XLOOKUP|XMATCH|IFS|SWITCH|TEXTJOIN|CONCAT|MAXIFS|MINIFS|IFNA|DAYS|STDEV\.[SP]|VAR\.[SP]|"
                       r"PERCENTILE\.(?:INC|EXC)|QUARTILE\.(?:INC|EXC)|RANK\.(?:EQ|AVG)|MODE\.SNGL)(?=\()", re.I)
_CELL_DATE = re.compile(r"(\d{4})-(\d\d)-(\d\d)(?:[ T](\d\d):(\d\d)(?::(\d\d))?)?")
_CELL_NUMBER = re.compile(r"(-?)([$€£¥]?)(-?)(0|[1-9]\d*|[1-9]\d{0,2}(?:,\d{3})+)(\.\d{1,10})?(%?)")


def _formula(text: str, sheets: set[str]) -> str | None:
    """The formula to store, or None if Excel might refuse it (one bad formula makes it "repair" the whole file)."""
    body = text[1:].strip()
    if not body or _OUTSIDE.search(body):
        return None
    refs = [q.replace("''", "'") if q else bare for q, bare in re.findall(r"(?:'((?:[^']|'')+)'|([\w.]+))!", body)]
    if any(r.lower() not in sheets for r in refs):
        return None
    bare = re.sub(r'"(?:[^"]|"")*"', "0", body)
    bare = re.sub(r"'(?:[^']|'')+'!", "", bare)
    if re.search(r"[^\w.$:,()+\-*/^&=<>%! ]|==|[\w)]\s+[\w(]|[-+*/^&=<>,(:!]$|^[*/^&=<>,):!%]|\([*/^&=<>:]|[+\-*/^&]\)|\d\(", bare):
        return None
    depth = 0
    for ch in bare:
        depth += (ch == "(") - (ch == ")")
        if depth < 0:
            return None
    if depth:
        return None
    return "".join(part if i % 2 else _PREFIXED.sub(lambda m: f"_xlfn.{m.group(1).upper()}", part)
                   for i, part in enumerate(re.split(r'("(?:[^"]|"")*")', body)))


def _formula_format(formula: str, formats: dict[str, str]) -> str:
    """A number format for a formula's result, where it is clear: dates, and sums or products of amounts."""
    if m := re.match(r"(TODAY|DATE|EDATE|EOMONTH|NOW)\([^()]*\)$", formula, re.I):
        return "yyyy-mm-dd hh:mm" if m.group(1).upper() == "NOW" else "yyyy-mm-dd"
    functions = {f.upper() for f in re.findall(r"([\w.]+)\(", formula)}
    if re.search(r"[/!&=<>\"^]", formula) or functions - {"SUM", "AVERAGE", "MIN", "MAX", "ROUND", "ABS", "SUBTOTAL"}:
        return ""
    refs = re.findall(r"\$?([A-Z]{1,3})\$?(\d+)", formula.upper())
    return next((f for c, n in refs if "#,##0" in (f := formats.get(c + n, ""))), "")


def _typed(text: str) -> tuple[str, str] | None:
    """``(value, number format)`` for text that is a number, percentage, amount or ISO date."""
    if m := _CELL_DATE.fullmatch(text):
        try:
            when = datetime(*(int(g or 0) for g in m.groups()))
        except ValueError:
            return None
        if when < datetime(1900, 3, 1):
            return None
        days = (when - datetime(1899, 12, 30)).total_seconds() / 86400
        return f"{days:.10g}", "yyyy-mm-dd hh:mm" if m.group(4) else "yyyy-mm-dd"
    m = _CELL_NUMBER.fullmatch(text)
    if not m:
        return None
    minus, currency, minus2, whole, decimals, percent = m.groups()
    decimals = decimals or ""
    digits = whole.replace(",", "")
    if len(digits) + len(decimals) > 15 or (minus and minus2) or (currency and percent):
        return None  # too long to keep exactly, e.g. a card or account number
    value = ("-" if minus or minus2 else "") + digits + decimals
    zeros = "." + "0" * (len(decimals) - 1) if decimals else ""
    if percent:
        return f"{float(value) / 100:.15g}", f"0{zeros}%"
    if currency or "," in whole:
        return value, (f'"{currency}"' if currency else "") + f"#,##0{zeros}"
    return value, f"0{zeros}" if zeros else ""


def _letters(col: int) -> str:
    out = ""
    col += 1
    while col:
        col, rest = divmod(col - 1, 26)
        out = chr(65 + rest) + out
    return out


def _sheets(content: str) -> list[tuple[str, list[tuple[list[str], bool]], bool]]:
    """``(name, [(cells, is header)], is one plain table)`` for each sheet in Markdown or CSV ``content``."""
    text = content.replace("\r\n", "\n").lstrip("\ufeff")
    if not re.search(r"(?m)^\s*\|", text):
        first = text.lstrip("\n").split("\n", 1)[0]
        delimiter = "\t" if "\t" in first else ";" if ";" in first and "," not in first else ","
        rows = [r for r in csv.reader(io.StringIO(text), delimiter=delimiter) if any(c.strip() for c in r)]
        return [("Sheet1", [(r, i == 0) for i, r in enumerate(rows)], True)]
    found: list[tuple[str, list[tuple[list[str], bool]], bool]] = []
    name, rows, tables, other = "", [], 0, False
    in_table = ruled = False

    def finish() -> None:
        if rows or name:
            found.append((name, rows, tables == 1 and not other))

    for line in [*text.split("\n"), "# "]:
        s = line.strip()
        if m := re.match(r"#{1,2}(?:\s+(.*)|$)", s):
            finish()
            name = re.sub(r"^sheet:\s*|\s*\(hidden\)$", "", _plain(m.group(1) or ""), flags=re.I)
            rows, tables, other, in_table = [], 0, False, False
        elif s.startswith("|"):
            if in_table and rows[-1][1] and not ruled and is_table_rule(s):  # only under the header: later rows may hold only dashes
                ruled = True
                continue
            if not in_table:
                if rows:
                    rows.append(([], False))
                tables += 1
                ruled = False
            rows.append(([_plain(c) for c in split_row(s)], not in_table))
            in_table = True
        else:
            in_table = False
            if s and not s.startswith("```") and not re.fullmatch(r"[-*_]{3,}", s):
                other = True
                rows.append(([_plain(re.sub(r"^(#{3,6}|>)\s+", "", s))], False))
    # A heading with nothing of its own (such as the document's title) isn't a sheet.
    return [f for f in found if f[1]] or [("Sheet1", [], False)]


def _sheet_names(names: list[str]) -> list[str]:
    out: list[str] = []
    for i, name in enumerate(names, 1):
        base = re.sub(r"[\[\]:*?/\\]", " ", clean(name).replace("\n", " ")).strip(" '")[:31].strip() or f"Sheet{i}"
        candidate, n = base, 2
        while candidate.lower() in {o.lower() for o in out} or candidate.lower() == "history":
            candidate = f"{base[:26].strip()} ({n})"
            n += 1
        out.append(candidate)
    return out


def write_xlsx(path: Path, content: str) -> list[str]:
    """A workbook from CSV, or from Markdown: each heading starts a sheet and tables become its rows."""
    warnings: list[str] = []
    sheets = _sheets(content)
    names = _sheet_names([s[0] for s in sheets])
    known = {n.lower() for n in names}
    styles: list[tuple[str, str]] = [("", "")]  # (number format, "header" | "wrap" | "")

    def style(fmt: str, look: str) -> str:
        if (fmt, look) not in styles:
            styles.append((fmt, look))
        i = styles.index((fmt, look))
        return f' s="{i}"' if i else ""

    parts: dict[str, str] = {}
    for number, ((_, rows, one_table), name) in enumerate(zip(sheets, names), 1):
        if len(rows) > _MAX_ROWS or any(len(cells) > _MAX_COLS for cells, _ in rows):
            raise ValueError(f"sheet {name} has more rows or columns than Excel allows")
        widths: dict[int, float] = {}
        used: dict[str, str] = {}  # cell -> number format
        body = []
        for r, (cells, header) in enumerate(rows, 1):
            out = []
            for c, raw in enumerate(cells):
                text, ref = clean(raw).strip(), f"{_letters(c)}{r}"
                if not text:
                    continue
                if one_table or len(cells) > 1:  # a line of prose shouldn't stretch the first column
                    longest = 12 if text.startswith("=") else max(_width(x) for x in text.split("\n"))
                    widths[c] = max(widths.get(c, 0), longest)
                if not header and text.startswith("=") and len(text) > 1:
                    formula = _formula(text, known)
                    if formula:
                        used[ref] = _formula_format(formula, used)
                        out.append(f'<c r="{ref}"{style(used[ref], "")}><f>{escape(formula)}</f></c>')
                        continue
                    warnings.append(f"{name}!{ref}: kept as text because it isn't a formula this tool can write: {text[:80]}")
                elif not header and text.upper() in ("TRUE", "FALSE"):
                    out.append(f'<c r="{ref}" t="b"><v>{int(text.upper() == "TRUE")}</v></c>')
                    continue
                elif not header and (typed := _typed(text)):
                    used[ref] = typed[1]
                    out.append(f'<c r="{ref}"{style(typed[1], "")}><v>{typed[0]}</v></c>')
                    continue
                if len(text) > _MAX_CELL:
                    raise ValueError(f"{name}!{ref} has more text than an Excel cell can hold ({_MAX_CELL:,} characters)")
                wrap = len(cells) > 1 and ("\n" in text or _width(text) > 60)
                look = "header" if header else "wrap" if wrap else ""
                out.append(f'<c r="{ref}" t="inlineStr"{style("", look)}><is><t xml:space="preserve">{escape(text)}</t></is></c>')
            body.append(f'<row r="{r}">{"".join(out)}</row>')
        view = f'<sheetView workbookViewId="0"{" tabSelected=" + chr(34) + "1" + chr(34) if number == 1 else ""}'
        view += ('><pane ySplit="1" topLeftCell="A2" activePane="bottomLeft" state="frozen"/></sheetView>'
                 if one_table and len(rows) > 1 else "/>")
        cols = "".join(f'<col min="{c + 1}" max="{c + 1}" width="{min(max(w + 3, 9), 60):.1f}" customWidth="1"/>'
                       for c, w in sorted(widths.items()))
        filters = ""
        if one_table and len(rows) > 1 and rows[0][0]:
            filters = f'<autoFilter ref="A1:{_letters(len(rows[0][0]) - 1)}{len(rows)}"/>'
        parts[f"xl/worksheets/sheet{number}.xml"] = (
            f'{_XML}<worksheet xmlns="{_SS}"><sheetViews>{view}</sheetViews><sheetFormatPr defaultRowHeight="15"/>'
            f'{f"<cols>{cols}</cols>" if cols else ""}<sheetData>{"".join(body)}</sheetData>{filters}</worksheet>')

    formats = sorted({f for f, _ in styles if f})
    ids = {f: 164 + i for i, f in enumerate(formats)}
    xfs = []
    for fmt, look in styles:
        align = {"header": '<alignment vertical="center" wrapText="1"/>', "wrap": '<alignment vertical="top" wrapText="1"/>'}.get(look)
        head = int(look == "header")
        xfs.append(f'<xf numFmtId="{ids.get(fmt, 0)}" fontId="{head}" fillId="{head * 2}" borderId="0" xfId="0" applyNumberFormat="1" '
                   f'applyFont="1" applyFill="1"' + (f' applyAlignment="1">{align}</xf>' if align else "/>"))
    num_fmts = "".join(f'<numFmt numFmtId="{ids[f]}" formatCode={quoteattr(f, {chr(34): "&quot;"})}/>' for f in formats)
    parts["xl/styles.xml"] = (
        f'{_XML}<styleSheet xmlns="{_SS}">'
        + (f'<numFmts count="{len(formats)}">{num_fmts}</numFmts>' if formats else "")
        + '<fonts count="2"><font><sz val="11"/><name val="Calibri"/><family val="2"/></font>'
        '<font><b/><sz val="11"/><color rgb="FFFFFFFF"/><name val="Calibri"/><family val="2"/></font></fonts>'
        '<fills count="3"><fill><patternFill patternType="none"/></fill><fill><patternFill patternType="gray125"/></fill>'
        '<fill><patternFill patternType="solid"><fgColor rgb="FF1F3864"/><bgColor indexed="64"/></patternFill></fill></fills>'
        '<borders count="1"><border><left/><right/><top/><bottom/><diagonal/></border></borders>'
        '<cellStyleXfs count="1"><xf numFmtId="0" fontId="0" fillId="0" borderId="0"/></cellStyleXfs>'
        f'<cellXfs count="{len(xfs)}">{"".join(xfs)}</cellXfs>'
        '<cellStyles count="1"><cellStyle name="Normal" xfId="0" builtinId="0"/></cellStyles></styleSheet>')
    listed = "".join(f'<sheet name={quoteattr(n)} sheetId="{i}" r:id="rId{i}"/>' for i, n in enumerate(names, 1))
    parts["xl/workbook.xml"] = (f'{_XML}<workbook xmlns="{_SS}" xmlns:r="{_REL}"><bookViews><workbookView/></bookViews>'
                                f'<sheets>{listed}</sheets><calcPr calcId="191029" fullCalcOnLoad="1"/></workbook>')
    parts["xl/_rels/workbook.xml.rels"] = _rels(
        *(("worksheet", f"worksheets/sheet{i}.xml") for i in range(1, len(names) + 1)), ("styles", "styles.xml"))
    parts["_rels/.rels"] = _rels(("officeDocument", "xl/workbook.xml"))
    parts["[Content_Types].xml"] = _content_types({
        "xl/workbook.xml": "spreadsheetml.sheet.main", "xl/styles.xml": "spreadsheetml.styles",
        **{f"xl/worksheets/sheet{i}.xml": "spreadsheetml.worksheet" for i in range(1, len(names) + 1)}})
    _save(path, parts)
    return warnings


# -- PowerPoint ----------------------------------------------------------------------------

_NS = (f'xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main" xmlns:r="{_REL}" '
       'xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main"')
_PT = 12_700  # EMU per point
_W, _H = 12_192_000, 6_858_000
_LEFT, _BODY_W = 609_600, 10_972_800
_TOP, _BODY_H = 1_447_800, 4_953_000
_SIZES = (20, 18, 16, 14)
_GAP = 10  # points between text and tables


class _Text:
    def __init__(self, text: str, level: int = 0, marker: str = "", bold: bool = False):
        self.text, self.level, self.marker, self.bold = text, min(level, 4), marker, bold

    def height(self, size: float) -> float:
        room = (_BODY_W / _PT - 15 - 24 * (self.level + bool(self.marker))) / (size * 0.52)
        lines = sum(max(1, math.ceil(_width(x) / room)) for x in _plain(self.text).split("\n"))
        return lines * size * 1.2 + size * 0.4


class _Table:
    def __init__(self, rows: list[list[str]]):
        self.cols = max(len(r) for r in rows)
        self.rows = [r + [""] * (self.cols - len(r)) for r in rows]
        self.size = 14 if self.cols <= 5 else 12 if self.cols <= 8 else 10
        longest = [min(max(_width(_plain(r[c])) for r in self.rows), 60) + 4 for c in range(self.cols)]
        total = sum(longest)
        # Share the width by content, but never squeeze a column below a third of an even share.
        shares = [max(n / total, 1 / (3 * self.cols)) for n in longest]
        self.widths = [int(_BODY_W * s / sum(shares)) for s in shares]

    def row_height(self, row: list[str]) -> float:
        lines = 1
        for text, width in zip(row, self.widths):
            room = max(1.0, (width / _PT - 15) / (self.size * 0.52))
            lines = max(lines, sum(max(1, math.ceil(_width(x) / room)) for x in _plain(text).split("\n")))
        return lines * self.size * 1.2 + 8

    def height(self, size: float = 0) -> float:
        return sum(self.row_height(r) for r in self.rows)

    def part(self, rows: list[list[str]]) -> _Table:
        t = _Table(self.rows)
        t.rows = [self.rows[0], *rows]
        return t


class _Slide:
    def __init__(self, title: str = "", top: bool = False):
        self.title, self.top = title, top
        self.blocks: list[_Text | _Table] = []
        self.notes: list[str] = []


def _slides(markdown: str) -> list[_Slide]:
    slides: list[_Slide] = []
    cur: _Slide | None = None
    in_notes = in_code = pending_break = ruled = False
    table: list[list[str]] = []

    def slide() -> _Slide:
        nonlocal cur, pending_break
        if cur is None or pending_break:
            cur, pending_break = _Slide(), False
            slides.append(cur)
        return cur

    for line in [*markdown.replace("\r\n", "\n").lstrip("\ufeff").split("\n"), ""]:
        s = line.strip()
        if s.startswith("```"):
            in_code = not in_code
            continue
        if table and (in_code or not s.startswith("|")):
            slide().blocks.append(_Table(table))
            table = []
        if in_code:
            slide().blocks.append(_Text(line.replace("`", "'") or " "))
        elif m := re.match(r"(#{1,2})\s+(.*)", s):
            title = re.sub(r"^slide \d+(?: \(hidden\))?(?::\s*|$)", "", _plain(m.group(2)), flags=re.I)
            cur, in_notes, pending_break = _Slide(title, len(m.group(1)) == 1), False, False
            slides.append(cur)
        elif re.fullmatch(r"[-*_]{3,}", s):
            pending_break, in_notes = cur is not None, False
        elif m := re.match(r"(?:\*\*|__)?(?:speaker )?notes?:(?:\*\*|__)?\s*(.*)", s, re.I):
            in_notes = True
            slide().notes.append(m.group(1))
        elif in_notes:
            slide().notes.append(s)
        elif s.startswith("|"):
            if len(table) == 1 and not ruled and is_table_rule(s):
                ruled = True
            else:
                ruled = ruled and bool(table)
                table.append(split_row(s))
        elif m := re.match(r"#{3,6}\s+(.*)", s):
            slide().blocks.append(_Text(_plain(m.group(1)), bold=True))
        elif m := re.match(r"(\s*)([-*+•]|\d{1,4}[.)])\s+(.*)", line):
            indent = len(m.group(1).expandtabs(4))
            marker = m.group(2)
            slide().blocks.append(_Text(m.group(3), (indent + 2) // 4 if indent != 2 else 1,
                                        marker[:-1] if marker[0].isdigit() else "•"))
        elif s:
            slide().blocks.append(_Text(s.lstrip("> ")))
    return slides


def _split_long(block: _Text) -> list[_Text]:
    """A very long paragraph in pieces, so it can continue on the next slide."""
    pieces, rest = [], block.text
    while _width(rest) > 700:
        cut = max(rest.rfind(". ", 0, 600), rest.rfind("。", 0, 600)) + 1 or rest.rfind(" ", 0, 600) + 1 or 350
        pieces.append(rest[:cut].strip())
        rest = rest[cut:].strip()
    pieces.append(rest)
    return [_Text(p, block.level, block.marker if i == 0 else "", block.bold) for i, p in enumerate(pieces)]


def _pages(slide: _Slide) -> list[tuple[list[_Text | _Table], int]]:
    """The slide's blocks at the largest size that fits, continued on further slides if none does."""
    room = _BODY_H / _PT
    blocks = [p for b in slide.blocks for p in (_split_long(b) if isinstance(b, _Text) else [b])]
    gaps = sum(2 * _GAP for b in blocks if isinstance(b, _Table))
    for size in _SIZES:
        if sum(b.height(size) for b in blocks) + gaps <= room:
            return [(blocks, size)]
    size = _SIZES[2]
    pages: list[list[_Text | _Table]] = [[]]
    used = 0.0

    def fresh() -> None:
        nonlocal used
        if pages[-1]:
            pages.append([])
        used = 0.0

    for i, b in enumerate(blocks):
        if isinstance(b, _Text):
            need = b.height(size)
            if b.bold and i + 1 < len(blocks):  # keep a subheading with what follows
                after = blocks[i + 1]
                need += after.height(size) if isinstance(after, _Text) else 80
            if used + need > room:
                fresh()
            pages[-1].append(b)
            used += b.height(size)
            continue
        head = b.row_height(b.rows[0])
        if used and used + b.height() + 2 * _GAP > room and (b.height() <= room or used > room / 2):
            fresh()
        rows: list[list[str]] = []
        used += head + 2 * _GAP
        for row in b.rows[1:]:
            h = b.row_height(row)
            if used + h > room and rows:
                pages[-1].append(b.part(rows))
                rows = []
                fresh()
                used = head + 2 * _GAP
            rows.append(row)
            used += h
        pages[-1].append(b.part(rows))
    return [(p, size) for p in pages]


class _Part:
    """One slide's XML shapes and its relationships."""

    def __init__(self, layout: int):
        self.shapes: list[str] = []
        self.rels: list[tuple[str, str]] = [("slideLayout", f"../slideLayouts/slideLayout{layout}.xml")]

    def link(self, url: str) -> str:
        if ("hyperlink", url) not in self.rels:
            self.rels.append(("hyperlink", url))
        return f"rId{self.rels.index(('hyperlink', url)) + 1}"

    def runs(self, text: str, size: float = 0, bold: bool = False, color: str = "") -> str:
        out = []
        for i, line in enumerate(re.split(r"<br\s*/?>", clean(text))):
            if i:
                out.append("<a:br/>")
            for t, b, italic, code, url in _inline(line):
                inner = f'<a:solidFill><a:schemeClr val="{color}"/></a:solidFill>' if color else ""
                if code:
                    inner += '<a:latin typeface="Consolas"/>'
                if re.match(r"(https?://|mailto:)\S+$", url):
                    inner += f'<a:hlinkClick r:id="{self.link(url)}"/>'
                elif url:
                    t = f"{t} ({url})"
                out.append(f'<a:r><a:rPr lang="en-US"{f" sz={chr(34)}{int(size * 100)}{chr(34)}" if size else ""}'
                           f'{" b=" + chr(34) + "1" + chr(34) if b or bold else ""}'
                           f'{" i=" + chr(34) + "1" + chr(34) if italic else ""} dirty="0">{inner}</a:rPr>'
                           f"<a:t>{escape(t)}</a:t></a:r>")
        return "".join(out)

    def _shape(self, name: str, ph: str, frame: tuple[int, int, int, int] | None, paragraphs: str, fit: str = "") -> None:
        n = len(self.shapes) + 2
        xfrm = ""
        if frame:
            x, y, w, h = frame
            xfrm = f'<a:xfrm><a:off x="{x}" y="{y}"/><a:ext cx="{w}" cy="{h}"/></a:xfrm>'
        locks = '<p:cNvSpPr><a:spLocks noGrp="1"/></p:cNvSpPr>' if ph else '<p:cNvSpPr txBox="1"/>'
        geometry = "" if ph else '<a:prstGeom prst="rect"><a:avLst/></a:prstGeom><a:noFill/>'
        self.shapes.append(f'<p:sp><p:nvSpPr><p:cNvPr id="{n}" name="{name} {n}"/>{locks}<p:nvPr>{ph}</p:nvPr></p:nvSpPr>'
                           f"<p:spPr>{xfrm}{geometry}</p:spPr><p:txBody><a:bodyPr{fit}><a:normAutofit/></a:bodyPr><a:lstStyle/>"
                           f"{paragraphs}</p:txBody></p:sp>")

    def title(self, text: str, kind: str = "title") -> None:
        self._shape("Title", f'<p:ph type="{kind}"/>', None, f"<a:p>{self.runs(text)}</a:p>")

    def subtitle(self, blocks: list[_Text]) -> None:
        self._shape("Subtitle", '<p:ph type="subTitle" idx="1"/>', None, "".join(f"<a:p>{self.runs(b.text)}</a:p>" for b in blocks))

    def text(self, blocks: list[_Text], size: int, y: float, height: float, placeholder: bool) -> None:
        out = []
        for b in blocks:
            step = 285_750
            if b.marker:
                bullet = (f'<a:buFont typeface="+mj-lt"/><a:buAutoNum type="arabicPeriod" startAt="{max(1, int(b.marker))}"/>' if b.marker.isdigit()
                          else '<a:buFont typeface="Arial"/><a:buChar char="•"/>')
                props = f'marL="{step * (b.level + 1)}" indent="-{step}" lvl="{b.level}"'
            else:
                bullet, props = "<a:buNone/>", f'marL="{step * b.level}" indent="0" lvl="{b.level}"'
            out.append(f'<a:p><a:pPr {props}><a:spcBef><a:spcPts val="{int(size * 40)}"/></a:spcBef>{bullet}</a:pPr>'
                       f'{self.runs(b.text, size, b.bold, "tx2" if b.bold else "")}</a:p>')
        self._shape("Content", '<p:ph idx="1"/>' if placeholder else "",
                    (_LEFT, int(y * _PT) + _TOP, _BODY_W, int(height * _PT)), "".join(out), ' wrap="square"')

    def table(self, t: _Table, y: float) -> None:
        n = len(self.shapes) + 2
        rows = []
        for i, row in enumerate(t.rows):
            cells = []
            for text in row:
                fill = "tx2" if i == 0 else "bg2" if i % 2 == 0 else "bg1"
                line = "".join(f'<a:{side} w="6350"><a:solidFill><a:srgbClr val="BFC7D5"/></a:solidFill></a:{side}>'
                               for side in ("lnL", "lnR", "lnT", "lnB"))
                runs = self.runs(text, t.size, i == 0, "bg1" if i == 0 else "")
                cells.append(f"<a:tc><a:txBody><a:bodyPr/><a:lstStyle/><a:p>{runs}</a:p></a:txBody>"
                             f'<a:tcPr anchor="ctr">{line}<a:solidFill><a:schemeClr val="{fill}"/></a:solidFill></a:tcPr></a:tc>')
            rows.append(f'<a:tr h="{int(t.row_height(row) * _PT)}">{"".join(cells)}</a:tr>')
        grid = "".join(f'<a:gridCol w="{w}"/>' for w in t.widths)
        self.shapes.append(
            f'<p:graphicFrame><p:nvGraphicFramePr><p:cNvPr id="{n}" name="Table {n}"/><p:cNvGraphicFramePr>'
            '<a:graphicFrameLocks noGrp="1"/></p:cNvGraphicFramePr><p:nvPr/></p:nvGraphicFramePr>'
            f'<p:xfrm><a:off x="{_LEFT}" y="{int(y * _PT) + _TOP}"/><a:ext cx="{sum(t.widths)}" cy="{int(t.height() * _PT)}"/></p:xfrm>'
            '<a:graphic><a:graphicData uri="http://schemas.openxmlformats.org/drawingml/2006/table">'
            f'<a:tbl><a:tblPr firstRow="1" bandRow="1"/><a:tblGrid>{grid}</a:tblGrid>{"".join(rows)}</a:tbl>'
            "</a:graphicData></a:graphic></p:graphicFrame>")

    def body(self, blocks: list[_Text | _Table], size: int) -> None:
        y, group, placed = 0.0, [], False

        def flush() -> None:
            nonlocal y, group, placed
            if group:
                height = sum(b.height(size) for b in group) + 8
                self.text(group, size, y, height, not placed)
                y, group, placed = y + height, [], True

        for b in blocks:
            if isinstance(b, _Text):
                group.append(b)
                continue
            flush()
            y += _GAP if y else 0
            self.table(b, y)
            y += b.height() + _GAP
        flush()

    def xml(self) -> str:
        return f'{_XML}<p:sld {_NS}><p:cSld>{_tree("".join(self.shapes))}</p:cSld>{_INHERIT}</p:sld>'


_INHERIT = "<p:clrMapOvr><a:masterClrMapping/></p:clrMapOvr>"


def _tree(shapes: str) -> str:
    return ('<p:spTree><p:nvGrpSpPr><p:cNvPr id="1" name=""/><p:cNvGrpSpPr/><p:nvPr/></p:nvGrpSpPr><p:grpSpPr><a:xfrm>'
            '<a:off x="0" y="0"/><a:ext cx="0" cy="0"/><a:chOff x="0" y="0"/><a:chExt cx="0" cy="0"/></a:xfrm></p:grpSpPr>'
            f"{shapes}</p:spTree>")


def _holder(n: int, name: str, ph: str, frame: tuple[int, int, int, int] | None, body: str = "<a:bodyPr/>", style: str = "") -> str:
    xfrm = ""
    if frame:
        x, y, w, h = frame
        xfrm = f'<a:xfrm><a:off x="{x}" y="{y}"/><a:ext cx="{w}" cy="{h}"/></a:xfrm><a:prstGeom prst="rect"><a:avLst/></a:prstGeom>'
    return (f'<p:sp><p:nvSpPr><p:cNvPr id="{n}" name="{name}"/><p:cNvSpPr><a:spLocks noGrp="1"/></p:cNvSpPr><p:nvPr>{ph}</p:nvPr>'
            f"</p:nvSpPr><p:spPr>{xfrm}</p:spPr><p:txBody>{body}<a:lstStyle>{style}</a:lstStyle>"
            f'<a:p><a:r><a:rPr lang="en-US"/><a:t>{name}</a:t></a:r></a:p></p:txBody></p:sp>')


def _bar(n: int, x: int, y: int, w: int, h: int) -> str:
    return (f'<p:sp><p:nvSpPr><p:cNvPr id="{n}" name="Accent"/><p:cNvSpPr/><p:nvPr userDrawn="1"/></p:nvSpPr><p:spPr><a:xfrm>'
            f'<a:off x="{x}" y="{y}"/><a:ext cx="{w}" cy="{h}"/></a:xfrm><a:prstGeom prst="rect"><a:avLst/></a:prstGeom>'
            '<a:solidFill><a:schemeClr val="accent1"/></a:solidFill><a:ln><a:noFill/></a:ln></p:spPr></p:sp>')


def _theme() -> str:
    colors = {"dk1": "1F2937", "lt1": "FFFFFF", "dk2": "1F3864", "lt2": "F1F5FA", "accent1": "2E75B6", "accent2": "ED7D31",
              "accent3": "5B9E6F", "accent4": "E0A800", "accent5": "7A5BA8", "accent6": "3FA7A0", "hlink": "2E75B6", "folHlink": "7A5BA8"}
    scheme = "".join(f'<a:{k}><a:srgbClr val="{v}"/></a:{k}>' for k, v in colors.items())
    font = '<a:latin typeface="Calibri"/><a:ea typeface="Microsoft YaHei"/><a:cs typeface=""/>'
    fill = '<a:solidFill><a:schemeClr val="phClr"/></a:solidFill>'
    return (f'{_XML}<a:theme xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main" name="CokCopilot"><a:themeElements>'
            f'<a:clrScheme name="CokCopilot">{scheme}</a:clrScheme><a:fontScheme name="CokCopilot"><a:majorFont>{font}</a:majorFont>'
            f'<a:minorFont>{font}</a:minorFont></a:fontScheme><a:fmtScheme name="Office"><a:fillStyleLst>{fill * 3}</a:fillStyleLst>'
            f'<a:lnStyleLst>{"".join(f"<a:ln w={chr(34)}{w}{chr(34)}>{fill}</a:ln>" for w in (6350, 12700, 19050))}</a:lnStyleLst>'
            f'<a:effectStyleLst>{"<a:effectStyle><a:effectLst/></a:effectStyle>" * 3}</a:effectStyleLst>'
            f'<a:bgFillStyleLst>{fill * 3}</a:bgFillStyleLst></a:fmtScheme></a:themeElements></a:theme>')


def _master_parts() -> dict[str, str]:
    color_map = ('<p:clrMap bg1="lt1" tx1="dk1" bg2="lt2" tx2="dk2" accent1="accent1" accent2="accent2" accent3="accent3" '
                 'accent4="accent4" accent5="accent5" accent6="accent6" hlink="hlink" folHlink="folHlink"/>')
    background = '<p:bg><p:bgPr><a:solidFill><a:schemeClr val="{}"/></a:solidFill><a:effectLst/></p:bgPr></p:bg>'

    def levels(size: int, color: str = "tx1") -> str:
        return "".join(f'<a:lvl{i}pPr marL="{285_750 * i}" indent="-285750" algn="l"><a:buFont typeface="Arial"/><a:buChar char="•"/>'
                       f'<a:defRPr sz="{size}"><a:solidFill><a:schemeClr val="{color}"/></a:solidFill><a:latin typeface="+mn-lt"/>'
                       f'<a:ea typeface="+mn-ea"/></a:defRPr></a:lvl{i}pPr>' for i in range(1, 6))

    title_frame, body_frame = (_LEFT, 381_000, _BODY_W, 838_200), (_LEFT, _TOP, _BODY_W, _BODY_H)
    title_style = ('<a:lvl1pPr algn="l"><a:lnSpc><a:spcPct val="90000"/></a:lnSpc><a:defRPr sz="3000" b="1"><a:solidFill>'
                   '<a:schemeClr val="tx2"/></a:solidFill><a:latin typeface="+mj-lt"/><a:ea typeface="+mj-ea"/></a:defRPr></a:lvl1pPr>')
    fit = '<a:bodyPr anchor="{}"><a:normAutofit/></a:bodyPr>'
    white = ('<a:lvl1pPr marL="0" indent="0" algn="l"><a:buNone/><a:defRPr sz="{}"{}><a:solidFill><a:schemeClr val="bg1"/>'
             "</a:solidFill></a:defRPr></a:lvl1pPr>")
    layout_ids = "".join(f'<p:sldLayoutId id="{2147483649 + i}" r:id="rId{i + 1}"/>' for i in range(3))
    master = (f'{_XML}<p:sldMaster {_NS}><p:cSld>{background.format("bg1")}' + _tree(
        _holder(2, "Title", '<p:ph type="title"/>', title_frame, fit.format("b"))
        + _holder(3, "Text", '<p:ph type="body" idx="1"/>', body_frame, fit.format("t"))
        + _bar(4, _LEFT + 91_440, 1_257_300, 914_400, 38_100))
        + f"</p:cSld>{color_map}<p:sldLayoutIdLst>{layout_ids}</p:sldLayoutIdLst><p:txStyles><p:titleStyle>{title_style}</p:titleStyle>"
        f"<p:bodyStyle>{levels(2000)}</p:bodyStyle><p:otherStyle/></p:txStyles></p:sldMaster>")

    def layout(kind: str, name: str, shapes: str, bg: str = "", own: str = "") -> str:
        return (f'{_XML}<p:sldLayout {_NS} type="{kind}" preserve="1"{own}><p:cSld name="{name}">{bg}{_tree(shapes)}</p:cSld>'
                f"{_INHERIT}</p:sldLayout>")

    layouts = [
        layout("title", "Title Slide",
               _holder(2, "Title", '<p:ph type="ctrTitle"/>', (914_400, 1_905_000, 10_363_200, 1_524_000), fit.format("b"),
                       white.format(4400, ' b="1"'))
               + _holder(3, "Subtitle", '<p:ph type="subTitle" idx="1"/>', (914_400, 3_810_000, 10_363_200, 1_371_600), fit.format("t"),
                         white.format(2200, ""))
               + _bar(4, 1_005_840, 3_581_400, 1_371_600, 50_800), background.format("tx2"), ' showMasterSp="0"'),
        layout("obj", "Title and Content", _holder(2, "Title", '<p:ph type="title"/>', None) + _holder(3, "Content", '<p:ph idx="1"/>', None)),
        layout("titleOnly", "Title Only", _holder(2, "Title", '<p:ph type="title"/>', None)),
    ]
    notes = (f'{_XML}<p:notesMaster {_NS}><p:cSld>{background.format("bg1")}' + _tree(
        '<p:sp><p:nvSpPr><p:cNvPr id="2" name="Slide"/><p:cNvSpPr><a:spLocks noGrp="1" noRot="1" noChangeAspect="1"/></p:cNvSpPr>'
        '<p:nvPr><p:ph type="sldImg" idx="2"/></p:nvPr></p:nvSpPr><p:spPr><a:xfrm><a:off x="685800" y="1143000"/>'
        '<a:ext cx="5486400" cy="3086100"/></a:xfrm><a:prstGeom prst="rect"><a:avLst/></a:prstGeom></p:spPr></p:sp>'
        + _holder(3, "Notes", '<p:ph type="body" sz="quarter" idx="3"/>', (685_800, 4_400_550, 5_486_400, 3_600_450)))
        + f'</p:cSld>{color_map}<p:notesStyle><a:lvl1pPr><a:defRPr sz="1200"/></a:lvl1pPr></p:notesStyle></p:notesMaster>')
    return {
        "ppt/theme/theme1.xml": _theme(), "ppt/theme/theme2.xml": _theme(),
        "ppt/slideMasters/slideMaster1.xml": master,
        "ppt/slideMasters/_rels/slideMaster1.xml.rels": _rels(
            *(("slideLayout", f"../slideLayouts/slideLayout{i}.xml") for i in (1, 2, 3)), ("theme", "../theme/theme1.xml")),
        **{f"ppt/slideLayouts/slideLayout{i}.xml": x for i, x in enumerate(layouts, 1)},
        **{f"ppt/slideLayouts/_rels/slideLayout{i}.xml.rels": _rels(("slideMaster", "../slideMasters/slideMaster1.xml")) for i in (1, 2, 3)},
        "ppt/notesMasters/notesMaster1.xml": notes,
        "ppt/notesMasters/_rels/notesMaster1.xml.rels": _rels(("theme", "../theme/theme2.xml")),
    }


def write_pptx(path: Path, markdown: str) -> list[str]:
    """A 16:9 deck: ``#`` starts a title or section slide, ``##`` a content slide; "Notes:" starts speaker notes."""
    slides = _slides(markdown)
    if not slides:
        raise ValueError("there is nothing to put on slides")
    warnings: list[str] = []
    made: list[tuple[_Part, str]] = []  # (slide, notes)
    for s in slides:
        notes = "\n".join(s.notes).strip()
        plain = [b for b in s.blocks if isinstance(b, _Text) and not b.marker and not b.bold]
        if s.top and len(plain) == len(s.blocks) <= 3 and sum(len(b.text) for b in plain) <= 300:
            part = _Part(1)
            part.title(s.title, "ctrTitle")
            if plain:
                part.subtitle(plain)
            made.append((part, notes))
            continue
        pages = _pages(s)
        if len(pages) > 1:
            warnings.append(f'"{s.title or "Untitled"}" had too much for one slide and was continued over {len(pages)} slides')
        for i, (blocks, size) in enumerate(pages):
            part = _Part(2 if any(isinstance(b, _Text) for b in blocks) else 3)
            if s.title:
                part.title(s.title + (" (continued)" if i else ""))
            part.body(blocks, size)
            made.append((part, notes if i == 0 else ""))
            if any(isinstance(b, _Table) and b.height() > _BODY_H / _PT for b in blocks):
                warnings.append(f"slide {len(made)}: a table row is too tall for the slide; shorten its text")

    parts = _master_parts()
    types = {"ppt/presentation.xml": "presentationml.presentation.main", "ppt/slideMasters/slideMaster1.xml": "presentationml.slideMaster",
             "ppt/notesMasters/notesMaster1.xml": "presentationml.notesMaster", "ppt/theme/theme1.xml": "theme", "ppt/theme/theme2.xml": "theme",
             **{f"ppt/slideLayouts/slideLayout{i}.xml": "presentationml.slideLayout" for i in (1, 2, 3)}}
    for n, (part, notes) in enumerate(made, 1):
        name = f"ppt/slides/slide{n}.xml"
        types[name] = "presentationml.slide"
        if notes:
            part.rels.append(("notesSlide", f"../notesSlides/notesSlide{n}.xml"))
            notes_name = f"ppt/notesSlides/notesSlide{n}.xml"
            types[notes_name] = "presentationml.notesSlide"
            lines = "".join(f'<a:p><a:r><a:rPr lang="en-US"/><a:t>{escape(clean(_plain(x)))}</a:t></a:r></a:p>' for x in notes.split("\n"))
            parts[notes_name] = f'{_XML}<p:notes {_NS}><p:cSld>' + _tree(
                '<p:sp><p:nvSpPr><p:cNvPr id="2" name="Slide"/><p:cNvSpPr><a:spLocks noGrp="1" noRot="1" noChangeAspect="1"/></p:cNvSpPr>'
                '<p:nvPr><p:ph type="sldImg"/></p:nvPr></p:nvSpPr><p:spPr/></p:sp>'
                '<p:sp><p:nvSpPr><p:cNvPr id="3" name="Notes"/><p:cNvSpPr><a:spLocks noGrp="1"/></p:cNvSpPr><p:nvPr><p:ph type="body" idx="1"/>'
                f'</p:nvPr></p:nvSpPr><p:spPr/><p:txBody><a:bodyPr/><a:lstStyle/>{lines}</p:txBody></p:sp>') + f"</p:cSld>{_INHERIT}</p:notes>"
            parts[f"ppt/notesSlides/_rels/notesSlide{n}.xml.rels"] = _rels(
                ("notesMaster", "../notesMasters/notesMaster1.xml"), ("slide", f"../slides/slide{n}.xml"))
        parts[name] = part.xml()
        parts[f"ppt/slides/_rels/slide{n}.xml.rels"] = _rels(*part.rels)
    ids = "".join(f'<p:sldId id="{255 + n}" r:id="rId{n + 2}"/>' for n in range(1, len(made) + 1))
    parts["ppt/presentation.xml"] = (
        f'{_XML}<p:presentation {_NS}><p:sldMasterIdLst><p:sldMasterId id="2147483648" r:id="rId1"/></p:sldMasterIdLst>'
        f'<p:notesMasterIdLst><p:notesMasterId r:id="rId2"/></p:notesMasterIdLst><p:sldIdLst>{ids}</p:sldIdLst>'
        f'<p:sldSz cx="{_W}" cy="{_H}"/><p:notesSz cx="6858000" cy="9144000"/></p:presentation>')
    parts["ppt/_rels/presentation.xml.rels"] = _rels(
        ("slideMaster", "slideMasters/slideMaster1.xml"), ("notesMaster", "notesMasters/notesMaster1.xml"),
        *(("slide", f"slides/slide{n}.xml") for n in range(1, len(made) + 1)), ("theme", "theme/theme1.xml"))
    parts["_rels/.rels"] = _rels(("officeDocument", "ppt/presentation.xml"))
    parts["[Content_Types].xml"] = _content_types(types)
    _save(path, parts)
    return warnings
