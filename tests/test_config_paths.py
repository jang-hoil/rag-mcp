"""데이터 폴더 결정 규칙 — 실행 위치(cwd)에 휘둘리지 않아야 한다.

배경(2026-07-31 실장애): data_dir 기본값이 `./data`(= 서버가 실행된 폴더 기준 상대경로)라,
코덱스가 자기 설치 폴더에서 서버를 띄우자 `C:\\Program Files\\...\\app\\data`를 만들려다
PermissionError로 서버가 즉사했다. 쓰기 가능한 엉뚱한 폴더였다면 더 나빴다 — 에러 없이
**빈 인덱스를 새로 만들어** 색인해둔 문서가 사라진 것처럼 보인다.

규칙: RAG_DATA_DIR가 있으면 그것, 없으면 **프로젝트 루트**(pyproject.toml이 있는 폴더)의
data. 프로젝트 루트를 못 찾으면(패키지만 설치된 경우) 예전처럼 cwd 기준으로 물러선다.
"""
from pathlib import Path

import pytest

from rag_mcp import config as config_mod
from rag_mcp.config import Config

PROJECT_ROOT = Path(config_mod.__file__).resolve().parents[2]


@pytest.fixture(autouse=True)
def _clear_env(monkeypatch):
    monkeypatch.delenv("RAG_DATA_DIR", raising=False)
    monkeypatch.delenv("RAG_QDRANT_PATH", raising=False)


def test_data_dir_ignores_cwd(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)  # 엉뚱한 폴더에서 실행
    assert Config().data_dir == (PROJECT_ROOT / "data").resolve()


