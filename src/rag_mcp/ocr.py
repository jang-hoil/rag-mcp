"""OCR — needs_image 페이지 PNG → chunk.text 보강 (검색용). page_image는 vision용으로 유지.

엔진은 RAG_OCR_ENGINE(tesseract | rapidocr). 고른 엔진이 설치돼 있지 않으면 다른 엔진으로
넘어가며 경고를 남기고, 둘 다 없으면 페이지 OCR은 건너뛰고 page_image만 남긴다.
"""
from __future__ import annotations

import hashlib
import importlib.util
import os
import shutil
import statistics
import subprocess
import sys
import uuid
from collections.abc import Callable
from pathlib import Path
from typing import Any, Optional, Protocol

from .config import Config
from .metadata import has_amount, has_code
from .models import Chunk
from .ocr_triage import chunk_needs_page_ocr

_OCR_SEP = "\n\n[OCR]\n"
_MAX_DESKEW_SLOPE = 0.15  # 약 ±8.5°. 세로쓰기·90° 회전 상자에서 극단적 기울기 왜곡 방지.
OCR_ENGINES = ("tesseract", "rapidocr")
# 엔진별로 있어야 하는 파이썬 모듈. tesseract는 시스템 실행파일(PATH의 tesseract)도 본다.
_ENGINE_MODULES = {
    "tesseract": ("pytesseract", "PIL"),
    "rapidocr": ("rapidocr", "onnxruntime"),
}


