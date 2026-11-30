"""Sandboxed in-memory OOXML (DOCX, XLSX, PPTX) parsers for `doc_render`."""

from __future__ import annotations

import re
import xml.etree.ElementTree as ET
from pathlib import PurePosixPath

from .parser_core import (
    MAX_PPTX_SLIDES,
    MAX_XLSX_COLS,
    MAX_XLSX_ROWS_PER_SHEET,
    MAX_XLSX_SHARED_STRINGS,
    MAX_XLSX_SHEETS,
    DocumentParseError,
    ParsedDocument,
    _check_deadline,
    _clean_extracted_text,
    _excerpt_text,
    _parse_xml_safe,
    _SafeZipArchive,
)

_SLIDE_XML_RE = re.compile(r"^ppt/slides/slide(\d+)\.xml$")
_WORKSHEET_XML_RE = re.compile(r"^xl/worksheets/sheet(\d+)\.xml$")
_CELL_REF_COL_RE = re.compile(r"^([A-Za-z]{1,3})\d+$")

_NS_W = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
_NS_A = "http://schemas.openxmlformats.org/drawingml/2006/main"
_NS_R = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
_NS_SS = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"


def _extract_docx_paragraph(elem: ET.Element) -> str:
    parts: list[str] = []
    t_tag = f"{{{_NS_W}}}t"
    tab_tag = f"{{{_NS_W}}}tab"
    br_tag = f"{{{_NS_W}}}br"
    cr_tag = f"{{{_NS_W}}}cr"
    for node in elem.iter():
        if node.tag == t_tag and node.text:
            parts.append(node.text)
        elif node.tag == tab_tag:
            parts.append("\t")
        elif node.tag in {br_tag, cr_tag}:
            parts.append("\n")
    return "".join(parts).strip()


def _parse_docx(
    raw: bytes,
    *,
    max_chars: int,
    deadline: float | None = None,
) -> ParsedDocument:
    extract_cap = max(max_chars * 4, 64_000)
    lines: list[str] = []
    collected = 0
    truncated_early = False

    def _add_line(line: str) -> bool:
        nonlocal collected, truncated_early
        if not line:
            return True
        lines.append(line)
        collected += len(line) + 1
        if collected >= extract_cap:
            truncated_early = True
            return False
        return True

    with _SafeZipArchive(raw, deadline=deadline) as zf:
        if not zf.has("word/document.xml"):
            raise DocumentParseError("invalid_document", "missing word/document.xml")
        doc_root = _parse_xml_safe(zf.read_entry("word/document.xml"), deadline=deadline)
        body = doc_root.find(f"{{{_NS_W}}}body")
        container = body if body is not None else doc_root
        p_tag = f"{{{_NS_W}}}p"
        tbl_tag = f"{{{_NS_W}}}tbl"
        tr_tag = f"{{{_NS_W}}}tr"
        tc_tag = f"{{{_NS_W}}}tc"

        for child in container:
            _check_deadline(deadline)
            if child.tag == p_tag:
                if not _add_line(_extract_docx_paragraph(child)):
                    break
            elif child.tag == tbl_tag:
                for row in child.findall(tr_tag):
                    _check_deadline(deadline)
                    cells = []
                    for cell in row.findall(tc_tag):
                        cell_lines = [
                            text
                            for p in cell.findall(p_tag)
                            if (text := _extract_docx_paragraph(p))
                        ]
                        cells.append(" ".join(cell_lines))
                    if any(cells) and not _add_line(" | ".join(cells)):
                        break
                if truncated_early:
                    break

        if not truncated_early:
            for extra_name in ("word/header1.xml", "word/footer1.xml", "word/footnotes.xml"):
                if zf.has(extra_name):
                    extra_root = _parse_xml_safe(zf.read_entry(extra_name), deadline=deadline)
                    for p in extra_root.iter(p_tag):
                        if not _add_line(_extract_docx_paragraph(p)):
                            break
                    if truncated_early:
                        break

    cleaned = _clean_extracted_text("\n".join(lines))
    excerpt, excerpt_truncated = _excerpt_text(cleaned, max_chars)
    return ParsedDocument(
        content=excerpt,
        char_count=len(excerpt),
        byte_size=len(raw),
        encoding="utf-8",
        format="docx",
        truncated=truncated_early or excerpt_truncated,
        pages=None,
    )


def _col_letters_to_index(letters: str) -> int:
    idx = 0
    for ch in letters.upper():
        idx = idx * 26 + (ord(ch) - ord("A") + 1)
    return idx - 1


