"""Deep-read regression suite — search index, coords, structured reads, render.

Run:  .venv/bin/python tests/test_deep_read.py
Exit code 0 = all green.  No Qt, no display, no network (the semantic endpoint
is a local stub server on 127.0.0.1).

The suite owns a temporary ``PDFE_DATA_DIR`` so it never touches the developer's
real cache, and it restores the environment on exit.
"""

import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).parent.parent
sys.path.insert(0, str(ROOT))

# ── isolate the cache before importing anything that reads PDFE_DATA_DIR ──
_DATA_DIR = tempfile.mkdtemp(prefix="pdfe_deep_read_")
_OLD_DATA_DIR = os.environ.get("PDFE_DATA_DIR")
_OLD_SEMANTIC = {
    key: os.environ.get(key)
    for key in ("PDFE_SEMANTIC_URL", "PDFE_SEMANTIC_MODEL", "PDFE_SEMANTIC_KEY")
}
_OLD_CACHE_MAX = os.environ.get("PDFE_CACHE_MAX_MB")
os.environ["PDFE_DATA_DIR"] = _DATA_DIR
for _key in _OLD_SEMANTIC:
    os.environ.pop(_key, None)
os.environ.pop("PDFE_CACHE_MAX_MB", None)

import fitz  # noqa: E402

from core import coords, deep_read, search_cache, tables  # noqa: E402
from core.errors import CONTENT_WARNING  # noqa: E402
from core.paths import cache_db_path, cache_dir  # noqa: E402

DATA = Path(_DATA_DIR)
DOCS = DATA / "docs"
DOCS.mkdir(parents=True, exist_ok=True)

RESULTS = []


def check(name, condition, detail=""):
    RESULTS.append((name, bool(condition), detail))
    mark = "✅" if condition else "❌"
    print(f"  {mark} {name}" + (f"  — {detail}" if detail and not condition else ""))


# ═══════════════════════════════════════════════════════════
# Fixtures
# ═══════════════════════════════════════════════════════════

def _cjk(page, x, y, text, size=12):
    page.insert_text((x, y), text, fontsize=size, fontname="china-s")


def make_keyword_pdf(path: Path) -> Path:
    """5 pages: Chinese keyword search + a TOC (1-based targets)."""
    doc = fitz.open()
    p1 = doc.new_page(width=400, height=600)
    _cjk(p1, 72, 72, "增值税专用发票 金额 100")
    p2 = doc.new_page(width=400, height=600)
    _cjk(p2, 72, 72, "发票 发票 发票 发票 重复关键词")
    p3 = doc.new_page(width=400, height=600)
    _cjk(p3, 72, 72, "第三章 收入 revenue growth")
    p4 = doc.new_page(width=400, height=600)
    _cjk(p4, 72, 72, "第四章 普通文本")
    p5 = doc.new_page(width=400, height=600)
    _cjk(p5, 72, 72, "第五章 发票")
    doc.set_toc([[1, "第 1 章", 1], [1, "第 2 章", 2], [1, "第 3 章", 3],
                 [1, "第 4 章", 4], [1, "第 5 章", 5]])
    doc.save(path)
    doc.close()
    return path


def make_plain_pdf(path: Path) -> Path:
    doc = fitz.open()
    page = doc.new_page()
    page.insert_text((72, 72), "plain text without any outline entry", fontsize=12)
    doc.save(path)
    doc.close()
    return path


def make_hidden_pdf(path: Path) -> Path:
    doc = fitz.open()
    page = doc.new_page()
    page.insert_text((72, 72), "VISIBLE NEEDLE", fontsize=12)
    page.insert_text((72, 100), "WHITEHIDDEN", fontsize=12, color=(1, 1, 1))
    page.insert_text((72, 128), "INVISIBLEMODE", fontsize=12, render_mode=3)
    doc.save(path)
    doc.close()
    return path


def make_rich_pdf(path: Path) -> Path:
    """2 pages: table grid + embedded image + nested TOC + rotated page 2."""
    from PIL import Image

    image_path = DOCS / "dot.png"
    Image.new("RGB", (64, 32), (255, 0, 0)).save(image_path)
    doc = fitz.open()
    page = doc.new_page(width=400, height=600)
    page.insert_text((72, 72), "structured marker text", fontsize=12)
    page.insert_image(fitz.Rect(72, 100, 272, 200), filename=str(image_path))
    for x in (50, 150, 250):
        page.draw_line((x, 400), (x, 480))
    for y in (400, 430, 460, 480):
        page.draw_line((50, y), (250, y))
    for (x, y), text in {(60, 420): "item", (160, 420): "amount",
                         (60, 450): "revenue", (160, 450): "100"}.items():
        page.insert_text((x, y), text, fontsize=10)
    rotated = doc.new_page(width=400, height=600)
    rotated.set_rotation(90)
    rotated.insert_text((72, 72), "rotated page content", fontsize=12)
    doc.set_toc([[1, "第 1 章", 1], [2, "1.1 小节", 1]])
    doc.save(path)
    doc.close()
    return path


