"""doctor — OCR runtime diagnostics."""

from rag_mcp.config import Config
from rag_mcp.doctor import CommandResult, check_ocr_environment


def test_doctor_reports_missing_tesseract():
    cfg = Config(ocr_mode="auto", ocr_engine="tesseract", ocr_lang="kor+eng")

    report = check_ocr_environment(cfg, find_executable=lambda name: None)

    assert report["ocr_mode"] == "auto"
    assert report["ok"] is False
    assert report["tesseract"]["found"] is False
    assert any("tesseract" in issue.lower() for issue in report["issues"])


def test_doctor_reports_required_languages():
    cfg = Config(ocr_mode="auto", ocr_engine="tesseract", ocr_lang="kor+eng")

    def fake_run(command: list[str]) -> CommandResult:
        assert command[-1] == "--list-langs"
        return CommandResult(returncode=0, stdout="List of available languages (2):\neng\nkor\n", stderr="")

    report = check_ocr_environment(
        cfg,
        find_executable=lambda name: "C:/Tesseract/tesseract.exe",
        run_command=fake_run,
        module_available=lambda name: True,
    )

    assert report["ok"] is True
    assert report["tesseract"]["path"].endswith("tesseract.exe")
    assert report["languages"]["required"] == ["kor", "eng"]
    assert report["languages"]["missing"] == []

def _tesseract_ok(command: list[str]) -> CommandResult:
    return CommandResult(returncode=0, stdout="eng\nkor\n", stderr="")


def test_doctor_reports_both_engines_and_rapidocr_models(tmp_path):
    cfg = Config(data_dir=tmp_path, ocr_mode="auto", ocr_engine="rapidocr")

    report = check_ocr_environment(
        cfg,
        find_executable=lambda name: "C:/Tesseract/tesseract.exe",
        run_command=_tesseract_ok,
        module_available=lambda name: True,
    )

    assert report["ocr_engine"] == "rapidocr"
    assert report["selected_engine"] == "rapidocr"
    assert report["engines"]["tesseract"]["ok"] is True
    rapid = report["engines"]["rapidocr"]
    assert rapid["ok"] is False  # 모델 파일이 아직 없음
    assert rapid["model_dir"] == str(tmp_path / "models" / "rapidocr")
    assert "korean_PP-OCRv5_rec_mobile.onnx" in rapid["missing_models"]
    assert report["ok"] is False

    model_dir = tmp_path / "models" / "rapidocr"
    model_dir.mkdir(parents=True)
    for name in rapid["missing_models"]:
        (model_dir / name).write_bytes(b"x")
    report = check_ocr_environment(
        cfg,
        find_executable=lambda name: None,
        run_command=_tesseract_ok,
        module_available=lambda name: True,
    )
    assert report["engines"]["rapidocr"]["ok"] is True
    assert report["engines"]["tesseract"]["ok"] is False
    assert report["ok"] is True  # 고른 엔진(rapidocr)만 준비되면 된다


def test_doctor_reports_fallback_when_selected_engine_missing(tmp_path):
    cfg = Config(data_dir=tmp_path, ocr_mode="auto", ocr_engine="rapidocr")

    report = check_ocr_environment(
        cfg,
        find_executable=lambda name: "C:/Tesseract/tesseract.exe",
        run_command=_tesseract_ok,
        module_available=lambda name: name not in {"rapidocr", "onnxruntime"},
    )

    assert report["selected_engine"] == "tesseract"
    assert report["ok"] is False
    assert any("rapidocr" in issue for issue in report["issues"])