def _resolve_ooxml_target(base_dir: str, target: str) -> str:
    clean_target = target.replace("\\", "/").lstrip("/")
    if target.startswith("/"):
        parts = PurePosixPath(clean_target).parts
    else:
        parts = PurePosixPath(base_dir, clean_target).parts
    resolved: list[str] = []
    for part in parts:
        if part in {"", "."}:
            continue
        if part == "..":
            if not resolved:
                raise DocumentParseError("invalid_document", "ooxml relationship traversal")
            resolved.pop()
        else:
            resolved.append(part)
    return "/".join(resolved)


def _extract_xlsx_cell_value(
    c_el: ET.Element,
    shared_strings: list[str],
    *,
    v_tag: str,
    is_tag: str,
    t_tag: str,
) -> str:
    ctype = c_el.attrib.get("t", "")
    val = ""
    if ctype == "s":
        v_el = c_el.find(v_tag)
        if v_el is not None and v_el.text and v_el.text.strip().isdigit():
            s_idx = int(v_el.text.strip())
            if 0 <= s_idx < len(shared_strings):
                val = shared_strings[s_idx]
    elif ctype == "inlineStr":
        is_el = c_el.find(is_tag)
        if is_el is not None:
            val = "".join(t.text for t in is_el.iter(t_tag) if t.text)
    elif ctype == "b":
        v_el = c_el.find(v_tag)
        val = "TRUE" if (v_el is not None and v_el.text == "1") else "FALSE"
    else:
        v_el = c_el.find(v_tag)
        if v_el is not None and v_el.text is not None:
            val = v_el.text
    return val.replace("\r", " ").replace("\n", " ").strip()


def _discover_xlsx_sheets(
    zf: _SafeZipArchive, *, deadline: float | None = None
) -> list[tuple[str, str]]:
    rels_map: dict[str, str] = {}
    if zf.has("xl/_rels/workbook.xml.rels"):
        rels_root = _parse_xml_safe(zf.read_entry("xl/_rels/workbook.xml.rels"), deadline=deadline)
        for rel in rels_root:
            rid = rel.attrib.get("Id")
            target = rel.attrib.get("Target")
            if rid and target:
                rels_map[rid] = _resolve_ooxml_target("xl", target)

    sheets: list[tuple[str, str]] = []
    if zf.has("xl/workbook.xml"):
        wb_root = _parse_xml_safe(zf.read_entry("xl/workbook.xml"), deadline=deadline)
        sheet_tag = f"{{{_NS_SS}}}sheet"
        rid_attr = f"{{{_NS_R}}}id"
        for sheet_el in wb_root.iter(sheet_tag):
            sname = (sheet_el.attrib.get("name") or "Sheet").strip()[:64]
            rid = sheet_el.attrib.get(rid_attr) or ""
            path = rels_map.get(rid, "")
            if path and zf.has(path):
                sheets.append((sname, path))

    if not sheets:
        numbered: list[tuple[int, str]] = []
        for name in zf.names:
            match = _WORKSHEET_XML_RE.match(name)
            if match:
                numbered.append((int(match.group(1)), name))
        numbered.sort(key=lambda item: item[0])
        sheets = [(f"Sheet{num}", path) for num, path in numbered]
    return sheets


