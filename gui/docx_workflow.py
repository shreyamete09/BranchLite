"""
BranchLite Document-Centric OOXML (.docx) Workflow Engine.

Provides reliable section detection, structure-preserving section edits,
section-level comparison, and 3-way section-aware DOCX merging with explicit
conflict resolution and relationship/image/style preservation.
"""

from __future__ import annotations

import copy
import difflib
import hashlib
import io
import re
import zipfile
from typing import Any

import docx
from docx.oxml import OxmlElement
from docx.oxml.ns import qn
from lxml import etree

MAX_DOCX_BYTES = 10 * 1024 * 1024
MAX_DOCX_UNCOMPRESSED_BYTES = 50 * 1024 * 1024
MAX_DOCX_ZIP_ENTRIES = 2000

CANONICAL_SECTIONS = {
    "abstract",
    "keywords",
    "index terms",
    "introduction",
    "background",
    "related work",
    "literature review",
    "methodology",
    "methods",
    "materials and methods",
    "experimental setup",
    "implementation",
    "system architecture",
    "results",
    "evaluation",
    "discussion",
    "results and discussion",
    "conclusion",
    "conclusions",
    "future work",
    "acknowledgments",
    "acknowledgements",
    "references",
    "bibliography",
    "appendix",
}

NUMBERED_HEADING_RE = re.compile(r"^(?:chapter|section|part)?\s*\d+(?:\.\d+){0,3}[.:)]?\s+\S+", re.IGNORECASE)
SAFE_SECTION_KEY_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,80}$|^__preamble__$|^__append__$")

R_NS = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
REL_ATTRS = (f"{{{R_NS}}}embed", f"{{{R_NS}}}link", f"{{{R_NS}}}id")
W_NS = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"


class DocxWorkflowError(ValueError):
    """Raised when a DOCX archive is malformed, oversized, or cannot be processed safely."""


def validate_docx_bytes(raw_bytes: bytes) -> None:
    """Validate OOXML ZIP structure, size limits, and python-docx loadability."""
    if not isinstance(raw_bytes, (bytes, bytearray)) or len(raw_bytes) < 4:
        raise DocxWorkflowError("The .docx document is empty or incomplete.")
    if len(raw_bytes) > MAX_DOCX_BYTES:
        raise DocxWorkflowError(f"The .docx document exceeds {MAX_DOCX_BYTES // (1024 * 1024)} MB size limit.")
    try:
        with zipfile.ZipFile(io.BytesIO(raw_bytes), "r") as zf:
            infos = zf.infolist()
            if len(infos) > MAX_DOCX_ZIP_ENTRIES:
                raise DocxWorkflowError("DOCX archive exceeds safe ZIP entry count limit.")
            total_uncompressed = sum(max(0, getattr(i, "file_size", 0)) for i in infos)
            if total_uncompressed > MAX_DOCX_UNCOMPRESSED_BYTES:
                raise DocxWorkflowError("DOCX uncompressed content exceeds safe size limit.")
            if "word/document.xml" not in {i.filename for i in infos}:
                raise DocxWorkflowError("Invalid .docx archive (missing word/document.xml).")
    except zipfile.BadZipFile as exc:
        raise DocxWorkflowError("Damaged or invalid .docx ZIP archive.") from exc

    try:
        doc = docx.Document(io.BytesIO(raw_bytes))
        _ = len(doc.element.body)
    except Exception as exc:
        raise DocxWorkflowError(f"Failed to parse .docx structure: {exc}") from exc


def _slugify_section_key(title: str) -> str:
    clean = re.sub(r"^\s*(?:section|chapter|part)?\s*\d+(?:\.\d+)*[.:)]*\s*", "", (title or "").strip(), flags=re.IGNORECASE)
    clean = clean.rstrip(":").strip().lower()
    slug = re.sub(r"[^a-z0-9]+", "_", clean).strip("_")
    if not slug:
        slug = re.sub(r"[^a-z0-9]+", "_", (title or "section").lower()).strip("_") or "section"
    return slug[:64]


def _paragraph_text(p_el) -> str:
    texts = []
    for node in p_el.iter():
        if node.tag == qn("w:t"):
            if node.text:
                texts.append(node.text)
        elif node.tag == qn("w:tab"):
            texts.append("\t")
        elif node.tag in (qn("w:br"), qn("w:cr")):
            texts.append("\n")
    return "".join(texts).strip()


def _table_text(tbl_el) -> str:
    rows_out = []
    for tr in tbl_el.findall(qn("w:tr")):
        cells = []
        for tc in tr.findall(qn("w:tc")):
            parts = [_paragraph_text(p) for p in tc.findall(qn("w:p"))]
            cells.append(" ".join(x for x in parts if x))
        if any(cells):
            rows_out.append(" | ".join(cells))
    return "\n".join(rows_out)


def _block_text(el) -> str:
    if el.tag == qn("w:p"):
        return _paragraph_text(el)
    if el.tag == qn("w:tbl"):
        return _table_text(el)
    return " ".join(t.text.strip() for t in el.iter(qn("w:t")) if t.text and t.text.strip())


