"""cli.py 서브커맨드 단위 테스트."""
from __future__ import annotations

import json

from rag_mcp import cli
from rag_mcp.config import Config
from rag_mcp.models import Chunk


def test_cli_serve_message_reflects_qdrant_mode(monkeypatch, capsys):
    from rag_mcp import server

    called = []
    monkeypatch.setattr(server, "main", lambda: called.append(True))

    monkeypatch.setenv("RAG_QDRANT_MODE", "server")
    monkeypatch.setenv("RAG_QDRANT_URL", "http://127.0.0.1:6333")
    assert cli.main(["serve"]) == 0
    err = capsys.readouterr().err
    assert "server" in err
    assert "local 파일락" not in err

    monkeypatch.setenv("RAG_QDRANT_MODE", "local")
    monkeypatch.delenv("RAG_QDRANT_URL", raising=False)
    assert cli.main(["serve"]) == 0
    err = capsys.readouterr().err
    assert "local" in err
    assert len(called) == 2


def test_cli_status_and_search_subcommands(tmp_path, fake_backend, monkeypatch, capsys):
    from rag_mcp.service import RagService

    cfg = Config(data_dir=tmp_path, qdrant_path=tmp_path / "qdrant")
    svc = RagService(cfg, backend=fake_backend)
    svc.ingest_chunks(
        "cli_doc",
        [Chunk(chunk_id="cli_doc::c0", document_id="cli_doc", text="201-01 일반수용비 100,000원", fiscal_year=2026)],
    )
    monkeypatch.setattr("rag_mcp.service.RagService", lambda: svc)

    assert cli.main(["status"]) == 0
    status_out = json.loads(capsys.readouterr().out)
    assert status_out["documents"] == 1

    assert cli.main(["search", "201-01", "--document-id", "cli_doc", "--mode", "sparse"]) == 0
    search_out = json.loads(capsys.readouterr().out)
    assert len(search_out) == 1
    assert search_out[0]["chunk_id"] == "cli_doc::c0"