def make_blank_pdf(path: Path, pages: int = 2) -> Path:
    doc = fitz.open()
    for _ in range(pages):
        doc.new_page()
    doc.save(path)
    doc.close()
    return path


def make_many_pdf(path: Path, pages: int = 25) -> Path:
    doc = fitz.open()
    for index in range(pages):
        doc.new_page().insert_text((72, 72), f"page {index + 1} marker", fontsize=12)
    doc.save(path)
    doc.close()
    return path


def make_heavy_pdf(path: Path) -> Path:
    """One page with > 200 vector drawings (above the table-detection budget)."""
    doc = fitz.open()
    page = doc.new_page()
    for index in range(250):
        page.draw_line((10, 10 + index * 2), (300, 10 + index * 2))
    page.insert_text((72, 560), "heavy page text", fontsize=10)
    doc.save(path)
    doc.close()
    return path


def make_encrypted_pdf(path: Path) -> Path:
    doc = fitz.open()
    doc.new_page().insert_text((72, 72), "secret content", fontsize=12)
    doc.save(path, encryption=fitz.PDF_ENCRYPT_AES_256,
             owner_pw="owner-pw", user_pw="user-pw")
    doc.close()
    return path


def make_invalidation_pdf(path: Path) -> Path:
    doc = fitz.open()
    doc.new_page().insert_text((72, 72), "alpha version one", fontsize=12)
    doc.save(path)
    doc.close()
    return path


KEYWORD_PDF = make_keyword_pdf(DOCS / "keyword.pdf")
PLAIN_PDF = make_plain_pdf(DOCS / "plain.pdf")
HIDDEN_PDF = make_hidden_pdf(DOCS / "hidden.pdf")
RICH_PDF = make_rich_pdf(DOCS / "rich.pdf")
BLANK_PDF = make_blank_pdf(DOCS / "blank.pdf")
MANY_PDF = make_many_pdf(DOCS / "many.pdf")
HEAVY_PDF = make_heavy_pdf(DOCS / "heavy.pdf")
ENCRYPTED_PDF = make_encrypted_pdf(DOCS / "encrypted.pdf")
INVALIDATION_PDF = make_invalidation_pdf(DOCS / "invalidation.pdf")
SEM_PDF = make_keyword_pdf(DOCS / "semantic.pdf")  # rewritten below with English text
# semantic fixture: concept page has "revenue", no Chinese 收入 anywhere
_doc = fitz.open()
_p1 = _doc.new_page()
_p1.insert_text((72, 72), "quarterly revenue report growth", fontsize=12)
_p2 = _doc.new_page()
_cjk(_p2, 72, 72, "增值税专用发票 invoice text")
_p3 = _doc.new_page()
_p3.insert_text((72, 72), "ordinary content only", fontsize=12)
_doc.save(str(SEM_PDF))
_doc.close()

# ═══════════════════════════════════════════════════════════
print("\n═══ 1. tokenizer (CJK unigram + bigram) ═══")
check("CJK run -> unigrams + bigrams",
      search_cache.tokenize("增值税") == ["增", "值", "税", "增值", "值税"],
      str(search_cache.tokenize("增值税")))
check("2-character CJK query tokens",
      search_cache.tokenize("发票") == ["发", "票", "发票"])
check("latin casefold + digits + underscore",
      search_cache.tokenize("Hello, World_42") == ["hello", "world_42"],
      str(search_cache.tokenize("Hello, World_42")))
check("NFKC + mixed string tokenization",
      search_cache.tokenize("ＡＢＣ１２３") == ["abc123"]
      and search_cache.tokenize("增值税 invoice") ==
      ["增", "值", "税", "增值", "值税", "invoice"]
      and search_cache.tokenize("") == [] and search_cache.tokenize(None) == [])

