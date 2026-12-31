"""Excel and PowerPoint files made from Markdown or CSV, and Cowork's tools for them."""

import asyncio
import re
import zipfile
from xml.etree import ElementTree

import pytest

from cokcopilot import cowork, office_writer
from cokcopilot.docx_writer import write_docx
from cokcopilot.office_writer import write_pptx, write_xlsx
from cokcopilot.parsers import extract_document_text


def _parts(path):
    """Every part, checked to be well-formed, with every relationship pointing at something."""
    with zipfile.ZipFile(path) as z:
        parts = {n: z.read(n).decode() for n in z.namelist()}
    for name, xml in parts.items():
        ElementTree.fromstring(xml)
        if name.endswith(".rels"):
            base = name.replace("_rels/", "").rsplit("/", 1)[0] if name.count("/") > 1 else ""
            for target in re.findall(r'Target="([^"]+)"/>', xml):
                folder = base
                while target.startswith("../"):
                    folder, target = folder.rpartition("/")[0], target[3:]
                assert f"{folder}/{target}".lstrip("/") in parts, (name, target)
    return parts


def test_xlsx_sheets_and_values(tmp_path):
    p = tmp_path / "a.xlsx"
    warnings = write_xlsx(p, "# Budget\n\n## Fees\n| Item | Price | Rate | Due | Code |\n|---|---|---|---|---|\n"
                             "| A \\| B\x07 | $1,200.50 | 12.5% | 2026-03-01 | 00042 |\n| - | - | - | - | - |\n"
                             "| All | =SUM(B2:B3) | =TODAY() | TRUE | 4111111111111111 |\n\n## fees\n| x |\n|---|\n| =Fees!B2 |\n")
    assert warnings == []
    parts = _parts(p)
    sheet = parts["xl/worksheets/sheet1.xml"]
    assert "<v>1200.50</v>" in sheet and "<v>0.125</v>" in sheet and 't="b"><v>1</v>' in sheet
    assert re.search(r'<c r="B4" s="\d+"><f>SUM\(B2:B3\)</f>', sheet) and re.search(r'<c r="C4" s="\d+"><f>TODAY', sheet)
    assert re.findall(r'<sheet name="([^"]+)"', parts["xl/workbook.xml"]) == ["Fees", "fees (2)"]
    assert extract_document_text(p).startswith(
        "## Sheet: Fees\n\n| Item | Price | Rate | Due | Code |\n| --- | --- | --- | --- | --- |\n"
        "| A \\| B | 1200.5 | 12.5% | 2026-03-01 | 00042 |\n| - | - | - | - | - |\n"
        "| All | =SUM(B2:B3) | =TODAY() | TRUE | 4111111111111111 |")


def test_xlsx_from_csv(tmp_path):
    p = tmp_path / "a.xlsx"
    write_xlsx(p, 'Name,Amount\r\n"Smith, J",10\r\n')
    assert extract_document_text(p) == "## Sheet: Sheet1\n\n| Name | Amount |\n| --- | --- |\n| Smith, J | 10 |"


@pytest.mark.parametrize("text, stored", [
    ("=SUM(A1:B2)*2", "SUM(A1:B2)*2"), ('=IF(A1>=2,"a; b","")', 'IF(A1>=2,"a; b","")'), ("='My sheet'!A1+1", "'My sheet'!A1+1"),
    ('=TEXTJOIN(",",TRUE,A1:A2)', '_xlfn.TEXTJOIN(",",TRUE,A1:A2)'), ("=-A1", "-A1"),
    ("=SUM(A1", None), ("=SUM(A1;B1)", None), ("=Other!A1", None), ("=A1+", None), ("== title ==", None), ("=not a formula", None),
    ('=WEBSERVICE("http://x.test")', None), ('=HYPERLINK("http://x.test","a")', None), ("=cmd|'/c calc'!A0", None),
])
def test_formulas_are_checked(text, stored):
    assert office_writer._formula(text, {"my sheet"}) == stored