def test_qdrant_path_ignores_cwd(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    assert Config().qdrant_path == (PROJECT_ROOT / "data" / "qdrant").resolve()


def test_parsed_and_manifests_follow_data_dir(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    config = Config()
    assert config.parsed_dir == (PROJECT_ROOT / "data" / "parsed").resolve()
    assert config.manifests_dir == (PROJECT_ROOT / "data" / "manifests").resolve()


def test_env_var_still_wins(tmp_path, monkeypatch):
    # 운영에서 config.toml로 절대경로를 못 박는 방식이 계속 동작해야 한다
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("RAG_DATA_DIR", str(tmp_path / "elsewhere"))
    config = Config()
    assert config.data_dir == (tmp_path / "elsewhere").resolve()
    assert config.qdrant_path == (tmp_path / "elsewhere" / "qdrant").resolve()


def test_explicit_qdrant_path_still_wins(tmp_path, monkeypatch):
    monkeypatch.setenv("RAG_QDRANT_PATH", str(tmp_path / "q"))
    assert Config().qdrant_path == (tmp_path / "q").resolve()


def test_find_project_root_uses_pyproject_marker(tmp_path):
    root = tmp_path / "proj"
    (root / "src" / "pkg").mkdir(parents=True)
    (root / "pyproject.toml").write_text("[project]", encoding="utf-8")

    assert config_mod.find_project_root(root / "src" / "pkg") == root


def test_find_project_root_returns_none_without_marker(tmp_path):
    # 마커가 없으면(패키지만 설치된 배포 형태) None → 호출부가 cwd로 폴백
    lonely = tmp_path / "no_marker" / "deep"
    lonely.mkdir(parents=True)

    assert config_mod.find_project_root(lonely) is None


def test_falls_back_to_cwd_when_project_root_missing(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(config_mod, "find_project_root", lambda start=None: None)

    assert Config().data_dir == (tmp_path / "data").resolve()


def test_search_tuning_env_defaults_and_overrides(monkeypatch):
    """임베딩 장치·하이브리드 후보 수: 기본값은 기존 하드코딩(cpu, 20, 30)과 같고 환경변수로 바뀐다."""
    from rag_mcp.config import Config

    for name in ("RAG_EMBEDDING_DEVICE", "RAG_HYBRID_DENSE_CANDIDATES", "RAG_HYBRID_SPARSE_CANDIDATES"):
        monkeypatch.delenv(name, raising=False)
    cfg = Config()
    assert (cfg.embedding_device, cfg.hybrid_dense_candidates, cfg.hybrid_sparse_candidates) == ("cpu", 20, 30)

    monkeypatch.setenv("RAG_EMBEDDING_DEVICE", "cuda")
    monkeypatch.setenv("RAG_HYBRID_DENSE_CANDIDATES", "40")
    monkeypatch.setenv("RAG_HYBRID_SPARSE_CANDIDATES", "50")
    cfg = Config()
    assert (cfg.embedding_device, cfg.hybrid_dense_candidates, cfg.hybrid_sparse_candidates) == ("cuda", 40, 50)

    monkeypatch.setenv("RAG_HYBRID_DENSE_CANDIDATES", "0")
    with pytest.raises(ValueError):
        Config()


def test_new_config_fields_do_not_shift_positional_order():
    """나중에 추가한 필드는 맨 뒤에 있어야 기존 위치 인자 호출(예: 6번째=render_dpi)이 깨지지 않는다."""
    from dataclasses import fields

    from rag_mcp.config import Config

    names = [f.name for f in fields(Config)]
    assert names[-3:] == ["embedding_device", "hybrid_dense_candidates", "hybrid_sparse_candidates"]
    assert names.index("render_dpi") < names.index("embedding_device")


def _clear_and_track_env(monkeypatch, keys):
    """원래 없던 키도 teardown에서 반드시 원복되도록 monkeypatch에 기록한 뒤 지운다."""
    for key in keys:
        monkeypatch.setenv(key, "")
        monkeypatch.delenv(key, raising=False)


def test_load_dotenv_parses_quotes_comments_equals_and_preserves_existing_env(tmp_path, monkeypatch):
    env_file = tmp_path / ".env"
    env_file.write_text(
        "\ufeff# 상단 주석\n"
        "\n"
        "RAG_OCR_ENGINE=tesseract # 인라인 주석\n"
        'RAG_QDRANT_URL="http://127.0.0.1:6333?token=a=b&c=1" # 주석\n'
        "RAG_OCR_LANG='kor+eng'\n"
        "export RAG_HF_OFFLINE=0\n"
        "RAG_CROSS_RERANKER_MODEL=foo#bar\n"
        "INVALID_LINE_WITHOUT_EQUALS\n"
        "RAG_RERANKER=lexical\n",
        encoding="utf-8",
    )
    keys = (
        "RAG_OCR_ENGINE",
        "RAG_QDRANT_URL",
        "RAG_OCR_LANG",
        "RAG_HF_OFFLINE",
        "RAG_CROSS_RERANKER_MODEL",
        "RAG_RERANKER",
    )
    _clear_and_track_env(monkeypatch, keys)
    monkeypatch.setenv("RAG_RERANKER", "cross")  # 이미 설정된 프로세스 환경변수가 우선

    loaded = config_mod.load_dotenv(env_file)

    assert loaded["RAG_OCR_ENGINE"] == "tesseract"
    assert loaded["RAG_QDRANT_URL"] == "http://127.0.0.1:6333?token=a=b&c=1"
    assert loaded["RAG_OCR_LANG"] == "kor+eng"
    assert loaded["RAG_HF_OFFLINE"] == "0"
    assert loaded["RAG_CROSS_RERANKER_MODEL"] == "foo#bar"
    assert config_mod.os.environ["RAG_RERANKER"] == "cross"
    assert config_mod.os.environ["RAG_OCR_ENGINE"] == "tesseract"


def test_load_config_reads_project_root_dotenv(tmp_path, monkeypatch):
    (tmp_path / "pyproject.toml").write_text("[project]\n", encoding="utf-8")
    (tmp_path / ".env").write_text(
        "RAG_OCR_ENGINE=tesseract\nRAG_QDRANT_MODE=server\nRAG_QDRANT_URL=http://127.0.0.1:6333\n",
        encoding="utf-8",
    )
    _clear_and_track_env(monkeypatch, ("RAG_OCR_ENGINE", "RAG_QDRANT_MODE", "RAG_QDRANT_URL"))
    monkeypatch.setattr(config_mod, "_default_dotenv_path", lambda: tmp_path / ".env")

    cfg = config_mod.load_config()

    assert cfg.ocr_engine == "tesseract"
    assert cfg.qdrant_mode == "server"
    assert cfg.qdrant_url == "http://127.0.0.1:6333"


def test_dotenv_test_helper_does_not_leak_env_vars_after_teardown(tmp_path):
    """이전 `.env` 테스트가 주입한 키가 teardown 후 프로세스 환경에 남지 않아야 한다 (S-1)."""
    env_file = tmp_path / ".env"
    env_file.write_text(
        "RAG_OCR_ENGINE=tesseract\n"
        "RAG_HF_OFFLINE=0\n"
        "RAG_OCR_LANG=kor+eng\n"
        "RAG_CROSS_RERANKER_MODEL=foo#bar\n",
        encoding="utf-8",
    )
    keys = ("RAG_OCR_ENGINE", "RAG_HF_OFFLINE", "RAG_OCR_LANG", "RAG_CROSS_RERANKER_MODEL")
    before = {k: config_mod.os.environ.get(k) for k in keys}

    with pytest.MonkeyPatch.context() as mp:
        _clear_and_track_env(mp, keys)
        config_mod.load_dotenv(env_file)
        assert config_mod.os.environ["RAG_OCR_ENGINE"] == "tesseract"
        assert config_mod.os.environ["RAG_HF_OFFLINE"] == "0"

    after = {k: config_mod.os.environ.get(k) for k in keys}
    assert after == before


def test_load_dotenv_rejects_non_utf8_with_path_hint(tmp_path):
    """ANSI(CP949) 등 비 UTF-8 `.env`는 파일 경로와 UTF-8 저장 안내가 담긴 ValueError를 낸다 (R-1)."""
    env_file = tmp_path / ".env"
    env_file.write_bytes("# 한글 주석\nRAG_OCR_ENGINE=tesseract\n".encode("cp949"))

    with pytest.raises(ValueError) as exc_info:
        config_mod.load_dotenv(env_file)

    msg = str(exc_info.value)
    assert str(env_file) in msg
    assert "UTF-8" in msg
