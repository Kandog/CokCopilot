"""Read Word, Excel and PowerPoint files as Markdown, with no extra dependencies.

Keeps the structure a reader needs: headings, bold/italic, links, nested and numbered lists, tables,
footnotes, sheets and slides (with speaker notes). Pictures become an ``[image: alt text]`` marker.
Elements are matched by local name, so both the usual and the "strict" Office XML namespaces work.
"""

from __future__ import annotations

import posixpath
import re
import zipfile
from collections.abc import Iterable, Iterator
from datetime import datetime, timedelta
from pathlib import Path
from urllib.parse import unquote
from xml.etree import ElementTree
from xml.etree.ElementTree import Element

# A small Office file can unpack to gigabytes (a "zip bomb"); real documents stay far below these.
MAX_PART_BYTES = 64 * 1024 * 1024
MAX_TOTAL_BYTES = 256 * 1024 * 1024
MAX_TEXT_CHARS = 10_000_000
MAX_COLUMNS = 200


# -- XML and package helpers -----------------------------------------------------------


def _tag(el: Element) -> str:
    return el.tag.rsplit("}", 1)[-1]


def _attr(el: Element | None, name: str, default: str = "") -> str:
    """An attribute without a namespace, or by local name in any namespace."""
    if el is None:
        return default
    if name in el.attrib:
        return el.attrib[name]
    return next((v for k, v in el.attrib.items() if k.endswith("}" + name)), default)


def _rel_id(el: Element | None, name: str = "id") -> str:
    """A relationship id: always namespaced, unlike a plain ``id`` on the same element."""
    return next((v for k, v in el.attrib.items() if k.endswith("}" + name)), "") if el is not None else ""


def _child(el: Element | None, *path: str) -> Element | None:
    for name in path:
        if el is None:
            return None
        el = next((c for c in el if _tag(c) == name), None)
    return el


def _all(el: Element | None, name: str) -> Iterator[Element]:
    return (e for e in el.iter() if _tag(e) == name) if el is not None else iter(())


def _kids(el: Element | None) -> Iterable[Element]:
    return () if el is None else el


def _int(value: str, default: int = 0) -> int:
    try:
        return int(value)
    except ValueError:
        return default


def _on(el: Element | None) -> bool:
    """An on/off property: present, unless its value says off."""
    return el is not None and _attr(el, "val", "1") not in ("0", "false", "off", "none")


class _Package:
    """The XML parts of an Office file and the relationships between them."""

    def __init__(self, z: zipfile.ZipFile):
        self.z = z
        self.names = set(z.namelist())
        self.read_bytes = 0

    def xml(self, name: str) -> Element | None:
        if name not in self.names:
            return None
        size = self.z.getinfo(name).file_size
        self.read_bytes += size
        if size > MAX_PART_BYTES or self.read_bytes > MAX_TOTAL_BYTES:
            raise ValueError("this document is too large to read")
        return ElementTree.fromstring(self.z.read(name))

    def rels(self, part: str) -> dict[str, tuple[str, str]]:
        """``{id: (type, target)}``; targets inside the file are full part names."""
        folder, name = posixpath.split(part)
        root = self.xml(posixpath.join(folder, "_rels", f"{name}.rels"))
        out = {}
        for r in _kids(root):
            target = r.get("Target") or ""
            if r.get("TargetMode") != "External":
                target = unquote(target)
                target = target.lstrip("/") if target.startswith("/") else posixpath.normpath(
                    posixpath.join(folder, target))
            out[r.get("Id") or ""] = ((r.get("Type") or "").rsplit("/", 1)[-1], target)
        return out

    def main(self, default: str) -> str:
        """The main part's name: not always the usual one (e.g. ``word/document2.xml``)."""
        name = _related(self.rels(""), "officeDocument")
        return name if name in self.names else default


def _related(rels: dict[str, tuple[str, str]], kind: str) -> str:
    return next((target for k, target in rels.values() if k == kind), "")