def _is_bold_paragraph(p_el) -> bool:
    runs = [r for r in p_el.findall(qn("w:r")) if "".join(t.text or "" for t in r.findall(qn("w:t"))).strip()]
    if not runs:
        return False
    bold_runs = 0
    for r in runs:
        rpr = r.find(qn("w:rPr"))
        if rpr is not None:
            b = rpr.find(qn("w:b"))
            if b is not None and b.get(qn("w:val")) not in ("0", "false"):
                bold_runs += 1
    return bold_runs == len(runs)


def _classify_heading(p_el, style_name: str):
    """
    Classify a <w:p> element as a section heading if applicable.
    Returns (is_heading, level, confidence, unstyled_fallback, title_text)
    """
    text = _paragraph_text(p_el)
    if not text or len(text) > 120 or "\n" in text:
        return False, 0, "high", False, ""

    s_norm = (style_name or "").strip().lower()
    # 1. Explicit Word Heading styles or outline level
    if s_norm in ("title", "subtitle"):
        return True, 1, "high", False, text
    m_head = re.match(r"^heading\s*(\d+)$", s_norm)
    if m_head:
        lvl = min(6, max(1, int(m_head.group(1))))
        return True, lvl, "high", False, text

    ppr = p_el.find(qn("w:pPr"))
    if ppr is not None:
        out_lvl = ppr.find(qn("w:outlineLvl"))
        if out_lvl is not None:
            val = out_lvl.get(qn("w:val"))
            if val is not None and str(val).isdigit():
                lvl = min(6, int(val) + 1)
                return True, lvl, "high", False, text

    # Do not treat list items as section headings unless explicitly styled Heading
    if ppr is not None and ppr.find(qn("w:numPr")) is not None:
        return False, 0, "high", False, ""

    words = text.split()
    clean_no_num = re.sub(r"^\s*(?:section|chapter|part)?\s*\d+(?:\.\d+)*[.:)]*\s*", "", text, flags=re.IGNORECASE).rstrip(":").strip()
    lower_clean = clean_no_num.lower()
    is_bold = _is_bold_paragraph(p_el)

    # 2. Canonical research paper section headings (unstyled or styled Normal)
    if len(words) <= 6 and lower_clean in CANONICAL_SECTIONS and not text.endswith("."):
        conf = "high" if is_bold or text.endswith(":") or text.isupper() or lower_clean == text.lower() else "medium"
        return True, 1, conf, True, clean_no_num

    # 3. Heuristic unstyled headings: short bold / numbered / ALL CAPS
    if len(words) <= 9 and not text.endswith((".", "?", "!", ";", ",")):
        if NUMBERED_HEADING_RE.match(text) and (is_bold or len(words) <= 7):
            return True, 2, "medium", True, text
        if is_bold and len(words) <= 7:
            return True, 2, "medium", True, text.rstrip(":")
        if text.isupper() and 2 <= len(text) <= 60 and len(words) <= 6:
            return True, 2, "medium", True, text.rstrip(":")

    return False, 0, "high", False, ""


def _resolve_style_name(doc, p_el) -> str:
    ppr = p_el.find(qn("w:pPr"))
    if ppr is None:
        return ""
    pstyle = ppr.find(qn("w:pStyle"))
    if pstyle is None:
        return ""
    style_id = pstyle.get(qn("w:val")) or ""
    if not style_id:
        return ""
    try:
        for st in doc.styles:
            if st.style_id == style_id:
                return st.name or style_id
    except Exception:
        pass
    return style_id


def _element_stats(elements):
    p_cnt = 0
    tbl_cnt = 0
    img_cnt = 0
    link_cnt = 0
    for el in elements:
        if el.tag == qn("w:p"):
            p_cnt += 1
        elif el.tag == qn("w:tbl"):
            tbl_cnt += 1
        img_cnt += len(list(el.iter("{http://schemas.openxmlformats.org/drawingml/2006/main}blip")))
        img_cnt += len(list(el.iter("{urn:schemas-microsoft-com:vml}imagedata")))
        link_cnt += len(list(el.iter(qn("w:hyperlink"))))
    return p_cnt, tbl_cnt, img_cnt, link_cnt


def _canonical_slice_fingerprint(elements) -> str:
    h = hashlib.sha256()
    for el in elements:
        h.update(etree.tostring(el, method="xml", encoding="utf-8"))
    return h.hexdigest()


def _text_fingerprint(text: str) -> str:
    norm = re.sub(r"\s+", " ", (text or "").strip())
    return hashlib.sha256(norm.encode("utf-8")).hexdigest()


