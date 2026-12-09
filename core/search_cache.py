"""SQLite FTS5 search index for the v2.1.0 deep-read features.

Design notes
------------
* FTS5's default ``unicode61`` tokenizer treats a whole CJK run ("增值税") as a
  *single* token, so ``MATCH '增值税'`` would also match only whole runs and
  ``MATCH '发票'`` would find nothing.  Every indexed page — and every query —
  therefore goes through :func:`tokenize`, which emits CJK unigrams **and**
  bigrams plus latin/digit words.  This makes 1-character and 2-character
  Chinese queries work without shipping a local segmenter.
* The index lives in ``core.paths.cache_db_path()`` and is invalidated by
  ``path + size + mtime_ns``.  A document that changed on disk has its pages,
  FTS rows and vectors dropped and rebuilt on the next call.
* The database (0600) and its directory (0700) contain extracted document text:
  treat them as private data.  ``cache_status`` returns local paths — do not
  forward those to a remote agent.
* Semantic search is an *optional* remote embedding endpoint
  (``PDFE_SEMANTIC_URL`` / ``PDFE_SEMANTIC_MODEL`` / ``PDFE_SEMANTIC_KEY``, or
  ``cache/semantic.json``).  Only HTTPS or loopback HTTP is accepted, so
  document text never silently leaves the machine in plaintext.  Nothing is
  sent unless the user configured an endpoint.
* No ``print()`` here: the MCP server uses stdout for JSON-RPC.  Diagnostics go
  through ``logging`` (stderr), and document text is never logged.
"""

from __future__ import annotations

import json
import logging
import os
import re
import sqlite3
import struct
import unicodedata
import urllib.request
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

from .errors import CONTENT_WARNING, PdfeError, error, ok

logger = logging.getLogger(__name__)

# CJK Unified Ideographs + Compatibility Ideographs.  Ranges beyond these
# (kana, hangul) are tokenized as latin-style words by the ``isalnum`` branch,
# which is good enough for search: kana/hangul rarely need bigrams.
CJK = re.compile(r"[\u3400-\u9fff\uf900-\ufaff]")

DEFAULT_MAX_RESULTS = 10
MAX_RESULTS_LIMIT = 100
DEFAULT_CONTEXT_CHARS = 200
MAX_CONTEXT_CHARS = 2000

SEMANTIC_BATCH = 32
SEMANTIC_TIMEOUT = 30  # seconds
SEMANTIC_PAGE_CHARS = 4000  # embed at most this much of a page to bound cost
RRF_K = 60


_FTS5_AVAILABLE: Optional[bool] = None


# ════════════════════════════════════════════════════════════════
# Tokenizer
# ════════════════════════════════════════════════════════════════

def tokenize(text: str) -> list[str]:
    """Split text into FTS tokens: CJK unigrams + bigrams, latin word tokens.

    ``NFKC`` normalization + ``casefold`` make full-width and mixed-width
    spellings interchangeable ("ＡＢＣ" == "abc", "％" dropped as punctuation).
    """
    if text is None:
        text = ""
    elif not isinstance(text, str):
        text = str(text)
    text = unicodedata.normalize("NFKC", text).casefold()
    out: List[str] = []
    i = 0
    n = len(text)
    while i < n:
        ch = text[i]
        if CJK.match(ch):
            j = i
            while j < n and CJK.match(text[j]):
                j += 1
            run = text[i:j]
            out.extend(run)  # unigrams — support single-character queries
            out.extend(run[k:k + 2] for k in range(len(run) - 1))  # bigrams
            i = j
        elif ch.isalnum():
            j = i
            while j < n and (text[j].isalnum() or text[j] == "_"):
                j += 1
            out.append(text[i:j])
            i = j
        else:
            i += 1
    return out


def fts5_available() -> bool:
    """Whether the Python sandbox's SQLite has FTS5 compiled in."""
    global _FTS5_AVAILABLE
    if _FTS5_AVAILABLE is None:
        try:
            conn = sqlite3.connect(":memory:")
            try:
                conn.execute("CREATE VIRTUAL TABLE _pdfe_fts5_probe USING fts5(x)")
            finally:
                conn.close()
            _FTS5_AVAILABLE = True
        except sqlite3.Error:
            _FTS5_AVAILABLE = False
    return bool(_FTS5_AVAILABLE)


# ════════════════════════════════════════════════════════════════
# SQLite plumbing
# ════════════════════════════════════════════════════════════════

_SCHEMA = (
    """
    CREATE TABLE IF NOT EXISTS documents (
      id INTEGER PRIMARY KEY,
      path TEXT NOT NULL UNIQUE,
      size INTEGER NOT NULL,
      mtime_ns INTEGER NOT NULL,
      pages INTEGER NOT NULL,
      title TEXT,
      toc_json TEXT,
      indexed_at TEXT NOT NULL,
      hits INTEGER NOT NULL DEFAULT 0,
      bytes INTEGER NOT NULL DEFAULT 0
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS pages (
      doc_id INTEGER NOT NULL,
      page_no INTEGER NOT NULL,
      text TEXT NOT NULL,
      chars INTEGER NOT NULL,
      images_json TEXT,
      tables_json TEXT,
      PRIMARY KEY (doc_id, page_no)
    )
    """,
    """
    CREATE VIRTUAL TABLE IF NOT EXISTS pages_fts USING fts5(
      doc_id UNINDEXED,
      page_no UNINDEXED,
      tokens
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS page_vectors (
      doc_id INTEGER NOT NULL,
      page_no INTEGER NOT NULL,
      model TEXT NOT NULL,
      dim INTEGER NOT NULL,
      vec BLOB NOT NULL,
      PRIMARY KEY (doc_id, page_no, model)
    )
    """,
)


