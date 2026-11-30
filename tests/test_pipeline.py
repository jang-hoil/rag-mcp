"""pipeline 통합 테스트 — parse_and_chunk end-to-end."""
from __future__ import annotations

import glob
import os
from pathlib import Path

import pytest

from rag_mcp.config import Config
from rag_mcp.pipeline import parse_and_chunk

# 실제 샘플 문서는 저장소에 없다. 로컬 샘플로 돌리려면 RAG_TEST_SAMPLE_DOC 을 지정한다.
DOC_ID = os.environ.get("RAG_TEST_SAMPLE_DOC", "sample_budget_doc")
PDF = f"data/{DOC_ID}.pdf"


@pytest.fixture
def cfg(tmp_path):
    # parsed 산출물은 원본 data/ 사용, pages/manifest는 tmp
    base = Path(__file__).resolve().parents[1] / "data"
    return Config(data_dir=base)


def test_parse_and_chunk_from_cached_parsed(cfg):
    if not glob.glob(str(cfg.parsed_doc_dir(DOC_ID) / "*.json")):
        pytest.skip("parsed 산출물 없음")
    if not Path(PDF).exists():
        pytest.skip("샘플 PDF 없음")

    chunks, meta = parse_and_chunk(PDF, DOC_ID, cfg, fiscal_year=2026)
    assert len(chunks) >= 50
    assert meta.get("fiscal_year") == 2026
    assert meta.get("doc_name")

    mashed = [c for c in chunks if c.needs_image]
    if mashed:
        assert mashed[0].page_image
        assert Path(mashed[0].page_image).exists()


def test_parse_and_chunk_keeps_ocr_warning_only_info(monkeypatch, tmp_path):
    """대체 경고만 있는 OCR 결과(적용·생략 없음)도 meta.ocr에 남아야 한다."""
    import types

    import rag_mcp.pipeline as pipe

    parsed = types.SimpleNamespace(parsed_dir=tmp_path)
    monkeypatch.setattr(pipe, "parse_pdf", lambda *a, **k: parsed)
    monkeypatch.setattr(pipe, "extract_doc_meta", lambda *a, **k: {"doc_name": "x"})
    monkeypatch.setattr(pipe, "build_chunks", lambda *a, **k: [])
    info = {"ocr_applied": False, "ocr_skipped": None, "ocr_warning": "rapidocr 미설치 → tesseract로 대체"}
    monkeypatch.setattr(pipe, "augment_chunks_with_ocr", lambda chunks, config: (chunks, info))

    _, meta = parse_and_chunk(tmp_path / "a.pdf", "a", Config(data_dir=tmp_path))
    assert meta["ocr"]["ocr_warning"] == info["ocr_warning"]
