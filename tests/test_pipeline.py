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


def test_parse_and_chunk_renders_and_ocrs_all_pages_of_merged_mashed_table(monkeypatch, tmp_path):
    """2쪽 이상 병합된 needs_image=True 표 청크는 걸친 모든 쪽을 렌더하고 OCR 보강한다."""
    import rag_mcp.ocr as ocr_mod
    import rag_mcp.pipeline as pipe
    from rag_mcp.pdf_parser import ParsedDoc

    def _mashed_table(page: int, val: str) -> dict:
        return {
            "type": "table",
            "page number": page,
            "number of rows": 1,
            "number of columns": 2,
            "rows": [{
                "cells": [
                    {"row number": 1, "column number": 1, "row span": 1, "column span": 1, "kids": [{"content": val}]},
                    {"row number": 1, "column number": 2, "row span": 1, "column span": 1, "kids": [{"content": "10 20 30"}]},
                ]
            }],
        }

    parsed = ParsedDoc(
        document_id="merged",
        tree={"kids": [_mashed_table(5, "첫쪽"), _mashed_table(6, "둘째쪽"), _mashed_table(7, "셋째쪽")]},
        json_path=tmp_path / "m.json",
        md_path=None,
        parsed_dir=tmp_path,
    )
    rendered_pages: list[set[int]] = []

    def fake_render(pdf_path, document_id, config, pages):
        rendered_pages.append(set(pages))
        out = {}
        for p in sorted(pages):
            img = tmp_path / f"p{p}.png"
            img.write_bytes(b"png")
            out[p] = str(img)
        return out

    class FakeOcr:
        def recognize(self, image_path: Path) -> str:
            return f"OCR-{image_path.stem}"

    monkeypatch.setattr(pipe, "parse_pdf", lambda *a, **k: parsed)
    monkeypatch.setattr(pipe, "render_pages", fake_render)
    monkeypatch.setattr(ocr_mod, "get_ocr_backend", lambda config: (FakeOcr(), None))

    chunks, meta = parse_and_chunk(tmp_path / "m.pdf", "merged", Config(data_dir=tmp_path, ocr_mode="auto"))

    assert len(chunks) == 1
    assert rendered_pages == [{5, 6, 7}]
    assert chunks[0].page == 5
    assert chunks[0].meta["pages"] == [5, 6, 7]
    assert chunks[0].meta["page_end"] == 7
    assert "OCR-p5" in chunks[0].text
    assert "OCR-p6" in chunks[0].text
    assert "OCR-p7" in chunks[0].text
    assert meta["ocr"]["ocr_pages"] == [5, 6, 7]