# RapidOCR이 model_dir로 내려받는 파일과 기대 SHA-256(rapidocr 3.10.0 default_models.yaml 값).
# 출처: https://www.modelscope.cn/models/RapidAI/RapidOCR (PaddleOCR PP-OCRv5 ONNX 변환본, Apache-2.0).
# rapidocr는 새로 내려받은 직후 해시를 대조하지 않으므로, onnxruntime 로드 전에 임시 파일로
# 내려받아 SHA-256을 선검증한 뒤 원자적으로 배치한다.
# 방향 분류기는 끄므로 필요 없다. rapidocr 버전을 올리면 test_ocr이 값 불일치를 알려준다.
RAPIDOCR_MODEL_SHA256 = {
    "ch_PP-OCRv5_det_server.onnx": "0f8846b1d4bba223a2a2f9d9b44022fbc22cc019051a602b41a7fda9667e4cad",
    "korean_PP-OCRv5_rec_mobile.onnx": "cd6e2ea50f6943ca7271eb8c56a877a5a90720b7047fe9c41a2e541a25773c9b",
}
RAPIDOCR_MODEL_URLS = {
    "ch_PP-OCRv5_det_server.onnx": (
        "https://www.modelscope.cn/models/RapidAI/RapidOCR/resolve/v3.10.0/"
        "onnx/PP-OCRv5/det/ch_PP-OCRv5_det_server.onnx"
    ),
    "korean_PP-OCRv5_rec_mobile.onnx": (
        "https://www.modelscope.cn/models/RapidAI/RapidOCR/resolve/v3.10.0/"
        "onnx/PP-OCRv5/rec/korean_PP-OCRv5_rec_mobile.onnx"
    ),
}
RAPIDOCR_MODEL_FILES = tuple(RAPIDOCR_MODEL_SHA256)


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as f:
        for block in iter(lambda: f.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def _inject_truststore() -> None:
    try:
        import truststore  # 사내망 TLS 프록시에서 첫 모델 다운로드용(embeddings.py와 같은 이유)

        truststore.inject_into_ssl()
    except ImportError:
        pass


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
        with Image.open(image_path) as img:
            return pytesseract.image_to_string(img, lang=self.lang) or ""


def join_boxes_into_lines(boxes: Any, txts: Any) -> str:
    """글자 상자들을 같은 행끼리 왼쪽→오른쪽으로 이어 한 줄로 만든다.

    RapidOCR은 표 한 행(과목코드·과목명·금액)을 상자 여러 개로 돌려준다. 행 단위로 합쳐야
    코드와 금액이 한 줄에 남아 BM25·has_code/has_amount 판정에 유리하다.
    """
    pairs = list(zip(boxes if boxes is not None else [], txts or []))
    if not pairs:
        return ""
    # 기울어진 스캔: 폭 1,600px에서 2.5°만 기울어도 오른쪽 상자가 행 간격만큼 내려간다.
    # 상자 윗변(좌상→우상) 기울기의 중앙값으로 쪽 전체 기울기를 잡고 y를 보정한다.
    slopes = [
        (float(b[1][1]) - float(b[0][1])) / (float(b[1][0]) - float(b[0][0]))
        for b, _ in pairs
        if float(b[1][0]) - float(b[0][0]) > 1
    ]
    raw_slope = statistics.median(slopes) if slopes else 0.0
    slope = max(-_MAX_DESKEW_SLOPE, min(_MAX_DESKEW_SLOPE, raw_slope))
    items = []
    for box, txt in pairs:
        ys = [float(pt[1]) - slope * float(pt[0]) for pt in box]
        h = max(max(ys) - min(ys), 1.0)
        items.append(((min(ys) + max(ys)) / 2, h, min(float(pt[0]) for pt in box), str(txt)))
    items.sort(key=lambda it: it[0])
    lines: list[list[tuple]] = []
    for it in items:
        cy, h = it[0], it[1]
        if lines:
            last = lines[-1]
            lcy = sum(x[0] for x in last) / len(last)
            line_h = sum(x[1] for x in last) / len(last)
            # 큰 상자·작은 상자 어느 쪽에서 봐도 같게: 둘 중 작은 높이의 절반까지만 같은 행.
            if abs(cy - lcy) <= min(h, line_h) / 2:
                last.append(it)
                continue
        lines.append([it])
    return "\n".join(" ".join(x[3] for x in sorted(line, key=lambda x: x[2])) for line in lines)


class RapidOcrBackend:
    """RapidOCR(onnxruntime) — 검출 PP-OCRv5 server + 인식 PP-OCRv5 한국어 mobile.

    모델(약 100MB)은 model_dir에 둔다. 내려받기는 `doctor --download-ocr-models` 또는
    RAG_HF_OFFLINE=0일 때만 한다(임베딩 모델과 같은 오프라인 기본값 — 방화벽 대기 방지).
    mobile 검출기는 긴 줄을 자주 놓쳐서 server 검출기를 쓴다(운영가이드 "OCR 준비" 참고).
    한계: 줄 방향 보정(use_cls)을 끄므로 90°·180° 회전된 스캔 이미지와 세로쓰기는 깨진다.
    """

    def __init__(self, model_dir: Path, engine: Callable[[str], Any] | None = None):
        self.model_dir = Path(model_dir)
        self._engine = engine

    def load(self, *, allow_download: bool | None = None):
        """엔진을 만들고 모델을 올린다. allow_download 기본값은 RAG_HF_OFFLINE=0일 때만 참."""
        if self._engine is None:
            if allow_download is None:
                allow_download = os.environ.get("RAG_HF_OFFLINE", "1").strip() == "0"
            self._allow_download = allow_download
            self._engine = self._build_engine()
        return self._engine

    def _verify_models(self) -> list[str]:
        """있는 모델의 SHA-256을 대조해 불일치 파일은 지우고 오류를 낸다. 없는 파일 이름을 돌려준다."""
        missing, bad = [], []
        for name, expected in RAPIDOCR_MODEL_SHA256.items():
            path = self.model_dir / name
            if not path.is_file():
                missing.append(name)
                continue
            if _sha256_file(path) != expected:
                path.unlink(missing_ok=True)
                bad.append(name)
        if bad:
            raise RuntimeError(f"RapidOCR 모델 SHA-256 불일치로 삭제함: {', '.join(bad)} ({self.model_dir})")
        return missing

    def _fetch_url_to_file(self, url: str, dest_part: Path) -> None:
        """URL에서 바이너리를 임시 파일로 스트리밍 다운로드한다."""
        _inject_truststore()
        try:
            import requests
        except ImportError:
            import urllib.request

            with urllib.request.urlopen(url, timeout=60) as resp, dest_part.open("wb") as out:
                shutil.copyfileobj(resp, out, length=1 << 20)
            return

        with requests.get(url, stream=True, timeout=60) as resp:
            resp.raise_for_status()
            with dest_part.open("wb") as out:
                for chunk in resp.iter_content(chunk_size=1 << 20):
                    if chunk:
                        out.write(chunk)

    def _download_missing_models(self, missing: list[str]) -> None:
        """누락 모델을 임시 파일로 내려받아 SHA-256 선검증 후 최종 경로에 원자적으로 배치한다."""
        self.model_dir.mkdir(parents=True, exist_ok=True)
        for name in missing:
            url = RAPIDOCR_MODEL_URLS.get(name)
            expected = RAPIDOCR_MODEL_SHA256.get(name)
            if not url or not expected:
                raise RuntimeError(f"알 수 없는 RapidOCR 모델: {name}")
            tmp = self.model_dir / f".{name}.{uuid.uuid4().hex}.part"
            try:
                self._fetch_url_to_file(url, tmp)
                if not tmp.is_file() or _sha256_file(tmp) != expected:
                    raise RuntimeError(
                        f"RapidOCR 모델 SHA-256 불일치로 삭제함: {name} ({self.model_dir})"
                    )
                os.replace(tmp, self.model_dir / name)
            except BaseException:
                tmp.unlink(missing_ok=True)
                raise

    def _build_engine(self):
        missing = self._verify_models()
        if missing and not getattr(self, "_allow_download", False):
            raise RuntimeError(
                f"RapidOCR 모델 없음({', '.join(missing)}, {self.model_dir}) — 오프라인 기본값이라 "
                "내려받지 않음. `uv run rag-mcp doctor --download-ocr-models`로 준비"
            )
        if missing:
            self._download_missing_models(missing)
            still_missing = self._verify_models()
            if still_missing:
                raise RuntimeError(
                    f"RapidOCR 모델 다운로드 후에도 파일 누락: {', '.join(still_missing)} ({self.model_dir})"
                )
        return self._create_engine()

    def _create_engine(self):
        _inject_truststore()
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
        # rapidocr 3.x는 모델을 첫 인식 때 올린다. 여기서 미리 올려야 로드 실패가
        # load() 단계에서 드러나 tesseract 대체가 동작한다(파일은 이미 선검증 완료).
        for name in ("_load_det_model", "_load_rec_model"):
            loader = getattr(engine, name, None)
            if callable(loader):
                loader()
        return engine

    def recognize(self, image_path: Path) -> str:
        result = self.load()(str(image_path))
        return join_boxes_into_lines(getattr(result, "boxes", None), getattr(result, "txts", None))


def _tesseract_has_lang(tesseract_path: str, lang: str = "kor") -> bool:
    try:
        completed = subprocess.run(
            [tesseract_path, "--list-langs"],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    if completed.returncode != 0:
        return False
    langs = {
        line.strip()
        for line in completed.stdout.splitlines()
        if line.strip() and not line.strip().lower().startswith("list of available")
    }
    return lang in langs


def engine_available(engine: str) -> bool:
    if not all(importlib.util.find_spec(m) is not None for m in _ENGINE_MODULES[engine]):
        return False
    if engine == "tesseract":
        tesseract_path = shutil.which("tesseract")
        if tesseract_path is None:
            return False
        return _tesseract_has_lang(tesseract_path, "kor")
    return True


def select_ocr_engine(
    config: Config, *, available: Callable[[str], bool] | None = None
) -> tuple[Optional[str], Optional[str]]:
    """(쓸 엔진, 경고). 고른 엔진 → 나머지 엔진 순으로 설치된 첫 엔진을 쓴다."""
    available = available or engine_available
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
    config: Config, *, available: Callable[[str], bool] | None = None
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


def _chunk_ocr_targets(chunk: Chunk) -> list[tuple[Optional[int], str]]:
    """청크가 OCR해야 할 (쪽번호, 이미지 경로) 목록. 병합 다쪽 표의 모든 쪽을 포함한다."""
    page_images = chunk.meta.get("page_images")
    if isinstance(page_images, list) and page_images:
        raw_pages = chunk.meta.get("pages")
        pages: list[Optional[int]] = (
            [int(p) for p in raw_pages]
            if isinstance(raw_pages, list) and len(raw_pages) == len(page_images)
            else [chunk.page] * len(page_images)
        )
        return [(p, str(img)) for p, img in zip(pages, page_images) if img]
    if chunk.page_image:
        return [(chunk.page, chunk.page_image)]
    return []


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
        _chunk_ocr_targets(c) and chunk_needs_page_ocr(c, config) for c in chunks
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
    errors: list[str] = []

    for chunk in chunks:
        if not chunk_needs_page_ocr(chunk, config):
            continue
        targets = _chunk_ocr_targets(chunk)
        if not targets:
            continue
        chunk_ocr_parts: list[str] = []
        chunk_pages_with_ocr: list[int] = []
        for page_no, img in targets:
            key = str(Path(img).resolve()) if Path(img).exists() else str(img)
            if key not in page_cache:
                try:
                    page_cache[key] = ocr.recognize(Path(img)).strip()
                except Exception as e:  # 한 쪽 실패로 색인 전체를 멈추지 않되, 이유는 남긴다
                    page_cache[key] = ""
                    errors.append(f"{page_no}쪽: {e}")
            ocr_text = page_cache[key]
            if ocr_text:
                chunk_ocr_parts.append(ocr_text)
                if page_no is not None:
                    chunk_pages_with_ocr.append(page_no)
        combined_ocr = "\n".join(chunk_ocr_parts)
        if combined_ocr and _OCR_SEP.strip() not in chunk.text:
            chunk.text = chunk.text.rstrip() + _OCR_SEP + combined_ocr
            _refresh_chunk_flags(chunk)
            chunk.meta = {**chunk.meta, "ocr_applied": True}
            pages_done.update(chunk_pages_with_ocr)

    if errors:
        failed = f"OCR 실패 {len(errors)}쪽(첫 오류 {errors[0]})"
        info["ocr_warning"] = "; ".join(w for w in (info.get("ocr_warning"), failed) if w)
    if page_cache and any(v for v in page_cache.values()):
        info["ocr_applied"] = True
        info["ocr_pages"] = sorted(pages_done)
    return chunks, info
