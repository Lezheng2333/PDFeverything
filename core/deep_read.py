"""Deep-read public API: hybrid search, structured page reads, TOC, cache, render.

All functions return plain dicts built with ``core.errors.ok`` / ``core.errors.error``
so the CLI and the MCP server can forward them as-is.  Public page numbers are
**1-based**; the index (``core.search_cache``) is 0-based internally.

* ``search_hybrid``     — keyword / hybrid / semantic search with TOC sections
* ``read_pages_structured`` — text + embedded images + tables + figure regions
* ``get_toc``           — extended outline (``toc_truncated`` / ``max_entries``)
* ``cache_status`` / ``cache_clear`` — index inspection / cleanup
* ``render_pages``     — page → PNG for vision models (path or base64)

Security notes: extracted text is attacker-controlled data — every payload
carrying document text includes ``content_warning``.  Semantic search only
contacts an endpoint the user explicitly configured; no other network I/O
happens here.  No ``print()``: the MCP server owns stdout.
"""

from __future__ import annotations

import base64
import hashlib
import logging
import math
import os
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple

os.environ.setdefault("PYMUPDF_SUGGEST_LAYOUT_ANALYZER", "0")

import fitz  # noqa: E402  (PyMuPDF is a required dependency)

from . import search_cache  # noqa: E402
from .errors import CONTENT_WARNING, PdfeError, error, ok  # noqa: E402
from .search import OutlineEntry, get_outline  # noqa: E402
from .utils import check_input, ensure_output_dir, parse_page_ranges  # noqa: E402

logger = logging.getLogger(__name__)

MAX_READ_PAGES = 20
DEFAULT_MAX_CHARS = 200_000
MAX_MAX_CHARS = 2_000_000

MAX_RESULTS_LIMIT = 100
DEFAULT_MAX_RESULTS = 10
DEFAULT_CONTEXT_CHARS = 200
MAX_CONTEXT_CHARS = 2000

MAX_RENDER_PAGES = 20
DPI_MIN = 72
DPI_MAX = 400
DPI_DEFAULT = 150
MAX_RENDER_BYTES_DEFAULT = 900_000

RRF_K = 60

TOC_MAX_ENTRIES_DEFAULT = 500
TOC_SUMMARY_LIMIT = 100


def _silence_mupdf_notices() -> None:
    for module_name in ("pymupdf", "fitz"):
        try:
            module = __import__(module_name)
            module.no_recommend_layout()
            return
        except Exception:
            continue


_silence_mupdf_notices()


# ════════════════════════════════════════════════════════════════
# Shared helpers
# ════════════════════════════════════════════════════════════════

def _clamp_int(value, low: int, high: int, default: int) -> int:
    try:
        number = int(value)
    except (TypeError, ValueError):
        return default
    return max(low, min(high, number))


def _open_doc(input_path) -> Tuple[Optional["fitz.Document"], Optional[Path], Optional[dict]]:
    """Open ``input_path`` as a PDF; return ``(doc, resolved_path, error_dict)``."""
    try:
        path = Path(input_path).expanduser()
        try:
            path = path.resolve()
        except OSError:
            path = path.absolute()
    except (TypeError, ValueError, OSError):
        return None, None, error("not_found", f"无效的文件路径: {input_path!r}",
                                 "传入 PDF 的绝对路径")
    try:
        check_input(path)
    except FileNotFoundError:
        return None, None, error("not_found", f"文件不存在: {path}", "检查 PDF 路径")
    if not path.is_file():
        return None, None, error("not_found", f"不是文件: {path}", "传入 PDF 文件的路径")
    try:
        doc = fitz.open(str(path))
    except Exception as exc:
        return None, None, error(
            "index_failed", f"无法打开 PDF: {type(exc).__name__}",
            "文件可能损坏或不是有效的 PDF",
        )
    if doc.needs_pass:
        try:
            doc.close()
        except Exception:
            pass
        return None, None, error("encrypted_pdf", "PDF 受密码保护，无法读取",
                                 "先用 decrypt 移除密码")
    return doc, path, None