def _chmod_private(path: Path, mode: int) -> None:
    """Best-effort chmod — Windows ignores POSIX modes and that is fine."""
    try:
        os.chmod(path, mode)
    except OSError:
        pass


def _db_files() -> List[Path]:
    from . import paths

    db = paths.cache_db_path()
    return [db, Path(str(db) + "-wal"), Path(str(db) + "-shm")]


def _connect() -> sqlite3.Connection:
    """Open (and initialize) the index database.

    Raises ``PdfeError('cache_unavailable')`` when the DB cannot be opened or
    created — the public boundary converts it to the shared error dict.
    """
    from . import paths

    db_path = paths.cache_db_path()
    conn: Optional[sqlite3.Connection] = None
    try:
        conn = sqlite3.connect(str(db_path), timeout=5.0)
        conn.isolation_level = None  # explicit BEGIN/COMMIT in _index_document
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute("PRAGMA busy_timeout=5000")
        _ensure_schema(conn)
    except (sqlite3.Error, OSError) as exc:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass
        raise PdfeError(
            "cache_unavailable",
            f"无法打开检索缓存数据库: {exc}",
            "检查缓存目录权限（PDFE_DATA_DIR / PDFE_CACHE_MAX_MB）",
        ) from exc
    for path in _db_files():
        _chmod_private(path, 0o600)
    return conn


def _ensure_schema(conn: sqlite3.Connection) -> None:
    for statement in _SCHEMA:
        if "fts5" in statement and not fts5_available():
            continue
        conn.execute(statement)


def _now_iso() -> str:
    """Local ISO-8601 timestamp with UTC offset, e.g. 2026-12-09T16:00:00+08:00."""
    return datetime.now().astimezone().isoformat(timespec="seconds")


def _resolve_path(path) -> Path:
    p = Path(path).expanduser()
    try:
        return p.resolve()
    except OSError:
        return p.absolute()


def _clamp_int(value, low: int, high: int, default: int) -> int:
    try:
        number = int(value)
    except (TypeError, ValueError):
        return default
    return max(low, min(high, number))


def _clear_images(doc_id: int) -> None:
    """Remove extracted images belonging to one document (stale after reindex)."""
    try:
        import shutil

        from . import paths

        directory = paths.images_dir(str(doc_id))
        shutil.rmtree(directory, ignore_errors=True)
    except Exception:  # pragma: no cover - cache cleanup must never crash
        logger.debug("failed to clear image dir for doc %s", doc_id, exc_info=True)


def _clear_images_all() -> None:
    try:
        import shutil

        from . import paths

        root = paths.cache_dir() / "images"
        if root.is_dir():
            for child in root.iterdir():
                if child.is_dir():
                    shutil.rmtree(child, ignore_errors=True)
                else:
                    try:
                        child.unlink()
                    except OSError:
                        pass
    except Exception:  # pragma: no cover
        logger.debug("failed to clear all image dirs", exc_info=True)


def _clear_renders() -> None:
    try:
        from . import paths

        root = paths.renders_dir()
        if not root.is_dir():
            return
        for child in root.iterdir():
            if child.is_file():
                try:
                    child.unlink()
                except OSError:
                    pass
    except Exception:  # pragma: no cover
        logger.debug("failed to clear render dir", exc_info=True)


def _dir_bytes(directory: Path) -> int:
    total = 0
    try:
        if not directory.is_dir():
            return 0
        for child in directory.rglob("*"):
            try:
                if child.is_file():
                    total += child.stat().st_size
            except OSError:
                continue
    except OSError:
        pass
    return total


def _images_bytes() -> int:
    """Bytes used by extracted page images (eviction unit test patches this)."""
    from . import paths

    return _dir_bytes(paths.cache_dir() / "images")


def _db_bytes() -> int:
    total = 0
    for path in _db_files():
        try:
            if path.is_file():
                total += path.stat().st_size
        except OSError:
            continue
    return total


def _cache_usage() -> int:
    from . import paths

    return _db_bytes() + _images_bytes() + _dir_bytes(paths.renders_dir())


# ════════════════════════════════════════════════════════════════
# Indexing
# ════════════════════════════════════════════════════════════════

def _doc_has_no_text(conn: sqlite3.Connection, doc_id: int) -> bool:
    row = conn.execute(
        "SELECT COALESCE(SUM(chars), 0) AS total FROM pages WHERE doc_id = ?",
        (doc_id,),
    ).fetchone()
    return not (row and int(row["total"] or 0) > 0)


def _delete_doc_rows(conn: sqlite3.Connection, doc_id: int) -> None:
    conn.execute("DELETE FROM pages_fts WHERE doc_id = ?", (doc_id,))
    conn.execute("DELETE FROM pages WHERE doc_id = ?", (doc_id,))
    conn.execute("DELETE FROM page_vectors WHERE doc_id = ?", (doc_id,))