def _open(path: Path, main: str) -> tuple[zipfile.ZipFile, _Package, str]:
    if not zipfile.is_zipfile(path):
        with path.open("rb") as f:
            old = f.read(4) == b"\xd0\xcf\x11\xe0"
        raise ValueError("this file is password-protected or in an old Office format; save an unprotected copy "
                         "in the current format" if old else "this file is damaged or not an Office document")
    z = zipfile.ZipFile(path)
    pkg = _Package(z)
    try:
        name = pkg.main(main)
        if name not in pkg.names:
            raise ValueError("this file is damaged or not the kind of document its name says")
    except BaseException:
        z.close()
        raise
    return z, pkg, name


# -- Markdown helpers --------------------------------------------------------------------


def _cell(text: str) -> str:
    text = re.sub(r"\s*\n\s*", "<br>", text.strip())
    return text.replace("\t", " ").replace("|", "\\|")


def _table(rows: list[list[str]]) -> str:
    """A Markdown table; the first row is the header. Blank rows and columns are left out."""
    rows = [r for r in rows if any(c.strip() for c in r)]
    used = sorted({i for r in rows for i, c in enumerate(r) if c.strip()})
    extra, used = len(used) - MAX_COLUMNS, used[:MAX_COLUMNS]
    if not rows:
        return ""
    lines = ["| " + " | ".join(_cell(r[i]) if i < len(r) else "" for i in used) + " |" for r in rows]
    lines.insert(1, "|" + " --- |" * len(used))
    if extra > 0:
        lines.append(f"\n[... {extra} more columns left out]")
    return "\n".join(lines)


def _styled(runs: Iterable[tuple[str, bool, bool]]) -> str:
    """Text runs of ``(text, bold, italic)`` as Markdown; neighbours in the same style are joined."""
    merged: list[list] = []
    for text, bold, italic in runs:
        if not text.strip() and merged:
            merged[-1][0] += text  # blank runs don't break up a style
        elif merged and merged[-1][1:] == [bold, italic]:
            merged[-1][0] += text
        else:
            merged.append([text, bold, italic])
    out = []
    for text, bold, italic in merged:
        mark = "**" * bold + "*" * italic
        body = text.strip()
        if not mark or not body or "\n" in body:
            out.append(text)
            continue
        start = text.index(body[0])
        out.append(f"{text[:start]}{mark}{body}{mark}{text[start + len(body):]}")
    return "".join(out)


class _Blocks:
    """Collects Markdown blocks: list items stay together, other blocks get a blank line between them."""

    def __init__(self) -> None:
        self.parts: list[str] = []
        self.levels: list[int] = []  # the open list levels
        self.size = 0

    def add(self, text: str) -> None:
        self.levels = []
        self._push(text, "\n\n")

    def item(self, level: int, marker: str, text: str) -> None:
        together = bool(self.levels)
        while self.levels and self.levels[-1] >= level:
            self.levels.pop()
        indent = "    " * len(self.levels)
        self.levels.append(level)
        text = text.replace("\n", f"\n{indent}    ")
        self._push(f"{indent}{marker} {text}", "\n" if together else "\n\n")

    def _push(self, text: str, gap: str) -> None:
        if not text.strip() or self.size > MAX_TEXT_CHARS:
            return
        self.parts.append((gap if self.parts else "") + text)
        self.size += len(text)
        if self.size > MAX_TEXT_CHARS:
            self.parts.append("\n\n[... the rest of this document is too long to read]")

    def text(self) -> str:
        return "".join(self.parts)


# -- Word ----------------------------------------------------------------------------------