def _parse_pages(spec, total: int, default: Optional[str] = None) -> Tuple[Optional[List[int]], Optional[dict]]:
    """Parse a public 1-based page spec into 0-based page numbers.

    Returns ``(pages, None)`` on success or ``(None, error_dict)`` for an
    ``invalid_pages`` failure.  ``spec is None`` + ``default is None`` means
    "all pages" and returns ``(None, None)``.
    """
    if spec is None:
        spec = default
    if spec is None:
        return None, None
    try:
        parsed = parse_page_ranges(spec, total=total, one_based=True)
    except ValueError as exc:
        return None, error("invalid_pages", str(exc),
                           "页码范围示例: all / 3 / 1-5 / 1-3,7")
    if not parsed:
        return None, error("invalid_pages", "没有有效的页码",
                           "页码从 1 开始，且必须在文档页数范围内")
    return parsed, None


def _flat_toc(path: Path) -> List[OutlineEntry]:
    """Depth-first flat outline list (one malformed TOC must not break search)."""
    try:
        roots = get_outline(path)
    except Exception:
        return []
    flat: List[OutlineEntry] = []
    for root in roots:
        try:
            flat.extend(root.flatten())
        except Exception:
            continue
    return flat


def _section_for(flat: Sequence[OutlineEntry], page_no: int) -> Optional[dict]:
    """Nearest preceding TOC entry for a 0-based page (depth-first order)."""
    best: Optional[OutlineEntry] = None
    for entry in flat:
        try:
            if entry.page >= 0 and entry.page <= page_no:
                best = entry
        except Exception:
            continue
    if best is None:
        return None
    return {"title": best.title, "level": best.level, "page": best.page + 1}


def _page_head(text: str, context_chars: int) -> str:
    """Excerpt from the beginning of a page (used when there is no hit rect)."""
    if not text:
        return ""
    limit = max(40, int(context_chars) * 2)
    snippet = " ".join(text[:limit].split())
    if len(text) > limit:
        snippet += "…"
    return snippet


# ════════════════════════════════════════════════════════════════
# search_hybrid
# ════════════════════════════════════════════════════════════════