def _delete_document(conn: sqlite3.Connection, doc_id: int) -> None:
    _delete_doc_rows(conn, doc_id)
    conn.execute("DELETE FROM documents WHERE id = ?", (doc_id,))
    _clear_images(doc_id)


def ensure_indexed(doc, path, progress_callback=None) -> dict:
    """Create or refresh the FTS index for ``path`` and report cache state.

    ``doc`` may be an open ``fitz.Document`` (shared by the caller, never
    closed here) or ``None`` (opened for the duration of the call).

    Returns ``{"success": True, "doc_id", "hit", "pages", "indexed_at",
    "no_text_layer"}``.  ``hit`` is True when the cache matched the file's
    ``size + mtime_ns`` and no work was done.  ``no_text_layer`` is a hint, not
    an error: a scanned PDF indexes to empty text and search simply finds
    nothing.
    """
    try:
        pdf_path = _resolve_path(path)
        if not pdf_path.is_file():
            return error("not_found", f"文件不存在: {pdf_path}", "检查 PDF 路径")
        if not fts5_available():
            return error(
                "index_failed",
                "当前 Python 的 SQLite 不支持 FTS5，无法建立检索索引",
                "请使用 python.org 官方 Python（其 SQLite 自带 FTS5）",
            )
        try:
            stat = pdf_path.stat()
        except OSError as exc:
            return error("not_found", f"无法访问文件: {exc}", "检查 PDF 路径")

        owns_doc = doc is None
        if owns_doc:
            import fitz
            try:
                doc = fitz.open(str(pdf_path))
            except Exception as exc:
                return error("index_failed", f"无法打开 PDF: {type(exc).__name__}",
                             "文件可能损坏或不是 PDF")
        try:
            if getattr(doc, "needs_pass", False):
                return error("encrypted_pdf", "PDF 受密码保护，无法建立检索索引",
                             "先用 decrypt 移除密码")
            total_pages = len(doc)
            conn: Optional[sqlite3.Connection] = None
            try:
                conn = _connect()
                row = conn.execute(
                    "SELECT id, size, mtime_ns, pages, indexed_at FROM documents "
                    "WHERE path = ?",
                    (str(pdf_path),),
                ).fetchone()
                if (
                    row is not None
                    and int(row["size"]) == stat.st_size
                    and int(row["mtime_ns"]) == stat.st_mtime_ns
                ):
                    return ok(
                        doc_id=int(row["id"]),
                        hit=True,
                        pages=int(row["pages"]),
                        indexed_at=row["indexed_at"],
                        no_text_layer=_doc_has_no_text(conn, int(row["id"])),
                    )
                return _index_document(
                    conn, doc, pdf_path, stat.st_size, stat.st_mtime_ns,
                    total_pages, progress_callback,
                )
            finally:
                if conn is not None:
                    try:
                        conn.close()
                    except Exception:
                        pass
        finally:
            if owns_doc:
                try:
                    doc.close()
                except Exception:
                    pass
    except PdfeError as exc:
        return exc.to_dict()
    except Exception as exc:  # unexpected — report, do not leak a traceback
        logger.warning("ensure_indexed failed: %s", type(exc).__name__, exc_info=True)
        return error("index_failed", f"建立索引失败: {type(exc).__name__}: {exc}")


def _index_document(conn: sqlite3.Connection, doc, pdf_path: Path,
                    size: int, mtime_ns: int, total_pages: int,
                    progress_callback=None) -> dict:
    indexed_at = _now_iso()
    title: Optional[str] = None
    try:
        title = (doc.metadata or {}).get("title") or None
    except Exception:
        title = None

    texts: List[str] = []
    for page_no in range(total_pages):
        text = ""
        try:
            text = doc[page_no].get_text("text", sort=True).strip()
        except Exception:
            text = ""
        texts.append(text)
        if progress_callback:
            try:
                progress_callback(
                    f"索引中 ({page_no + 1}/{total_pages})",
                    int((page_no + 1) / max(1, total_pages) * 100),
                )
            except Exception:
                pass

    no_text_layer = not any(texts)
    byte_estimate = sum(len(text.encode("utf-8")) for text in texts)

    # One transaction per document, retried once if another process won the
    # INSERT race for the same path.
    doc_id: Optional[int] = None
    last_error: Optional[Exception] = None
    for attempt in range(2):
        try:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT id FROM documents WHERE path = ?", (str(pdf_path),)
            ).fetchone()
            if row is not None:
                doc_id = int(row["id"])
                _delete_doc_rows(conn, doc_id)
                conn.execute(
                    "UPDATE documents SET size=?, mtime_ns=?, pages=?, title=?, "
                    "indexed_at=?, bytes=? WHERE id=?",
                    (size, mtime_ns, total_pages, title, indexed_at,
                     byte_estimate, doc_id),
                )
            else:
                cursor = conn.execute(
                    "INSERT INTO documents(path, size, mtime_ns, pages, title, "
                    "toc_json, indexed_at, hits, bytes) VALUES(?,?,?,?,?,NULL,?,0,?)",
                    (str(pdf_path), size, mtime_ns, total_pages, title,
                     indexed_at, byte_estimate),
                )
                doc_id = int(cursor.lastrowid)
            conn.executemany(
                "INSERT OR REPLACE INTO pages(doc_id, page_no, text, chars, "
                "images_json, tables_json) VALUES(?,?,?,?,NULL,NULL)",
                [(doc_id, i, text, len(text)) for i, text in enumerate(texts)],
            )
            if fts5_available():
                fts_rows = []
                for i, text in enumerate(texts):
                    tokens = tokenize(text)
                    if tokens:
                        fts_rows.append((doc_id, i, " ".join(tokens)))
                if fts_rows:
                    conn.executemany(
                        "INSERT INTO pages_fts(doc_id, page_no, tokens) VALUES(?,?,?)",
                        fts_rows,
                    )
            conn.execute("COMMIT")
            last_error = None
            break
        except sqlite3.IntegrityError as exc:  # another process indexed it first
            last_error = exc
            try:
                conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            if attempt == 1:
                raise
        except sqlite3.Error:
            try:
                conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            raise

    if doc_id is None:
        raise PdfeError("index_failed", f"无法写入索引: {last_error}")

    # The document changed on disk: previously extracted images are stale.
    _clear_images(doc_id)
    try:
        evict_if_needed()
    except Exception:  # pragma: no cover - eviction is best-effort
        logger.debug("eviction after indexing failed", exc_info=True)
    return ok(doc_id=doc_id, hit=False, pages=total_pages,
              indexed_at=indexed_at, no_text_layer=no_text_layer)