def extract_sections(docx_bytes: bytes) -> dict[str, Any]:
    """
    Parse a DOCX file into ordered sections preserving body child indices,
    formatting/table/image counts, detection confidence, and fingerprints.
    """
    validate_docx_bytes(docx_bytes)
    doc = docx.Document(io.BytesIO(docx_bytes))
    body = doc.element.body
    children = [el for el in list(body) if el.tag != qn("w:sectPr")]

    headings = []
    for idx, el in enumerate(children):
        if el.tag == qn("w:p"):
            style_name = _resolve_style_name(doc, el)
            is_h, lvl, conf, unstyled, title = _classify_heading(el, style_name)
            if is_h:
                headings.append({
                    "idx": idx,
                    "level": lvl,
                    "confidence": conf,
                    "unstyled_fallback": unstyled,
                    "title": title,
                    "raw_heading": _paragraph_text(el),
                    "style": style_name or "Normal",
                })

    raw_sections = []
    warnings = []
    used_keys: dict[str, int] = {}

    def _unique_key(base_key: str) -> str:
        cnt = used_keys.get(base_key, 0) + 1
        used_keys[base_key] = cnt
        return base_key if cnt == 1 else f"{base_key}_{cnt}"

    if not headings:
        if children:
            body_text = "\n\n".join(t for t in (_block_text(el) for el in children) if t)
            p_cnt, tbl_cnt, img_cnt, link_cnt = _element_stats(children)
            raw_sections.append({
                "section_key": "document_body",
                "section_title": "Main Document Content",
                "raw_heading": "",
                "order": 1,
                "level": 1,
                "is_preamble": False,
                "start_idx": 0,
                "body_start_idx": 0,
                "end_idx": len(children),
                "heading_style": "None",
                "confidence": "medium",
                "unstyled_fallback": True,
                "paragraph_count": p_cnt,
                "table_count": tbl_cnt,
                "image_count": img_cnt,
                "hyperlink_count": link_cnt,
                "text": body_text,
                "body_text": body_text,
                "xml_fingerprint": _canonical_slice_fingerprint(children),
                "text_fingerprint": _text_fingerprint(body_text),
            })
            warnings.append("No formal headings detected; treating entire document body as 'Main Document Content'.")
        return {"sections": raw_sections, "warnings": warnings, "has_unstyled_headings": bool(children)}

    order_num = 0
    if headings[0]["idx"] > 0:
        pre_els = children[0:headings[0]["idx"]]
        pre_text = "\n\n".join(t for t in (_block_text(el) for el in pre_els) if t)
        if pre_text.strip() or any(el.tag == qn("w:tbl") for el in pre_els) or _element_stats(pre_els)[2] > 0:
            order_num += 1
            p_cnt, tbl_cnt, img_cnt, link_cnt = _element_stats(pre_els)
            raw_sections.append({
                "section_key": "__preamble__",
                "section_title": "Document Header / Preamble",
                "raw_heading": "",
                "order": order_num,
                "level": 0,
                "is_preamble": True,
                "start_idx": 0,
                "body_start_idx": 0,
                "end_idx": headings[0]["idx"],
                "heading_style": "Preamble",
                "confidence": "high",
                "unstyled_fallback": False,
                "paragraph_count": p_cnt,
                "table_count": tbl_cnt,
                "image_count": img_cnt,
                "hyperlink_count": link_cnt,
                "text": pre_text,
                "body_text": pre_text,
                "xml_fingerprint": _canonical_slice_fingerprint(pre_els),
                "text_fingerprint": _text_fingerprint(pre_text),
            })

    has_unstyled = False
    for h_i, h in enumerate(headings):
        order_num += 1
        start_idx = h["idx"]
        body_start_idx = start_idx + 1
        end_idx = headings[h_i + 1]["idx"] if h_i + 1 < len(headings) else len(children)
        sec_els = children[start_idx:end_idx]
        body_els = children[body_start_idx:end_idx]
        key = _unique_key(_slugify_section_key(h["title"]))
        full_text = "\n\n".join(t for t in (_block_text(el) for el in sec_els) if t)
        body_text = "\n\n".join(t for t in (_block_text(el) for el in body_els) if t)
        p_cnt, tbl_cnt, img_cnt, link_cnt = _element_stats(sec_els)
        if h["unstyled_fallback"]:
            has_unstyled = True
        raw_sections.append({
            "section_key": key,
            "section_title": h["title"],
            "raw_heading": h["raw_heading"],
            "order": order_num,
            "level": h["level"],
            "is_preamble": False,
            "start_idx": start_idx,
            "body_start_idx": body_start_idx,
            "end_idx": end_idx,
            "heading_style": h["style"],
            "confidence": h["confidence"],
            "unstyled_fallback": h["unstyled_fallback"],
            "paragraph_count": p_cnt,
            "table_count": tbl_cnt,
            "image_count": img_cnt,
            "hyperlink_count": link_cnt,
            "text": full_text,
            "body_text": body_text,
            "xml_fingerprint": _canonical_slice_fingerprint(sec_els),
            "text_fingerprint": _text_fingerprint(body_text),
        })

    if has_unstyled:
        warnings.append("One or more headings use unstyled fallback formatting (bold, numbered, or all-caps) rather than Word Heading styles.")

    return {"sections": raw_sections, "warnings": warnings, "has_unstyled_headings": has_unstyled}


def _find_section(sections: list[dict], key: str) -> dict | None:
    for s in sections:
        if s["section_key"] == key:
            return s
    return None


