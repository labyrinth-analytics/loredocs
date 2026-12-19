"""Text extraction helpers for LoreDocs documents (split out of storage.py, SH-108960)."""

from pathlib import Path
from typing import List, Optional, Tuple

# Decompressed-size cap for a single worksheet XML member during the formula
# scan (SH-106862 #1). Real worksheets are a few MB; this only bounds a
# crafted zip-bomb member.
_XLSX_MEMBER_MAX_UNCOMPRESSED = 128 * 1024 * 1024  # 128 MB per worksheet XML


# ---------------------------------------------------------------------------
# Text extraction helpers
# ---------------------------------------------------------------------------

# Suffixes extract_text reads directly as UTF-8 text.
TEXT_NATIVE_SUFFIXES = (
    ".txt", ".md", ".csv", ".html", ".htm", ".json", ".xml",
    ".py", ".js", ".ts", ".sql", ".yaml", ".yml", ".toml",
    ".ini", ".cfg", ".conf", ".log", ".sh", ".bat", ".ps1",
)

# Rich document suffixes extract_text handles via format-specific libraries.
RICH_DOCUMENT_SUFFIXES = (".pdf", ".docx", ".xlsx", ".pptx")


def extraction_supported(suffix: str) -> bool:
    """True when extract_text can produce searchable text for this suffix.

    SH-106649: the single answer to "can a file of this type be ingested by
    path?" -- server.py path-based add/update consult this instead of
    re-listing the suffixes extract_text understands.
    """
    return suffix.lower() in TEXT_NATIVE_SUFFIXES or suffix.lower() in RICH_DOCUMENT_SUFFIXES


def _xlsx_has_formulas(file_path: Path) -> bool:
    """True when any worksheet XML inside the workbook carries a formula tag.

    A raw byte scan of the zip members is far cheaper than a second XML parse,
    so the formula fallback pass in _extract_xlsx only runs when it can
    change the output. Each worksheet member is streamed in fixed chunks (not
    read whole via zf.read) and stops at a decompressed-byte cap, so a crafted
    .xlsx whose worksheet XML decompresses to an absurd size cannot exhaust
    memory (SH-106862 #1).
    """
    import zipfile
    with zipfile.ZipFile(str(file_path)) as zf:
        for name in zf.namelist():
            if name.startswith("xl/worksheets/") and name.endswith(".xml"):
                if _zip_member_has_formula(zf, name, _XLSX_MEMBER_MAX_UNCOMPRESSED):
                    return True
    return False


def _zip_member_has_formula(zf, name: str, max_bytes: int) -> bool:
    """Stream zip member ``name`` and return True when it holds a formula tag.

    Reads fixed-size chunks so the member is never fully materialized in
    memory, and returns False (no formula) once ``max_bytes`` decompressed
    bytes have been scanned -- a bounded degrade for an absurdly large
    worksheet member. The two-byte tail carries across chunk boundaries so a
    ``<f>`` / ``<f `` tag split between chunks is still detected.
    """
    tail = b""
    total = 0
    with zf.open(name) as fh:
        while True:
            chunk = fh.read(65536)
            if not chunk:
                break
            total += len(chunk)
            if total > max_bytes:
                return False
            blob = tail + chunk
            if b"<f>" in blob or b"<f " in blob:
                return True
            tail = blob[-2:]
    return False


def _xlsx_row_cells(values_row, formulas_row) -> List[str]:
    """Render one worksheet row as strings, trailing blanks removed.

    Formula-cell policy (SH-106651): the cached result wins when the file has
    one (``data_only=True`` pass). A formula cell with no cached value -- a
    workbook saved by openpyxl or any writer that does not recalculate --
    falls back to the formula text itself (``=SUM(A1:A3)``) so the cell is
    still searchable instead of extracting as empty.
    """
    cells: List[str] = []
    for idx, value in enumerate(values_row):
        if value is None and formulas_row is not None and idx < len(formulas_row):
            formula = formulas_row[idx]
            if isinstance(formula, str) and formula.startswith("="):
                value = formula
        cells.append("" if value is None else str(value))
    # Sparse sheets pad every row to the widest column; drop the trailing
    # blanks so a two-value row does not end in a run of tab characters.
    while cells and cells[-1] == "":
        cells.pop()
    return cells