# ════════════════════════════════════════════════════════════════
# Keyword search
# ════════════════════════════════════════════════════════════════

def _normalize_pages(pages, total: int) -> Optional[List[int]]:
    """Normalize a page filter to 0-based page numbers (``None`` = all)."""
    if pages is None:
        return None
    if isinstance(pages, str):
        from .utils import parse_page_ranges

        try:
            return parse_page_ranges(pages, total=total, one_based=True)
        except ValueError as exc:
            raise PdfeError("invalid_pages", str(exc),
                            "页码范围示例: all / 3 / 1-5 / 1-3,7") from exc
    if isinstance(pages, (list, tuple, set)):
        try:
            numbers = [int(value) for value in pages]
        except (TypeError, ValueError) as exc:
            raise PdfeError("invalid_pages", f"页码必须是整数: {exc}") from exc
        return [p for p in sorted(set(numbers)) if 0 <= p < total]
    raise PdfeError("invalid_pages", f"不支持的页码参数: {type(pages).__name__}")


def _snippet(text: str, query: str, tokens: Sequence[str], context_chars: int) -> str:
    """Build a ±context_chars excerpt around the first match (or page head)."""
    if not text:
        return ""
    folded = text.casefold()
    idx = folded.find(query.casefold())
    needle_len = len(query)
    if idx < 0:
        for token in sorted(tokens, key=len, reverse=True):
            idx = folded.find(token)
            if idx >= 0:
                needle_len = len(token)
                break
    if idx < 0:
        idx, needle_len = 0, 0
    half = max(0, int(context_chars))
    start = max(0, idx - half)
    end = min(len(text), idx + max(needle_len, 1) + half)
    snippet = " ".join(text[start:end].split())
    if start > 0:
        snippet = "…" + snippet
    if end < len(text):
        snippet = snippet + "…"
    return snippet


def _locate_rects(page, query: str) -> List[List[float]]:
    """Find unrotated PDF-point rects for the query on one page.

    ``page.search_for`` is literal; when the query spans a line break we fall
    back to searching each token so ``rects`` is still useful for highlighting.
    """
    import fitz  # local import keeps module import light

    try:
        found = list(page.search_for(query, quads=False))
    except Exception:
        found = []
    if not found:
        for part in dict.fromkeys(t for t in tokenize(query) if t):
            try:
                hits = page.search_for(part, quads=False)
            except Exception:
                hits = []
            found.extend(hits)
            if len(found) >= 64:
                break
    out: List[List[float]] = []
    seen = set()
    for rect in found:
        try:
            key = (round(rect.x0, 1), round(rect.y0, 1),
                   round(rect.x1, 1), round(rect.y1, 1))
        except Exception:
            continue
        if key in seen:
            continue
        seen.add(key)
        out.append([round(float(rect.x0), 2), round(float(rect.y0), 2),
                    round(float(rect.x1), 2), round(float(rect.y1), 2)])
        if len(out) >= 50:
            break
    return out


def _hidden_text(page, rects: Sequence[Sequence[float]]) -> bool:
    """Heuristic: is the matched text invisible (render mode 3 / white / alpha 0)?

    Uses ``page.get_texttrace()`` which exposes the render mode (``type``) and
    opacity per span.  Any failure returns False — a heuristic must never break
    search.
    """
    if not rects:
        return False
    try:
        import fitz

        hit_rects = [fitz.Rect(r) for r in rects]
        for span in page.get_texttrace():
            bbox = span.get("bbox") if hasattr(span, "get") else None
            if not bbox or len(bbox) != 4:
                continue
            span_rect = fitz.Rect(bbox)
            overlaps = False
            for hit in hit_rects:
                try:
                    if span_rect.intersects(hit) or span_rect.contains(hit) or hit.contains(span_rect):
                        overlaps = True
                        break
                except Exception:
                    continue
            if not overlaps:
                continue
            try:
                if int(span.get("type", 0) or 0) == 3:
                    return True
            except (TypeError, ValueError):
                pass
            opacity = span.get("opacity")
            try:
                if opacity is not None and float(opacity) <= 0.01:
                    return True
            except (TypeError, ValueError):
                pass
            color = span.get("color")
            try:
                if isinstance(color, (tuple, list)) and len(color) >= 3:
                    if all(float(c) >= 0.99 for c in color[:3]):
                        return True
                elif isinstance(color, int) and color == 0xFFFFFF:
                    return True
            except (TypeError, ValueError):
                pass
    except Exception:
        return False
    return False


