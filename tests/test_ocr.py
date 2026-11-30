"""ocr — needs_image PNG 보강 + Fake backend."""
import os
from pathlib import Path

import pytest

from rag_mcp.config import Config
from rag_mcp.models import Chunk
from rag_mcp.ocr import (
    RapidOcrBackend,
    TesseractOcrBackend,
    augment_chunks_with_ocr,
    get_ocr_backend,
    join_boxes_into_lines,
    select_ocr_engine,
)


class FakeOcrBackend:
    """테스트용 — 경로별 고정 텍스트. 운영 코드에 두지 않는다."""

    def __init__(self, texts: dict[str, str] | None = None):
        self._texts = texts or {}
        self.calls = 0

    def recognize(self, image_path: Path) -> str:
        self.calls += 1
        return self._texts.get(str(image_path), "")


def test_augment_appends_ocr_text_and_refreshes_flags(tmp_path):
    png = tmp_path / "p9.png"
    png.write_bytes(b"\x89PNG\r\n\x1a\n")  # placeholder; FakeOcrBackend ignores content

    chunks = [
        Chunk(
            chunk_id="d::c0", document_id="d", text="뭉친표",
            needs_image=True, page=9, page_image=str(png), is_table=True,
        ),
        Chunk(
            chunk_id="d::c1", document_id="d", text="본문",
            needs_image=False, page=1,
        ),
    ]
    cfg = Config(ocr_mode="auto")
    backend = FakeOcrBackend({str(png): "201-01 한도 50,000,000원"})

    out, info = augment_chunks_with_ocr(chunks, cfg, backend=backend)
    assert "[OCR]" in out[0].text
    assert "201-01" in out[0].text
    assert out[0].has_code is True
    assert out[0].has_amount is True
    assert out[0].page_image == str(png)  # vision 경로 유지
    assert out[1].text == "본문"
    assert info["ocr_applied"] is True
    assert 9 in info["ocr_pages"]


def test_augment_skips_when_off():
    chunks = [
        Chunk(chunk_id="d::c0", document_id="d", text="t", needs_image=True, page_image="/x.png"),
    ]
    cfg = Config(ocr_mode="off")
    out, info = augment_chunks_with_ocr(chunks, cfg, backend=FakeOcrBackend())
    assert out[0].text == "t"
    assert info["ocr_applied"] is False


def test_augment_deduplicates_page_ocr(tmp_path):
    png = tmp_path / "p5.png"
    png.write_bytes(b"x")
    path = str(png)
    chunks = [
        Chunk(chunk_id="d::c0", document_id="d", text="a", needs_image=True, page=5, page_image=path),
        Chunk(chunk_id="d::c1", document_id="d", text="b", needs_image=True, page=5, page_image=path),
    ]
    backend = FakeOcrBackend({path: "shared ocr"})
    cfg = Config(ocr_mode="auto")
    augment_chunks_with_ocr(chunks, cfg, backend=backend)
    assert backend.calls == 1


# --- 엔진 선택(RAG_OCR_ENGINE) -------------------------------------------------


def _avail(*names):
    return lambda engine: engine in names


def test_select_engine_uses_configured_engine_when_installed():
    cfg = Config(ocr_mode="auto", ocr_engine="rapidocr")
    assert select_ocr_engine(cfg, available=_avail("tesseract", "rapidocr")) == ("rapidocr", None)
    cfg = Config(ocr_mode="auto", ocr_engine="tesseract")
    assert select_ocr_engine(cfg, available=_avail("tesseract", "rapidocr")) == ("tesseract", None)


def test_select_engine_falls_back_with_warning():
    cfg = Config(ocr_mode="auto", ocr_engine="rapidocr")
    engine, warning = select_ocr_engine(cfg, available=_avail("tesseract"))
    assert engine == "tesseract"
    assert "rapidocr" in warning and "tesseract" in warning


def test_select_engine_none_when_nothing_installed():
    cfg = Config(ocr_mode="auto", ocr_engine="rapidocr")
    engine, warning = select_ocr_engine(cfg, available=_avail())
    assert engine is None
    assert "rapidocr" in warning


def test_select_engine_unknown_value_warns_and_uses_default_order():
    cfg = Config(ocr_mode="auto", ocr_engine="easyocr")
    engine, warning = select_ocr_engine(cfg, available=_avail("tesseract", "rapidocr"))
    assert engine in {"tesseract", "rapidocr"}
    assert "easyocr" in warning


def test_get_ocr_backend_builds_selected_backend():
    cfg = Config(ocr_mode="auto", ocr_engine="rapidocr")
    backend, _ = get_ocr_backend(cfg, available=_avail("rapidocr"))
    assert isinstance(backend, RapidOcrBackend)
    backend, warning = get_ocr_backend(cfg, available=_avail("tesseract"))
    assert isinstance(backend, TesseractOcrBackend)
    assert warning
    assert get_ocr_backend(Config(ocr_mode="off"), available=_avail("tesseract")) == (None, None)