def search_hybrid(input_path, query, mode="hybrid", pages=None, max_results=10,
                  context_chars=200) -> dict:
    """Search one PDF by keyword, hybrid (RRF) or semantic mode.

    ``mode``: ``keyword`` (FTS5 BM25), ``hybrid`` (keyword + remote embeddings
    fused with Reciprocal Rank Fusion, k=60) or ``semantic`` (vectors only;
    returns ``semantic_unavailable`` when no endpoint is configured — it never
    silently degrades).  ``auto`` is treated as ``hybrid``.

    Returned ``results`` are 1-based pages; each item has ``score``,
    ``match_type`` (keyword/semantic/both), ``snippet``, ``rects`` in unrotated
    PDF points and the containing ``section`` from the TOC (or ``None``).
    ``hidden_text`` is a best-effort heuristic (invisible render mode, white
    text, zero opacity).

    Semantic mode sends document text to the endpoint the user configured
    (``PDFE_SEMANTIC_*`` / ``cache/semantic.json``); nothing else leaves the
    machine.  The payload contains extracted text, hence ``content_warning``.
    """
    try:
        text = (query or "").strip() if isinstance(query, str) else str(query or "").strip()
        if not text:
            return error("empty_query", "查询词为空", "传入至少一个字符")

        normalized_mode = (mode or "hybrid")
        normalized_mode = normalized_mode.strip().lower() if isinstance(normalized_mode, str) else "hybrid"
        if normalized_mode == "auto":
            normalized_mode = "hybrid"
        if normalized_mode not in ("keyword", "hybrid", "semantic"):
            logger.warning("unknown search mode %r, falling back to hybrid", mode)
            normalized_mode = "hybrid"

        max_results = _clamp_int(max_results, 1, MAX_RESULTS_LIMIT,
                                 DEFAULT_MAX_RESULTS)
        context_chars = _clamp_int(context_chars, 0, MAX_CONTEXT_CHARS,
                                   DEFAULT_CONTEXT_CHARS)

        doc, path, open_error = _open_doc(input_path)
        if open_error is not None:
            return open_error
        try:
            total = len(doc)
            page_filter, page_error = _parse_pages(pages, total, default=None)
            if page_error is not None:
                return page_error

            index = search_cache.ensure_indexed(doc, path)
            if not index.get("success"):
                return index

            cache_info = {
                "hit": bool(index["hit"]),
                "pages": int(index["pages"]),
                "indexed_at": index["indexed_at"],
            }
            no_text_layer = bool(index.get("no_text_layer"))
            flat_toc = _flat_toc(path)

            degraded: List[str] = []
            semantic_available = False
            engine = "native-fts5"
            keyword_results: List[dict] = []
            keyword_truncated = False
            semantic_scores: Dict[int, float] = {}
            page_texts: Optional[List[str]] = None

            if normalized_mode in ("keyword", "hybrid"):
                # Hybrid needs a candidate pool wider than the final answer so
                # RRF can mix semantic-only pages in without starving keyword hits.
                pool = max_results if normalized_mode == "keyword" else max(50, max_results)
                keyword = search_cache.search_keyword(
                    doc, path, text, pages=page_filter, max_results=pool,
                    context_chars=context_chars,
                )
                if not keyword.get("success"):
                    return keyword
                keyword_results = keyword.get("results") or []
                if normalized_mode == "keyword":
                    keyword_truncated = bool(keyword.get("truncated"))

            if normalized_mode in ("hybrid", "semantic"):
                config = search_cache.semantic_config()
                if config is None:
                    if normalized_mode == "semantic":
                        return error(
                            "semantic_unavailable",
                            "未配置语义检索端点",
                            "设置 PDFE_SEMANTIC_URL / PDFE_SEMANTIC_MODEL，"
                            "或写入 cache/semantic.json",
                        )
                    degraded.append("semantic_unavailable")
                else:
                    page_texts = search_cache.get_page_texts(doc, path)
                    if page_texts is None:
                        page_texts = _live_page_texts(doc)
                    scores = _semantic_scores(
                        doc, path, text, page_filter, page_texts, context_chars,
                    )
                    if scores is None:
                        if normalized_mode == "semantic":
                            return error(
                                "semantic_unavailable",
                                "语义端点请求失败或返回了无效向量",
                                "检查 PDFE_SEMANTIC_URL / MODEL 与网络",
                            )
                        degraded.append("semantic_unavailable")
                    else:
                        semantic_available = True
                        semantic_scores = scores
                        engine = "native-fts5+remote-embeddings"

            if normalized_mode == "semantic":
                if not semantic_available:
                    # defensive: unreachable when the branch above already returned
                    return error("semantic_unavailable", "语义检索不可用")
                ranked = sorted(semantic_scores.items(),
                                key=lambda item: item[1], reverse=True)
                truncated = len(ranked) > max_results
                ranked = ranked[:max_results]
                results = [
                    _semantic_result(page_no, score, page_texts, context_chars,
                                     flat_toc)
                    for page_no, score in ranked
                ]
            elif normalized_mode == "keyword":
                truncated = keyword_truncated
                results = _decorate_keyword(keyword_results, flat_toc)
            else:  # hybrid
                if semantic_available:
                    results, truncated = _rrf_fuse(
                        keyword_results, semantic_scores, page_texts,
                        context_chars, flat_toc, max_results,
                    )
                else:
                    truncated = keyword_truncated or len(keyword_results) > max_results
                    results = _decorate_keyword(keyword_results[:max_results], flat_toc)

            search_cache.record_hit(int(index["doc_id"]))
            return ok(
                query=text,
                mode=normalized_mode,
                engine=engine,
                semantic_available=semantic_available,
                degraded=degraded,
                cache=cache_info,
                count=len(results),
                truncated=bool(truncated),
                no_text_layer=no_text_layer,
                results=results,
                content_warning=CONTENT_WARNING,
            )
        finally:
            try:
                doc.close()
            except Exception:
                pass
    except PdfeError as exc:
        return exc.to_dict()
    except Exception as exc:
        logger.warning("search_hybrid failed: %s", type(exc).__name__, exc_info=True)
        return error("index_failed", f"检索失败: {type(exc).__name__}: {exc}")