# ═══════════════════════════════════════════════════════════
print("\n═══ 2. normalized coordinates (0/90/180/270) ═══")
coord_doc = fitz.open()
for rotation in (0, 90, 180, 270):
    coord_page = coord_doc.new_page(width=400, height=600)
    coord_page.set_rotation(rotation)
    rect = coords.normalized_rect(coord_page, 0.1, 0.2, 0.3, 0.4)
    back = coords.rect_to_normalized(coord_page, rect)
    expected = [0.1, 0.2, 0.4, 0.6]
    error = max(abs(a - b) for a, b in zip(back, expected))
    check(f"rect round-trip /Rotate {rotation}", isinstance(rect, fitz.Rect) and error < 0.01,
          f"back={back} err={error}")
coord_page_90 = coord_doc[1]
bbox_rect = coords.normalized_bbox(coord_page_90, [0.2, 0.1, 0.6, 0.5])
bbox_back = coords.rect_to_normalized(coord_page_90, bbox_rect)
check("normalized_bbox round-trip /Rotate 90",
      max(abs(a - b) for a, b in zip(bbox_back, [0.2, 0.1, 0.6, 0.5])) < 0.01,
      str(bbox_back))


def _raises_value_error(fn):
    try:
        fn()
    except ValueError:
        return True
    except Exception:
        return False
    return False


check("invalid normalized rect raises ValueError",
      _raises_value_error(lambda: coords.normalized_rect(coord_page_90, -0.1, 0.1, 0.2, 0.2))
      and _raises_value_error(lambda: coords.normalized_rect(coord_page_90, 0.1, 0.1, 0.0, 0.2))
      and _raises_value_error(lambda: coords.normalized_rect(coord_page_90, 0.9, 0.9, 0.2, 0.2))
      and _raises_value_error(lambda: coords.normalized_bbox(coord_page_90, [0.1, 0.1, 0.1])))
coord_doc.close()

# ═══════════════════════════════════════════════════════════
print("\n═══ 3. FTS5 index lifecycle ═══")
first = search_cache.ensure_indexed(None, KEYWORD_PDF)
check("first ensure_indexed builds the index",
      first.get("success") and first.get("hit") is False
      and first.get("pages") == 5 and isinstance(first.get("indexed_at"), str)
      and isinstance(first.get("doc_id"), int) and first.get("no_text_layer") is False,
      str(first))
second = search_cache.ensure_indexed(None, KEYWORD_PDF)
check("second ensure_indexed reports a cache hit",
      second.get("success") and second.get("hit") is True
      and second.get("pages") == 5, str(second))
# Permission bits are POSIX-only: on Windows os.chmod can only toggle the
# read-only flag, so the 0600/0700 guarantee is asserted on POSIX only.
_private_ok = cache_db_path().is_file() and cache_db_path().parent == DATA / "cache"
if os.name != "nt":
    _private_ok = (_private_ok
                   and stat.S_IMODE(os.stat(cache_db_path()).st_mode) == 0o600
                   and stat.S_IMODE(os.stat(cache_dir()).st_mode) == 0o700)
check("cache DB lives under PDFE_DATA_DIR/cache and is private (0600, dir 0700)",
      _private_ok,
      f"db={cache_db_path()} mode={oct(stat.S_IMODE(os.stat(cache_db_path()).st_mode))}")
doc = fitz.open()
doc.new_page().insert_text((72, 72), "alpha version one", fontsize=12)
doc.new_page().insert_text((72, 72), "beta version two", fontsize=12)
doc.save(str(INVALIDATION_PDF))
doc.close()
st = INVALIDATION_PDF.stat()
os.utime(INVALIDATION_PDF, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000_000))
rebuilt = search_cache.ensure_indexed(None, INVALIDATION_PDF)
check("changed size/mtime invalidates and rebuilds",
      rebuilt.get("success") and rebuilt.get("hit") is False and rebuilt.get("pages") == 2,
      str(rebuilt))
encrypted = deep_read.search_hybrid(ENCRYPTED_PDF, "secret")
encrypted_index = search_cache.ensure_indexed(None, ENCRYPTED_PDF)
check("encrypted PDF rejected (search + index)",
      encrypted.get("code") == "encrypted_pdf"
      and encrypted_index.get("code") == "encrypted_pdf",
      f"{encrypted.get('code')} / {encrypted_index.get('code')}")
missing = deep_read.search_hybrid(DOCS / "does-not-exist.pdf", "x")
missing_toc = deep_read.get_toc(DOCS / "does-not-exist.pdf")
check("missing path -> not_found",
      missing.get("code") == "not_found" and missing_toc.get("code") == "not_found",
      f"{missing.get('code')} / {missing_toc.get('code')}")