def _extract_xlsx(file_path: Path) -> str:
    import openpyxl
    wb_values = openpyxl.load_workbook(str(file_path), read_only=True, data_only=True)
    wb_formulas = None
    if _xlsx_has_formulas(file_path):
        wb_formulas = openpyxl.load_workbook(str(file_path), read_only=True, data_only=False)
    try:
        text_parts = []
        for sheet_name in wb_values.sheetnames:
            ws_values = wb_values[sheet_name]
            text_parts.append(f"[Sheet: {sheet_name}]")
            values_rows = ws_values.iter_rows(values_only=True)
            if wb_formulas is not None:
                formula_rows = wb_formulas[sheet_name].iter_rows(values_only=True)
            else:
                formula_rows = None
            for values_row in values_rows:
                formulas_row = next(formula_rows, None) if formula_rows is not None else None
                cells = _xlsx_row_cells(values_row, formulas_row)
                if cells:
                    text_parts.append("\t".join(cells))
        return "\n".join(text_parts)
    finally:
        wb_values.close()
        if wb_formulas is not None:
            wb_formulas.close()


def _extract_pdf(file_path: Path) -> str:
    import pdfplumber
    text_parts = []
    with pdfplumber.open(file_path) as pdf:
        for page in pdf.pages:
            page_text = page.extract_text()
            if page_text:
                text_parts.append(page_text)
    return "\n\n".join(text_parts)


def _extract_docx(file_path: Path) -> str:
    import docx
    doc = docx.Document(str(file_path))
    return "\n\n".join(p.text for p in doc.paragraphs if p.text.strip())


def _extract_pptx(file_path: Path) -> str:
    from pptx import Presentation
    prs = Presentation(str(file_path))
    text_parts = []
    for i, slide in enumerate(prs.slides, 1):
        text_parts.append(f"[Slide {i}]")
        for shape in slide.shapes:
            if shape.has_text_frame:
                for paragraph in shape.text_frame.paragraphs:
                    text = paragraph.text.strip()
                    if text:
                        text_parts.append(text)
    return "\n\n".join(text_parts)


_RICH_EXTRACTORS = {
    ".pdf": _extract_pdf,
    ".docx": _extract_docx,
    ".xlsx": _extract_xlsx,
    ".pptx": _extract_pptx,
}


def _rich_text_is_empty(suffix: str, text: str) -> bool:
    """True when a rich-format extraction carries nothing but its own markers.

    An xlsx with only ``[Sheet: ...]`` lines or a pptx with only ``[Slide N]``
    lines parsed fine but yielded no searchable content.
    """
    if suffix == ".xlsx":
        lines = [ln for ln in text.splitlines() if ln.strip()]
        return all(ln.startswith("[Sheet: ") for ln in lines)
    if suffix == ".pptx":
        lines = [ln for ln in text.splitlines() if ln.strip()]
        return all(ln.startswith("[Slide ") for ln in lines)
    return not text.strip()


def extract_text_with_status(file_path: Path,
                             display_name: Optional[str] = None) -> Tuple[str, Optional[str]]:
    """Extract searchable text and report when extraction did not succeed.

    Returns ``(text, warning)``. ``warning`` is None on success, otherwise a
    one-line explanation. For rich documents (PDF, DOCX, XLSX, PPTX) a parse
    failure or a parse that yields no text both produce a warning instead of
    an indistinguishable empty string (SH-106651). Text-native formats warn
    only when the file cannot be read. Binary/image/audio formats return
    ``("", None)``: no extraction is attempted, so none failed.

    ``display_name`` is the name used in the warning; storage callers pass
    the document's original filename because the file on disk is always
    ``current{ext}``.
    """
    suffix = file_path.suffix.lower()
    display_name = display_name or file_path.name

    if suffix in TEXT_NATIVE_SUFFIXES:
        try:
            return file_path.read_text(encoding="utf-8", errors="replace"), None
        except Exception as exc:
            return "", f"text extraction failed for {display_name}: {exc.__class__.__name__}: {exc}"

    extractor = _RICH_EXTRACTORS.get(suffix)
    if extractor is None:
        return "", None

    try:
        text = extractor(file_path)
    except Exception as exc:
        return "", f"text extraction failed for {display_name}: {exc.__class__.__name__}: {exc}"
    if _rich_text_is_empty(suffix, text):
        return text, f"text extraction produced no text for {display_name}"
    return text, None


def extract_text(file_path: Path) -> str:
    """Extract searchable text from a file based on its extension.

    For text-native formats, reads the file directly.
    For rich documents (PDF, DOCX, XLSX, PPTX), uses appropriate libraries.
    For binary/image/audio files, returns empty string (no extraction in v1).
    Callers that need to know WHY the text is empty use
    ``extract_text_with_status``.
    """
    return extract_text_with_status(file_path)[0]