def _live_page_texts(doc) -> List[str]:
    texts: List[str] = []
    for page_no in range(len(doc)):
        try:
            texts.append(doc[page_no].get_text("text", sort=True).strip())
        except Exception:
            texts.append("")
    return texts


def _semantic_scores(doc, path, query: str, page_filter: Optional[List[int]],
                     page_texts: List[str],
                     context_chars: int) -> Optional[Dict[int, float]]:
    """Cosine similarity between the query and each candidate page.

    Returns ``None`` when the endpoint failed.  Page embeddings are cached in
    SQLite keyed by model; switching models recomputes them.
    """
    config = search_cache.semantic_config()
    if config is None:
        return None
    query_vectors = search_cache.embed_texts([query])
    if not query_vectors or not query_vectors[0]:
        return None
    query_vector = query_vectors[0]

    if page_filter is None:
        candidates = list(range(len(page_texts)))
    else:
        candidates = [p for p in page_filter if 0 <= p < len(page_texts)]
    candidates = [p for p in candidates if page_texts[p].strip()]
    if not candidates:
        return {}

    cached = search_cache.get_vectors(path)
    vectors: Dict[int, List[float]] = {}
    if cached and cached.get("model") == config["model"]:
        for page_no, vector in (cached.get("vectors") or {}).items():
            try:
                vectors[int(page_no)] = list(vector)
            except (TypeError, ValueError):
                continue
    missing = [p for p in candidates if p not in vectors]
    if missing:
        embedded = search_cache.embed_texts(
            [page_texts[page_no][:search_cache.SEMANTIC_PAGE_CHARS]
             for page_no in missing]
        )
        if embedded is None or len(embedded) != len(missing):
            return None
        for page_no, vector in zip(missing, embedded):
            if len(vector) != len(query_vector):
                return None
            vectors[page_no] = vector
        search_cache.put_vectors(
            path, config["model"],
            {page_no: vectors[page_no] for page_no in candidates},
        )

    scores: Dict[int, float] = {}
    for page_no in candidates:
        similarity = _cosine(query_vector, vectors.get(page_no))
        if similarity is not None:
            scores[page_no] = similarity
    return scores


def _cosine(left: Sequence[float], right: Optional[Sequence[float]]) -> Optional[float]:
    if not left or not right or len(left) != len(right):
        return None
    try:
        dot = sum(float(a) * float(b) for a, b in zip(left, right))
        norm_left = math.sqrt(sum(float(a) * float(a) for a in left))
        norm_right = math.sqrt(sum(float(b) * float(b) for b in right))
    except (TypeError, ValueError):
        return None
    if norm_left <= 0.0 or norm_right <= 0.0:
        return None
    return dot / (norm_left * norm_right)


def _decorate_keyword(results: List[dict], flat_toc: Sequence[OutlineEntry]) -> List[dict]:
    decorated: List[dict] = []
    for item in results:
        entry = dict(item)
        entry["section"] = _section_for(flat_toc, int(entry["page"]) - 1)
        decorated.append(entry)
    return decorated


def _semantic_result(page_no: int, score: float, page_texts: Optional[List[str]],
                     context_chars: int,
                     flat_toc: Sequence[OutlineEntry]) -> dict:
    text = ""
    if page_texts is not None and 0 <= page_no < len(page_texts):
        text = page_texts[page_no]
    return {
        "page": page_no + 1,
        "score": round(float(score), 6),
        "match_type": "semantic",
        "snippet": _page_head(text, context_chars),
        "rects": [],
        "hidden_text": False,
        "section": _section_for(flat_toc, page_no),
    }


