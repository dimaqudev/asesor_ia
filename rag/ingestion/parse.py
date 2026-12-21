"""Stage 2 of ingestion: originals -> canonical text with structure (sections, pages, line flags).

The parsed text is the coordinate system for everything downstream: chunks keep (start, end) offsets into
it and the golden set's evidence spans are resolved against it. Parsing is therefore versioned
(PARSE_VERSION) and kept separate from chunking, so chunking experiments never move the eval targets.

Run:  uv run python -m rag.ingestion.parse
"""
from __future__ import annotations

import json
import re
import warnings
from dataclasses import asdict, dataclass, field

from bs4 import BeautifulSoup, NavigableString, Tag, XMLParsedAsHTMLWarning
from pypdf import PdfReader

from common.paths import PARSED, RAW, raw_file

warnings.filterwarnings("ignore", category=XMLParsedAsHTMLWarning)

PARSE_VERSION = "p1"
SEC_FORMS = ("10-K", "10-Q", "20-F")  # Item-structured SEC filings (20-F: foreign private issuers)

BLOCK_TAGS = {"div", "p", "li", "tr", "table", "section", "article", "ul", "ol", "blockquote",
              "h1", "h2", "h3", "h4", "h5", "h6", "center", "body", "main", "header", "footer", "dl", "dt", "dd"}
HEADING_TAGS = {"h1": 1, "h2": 2, "h3": 3, "h4": 4}
ITEM_RE = re.compile(r"^item\s+(\d{1,2}[abc]?)\s*[\.:\-\u2014\u2013]?\s*(.*)$", re.I)
PART_RE = re.compile(r"^part\s+(i{1,3}|iv)\b\.?\s*(.*)$", re.I)
NOISE_RE = re.compile(r"^(\d{1,3}|table of contents|[^|]*form 10-[kq]\s*\|\s*\d+|page \d+( of \d+)?)$", re.I)


@dataclass
class Line:
    start: int
    end: int
    bold: bool = False
    in_table: bool = False
    heading_level: int = 0  # from <hN> or markdown '#'


@dataclass
class Section:
    level: int        # 1 = Item / top heading, 2 = sub-heading (e.g. a risk factor title)
    title: str
    start: int
    end: int = -1


@dataclass
class ParsedDoc:
    doc_id: str
    meta: dict
    text: str
    lines: list[Line]
    sections: list[Section] = field(default_factory=list)
    pages: list[tuple[int, int]] | None = None
    quality: dict = field(default_factory=dict)
    parse_version: str = PARSE_VERSION


# ---------------------------------------------------------------- line extraction
def _norm(s: str) -> str:
    return re.sub(r"\s+", " ", s.replace("\xa0", " ")).strip()


def _is_bold(tag: Tag, stop: Tag) -> bool:
    node = tag
    while node is not None and node is not stop.parent:
        if isinstance(node, Tag):
            if node.name in ("b", "strong"):
                return True
            style = (node.get("style") or "").replace(" ", "").lower()
            if "font-weight:700" in style or "font-weight:bold" in style or "font-weight:600" in style:
                return True
        node = node.parent
    return False


def _leaf_text_and_bold(el: Tag) -> tuple[str, bool]:
    total = bold = 0
    parts = []
    for s in el.find_all(string=True):
        if not isinstance(s, NavigableString) or not s.strip():
            if isinstance(s, NavigableString):
                parts.append(str(s))
            continue
        parts.append(str(s))
        n = len(s.strip())
        total += n
        if _is_bold(s.parent, el):
            bold += n
    return _norm("".join(parts)), total > 0 and bold / total >= 0.9


def _html_lines(soup: BeautifulSoup) -> list[tuple[str, dict]]:
    out: list[tuple[str, dict]] = []
    for el in soup.find_all(list(BLOCK_TAGS)):
        if el.name == "tr":
            if el.find_parent("tr"):
                continue
            cells = [_norm(td.get_text(" ")) for td in el.find_all(["td", "th"])]
            cells = [c for c in cells if c and c not in ("$", "%", ")")]
            if cells:
                out.append((" | ".join(cells), {"in_table": True}))
            continue
        if el.find_parent("tr") or el.name == "table":
            continue
        if any(isinstance(c, Tag) and c.name in BLOCK_TAGS for c in el.descendants):
            continue  # not a leaf block; its children will be visited
        text, bold = _leaf_text_and_bold(el)
        if text:
            out.append((text, {"bold": bold, "heading_level": HEADING_TAGS.get(el.name, 0)}))
    return out