# ═══════════════════════════════════════════════════════════
print("\n═══ 4. Chinese keyword search / BM25 / snippets ═══")
hit = deep_read.search_hybrid(KEYWORD_PDF, "增值税", mode="keyword")
check("Chinese keyword '增值税' hits the right page",
      hit.get("success") and hit.get("count") == 1
      and hit["results"][0]["page"] == 1
      and hit["results"][0]["match_type"] == "keyword"
      and hit.get("content_warning") == CONTENT_WARNING,
      str(hit)[:300])
direct = search_cache.search_keyword(None, KEYWORD_PDF, "发票", max_results=5)
check("direct search_keyword returns the dict contract",
      direct.get("success") and len(direct.get("results")) == 3
      and all({"page", "score", "match_type", "snippet", "rects", "hidden_text"}
              <= set(item) for item in direct["results"]),
      str(direct)[:300])
invoice = deep_read.search_hybrid(KEYWORD_PDF, "发票", mode="keyword")
check("2-character Chinese '发票' matches",
      invoice.get("success") and invoice.get("count") == 3,
      f"count={invoice.get('count')}")
check("BM25 ranks the page repeating the term first",
      invoice["results"][0]["page"] == 2
      and invoice["results"][0]["score"] >= invoice["results"][1]["score"],
      str([(r["page"], r["score"]) for r in invoice["results"]]))
limited = deep_read.search_hybrid(KEYWORD_PDF, "发票", max_results=1)
check("max_results truncates and sets truncated",
      len(limited["results"]) == 1 and limited.get("truncated") is True,
      str(limited.get("truncated")))
filtered = deep_read.search_hybrid(KEYWORD_PDF, "发票", pages="5")
check("pages filter keeps only page 5",
      filtered.get("count") == 1 and filtered["results"][0]["page"] == 5,
      str([r["page"] for r in filtered.get("results", [])]))
context = deep_read.search_hybrid(KEYWORD_PDF, "增值税", context_chars=3)
check("context_chars bounds the snippet",
      context["results"] and len(context["results"][0]["snippet"]) <= 20,
      repr(context["results"][0]["snippet"] if context.get("results") else None))
empty = deep_read.search_hybrid(KEYWORD_PDF, "   ")
no_hit = deep_read.search_hybrid(KEYWORD_PDF, "zzzznotfound")
check("empty query -> empty_query; no-hit query -> success with 0 results",
      empty.get("code") == "empty_query" and no_hit.get("success")
      and no_hit.get("count") == 0 and no_hit.get("truncated") is False,
      f"{empty.get('code')} / {no_hit.get('count')}")
white = deep_read.search_hybrid(HIDDEN_PDF, "WHITEHIDDEN", mode="keyword")
visible = deep_read.search_hybrid(HIDDEN_PDF, "NEEDLE", mode="keyword")
invisible = deep_read.search_hybrid(HIDDEN_PDF, "INVISIBLEMODE", mode="keyword")
check("hidden_text heuristic detects white / invisible render mode",
      white["results"] and white["results"][0]["hidden_text"] is True
      and visible["results"] and visible["results"][0]["hidden_text"] is False
      and invisible["results"] and invisible["results"][0]["hidden_text"] is True,
      f"white={white.get('results')} visible={visible.get('results')}")

# ═══════════════════════════════════════════════════════════
print("\n═══ 5. TOC section attribution ═══")
sectioned = deep_read.search_hybrid(KEYWORD_PDF, "收入", mode="keyword")
section = sectioned["results"][0].get("section") if sectioned.get("results") else None
check("section attribution finds '第 3 章' for page 3",
      section == {"title": "第 3 章", "level": 0, "page": 3}, str(section))
plain_hit = deep_read.search_hybrid(PLAIN_PDF, "plain", mode="keyword")
check("page without TOC has section null",
      plain_hit.get("success") and plain_hit["results"][0].get("section") is None,
      str(plain_hit.get("results")))