def test_pptx_slides(tmp_path):
    p = tmp_path / "a.pptx"
    warnings = write_pptx(p, "# Launch\nCity\n\n## Goals\n- Be **fast** & [here](https://x.test/?a=1&b=2)\n    - Sub\n1. First\n2. Next\n\n"
                             "Notes: Say hello\n\n## Fees\n| T | C |\n|---|---|\n| - | - |\n| a | $1 |\n")
    assert warnings == []
    _parts(p)
    assert extract_document_text(p) == (
        "## Slide 1: Launch\n\nCity\n\n## Slide 2: Goals\n\n- Be **fast** & [here](https://x.test/?a=1&b=2)\n    - Sub\n1. First\n"
        "2. Next\n\n**Speaker notes:** Say hello\n\n## Slide 3: Fees\n\n| **T** | **C** |\n| --- | --- |\n| - | - |\n| a | $1 |")


def test_rows_of_dashes_are_kept(tmp_path):
    table = "| a | b |\n|---|---|\n| - | - |\n| - | - |\n| c | d |"
    for name, write in (("a.docx", write_docx), ("a.xlsx", write_xlsx), ("a.pptx", write_pptx)):
        write(tmp_path / name, f"## One\n\n{table}\n\n## Two\n\n{table}")
        assert extract_document_text(tmp_path / name).count("| - | - |") == 4, name


def test_pptx_long_content_continues_without_losing_any(tmp_path):
    p = tmp_path / "a.pptx"
    points = "".join(f"- Point p{i}. {'word ' * 25}\n" for i in range(20))
    rows = "".join(f"| r{i}. | text |\n" for i in range(40))
    warnings = write_pptx(p, f"## Points\n{points}\n## Rows\n| h | t |\n|---|---|\n{rows}")
    text = extract_document_text(p)
    assert len(warnings) == 2 and "Points (continued)" in text and "Rows (continued)" in text
    assert all(text.count(f"p{i}. ") == 1 for i in range(20)) and all(text.count(f"r{i}. ") == 1 for i in range(40))
    with pytest.raises(ValueError):
        write_pptx(p, "\n")


def test_cowork_writes_and_converts(tmp_path):
    store = cowork.CoworkStore(tmp_path)
    write_docx(tmp_path / "g.docx", "# Guide\n\n| a | b |\n|---|---|\n| 1 | 2 |")
    store.add_file("t1", "g.docx", (tmp_path / "g.docx").read_bytes())

    async def go():
        async def run(name, **args):
            return await cowork.run_builtin(None, None, store, cowork.CoworkTask("g", id="t1"), name, args)

        text, err = await run("write_file", path="out/a.xlsx", content="## S\n| a |\n|---|\n| =SUM(A1 |")
        assert not err and text.startswith("Saved out/a.xlsx") and "S!A2" in text
        assert (await run("write_file", path="a.pptx", content="## x", append=True))[1]
        assert (await run("write_file", path="a.pptx", content=""))[1]
        await run("write_file", path="deck.md", content="## One\n- a\n")
        await run("write_file", path="deck.md", content="## Two\n- b\n", append=True)
        assert not (await run("convert_file", source="deck.md", path="out/deck.pptx"))[1]
        assert "Slide 2: Two" in (await run("read_file", path="out/deck.pptx"))[0]
        assert not (await run("convert_file", source="inputs/g.docx", path="out/g.md"))[1]
        assert "# Guide" in (store.workspace("t1") / "out/g.md").read_text()
        for bad in ({"source": "none.md", "path": "a.docx"}, {"source": "deck.md", "path": "deck.md"}, {"source": "deck.md", "path": "a.exe"},
                    {"source": "deck.md", "path": "../a.md"}):
            assert (await run("convert_file", **bad))[1]

    asyncio.run(go())