class _Word:
    def __init__(self, pkg: _Package, main: str):
        self.pkg = pkg
        self.rels = pkg.rels(main)
        self.document = pkg.xml(main)
        self.styles: dict[str, Element] = {}
        self.default_style = ""
        for s in self._part("styles", "word/styles.xml"):
            if _tag(s) == "style":
                self.styles[_attr(s, "styleId")] = s
                if _attr(s, "type") == "paragraph" and _attr(s, "default") in ("1", "true"):
                    self.default_style = _attr(s, "styleId")
        self._load_numbering()
        self.counters: dict[str, dict[int, int]] = {}
        self.started: set[str] = set()
        self.notes: list[tuple[str, str]] = []  # (kind, id), in the order they're referred to

    def _part(self, kind: str, default: str) -> Iterable[Element]:
        root = self.pkg.xml(_related(self.rels, kind) or default)
        return root if root is not None else ()

    def _load_numbering(self) -> None:
        self.nums: dict[str, tuple[str, dict[int, int]]] = {}  # numId -> (abstract id, restarts by level)
        self.formats: dict[str, dict[int, tuple[str, int]]] = {}  # abstract id -> level -> (format, start)
        for el in self._part("numbering", "word/numbering.xml"):
            if _tag(el) == "abstractNum":
                self.formats[_attr(el, "abstractNumId")] = {
                    _int(_attr(lvl, "ilvl")): (_attr(_child(lvl, "numFmt"), "val", "decimal"),
                                               _int(_attr(_child(lvl, "start"), "val"), 1))
                    for lvl in el if _tag(lvl) == "lvl"}
            elif _tag(el) == "num":
                restarts = {_int(_attr(o, "ilvl")): _int(_attr(_child(o, "startOverride"), "val"), 1)
                            for o in el if _tag(o) == "lvlOverride" and _child(o, "startOverride") is not None}
                self.nums[_attr(el, "numId")] = (_attr(_child(el, "abstractNumId"), "val"), restarts)

    def _style_chain(self, style_id: str) -> Iterator[Element]:
        seen = set()
        while style_id in self.styles and style_id not in seen:
            seen.add(style_id)
            style = self.styles[style_id]
            yield style
            style_id = _attr(_child(style, "basedOn"), "val")

    def _heading(self, ppr: Element | None, chain: list[Element]) -> int:
        """1-6 for a heading, else 0."""
        for props in [ppr, *(_child(s, "pPr") for s in chain)]:
            level = _child(props, "outlineLvl")
            if level is not None:
                n = _int(_attr(level, "val"), 9)
                return min(n + 1, 6) if n < 9 else 0
        for s in chain:
            name = _attr(_child(s, "name"), "val").lower()
            if name == "title":
                return 1
            if m := re.fullmatch(r"heading (\d)", name):
                return min(int(m.group(1)), 6) or 1
        return 0

    def _list(self, ppr: Element | None, chain: list[Element]) -> tuple[int, str] | None:
        """``(level, marker)`` for a list item."""
        num_id, level = "", None
        for props in [ppr, *(_child(s, "pPr") for s in chain)]:
            num = _child(props, "numPr")
            if num is None:
                continue
            if level is None and _child(num, "ilvl") is not None:
                level = _int(_attr(_child(num, "ilvl"), "val"))
            if _child(num, "numId") is not None:
                num_id = _attr(_child(num, "numId"), "val")
                break
        if num_id not in self.nums:  # includes "0": numbering turned off
            return None
        level = level or 0
        abstract, restarts = self.nums[num_id]
        fmt, start = self.formats.get(abstract, {}).get(level, ("bullet", 1))
        if fmt == "none":
            return None
        if fmt == "bullet":
            return level, "-"
        counts = self.counters.setdefault(abstract, {})
        if num_id not in self.started:
            self.started.add(num_id)
            for lvl, n in restarts.items():
                counts[lvl] = n - 1
        counts[level] = counts.get(level, start - 1) + 1
        for deeper in [k for k in counts if k > level]:
            del counts[deeper]
        return level, f"{counts[level]}."

    def _inline(self, el: Element, runs: list[tuple[str, bool, bool]], boxes: list[Element],
                bold: bool = False, italic: bool = False) -> None:
        for c in el:
            tag = _tag(c)
            if tag in ("pPr", "rPr", "del", "moveFrom", "Fallback", "instrText", "delText", "sdtPr"):
                continue  # properties, deleted text, and the old-format copy of a drawing
            if tag == "r":
                props = _child(c, "rPr")
                self._inline(c, runs, boxes, _on(_child(props, "b")), _on(_child(props, "i")))
            elif tag == "t":
                runs.append((c.text or "", bold, italic))
            elif tag == "tab":
                runs.append(("\t", bold, italic))
            elif tag in ("br", "cr"):
                if _attr(c, "type") not in ("page", "column"):
                    runs.append(("\n", bold, italic))
            elif tag == "noBreakHyphen":
                runs.append(("-", bold, italic))
            elif tag == "hyperlink":
                inner: list[tuple[str, bool, bool]] = []
                self._inline(c, inner, boxes)
                label = "".join(t for t, _, _ in inner)
                url = self.rels.get(_rel_id(c), ("", ""))[1]
                same = label.strip() in (url, url.removeprefix("mailto:"))
                runs.append((f"[{label.strip()}]({url})" if url and label.strip() and not same else label, False, False))
            elif tag in ("footnoteReference", "endnoteReference"):
                self.notes.append((tag.removesuffix("Reference"), _attr(c, "id")))
                runs.append((f"[^{len(self.notes)}]", False, False))
            elif tag in ("drawing", "pict", "object"):
                found = [e for e in c.iter() if _tag(e) == "txbxContent"]
                if found:
                    boxes.extend(found[:1] if len(found) == 1 else
                                 [b for b in found if not any(b is not o and b in list(o.iter()) for o in found)])
                elif any(_tag(e) in ("blip", "imagedata") for e in c.iter()):
                    alt = next((_attr(e, "descr") for e in c.iter() if _attr(e, "descr")), "")
                    runs.append((f"[image: {' '.join(alt.split())}]" if alt else "[image]", False, False))
                elif any(_tag(e) == "chart" for e in c.iter()):
                    runs.append(("[chart]", False, False))
            else:
                self._inline(c, runs, boxes, bold, italic)  # inserted text, content controls, equations, ...

    def _paragraph(self, p: Element, out: _Blocks) -> None:
        ppr = _child(p, "pPr")
        chain = list(self._style_chain(_attr(_child(ppr, "pStyle"), "val") or self.default_style))
        runs: list[tuple[str, bool, bool]] = []
        boxes: list[Element] = []
        self._inline(p, runs, boxes)
        plain = "".join(t for t, _, _ in runs).strip()
        if plain:
            heading = self._heading(ppr, chain)
            item = self._list(ppr, chain)
            if heading:
                out.add(f"{'#' * heading} {' '.join(plain.split())}")
            elif item:
                out.item(*item, _styled(runs).strip())
            else:
                out.add(_styled(runs).strip())
        for box in boxes:
            self._blocks(box, out)

    def _cell_text(self, cell: Element) -> str:
        inner = _Blocks()
        self._blocks(cell, inner)
        # Headings and tables can't sit inside a Markdown table: keep their text.
        text = re.sub(r"(?m)^#{1,6} (.*)$", r"**\1**", inner.text())
        text = re.sub(r"(?m)^\|(?: --- \|)+\n?", "", text)
        return re.sub(r"\n{2,}", "\n", text)

    def _grid(self, table: Element) -> list[list[Element | None]]:
        rows: list[list[Element | None]] = []
        for tr in _through(table, "tr"):
            row: list[Element | None] = []
            for tc in _through(tr, "tc"):
                props = _child(tc, "tcPr")
                merged = _child(props, "vMerge")
                covered = merged is not None and _attr(merged, "val", "continue") == "continue"
                row.append(None if covered else tc)
                span = _int(_attr(_child(props, "gridSpan"), "val"), 1)
                row.extend([None] * (min(span, MAX_COLUMNS) - 1))
            rows.append(row)
        return rows

    def _blocks(self, parent: Element, out: _Blocks) -> None:
        for el in parent:
            tag = _tag(el)
            if tag == "p":
                self._paragraph(el, out)
            elif tag == "tbl":
                rows = self._grid(el)
                cells = [c for r in rows for c in r if c is not None]
                if len(cells) == 1:  # a frame around some text, not a table
                    self._blocks(cells[0], out)
                else:
                    out.add(_table([[self._cell_text(c) if c is not None else "" for c in r] for r in rows]))
            elif tag not in ("sectPr", "tcPr", "sdtPr", "del", "moveFrom", "Fallback"):
                self._blocks(el, out)

    def markdown(self) -> str:
        out = _Blocks()
        body = _child(self.document, "body")
        if body is not None:
            self._blocks(body, out)
        parts: dict[str, dict[str, Element]] = {}
        i = 0
        while i < len(self.notes):  # a note may itself refer to another
            kind, note_id = self.notes[i]
            i += 1
            if kind not in parts:
                parts[kind] = {_attr(n, "id"): n for n in self._part(f"{kind}s", f"word/{kind}s.xml")}
            if note_id in parts[kind]:
                note = _Blocks()
                self._blocks(parts[kind][note_id], note)
                out.add(f"[^{i}]: " + " ".join(note.text().split()))
        return out.text()