def search_keyword(doc, path, query, pages=None, max_results=10,
                   context_chars=200, progress_callback=None) -> dict:
    """FTS5/BM25 keyword search over the indexed text of one PDF.

    ``pages`` may be ``None`` (all), a page-range string (``"1-5,8"``, public
    1-based syntax) or an iterable of **0-based** page numbers (the internal
    convention).  Results are ordered by BM25 relevance; ``score`` is
    ``-bm25`` (higher = more relevant).  Snippets come from the indexed page
    text, ``rects`` are unrotated PDF points.
    """
    try:
        q = (query or "").strip() if isinstance(query, str) else str(query or "").strip()
        if not q:
            return error("empty_query", "查询词为空", "传入至少一个字符")
        tokens = tokenize(q)
        if not tokens:
            return error("empty_query", "查询词没有可检索的字符",
                         "使用文字、数字或中文查询")

        index = ensure_indexed(doc, path, progress_callback)
        if not index.get("success"):
            return index
        doc_id = int(index["doc_id"])
        total_pages = int(index["pages"])
        page_filter = _normalize_pages(pages, total_pages)
        max_results = _clamp_int(max_results, 1, MAX_RESULTS_LIMIT,
                                 DEFAULT_MAX_RESULTS)
        context_chars = _clamp_int(context_chars, 0, MAX_CONTEXT_CHARS,
                                   DEFAULT_CONTEXT_CHARS)

        cache_info = {
            "hit": bool(index["hit"]),
            "pages": total_pages,
            "indexed_at": index["indexed_at"],
        }
        if not fts5_available():
            return error("index_failed", "当前 SQLite 不支持 FTS5，无法搜索",
                         "使用 python.org 官方 Python")

        expression = " AND ".join(f'"{token}"' for token in tokens)
        sql = ("SELECT page_no, -bm25(pages_fts) AS score FROM pages_fts "
               "WHERE pages_fts MATCH ? AND doc_id = ?")
        params: List[Any] = [expression, doc_id]
        if page_filter is not None:
            if not page_filter:
                return ok(results=[], cache=cache_info,
                          no_text_layer=bool(index["no_text_layer"]),
                          truncated=False, content_warning=CONTENT_WARNING)
            placeholders = ",".join("?" for _ in page_filter)
            sql += f" AND page_no IN ({placeholders})"
            params.extend(page_filter)
        sql += " ORDER BY bm25(pages_fts) LIMIT ?"
        params.append(max_results + 1)

        conn: Optional[sqlite3.Connection] = None
        try:
            conn = _connect()
            rows = conn.execute(sql, params).fetchall()
            truncated = len(rows) > max_results
            rows = rows[:max_results]
            texts: Dict[int, str] = {}
            if rows:
                page_numbers = [int(row["page_no"]) for row in rows]
                placeholders = ",".join("?" for _ in page_numbers)
                text_rows = conn.execute(
                    f"SELECT page_no, text FROM pages WHERE doc_id = ? "
                    f"AND page_no IN ({placeholders})",
                    [doc_id, *page_numbers],
                ).fetchall()
                texts = {int(r["page_no"]): r["text"] for r in text_rows}
        finally:
            if conn is not None:
                conn.close()

        results: List[dict] = []
        if rows:
            results = _build_keyword_results(
                doc, path, rows, texts, q, tokens, context_chars,
            )
        return ok(results=results, cache=cache_info,
                  no_text_layer=bool(index["no_text_layer"]),
                  truncated=truncated, content_warning=CONTENT_WARNING)
    except PdfeError as exc:
        return exc.to_dict()
    except Exception as exc:
        logger.warning("search_keyword failed: %s", type(exc).__name__, exc_info=True)
        return error("index_failed", f"检索失败: {type(exc).__name__}: {exc}")


def _build_keyword_results(doc, path, rows, texts, query, tokens,
                           context_chars) -> List[dict]:
    import fitz

    opened = None
    work_doc = doc
    if work_doc is None:
        try:
            opened = fitz.open(str(_resolve_path(path)))
            work_doc = opened
        except Exception:
            work_doc = None
    results: List[dict] = []
    try:
        for row in rows:
            page_no = int(row["page_no"])
            text = texts.get(page_no, "")
            rects: List[List[float]] = []
            hidden = False
            page = None
            if work_doc is not None:
                try:
                    page = work_doc[page_no]
                except Exception:
                    page = None
            if page is not None:
                try:
                    rects = _locate_rects(page, query)
                    hidden = _hidden_text(page, rects)
                except Exception:
                    rects, hidden = [], False
            results.append({
                "page": page_no + 1,
                "score": round(float(row["score"]), 6),
                "match_type": "keyword",
                "snippet": _snippet(text, query, tokens, context_chars),
                "rects": rects,
                "hidden_text": bool(hidden),
            })
    finally:
        if opened is not None:
            try:
                opened.close()
            except Exception:
                pass
    return results


# ════════════════════════════════════════════════════════════════
# Indexed page text / vectors
# ════════════════════════════════════════════════════════════════