def _assemble(raw_lines: list[tuple[str, dict]]) -> tuple[str, list[Line]]:
    text_parts, lines, pos = [], [], 0
    for txt, flags in raw_lines:
        if NOISE_RE.match(txt):
            continue
        lines.append(Line(start=pos, end=pos + len(txt), **flags))
        text_parts.append(txt)
        pos += len(txt) + 1
    return "\n".join(text_parts), lines


# ---------------------------------------------------------------- per-format parsers
def parse_sec_html(path, meta) -> ParsedDoc:
    soup = BeautifulSoup(path.read_text(encoding="utf-8", errors="ignore"), "lxml")
    for t in soup.find_all(["ix:header", "script", "style"]):
        t.decompose()
    for t in soup.find_all(style=re.compile(r"display:\s*none", re.I)):
        t.decompose()
    text, lines = _assemble(_html_lines(soup.body or soup))
    doc = ParsedDoc(meta["doc_id"], meta, text, lines)
    doc.sections = _sec_sections(doc)
    return doc


def _sec_sections(doc: ParsedDoc) -> list[Section]:
    """Item headings (outside tables) are level 1; short bold lines inside an Item are level 2."""
    sections: list[Section] = []
    part = ""
    seen_items: set[str] = set()
    for ln in doc.lines:
        if ln.in_table:
            continue
        s = doc.text[ln.start:ln.end]
        if len(s) < 120 and (m := PART_RE.match(s)):
            part = f"Part {m.group(1).upper()}"
            continue
        m = ITEM_RE.match(s)
        if m and len(s) < 150 and (ln.bold or s[:4].isupper() or ln.heading_level):
            key = f"{part}|{m.group(1).upper()}"
            if key in seen_items:   # repeated running headers
                continue
            seen_items.add(key)
            title = f"Item {m.group(1).upper()}. {m.group(2).strip(' .')}".strip()
            if doc.meta.get("doc_type") == "10-Q" and part:
                title = f"{part}, {title}"
            sections.append(Section(1, title, ln.start))
        elif ln.bold and 3 < len(s) < 400 and sections and not ITEM_RE.match(s):
            sections.append(Section(2, s, ln.start))
    return _close(sections, len(doc.text))


def parse_web_html(path, meta) -> ParsedDoc:
    soup = BeautifulSoup(path.read_text(encoding="utf-8", errors="ignore"), "lxml")
    for t in soup.find_all(["script", "style", "nav", "header", "footer", "aside", "form", "noscript", "svg"]):
        t.decompose()
    root = soup.find("main") or soup.find("article") or soup.body or soup
    text, lines = _assemble(_html_lines(root))
    doc = ParsedDoc(meta["doc_id"], meta, text, lines)
    doc.sections = _close([Section(min(ln.heading_level, 2), doc.text[ln.start:ln.end], ln.start)
                           for ln in lines if ln.heading_level], len(text))
    return doc


def parse_pdf(path, meta) -> ParsedDoc:
    reader = PdfReader(str(path))
    raw_lines: list[tuple[str, dict]] = []
    page_marks: list[int] = []  # index into raw_lines where each page starts
    for page in reader.pages:
        page_marks.append(len(raw_lines))
        for ln in (page.extract_text() or "").splitlines():
            if (t := _norm(ln)):
                raw_lines.append((t, {}))
    # assemble while tracking page boundaries
    text_parts, lines, pages, pos = [], [], [], 0
    marks = set(page_marks)
    page_start = 0
    for i, (txt, _flags) in enumerate(raw_lines):
        if i in marks and i:
            pages.append((page_start, pos))
            page_start = pos
        lines.append(Line(pos, pos + len(txt)))
        text_parts.append(txt)
        pos += len(txt) + 1
    pages.append((page_start, pos))
    text = "\n".join(text_parts)
    doc = ParsedDoc(meta["doc_id"], meta, text, lines, pages=pages)
    doc.sections = _close([Section(1, f"Page {i + 1}", s) for i, (s, _) in enumerate(pages)], len(text))
    return doc