def _through(el: Element, name: str) -> Iterator[Element]:
    """Direct children called ``name``, looking through wrappers such as content controls."""
    for c in el:
        if _tag(c) == name:
            yield c
        elif _tag(c) in ("sdt", "sdtContent", "customXml", "ins"):
            yield from _through(c, name)


def docx_markdown(path: Path) -> str:
    z, pkg, main = _open(path, "word/document.xml")
    with z:
        return _Word(pkg, main).markdown()


# -- Excel ---------------------------------------------------------------------------------

_DATE, _TIME, _DATETIME, _PERCENT, _PLAIN = "date", "time", "datetime", "percent", ""
_BUILTIN_FORMATS = {9: "0%", 10: "0.00%", 14: "m/d/yy", 15: "d-mmm-yy", 16: "d-mmm", 17: "mmm-yy", 18: "h:mm AM/PM",
                    19: "h:mm:ss AM/PM", 20: "h:mm", 21: "h:mm:ss", 22: "m/d/yy h:mm", 45: "mm:ss", 46: "[h]:mm:ss",
                    47: "mmss.0", **dict.fromkeys((*range(27, 32), 36, *range(50, 59)), "yyyy/m/d")}


def _format_kind(code: str) -> str:
    code = code.split(";")[0]
    if re.search(r"\[(h+|m+|s+)\]", code, re.I):
        return "elapsed"
    code = re.sub(r'"[^"]*"|\\.|_.|\*.|\[[^\]]*\]', "", code).lower()
    if "%" in code:
        return _PERCENT
    if "general" in code:
        return _PLAIN
    code = code.replace("am/pm", "h").replace("a/p", "h")
    day, clock = bool(re.search(r"[dy]", code)), bool(re.search(r"[hs]", code))
    if day or ("m" in code and not clock):
        return _DATETIME if clock else _DATE
    if clock:
        return _TIME
    return code if re.fullmatch(r"0{2,}", code) else _PLAIN  # e.g. 00000: a code with leading zeros


