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


# --- 검증 보고서 반영 ----------------------------------------------------------
def test_tesseract_unavailable_without_executable(monkeypatch):
    import rag_mcp.ocr as ocr_mod

    monkeypatch.setattr(ocr_mod.shutil, "which", lambda name: None)
    assert ocr_mod.engine_available("tesseract") is False
    # 실행파일이 없으면 tesseract를 골라도 rapidocr로 대체돼야 한다
    engine, warning = select_ocr_engine(Config(ocr_mode="auto", ocr_engine="tesseract"))
    assert engine == "rapidocr" and "tesseract" in warning


def test_rapidocr_failure_skips_when_tesseract_executable_missing(monkeypatch, tmp_path):
    import rag_mcp.ocr as ocr_mod

    def broken_build(self):
        raise OSError("offline")

    monkeypatch.setattr(ocr_mod.RapidOcrBackend, "_build_engine", broken_build)
    monkeypatch.setattr(ocr_mod.shutil, "which", lambda name: None)
    png = tmp_path / "p1.png"
    png.write_bytes(b"x")
    chunks = [Chunk(chunk_id="d::c0", document_id="d", text="a", needs_image=True, page=1, page_image=str(png))]
    _, info = augment_chunks_with_ocr(chunks, Config(data_dir=tmp_path, ocr_mode="auto", ocr_engine="rapidocr"))
    assert info["ocr_applied"] is False
    assert "OCR 생략" in info["ocr_skipped"]


def test_recognize_errors_are_recorded_as_warning(tmp_path):
    class Boom:
        def recognize(self, image_path):
            raise RuntimeError("tesseract is not installed")

    png = tmp_path / "p1.png"
    png.write_bytes(b"x")
    chunks = [Chunk(chunk_id="d::c0", document_id="d", text="a", needs_image=True, page=1, page_image=str(png))]
    _, info = augment_chunks_with_ocr(chunks, Config(ocr_mode="auto"), backend=Boom())
    assert info["ocr_applied"] is False
    assert "1쪽" in info["ocr_warning"] and "tesseract is not installed" in info["ocr_warning"]


def _skewed_box(x, y, w, h, slope):
    """시계 방향으로 기운 상자: x가 커질수록 y가 slope만큼 내려간다."""
    return [[x, y + slope * x], [x + w, y + slope * (x + w)],
            [x + w, y + h + slope * (x + w)], [x, y + h + slope * x]]


def test_join_boxes_handles_skewed_table_rows():
    # 200dpi A4 폭에서 2.5° 기울면 오른쪽 금액 상자가 왼쪽보다 약 60px 낮아진다(행 간격과 비슷).
    slope = 0.0437
    boxes, txts = [], []
    for row, (code, name, amount) in enumerate(
        [("201-01", "사무관리비", "3,000,000원"), ("201-02", "공공운영비", "5,000,000원")]
    ):
        y = 100 + row * 60
        for x, w, t in ((100, 150, code), (400, 250, name), (1300, 250, amount)):
            boxes.append(_skewed_box(x, y, w, 28, slope))
            txts.append(t)
    assert join_boxes_into_lines(boxes, txts) == (
        "201-01 사무관리비 3,000,000원\n201-02 공공운영비 5,000,000원"
    )


def test_join_boxes_small_box_does_not_swallow_neighbour_rows():
    # 큰 상자(제목) 옆 작은 상자가 다음 행 상자를 끌어들이지 않게 줄 높이와 상자 높이 중 작은 쪽 기준.
    boxes = [_box(10, 100, h=60), _box(300, 112, h=20), _box(300, 150, h=20)]
    assert join_boxes_into_lines(boxes, ["제목", "a", "b"]).splitlines() == ["제목 a", "b"]


def test_rapidocr_offline_without_models_fails_fast(monkeypatch, tmp_path):
    import rag_mcp.ocr as ocr_mod

    monkeypatch.setenv("RAG_HF_OFFLINE", "1")
    called = []
    monkeypatch.setattr(ocr_mod.RapidOcrBackend, "_create_engine", lambda self: called.append(1))
    with pytest.raises(RuntimeError, match="doctor --download-ocr-models"):
        RapidOcrBackend(tmp_path).load()
    assert called == [], "오프라인인데 다운로드를 시도함"