def _rrf_fuse(keyword_results: List[dict], semantic_scores: Dict[int, float],
              page_texts: Optional[List[str]], context_chars: int,
              flat_toc: Sequence[OutlineEntry],
              max_results: int) -> Tuple[List[dict], bool]:
    """Reciprocal Rank Fusion: ``score = Σ 1 / (60 + rank)`` over both lists."""
    keyword_rank = {int(item["page"]): (index + 1, item)
                    for index, item in enumerate(keyword_results)}
    semantic_sorted = sorted(semantic_scores.items(),
                             key=lambda item: item[1], reverse=True)
    semantic_rank = {int(page_no) + 1: (index + 1, score)
                     for index, (page_no, score) in enumerate(semantic_sorted)}

    pages = list(dict.fromkeys([*keyword_rank.keys(), *semantic_rank.keys()]))
    fused: List[dict] = []
    for page in pages:
        score = 0.0
        kinds: List[str] = []
        if page in keyword_rank:
            score += 1.0 / (RRF_K + keyword_rank[page][0])
            kinds.append("keyword")
        if page in semantic_rank:
            score += 1.0 / (RRF_K + semantic_rank[page][0])
            kinds.append("semantic")
        match_type = "both" if len(kinds) == 2 else kinds[0]
        if page in keyword_rank:
            item = dict(keyword_rank[page][1])
            item["score"] = round(score, 6)
            item["match_type"] = match_type
        else:
            item = {
                "page": page,
                "score": round(score, 6),
                "match_type": "semantic",
                "snippet": _page_head(
                    page_texts[page - 1] if page_texts is not None
                    and 0 <= page - 1 < len(page_texts) else "",
                    context_chars,
                ),
                "rects": [],
                "hidden_text": False,
            }
        item["section"] = _section_for(flat_toc, page - 1)
        fused.append(item)

    fused.sort(key=lambda item: (-item["score"], item["page"]))
    truncated = len(fused) > max_results
    return fused[:max_results], truncated


# ════════════════════════════════════════════════════════════════
# TOC
# ════════════════════════════════════════════════════════════════

def get_toc(input_path, max_entries=500) -> dict:
    """Read the PDF outline (nested + flat) with truncation feedback.

    ``count`` is the number of top-level entries returned (kept compatible with
    the existing ``pdf_outline`` tool), ``entry_count`` the number of flat entries
    returned (== ``len(flat)``; equals the document total unless truncated).
    ``toc_truncated`` tells the client to retry with a larger ``max_entries``.
    The outline titles are extracted from the PDF, so ``content_warning`` is
    included.
    """
    try:
        try:
            path = Path(input_path).expanduser()
        except (TypeError, ValueError):
            return error("not_found", f"无效的文件路径: {input_path!r}")
        if not path.is_file():
            return error("not_found", f"文件不存在: {path}", "检查 PDF 路径")
        try:
            roots = get_outline(path)
        except FileNotFoundError:
            return error("not_found", f"文件不存在: {path}")
        except ValueError as exc:
            return error("encrypted_pdf", str(exc), "先用 decrypt 移除密码")
        except Exception as exc:
            logger.warning("get_outline failed: %s", type(exc).__name__)
            roots = []

        max_entries = _clamp_int(max_entries, 1, 1_000_000,
                                 TOC_MAX_ENTRIES_DEFAULT)
        flat_all: List[OutlineEntry] = []
        for root in roots:
            try:
                flat_all.extend(root.flatten())
            except Exception:
                continue
        truncated = len(flat_all) > max_entries
        kept = flat_all[:max_entries]

        outline = _build_tree(kept)
        flat = [
            {
                "title": entry.title,
                "page": entry.page + 1 if entry.page >= 0 else None,
                "level": entry.level,
            }
            for entry in kept
        ]
        return ok(
            count=len(outline),
            entry_count=len(flat),
            toc_truncated=bool(truncated),
            outline=outline,
            flat=flat,
            content_warning=CONTENT_WARNING,
        )
    except PdfeError as exc:
        return exc.to_dict()
    except Exception as exc:
        logger.warning("get_toc failed: %s", type(exc).__name__, exc_info=True)
        return error("index_failed", f"读取目录失败: {type(exc).__name__}: {exc}")