def _number(raw: str, kind: str, epoch: datetime) -> str:
    try:
        n = float(raw)
        if kind == "elapsed":
            s = round(n * 86400)
            return f"{s // 3600}:{s // 60 % 60:02d}:{s % 60:02d}"
        if kind in (_DATE, _TIME, _DATETIME):
            if epoch.year == 1899 and 0 < n < 60 and kind != _TIME:
                n += 1  # Excel counts a 29 February 1900 that never was
            t = epoch + timedelta(seconds=round(n * 86400))
            if kind == _TIME:
                return t.strftime("%H:%M:%S")
            return t.strftime("%Y-%m-%d" if kind == _DATE and t.time() == datetime.min.time() else "%Y-%m-%d %H:%M:%S")
        if kind == _PERCENT:
            return f"{n * 100:.10g}%"
        if kind and n == int(n):
            return str(int(n)).zfill(len(kind))
        return str(int(n)) if n == int(n) and abs(n) < 1e15 else f"{n:.15g}"
    except (ValueError, OverflowError):
        return raw


def _rich_text(el: Element | None) -> str:
    """The text of a shared or inline string, without phonetic guides."""
    if el is None:
        return ""
    return "".join((c.text or "") if _tag(c) == "t" else _rich_text(c) for c in el if _tag(c) in ("t", "r"))