# ═══════════════════════════════════════════════════════════
print("\n═══ 6. Cross-process cache persistence ═══")
_subprocess_code = (
    "import json, sys\n"
    f"sys.path.insert(0, {str(ROOT)!r})\n"
    "from core import deep_read\n"
    f"result = deep_read.search_hybrid({str(KEYWORD_PDF)!r}, '增值税', mode='keyword')\n"
    "print(json.dumps({'success': result.get('success'),\n"
    "                  'hit': (result.get('cache') or {}).get('hit'),\n"
    "                  'count': result.get('count')}, ensure_ascii=True))\n"
)
_sub_env = dict(os.environ)
_sub_env["PDFE_DATA_DIR"] = _DATA_DIR
_sub_env["PYTHONPATH"] = str(ROOT)
_proc = subprocess.run([sys.executable, "-c", _subprocess_code],
                       capture_output=True, text=True, timeout=180, env=_sub_env)
_lines = [line for line in _proc.stdout.strip().splitlines() if line.strip()]
_sub_payload = json.loads(_lines[-1]) if _lines else {}
check("second process hits the persistent cache",
      _proc.returncode == 0 and _sub_payload.get("success") is True
      and _sub_payload.get("hit") is True and _sub_payload.get("count") == 1
      and cache_db_path().is_file(),
      f"rc={_proc.returncode} out={_proc.stdout[-200:]!r} err={_proc.stderr[-200:]!r}")

# ═══════════════════════════════════════════════════════════
print("\n═══ 7. Extended outline (get_toc) ═══")
toc = deep_read.get_toc(RICH_PDF)
toc_cut = deep_read.get_toc(RICH_PDF, max_entries=1)
check("get_toc nested counts + max_entries truncation",
      toc.get("success") and toc.get("count") == 1 and toc.get("entry_count") == 2
      and toc.get("toc_truncated") is False
      and toc["outline"][0]["title"] == "第 1 章"
      and len(toc["outline"][0]["children"]) == 1
      and [entry["level"] for entry in toc["flat"]] == [0, 1]
      and toc.get("content_warning") == CONTENT_WARNING
      and toc_cut.get("success") and toc_cut.get("entry_count") == 1
      and toc_cut.get("toc_truncated") is True
      and len(toc_cut.get("flat")) == 1,
      str(toc)[:400] + " / " + str(toc_cut)[:200])

# ═══════════════════════════════════════════════════════════
print("\n═══ 8. Structured page reads / images / tables / figures ═══")
structured = deep_read.read_pages_structured(
    RICH_PDF, pages="1-2", include_images=True, include_tables=True)
page1 = structured["pages"][0] if structured.get("success") else {}
check("structured read: text, chars, width/height, rotation, warning",
      structured.get("success") and page1.get("page") == 1
      and "structured marker text" in page1.get("text", "")
      and page1.get("chars") == len(page1.get("text", ""))
      and page1.get("width") == 400.0 and page1.get("height") == 600.0
      and page1.get("rotation") == 0
      and structured.get("content_warning") == CONTENT_WARNING,
      str(structured)[:300])
rotated_page = structured["pages"][1] if structured.get("success") else {}
check("rotated page reports display width/height and rotation",
      rotated_page.get("page") == 2 and rotated_page.get("rotation") == 90
      and rotated_page.get("width") == 600.0 and rotated_page.get("height") == 400.0,
      str(rotated_page))
image_entries = page1.get("images") or []
image_ok = False
if image_entries:
    image = image_entries[0]
    try:
        pixmap = fitz.Pixmap(image["path"])
        image_ok = (Path(image["path"]).is_file() and pixmap.width == 64
                    and pixmap.height == 32)
    except Exception:
        image_ok = False
check("embedded image saved as PNG + absolute path + pixel width",
      image_ok and Path(image_entries[0]["path"]).is_absolute()
      and image_entries[0]["bbox"] == [72.0, 100.0, 272.0, 200.0],
      str(image_entries))
rich_doc = fitz.open(str(RICH_PDF))
try:
    table_result = tables.page_tables(rich_doc[0])
    rich_table = (table_result.get("tables") or [{}])[0]
    structured_table = (page1.get("tables") or [{}])[0]
    table_ok = (table_result.get("success") and table_result.get("skipped_reason") is None
                and rich_table.get("header") == ["item", "amount"]
                and rich_table.get("rows") == [["revenue", "100"]]
                and rich_table.get("row_count") == 1
                and rich_table.get("col_count") == 2
                and structured_table.get("header") == ["item", "amount"])
    check("page_tables detects ruled grid (header + rows)", table_ok, str(table_result))
    figures = tables.page_figures(rich_doc[0])
    figure_types = {figure["type"] for figure in figures}
    check("page_figures lists image and table regions",
          isinstance(figures, list) and figure_types == {"image", "table"}
          and all(len(figure["bbox"]) == 4 for figure in figures),
          str(figures))
