"""pdf_parser 테스트 — OpenDataLoader 변환 산출물 구조/표 셀 골든.

이미 변환된 data/parsed/{id}/ 산출물을 재사용한다(없으면 skip — Java/ODL 미가용 환경 대비).
표 셀은 JSON에서 추출되며 row/column span 정보가 보존됨을 검증한다.
"""
from __future__ import annotations

import os
from pathlib import Path

import pytest

from rag_mcp.config import Config, load_config
from rag_mcp.pdf_parser import cell_text, parse_pdf

# 실제 샘플 문서는 저장소에 없다. 로컬 샘플로 돌리려면 RAG_TEST_SAMPLE_DOC 을 지정한다.
DOC_ID = os.environ.get("RAG_TEST_SAMPLE_DOC", "sample_budget_doc")
PDF = f"data/{DOC_ID}.pdf"


@pytest.fixture(scope="module")
def parsed():
    cfg = load_config()
    out_dir = cfg.parsed_doc_dir(DOC_ID)
    import glob

    if not glob.glob(str(out_dir / "*.json")):
        pytest.skip("parsed 산출물 없음(ODL/Java 미실행). pipeline 통합 테스트에서 생성됨.")
    # force=False → 기존 JSON 로드(재변환 없음)
    return parse_pdf(PDF, DOC_ID, cfg, force=False)


def test_num_pages(parsed):
    assert parsed.num_pages == 107


def test_tables_have_grid_with_span(parsed):
    tables = [b for b in parsed.iter_blocks() if b.get("type") == "table"]
    assert len(tables) >= 50
    t = tables[0]
    assert t.get("number of rows") and t.get("number of columns")
    # 셀에 행/열 + span 정보 존재(JSON에서 격자 재구성 가능)
    cell = t["rows"][0]["cells"][0]
    for key in ("row number", "column number", "row span", "column span"):
        assert key in cell


def test_cell_text_golden(parsed):
    """제·개정이력 표의 헤더 셀 텍스트가 JSON에서 정확히 추출된다."""
    texts = set()
    for b in parsed.iter_blocks():
        if b.get("type") == "table":
            for row in b["rows"]:
                for c in row["cells"]:
                    texts.add(cell_text(c))
    assert "개정번호" in texts
    assert "작성자" in texts


def test_force_parse_selects_json_changed_by_current_conversion(monkeypatch, tmp_path):
    cfg = Config(data_dir=tmp_path / "data", ocr_mode="off")
    pdf = tmp_path / "new.pdf"
    pdf.write_bytes(b"%PDF-1.7\n")
    out = cfg.parsed_doc_dir("same")
    out.mkdir(parents=True)
    (out / "a-old.json").write_text('{"title":"old","kids":[]}', encoding="utf-8")

    def fake_convert(**kwargs):
        target = Path(kwargs["output_dir"]) / "z-new.json"
        target.write_text('{"title":"new","kids":[]}', encoding="utf-8")

    monkeypatch.setattr("opendataloader_pdf.convert", fake_convert)
    parsed = parse_pdf(pdf, "same", cfg, force=True)
    assert parsed.title == "new"
    assert parsed.json_path.name == "z-new.json"
    assert not (out / "a-old.json").exists()


def test_force_parse_cleans_up_stale_json_and_md_from_previous_filename(monkeypatch, tmp_path):
    cfg = Config(data_dir=tmp_path / "data", ocr_mode="off")
    pdf = tmp_path / "v2.pdf"
    pdf.write_bytes(b"%PDF-1.7\n")
    out = cfg.parsed_doc_dir("same")
    out.mkdir(parents=True)
    (out / "v1.json").write_text('{"title":"v1","kids":[]}', encoding="utf-8")
    (out / "v1.md").write_text("# v1", encoding="utf-8")

    def fake_convert(**kwargs):
        (Path(kwargs["output_dir"]) / "v2.json").write_text('{"title":"v2","kids":[]}', encoding="utf-8")
        (Path(kwargs["output_dir"]) / "v2.md").write_text("# v2", encoding="utf-8")

    monkeypatch.setattr("opendataloader_pdf.convert", fake_convert)
    parsed = parse_pdf(pdf, "same", cfg, force=True)

    assert parsed.json_path.name == "v2.json"
    assert parsed.md_path is not None and parsed.md_path.name == "v2.md"
    assert sorted(p.name for p in out.glob("*.json")) == ["v2.json"]
    assert sorted(p.name for p in out.glob("*.md")) == ["v2.md"]


def test_force_parse_requires_json_from_current_conversion(monkeypatch, tmp_path):
    cfg = Config(data_dir=tmp_path / "data", ocr_mode="off")
    pdf = tmp_path / "new.pdf"
    pdf.write_bytes(b"%PDF-1.7\n")
    out = cfg.parsed_doc_dir("same")
    out.mkdir(parents=True)
    (out / "old.json").write_text('{"title":"old","kids":[]}', encoding="utf-8")

    monkeypatch.setattr("opendataloader_pdf.convert", lambda **kwargs: None)

    with pytest.raises(RuntimeError, match="현재 변환"):
        parse_pdf(pdf, "same", cfg, force=True)


def test_parse_pdf_rejects_directory_and_non_pdf_file(tmp_path):
    cfg = Config(data_dir=tmp_path / "data", ocr_mode="off")
    folder = tmp_path / "not_a_file"
    folder.mkdir()
    with pytest.raises(FileNotFoundError):
        parse_pdf(folder, "same", cfg)

    txt = tmp_path / "plain.txt"
    txt.write_text("hello world", encoding="utf-8")
    with pytest.raises(ValueError, match="%PDF-"):
        parse_pdf(txt, "same", cfg)