def _column(ref: str) -> int:
    n = 0
    for ch in ref:
        if not ch.isalpha():
            break
        n = n * 26 + ord(ch.upper()) - 64
    return n - 1


def xlsx_markdown(path: Path) -> str:
    z, pkg, main = _open(path, "xl/workbook.xml")
    with z:
        book = pkg.xml(main)
        rels = pkg.rels(main)
        shared_root = pkg.xml(_related(rels, "sharedStrings"))
        shared = [_rich_text(si) for si in shared_root] if shared_root is not None else []
        styles = pkg.xml(_related(rels, "styles"))
        codes = dict(_BUILTIN_FORMATS)
        codes.update({_int(_attr(f, "numFmtId")): _attr(f, "formatCode") for f in _all(_child(styles, "numFmts"), "numFmt")})
        kinds = [_format_kind(codes.get(_int(_attr(x, "numFmtId")), "")) for x in _all(_child(styles, "cellXfs"), "xf")]
        mac_dates = _attr(_child(book, "workbookPr"), "date1904") in ("1", "true")
        epoch = datetime(1904, 1, 1) if mac_dates else datetime(1899, 12, 30)

        out = _Blocks()
        for sheet in _kids(_child(book, "sheets")):
            kind, target = rels.get(_rel_id(sheet), ("", ""))
            hidden = " (hidden)" if _attr(sheet, "state") in ("hidden", "veryHidden") else ""
            out.add(f"## Sheet: {_attr(sheet, 'name')}{hidden}")
            if kind != "worksheet":
                out.add("[chart]")
                continue
            rows: list[list[str]] = []
            size, cut = out.size, False
            for row in _kids(_child(pkg.xml(target), "sheetData")):
                values: list[str] = []
                for cell in row:
                    if _tag(cell) != "c":
                        continue
                    col = _column(_attr(cell, "r")) if _attr(cell, "r") else len(values)
                    if not 0 <= col < 16384:
                        continue
                    text = _cell_value(cell, shared, kinds, epoch)
                    if text:
                        values.extend([""] * (col - len(values)))
                        values[col:] = [text]
                        size += len(text)
                size += 4 * len(values)
                if size > MAX_TEXT_CHARS:
                    cut = True
                    break
                if values:
                    rows.append(values)
            out.add(_table(rows) or "(empty sheet)")
            if cut:
                out.add("[... the rest of this workbook is too long to read]")
                break
        return out.text()


def _cell_value(cell: Element, shared: list[str], kinds: list[str], epoch: datetime) -> str:
    kind = _attr(cell, "t")
    if kind == "inlineStr":
        return _rich_text(_child(cell, "is"))
    value = _child(cell, "v")
    raw = (value.text or "") if value is not None else ""
    if not raw:
        formula = _child(cell, "f")
        return f"={formula.text}" if value is None and formula is not None and formula.text else ""
    if kind == "s":
        i = _int(raw, -1)
        return shared[i] if 0 <= i < len(shared) else ""
    if kind == "b":
        return "TRUE" if raw == "1" else "FALSE"
    if kind in ("str", "e", "d"):
        return raw
    style = _int(_attr(cell, "s"))
    return _number(raw, kinds[style] if style < len(kinds) else _PLAIN, epoch)


# -- PowerPoint ----------------------------------------------------------------------------


def _slide_text(p: Element, rels: dict[str, tuple[str, str]]) -> str:
    runs = []
    for c in p:
        tag = _tag(c)
        if tag in ("r", "fld"):
            props = _child(c, "rPr")
            text = "".join(t.text or "" for t in c if _tag(t) == "t")
            url = rels.get(_rel_id(_child(props, "hlinkClick")), ("", ""))
            if url[0] == "hyperlink" and text.strip() and text.strip() != url[1]:
                runs.append((f"[{text.strip()}]({url[1]})", False, False))
            else:
                runs.append((text, _attr(props, "b") in ("1", "true"), _attr(props, "i") in ("1", "true")))
        elif tag == "br":
            runs.append(("\n", False, False))
        elif tag not in ("pPr", "endParaRPr"):
            runs.append(("".join(t.text or "" for t in _all(c, "t")), False, False))  # equations
    return _styled(runs).strip()