finally:
    rich_doc.close()
check("toc_summary mirrors the outline",
      [entry["title"] for entry in structured.get("toc_summary", [])] ==
      ["第 1 章", "1.1 小节"] and
      [entry["page"] for entry in structured.get("toc_summary", [])] == [1, 1],
      str(structured.get("toc_summary")))
many_read = deep_read.read_pages_structured(MANY_PDF, pages="1-25",
                                            include_images=False, include_tables=False)
check("structured read caps at 20 pages and sets truncated",
      many_read.get("success") and len(many_read["pages"]) == 20
      and many_read["pages"][-1]["page"] == 20 and many_read.get("truncated") is True,
      f"pages={len(many_read.get('pages', []))}")
chars_read = deep_read.read_pages_structured(MANY_PDF, pages="1", max_chars=5,
                                             include_images=False, include_tables=False)
check("max_chars truncates page text",
      chars_read.get("success") and chars_read.get("truncated") is True
      and chars_read["pages"][0]["chars"] <= 5,
      str(chars_read.get("pages", [{}])[0].get("chars")))
blank_read = deep_read.read_pages_structured(BLANK_PDF, pages="1-2", include_images=False,
                                             include_tables=False)
blank_search = deep_read.search_hybrid(BLANK_PDF, "anything", mode="keyword")
check("no_text_layer hint for scanned/blank pages",
      blank_read.get("success") and blank_read.get("no_text_layer") is True
      and blank_read.get("total_chars") == 0
      and blank_search.get("success") and blank_search.get("no_text_layer") is True
      and blank_search.get("count") == 0)
heavy_read = deep_read.read_pages_structured(HEAVY_PDF, pages="1", include_images=False,
                                             include_tables=True)
check("table budget skips drawing-heavy page",
      heavy_read.get("success") and heavy_read["pages"][0].get("skipped_reason") == "too_many_drawings"
      and "heavy page text" in heavy_read["pages"][0].get("text", ""),
      str(heavy_read.get("pages", [{}])[0].get("skipped_reason")))
bad_pages = deep_read.read_pages_structured(RICH_PDF, pages="not-a-range")
check("invalid page spec -> invalid_pages",
      bad_pages.get("code") == "invalid_pages", str(bad_pages))

# ═══════════════════════════════════════════════════════════
print("\n═══ 9. render_pages (vision-model PNGs) ═══")
render = deep_read.render_pages(RICH_PDF, pages="1")
render_item = render["images"][0] if render.get("success") and render.get("images") else {}
check("default render: dpi 150, PNG file exists, dpi-sized pixels",
      render.get("success") and render.get("dpi") == 150
      and render.get("format") == "png"
      and render_item.get("page") == 1
      and Path(render_item.get("path", "")).is_file()
      and abs(render_item.get("width", 0) - 400 * 150 / 72) <= 1
      and abs(render_item.get("height", 0) - 600 * 150 / 72) <= 1,
      str(render)[:300])
b64_render = deep_read.render_pages(RICH_PDF, pages="1", as_base64=True)
encoded = b64_render["images"][0].get("base64") if b64_render.get("images") else ""
import base64 as _base64
try:
    raw = _base64.b64decode(encoded)
    png_ok = raw.startswith(b"\x89PNG")
except Exception:
    png_ok = False
check("as_base64 returns decodable PNG payload",
      b64_render.get("success") and png_ok, f"image_count={len(b64_render.get('images', []))}")
budget = deep_read.render_pages(RICH_PDF, pages="1-2", as_base64=True, max_bytes=1000)
check("max_bytes budget moves extra pages into omitted",
      budget.get("success") and len(budget.get("images", [])) == 1
      and budget.get("omitted") == [2],
      str({"images": len(budget.get("images", [])), "omitted": budget.get("omitted")}))
capped = deep_read.render_pages(MANY_PDF, pages="1-25", dpi=72)
check("render caps at 20 pages, rest omitted",
      capped.get("success") and len(capped.get("images", [])) == 20
      and capped.get("omitted") == [21, 22, 23, 24, 25],
      f"images={len(capped.get('images', []))} omitted={capped.get('omitted')}")
clamped_high = deep_read.render_pages(RICH_PDF, pages="1", dpi=999)
clamped_low = deep_read.render_pages(RICH_PDF, pages="1", dpi=1)
check("dpi clamped to 72–400",
      clamped_high.get("dpi") == 400 and clamped_low.get("dpi") == 72
      and abs(clamped_high["images"][0]["width"] - 400 * 400 / 72) <= 2,
      f"{clamped_high.get('dpi')} / {clamped_low.get('dpi')}")

