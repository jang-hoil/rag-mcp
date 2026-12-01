"""Runtime diagnostics for optional OCR dependencies (Tesseract·RapidOCR 둘 다 보고)."""
from __future__ import annotations

import importlib.util
import os
import shutil
import subprocess
from collections.abc import Callable
from dataclasses import dataclass

from .config import Config
from .ocr import RAPIDOCR_MODEL_FILES, rapidocr_model_dir, select_ocr_engine


@dataclass(frozen=True, slots=True)
class CommandResult:
    returncode: int
    stdout: str
    stderr: str


def _run_command(command: list[str]) -> CommandResult:
    completed = subprocess.run(
        command,
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )
    return CommandResult(
        returncode=completed.returncode,
        stdout=completed.stdout,
        stderr=completed.stderr,
    )


def _module_available(name: str) -> bool:
    return importlib.util.find_spec(name) is not None


def _lang_tokens(raw: str) -> list[str]:
    lines = [line.strip() for line in raw.splitlines() if line.strip()]
    return [line for line in lines if not line.lower().startswith("list of available")]


def _check_rapidocr(config: Config, module_available: Callable[[str], bool]) -> dict:
    packages = {name: module_available(name) for name in ("rapidocr", "onnxruntime")}
    model_dir = rapidocr_model_dir(config)
    # 0바이트(다운로드 중단·복사 오류) 파일도 없는 것으로 본다. 해시 대조는 로드 때 한다.
    missing_models = [
        name for name in RAPIDOCR_MODEL_FILES
        if not (model_dir / name).is_file() or (model_dir / name).stat().st_size == 0
    ]
    issues = [f"{name} 미설치: uv sync 필요(--no-group ocr 없이)" for name, ok in packages.items() if not ok]
    if missing_models:
        issues.append(
            f"RapidOCR 모델 없음({', '.join(missing_models)}): 인터넷 연결 상태에서 "
            "`uv run rag-mcp doctor --download-ocr-models` 실행, 또는 다른 PC의 폴더를 "
            f"{model_dir}로 복사"
        )
    return {
        "ok": not issues,
        "python_packages": packages,
        "model_dir": str(model_dir),
        "missing_models": missing_models,
        "issues": issues,
    }


def check_ocr_environment(
    config: Config,
    *,
    find_executable: Callable[[str], str | None] = shutil.which,
    run_command: Callable[[list[str]], CommandResult] = _run_command,
    module_available: Callable[[str], bool] = _module_available,
) -> dict:
    """Return OCR readiness details without mutating project state."""
    required_langs = [part for part in config.ocr_lang.split("+") if part]
    tesseract_path = find_executable("tesseract")
    pytesseract_found = module_available("pytesseract")
    pillow_found = module_available("PIL")
    issues: list[str] = []
    languages: list[str] = []

    if not pytesseract_found:
        issues.append("pytesseract 미설치: uv sync 필요(--no-group ocr 없이)")
    if not pillow_found:
        issues.append("Pillow 미설치: uv sync 필요(--no-group ocr 없이)")
    if tesseract_path is None:
        issues.append("tesseract 실행파일 없음: winget install --id UB-Mannheim.TesseractOCR 필요")
    else:
        result = run_command([tesseract_path, "--list-langs"])
        if result.returncode == 0:
            languages = _lang_tokens(result.stdout)
        else:
            issues.append(f"tesseract 언어 목록 확인 실패: {result.stderr.strip() or result.stdout.strip()}")

    missing_langs = [lang for lang in required_langs if lang not in languages]
    if tesseract_path is not None and missing_langs:
        issues.append(f"Tesseract 언어 데이터 누락: {', '.join(missing_langs)}")

    rapidocr = _check_rapidocr(config, module_available)
    engines = {"tesseract": {"ok": not issues, "issues": list(issues)}, "rapidocr": rapidocr}
    offline = os.environ.get("RAG_HF_OFFLINE", "1").strip() != "0"
    rapidocr_packages_ok = all(rapidocr["python_packages"].values())
    # 실제 런타임 대체 결과 반영: 오프라인 기본값에서 RapidOCR 모델이 없으면 tesseract로 대체된다.
    runnable = {
        "tesseract": engines["tesseract"]["ok"],
        "rapidocr": rapidocr["ok"] or (rapidocr_packages_ok and not offline),
    }
    selected, warning = select_ocr_engine(config, available=runnable.__getitem__)
    configured = config.ocr_engine.strip().lower()
    if (
        warning
        and configured == "rapidocr"
        and rapidocr_packages_ok
        and rapidocr["missing_models"]
        and offline
    ):
        if selected:
            warning = f"rapidocr 모델 미준비(오프라인) → {selected}로 대체"
        else:
            warning = "rapidocr 모델 미준비(오프라인) 및 대체 OCR 엔진 미준비 — page_image(vision)만 사용"
    # 판정은 설정한 엔진 기준. 대체 엔진으로 돌더라도 설정과 다르면 문제로 보고한다.
    issues = list(engines.get(configured, engines["rapidocr"])["issues"])
    if warning:
        issues.insert(0, warning)
    ok = config.ocr_mode == "off" or not issues
    return {
        "ok": ok,
        "ocr_mode": config.ocr_mode,
        "ocr_engine": config.ocr_engine,
        "selected_engine": selected,
        "engines": engines,
        "python_packages": {
            "pytesseract": pytesseract_found,
            "PIL": pillow_found,
        },
        "tesseract": {
            "found": tesseract_path is not None,
            "path": tesseract_path,
        },
        "languages": {
            "required": required_langs,
            "available": languages,
            "missing": missing_langs,
        },
        "issues": issues,
    }