def get_page_texts(doc, path) -> Optional[list[str]]:
    """Return the indexed 0-based page texts, or ``None`` when unindexed."""
    try:
        index = ensure_indexed(doc, path)
        if not index.get("success"):
            return None
        doc_id = int(index["doc_id"])
        total = int(index["pages"])
        conn: Optional[sqlite3.Connection] = None
        try:
            conn = _connect()
            rows = conn.execute(
                "SELECT page_no, text FROM pages WHERE doc_id = ? ORDER BY page_no",
                (doc_id,),
            ).fetchall()
        finally:
            if conn is not None:
                conn.close()
        if not rows:
            return None
        texts = [""] * total
        for row in rows:
            page_no = int(row["page_no"])
            if 0 <= page_no < total:
                texts[page_no] = row["text"]
        return texts
    except Exception:
        logger.debug("get_page_texts failed", exc_info=True)
        return None


def _floats_to_blob(vector: Sequence[float]) -> bytes:
    values = [float(v) for v in vector]
    return struct.pack(f"<{len(values)}f", *values)


def _blob_to_floats(blob: bytes) -> List[float]:
    if not blob or len(blob) % 4:
        return []
    return list(struct.unpack(f"<{len(blob) // 4}f", blob))


def get_vectors(path) -> Optional[dict]:
    """Return cached page embeddings for ``path``.

    ``{"model": str, "vectors": {0-based page: [float, ...]}}`` or ``None``.
    When several models are cached, the currently configured semantic model is
    preferred (changing the model therefore invalidates the old vectors).
    """
    try:
        pdf_path = _resolve_path(path)
        conn: Optional[sqlite3.Connection] = None
        try:
            conn = _connect()
            doc_row = conn.execute(
                "SELECT id FROM documents WHERE path = ?", (str(pdf_path),)
            ).fetchone()
            if doc_row is None:
                return None
            doc_id = int(doc_row["id"])
            rows = conn.execute(
                "SELECT model, page_no, vec FROM page_vectors WHERE doc_id = ?",
                (doc_id,),
            ).fetchall()
        finally:
            if conn is not None:
                conn.close()
        if not rows:
            return None
        configured = semantic_config()
        models = [str(row["model"]) for row in rows]
        preferred = configured["model"] if configured else None
        model = preferred if preferred in models else models[0]
        vectors: Dict[int, List[float]] = {}
        for row in rows:
            if str(row["model"]) != model:
                continue
            vector = _blob_to_floats(row["vec"])
            if vector:
                vectors[int(row["page_no"])] = vector
        if not vectors:
            return None
        return {"model": model, "vectors": vectors}
    except Exception:
        logger.debug("get_vectors failed", exc_info=True)
        return None


def put_vectors(path, model, vectors: dict) -> None:
    """Store page embeddings (``{0-based page: [float, ...]}``) for ``path``.

    Rows from other models are dropped so switching model invalidates the old
    cache, matching the ``model`` part of the cache key.  A document that is not
    indexed is a silent no-op.
    """
    try:
        pdf_path = _resolve_path(path)
        rows: List[tuple] = []
        for page_no, vector in (vectors or {}).items():
            try:
                values = [float(v) for v in vector]
            except (TypeError, ValueError):
                continue
            if not values:
                continue
            rows.append((int(page_no), str(model), len(values),
                         _floats_to_blob(values)))
        conn: Optional[sqlite3.Connection] = None
        try:
            conn = _connect()
            doc_row = conn.execute(
                "SELECT id FROM documents WHERE path = ?", (str(pdf_path),)
            ).fetchone()
            if doc_row is None:
                return None
            doc_id = int(doc_row["id"])
            conn.execute(
                "DELETE FROM page_vectors WHERE doc_id = ? AND model <> ?",
                (doc_id, str(model)),
            )
            if rows:
                conn.executemany(
                    "INSERT OR REPLACE INTO page_vectors(doc_id, page_no, model, "
                    "dim, vec) VALUES(?,?,?,?,?)",
                    [(doc_id, page_no, name, dim, blob)
                     for page_no, name, dim, blob in rows],
                )
        finally:
            if conn is not None:
                conn.close()
    except Exception:
        logger.debug("put_vectors failed", exc_info=True)
        return None


def record_hit(path_or_doc_id) -> None:
    """Increment the ``hits`` counter for one document (one search call = 1)."""
    try:
        conn: Optional[sqlite3.Connection] = None
        try:
            conn = _connect()
            if isinstance(path_or_doc_id, int) and not isinstance(path_or_doc_id, bool):
                conn.execute(
                    "UPDATE documents SET hits = hits + 1 WHERE id = ?",
                    (int(path_or_doc_id),),
                )
            else:
                conn.execute(
                    "UPDATE documents SET hits = hits + 1 WHERE path = ?",
                    (str(_resolve_path(path_or_doc_id)),),
                )
        finally:
            if conn is not None:
                conn.close()
    except Exception:
        logger.debug("record_hit failed", exc_info=True)


# ════════════════════════════════════════════════════════════════
# Cache management
# ════════════════════════════════════════════════════════════════