# ═══════════════════════════════════════════════════════════
print("\n═══ 10. Semantic stub endpoint (RRF / degrade) ═══")
_unconfigured_semantic = deep_read.search_hybrid(SEM_PDF, "收入", mode="semantic")
_unconfigured_hybrid = deep_read.search_hybrid(SEM_PDF, "收入")
check("semantic mode without endpoint -> semantic_unavailable",
      _unconfigured_semantic.get("success") is False
      and _unconfigured_semantic.get("code") == "semantic_unavailable",
      str(_unconfigured_semantic))
check("hybrid degrades to keyword and reports it",
      _unconfigured_hybrid.get("success") is True
      and _unconfigured_hybrid.get("semantic_available") is False
      and _unconfigured_hybrid.get("degraded") == ["semantic_unavailable"]
      and _unconfigured_hybrid.get("engine") == "native-fts5"
      and _unconfigured_hybrid.get("count") == 0,
      str({k: _unconfigured_hybrid.get(k)
           for k in ("semantic_available", "degraded", "engine", "count")}))

STUB_REQUESTS = []


class _StubEmbeddingHandler(BaseHTTPRequestHandler):
    """Deterministic OpenAI-compatible /v1/embeddings stub.

    Vector = [revenue/收入 concept, invoice/发票 concept, 1.0].  This lets the
    test prove a *concept* match: query 收入 finds the "revenue" page although
    keyword search finds nothing there.
    """

    def do_POST(self):
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length)
        try:
            payload = json.loads(raw.decode("utf-8", errors="replace"))
        except Exception:
            payload = {}
        inputs = payload.get("input") or []
        if isinstance(inputs, str):
            inputs = [inputs]
        STUB_REQUESTS.append(list(inputs))
        data = []
        for index, text in enumerate(inputs):
            folded = str(text).lower()
            data.append({
                "index": index,
                "embedding": [
                    1.0 if ("revenue" in folded or "收入" in folded) else 0.0,
                    1.0 if ("invoice" in folded or "发票" in folded) else 0.0,
                    1.0,
                ],
            })
        body = json.dumps({"data": data, "model": payload.get("model")}).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):  # keep the test output clean
        pass


_stub_server = ThreadingHTTPServer(("127.0.0.1", 0), _StubEmbeddingHandler)
_stub_thread = threading.Thread(target=_stub_server.serve_forever, daemon=True)
_stub_thread.start()
_stub_port = _stub_server.server_address[1]
os.environ["PDFE_SEMANTIC_URL"] = f"http://127.0.0.1:{_stub_port}/v1"
os.environ["PDFE_SEMANTIC_MODEL"] = "stub-embed"
os.environ.pop("PDFE_SEMANTIC_KEY", None)
try:
    semantic_only = deep_read.search_hybrid(SEM_PDF, "收入", mode="semantic")
    check("stub semantic mode finds the concept page (keyword misses it)",
          semantic_only.get("success") is True
          and semantic_only.get("semantic_available") is True
          and semantic_only.get("count") >= 1
          and semantic_only["results"][0]["page"] == 1
          and semantic_only["results"][0]["match_type"] == "semantic"
          and deep_read.search_hybrid(SEM_PDF, "收入", mode="keyword")["count"] == 0,
          str(semantic_only)[:400])
    hybrid_stub = deep_read.search_hybrid(SEM_PDF, "收入")
    check("hybrid with stub: semantic_available true, no degraded entries",
          hybrid_stub.get("success") is True
          and hybrid_stub.get("semantic_available") is True
          and hybrid_stub.get("degraded") == []
          and "remote-embeddings" in hybrid_stub.get("engine", "")
          and [item["page"] for item in hybrid_stub["results"]][0] == 1
          and len(STUB_REQUESTS) >= 1
          and all(1 <= len(batch) <= 32 for batch in STUB_REQUESTS),
          str({k: hybrid_stub.get(k)
               for k in ("semantic_available", "degraded", "engine")}) + f" requests={len(STUB_REQUESTS)}")
    hybrid_both = deep_read.search_hybrid(SEM_PDF, "发票")
    both_first = hybrid_both["results"][0] if hybrid_both.get("results") else {}
    check("RRF fusion marks both + score = 2/(60+1)",
          hybrid_both.get("success") is True
          and both_first.get("page") == 2
          and both_first.get("match_type") == "both"
          and abs(both_first.get("score", 0) - 2.0 / 61.0) < 1e-6,
          str(both_first))