def test_augment_records_fallback_warning(monkeypatch, tmp_path):
    import rag_mcp.ocr as ocr_mod

    png = tmp_path / "p1.png"
    png.write_bytes(b"x")
    chunks = [Chunk(chunk_id="d::c0", document_id="d", text="a", needs_image=True, page=1, page_image=str(png))]
    fake = FakeOcrBackend({str(png): "인식"})
    monkeypatch.setattr(ocr_mod, "get_ocr_backend", lambda cfg: (fake, "rapidocr 미설치 → tesseract 사용"))
    _, info = augment_chunks_with_ocr(chunks, Config(ocr_mode="auto"))
    assert info["ocr_applied"] is True
    assert info["ocr_warning"] == "rapidocr 미설치 → tesseract 사용"


def test_augment_skipped_message_names_engine(monkeypatch):
    import rag_mcp.ocr as ocr_mod

    monkeypatch.setattr(ocr_mod, "get_ocr_backend", lambda cfg: (None, "OCR 엔진 미설치: rapidocr, tesseract"))
    chunks = [Chunk(chunk_id="d::c0", document_id="d", text="a", needs_image=True, page_image="/x.png")]
    _, info = augment_chunks_with_ocr(chunks, Config(ocr_mode="auto"))
    assert info["ocr_applied"] is False
    assert "rapidocr" in info["ocr_skipped"]


def _box(x, y, w=100, h=20):
    return [[x, y], [x + w, y], [x + w, y + h], [x, y + h]]


def test_join_boxes_groups_same_row_left_to_right():
    # 표 한 행(코드·과목명·금액)이 상자 3개로 나와도 한 줄로 합쳐야 BM25에서 같이 걸린다.
    boxes = [_box(400, 102), _box(10, 100), _box(200, 98), _box(10, 140)]
    txts = ["3,000,000", "201-01", "사무관리비", "다음 줄"]
    assert join_boxes_into_lines(boxes, txts) == "201-01 사무관리비 3,000,000\n다음 줄"


def test_join_boxes_empty():
    assert join_boxes_into_lines([], []) == ""


def test_rapidocr_backend_uses_injected_engine(tmp_path):
    class Result:
        boxes = [_box(10, 10)]
        txts = ("과목코드",)

    calls = []
    backend = RapidOcrBackend(model_dir=tmp_path, engine=lambda p: calls.append(p) or Result())
    assert backend.recognize(tmp_path / "a.png") == "과목코드"
    assert calls == [str(tmp_path / "a.png")]


@pytest.mark.skipif(not os.environ.get("RAG_TEST_REAL_OCR"), reason="RAG_TEST_REAL_OCR=1 일 때만 실제 엔진 실행")
@pytest.mark.parametrize("engine", ["tesseract", "rapidocr"])
def test_real_engine_reads_code_and_amount(engine, tmp_path):
    from PIL import Image, ImageDraw, ImageFont

    img = Image.new("L", (900, 120), 255)
    font = ImageFont.truetype("C:/Windows/Fonts/malgun.ttf", 40)
    ImageDraw.Draw(img).text((20, 30), "사무관리비 201-01 3,000,000원", font=font)
    png = tmp_path / "line.png"
    img.save(png)
    backend, warning = get_ocr_backend(Config(ocr_mode="auto", ocr_engine=engine))
    assert warning is None, warning
    text = backend.recognize(png)
    assert "201-01" in text and "3,000,000" in text


def test_rapidocr_load_failure_falls_back_to_tesseract(monkeypatch, tmp_path):
    """오프라인 PC에 모델이 없으면 모든 쪽이 빈 OCR이 되지 않게 tesseract로 넘어가야 한다."""
    import rag_mcp.ocr as ocr_mod

    def broken_build(self):
        raise OSError("network unreachable")

    monkeypatch.setattr(ocr_mod.RapidOcrBackend, "_build_engine", broken_build)
    monkeypatch.setattr(ocr_mod, "engine_available", lambda engine: True)
    fake_tess = FakeOcrBackend()
    monkeypatch.setattr(ocr_mod, "TesseractOcrBackend", lambda lang: fake_tess)
    png = tmp_path / "p1.png"
    png.write_bytes(b"x")
    chunks = [Chunk(chunk_id="d::c0", document_id="d", text="a", needs_image=True, page=1, page_image=str(png))]

    _, info = augment_chunks_with_ocr(chunks, Config(data_dir=tmp_path, ocr_mode="auto", ocr_engine="rapidocr"))

    assert fake_tess.calls == 1
    assert "RapidOCR" in info["ocr_warning"] and "network unreachable" in info["ocr_warning"]


def test_rapidocr_not_loaded_when_no_page_needs_ocr(monkeypatch, tmp_path):
    import rag_mcp.ocr as ocr_mod

    def must_not_build(self):
        raise AssertionError("모델을 불필요하게 로드함")

    monkeypatch.setattr(ocr_mod.RapidOcrBackend, "_build_engine", must_not_build)
    monkeypatch.setattr(ocr_mod, "engine_available", lambda engine: True)
    chunks = [Chunk(chunk_id="d::c0", document_id="d", text="본문", needs_image=False, page=1)]
    _, info = augment_chunks_with_ocr(chunks, Config(data_dir=tmp_path, ocr_mode="auto", ocr_engine="rapidocr"))
    assert info["ocr_applied"] is False
