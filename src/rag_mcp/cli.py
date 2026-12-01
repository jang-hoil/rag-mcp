"""CLI — ingest / search / status / serve. 스펙 §6.10.

주의: serve(MCP)와 ingest 동시 실행 금지 — Qdrant local path 파일락(스펙 §1.3).
"""
from __future__ import annotations

import argparse
import json
import sys


def _print(obj) -> None:
    print(json.dumps(obj, ensure_ascii=False, indent=2))


def main(argv: list[str] | None = None) -> int:
    # Windows 콘솔 기본 cp949는 한글 결과의 특수문자(∘ 등)를 출력 못 함 → UTF-8 강제.
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8")
        except (AttributeError, ValueError):
            pass

    parser = argparse.ArgumentParser(prog="rag-mcp", description="업무 지침서·편람 RAG MCP")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_ing = sub.add_parser("ingest", help="PDF 색인")
    p_ing.add_argument("pdf")
    p_ing.add_argument("--document-id", help="문서 ID (기본: PDF 파일명에서 확장자를 뺀 이름)")
    p_ing.add_argument("--fiscal-year", type=int)
    p_ing.add_argument("--doc-name", help="표시 이름 (기본: PDF 파일명에서 확장자를 뺀 이름)")
    p_ing.add_argument("--embedding-model", default=None)

    p_search = sub.add_parser("search", help="검색")
    p_search.add_argument("query")
    p_search.add_argument("--document-id", required=True)
    p_search.add_argument("--top-k", type=int, default=8)
    p_search.add_argument("--mode", default="hybrid", choices=["hybrid", "dense", "sparse"])
    p_search.add_argument("--fusion", default="rrf", choices=["rrf", "dbsf"])
    p_search.add_argument("--fiscal-year", type=int)
    p_search.add_argument("--embedding-model", default=None)

    sub.add_parser("status", help="컬렉션 상태")
    p_doctor = sub.add_parser("doctor", help="로컬 OCR(Tesseract·RapidOCR) 실행 환경 진단")
    p_doctor.add_argument(
        "--download-ocr-models", action="store_true",
        help="RapidOCR 모델을 data/models/rapidocr로 미리 내려받은 뒤 진단(인터넷 필요)",
    )
    sub.add_parser("serve", help="MCP 서버 실행 (local 모드는 ingest와 동시 실행 금지)")

    p_eval = sub.add_parser("eval", help="검색 품질 평가(읽기 전용 골든셋 채점)")
    p_eval.add_argument("goldset", help="JSONL 골든셋 경로 (예: eval/goldset.jsonl)")
    p_eval.add_argument("--document-id", required=True)
    p_eval.add_argument("--fetch-k", type=int, default=50)
    p_eval.add_argument("--embedding-model", default=None)
    p_eval.add_argument("--json", action="store_true", help="요약을 JSON으로 출력")

    args = parser.parse_args(argv)

    # serve는 MCP 의존만 로딩
    if args.cmd == "serve":
        from .config import load_config
        from .server import main as serve_main

        cfg = load_config()
        if cfg.qdrant_mode == "server":
            print(f"[rag-mcp] MCP 서버 시작 (Qdrant server 모드: {cfg.qdrant_url})", file=sys.stderr)
        else:
            print("[rag-mcp] MCP 서버 시작 (local 모드: ingest 동시 실행 금지 — 파일락)", file=sys.stderr)
        serve_main()
        return 0

    # eval은 read-only 평가 — 자체적으로 RagService를 구성하므로 여기서 일찍 처리
    if args.cmd == "eval":
        from .evaluation import format_report, run
        summary = run(
            args.goldset,
            fetch_k=args.fetch_k,
            embedding_model=args.embedding_model,
            document_id=args.document_id,
        )
        if args.json:
            _print(summary)
        else:
            print(format_report(summary))
        return 0

    if args.cmd == "doctor":
        from .config import load_config
        from .doctor import check_ocr_environment
        config = load_config()
        download_error = None
        if args.download_ocr_models:
            try:
                from .ocr import RapidOcrBackend, rapidocr_model_dir
                RapidOcrBackend(rapidocr_model_dir(config)).load(allow_download=True)
            except Exception as e:  # 오프라인·패키지 미설치도 트레이스백 대신 JSON으로 보고
                download_error = f"{type(e).__name__}: {e}"
        report = check_ocr_environment(config)
        if download_error:
            report = {**report, "ok": False, "download_error": download_error}
        _print(report)
        return 1 if download_error else 0

    from .service import RagService
    svc = RagService()

    if args.cmd == "ingest":
        _print(svc.ingest_pdf(
            args.pdf, document_id=args.document_id, fiscal_year=args.fiscal_year,
            doc_name=args.doc_name, embedding_model=args.embedding_model,
        ))
    elif args.cmd == "search":
        _print(svc.search_documents(
            args.query, document_id=args.document_id, top_k=args.top_k,
            search_mode=args.mode, fusion=args.fusion,
            fiscal_year=args.fiscal_year, embedding_model=args.embedding_model,
        ))
    elif args.cmd == "status":
        _print(svc.collection_status())
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