def cache_status(limit=100, include_documents=True) -> dict:
    """Report index size, document count, hit counters and semantic config.

    Privacy: ``cache_dir`` / ``documents[].path`` are local filesystem paths;
    do not forward them to a remote agent.
    """
    try:
        from . import paths

        limit = _clamp_int(limit, 1, 1000, 100)
        conn: Optional[sqlite3.Connection] = None
        documents: List[dict] = []
        try:
            conn = _connect()
            totals = conn.execute(
                "SELECT COUNT(*) AS docs, COALESCE(SUM(pages), 0) AS pages, "
                "COALESCE(SUM(bytes), 0) AS bytes, COALESCE(SUM(hits), 0) AS hits "
                "FROM documents"
            ).fetchone()
            total_chars_row = conn.execute(
                "SELECT COALESCE(SUM(chars), 0) AS chars FROM pages"
            ).fetchone()
            if include_documents:
                rows = conn.execute(
                    "SELECT d.path, d.pages, d.indexed_at, d.hits, d.bytes, "
                    "  (SELECT COUNT(*) FROM page_vectors v WHERE v.doc_id = d.id) "
                    "  AS vector_rows "
                    "FROM documents d ORDER BY d.indexed_at DESC LIMIT ?",
                    (limit,),
                ).fetchall()
                documents = [
                    {
                        "path": row["path"],
                        "pages": int(row["pages"]),
                        "indexed_at": row["indexed_at"],
                        "hits": int(row["hits"]),
                        "bytes": int(row["bytes"]),
                        "has_vectors": int(row["vector_rows"] or 0) > 0,
                    }
                    for row in rows
                ]
        finally:
            if conn is not None:
                conn.close()
        payload = ok(
            cache_dir=str(paths.cache_dir()),
            images_dir=str(paths.cache_dir() / "images"),
            db_bytes=_db_bytes(),
            total_docs=int(totals["docs"]),
            total_pages=int(totals["pages"]),
            total_chars=int(total_chars_row["chars"]),
            hits=int(totals["hits"]),
            fts5=fts5_available(),
            semantic=semantic_status(),
            max_bytes=paths.cache_max_bytes(),
        )
        if include_documents:
            payload["documents"] = documents
        return payload
    except PdfeError as exc:
        return exc.to_dict()
    except Exception as exc:
        logger.warning("cache_status failed: %s", type(exc).__name__, exc_info=True)
        return error("cache_unavailable", f"无法读取检索缓存: {exc}")


def cache_clear(expired_only=False) -> dict:
    """Delete cached search data.

    ``expired_only=True`` removes only documents whose file disappeared or whose
    ``size/mtime`` no longer matches (the same invalidation key the index uses);
    ``False`` wipes the whole index, extracted images and rendered pages.
    """
    try:
        from . import paths

        removed = 0
        conn: Optional[sqlite3.Connection] = None
        try:
            conn = _connect()
            if expired_only:
                rows = conn.execute(
                    "SELECT id, path, size, mtime_ns FROM documents"
                ).fetchall()
                for row in rows:
                    if _document_expired(row):
                        _delete_document(conn, int(row["id"]))
                        removed += 1
            else:
                removed = int(conn.execute(
                    "SELECT COUNT(*) AS n FROM documents"
                ).fetchone()["n"])
                conn.execute("DELETE FROM pages_fts")
                conn.execute("DELETE FROM pages")
                conn.execute("DELETE FROM page_vectors")
                conn.execute("DELETE FROM documents")
                _clear_images_all()
                _clear_renders()
            if removed:
                try:
                    conn.execute("VACUUM")
                except sqlite3.Error:  # VACUUM is optional housekeeping
                    logger.debug("VACUUM failed", exc_info=True)
        finally:
            if conn is not None:
                conn.close()
        return ok(removed_docs=removed, expired_only=bool(expired_only),
                  cache_dir=str(paths.cache_dir()))
    except PdfeError as exc:
        return exc.to_dict()
    except Exception as exc:
        logger.warning("cache_clear failed: %s", type(exc).__name__, exc_info=True)
        return error("cache_unavailable", f"无法清理检索缓存: {exc}")


def _document_expired(row) -> bool:
    path = Path(str(row["path"]))
    try:
        stat = path.stat()
    except OSError:
        return True
    if not path.is_file():
        return True
    return (stat.st_size != int(row["size"])
            or stat.st_mtime_ns != int(row["mtime_ns"]))


def evict_if_needed() -> dict:
    """Enforce the ``PDFE_CACHE_MAX_MB`` budget (default 512 MB).

    Deletes whole documents (oldest ``indexed_at`` first) together with their
    pages, FTS rows, vectors and extracted images until the cache is below 90%
    of the budget.  Rendered pages count towards the total but are not removed
    here — they are not owned by a single document.
    """
    try:
        from . import paths

        budget = paths.cache_max_bytes()
        target = int(budget * 0.9)
        conn: Optional[sqlite3.Connection] = None
        try:
            conn = _connect()
            total = _cache_usage()
            if total <= budget:
                return ok(removed_docs=0, removed_bytes=0, cache_bytes=total,
                          max_bytes=budget, target_bytes=target)
            rows = conn.execute(
                "SELECT id, bytes FROM documents ORDER BY indexed_at ASC, id ASC"
            ).fetchall()
            removed = 0
            removed_bytes = 0
            for row in rows:
                if total - removed_bytes <= target:
                    break
                doc_id = int(row["id"])
                _delete_document(conn, doc_id)
                removed += 1
                removed_bytes += max(0, int(row["bytes"] or 0))
            if removed:
                try:
                    conn.execute("VACUUM")
                except sqlite3.Error:
                    logger.debug("VACUUM after eviction failed", exc_info=True)
            after = _cache_usage()
        finally:
            if conn is not None:
                conn.close()
        return ok(removed_docs=removed, removed_bytes=removed_bytes,
                  cache_bytes=after, max_bytes=budget, target_bytes=target)
    except PdfeError as exc:
        return exc.to_dict()
    except Exception as exc:
        logger.warning("evict_if_needed failed: %s", type(exc).__name__,
                       exc_info=True)
        return error("cache_unavailable", f"清理缓存失败: {exc}")


