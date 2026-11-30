"""OCR — needs_image 페이지 PNG → chunk.text 보강 (검색용). page_image는 vision용으로 유지.

엔진은 RAG_OCR_ENGINE(tesseract | rapidocr). 고른 엔진이 설치돼 있지 않으면 다른 엔진으로
넘어가며 경고를 남기고, 둘 다 없으면 페이지 OCR은 건너뛰고 page_image만 남긴다.
"""
from __future__ import annotations

import importlib.util
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any, Optional, Protocol

from .config import Config
from .metadata import has_amount, has_code
from .models import Chunk
from .ocr_triage import chunk_needs_page_ocr

_OCR_SEP = "\n\n[OCR]\n"
OCR_ENGINES = ("tesseract", "rapidocr")
# 엔진별로 있어야 하는 파이썬 모듈. tesseract는 시스템 실행파일도 필요하지만(doctor가 확인)
# 기존 동작대로 모듈만 본다 — 실행파일이 없으면 recognize 실패 → 빈 OCR로 처리된다.
_ENGINE_MODULES = {
    "tesseract": ("pytesseract", "PIL"),
    "rapidocr": ("rapidocr", "onnxruntime"),
}


# RapidOCR이 첫 사용 때 model_dir로 내려받는 파일(방향 분류기는 끄므로 불필요).
RAPIDOCR_MODEL_FILES = ("ch_PP-OCRv5_det_server.onnx", "korean_PP-OCRv5_rec_mobile.onnx")


def rapidocr_model_dir(config: Config) -> Path:
    """venv 밖(data/models)에 두어 uv sync 재설치에도 모델이 남는다."""
    return config.data_dir / "models" / "rapidocr"


class OcrBackend(Protocol):
    def recognize(self, image_path: Path) -> str: ...


class TesseractOcrBackend:
    def __init__(self, lang: str = "kor+eng"):
        self.lang = lang

    def recognize(self, image_path: Path) -> str:
        try:
            import pytesseract
            from PIL import Image
        except ImportError as e:
            raise RuntimeError(
                "페이지 OCR에 pytesseract/Pillow가 필요합니다: uv sync (--no-group ocr 없이)"
            ) from e
        return pytesseract.image_to_string(Image.open(image_path), lang=self.lang) or ""


def join_boxes_into_lines(boxes: Any, txts: Any) -> str:
    """글자 상자들을 같은 행끼리 왼쪽→오른쪽으로 이어 한 줄로 만든다.

    RapidOCR은 표 한 행(과목코드·과목명·금액)을 상자 여러 개로 돌려준다. 행 단위로 합쳐야
    코드와 금액이 한 줄에 남아 BM25·has_code/has_amount 판정에 유리하다.
    """
    items = []
    for box, txt in zip(boxes if boxes is not None else [], txts or []):
        ys = [float(pt[1]) for pt in box]
        items.append((min(ys), max(ys), min(float(pt[0]) for pt in box), str(txt)))
    if not items:
        return ""
    items.sort(key=lambda it: (it[0] + it[1]) / 2)
    lines: list[list[tuple]] = []
    for it in items:
        cy, h = (it[0] + it[1]) / 2, it[1] - it[0]
        if lines:
            last = lines[-1]
            lcy = sum((x[0] + x[1]) / 2 for x in last) / len(last)
            if abs(cy - lcy) <= h / 2:
                last.append(it)
                continue
        lines.append([it])
    return "\n".join(" ".join(x[3] for x in sorted(line, key=lambda x: x[2])) for line in lines)


class RapidOcrBackend:
    """RapidOCR(onnxruntime) — 검출 PP-OCRv5 server + 인식 PP-OCRv5 한국어 mobile.

    모델은 첫 사용 시 model_dir로 내려받는다(약 100MB). 오프라인 PC는 그 폴더를 미리 복사해 둔다.
    mobile 검출기는 긴 줄을 자주 놓쳐서 server 검출기를 쓴다(docs/research 조사 참고).
    """

    def __init__(self, model_dir: Path, engine: Callable[[str], Any] | None = None):
        self.model_dir = Path(model_dir)
        self._engine = engine

    def load(self):
        """엔진을 만든다(모델이 없으면 이때 내려받음). doctor --download-ocr-models도 이걸 쓴다."""
        if self._engine is None:
            self._engine = self._build_engine()
        return self._engine

    def _build_engine(self):
        try:
            import truststore  # 사내망 TLS 프록시에서 첫 모델 다운로드용(embeddings.py와 같은 이유)

            truststore.inject_into_ssl()
        except ImportError:
            pass
        from rapidocr import LangRec, ModelType, OCRVersion, RapidOCR

        self.model_dir.mkdir(parents=True, exist_ok=True)
        engine = RapidOCR(
            params={
                "Global.model_root_dir": str(self.model_dir),
                "Global.log_level": "warning",
                # 방향 분류기(0/180°)가 숫자 줄을 뒤집어 "3,000,000원"을 "000'000'ε"로 읽은 실측이 있어 끈다.
                # 업무 문서 스캔은 줄 단위로 뒤집힌 경우가 거의 없다.
                "Global.use_cls": False,
                "Det.ocr_version": OCRVersion.PPOCRV5,
                "Det.model_type": ModelType.SERVER,
                "Rec.lang_type": LangRec.KOREAN,
                "Rec.ocr_version": OCRVersion.PPOCRV5,
                "Rec.model_type": ModelType.MOBILE,
            }
        )
        # rapidocr 3.x는 모델을 첫 인식 때 올린다. 여기서 미리 올려야 다운로드·로드 실패가
        # load() 단계에서 드러나 tesseract 대체가 동작한다.
        for name in ("_load_det_model", "_load_rec_model"):
            if hasattr(engine, name):
                getattr(engine, name)()
        return engine

    def recognize(self, image_path: Path) -> str:
        result = self.load()(str(image_path))
        return join_boxes_into_lines(getattr(result, "boxes", None), getattr(result, "txts", None))