def _placeholder(shape: Element) -> str | None:
    """The placeholder type ("body" if unnamed), or None for an ordinary shape."""
    ph = next(_all(next((c for c in shape if _tag(c).startswith("nv")), None), "ph"), None)
    return None if ph is None else _attr(ph, "type", "body")


def _shapes(tree: Element | None) -> Iterator[Element]:
    for el in _kids(tree):
        tag = _tag(el)
        if tag in ("sp", "pic", "graphicFrame"):
            yield el
        elif tag in ("grpSp", "AlternateContent", "Choice"):
            yield from _shapes(el)


def _add_text(body: Element, bullets: bool, rels: dict[str, tuple[str, str]], out: _Blocks) -> None:
    counts: dict[int, int] = {}
    for p in body:
        if _tag(p) != "p":
            continue
        text = _slide_text(p, rels)
        if not text:
            continue
        props = _child(p, "pPr")
        level = _int(_attr(props, "lvl"))
        numbered = _child(props, "buAutoNum")
        for deeper in [k for k in counts if k > level]:
            del counts[deeper]
        if numbered is not None:
            counts[level] = counts.get(level, _int(_attr(numbered, "startAt"), 1) - 1) + 1
            out.item(level, f"{counts[level]}.", text)
            continue
        counts.pop(level, None)
        marked = _child(props, "buChar") is not None or _child(props, "buBlip") is not None
        if marked or (bullets and _child(props, "buNone") is None):
            out.item(level, "-", text)
        else:
            out.add(text)


def _add_shape(shape: Element, rels: dict[str, tuple[str, str]], out: _Blocks) -> None:
    out.levels = []  # each shape starts its own list
    tag = _tag(shape)
    if tag == "pic":
        alt = next((_attr(e, "descr") for e in _all(shape, "cNvPr")), "")
        out.add(f"[image: {' '.join(alt.split())}]" if alt else "[image]")
    elif tag == "graphicFrame":
        table = next(_all(shape, "tbl"), None)
        if table is not None:
            out.add(_table([["\n".join(filter(None, (_slide_text(p, rels) for p in _all(tc, "p"))))
                             for tc in tr if _tag(tc) == "tc"] for tr in table if _tag(tr) == "tr"]))
        elif next(_all(shape, "chart"), None) is not None:
            out.add("[chart]")
        elif next(_all(shape, "relIds"), None) is not None:
            out.add("[diagram]")
    elif (body := _child(shape, "txBody")) is not None:
        _add_text(body, _placeholder(shape) in ("body", "obj"), rels, out)


def pptx_markdown(path: Path) -> str:
    z, pkg, main = _open(path, "ppt/presentation.xml")
    with z:
        rels = pkg.rels(main)
        out = _Blocks()
        for number, ref in enumerate(_kids(_child(pkg.xml(main), "sldIdLst")), 1):
            part = rels.get(_rel_id(ref), ("", ""))[1]
            slide = pkg.xml(part)
            if slide is None:
                continue
            slide_rels = pkg.rels(part)
            shapes = list(_shapes(_child(slide, "cSld", "spTree")))
            title = next((s for s in shapes if _placeholder(s) in ("title", "ctrTitle")), None)
            name = " ".join("".join(t.text or "" if _tag(t) == "t" else " " for t in _child(title, "txBody").iter()
                                    if _tag(t) in ("t", "br", "p")).split()) if _child(title, "txBody") is not None else ""
            hidden = " (hidden)" if _attr(slide, "show") in ("0", "false") else ""
            out.add(f"## Slide {number}{hidden}" + (f": {name}" if name else ""))
            for s in shapes:
                if s is not title and _placeholder(s) not in ("sldNum", "dt", "ftr", "hdr"):
                    _add_shape(s, slide_rels, out)
            notes_part = _related(slide_rels, "notesSlide")
            notes = _Blocks()
            for s in _shapes(_child(pkg.xml(notes_part), "cSld", "spTree")):
                if _placeholder(s) == "body" and _child(s, "txBody") is not None:
                    _add_text(_child(s, "txBody"), False, {}, notes)
            if notes.text():
                out.add(f"**Speaker notes:** {notes.text()}")
        return out.text()