def _make_styled_paragraph(text: str, template_p_el=None):
    """Build a <w:p> element preserving template paragraph & run formatting where available."""
    new_p = OxmlElement("w:p")
    if template_p_el is not None:
        src_ppr = template_p_el.find(qn("w:pPr"))
        if src_ppr is not None:
            new_p.append(copy.deepcopy(src_ppr))

    new_r = OxmlElement("w:r")
    if template_p_el is not None:
        first_r = template_p_el.find(qn("w:r"))
        if first_r is not None:
            src_rpr = first_r.find(qn("w:rPr"))
            if src_rpr is not None:
                new_r.append(copy.deepcopy(src_rpr))

    new_t = OxmlElement("w:t")
    if text.startswith(" ") or text.endswith(" "):
        new_t.set("{http://www.w3.org/XML/1998/namespace}space", "preserve")
    new_t.text = text
    new_r.append(new_t)
    new_p.append(new_r)
    return new_p


def _replace_heading_text(p_el, new_title: str) -> None:
    """Update text inside an existing heading <w:p> while preserving <w:pPr> and first run's <w:rPr>."""
    ppr = p_el.find(qn("w:pPr"))
    first_r = p_el.find(qn("w:r"))
    rpr = copy.deepcopy(first_r.find(qn("w:rPr"))) if (first_r is not None and first_r.find(qn("w:rPr")) is not None) else None
    for child in list(p_el):
        if child is not ppr:
            p_el.remove(child)
    new_r = OxmlElement("w:r")
    if rpr is not None:
        new_r.append(rpr)
    new_t = OxmlElement("w:t")
    if new_title.startswith(" ") or new_title.endswith(" "):
        new_t.set("{http://www.w3.org/XML/1998/namespace}space", "preserve")
    new_t.text = new_title
    new_r.append(new_t)
    p_el.append(new_r)


def _insert_body_blocks(body_el, insert_idx: int, new_elements: list) -> None:
    for offset, el in enumerate(new_elements):
        body_el.insert(insert_idx + offset, el)


def update_section_in_docx(
    docx_bytes: bytes,
    section_key: str,
    new_body_text: str,
    new_title: str | None = None,
    create_if_missing: bool = False,
) -> dict[str, Any]:
    """
    Replace ONLY the selected section's body paragraphs inside the original DOCX package,
    preserving all other sections, tables, images, styles, headers, and footers.
    """
    if not SAFE_SECTION_KEY_RE.match(section_key or ""):
        raise DocxWorkflowError("Invalid section key format.")
    if not isinstance(new_body_text, str):
        raise DocxWorkflowError("Section text must be a string.")

    extracted = extract_sections(docx_bytes)
    doc = docx.Document(io.BytesIO(docx_bytes))
    body = doc.element.body
    sect_pr = body.find(qn("w:sectPr"))
    target = _find_section(extracted["sections"], section_key)

    lines = [ln for ln in new_body_text.replace("\r\n", "\n").split("\n")]
    # Collapse single blank separators softly while keeping intentional non-empty paragraphs
    paragraphs_text = [p for p in re.split(r"\n{2,}", new_body_text.replace("\r\n", "\n").strip())] if new_body_text.strip() else [""]
    if len(paragraphs_text) == 1 and "\n" in paragraphs_text[0]:
        paragraphs_text = [ln.strip() for ln in lines if ln.strip()] or [""]

    if target is None:
        if not create_if_missing:
            raise DocxWorkflowError(f"Section '{section_key}' was not found in the document.")
        title_text = (new_title or section_key.replace("_", " ").title()).strip()
        insert_pos = list(body).index(sect_pr) if sect_pr is not None else len(body)
        new_blocks = []
        h_p = doc.add_heading(title_text, level=1)._p
        # Remove auto-appended paragraph from body and reinsert cleanly before sectPr
        body.remove(h_p)
        new_blocks.append(h_p)
        for pt in paragraphs_text:
            new_blocks.append(_make_styled_paragraph(pt))
        _insert_body_blocks(body, insert_pos, new_blocks)
    else:
        body_children = list(body)
        body_start = target["body_start_idx"]
        end_idx = target["end_idx"]

        if new_title and not target["is_preamble"] and target["start_idx"] < target["body_start_idx"]:
            _replace_heading_text(body_children[target["start_idx"]], new_title.strip())

        old_body_els = body_children[body_start:end_idx]
        template_p = next(
            (el for el in old_body_els if el.tag == qn("w:p") and el.find(qn("w:drawing")) is None),
            None,
        )
        # Preserve non-text tables or embedded drawing paragraphs inside this section if untouched?
        # No: when editing text for a section cleanly, preserve tables/drawings ONLY if section had no text replacement conflict;
        #Wait: preserve embedded tables/images in that section if user explicitly edits prose? Keep non-prose tables/drawings at end or replace paragraphs cleanly!
        preserved_special = [
            el for el in old_body_els
            if el.tag == qn("w:tbl") or (el.tag == qn("w:p") and (el.find(f".//{qn('w:drawing')}") is not None))
        ]
        for el in old_body_els:
            body.remove(el)

        new_els = [_make_styled_paragraph(pt, template_p) for pt in paragraphs_text]
        new_els.extend(preserved_special)
        _insert_body_blocks(body, body_start, new_els)

    out_buf = io.BytesIO()
    doc.save(out_buf)
    final_bytes = out_buf.getvalue()
    validate_docx_bytes(final_bytes)
    updated_info = extract_sections(final_bytes)
    return {
        "docx_bytes": final_bytes,
        "sections": updated_info["sections"],
        "section_key": section_key if target else _slugify_section_key(new_title or section_key),
    }