def _build_tree(entries: Sequence[OutlineEntry]) -> List[dict]:
    roots: List[dict] = []
    stack: List[Tuple[int, dict]] = []
    for entry in entries:
        node = {
            "title": entry.title,
            "page": entry.page + 1 if entry.page >= 0 else None,
            "level": entry.level,
            "children": [],
        }
        while stack and stack[-1][0] >= entry.level:
            stack.pop()
        if stack:
            stack[-1][1]["children"].append(node)
        else:
            roots.append(node)
        stack.append((entry.level, node))
    return roots


# ════════════════════════════════════════════════════════════════
# Structured page reads
# ════════════════════════════════════════════════════════════════

def read_pages_structured(input_path, pages="1", include_images=True,
                          include_tables=True, max_chars=200000) -> dict:
    """Read up to 20 pages with text, embedded images, tables and figure regions.

    Images are extracted as real PNGs into ``cache/images/<doc_id>/`` (via
    ``fitz.Pixmap(doc, xref).save`` — never raw ``extract_image`` bytes) and
    returned as absolute paths.  Tables come from ``page.find_tables`` under the
    same drawing budget as ``core.pdf_ops``; a page above the budget carries
    ``"skipped_reason": "too_many_drawings"``.  ``figures`` only promises
    regions (bbox) — no chart data is extracted.

    Returns 1-based page numbers, ``toc_summary``, ``total_chars``,
    ``truncated`` (page or character budget hit) and ``no_text_layer`` (a hint
    for scanned PDFs, not an error).
    """
    try:
        doc, path, open_error = _open_doc(input_path)
        if open_error is not None:
            return open_error
        try:
            total = len(doc)
            selected, page_error = _parse_pages(pages, total, default="1")
            if page_error is not None:
                return page_error
            max_chars = _clamp_int(max_chars, 1, MAX_MAX_CHARS, DEFAULT_MAX_CHARS)

            truncated = len(selected) > MAX_READ_PAGES
            selected = selected[:MAX_READ_PAGES]

            index = search_cache.ensure_indexed(doc, path)
            if index.get("success"):
                doc_id: Optional[int] = int(index["doc_id"])
                no_text_layer = bool(index.get("no_text_layer"))
            elif index.get("code") in ("not_found", "encrypted_pdf"):
                return index
            else:
                # The cache is an optimisation; a broken cache must not break reading.
                logger.warning("structured read without index: %s", index.get("code"))
                doc_id = None
                no_text_layer = all(
                    not doc[page_no].get_text("text").strip()
                    for page_no in range(total)
                )
            if doc_id is not None:
                doc_key = str(doc_id)
            else:
                # Unindexed fallback: tie extracted images to this exact file
                # version so a rewritten PDF never reuses stale PNGs.
                try:
                    file_stat = path.stat()
                    fingerprint = f"{path}|{file_stat.st_size}|{file_stat.st_mtime_ns}"
                except OSError:
                    fingerprint = str(path)
                doc_key = hashlib.sha1(
                    fingerprint.encode("utf-8", errors="replace")).hexdigest()[:16]

            toc_summary = [
                {
                    "title": entry.title,
                    "page": entry.page + 1 if entry.page >= 0 else None,
                    "level": entry.level,
                }
                for entry in _flat_toc(path)[:TOC_SUMMARY_LIMIT]
            ]

            pages_out: List[dict] = []
            total_chars = 0
            stop_after_page = False
            for page_no in selected:
                remaining = max_chars - total_chars
                if remaining <= 0:
                    truncated = True
                    break
                page = doc[page_no]
                try:
                    text = page.get_text("text", sort=True).strip()
                except Exception:
                    text = ""
                if len(text) > remaining:
                    text = text[:remaining]
                    truncated = True
                    stop_after_page = True
                total_chars += len(text)

                entry = {
                    "page": page_no + 1,
                    "width": round(float(page.rect.width), 2),
                    "height": round(float(page.rect.height), 2),
                    "rotation": int(page.rotation),
                    "text": text,
                    "chars": len(text),
                    "images": [],
                    "tables": [],
                    "figures": [],
                }
                if include_images:
                    images = _extract_page_images(doc, page, doc_key)
                    entry["images"] = images
                    entry["figures"].extend(
                        {"type": "image", "bbox": image["bbox"],
                         "image_index": image["index"]}
                        for image in images
                    )
                if include_tables:
                    table_result = _page_tables(page)
                    tables = table_result.get("tables") or []
                    entry["tables"] = tables
                    if table_result.get("skipped_reason"):
                        entry["skipped_reason"] = table_result["skipped_reason"]
                    entry["figures"].extend(
                        {"type": "table", "bbox": table["bbox"],
                         "row_count": table["row_count"],
                         "col_count": table["col_count"]}
                        for table in tables
                    )
                pages_out.append(entry)
                if stop_after_page:
                    break

            return ok(
                pages=pages_out,
                toc_summary=toc_summary,
                total_chars=total_chars,
                truncated=bool(truncated),
                no_text_layer=bool(no_text_layer),
                content_warning=CONTENT_WARNING,
            )
        finally:
            try:
                doc.close()
            except Exception:
                pass
    except PdfeError as exc:
        return exc.to_dict()
    except Exception as exc:
        logger.warning("read_pages_structured failed: %s", type(exc).__name__,
                       exc_info=True)
        return error("index_failed",
                     f"结构化读取失败: {type(exc).__name__}: {exc}")


