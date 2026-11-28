"""Test del percorso OCR nel motore del servizio (Mistral → Markdown)."""

from __future__ import annotations

from pathlib import Path
from unittest import mock

import pymupdf
import pytest

from app import ocr_scans
from app.engine import CloneEngine


def _blank_pdf(path: Path) -> Path:
    doc = pymupdf.open()
    doc.new_page(width=400, height=400)
    doc.save(str(path))
    doc.close()
    return path


def _png() -> bytes:
    pix = pymupdf.Pixmap(pymupdf.csRGB, pymupdf.IRect(0, 0, 2, 2), 0)
    pix.clear_with(180)
    return pix.tobytes("png")


def _engine(tmp_path: Path, *, enabled: bool = True) -> tuple[CloneEngine, Path, str]:
    src = _blank_pdf(tmp_path / "scan.pdf")
    fake = tmp_path / "pdf2zh_next"
    fake.write_text("#!/bin/sh\n")
    engine = CloneEngine(
        tmp_path / "cache",
        pdf2zh_bin=fake,
        ocr_config=ocr_scans.OcrConfig("chiave"),
        ocr_enabled=enabled,
    )
    return engine, src, engine.compute_doc_key(src)


def test_scanned_page_becomes_markdown_and_hardcopy(tmp_path):
    engine, src, key = _engine(tmp_path)
    image = ocr_scans.OcrImage(
        filename="img_0.png", data=_png(), caption="Figura 1"
    )
    with mock.patch.object(
        ocr_scans,
        "ocr_page",
        return_value=ocr_scans.OcrPage(
            markdown="Hello scanned page", images=[image]
        ),
    ) as ocr, mock.patch.object(
        ocr_scans, "translate_markdown", side_effect=lambda text, *a, **k: text.upper()
    ), mock.patch.object(engine, "_run_engine") as run:
        out = engine.translate_page(src, key, 0, "bing", "en", "it")

    ocr.assert_called_once()
    run.assert_not_called()  # niente pdf2zh/BabelDOC sulla scansione
    assert out.is_file()
    assert engine._ocr_tag() in str(out)
    md = engine.markdown_path(key, 0, "bing", "en", "it")
    assert md is not None
    text = md.read_text(encoding="utf-8")
    assert "## Figure" in text
    with pymupdf.open(str(out)) as doc:
        page = doc[0]
        assert "HELLO SCANNED PAGE" in "".join(p.get_text() for p in doc)
        assert len(page.get_images()) >= 1


def test_declined_ocr_keeps_original(tmp_path):
    engine, src, key = _engine(tmp_path, enabled=False)
    with mock.patch.object(ocr_scans, "ocr_page") as ocr:
        out = engine.translate_page(src, key, 0, "bing", "en", "it")
    ocr.assert_not_called()
    split = engine.split_path(key, 0)
    assert out.read_bytes() == split.read_bytes()


def test_existing_markdown_is_reused(tmp_path):
    engine, src, key = _engine(tmp_path)
    page = ocr_scans.OcrPage(
        markdown="Cached text",
        images=[ocr_scans.OcrImage(filename="img_0.png", data=_png())],
    )
    ocr_scans.write_ocr_page(
        page,
        engine.ocr_markdown_path(key, 0),
        engine.ocr_assets_dir(key, 0),
    )
    with mock.patch.object(ocr_scans, "ocr_page") as ocr, mock.patch.object(
        ocr_scans, "translate_markdown", side_effect=lambda text, *a, **k: text
    ):
        out = engine.translate_page(src, key, 0, "bing", "en", "it")
    ocr.assert_not_called()
    assert out.is_file()


def test_ocr_error_propagates(tmp_path):
    engine, src, key = _engine(tmp_path)
    with mock.patch.object(
        ocr_scans,
        "ocr_page",
        side_effect=ocr_scans.OcrError("no_credits", "credito finito"),
    ):
        with pytest.raises(ocr_scans.OcrError):
            engine.translate_page(src, key, 0, "bing", "en", "it")


def test_ocr_settings_defaults_and_override(monkeypatch, tmp_path):
    from app.config import Settings

    for name in ("OCR_SCANS", "OCR_MODEL", "DATA_DIR"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    settings = Settings.from_env()
    assert settings.ocr_scans is False
    assert settings.ocr_model == "google/gemini-2.5-flash-lite"

    monkeypatch.setenv("OCR_SCANS", "1")
    monkeypatch.setenv("OCR_MODEL", "vendor/ocr-model")
    settings = Settings.from_env()
    assert settings.ocr_scans is True
    assert settings.ocr_model == "vendor/ocr-model"