def engine_available(engine: str) -> bool:
    return all(importlib.util.find_spec(m) is not None for m in _ENGINE_MODULES[engine])


def select_ocr_engine(
    config: Config, *, available: Callable[[str], bool] = engine_available
) -> tuple[Optional[str], Optional[str]]:
    """(쓸 엔진, 경고). 고른 엔진 → 나머지 엔진 순으로 설치된 첫 엔진을 쓴다."""
    wanted = config.ocr_engine.strip().lower()
    warning = None
    if wanted not in OCR_ENGINES:
        warning = f"RAG_OCR_ENGINE={config.ocr_engine!r}은 지원하지 않음(tesseract|rapidocr)"
        wanted = "rapidocr"
    order = [wanted] + [e for e in OCR_ENGINES if e != wanted]
    for engine in order:
        if available(engine):
            if engine != wanted:
                warning = (warning + "; " if warning else "") + (
                    f"{wanted} 미설치 → {engine}로 대체"
                )
            return engine, warning
    missing = f"OCR 엔진 미설치: {', '.join(order)} — page_image(vision)만 사용"
    return None, (warning + "; " if warning else "") + missing


def get_ocr_backend(
    config: Config, *, available: Callable[[str], bool] = engine_available
) -> tuple[Optional[OcrBackend], Optional[str]]:
    if config.ocr_mode == "off":
        return None, None
    engine, warning = select_ocr_engine(config, available=available)
    if warning:
        print(f"[rag-mcp] OCR 경고: {warning}", file=sys.stderr, flush=True)
    if engine == "rapidocr":
        return RapidOcrBackend(rapidocr_model_dir(config)), warning
    if engine == "tesseract":
        return TesseractOcrBackend(lang=config.ocr_lang), warning
    return None, warning


def _load_rapidocr_or_fallback(
    ocr: RapidOcrBackend, config: Config
) -> tuple[Optional[OcrBackend], Optional[str]]:
    """OCR할 쪽이 있을 때만 모델을 올린다. 실패(오프라인에 모델 없음 등)하면 tesseract로 대체."""
    try:
        ocr.load()
        return ocr, None
    except Exception as e:  # 모델 다운로드·onnxruntime 로드 실패 모두
        reason = f"RapidOCR 모델 준비 실패({e}) — `rag-mcp doctor` 안내 참고"
    fallback = TesseractOcrBackend(lang=config.ocr_lang) if engine_available("tesseract") else None
    reason += " → tesseract로 대체" if fallback is not None else " → OCR 생략"
    print(f"[rag-mcp] OCR 경고: {reason}", file=sys.stderr, flush=True)
    return fallback, reason


def _refresh_chunk_flags(chunk: Chunk) -> None:
    chunk.has_amount = has_amount(chunk.text)
    chunk.has_code = has_code(chunk.text)


def augment_chunks_with_ocr(
    chunks: list[Chunk],
    config: Config,
    *,
    backend: OcrBackend | None = None,
) -> tuple[list[Chunk], dict]:
    """needs_image 청크 PNG OCR → text append. page_image·needs_image는 변경하지 않음."""
    info: dict = {"ocr_applied": False, "ocr_pages": [], "ocr_backend": None, "ocr_skipped": None}
    if config.ocr_mode == "off":
        return chunks, info

    ocr, warning = (backend, None) if backend is not None else get_ocr_backend(config)
    if ocr is None:
        info["ocr_skipped"] = warning or "OCR 엔진 미설치 — page_image(vision)만 사용"
        return chunks, info
    if isinstance(ocr, RapidOcrBackend) and any(
        c.page_image and chunk_needs_page_ocr(c, config) for c in chunks
    ):
        ocr, load_warning = _load_rapidocr_or_fallback(ocr, config)
        warning = "; ".join(w for w in (warning, load_warning) if w) or None
        if ocr is None:
            info["ocr_skipped"] = warning
            return chunks, info
    if warning:
        info["ocr_warning"] = warning

    info["ocr_backend"] = type(ocr).__name__
    page_cache: dict[str, str] = {}
    pages_done: set[int] = set()

    for chunk in chunks:
        if not chunk_needs_page_ocr(chunk, config):
            continue
        img = chunk.page_image
        if not img:
            continue
        key = str(Path(img).resolve()) if Path(img).exists() else str(img)
        if key not in page_cache:
            try:
                page_cache[key] = ocr.recognize(Path(img)).strip()
            except Exception:
                page_cache[key] = ""
        ocr_text = page_cache[key]
        if ocr_text and _OCR_SEP.strip() not in chunk.text:
            chunk.text = chunk.text.rstrip() + _OCR_SEP + ocr_text
            _refresh_chunk_flags(chunk)
            chunk.meta = {**chunk.meta, "ocr_applied": True}
            if chunk.page is not None:
                pages_done.add(chunk.page)

    if page_cache and any(v for v in page_cache.values()):
        info["ocr_applied"] = True
        info["ocr_pages"] = sorted(pages_done)
    return chunks, info
