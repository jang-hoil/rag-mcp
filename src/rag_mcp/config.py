"""설정 (환경변수 기반). 데이터 경로·Qdrant 모드·임베딩 모델을 한 곳에서 관리한다.

스펙 §4 디렉터리 구조, §6.7 컬렉션 모델별 분리를 따른다.
경량 유지를 위해 pydantic-settings 대신 os.environ + 기본값을 사용한다.
"""
from __future__ import annotations

import hashlib
import os
import re
from dataclasses import dataclass, field
from pathlib import Path


# 임베딩 모델별 Qdrant 컬렉션 (저장·검색 모델 일치 강제 — 스펙 §6.7, §11)
COLLECTION_BY_MODEL: dict[str, str] = {
    "kure": "rag_kure_chunks",
    "bge_m3": "rag_bge_m3_chunks",
}

# 모델별 dense 차원
DIMENSION_BY_MODEL: dict[str, int] = {
    "kure": 1024,
    "bge_m3": 1024,
}

# 모델별 HuggingFace 식별자
HF_ID_BY_MODEL: dict[str, str] = {
    "kure": "nlpai-lab/KURE-v1",
    "bge_m3": "BAAI/bge-m3",
}


_ENV_KEY_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_WINDOWS_FORBIDDEN_CHARS = set('/\\:<>"|?*')
_WINDOWS_RESERVED_NAMES = frozenset(
    {"CON", "PRN", "AUX", "NUL"}
    | {f"COM{i}" for i in range(1, 10)}
    | {f"LPT{i}" for i in range(1, 10)}
)


def _env(key: str, default: str) -> str:
    val = os.environ.get(key, "").strip()
    return val if val else default


def _parse_dotenv_value(raw: str) -> str:
    raw = raw.strip()
    if not raw:
        return ""
    quote = raw[0]
    if quote == '"':
        chars: list[str] = []
        i = 1
        while i < len(raw):
            ch = raw[i]
            if ch == "\\" and i + 1 < len(raw):
                nxt = raw[i + 1]
                escapes = {"n": "\n", "r": "\r", "t": "\t", '"': '"', "\\": "\\"}
                chars.append(escapes.get(nxt, "\\" + nxt))
                i += 2
                continue
            if ch == '"':
                return "".join(chars)
            chars.append(ch)
            i += 1
        return "".join(chars)
    if quote == "'":
        end = raw.find("'", 1)
        return raw[1:end] if end != -1 else raw[1:]
    # 따옴표 없는 값: 공백 뒤 `#`만 인라인 주석으로 제거한다(URL 프래그먼트·문자열 내부 `#` 보존).
    return re.split(r"\s+#", raw, maxsplit=1)[0].strip()


def _default_dotenv_path() -> Path | None:
    root = find_project_root()
    return (root / ".env") if root is not None else None


def load_dotenv(dotenv_path: Path | None = None) -> dict[str, str]:
    """프로젝트 루트 `.env`를 읽어 아직 설정되지 않은 환경변수만 `os.environ`에 주입한다."""
    path = dotenv_path if dotenv_path is not None else _default_dotenv_path()
    if path is None or not path.is_file():
        return {}
    try:
        text = path.read_text(encoding="utf-8-sig")
    except UnicodeDecodeError as exc:
        raise ValueError(
            f".env 파일({path})을 UTF-8로 읽지 못했습니다. UTF-8로 저장해 주세요."
        ) from exc
    except OSError:
        return {}

    parsed: dict[str, str] = {}
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export ") and len(line) > 7:
            line = line[7:].lstrip()
        if "=" not in line:
            continue
        key, raw_val = line.split("=", 1)
        key = key.strip()
        if not _ENV_KEY_RE.match(key):
            continue
        value = _parse_dotenv_value(raw_val)
        parsed[key] = value
        os.environ.setdefault(key, value)
    return parsed


def validate_document_id(document_id: str) -> str:
    if (
        not isinstance(document_id, str)
        or not document_id
        or not document_id.strip()
        or document_id in {".", ".."}
    ):
        raise ValueError(f"안전하지 않은 document_id: {document_id!r}")
    if (
        any(ch in _WINDOWS_FORBIDDEN_CHARS for ch in document_id)
        or any(ord(ch) < 32 for ch in document_id)
        or document_id[-1] in {".", " "}
    ):
        raise ValueError(f"안전하지 않은 document_id: {document_id!r}")
    base_name = document_id.split(".", 1)[0].strip().upper()
    if base_name in _WINDOWS_RESERVED_NAMES:
        raise ValueError(f"안전하지 않은 document_id: {document_id!r}")
    return document_id