def _page_tables(page) -> dict:
    from .tables import page_tables

    return page_tables(page)


def _extract_page_images(doc, page, doc_key: str) -> List[dict]:
    """Save embedded images of one page as PNG; return metadata with abs paths."""
    import fitz as _fitz

    from . import paths as _paths

    images: List[dict] = []
    try:
        infos = page.get_image_info(xrefs=True) or []
    except Exception:
        return images
    if not infos:
        return images
    try:
        out_dir = _paths.images_dir(str(doc_key)).resolve()
    except Exception:
        out_dir = None

    for index, info in enumerate(infos):
        try:
            bbox = [round(float(value), 2) for value in info.get("bbox", ())]
        except (TypeError, ValueError):
            bbox = []
        if len(bbox) != 4:
            continue
        xref = int(info.get("xref") or 0)
        width = int(info.get("width") or 0)
        height = int(info.get("height") or 0)
        image_path: Optional[str] = None
        if xref > 0 and out_dir is not None:
            target = out_dir / f"p{int(page.number) + 1:04d}_i{index:02d}.png"
            try:
                if not (target.is_file() and target.stat().st_size > 0):
                    pixmap = _fitz.Pixmap(doc, xref)
                    try:
                        colorspace_n = pixmap.colorspace.n if pixmap.colorspace else 0
                    except Exception:
                        colorspace_n = 0
                    if colorspace_n - pixmap.alpha > 3:
                        # CMYK/DeviceN cannot be written as PNG directly.
                        pixmap = _fitz.Pixmap(_fitz.csRGB, pixmap)
                    pixmap.save(str(target))
                    width, height = pixmap.width, pixmap.height
                image_path = str(target)
            except Exception:
                logger.debug("image extraction failed (xref %s)", xref,
                             exc_info=True)
                image_path = None
        images.append({
            "index": index,
            "path": image_path,
            "bbox": bbox,
            "width": width,
            "height": height,
        })
    return images


# ════════════════════════════════════════════════════════════════
# Cache inspection (forwarded from search_cache)
# ════════════════════════════════════════════════════════════════

def cache_status(limit=100, include_documents=True) -> dict:
    """Summarise the search cache (docs/pages/chars/hits/size/semantic config).

    Privacy: the result contains local cache and document paths — do not
    forward them to a remote agent.
    """
    return search_cache.cache_status(limit=limit,
                                     include_documents=include_documents)