def _next_doc_pr_id(doc) -> int:
    max_id = 0
    for el in doc.element.body.iter("{http://schemas.openxmlformats.org/drawingml/2006/wordprocessingDrawing}docPr"):
        raw = el.get("id")
        if raw and raw.isdigit():
            max_id = max(max_id, int(raw))
    return max_id + 1


def _ensure_styles_copied(src_doc, dest_doc, cloned_els) -> None:
    """Copy referenced paragraph/table/character style definitions missing from dest_doc."""
    needed_ids = set()
    for el in cloned_els:
        for attr_tag in (qn("w:pStyle"), qn("w:rStyle"), qn("w:tblStyle")):
            for st_node in el.iter(attr_tag):
                val = st_node.get(qn("w:val"))
                if val:
                    needed_ids.add(val)
    if not needed_ids:
        return

    dest_styles_el = dest_doc.styles.element
    existing_ids = {s.get(qn("w:styleId")) for s in dest_styles_el.findall(qn("w:style"))}
    src_styles_el = src_doc.styles.element
    for s in src_styles_el.findall(qn("w:style")):
        sid = s.get(qn("w:styleId"))
        if sid in (needed_ids - existing_ids):
            dest_styles_el.append(copy.deepcopy(s))
            existing_ids.add(sid)


def _clone_section_blocks_into_doc(src_doc, src_start: int, src_end: int, dest_doc, keep_dest_heading_el=None) -> list:
    """
    Deep-copy XML block elements from src_doc into dest_doc while remapping
    image relationships, external hyperlinks, unique drawing docPr IDs, and styles.
    """
    src_children = [el for el in list(src_doc.element.body) if el.tag != qn("w:sectPr")]
    slice_els = src_children[src_start:src_end]
    if keep_dest_heading_el is not None and slice_els and slice_els[0].tag == qn("w:p"):
        cloned = [copy.deepcopy(keep_dest_heading_el)] + [copy.deepcopy(el) for el in slice_els[1:]]
    else:
        cloned = [copy.deepcopy(el) for el in slice_els]

    rid_map: dict[str, str] = {}
    doc_pr_counter = _next_doc_pr_id(dest_doc)

    for root in cloned:
        for node in root.iter():
            if node.tag == "{http://schemas.openxmlformats.org/drawingml/2006/wordprocessingDrawing}docPr":
                node.set("id", str(doc_pr_counter))
                doc_pr_counter += 1
            for attr in REL_ATTRS:
                old_rid = node.get(attr)
                if not old_rid:
                    continue
                if old_rid in rid_map:
                    node.set(attr, rid_map[old_rid])
                    continue
                rel = src_doc.part.rels.get(old_rid)
                if rel is None:
                    continue
                if rel.is_external:
                    new_rid = dest_doc.part.relate_to(rel.target_ref, rel.reltype, is_external=True)
                    rid_map[old_rid] = new_rid
                    node.set(attr, new_rid)
                else:
                    target_part = rel.target_part
                    if "image" in (rel.reltype or "").lower():
                        new_rid, _ = dest_doc.part.get_or_add_image(io.BytesIO(target_part.blob))
                        rid_map[old_rid] = new_rid
                        node.set(attr, new_rid)
                    else:
                        # Copy non-image internal part safely if needed
                        new_rid = dest_doc.part.relate_to(target_part, rel.reltype)
                        rid_map[old_rid] = new_rid
                        node.set(attr, new_rid)

    _ensure_styles_copied(src_doc, dest_doc, cloned)
    return cloned