def find_project_root(start: Path | None = None) -> Path | None:
    """pyproject.toml이 있는 상위 폴더 = 프로젝트 루트. 없으면 None.

    소스 체크아웃(editable 설치)에서는 항상 찾힌다. 패키지만 배포·설치된 형태에서는
    마커가 없어 None이 되고, 호출부가 예전처럼 cwd 기준으로 물러선다.
    """
    start = (start or Path(__file__).resolve().parent).resolve()
    for candidate in (start, *start.parents):
        if (candidate / "pyproject.toml").is_file():
            return candidate
    return None


def _default_data_dir() -> Path:
    """데이터 폴더. cwd에 의존하지 않는 것이 핵심이다.

    `./data`(상대경로)를 기본값으로 두면 **서버를 어느 폴더에서 띄웠는지**에 따라
    데이터 위치가 바뀐다. 2026-07-31 실장애: 코덱스가 자기 설치 폴더에서 서버를 띄워
    `C:\\Program Files\\...\\app\\data` 생성을 시도하다 PermissionError로 즉사했다.
    쓰기 가능한 엉뚱한 폴더였다면 빈 인덱스를 조용히 새로 만들어 더 나빴을 것이다.
    """
    explicit = os.environ.get("RAG_DATA_DIR", "").strip()
    if explicit:
        return Path(explicit).resolve()
    root = find_project_root()
    return ((root / "data") if root is not None else Path("./data")).resolve()


def _default_qdrant_path() -> Path:
    explicit = os.environ.get("RAG_QDRANT_PATH", "").strip()
    if explicit:
        return Path(explicit).resolve()
    return (_default_data_dir() / "qdrant").resolve()


