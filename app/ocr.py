"""Gate OCR delle pagine scansionate.

Il percorso vero è in :mod:`app.ocr_scans` (Mistral OCR via OpenRouter →
Markdown → PDF hardcopy) ed è attivato da ``OCR_SCANS=1`` (o dal vecchio seam
``FEATURE_OCR``). Qui restano l'interruttore e il rilevamento della pagina
senza testo usati dal log della pipeline.
"""

from __future__ import annotations

from pathlib import Path

from .config import Settings


def is_enabled(settings: Settings) -> bool:
    return bool(settings.ocr_scans or settings.feature_ocr)


def page_needs_ocr(pdf_path: str | Path, page: int) -> bool:
    """True se la pagina non contiene testo estraibile.

    Import pigro di PyMuPDF: il modulo resta importabile anche senza dipendenze
    PDF (es. in test minimi).
    """
    try:
        import pymupdf  # noqa: PLC0415
    except Exception:  # pragma: no cover
        return False
    try:
        with pymupdf.open(str(pdf_path)) as doc:
            if page < 0 or page >= doc.page_count:
                return False
            text = doc[page].get_text("text").strip()
            return len(text) < 8
    except Exception:  # pragma: no cover
        return False