def compare_docx_sections(bytes_a: bytes, bytes_b: bytes, label_a: str = "Version A", label_b: str = "Version B") -> dict[str, Any]:
    """Compare two DOCX snapshots section-by-section with structured diffs."""
    info_a = extract_sections(bytes_a)
    info_b = extract_sections(bytes_b)
    secs_a = info_a["sections"]
    secs_b = info_b["sections"]

    map_a = {s["section_key"]: s for s in secs_a}
    map_b = {s["section_key"]: s for s in secs_b}

    ordered_keys = []
    seen = set()
    for s in secs_a + secs_b:
        if s["section_key"] not in seen:
            seen.add(s["section_key"])
            ordered_keys.append(s["section_key"])

    results = []
    counts = {"unchanged": 0, "modified": 0, "added": 0, "removed": 0}
    for key in ordered_keys:
        sa = map_a.get(key)
        sb = map_b.get(key)
        if sa and sb:
            same_content = sa["xml_fingerprint"] == sb["xml_fingerprint"] or (
                sa["text_fingerprint"] == sb["text_fingerprint"]
                and sa["table_count"] == sb["table_count"]
                and sa["image_count"] == sb["image_count"]
            )
            status = "unchanged" if same_content else "modified"
        elif sb and not sa:
            status = "added"
        else:
            status = "removed"

        counts[status] += 1
        lines_a = (sa["body_text"] if sa else "").splitlines()
        lines_b = (sb["body_text"] if sb else "").splitlines()
        diff_chunks = []
        if status != "unchanged":
            sm = difflib.SequenceMatcher(None, lines_a, lines_b)
            for tag, i1, i2, j1, j2 in sm.get_opcodes():
                if tag == "equal":
                    for ln in lines_a[i1:i2]:
                        diff_chunks.append({"type": "same", "line": ln})
                elif tag == "delete":
                    for ln in lines_a[i1:i2]:
                        diff_chunks.append({"type": "del", "line": ln})
                elif tag == "insert":
                    for ln in lines_b[j1:j2]:
                        diff_chunks.append({"type": "add", "line": ln})
                elif tag == "replace":
                    for ln in lines_a[i1:i2]:
                        diff_chunks.append({"type": "del", "line": ln})
                    for ln in lines_b[j1:j2]:
                        diff_chunks.append({"type": "add", "line": ln})

        results.append({
            "section_key": key,
            "section_title": (sb or sa)["section_title"],
            "status": status,
            "confidence": (sb or sa)["confidence"],
            "text_a": sa["body_text"] if sa else "",
            "text_b": sb["body_text"] if sb else "",
            "diff_chunks": diff_chunks,
            "table_count_a": sa["table_count"] if sa else 0,
            "table_count_b": sb["table_count"] if sb else 0,
            "image_count_a": sa["image_count"] if sa else 0,
            "image_count_b": sb["image_count"] if sa else 0,
        })

    return {
        "label_a": label_a,
        "label_b": label_b,
        "sections": results,
        "summary": counts,
        "warnings": list(dict.fromkeys(info_a["warnings"] + info_b["warnings"])),
    }


def _sections_equal(sa: dict | None, sb: dict | None) -> bool:
    if sa is None and sb is None:
        return True
    if sa is None or sb is None:
        return False
    if sa["xml_fingerprint"] == sb["xml_fingerprint"]:
        return True
    return (
        sa["text_fingerprint"] == sb["text_fingerprint"]
        and sa["table_count"] == sb["table_count"]
        and sa["image_count"] == sb["image_count"]
    )