# -- RTF -------------------------------------------------------------------------------------

_RTF = re.compile(rb"\\([a-zA-Z]{1,32})(-?\d{1,10})? ?|\\'([0-9a-fA-F]{2})|\\([^a-zA-Z])|([{}])|[\r\n]+|([^\\{}\r\n]+)")
_RTF_SKIP = {b"fonttbl", b"colortbl", b"stylesheet", b"info", b"pict", b"object", b"header", b"footer", b"headerl",
             b"headerr", b"headerf", b"footerl", b"footerr", b"footerf", b"generator", b"listtable",
             b"listoverridetable", b"themedata", b"datastore", b"fldinst", b"xmlnstbl", b"rsidtbl", b"filetbl"}
_RTF_TEXT = {b"par": "\n\n", b"line": "\n", b"tab": "\t", b"cell": "\t", b"row": "\n", b"sect": "\n\n",
             b"emdash": "—", b"endash": "–", b"bullet": "•", b"lquote": "‘", b"rquote": "’",
             b"ldblquote": "“", b"rdblquote": "”"}


def rtf_text(path: Path) -> str:
    """The plain text of an RTF file (its formatting is not kept)."""
    data = path.read_bytes()
    if not data.lstrip().startswith(b"{\\rtf"):
        raise ValueError("this file is damaged or not an RTF document")
    out: list[str] = []
    pending = bytearray()  # \'xx bytes: a character may take two
    encoding = "cp1252"
    skip, uc = False, 1  # uc: how many fallback characters follow a \u
    stack: list[tuple[bool, int]] = []
    drop = 0

    def flush() -> None:
        if pending:
            out.append(pending.decode(encoding, errors="replace"))
            pending.clear()

    for m in _RTF.finditer(data):
        word, arg, hexa, symbol, brace, text = m.groups()
        if hexa:
            if drop:
                drop -= 1
            elif not skip:
                pending.append(int(hexa, 16))
            continue
        if text is not None:
            if drop:
                text, drop = text[drop:], max(0, drop - len(text))
            if not skip:
                pending.extend(text)
            continue
        if brace or word or symbol:
            flush()
        if brace == b"{":
            stack.append((skip, uc))
        elif brace:
            skip, uc = stack.pop() if stack else (False, 1)
            drop = 0
        elif symbol == b"*":
            skip = True
        elif symbol and not skip:
            out.append({b"~": "\u00a0", b"_": "-", b"-": "", b"\n": "\n\n", b"\r": "\n\n"}.get(symbol)
                       if symbol in (b"~", b"_", b"-", b"\n", b"\r")
                       else symbol.decode("latin-1") if symbol in (b"\\", b"{", b"}") else "")
        elif word == b"bin":
            raise ValueError("this RTF file has binary data in it; save it as .docx")
        elif word in _RTF_SKIP:
            skip = True
        elif word == b"ansicpg":
            try:
                "".encode(f"cp{int(arg or 1252)}")
                encoding = f"cp{int(arg or 1252)}"
            except LookupError:
                pass
        elif word == b"uc":
            uc = int(arg or 1)
        elif word == b"u" and arg:
            if not skip:
                out.append(chr(int(arg) & 0xFFFF))
            drop = uc
        elif word in _RTF_TEXT and not skip:
            out.append(_RTF_TEXT[word])
    flush()
    joined = "".join(out).encode("utf-16", "surrogatepass").decode("utf-16", errors="replace")
    return re.sub(r"\n{3,}", "\n\n", joined).strip()