def parse_markdown(path, meta) -> ParsedDoc:
    raw_lines = []
    for ln in path.read_text(encoding="utf-8").splitlines():
        if not ln.strip():
            continue
        m = re.match(r"^(#{1,6})\s+(.*)", ln)
        if m:
            raw_lines.append((m.group(2).strip(), {"heading_level": len(m.group(1)), "bold": True}))
        else:
            raw_lines.append((_norm(ln), {}))
    text, lines = _assemble(raw_lines)
    doc = ParsedDoc(meta["doc_id"], meta, text, lines)
    # H1 is the document title; H2 -> level 1, H3+ -> level 2
    doc.sections = _close([Section(1 if ln.heading_level == 2 else 2, text[ln.start:ln.end], ln.start)
                           for ln in lines if ln.heading_level >= 2], len(text))
    return doc


def _close(sections: list[Section], n: int) -> list[Section]:
    """A section ends where the next section of the same or a higher level (smaller number) starts."""
    for i, s in enumerate(sections):
        s.end = next((t.start for t in sections[i + 1:] if t.level <= s.level), n)
    return sections


# ---------------------------------------------------------------- quality gate
def quality(doc: ParsedDoc) -> dict:
    t = doc.text
    alnum = sum(c.isalnum() for c in t)
    q = {
        "chars": len(t),
        "lines": len(doc.lines),
        "sections_l1": sum(s.level == 1 for s in doc.sections),
        "sections_l2": sum(s.level == 2 for s in doc.sections),
        "alnum_ratio": round(alnum / max(len(t), 1), 3),
        "table_line_ratio": round(sum(ln.in_table for ln in doc.lines) / max(len(doc.lines), 1), 3),
    }
    issues = []
    if q["chars"] < 1500:
        issues.append("too_short")
    if q["alnum_ratio"] < 0.6:
        issues.append("low_alnum_ratio")
    if doc.meta.get("doc_type") in SEC_FORMS and q["sections_l1"] < 5:
        issues.append("missing_item_structure")
    q["issues"] = issues
    return q


def parse_document(meta: dict) -> ParsedDoc:
    path = raw_file(meta["raw_path"])
    if path.suffix == ".pdf":
        doc = parse_pdf(path, meta)
    elif path.suffix == ".md":
        doc = parse_markdown(path, meta)
    elif meta.get("doc_type") in SEC_FORMS:
        doc = parse_sec_html(path, meta)
    else:
        doc = parse_web_html(path, meta)
    doc.quality = quality(doc)
    return doc


def load_parsed(doc_id: str) -> ParsedDoc:
    d = json.loads((PARSED / f"{doc_id}.json").read_text(encoding="utf-8"))
    d["lines"] = [Line(*ln) for ln in d["lines"]]
    d["sections"] = [Section(**s) for s in d["sections"]]
    d["pages"] = [tuple(p) for p in d["pages"]] if d["pages"] else None
    return ParsedDoc(**d)


def load_all_parsed() -> list[ParsedDoc]:
    manifest = json.loads((PARSED / "manifest.json").read_text(encoding="utf-8"))
    return [load_parsed(d) for d in manifest["documents"]]


def main() -> None:
    manifest = json.loads((RAW / "manifest.json").read_text(encoding="utf-8"))
    PARSED.mkdir(parents=True, exist_ok=True)
    ids, blocked = [], []
    for meta in manifest["documents"]:
        doc = parse_document(meta)
        payload = asdict(doc)
        payload["lines"] = [[ln.start, ln.end, ln.bold, ln.in_table, ln.heading_level] for ln in doc.lines]
        (PARSED / f"{doc.doc_id}.json").write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        q = doc.quality
        flag = "  !! " + ",".join(q["issues"]) if q["issues"] else ""
        print(f"  {doc.doc_id:<28} {q['chars']:>8} chars  L1={q['sections_l1']:<3} L2={q['sections_l2']:<4}"
              f" tables={q['table_line_ratio']:.2f}{flag}")
        (blocked if q["issues"] else ids).append(doc.doc_id)
    (PARSED / "manifest.json").write_text(json.dumps(
        {"parse_version": PARSE_VERSION, "documents": ids, "blocked": blocked}, indent=2), encoding="utf-8")
    print(f"{len(ids)} parsed, {len(blocked)} blocked by quality gate")


if __name__ == "__main__":
    main()