def plan_section_merge(
    dest_bytes: bytes,
    candidates: list[dict[str, Any]],
    resolutions: dict[str, dict[str, Any]] | None = None,
    section_mappings: dict[str, str] | None = None,
) -> dict[str, Any]:
    """
    Compute a three-way section-aware merge plan from one or more source branch versions
    into `dest_bytes` without modifying the destination bytes.
    """
    resolutions = resolutions or {}
    section_mappings = section_mappings or {}

    dest_info = extract_sections(dest_bytes)
    dest_secs = dest_info["sections"]
    dest_map = {s["section_key"]: s for s in dest_secs}
    dest_titles = [{"section_key": s["section_key"], "section_title": s["section_title"], "confidence": s["confidence"]} for s in dest_secs]

    updates_by_target: dict[str, list[dict[str, Any]]] = {}
    uncertain_mappings = []
    unchanged_picks = []

    for idx, cand in enumerate(candidates):
        branch = cand.get("branch", f"branch_{idx}")
        commit_id = cand.get("commit_id", "")
        src_bytes = cand["src_bytes"]
        base_bytes = cand.get("base_bytes")
        explicit_sec_key = (cand.get("section_key") or "").strip()

        src_info = extract_sections(src_bytes)
        src_map = {s["section_key"]: s for s in src_info["sections"]}
        base_info = extract_sections(base_bytes) if base_bytes else None
        base_map = {s["section_key"]: s for s in base_info["sections"]} if base_info else {}

        if explicit_sec_key:
            sec = src_map.get(explicit_sec_key)
            if sec is None:
                raise DocxWorkflowError(f"Selected section '{explicit_sec_key}' not found in branch '{branch}' ({commit_id[:7]}).")
            picked_secs = [sec]
        else:
            # Auto-detect sections changed in src relative to base (or relative to dest if no base)
            ref_map = base_map if base_info else dest_map
            picked_secs = [s for s in src_info["sections"] if not _sections_equal(s, ref_map.get(s["section_key"]))]

        for src_sec in picked_secs:
            src_key = src_sec["section_key"]
            map_id = f"{branch}:{src_key}"
            mapped_target = section_mappings.get(map_id) or section_mappings.get(src_key)

            if mapped_target:
                if not SAFE_SECTION_KEY_RE.match(mapped_target):
                    raise DocxWorkflowError(f"Invalid mapped destination section '{mapped_target}'.")
                target_key = mapped_target
            else:
                target_key = src_key

            dest_sec = dest_map.get(target_key) if target_key != "__append__" else None
            base_sec = base_map.get(src_key) or (base_map.get(target_key) if base_map else None)

            # Uncertain heading / unmatched section guard: never merge silently when ambiguous
            needs_mapping = False
            reason = ""
            if not mapped_target:
                if dest_sec is None:
                    needs_mapping = True
                    reason = f"Section '{src_sec['section_title']}' from branch '{branch}' does not match an existing section in destination."
                elif src_sec["unstyled_fallback"] and src_sec["confidence"] != "high" and dest_sec["unstyled_fallback"]:
                    needs_mapping = True
                    reason = f"Heading '{src_sec['section_title']}' uses unstyled fallback formatting; please confirm destination section mapping."

            if needs_mapping:
                uncertain_mappings.append({
                    "mapping_id": map_id,
                    "branch": branch,
                    "commit_id": commit_id,
                    "source_section_key": src_key,
                    "source_section_title": src_sec["section_title"],
                    "source_preview": src_sec["body_text"][:220],
                    "reason": reason,
                    "available_targets": dest_titles + [{"section_key": "__append__", "section_title": "Append as New Section", "confidence": "high"}],
                })
                continue

            if dest_sec is not None and _sections_equal(dest_sec, src_sec):
                # Identical to destination (either unchanged or both sides made identical edits since base)
                unchanged_picks.append({
                    "section_key": target_key,
                    "section_title": src_sec["section_title"],
                    "branch": branch,
                    "commit_id": commit_id,
                    "status": "identical_change" if (base_sec and not _sections_equal(base_sec, src_sec)) else "unchanged",
                })
                continue

            updates_by_target.setdefault(target_key, []).append({
                "branch": branch,
                "commit_id": commit_id,
                "src_bytes": src_bytes,
                "src_sec": src_sec,
                "base_sec": base_sec,
                "dest_sec": dest_sec,
            })

    planned_actions = []
    conflicts = []

    for target_key, items in updates_by_target.items():
        # Filter out redundant identical picks targeting same section from multiple branches
        unique_items = []
        seen_fps = set()
        for it in items:
            fp = it["src_sec"]["xml_fingerprint"]
            if fp not in seen_fps:
                seen_fps.add(fp)
                unique_items.append(it)

        dest_sec = unique_items[0]["dest_sec"]
        section_title = (dest_sec or unique_items[0]["src_sec"])["section_title"]

        has_conflict = False
        conflict_reason = ""
        if len(unique_items) > 1:
            has_conflict = True
            conflict_reason = f"Multiple branches modified '{section_title}' differently."
        else:
            it = unique_items[0]
            base_sec = it["base_sec"]
            src_sec = it["src_sec"]
            if target_key != "__append__" and dest_sec is not None:
                if base_sec is None:
                    # No common ancestor and both destination and branch have differing versions of this section
                    has_conflict = True
                    conflict_reason = f"Section '{section_title}' differs between main and '{it['branch']}' without a shared base version."
                elif not _sections_equal(base_sec, dest_sec) and not _sections_equal(base_sec, src_sec):
                    has_conflict = True
                    conflict_reason = f"Both main and branch '{it['branch']}' modified '{section_title}' independently."

        if has_conflict:
            conflict_id = target_key
            res = resolutions.get(conflict_id)
            if res and res.get("choice") in ("keep_main", "use_branch", "custom"):
                choice = res["choice"]
                if choice == "keep_main":
                    planned_actions.append({
                        "target_section_key": target_key,
                        "section_title": section_title,
                        "action": "retain_dest",
                        "resolved_from_conflict": True,
                        "branch": "main",
                        "preview": dest_sec["body_text"] if dest_sec else "",
                    })
                elif choice == "use_branch":
                    chosen_branch = res.get("branch")
                    chosen_item = next((x for x in unique_items if x["branch"] == chosen_branch), None) if chosen_branch else unique_items[0]
                    if chosen_item is None:
                        raise DocxWorkflowError(f"Invalid conflict resolution branch '{chosen_branch}' for '{target_key}'.")
                    planned_actions.append({
                        "target_section_key": target_key,
                        "section_title": section_title,
                        "action": "apply_source",
                        "resolved_from_conflict": True,
                        "branch": chosen_item["branch"],
                        "commit_id": chosen_item["commit_id"],
                        "src_bytes": chosen_item["src_bytes"],
                        "src_sec": chosen_item["src_sec"],
                        "preview": chosen_item["src_sec"]["body_text"],
                    })
                elif choice == "custom":
                    custom_text = res.get("custom_text")
                    if not isinstance(custom_text, str):
                        raise DocxWorkflowError(f"Custom conflict resolution for '{target_key}' requires 'custom_text'.")
                    planned_actions.append({
                        "target_section_key": target_key,
                        "section_title": section_title,
                        "action": "apply_custom",
                        "resolved_from_conflict": True,
                        "custom_text": custom_text,
                        "preview": custom_text,
                    })
            else:
                conflicts.append({
                    "conflict_id": conflict_id,
                    "section_key": target_key,
                    "section_title": section_title,
                    "reason": conflict_reason,
                    "base_text": unique_items[0]["base_sec"]["body_text"] if unique_items[0]["base_sec"] else "",
                    "dest_text": dest_sec["body_text"] if dest_sec else "",
                    "candidates": [
                        {
                            "branch": it["branch"],
                            "commit_id": it["commit_id"],
                            "text": it["src_sec"]["body_text"],
                            "table_count": it["src_sec"]["table_count"],
                            "image_count": it["src_sec"]["image_count"],
                        }
                        for it in unique_items
                    ],
                })
        else:
            it = unique_items[0]
            base_sec = it["base_sec"]
            src_sec = it["src_sec"]
            if target_key != "__append__" and base_sec is not None and _sections_equal(base_sec, src_sec) and not _sections_equal(base_sec, dest_sec):
                planned_actions.append({
                    "target_section_key": target_key,
                    "section_title": section_title,
                    "action": "retain_dest",
                    "resolved_from_conflict": False,
                    "branch": "main",
                    "preview": dest_sec["body_text"] if dest_sec else "",
                })
            else:
                planned_actions.append({
                    "target_section_key": target_key,
                    "section_title": section_title,
                    "action": "append_source" if target_key == "__append__" else "apply_source",
                    "resolved_from_conflict": False,
                    "branch": it["branch"],
                    "commit_id": it["commit_id"],
                    "src_bytes": it["src_bytes"],
                    "src_sec": src_sec,
                    "preview": src_sec["body_text"],
                })

    touched_keys = {a["target_section_key"] for a in planned_actions if a["action"] in ("apply_source", "apply_custom")} | {c["section_key"] for c in conflicts}
    untouched = [
        {"section_key": s["section_key"], "section_title": s["section_title"], "order": s["order"]}
        for s in dest_secs
        if s["section_key"] not in touched_keys
    ]

    return {
        "can_merge": len(conflicts) == 0 and len(uncertain_mappings) == 0,
        "planned_actions": planned_actions,
        "unchanged_sections": unchanged_picks,
        "untouched_sections": untouched,
        "conflicts": conflicts,
        "uncertain_mappings": uncertain_mappings,
        "warnings": dest_info["warnings"],
    }


