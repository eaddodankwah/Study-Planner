"""Upload validation and text extraction for ExamIntel documents.

Text-based extraction only; scanned PDFs and images are reported clearly
instead of being silently discarded. OCR is a documented deployment boundary.
"""

import io
import os
import re
import zipfile
from xml.etree import ElementTree

from werkzeug.utils import secure_filename

from ai import files as ai_files

from . import config

_XML_TEXT = re.compile(r"<a:t>(.*?)</a:t>", re.DOTALL)


def validate_upload(filename, content):
    """Return a user-safe error string, or None when the upload is acceptable."""
    name = secure_filename(filename or "")
    if not name:
        return "Choose a file with a valid name."
    ext = name.rsplit(".", 1)[-1].lower() if "." in name else ""
    if ext not in config.ALLOWED_EXTENSIONS:
        return "Unsupported file type. Use PDF, DOCX, PPTX, TXT, CSV, JSON, PNG or JPG."
    if not content:
        return "That file is empty."
    if len(content) > config.MAX_UPLOAD_BYTES:
        return f"Files must be smaller than {config.MAX_UPLOAD_BYTES // (1024 * 1024)} MB."
    if ext == "pdf" and not content.lstrip().startswith(b"%PDF"):
        return "That file does not look like a real PDF."
    if ext in {"docx", "pptx"} and not content.startswith(b"PK"):
        return f"That file does not look like a real {ext.upper()} document."
    return None


def _pptx_text(content):
    """Extract slide text from a PPTX without requiring python-pptx."""
    slides = []
    try:
        with zipfile.ZipFile(io.BytesIO(content)) as archive:
            names = sorted(
                (n for n in archive.namelist()
                 if re.fullmatch(r"ppt/slides/slide\d+\.xml", n)),
                key=lambda n: int(re.search(r"slide(\d+)", n).group(1)),
            )
            for name in names:
                raw = archive.read(name).decode("utf-8", errors="replace")
                parts = [_unescape(m) for m in _XML_TEXT.findall(raw)]
                slides.append(" ".join(p for p in parts if p.strip()))
    except (zipfile.BadZipFile, KeyError, ValueError) as exc:
        return "", f"Could not read this PowerPoint file: {exc}"
    return "\n\n".join(slides), ""


def _unescape(value):
    return (value.replace("&amp;", "&").replace("&lt;", "<").replace("&gt;", ">")
            .replace("&quot;", '"').replace("&apos;", "'"))


def extract(filename, content):
    """Return {kind, text, note, units, unit_label} for a validated upload."""
    name = os.path.basename(filename or "")
    ext = name.rsplit(".", 1)[-1].lower() if "." in name else ""
    if ext == "pptx":
        text, error = _pptx_text(content)
        slides = text.count("\n\n") + 1 if text else 0
        return {
            "kind": "pptx", "text": text[:config.MAX_TEXT_CHARS],
            "note": error or ("" if text else "No readable text was found in the slides."),
            "units": slides, "unit_label": "slides",
        }
    result = ai_files.extract_text(name, content, name)
    if result["kind"] == "image":
        note = "Images are stored but not OCR'd. Add the text as a TXT file for analysis."
        return {"kind": "image", "text": "", "note": note, "units": 0, "unit_label": "images"}
    units = 0
    unit_label = "pages" if ext == "pdf" else "files"
    if ext == "pdf":
        try:
            import PyPDF2
            units = len(PyPDF2.PdfReader(io.BytesIO(content)).pages)
        except Exception:  # noqa: BLE001 - count is advisory
            units = 0
    return {
        "kind": result["kind"], "text": (result["text"] or "")[:config.MAX_TEXT_CHARS],
        "note": result.get("note", ""), "units": units, "unit_label": unit_label,
    }