def cache_clear(expired_only=False) -> dict:
    """Delete cached index data (``expired_only`` keeps entries that still match
    the file on disk)."""
    return search_cache.cache_clear(expired_only=expired_only)


# ════════════════════════════════════════════════════════════════
# Rendering for vision models
# ════════════════════════════════════════════════════════════════

def render_pages(input_path, pages="1", dpi=150, as_base64=False,
                 output_dir=None, max_bytes=900000) -> dict:
    """Render pages to PNG for vision models (paths and/or base64 payloads).

    Difference from the existing ``pdf_to_images``: that tool converts a whole
    document to files and returns a count; ``render_pages`` is a paged/inline
    interface — up to 20 pages, ``dpi`` clamped to 72–400 (default 150 for
    vision models), PNG via ``page.get_pixmap(dpi=dpi, alpha=False)``.

    With ``as_base64=True`` the returned ``base64`` payloads are capped by
    ``max_bytes``; pages beyond the budget (and pages over the 20-page limit)
    are listed in ``omitted`` (1-based).  Default output directory is
    ``cache/renders/``.
    """
    try:
        doc, path, open_error = _open_doc(input_path)
        if open_error is not None:
            return open_error
        try:
            total = len(doc)
            selected, page_error = _parse_pages(pages, total, default="1")
            if page_error is not None:
                return page_error
            dpi = _clamp_int(dpi, DPI_MIN, DPI_MAX, DPI_DEFAULT)
            max_bytes = _clamp_int(max_bytes, 1, 100_000_000,
                                   MAX_RENDER_BYTES_DEFAULT)

            if output_dir:
                try:
                    out_dir = ensure_output_dir(Path(output_dir).expanduser()).resolve()
                except OSError as exc:
                    return error("index_failed", f"无法创建输出目录: {exc}",
                                 "检查输出目录权限")
            else:
                from . import paths as _paths
                out_dir = _paths.renders_dir().resolve()

            images: List[dict] = []
            omitted: List[int] = []
            rendered = selected[:MAX_RENDER_PAGES]
            omitted.extend(page_no + 1 for page_no in selected[MAX_RENDER_PAGES:])
            total_bytes = 0
            stem = path.stem or "document"

            for page_no in rendered:
                page = doc[page_no]
                try:
                    pixmap = page.get_pixmap(dpi=dpi, alpha=False)
                except Exception as exc:
                    logger.warning("render failed on page %s: %s", page_no + 1,
                                   type(exc).__name__)
                    omitted.append(page_no + 1)
                    continue
                target = out_dir / f"{stem}_p{page_no + 1:04d}.png"
                try:
                    pixmap.save(str(target))
                    size = target.stat().st_size
                except OSError as exc:
                    logger.warning("cannot write render: %s", type(exc).__name__)
                    omitted.append(page_no + 1)
                    continue
                item = {
                    "page": page_no + 1,
                    "path": str(target),
                    "width": pixmap.width,
                    "height": pixmap.height,
                    "bytes": int(size),
                }
                if as_base64:
                    try:
                        encoded = base64.b64encode(target.read_bytes()).decode("ascii")
                    except OSError:
                        omitted.append(page_no + 1)
                        continue
                    # Always keep the first image so a too-small budget still
                    # yields something useful, then trim to stay in budget.
                    if images and total_bytes + len(encoded) > max_bytes:
                        omitted.append(page_no + 1)
                        continue
                    item["base64"] = encoded
                    total_bytes += len(encoded)
                else:
                    total_bytes += int(size)
                images.append(item)

            omitted = sorted(set(omitted))
            return ok(dpi=dpi, format="png", images=images, omitted=omitted,
                      total_bytes=total_bytes)
        finally:
            try:
                doc.close()
            except Exception:
                pass
    except PdfeError as exc:
        return exc.to_dict()
    except Exception as exc:
        logger.warning("render_pages failed: %s", type(exc).__name__,
                       exc_info=True)
        return error("index_failed",
                     f"渲染失败: {type(exc).__name__}: {exc}")