def execute_section_merge(
    dest_bytes: bytes,
    candidates: list[dict[str, Any]],
    resolutions: dict[str, dict[str, Any]] | None = None,
    section_mappings: dict[str, str] | None = None,
) -> dict[str, Any]:
    """
    Execute a planned section-level merge onto a copy of `dest_bytes`, returning validated
    merged OOXML bytes while preserving all untouched sections, formatting, tables, and images.
    """
    plan = plan_section_merge(dest_bytes, candidates, resolutions=resolutions, section_mappings=section_mappings)
    if not plan["can_merge"]:
        return {
            "merged": False,
            "docx_bytes": None,
            "plan": plan,
        }

    current_bytes = dest_bytes
    for action in plan["planned_actions"]:
        act = action["action"]
        if act == "retain_dest":
            continue
        elif act == "apply_custom":
            upd = update_section_in_docx(current_bytes, action["target_section_key"], action["custom_text"])
            current_bytes = upd["docx_bytes"]
        elif act in ("apply_source", "append_source"):
            src_doc = docx.Document(io.BytesIO(action["src_bytes"]))
            dest_doc = docx.Document(io.BytesIO(current_bytes))
            src_sec = action["src_sec"]

            dest_body = dest_doc.element.body
            sect_pr = dest_body.find(qn("w:sectPr"))

            if act == "append_source":
                cloned = _clone_section_blocks_into_doc(src_doc, src_sec["start_idx"], src_sec["end_idx"], dest_doc)
                insert_pos = list(dest_body).index(sect_pr) if sect_pr is not None else len(dest_body)
                _insert_body_blocks(dest_body, insert_pos, cloned)
            else:
                dest_extracted = extract_sections(current_bytes)
                target_sec = _find_section(dest_extracted["sections"], action["target_section_key"])
                if target_sec is None:
                    cloned = _clone_section_blocks_into_doc(src_doc, src_sec["start_idx"], src_sec["end_idx"], dest_doc)
                    insert_pos = list(dest_body).index(sect_pr) if sect_pr is not None else len(dest_body)
                    _insert_body_blocks(dest_body, insert_pos, cloned)
                else:
                    dest_children = list(dest_body)
                    keep_heading = (
                        dest_children[target_sec["start_idx"]]
                        if (not target_sec["is_preamble"] and target_sec["start_idx"] < target_sec["body_start_idx"] and not src_sec["is_preamble"])
                        else None
                    )
                    cloned = _clone_section_blocks_into_doc(
                        src_doc,
                        src_sec["start_idx"],
                        src_sec["end_idx"],
                        dest_doc,
                        keep_dest_heading_el=keep_heading,
                    )
                    for el in dest_children[target_sec["start_idx"]:target_sec["end_idx"]]:
                        dest_body.remove(el)
                    _insert_body_blocks(dest_body, target_sec["start_idx"], cloned)

            out_buf = io.BytesIO()
            dest_doc.save(out_buf)
            current_bytes = out_buf.getvalue()
            validate_docx_bytes(current_bytes)

    return {
        "merged": True,
        "docx_bytes": current_bytes,
        "plan": plan,
    }
