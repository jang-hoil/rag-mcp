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


def test_doctor_reports_both_engines_and_rapidocr_models(tmp_path, monkeypatch):
    monkeypatch.delenv("RAG_HF_OFFLINE", raising=False)
    cfg = Config(data_dir=tmp_path, ocr_mode="auto", ocr_engine="rapidocr")

    report = check_ocr_environment(
        cfg,
        find_executable=lambda name: "C:/Tesseract/tesseract.exe",
        run_command=_tesseract_ok,
        module_available=lambda name: True,
    )

    assert report["ocr_engine"] == "rapidocr"
    # 오프라인 기본값에서 RapidOCR 모델이 없으면 실제 런타임은 tesseract로 대체된다.
    assert report["selected_engine"] == "tesseract"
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
    assert report["selected_engine"] == "rapidocr"
    assert report["engines"]["rapidocr"]["ok"] is True
    assert report["engines"]["tesseract"]["ok"] is False
    assert report["ok"] is True  # 고른 엔진(rapidocr)만 준비되면 된다


def test_doctor_selected_engine_none_when_offline_models_missing_and_tesseract_lacks_kor(tmp_path, monkeypatch):
    monkeypatch.delenv("RAG_HF_OFFLINE", raising=False)
    cfg = Config(data_dir=tmp_path, ocr_mode="auto", ocr_engine="rapidocr", ocr_lang="kor+eng")

    report = check_ocr_environment(
        cfg,
        find_executable=lambda name: "C:/Tesseract/tesseract.exe",
        run_command=lambda cmd: CommandResult(returncode=0, stdout="eng\n", stderr=""),
        module_available=lambda name: True,
    )

    assert report["engines"]["tesseract"]["ok"] is False
    assert report["selected_engine"] is None
    assert report["ok"] is False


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


def test_doctor_tesseract_needs_executable_for_fallback(tmp_path):
    """패키지만 있고 tesseract 실행파일이 없으면 대체 엔진으로 보지 않는다."""
    cfg = Config(data_dir=tmp_path, ocr_mode="auto", ocr_engine="tesseract")
    model_dir = tmp_path / "models" / "rapidocr"
    model_dir.mkdir(parents=True)
    for name in ("ch_PP-OCRv5_det_server.onnx", "korean_PP-OCRv5_rec_mobile.onnx"):
        (model_dir / name).write_bytes(b"x")

    report = check_ocr_environment(cfg, find_executable=lambda name: None, module_available=lambda name: True)
    assert report["selected_engine"] == "rapidocr"
    assert report["ok"] is False


def test_doctor_unknown_engine_judged_by_rapidocr(tmp_path):
    cfg = Config(data_dir=tmp_path, ocr_mode="auto", ocr_engine="easyocr")
    report = check_ocr_environment(
        cfg,
        find_executable=lambda name: "C:/Tesseract/tesseract.exe",
        run_command=_tesseract_ok,
        module_available=lambda name: True,
    )
    # select_ocr_engine과 같은 기준(rapidocr)으로 판정 → 모델 없음 이슈가 보여야 한다
    assert any("RapidOCR 모델 없음" in issue for issue in report["issues"])


def test_doctor_treats_empty_model_file_as_missing(tmp_path):
    cfg = Config(data_dir=tmp_path, ocr_mode="auto", ocr_engine="rapidocr")
    model_dir = tmp_path / "models" / "rapidocr"
    model_dir.mkdir(parents=True)
    (model_dir / "ch_PP-OCRv5_det_server.onnx").write_bytes(b"")
    (model_dir / "korean_PP-OCRv5_rec_mobile.onnx").write_bytes(b"x")
    report = check_ocr_environment(cfg, module_available=lambda name: True)
    assert report["engines"]["rapidocr"]["missing_models"] == ["ch_PP-OCRv5_det_server.onnx"]


def test_cli_doctor_download_failure_prints_json(monkeypatch, capsys, tmp_path):
    import json

    import rag_mcp.ocr as ocr_mod
    from rag_mcp import cli

    def fail(self, *, allow_download=None):
        raise RuntimeError("download blocked")

    monkeypatch.setenv("RAG_DATA_DIR", str(tmp_path))
    monkeypatch.setattr(ocr_mod.RapidOcrBackend, "load", fail)
    assert cli.main(["doctor", "--download-ocr-models"]) == 1
    report = json.loads(capsys.readouterr().out)
    assert report["ok"] is False
    assert "download blocked" in report["download_error"]