finally:
    os.environ.pop("PDFE_SEMANTIC_URL", None)
    os.environ.pop("PDFE_SEMANTIC_MODEL", None)
    _stub_server.shutdown()
    _stub_server.server_close()
    _stub_thread.join(timeout=5)

# ═══════════════════════════════════════════════════════════
print("\n═══ 11. Cache status / clear / hits / eviction ═══")
status = deep_read.cache_status()
status_no_docs = deep_read.cache_status(include_documents=False)
check("cache_status totals, fts5 and documents list",
      status.get("success") is True
      and status.get("total_docs", 0) >= 1
      and status.get("total_pages", 0) >= 5
      and status.get("total_chars", 0) > 0
      and status.get("fts5") is True
      and status.get("semantic") == {"configured": False, "available": False, "model": None}
      and isinstance(status.get("documents"), list) and status["documents"]
      and {"path", "pages", "indexed_at", "hits", "bytes", "has_vectors"}
      <= set(status["documents"][0])
      and "documents" not in status_no_docs,
      str(status)[:300])
hits_before = deep_read.cache_status().get("hits", 0)
deep_read.search_hybrid(KEYWORD_PDF, "增值税", mode="keyword")
deep_read.search_hybrid(KEYWORD_PDF, "发票", mode="keyword")
hits_after = deep_read.cache_status().get("hits", 0)
search_cache.record_hit(KEYWORD_PDF)
hits_recorded = deep_read.cache_status().get("hits", 0)
check("hits counter increments once per search call + record_hit",
      hits_after == hits_before + 2 and hits_recorded == hits_after + 1,
      f"{hits_before} -> {hits_after} -> {hits_recorded}")
stale_pdf = make_plain_pdf(DOCS / "stale.pdf")
search_cache.ensure_indexed(None, stale_pdf)
deep_read.search_hybrid(stale_pdf, "plain", mode="keyword")
stale_pdf.unlink()
before_clear = deep_read.cache_status()
cleared = deep_read.cache_clear(expired_only=True)
after_clear = deep_read.cache_status()
check("cache_clear(expired_only=True) removes only the vanished file",
      cleared.get("success") is True and cleared.get("removed_docs", 0) >= 1
      and after_clear.get("total_docs", 0) == before_clear.get("total_docs", 0) - 1,
      str(cleared))
os.environ["PDFE_CACHE_MAX_MB"] = "16"
_original_images_bytes = search_cache._images_bytes
search_cache._images_bytes = lambda: 100 * 1024 * 1024
try:
    evicted = search_cache.evict_if_needed()
finally:
    search_cache._images_bytes = _original_images_bytes
    os.environ.pop("PDFE_CACHE_MAX_MB", None)
check("evict_if_needed enforces the 16MB budget (oldest docs removed)",
      evicted.get("success") is True and evicted.get("removed_docs", 0) >= 1
      and evicted.get("max_bytes") == 16 * 1024 * 1024,
      str(evicted))
full_clear = deep_read.cache_clear()
check("cache_clear() wipes the index",
      full_clear.get("success") is True
      and deep_read.cache_status().get("total_docs") == 0,
      str(full_clear))

# ═══════════════════════════════════════════════════════════
passed = sum(1 for _, ok, _ in RESULTS if ok)
total = len(RESULTS)
print("\n" + "=" * 56)
print(f"  {passed}/{total} passed" + (" ✅" if passed == total else " ❌"))
print("=" * 56)
for name, ok, detail in RESULTS:
    if not ok:
        print(f"  FAILED: {name} — {detail}")

# ── restore environment and remove the temporary data dir ──
if _OLD_DATA_DIR is None:
    os.environ.pop("PDFE_DATA_DIR", None)
else:
    os.environ["PDFE_DATA_DIR"] = _OLD_DATA_DIR
for _key, _value in _OLD_SEMANTIC.items():
    if _value is None:
        os.environ.pop(_key, None)
    else:
        os.environ[_key] = _value
if _OLD_CACHE_MAX is None:
    os.environ.pop("PDFE_CACHE_MAX_MB", None)
else:
    os.environ["PDFE_CACHE_MAX_MB"] = _OLD_CACHE_MAX
shutil.rmtree(_DATA_DIR, ignore_errors=True)
sys.exit(0 if passed == total else 1)