@dataclass
class Config:
    data_dir: Path = field(default_factory=_default_data_dir)
    qdrant_mode: str = field(default_factory=lambda: _env("RAG_QDRANT_MODE", "local"))
    qdrant_path: Path = field(default_factory=_default_qdrant_path)
    qdrant_url: str = field(default_factory=lambda: _env("RAG_QDRANT_URL", ""))
    embedding_model: str = field(default_factory=lambda: _env("RAG_EMBEDDING_MODEL", "kure"))
    render_dpi: int = field(default_factory=lambda: int(_env("RAG_RENDER_DPI", "200")))
    # 화면 확인 DPI는 색인 렌더(render_dpi)와 같은 200으로 둔다. 실측상 A4 한 쪽이
    # 2000x1501 PNG 0.2~0.6MB라 낮출 이유가 없고, 캐시 PNG를 재인코딩 없이 그대로 쓸 수 있다.
    page_image_dpi: int = field(
        default_factory=lambda: int(_env("RAG_PAGE_IMAGE_DPI", "200"))
    )
    # 200dpi A4 가로폭(약 1654~2000px)을 넘지 않게 잡아 기본 설정에서는 축소가 일어나지 않는다.
    page_image_max_width: int = field(
        default_factory=lambda: int(_env("RAG_PAGE_IMAGE_MAX_WIDTH", "2000"))
    )
    # OCR: off | auto(스캔 PDF hybrid 후보·needs_image 구간) | force(needs_image 전부)
    ocr_mode: str = field(default_factory=lambda: _env("RAG_OCR", "auto"))
    ocr_min_chars_per_page: int = field(
        default_factory=lambda: int(_env("RAG_OCR_MIN_CHARS", "30"))
    )
    ocr_lang: str = field(default_factory=lambda: _env("RAG_OCR_LANG", "kor+eng"))
    # OCR 엔진: rapidocr(기본) | tesseract. 고른 엔진이 없으면 다른 엔진으로 넘어가고(경고 기록),
    # 둘 다 없으면 OCR을 생략한다. RapidOCR 모델은 data/models/rapidocr에 둔다.
    ocr_engine: str = field(default_factory=lambda: _env("RAG_OCR_ENGINE", "rapidocr"))
    # 스캔 PDF 문서 단위 OpenDataLoader hybrid (off면 페이지 OCR만; hybrid 서버 별도 기동)
    odl_hybrid: str = field(default_factory=lambda: _env("RAG_ODL_HYBRID", "off"))
    odl_hybrid_url: str = field(default_factory=lambda: _env("RAG_ODL_HYBRID_URL", ""))
    # 문서 sparse 벡터의 BM25 TF 포화 계수. 질의 벡터에는 적용하지 않는다.
    bm25_k1: float = field(default_factory=lambda: float(_env("RAG_BM25_K1", "1.2")))
    bm25_b: float = field(default_factory=lambda: float(_env("RAG_BM25_B", "0.75")))
    # 검색 관련도 게이트. 0은 비활성으로 기존 검색 동작을 보존한다.
    min_dense_score: float = field(
        default_factory=lambda: float(_env("RAG_MIN_DENSE_SCORE", "0"))
    )
    rel_score_ratio: float = field(
        default_factory=lambda: float(_env("RAG_REL_SCORE_RATIO", "0"))
    )
    # 검색 후 리랭커. 기본 off는 기존 순서와 후보 수를 그대로 유지한다.
    reranker: str = field(default_factory=lambda: _env("RAG_RERANKER", "off"))
    rerank_fetch_k: int = field(
        default_factory=lambda: int(_env("RAG_RERANK_FETCH_K", "30"))
    )
    cross_reranker_model: str = field(
        default_factory=lambda: _env("RAG_CROSS_RERANKER_MODEL", "")
    )
    rerank_lexical_weight: float = field(
        default_factory=lambda: float(_env("RAG_RERANK_LEXICAL_WEIGHT", "1.0"))
    )
    rerank_heading_weight: float = field(
        default_factory=lambda: float(_env("RAG_RERANK_HEADING_WEIGHT", "0.5"))
    )
    rerank_table_weight: float = field(
        default_factory=lambda: float(_env("RAG_RERANK_TABLE_WEIGHT", "0.2"))
    )
    rerank_amount_weight: float = field(
        default_factory=lambda: float(_env("RAG_RERANK_AMOUNT_WEIGHT", "0.3"))
    )
    rerank_code_weight: float = field(
        default_factory=lambda: float(_env("RAG_RERANK_CODE_WEIGHT", "0.4"))
    )
    rerank_length_weight: float = field(
        default_factory=lambda: float(_env("RAG_RERANK_LENGTH_WEIGHT", "0.05"))
    )
    # 본문 800자 목표치 앞뒤에서 문장 경계를 찾는 범위.
    chunk_boundary_window: int = field(
        default_factory=lambda: int(_env("RAG_CHUNK_BOUNDARY_WINDOW", "160"))
    )
    # 서버 로그(data/logs/server.log) 크기 제한. 기동 시 이 크기 이상이면 server.log.1로 회전.
    # 0이면 회전하지 않는다. 보관 개수는 server.log.1 ~ server.log.N.
    log_max_bytes: int = field(
        default_factory=lambda: int(_env("RAG_LOG_MAX_BYTES", "5000000"))
    )
    log_backups: int = field(default_factory=lambda: int(_env("RAG_LOG_BACKUPS", "3")))
    # --- 아래는 나중에 추가된 필드: 기존 위치 인자 순서를 깨지 않도록 항상 맨 뒤에 둔다. ---
    # 임베딩 연산 장치(SentenceTransformer device). GPU가 있으면 "cuda" 등으로 바꾼다.
    embedding_device: str = field(default_factory=lambda: _env("RAG_EMBEDDING_DEVICE", "cpu"))
    # 하이브리드 검색에서 융합 전에 가져올 후보 수(의미 dense / 키워드 sparse). top_k가 더 크면 top_k.
    hybrid_dense_candidates: int = field(
        default_factory=lambda: int(_env("RAG_HYBRID_DENSE_CANDIDATES", "20"))
    )
    hybrid_sparse_candidates: int = field(
        default_factory=lambda: int(_env("RAG_HYBRID_SPARSE_CANDIDATES", "30"))
    )

    def __post_init__(self) -> None:
        if self.qdrant_mode not in {"local", "server"}:
            raise ValueError("qdrant_mode는 local 또는 server여야 합니다")
        if self.embedding_model not in COLLECTION_BY_MODEL:
            raise ValueError(
                f"알 수 없는 임베딩 모델: {self.embedding_model} "
                f"(가능: {list(COLLECTION_BY_MODEL)})"
            )
        if not self.embedding_device.strip():
            raise ValueError("embedding_device는 비어 있을 수 없습니다")
        if not 1 <= self.hybrid_dense_candidates <= 1000:
            raise ValueError("hybrid_dense_candidates는 1 이상 1000 이하여야 합니다")
        if not 1 <= self.hybrid_sparse_candidates <= 1000:
            raise ValueError("hybrid_sparse_candidates는 1 이상 1000 이하여야 합니다")
        if not 72 <= self.render_dpi <= 600:
            raise ValueError("render_dpi는 72 이상 600 이하여야 합니다")
        if not 72 <= self.page_image_dpi <= 300:
            raise ValueError("page_image_dpi는 72 이상 300 이하여야 합니다")
        if not 320 <= self.page_image_max_width <= 4096:
            raise ValueError("page_image_max_width는 320 이상 4096 이하여야 합니다")
        if self.ocr_mode not in {"off", "auto", "force"}:
            raise ValueError("ocr_mode는 off|auto|force여야 합니다")
        if self.ocr_min_chars_per_page < 0:
            raise ValueError("ocr_min_chars_per_page는 0 이상이어야 합니다")
        if self.bm25_k1 <= 0:
            raise ValueError("bm25_k1은 0보다 커야 합니다")
        if not 0 <= self.bm25_b <= 1:
            raise ValueError("bm25_b는 0 이상 1 이하여야 합니다")
        if not 0 <= self.min_dense_score <= 1:
            raise ValueError("min_dense_score는 0 이상 1 이하여야 합니다")
        if not 0 <= self.rel_score_ratio <= 1:
            raise ValueError("rel_score_ratio는 0 이상 1 이하여야 합니다")
        if self.reranker not in {"off", "lexical", "cross"}:
            raise ValueError("reranker는 off|lexical|cross여야 합니다")
        if not 1 <= self.rerank_fetch_k <= 100:
            raise ValueError("rerank_fetch_k는 1 이상 100 이하여야 합니다")
        rerank_weights = (
            self.rerank_lexical_weight,
            self.rerank_heading_weight,
            self.rerank_table_weight,
            self.rerank_amount_weight,
            self.rerank_code_weight,
            self.rerank_length_weight,
        )
        if any(weight < 0 for weight in rerank_weights):
            raise ValueError("리랭커 가중치는 0 이상이어야 합니다")
        if not 0 <= self.chunk_boundary_window <= 800:
            raise ValueError("chunk_boundary_window는 0 이상 800 이하여야 합니다")
        if self.log_max_bytes < 0:
            raise ValueError("log_max_bytes는 0 이상이어야 합니다(0=회전 안 함)")
        if not 1 <= self.log_backups <= 20:
            raise ValueError("log_backups는 1 이상 20 이하여야 합니다")

    # 파생 경로
    @property
    def parsed_dir(self) -> Path:
        return self.data_dir / "parsed"

    @property
    def manifests_dir(self) -> Path:
        return self.data_dir / "manifests"

    def parsed_doc_dir(self, document_id: str) -> Path:
        document_id = validate_document_id(document_id)
        target = self.parsed_dir / document_id
        if not target.resolve().is_relative_to(self.parsed_dir.resolve()):
            raise ValueError(f"안전하지 않은 document_id: {document_id!r}")
        return target

    def pages_dir(self, document_id: str) -> Path:
        return self.parsed_doc_dir(document_id) / "pages"

    def manifest_path(self, document_id: str) -> Path:
        document_id = validate_document_id(document_id)
        target = self.manifests_dir / f"{document_id}.json"
        if not target.resolve().is_relative_to(self.manifests_dir.resolve()):
            raise ValueError(f"안전하지 않은 document_id: {document_id!r}")
        return target

    def collection_name(
        self,
        embedding_model: str | None = None,
        document_id: str | None = None,
    ) -> str:
        model = embedding_model or self.embedding_model
        if model not in COLLECTION_BY_MODEL:
            raise ValueError(f"알 수 없는 임베딩 모델: {model} (가능: {list(COLLECTION_BY_MODEL)})")
        if not isinstance(document_id, str) or not document_id.strip():
            raise ValueError("컬렉션 이름을 만들려면 document_id가 필요합니다")

        # 사람이 알아볼 수 있는 이름은 유지하되 Qdrant 이름에 부적합한 문자는 제거한다.
        # 서로 다른 원본이 같은 정규화 결과가 되어도 원본 해시가 컬렉션 충돌을 막는다.
        normalized = re.sub(r"\s+", "_", document_id.strip())
        normalized = re.sub(r"[^\w]", "", normalized, flags=re.UNICODE)
        normalized = re.sub(r"_+", "_", normalized).strip("_") or "document"
        digest = hashlib.blake2b(document_id.encode("utf-8"), digest_size=3).hexdigest()
        return f"rag_{model}_{normalized}_{digest}"

    def dimension(self, embedding_model: str | None = None) -> int:
        model = embedding_model or self.embedding_model
        return DIMENSION_BY_MODEL[model]

def load_config(dotenv_path: Path | None = None) -> Config:
    load_dotenv(dotenv_path)
    return Config()

