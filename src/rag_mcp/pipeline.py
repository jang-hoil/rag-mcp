"""PDF → 청크 파이프라인 오케스트레이션. 스펙 §6.1~6.4."""
from __future__ import annotations

from pathlib import Path
from typing import Any

from .chunking import build_chunks
from .config import Config
from .metadata import extract_doc_meta
from .models import Chunk
from .ocr import augment_chunks_with_ocr
from .page_render import render_pages
from .pdf_parser import parse_pdf


def _chunk_pages(chunk: Chunk) -> list[int]:
    raw_pages = chunk.meta.get("pages")
    if isinstance(raw_pages, list) and raw_pages:
        pages = [int(p) for p in raw_pages if isinstance(p, int) and p > 0]
        if pages:
            return pages
    return [chunk.page] if chunk.page else []


def parse_and_chunk(
    pdf_path: str | Path,
    document_id: str,
    config: Config,
    *,
    fiscal_year: int | None = None,
    doc_name: str | None = None,
    force: bool = False,
) -> tuple[list[Chunk], dict[str, Any]]:
    """PDF 파싱 → 파일명 기준 문서명 → 청킹 → 이미지 렌더 → 선택 OCR.

    표시명 기본값은 PDF 파일명(stem)이다. 명시한 doc_name은 우선한다.
    """
    parsed = parse_pdf(pdf_path, document_id, config, force=force)
    meta = extract_doc_meta(
        parsed, doc_name=doc_name or Path(pdf_path).stem, fiscal_year=fiscal_year,
    )
    meta["parsed_dir"] = str(parsed.parsed_dir)
    meta["source_path"] = str(Path(pdf_path).resolve())

    chunks = build_chunks(
        parsed,
        doc_name=meta.get("doc_name"),
        fiscal_year=meta.get("fiscal_year"),
        source_path=meta["source_path"],
        config=config,
    )

    need_pages: set[int] = set()
    for chunk in chunks:
        if chunk.needs_image:
            need_pages.update(_chunk_pages(chunk))
    if need_pages:
        page_paths = render_pages(pdf_path, document_id, config, need_pages)
        for chunk in chunks:
            if not chunk.needs_image:
                continue
            if chunk.page in page_paths:
                chunk.page_image = page_paths[chunk.page]
            pages = _chunk_pages(chunk)
            chunk_images = [page_paths[p] for p in pages if p in page_paths]
            if len(chunk_images) > 1:
                chunk.meta = {**chunk.meta, "page_images": chunk_images}

    chunks, ocr_info = augment_chunks_with_ocr(chunks, config)
    if any(ocr_info.get(k) for k in ("ocr_applied", "ocr_skipped", "ocr_warning")):
        meta["ocr"] = ocr_info

    return chunks, meta
