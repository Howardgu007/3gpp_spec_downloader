"""Read numbered clauses from the main body of a Word document."""

import re
from dataclasses import dataclass
from io import BytesIO
from pathlib import Path
from xml.etree import ElementTree
from zipfile import ZipFile


W = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
CLAUSE_PATTERN = r"[0-9]+[A-Z]?(?:\.[0-9]+[A-Z]?)*"
CLAUSE_ID = re.compile(CLAUSE_PATTERN, re.IGNORECASE)
NUMBERED_HEADING = re.compile(rf"({CLAUSE_PATTERN})\s+(\S.*)", re.IGNORECASE)
HEADING = re.compile(r"heading\s*[1-9]", re.IGNORECASE)
MAX_XML_BYTES = 64 * 1024 * 1024


@dataclass(frozen=True)
class Clause:
    number: str
    title: str
    text: str


def read_xml(archive: ZipFile, part: str) -> ElementTree.Element:
    with archive.open(part) as source:
        data = source.read(MAX_XML_BYTES + 1)
    if len(data) > MAX_XML_BYTES:
        raise ValueError(f"Word XML part exceeds the size limit: {part}")
    return ElementTree.fromstring(data)


def heading_styles(archive: ZipFile) -> set[str]:
    if "word/styles.xml" not in archive.namelist():
        return set()
    headings = set()
    for style in read_xml(archive, "word/styles.xml").findall(W + "style"):
        style_id = style.get(W + "styleId")
        if not style_id or style.get(W + "type") != "paragraph":
            continue
        name = style.find(W + "name")
        label = name.get(W + "val", "") if name is not None else ""
        level = style.find(f"{W}pPr/{W}outlineLvl")
        if HEADING.fullmatch(label) or is_outline_heading(level):
            headings.add(style_id)
    return headings


def is_outline_heading(level: ElementTree.Element | None) -> bool:
    return level is not None and level.get(W + "val", "") in {
        "0", "1", "2", "3", "4", "5", "6", "7", "8",
    }


def paragraph_text(paragraph: ElementTree.Element) -> str:
    parts = []
    for node in paragraph.iter():
        if node.tag == W + "t":
            parts.append(node.text or "")
        elif node.tag in (W + "tab", W + "br", W + "cr"):
            parts.append(" ")
    return " ".join("".join(parts).split())


def is_heading(paragraph: ElementTree.Element, styles: set[str]) -> bool:
    if is_outline_heading(paragraph.find(f"{W}pPr/{W}outlineLvl")):
        return True
    style = paragraph.find(f"{W}pPr/{W}pStyle")
    style_id = style.get(W + "val", "") if style is not None else ""
    return style_id in styles or HEADING.fullmatch(style_id) is not None


def table_lines(table: ElementTree.Element) -> list[str]:
    lines = []
    for row in table.findall(W + "tr"):
        cells = []
        for cell in row.findall(W + "tc"):
            cells.append(" ".join(filter(None, map(paragraph_text, cell.findall(W + "p")))))
        if any(cells):
            lines.append(" | ".join(cells))
    return lines


def parse_docx(path: Path, *, content: bytes | None = None) -> list[Clause]:
    with ZipFile(path if content is None else BytesIO(content)) as archive:
        styles = heading_styles(archive)
        body = read_xml(archive, "word/document.xml").find(W + "body")
    if body is None:
        raise ValueError(f"Word document has no main body: {path.name}")

    clauses = []
    current = None
    content = []
    for block in body:
        if block.tag == W + "p":
            text = paragraph_text(block)
            if is_heading(block, styles):
                if not text:
                    continue
                if current and content:
                    clauses.append(Clause(*current, "\n".join(content)))
                match = NUMBERED_HEADING.fullmatch(text)
                current = match.groups() if match else None
                content = []
            elif current and text:
                content.append(text)
        elif current and block.tag == W + "tbl":
            content.extend(table_lines(block))
    if current and content:
        clauses.append(Clause(*current, "\n".join(content)))
    if not clauses:
        raise ValueError(f"No explicit numbered Word clauses with body text: {path.name}")
    return clauses