def test_rapidocr_rejects_model_with_wrong_sha256(monkeypatch, tmp_path):
    import rag_mcp.ocr as ocr_mod

    for name in ocr_mod.RAPIDOCR_MODEL_FILES:
        (tmp_path / name).write_bytes(b"tampered")
    monkeypatch.setattr(ocr_mod.RapidOcrBackend, "_create_engine", lambda self: object())
    with pytest.raises(RuntimeError, match="SHA-256"):
        RapidOcrBackend(tmp_path).load(allow_download=True)
    assert not any((tmp_path / n).exists() for n in ocr_mod.RAPIDOCR_MODEL_FILES), "불일치 파일을 남김"


def test_rapidocr_model_hashes_match_rapidocr_registry():
    """고정한 SHA-256이 설치된 rapidocr의 모델 목록과 같아야 한다(버전 올릴 때 감지)."""
    pytest.importorskip("rapidocr")
    import importlib.resources

    import yaml

    from rag_mcp.ocr import RAPIDOCR_MODEL_SHA256, RAPIDOCR_MODEL_URLS

    text = importlib.resources.files("rapidocr").joinpath("default_models.yaml").read_text(encoding="utf-8")
    found_hashes = {}
    found_urls = {}

    def walk(node):
        if isinstance(node, dict):
            url = node.get("model_dir")
            if isinstance(url, str) and url.rsplit("/", 1)[-1] in RAPIDOCR_MODEL_SHA256 and "/onnx/" in url:
                name = url.rsplit("/", 1)[-1]
                found_hashes[name] = node.get("SHA256")
                found_urls[name] = url
            for v in node.values():
                walk(v)

    walk(yaml.safe_load(text))
    assert found_hashes == RAPIDOCR_MODEL_SHA256
    assert found_urls == RAPIDOCR_MODEL_URLS


def test_rapidocr_download_verifies_sha256_before_create_engine(monkeypatch, tmp_path):
    """최초 다운로드 시 SHA-256 불일치 파일은 _create_engine(onnxruntime 로드) 전에 차단·삭제된다."""
    import rag_mcp.ocr as ocr_mod

    create_called = []
    monkeypatch.setattr(ocr_mod.RapidOcrBackend, "_create_engine", lambda self: create_called.append(1))

    def fake_fetch(self, url: str, dest_part: Path) -> None:
        dest_part.write_bytes(b"corrupted-onnx-payload")

    monkeypatch.setattr(ocr_mod.RapidOcrBackend, "_fetch_url_to_file", fake_fetch)

    with pytest.raises(RuntimeError, match="SHA-256"):
        RapidOcrBackend(tmp_path).load(allow_download=True)

    assert create_called == [], "해시 불일치 모델이 있는데 엔진 초기화를 호출함"
    assert list(tmp_path.iterdir()) == [], "임시 또는 불일치 파일이 남음"


def test_rapidocr_download_interruption_cleans_temp_file_and_skips_engine(monkeypatch, tmp_path):
    """다운로드 중단 시 임시 파일을 정리하고 대상 파일·엔진 로드를 남기지 않는다."""
    import rag_mcp.ocr as ocr_mod

    create_called = []
    monkeypatch.setattr(ocr_mod.RapidOcrBackend, "_create_engine", lambda self: create_called.append(1))

    def interrupted_fetch(self, url: str, dest_part: Path) -> None:
        dest_part.write_bytes(b"partial-bytes")
        raise ConnectionError("connection reset")

    monkeypatch.setattr(ocr_mod.RapidOcrBackend, "_fetch_url_to_file", interrupted_fetch)

    with pytest.raises(ConnectionError, match="connection reset"):
        RapidOcrBackend(tmp_path).load(allow_download=True)

    assert create_called == []
    assert list(tmp_path.iterdir()) == [], "중단된 임시 파일이 남음"