# ════════════════════════════════════════════════════════════════
# Optional semantic embeddings (§7.5)
# ════════════════════════════════════════════════════════════════

def _url_allowed(url: str) -> bool:
    """HTTPS anywhere, or plain HTTP only for the loopback embedding server."""
    from urllib.parse import urlsplit

    try:
        parts = urlsplit(url)
    except ValueError:
        return False
    host = (parts.hostname or "").lower()
    if parts.scheme == "https":
        return bool(host)
    if parts.scheme == "http":
        return host in ("127.0.0.1", "localhost")
    return False


def semantic_config() -> Optional[dict]:
    """Read the optional embedding endpoint configuration.

    Sources, highest priority first: ``PDFE_SEMANTIC_URL`` /
    ``PDFE_SEMANTIC_MODEL`` / ``PDFE_SEMANTIC_KEY`` environment variables, then
    ``cache/semantic.json`` with the same keys.  A URL is only accepted when it
    is HTTPS or loopback HTTP; anything else is ignored (document text must not
    be sent to a plaintext remote host).  Returns ``None`` when unconfigured.
    """
    raw = {
        "url": os.environ.get("PDFE_SEMANTIC_URL"),
        "model": os.environ.get("PDFE_SEMANTIC_MODEL"),
        "key": os.environ.get("PDFE_SEMANTIC_KEY"),
    }
    if not any(raw.values()):
        try:
            from . import paths

            config_path = paths.cache_dir() / "semantic.json"
            if config_path.is_file():
                data = json.loads(config_path.read_text(encoding="utf-8"))
                if isinstance(data, dict):
                    for key in ("url", "model", "key"):
                        value = data.get(key)
                        if not raw[key] and isinstance(value, str):
                            raw[key] = value
        except Exception:
            logger.debug("failed to read semantic.json", exc_info=True)

    url = (raw["url"] or "").strip().rstrip("/")
    model = (raw["model"] or "").strip()
    if not url or not model or not _url_allowed(url):
        return None
    key = (raw["key"] or "").strip() or None
    from urllib.parse import urlsplit

    return {
        "url": url,
        "model": model,
        "key": key,
        "host": urlsplit(url).netloc,
    }


def semantic_available() -> bool:
    """True when a usable embedding endpoint is configured."""
    return semantic_config() is not None


def semantic_status() -> dict:
    """Non-secret semantic configuration summary for ``cache_status``."""
    config = semantic_config()
    return {
        "configured": config is not None,
        "available": config is not None,
        "model": config["model"] if config else None,
    }


def embed_texts(texts: Sequence[str]) -> Optional[List[List[float]]]:
    """Embed texts through the configured endpoint, batching 32 at a time.

    Returns ``None`` (never raises) when the endpoint is unconfigured, returns
    malformed data or is unreachable — callers then fall back to keyword search
    and report ``semantic_unavailable``.  Document text is never logged.
    """
    config = semantic_config()
    if config is None:
        return None
    inputs = [str(text) for text in texts]
    if not inputs:
        return []
    endpoint = config["url"] + "/embeddings"
    headers = {"Content-Type": "application/json", "Accept": "application/json"}
    if config.get("key"):
        headers["Authorization"] = "Bearer " + config["key"]
    vectors: List[List[float]] = []
    try:
        for start in range(0, len(inputs), SEMANTIC_BATCH):
            batch = inputs[start:start + SEMANTIC_BATCH]
            body = json.dumps({"model": config["model"], "input": batch}).encode("utf-8")
            request = urllib.request.Request(
                endpoint, data=body, headers=headers, method="POST",
            )
            # A loopback endpoint must never be routed through an environment
            # proxy (otherwise localhost embeddings fail behind a corporate proxy).
            if config["url"].startswith("http://"):
                opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
                response = opener.open(request, timeout=SEMANTIC_TIMEOUT)
            else:
                response = urllib.request.urlopen(request, timeout=SEMANTIC_TIMEOUT)
            try:
                raw = response.read()
            finally:
                try:
                    response.close()
                except Exception:
                    pass
            payload = json.loads(raw.decode("utf-8", errors="replace"))
            data = payload.get("data") if isinstance(payload, dict) else None
            if not isinstance(data, list) or len(data) != len(batch):
                raise ValueError("embedding 响应条数与输入不一致")
            ordered = sorted(
                data, key=lambda item: int(item.get("index", 0))
                if isinstance(item, dict) else 0
            )
            for item in ordered:
                vector = item.get("embedding") if isinstance(item, dict) else None
                if not isinstance(vector, (list, tuple)) or not vector:
                    raise ValueError("embedding 为空")
                vectors.append([float(value) for value in vector])
        return vectors
    except Exception as exc:
        logger.warning("semantic endpoint unavailable (%s)",
                       type(exc).__name__)
        return None