def _parse_xlsx(
    raw: bytes,
    *,
    max_chars: int,
    deadline: float | None = None,
) -> ParsedDocument:
    extract_cap = max(max_chars * 4, 64_000)
    shared_strings: list[str] = []
    out_lines: list[str] = []
    collected = 0
    truncated_early = False

    def _add_line(line: str) -> bool:
        nonlocal collected, truncated_early
        out_lines.append(line)
        collected += len(line) + 1
        if collected >= extract_cap:
            truncated_early = True
            return False
        return True

    with _SafeZipArchive(raw, deadline=deadline) as zf:
        if zf.has("xl/sharedStrings.xml"):
            ss_root = _parse_xml_safe(zf.read_entry("xl/sharedStrings.xml"), deadline=deadline)
            si_tag = f"{{{_NS_SS}}}si"
            t_tag = f"{{{_NS_SS}}}t"
            for si in ss_root.iter(si_tag):
                if len(shared_strings) >= MAX_XLSX_SHARED_STRINGS:
                    break
                text_parts = [t.text for t in si.iter(t_tag) if t.text]
                shared_strings.append("".join(text_parts))

        sheets = _discover_xlsx_sheets(zf, deadline=deadline)
        if not sheets:
            raise DocumentParseError("invalid_document", "no worksheets found")

        total_sheets = len(sheets)
        if total_sheets > MAX_XLSX_SHEETS:
            truncated_early = True

        row_tag = f"{{{_NS_SS}}}row"
        c_tag = f"{{{_NS_SS}}}c"
        v_tag = f"{{{_NS_SS}}}v"
        is_tag = f"{{{_NS_SS}}}is"
        t_tag = f"{{{_NS_SS}}}t"

        for sname, spath in sheets[:MAX_XLSX_SHEETS]:
            _check_deadline(deadline)
            ws_root = _parse_xml_safe(zf.read_entry(spath), deadline=deadline)
            if not _add_line(f"[Sheet: {sname}]"):
                break
            rows_seen = 0
            for row_el in ws_root.iter(row_tag):
                _check_deadline(deadline)
                if rows_seen >= MAX_XLSX_ROWS_PER_SHEET:
                    truncated_early = True
                    break
                row_cells: dict[int, str] = {}
                fallback_col = 0
                for c_el in row_el.findall(c_tag):
                    ref = c_el.attrib.get("r", "")
                    m_col = _CELL_REF_COL_RE.match(ref)
                    col_idx = _col_letters_to_index(m_col.group(1)) if m_col else fallback_col
                    fallback_col = col_idx + 1
                    if col_idx < 0 or col_idx >= MAX_XLSX_COLS:
                        continue
                    val = _extract_xlsx_cell_value(
                        c_el, shared_strings, v_tag=v_tag, is_tag=is_tag, t_tag=t_tag
                    )
                    if val:
                        row_cells[col_idx] = val
                if row_cells:
                    max_col = max(row_cells)
                    ordered = [row_cells.get(ci, "") for ci in range(max_col + 1)]
                    rows_seen += 1
                    if not _add_line(" | ".join(ordered)):
                        break
            if truncated_early:
                break

    cleaned = _clean_extracted_text("\n".join(out_lines))
    excerpt, excerpt_truncated = _excerpt_text(cleaned, max_chars)
    return ParsedDocument(
        content=excerpt,
        char_count=len(excerpt),
        byte_size=len(raw),
        encoding="utf-8",
        format="xlsx",
        truncated=truncated_early or excerpt_truncated,
        pages=total_sheets,
    )


def _extract_drawingml_lines(root: ET.Element) -> list[str]:
    p_tag = f"{{{_NS_A}}}p"
    t_tag = f"{{{_NS_A}}}t"
    br_tag = f"{{{_NS_A}}}br"
    tab_tag = f"{{{_NS_A}}}tab"
    lines: list[str] = []
    for p in root.iter(p_tag):
        parts: list[str] = []
        for node in p.iter():
            if node.tag == t_tag and node.text:
                parts.append(node.text)
            elif node.tag == br_tag:
                parts.append("\n")
            elif node.tag == tab_tag:
                parts.append("\t")
        text = "".join(parts).strip()
        if text:
            lines.append(text)
    return lines


def _parse_pptx(
    raw: bytes,
    *,
    max_chars: int,
    deadline: float | None = None,
) -> ParsedDocument:
    extract_cap = max(max_chars * 4, 64_000)
    out_lines: list[str] = []
    collected = 0
    truncated_early = False

    def _add_line(line: str) -> bool:
        nonlocal collected, truncated_early
        out_lines.append(line)
        collected += len(line) + 1
        if collected >= extract_cap:
            truncated_early = True
            return False
        return True

    with _SafeZipArchive(raw, deadline=deadline) as zf:
        numbered: list[tuple[int, str]] = []
        for name in zf.names:
            match = _SLIDE_XML_RE.match(name)
            if match:
                numbered.append((int(match.group(1)), name))
        numbered.sort(key=lambda item: item[0])
        if not numbered:
            raise DocumentParseError("invalid_document", "no slides found")

        total_slides = len(numbered)
        if total_slides > MAX_PPTX_SLIDES:
            truncated_early = True

        for slide_num, slide_path in numbered[:MAX_PPTX_SLIDES]:
            _check_deadline(deadline)
            slide_root = _parse_xml_safe(zf.read_entry(slide_path), deadline=deadline)
            slide_lines = _extract_drawingml_lines(slide_root)
            notes_path = f"ppt/notesSlides/notesSlide{slide_num}.xml"
            note_lines: list[str] = []
            if zf.has(notes_path):
                notes_root = _parse_xml_safe(zf.read_entry(notes_path), deadline=deadline)
                note_lines = _extract_drawingml_lines(notes_root)
            if slide_lines or note_lines:
                if not _add_line(f"[Slide {slide_num}]"):
                    break
                for ln in slide_lines:
                    if not _add_line(ln):
                        break
                if truncated_early:
                    break
                if note_lines and not _add_line("Notes: " + " ".join(note_lines)):
                    break

    cleaned = _clean_extracted_text("\n".join(out_lines))
    excerpt, excerpt_truncated = _excerpt_text(cleaned, max_chars)
    return ParsedDocument(
        content=excerpt,
        char_count=len(excerpt),
        byte_size=len(raw),
        encoding="utf-8",
        format="pptx",
        truncated=truncated_early or excerpt_truncated,
        pages=total_slides,
    )