def test_rapidocr_download_places_verified_models_before_engine_init(monkeypatch, tmp_path):
    """정상 다운로드 시 해시 검증과 원자적 배치가 끝난 뒤에야 _create_engine을 호출한다."""
    import hashlib
    import rag_mcp.ocr as ocr_mod

    payloads = {
        name: f"valid-model-{name}".encode("utf-8")
        for name in ocr_mod.RAPIDOCR_MODEL_FILES
    }
    fake_hashes = {
        name: hashlib.sha256(data).hexdigest()
        for name, data in payloads.items()
    }
    monkeypatch.setattr(ocr_mod, "RAPIDOCR_MODEL_SHA256", fake_hashes)
    monkeypatch.setattr(ocr_mod, "RAPIDOCR_MODEL_FILES", tuple(fake_hashes))

    def fake_fetch(self, url: str, dest_part: Path) -> None:
        name = url.rsplit("/", 1)[-1]
        dest_part.write_bytes(payloads[name])

    monkeypatch.setattr(ocr_mod.RapidOcrBackend, "_fetch_url_to_file", fake_fetch)

    observed_files = []

    def fake_create_engine(self):
        observed_files.extend(sorted(p.name for p in self.model_dir.iterdir()))
        return lambda p: None

    monkeypatch.setattr(ocr_mod.RapidOcrBackend, "_create_engine", fake_create_engine)

    RapidOcrBackend(tmp_path).load(allow_download=True)
    assert observed_files == sorted(fake_hashes)


def test_rapidocr_raises_if_models_still_missing_after_download(monkeypatch, tmp_path):
    import rag_mcp.ocr as ocr_mod

    create_called = []
    monkeypatch.setattr(ocr_mod.RapidOcrBackend, "_download_missing_models", lambda self, missing: None)
    monkeypatch.setattr(ocr_mod.RapidOcrBackend, "_create_engine", lambda self: create_called.append(1))

    with pytest.raises(RuntimeError, match="누락"):
        RapidOcrBackend(tmp_path).load(allow_download=True)
    assert create_called == []


def test_tesseract_engine_available_requires_kor_language(monkeypatch):
    import subprocess
    import rag_mcp.ocr as ocr_mod

    monkeypatch.setattr(ocr_mod.shutil, "which", lambda name: "C:/Tesseract/tesseract.exe")
    monkeypatch.setattr(ocr_mod.importlib.util, "find_spec", lambda name: object())

    def only_eng(*args, **kwargs):
        return subprocess.CompletedProcess(args[0], 0, stdout="List of available languages:\neng\n", stderr="")

    monkeypatch.setattr(ocr_mod.subprocess, "run", only_eng)
    assert ocr_mod.engine_available("tesseract") is False

    def with_kor(*args, **kwargs):
        return subprocess.CompletedProcess(args[0], 0, stdout="List of available languages:\neng\nkor\n", stderr="")

    monkeypatch.setattr(ocr_mod.subprocess, "run", with_kor)
    assert ocr_mod.engine_available("tesseract") is True


def test_tesseract_recognize_closes_image_handle(monkeypatch, tmp_path):
    import sys
    import types

    closed = []

    class FakeImage:
        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc, tb):
            closed.append(True)
            return False

    fake_pil = types.ModuleType("PIL")
    fake_image_mod = types.ModuleType("PIL.Image")
    fake_image_mod.open = lambda p: FakeImage()
    fake_pil.Image = fake_image_mod

    fake_pytesseract = types.ModuleType("pytesseract")
    fake_pytesseract.image_to_string = lambda img, lang="kor+eng": "테스트 텍스트"

    monkeypatch.setitem(sys.modules, "PIL", fake_pil)
    monkeypatch.setitem(sys.modules, "PIL.Image", fake_image_mod)
    monkeypatch.setitem(sys.modules, "pytesseract", fake_pytesseract)

    out = TesseractOcrBackend("kor+eng").recognize(tmp_path / "dummy.png")
    assert out == "테스트 텍스트"
    assert closed == [True]


def test_join_boxes_clamps_extreme_slope():
    # 극단적 기울기(예: 세로쓰기·회전 상자 slope=2.0)가 그대로 적용되면 오른쪽 아래 상자가
    # 윗줄보다 위로 역전된다. slope를 ±0.15로 클램핑하면 위→아래 순서가 보존된다.
    boxes = [
        [[10, 100], [20, 120], [20, 140], [10, 120]],   # slope = +2.0, 상단
        [[800, 500], [810, 520], [810, 540], [800, 520]],  # slope = +2.0, 하단 오른쪽
    ]
    txts = ["상단", "하단"]
    assert join_boxes_into_lines(boxes, txts).splitlines() == ["상단", "하단"]
