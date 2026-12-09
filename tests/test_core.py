"""Non-GUI regression suite — core layer, CLI wiring and i18n invariants.

Run:  .venv/bin/python tests/test_core.py
Exit code 0 = all green.  No Qt, no display required.
"""

import os
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).parent.parent
sys.path.insert(0, str(ROOT))

import fitz  # noqa: E402

from core.pdf_ops import PdfOperator  # noqa: E402
from core.utils import (  # noqa: E402
    format_bytes,
    format_page_ranges,
    get_file_category,
    parse_page_ranges,
)

RESULTS = []


def check(name, condition, detail=""):
    RESULTS.append((name, bool(condition), detail))
    mark = "✅" if condition else "❌"
    print(f"  {mark} {name}" + (f"  — {detail}" if detail and not condition else ""))


def make_pdf(path: Path, pages=5, text="Hello PDFeverything"):
    doc = fitz.open()
    for i in range(pages):
        page = doc.new_page()
        page.insert_text((72, 72), f"{text} — page {i + 1}", fontsize=14)
        if i == 0:
            page.insert_text((72, 120), "SEARCHABLE NEEDLE", fontsize=12)
    doc.save(path)
    doc.close()
    return path


TMP = Path(tempfile.mkdtemp(prefix="pdfeverything_tests_"))
SRC = make_pdf(TMP / "src.pdf", 5)

# ═══════════════════════════════════════════════════════════
print("\n═══ 1. Page-range parser ═══")
check("simple list", parse_page_ranges("1,3,5", one_based=True) == [0, 2, 4])
check("ascending range", parse_page_ranges("2-4", one_based=True) == [1, 2, 3])
check("reversed range normalised", parse_page_ranges("4-2", one_based=True) == [1, 2, 3])
check("full-width comma", parse_page_ranges("1，3", one_based=True) == [0, 2])
check("en dash with spaces", parse_page_ranges("1 – 3", one_based=True) == [0, 1, 2])
check("ellipsis range", parse_page_ranges("1..3", one_based=True) == [0, 1, 2])
check("'all' expands", parse_page_ranges("all", total=4, one_based=True) == [0, 1, 2, 3])
check("empty string -> []", parse_page_ranges("   ", one_based=True) == [])
check("out-of-range dropped", parse_page_ranges("1,99", total=5, one_based=True) == [0])
check("zero dropped", parse_page_ranges("0", total=5, one_based=True) == [])
for bad in ("abc", "1-2-3", "x-y"):
    try:
        parse_page_ranges(bad, one_based=True)
        check(f"reject {bad!r}", False, "no ValueError raised")
    except ValueError:
        check(f"reject {bad!r}", True)
check("format round-trip", format_page_ranges([0, 1, 2, 4, 5]) == "1-3, 5-6")

# ═══════════════════════════════════════════════════════════
print("\n═══ 2. PdfOperator ═══")
info = PdfOperator.get_info(SRC)
check("get_info pages", info["pages"] == 5, str(info.get("pages")))
check("get_info size", info["size_bytes"] > 0)

merged = TMP / "merged.pdf"
PdfOperator.merge([SRC, SRC], merged)
check("merge -> 10 pages", len(fitz.open(merged)) == 10)

out_dir = TMP / "split"
parts = PdfOperator.split(SRC, out_dir)
check("split -> 5 files", len(parts) == 5 and all(p.exists() for p in parts))

ranged_dir = TMP / "split_ranges"
parts = PdfOperator.split(SRC, ranged_dir, [(1, 2), (4, 5)])
check("split by ranges", [len(fitz.open(p)) for p in parts] == [2, 2])

txt = TMP / "out.txt"
content = PdfOperator.extract_text(SRC, txt)
check("extract_text writes file", txt.exists() and len(content) > 0)
check("extract_text keeps text", "Hello PDFeverything" in content)

pwd_in = TMP / "enc.pdf"
PdfOperator.encrypt(SRC, pwd_in, "s3cret")
locked = fitz.open(pwd_in)
check("encrypt locks document", locked.needs_pass)
locked.close()

pwd_out = TMP / "dec.pdf"
PdfOperator.decrypt(pwd_in, pwd_out, "s3cret")
check("decrypt restores readable pdf", not fitz.open(pwd_out).needs_pass)

try:
    PdfOperator.decrypt(pwd_in, TMP / "nope.pdf", "wrong")
    check("decrypt rejects wrong password", False, "no exception")
except ValueError:
    check("decrypt rejects wrong password", True)

rot = TMP / "rot.pdf"
PdfOperator.rotate(SRC, rot, 90, [1, 2])
rotations = [p.rotation for p in fitz.open(rot)]
check("rotate only listed pages", rotations == [90, 90, 0, 0, 0], str(rotations))

rot_all = TMP / "rot_all.pdf"
PdfOperator.rotate(SRC, rot_all, 180, None)
check("rotate None = all pages",
      [p.rotation for p in fitz.open(rot_all)] == [180] * 5)

empty_rot = TMP / "rot_empty.pdf"
PdfOperator.rotate(SRC, empty_rot, 90, [])
check("rotate [] is a no-op (UI must guard this)",
      [p.rotation for p in fitz.open(empty_rot)] == [0] * 5)

img_dir = TMP / "imgs"
page = fitz.open()
p = page.new_page()
p.insert_image(fitz.Rect(50, 50, 200, 200), pixmap=fitz.Pixmap(fitz.csRGB, fitz.IRect(0, 0, 40, 40), 0))
page.save(TMP / "withimg.pdf")
page.close()
count = PdfOperator.extract_images(TMP / "withimg.pdf", img_dir)
check("extract_images finds embedded image", count >= 1, f"count={count}")

pngs = TMP / "pngs"
n = PdfOperator.to_images(SRC, pngs, dpi=72)
check("to_images renders every page", n == 5 and len(list(pngs.glob("*.png"))) == 5)

img_pdf = TMP / "from_img.pdf"
PdfOperator.from_images(sorted(pngs.glob("*.png"))[:3], img_pdf)
check("from_images builds 3-page pdf", len(fitz.open(img_pdf)) == 3)

small = TMP / "small.pdf"
res = PdfOperator.compress(SRC, small)
check("compress returns metrics", {"before_bytes", "after_bytes", "ratio"} <= set(res))
check("compress output readable", len(fitz.open(small)) == 5)

# medium/max used to write zlib bytes behind a /DCTDecode filter: the stream
# looked compressed but no decoder could read it. Verify an RGB and a grayscale
# JPEG survive a real recompression.
import io  # noqa: E402
from PIL import Image as PILImage  # noqa: E402

for mode, label in (("RGB", "RGB"), ("L", "gray")):
    im = PILImage.new(mode, (600, 600))
    px = im.load()
    for y in range(600):
        for x in range(600):
            px[x, y] = ((x * 7 + y * 3) % 256 if mode == "L"
                        else ((x * 7 + y * 3) % 256,
                              (x * 5 + y * 11) % 256,
                              (x * 13 + y * 17) % 256))
    jpg = TMP / f"noise_{label}.jpg"
    im.save(jpg, "JPEG", quality=95)
    src_img = TMP / f"img_{label}.pdf"
    img_doc = fitz.open(); img_page = img_doc.new_page(width=612, height=792)
    img_page.insert_image(fitz.Rect(20, 20, 580, 580), filename=str(jpg))
    img_doc.save(src_img); img_doc.close()
    out_img = TMP / f"img_{label}_small.pdf"
    PdfOperator.compress(src_img, out_img, mode="medium")
    with fitz.open(out_img) as packed:
        xref = packed[0].get_images(full=True)[0][0]
        raw = packed.extract_image(xref)["image"]
        filt = packed.xref_get_key(xref, "Filter")
    try:
        decoded = PILImage.open(io.BytesIO(raw)); decoded.load()
        ok = decoded.size == (600, 600)
    except Exception:
        ok = False
    check(f"compressed {label} image decodes", ok, f"{len(raw)} bytes filter={filt}")

docx = TMP / "out.docx"
pages = PdfOperator.to_word(SRC, docx)
check("to_word produces docx", docx.exists() and pages == 5)

pptx = TMP / "out.pptx"
pages = PdfOperator.to_ppt(SRC, pptx, dpi=72)
check("to_ppt produces pptx", pptx.exists() and pages == 5)

xlsx = TMP / "out.xlsx"
sheets = PdfOperator.to_excel(SRC, xlsx)
check("to_excel produces xlsx", xlsx.exists() and sheets >= 1)

check("format_bytes", format_bytes(1536) == "1.5 KB", format_bytes(1536))
check("category pdf", get_file_category(Path("a.PDF")) == "pdf")

# ═══════════════════════════════════════════════════════════
print("\n═══ 2c. Converter safety ═══")
from unittest.mock import patch  # noqa: E402
import core.converters as converters  # noqa: E402
from core.converters import ConversionDependencyError, WordConverter  # noqa: E402
from core.utils import set_office_cache  # noqa: E402

rtf = TMP / "legacy.rtf"
rtf.write_text(r"{\rtf1\ansi legacy text}", encoding="utf-8")
set_office_cache({"word": False, "powerpoint": False, "excel": False})
try:
    WordConverter().convert(rtf, TMP)
    check("legacy RTF raises actionable error", False, "no exception")
except ConversionDependencyError as exc:
    check("legacy RTF raises actionable error",
          ".docx" in str(exc) and "Office" in str(exc), str(exc))
except Exception as exc:  # noqa: BLE001
    check("legacy RTF raises actionable error", False, f"{type(exc).__name__}: {exc}")
set_office_cache(None)

bad_name = TMP / 'inj" & (do shell script "touch PWNED") & ".rtf'
converters._automation_cache.clear()
with patch.object(converters, "_automation_granted", return_value=True), \
     patch.object(converters.subprocess, "run") as run:
    run.return_value.returncode = 1
    converters._applescript_convert("Word", "SCRIPT", bad_name, TMP / "out.pdf")
    cmd = run.call_args.args[0]
check("AppleScript passes paths as argv",
      cmd[:4] == ["osascript", "-e", "SCRIPT", "--"]
      and cmd[4] == str(bad_name.resolve()) and 'do shell script' not in cmd[2],
      str(cmd[:5]))

# ── TCC automation consent (PR #2) ────────────────────────
# An unanswered "wants to control Word" dialog must degrade to the fallback
# immediately instead of blocking the conversion timeout.
converters._automation_cache.clear()
tcc_out = TMP / "out_tcc.pdf"
with patch.object(converters.subprocess, "run",
                  side_effect=subprocess.TimeoutExpired("osascript", 6)) as run:
    tcc_ok = converters._applescript_convert("Microsoft Word", "SCRIPT", bad_name, tcc_out)
check("unanswered TCC prompt falls back fast",
      tcc_ok is False and run.call_count == 1, f"calls={run.call_count}")

converters._automation_cache.clear()
denied = subprocess.CompletedProcess(["osascript"], 1, "",
                                     "0:2: execution error: Not authorized (-1743)")
with patch.object(converters.subprocess, "run", return_value=denied) as run:
    first = converters._applescript_convert("Microsoft Word", "SCRIPT", bad_name, tcc_out)
    second = converters._applescript_convert("Microsoft Word", "SCRIPT", bad_name, tcc_out)
check("denied automation is cached",
      first is False and second is False and run.call_count == 1,
      f"calls={run.call_count}")

converters._automation_cache.clear()
granted = subprocess.CompletedProcess(["osascript"], 0, "16.0", "")
converted = subprocess.CompletedProcess(["osascript"], 0, "", "")
good_out = TMP / "tcc_granted.pdf"
_doc = fitz.open(); _page = _doc.new_page(); _page.insert_text((72, 72), "ok")
_doc.save(good_out); _doc.close()
with patch.object(converters.subprocess, "run",
                  side_effect=[granted, converted]) as run:
    granted_ok = converters._applescript_convert("Microsoft Word", "SCRIPT",
                                                 bad_name, good_out)
check("granted automation runs the real script",
      granted_ok is True and run.call_count == 2,
      f"ok={granted_ok} calls={run.call_count}")
check("AppleScript timeout capped at 90 s",
      converters._applescript_convert.__defaults__[-1] == 90,
      str(converters._applescript_convert.__defaults__))

# ═══════════════════════════════════════════════════════════
print("\n═══ 3. i18n invariants ═══")
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
from gui.i18n import T, tr  # noqa: E402

check("every key has zh+en", all({"zh", "en"} == set(v) for v in T.values()))
missing = [k for k in T if not tr(k, lang="en") or not tr(k, lang="zh")]
check("no empty translations", not missing, str(missing[:5]))
# A positional placeholder reached with kwargs used to raise IndexError inside a
# Qt slot, which PyQt6 turns into a process abort. tr() must never raise.
raised = []
for key in T:
    for kwargs in ({}, {"e": "x"}, {"count": 1}, {"bogus": 1}):
        try:
            tr(key, **kwargs)
        except Exception as exc:  # noqa: BLE001
            raised.append((key, kwargs, type(exc).__name__))
check("tr() never raises", not raised, str(raised[:5]))
pos_ph = [k for k, v in T.items() if "{}" in v.get("en", "")]
check("no positional placeholders left", not pos_ph, str(pos_ph))
check("menu_merge translated", tr("menu_merge", lang="en") != "menu_merge")

# ═══════════════════════════════════════════════════════════
print("\n═══ 4. CLI wiring ═══")
import main as entry  # noqa: E402
import pdf_tool  # noqa: E402

parser_cmds = set()
for line in (ROOT / "pdf_tool.py").read_text().splitlines():
    line = line.strip()
    if line.startswith('sub.add_parser("'):
        parser_cmds.add(line.split('"')[1])
check("CLI_COMMANDS covers pdf_tool commands",
      parser_cmds <= entry.CLI_COMMANDS,
      f"missing: {sorted(parser_cmds - entry.CLI_COMMANDS)}")
helped = {c for c in entry.CLI_COMMANDS if f"    {c} " in entry.HELP_TEXT}
check("HELP_TEXT documents most commands",
      len(helped) >= len(entry.CLI_COMMANDS) - 12,
      f"undocumented: {sorted(entry.CLI_COMMANDS - helped)}")

run = subprocess.run([sys.executable, str(ROOT / "main.py"), "--version"],
                     capture_output=True, text=True, timeout=60)
check("--version works", run.returncode == 0 and "v" in run.stdout, run.stdout.strip())

run = subprocess.run([sys.executable, str(ROOT / "main.py"), "info", "-i", str(SRC)],
                     capture_output=True, text=True, timeout=120)
check("CLI info end-to-end", run.returncode == 0 and "页数" in run.stdout,
      run.stdout[:200] + run.stderr[:200])

# ═══════════════════════════════════════════════════════════
print("\n═══ 2b. Compose: page numbers, metadata, N-up, insert ═══")
numbered = TMP / "numbered.pdf"
n = PdfOperator.add_page_numbers(SRC, numbered, template="Page {n} / {total}",
                                 position="bottom-center")
check("add_page_numbers covers every page", n == 5, str(n))
check("page number text present", "Page 1 / 5" in fitz.open(numbered)[0].get_text(),
      repr(fitz.open(numbered)[0].get_text()[:60]))
cn_numbered = TMP / "numbered_cn.pdf"
PdfOperator.add_page_numbers(SRC, cn_numbered, template="第 {n} 页 / 共 {total} 页")
check("CJK page numbers render (not boxes)",
      "第 1 页" in fitz.open(cn_numbered)[0].get_text(),
      repr(fitz.open(cn_numbered)[0].get_text()[:60]))
check("page numbers honour a page subset",
      PdfOperator.add_page_numbers(SRC, TMP / "pn_sub.pdf", pages=[0, 1]) == 2)
for bad_pos in ("middle", ""):
    try:
        PdfOperator.add_page_numbers(SRC, TMP / "bad.pdf", position=bad_pos)
        check(f"reject position {bad_pos!r}", False, "no exception")
    except ValueError:
        check(f"reject position {bad_pos!r}", True)

meta_out = TMP / "meta.pdf"
result = PdfOperator.set_metadata(SRC, meta_out,
                                  {"title": "Quarterly Report", "author": "Ada",
                                   "keywords": "pdf,test"})
check("set_metadata returns fields", result["title"] == "Quarterly Report")
info_meta = PdfOperator.get_info(meta_out)
check("metadata persisted", info_meta["title"] == "Quarterly Report"
      and info_meta["author"] == "Ada", str(info_meta.get("title")))
check("metadata keeps other fields", info_meta["pages"] == 5)
try:
    PdfOperator.set_metadata(SRC, TMP / "bad_meta.pdf", {"bogus": "x"})
    check("set_metadata rejects unknown keys", False, "no exception")
except ValueError:
    check("set_metadata rejects unknown keys", True)

nup2 = TMP / "nup2.pdf"
sheets = PdfOperator.nup(SRC, nup2, per_sheet=2, paper="a4")
check("2-up halves the sheet count", sheets == 3, str(sheets))
check("2-up sheet is landscape-ish A4",
      abs(fitz.open(nup2)[0].rect.width - 595) < 1, str(fitz.open(nup2)[0].rect))
nup4 = TMP / "nup4.pdf"
sheets = PdfOperator.nup(SRC, nup4, per_sheet=4, paper="a4")
check("4-up uses 2 sheets", sheets == 2, str(sheets))
for bad in (3, 5, 100):
    try:
        PdfOperator.nup(SRC, TMP / "bad_nup.pdf", per_sheet=bad)
        check(f"reject {bad}-up", False, "no exception")
    except ValueError:
        check(f"reject {bad}-up", True)

ins = TMP / "inserted.pdf"
inserted = PdfOperator.insert_pages(SRC, numbered, ins, at=2)
check("insert_pages reports the count", inserted == 5, str(inserted))
ins_doc = fitz.open(ins)
check("insert_pages grows the document", len(ins_doc) == 10, str(len(ins_doc)))
check("insert_pages puts pages at the right offset",
      "page 1" in ins_doc[2].get_text().lower()
      and "page 3" in ins_doc[7].get_text().lower(),
      f"[2]={ins_doc[2].get_text()[:24]!r} [7]={ins_doc[7].get_text()[:24]!r}")
appended = TMP / "appended.pdf"
PdfOperator.insert_pages(SRC, numbered, appended, at=None)
check("insert_pages appends by default", len(fitz.open(appended)) == 10)

extracted = TMP / "extracted.pdf"
count = PdfOperator.extract_pages(SRC, extracted, [0, 2, 4])
check("extract_pages keeps the chosen pages", count == 3, str(count))
check("extract_pages output content",
      "page 1" in fitz.open(extracted)[0].get_text().lower())
deleted = TMP / "deleted.pdf"
left = PdfOperator.delete_pages(SRC, deleted, [0, 1])
check("delete_pages reports remaining", left == 3, str(left))
try:
    PdfOperator.delete_pages(SRC, TMP / "bad_del.pdf", list(range(5)))
    check("delete_pages refuses to empty a document", False, "no exception")
except ValueError:
    check("delete_pages refuses to empty a document", True)

# ═══════════════════════════════════════════════════════════
print("\n═══ 4b. Search + outline (core/search.py) ═══")
import fitz as _fitz  # noqa: E402

from core.search import get_outline, search_pdf  # noqa: E402

search_src = TMP / "searchable.pdf"
_sd = _fitz.open()
for _i in range(12):
    _p = _sd.new_page()
    _p.insert_text((72, 100), f"Chapter {_i + 1}", fontsize=18)
    _p.insert_text((72, 140), "alphabetic beta gamma delta", fontsize=11)
    if _i % 4 == 0:
        _p.insert_text((72, 180), f"NEEDLE marker {_i}", fontsize=12)
_sd.set_toc([[1, "Part One", 1], [2, "Chapter 1", 1], [1, "Part Two", 5]])
_sd.save(search_src)
_sd.close()

res = search_pdf(search_src, "NEEDLE")
check("search finds all occurrences", res.count == 3, str(res.count))
check("search reports the pages", res.pages_with_hits() == [0, 4, 8],
      str(res.pages_with_hits()))
check("search returns rectangles",
      all(len(h.rect) == 4 and h.rect[2] > h.rect[0] for h in res.hits))
check("search returns context", all(h.context for h in res.hits))
check("search is case-insensitive by default", search_pdf(search_src, "needle").count == 3)
check("search honours case sensitivity", search_pdf(search_src, "needle",
                                                   case_sensitive=True).count == 0)
check("search honours page limits",
      search_pdf(search_src, "NEEDLE", pages=[0]).count == 1)
check("search truncates at max_hits",
      search_pdf(search_src, "alphabetic", max_hits=2).truncated)
check("blank query yields nothing", search_pdf(search_src, "   ").count == 0)
check("missing text yields nothing", search_pdf(search_src, "zzzz").count == 0)
check("whole-word filter rejects substrings",
      search_pdf(search_src, "alp", whole_word=True).count == 0)

outline = get_outline(search_src)
check("outline parsed", len(outline) == 2, str(len(outline)))
check("outline nesting", len(outline[0].children) == 1)
check("outline page targets", outline[1].page == 4, str(outline[1].page))
check("outline flatten", len([x for e in outline for x in e.flatten()]) == 3)
check("outline empty for plain pdf", get_outline(SRC) == [])

# ═══════════════════════════════════════════════════════════
print("\n═══ 5. MCP tool registry ═══")
sys.path.insert(0, str(ROOT / "mcp"))
from server import TOOLS, _run_tool  # noqa: E402

names = [t["name"] for t in TOOLS]
check("tool names unique", len(names) == len(set(names)))
check("every tool has an inputSchema", all("inputSchema" in t for t in TOOLS))
check("every tool has a description", all(t.get("description") for t in TOOLS))

mcp_out = TMP / "mcp_info.json"
out = _run_tool("pdf_info", {"input": str(SRC)})
check("pdf_info callable via MCP", "5" in str(out), str(out)[:200])

mcp_res = _run_tool("pdf_search", {"input": str(search_src), "query": "NEEDLE"})
check("pdf_search callable via MCP", '"matches": 3' in str(mcp_res), str(mcp_res)[:160])
mcp_outline = _run_tool("pdf_outline", {"input": str(search_src)})
check("pdf_outline callable via MCP", '"count": 2' in str(mcp_outline),
      str(mcp_outline)[:160])

mcp_pages = TMP / "mcp_pages"
out = _run_tool("pdf_extract_text", {"input": str(SRC), "output": str(TMP / "mcp.txt")})
check("pdf_extract_text callable via MCP", (TMP / "mcp.txt").exists(), str(out)[:200])

# ═══════════════════════════════════════════════════════════
print("\n═══ 6. v2.1.0 MCP registry + new tool contracts ═══")
import json as _json  # noqa: E402

NEW_MCP_TOOLS = {
    "pdf_search_hybrid", "pdf_read_pages_structured", "pdf_cache_status",
    "pdf_from_url", "pdf_redact", "pdf_sign_visual", "pdf_sign_certificate",
    "pdf_verify_signature", "pdf_compare", "pdf_fill_form", "pdf_render_pages",
}
schemas = {t["name"]: t["inputSchema"] for t in TOOLS}
check("MCP registers exactly 40 tools", len(TOOLS) == 40, str(len(TOOLS)))
check("all 11 new MCP tools registered", NEW_MCP_TOOLS <= set(schemas),
      str(sorted(NEW_MCP_TOOLS - set(schemas))))
check("every tool has a description and inputSchema",
      all(t.get("description") and "inputSchema" in t for t in TOOLS))
check("every schema is an object with 'required'",
      all(s.get("type") == "object" and "required" in s for s in schemas.values()))
check("existing 29 tools kept",
      {"pdf_merge", "pdf_search", "pdf_outline", "pdf_nup", "pdf_history"} <= set(schemas))

sh = schemas["pdf_search_hybrid"]
check("search_hybrid mode enum", sh["properties"]["mode"]["enum"]
      == ["keyword", "hybrid", "semantic"], str(sh["properties"]["mode"].get("enum")))
check("search_hybrid defaults to hybrid",
      sh["properties"]["mode"].get("default") == "hybrid")
check("search_hybrid required input+query",
      set(sh.get("required") or []) == {"input", "query"}, str(sh.get("required")))
check("search_hybrid max_results/context_chars documented",
      {"max_results", "context_chars", "pages"} <= set(sh["properties"]))

cmp_schema = schemas["pdf_compare"]
check("compare mode enum", cmp_schema["properties"]["mode"]["enum"]
      == ["text", "visual", "both"], str(cmp_schema["properties"]["mode"].get("enum")))
check("compare required original+modified",
      set(cmp_schema.get("required") or []) == {"original", "modified"})

nup_schema = schemas["pdf_nup"]
check("nup layout enum", nup_schema["properties"]["layout"]["enum"]
      == ["2x1", "2x2", "booklet"], str(nup_schema["properties"]["layout"].get("enum")))
check("nup margin/gap/paper documented",
      {"margin", "gap", "paper"} <= set(nup_schema["properties"]))

red_schema = schemas["pdf_redact"]
check("redact page_regions is an object",
      red_schema["properties"]["page_regions"]["type"] == "object")
check("redact verify_strings is a string array",
      red_schema["properties"]["verify_strings"]["type"] == "array")
check("redact required input+output+page_regions",
      set(red_schema.get("required") or []) == {"input", "output", "page_regions"})

url_schema = schemas["pdf_from_url"]
check("from_url requires url only", url_schema.get("required") == ["url"],
      str(url_schema.get("required")))
check("from_url save_to optional + max_mb default 50",
      "save_to" in url_schema["properties"]
      and "save_to" not in (url_schema.get("required") or [])
      and url_schema["properties"]["max_mb"].get("default") == 50)

sv_schema = schemas["pdf_sign_visual"]
check("sign_visual requires page/image/coords",
      set(sv_schema.get("required") or []) == {"input", "output", "page", "image_path",
                                               "x", "y", "width", "height"},
      str(sv_schema.get("required")))
check("sign_certificate requires pfx+password",
      {"pfx_path", "password"} <= set(schemas["pdf_sign_certificate"].get("required") or []))

check("fill_form requires field_values",
      "field_values" in (schemas["pdf_fill_form"].get("required") or []))
check("render_pages dpi default 150",
      schemas["pdf_render_pages"]["properties"]["dpi"].get("default") == 150)
check("outline max_entries default 500",
      schemas["pdf_outline"]["properties"]["max_entries"].get("default") == 500)

# Cache writes from the deep-read smokes must go to the temp dir, never the
# user's real Application Support directory.
os.environ["PDFE_DATA_DIR"] = str(TMP / "pdfe_data")


def mcp_json(name, args):
    """Call _run_tool and decode the JSON; malformed output is a hard failure."""
    raw = _run_tool(name, args)
    try:
        return _json.loads(raw)
    except (TypeError, ValueError):
        return {"success": False, "code": "bad_json", "raw": raw}


r = mcp_json("pdf_read_pages_structured", {"input": str(SRC), "pages": "1"})
check("MCP read-pages structured", bool(r.get("success")) and r.get("pages")
      and r["pages"][0]["page"] == 1, str(r)[:160])
check("MCP read-pages returns page text",
      "Hello PDFeverything" in (r["pages"][0].get("text") or "") if r.get("pages") else False)

r = mcp_json("pdf_cache_status", {"limit": 10})
check("MCP cache-status", bool(r.get("success")) and "cache_dir" in r and "fts5" in r,
      str(r)[:160])

r = mcp_json("pdf_render_pages", {"input": str(SRC), "pages": "1", "dpi": 72,
                                  "as_base64": True,
                                  "output_dir": str(TMP / "renders")})
check("MCP render-pages produces a base64 PNG",
      bool(r.get("success")) and len(r.get("images") or []) == 1
      and bool(r["images"][0].get("base64")), str(r)[:160])

r = mcp_json("pdf_search_hybrid", {"input": str(SRC), "query": "SEARCHABLE",
                                   "mode": "keyword"})
check("MCP search-hybrid keyword finds the hit",
      bool(r.get("success")) and r.get("count", 0) >= 1
      and r["results"][0].get("match_type") == "keyword", str(r)[:200])
check("MCP search-hybrid carries content_warning",
      "untrusted" in str(r.get("content_warning", "")))

r = mcp_json("pdf_outline", {"input": str(search_src), "max_entries": 1})
check("MCP outline max_entries truncates",
      bool(r.get("success")) and r.get("entry_count") == 1
      and r.get("toc_truncated") is True and r.get("count") == 1, str(r)[:160])
check("MCP outline keeps count/outline + adds flat",
      "outline" in r and "flat" in r and isinstance(r.get("flat"), list))

nup_layout_out = TMP / "mcp_nup_layout.pdf"
r = mcp_json("pdf_nup", {"input": str(SRC), "output": str(nup_layout_out),
                         "layout": "2x2"})
check("MCP nup layout=2x2 uses the impose engine",
      bool(r.get("success")) and r.get("layout") == "2x2" and r.get("sheets") == 2
      and nup_layout_out.exists(), str(r)[:160])

r = mcp_json("pdf_compare", {"original": str(SRC), "modified": str(SRC)})
check("MCP compare identical=true for the same file",
      bool(r.get("success")) and r.get("identical") is True, str(r)[:200])

r = mcp_json("pdf_verify_signature", {"input": str(SRC)})
check("MCP verify-signature on an unsigned PDF",
      bool(r.get("success")) and r.get("signed") is False, str(r)[:160])

secret_pdf = TMP / "secret.pdf"
_secret_doc = fitz.open()
_secret_page = _secret_doc.new_page()
_secret_page.insert_text((72, 100), "SECRET-TOKEN-12345 goes here", fontsize=14)
_secret_doc.save(secret_pdf)
_secret_doc.close()
redacted = TMP / "mcp_redacted.pdf"
r = mcp_json("pdf_redact", {"input": str(secret_pdf), "output": str(redacted),
                            "page_regions": {"1": [[0.0, 0.0, 1.0, 1.0]]}})
check("MCP redact succeeds and writes output",
      bool(r.get("success")) and redacted.exists(), str(r)[:200])
with fitz.open(redacted) as _redacted_doc:
    _redacted_text = _redacted_doc[0].get_text()
check("MCP redact really removes the text (not a black box)",
      "SECRET-TOKEN-12345" not in _redacted_text and not _redacted_text.strip(),
      repr(_redacted_text[:60]))

r = mcp_json("pdf_fill_form", {"input": str(SRC),
                               "output": str(TMP / "mcp_filled.pdf"),
                               "field_values": {"name": "x"}})
check("MCP fill-form on a non-AcroForm PDF returns no_acroform JSON",
      r.get("success") is False and r.get("code") == "no_acroform", str(r)[:160])

r = mcp_json("pdf_sign_certificate", {"input": str(SRC),
                                      "output": str(TMP / "mcp_signed.pdf"),
                                      "pfx_path": str(TMP / "missing.pfx"),
                                      "password": "x"})
check("MCP sign-cert without a PFX -> certificate_required",
      r.get("success") is False and r.get("code") == "certificate_required",
      str(r)[:160])

r = mcp_json("pdf_from_url", {"url": "http://example.com/a.pdf"})
check("MCP from-url rejects plain http without network I/O",
      r.get("success") is False and r.get("code") == "url_scheme", str(r)[:160])

signature_png = TMP / "signature.png"
_sig = PILImage.new("RGBA", (120, 60), (0, 0, 0, 0))
for _x in range(20, 100):
    _sig.putpixel((_x, 30), (30, 60, 200, 255))
_sig.save(signature_png)
visual_signed = TMP / "mcp_visual_signed.pdf"
r = mcp_json("pdf_sign_visual", {"input": str(SRC), "output": str(visual_signed),
                                 "page": 1, "image_path": str(signature_png),
                                 "x": 0.2, "y": 0.5, "width": 0.3, "height": 0.15})
check("MCP sign-visual stamps the image",
      bool(r.get("success")) and bool(r.get("placed_bbox_points"))
      and visual_signed.exists(), str(r)[:200])

r = mcp_json("pdf_compare", {"original": str(TMP / "nope.pdf"),
                             "modified": str(SRC)})
check("MCP core errors are forwarded as JSON (not tracebacks)",
      r.get("success") is False and r.get("code") == "not_found", str(r)[:160])
check("unknown MCP tool still returns Unknown tool",
      "Unknown tool" in _run_tool("pdf_does_not_exist", {}))

# ── CLI wiring for the 11 new commands ────────────────────
NEW_CLI_COMMANDS = ["read-pages", "cache-status", "cache-clear", "from-url",
                    "redact", "sign-visual", "sign-cert", "verify-signature",
                    "self-signed-cert", "compare", "fill-form"]
check("CLI_COMMANDS lists every new command",
      set(NEW_CLI_COMMANDS) <= entry.CLI_COMMANDS,
      str(sorted(set(NEW_CLI_COMMANDS) - entry.CLI_COMMANDS)))
check("HELP_TEXT documents every new command",
      all(f"    {c} " in entry.HELP_TEXT for c in NEW_CLI_COMMANDS),
      str([c for c in NEW_CLI_COMMANDS if f"    {c} " not in entry.HELP_TEXT]))

run = subprocess.run([sys.executable, str(ROOT / "main.py"), "read-pages",
                      "-i", str(SRC), "--pages", "1", "--json"],
                     capture_output=True, text=True, timeout=180)
try:
    payload = _json.loads(run.stdout)
except (TypeError, ValueError):
    payload = {}
check("CLI read-pages --json end-to-end",
      run.returncode == 0 and payload.get("success") is True
      and payload["pages"][0]["page"] == 1,
      run.stdout[:160] + run.stderr[:160])

run = subprocess.run([sys.executable, str(ROOT / "main.py"), "search",
                      "-i", str(SRC), "-q", "SEARCHABLE",
                      "--mode", "keyword", "--json"],
                     capture_output=True, text=True, timeout=180)
try:
    payload = _json.loads(run.stdout)
except (TypeError, ValueError):
    payload = {}
check("CLI search --mode keyword --json uses the deep-read structure",
      run.returncode == 0 and payload.get("success") is True
      and bool(payload.get("results")), run.stdout[:160] + run.stderr[:160])

run = subprocess.run([sys.executable, str(ROOT / "main.py"), "nup",
                      "-i", str(SRC), "-o", str(TMP / "cli_nup_layout.pdf"),
                      "--layout", "2x2", "--json"],
                     capture_output=True, text=True, timeout=180)
try:
    payload = _json.loads(run.stdout)
except (TypeError, ValueError):
    payload = {}
check("CLI nup --layout 2x2 end-to-end",
      run.returncode == 0 and payload.get("layout") == "2x2",
      run.stdout[:160] + run.stderr[:160])

# ═══════════════════════════════════════════════════════════
passed = sum(1 for _, ok, _ in RESULTS if ok)
total = len(RESULTS)
print("\n" + "=" * 56)
print(f"  {passed}/{total} passed" + (" ✅" if passed == total else " ❌"))
print("=" * 56)
for name, ok, detail in RESULTS:
    if not ok:
        print(f"  FAILED: {name} — {detail}")
sys.exit(0 if passed == total else 1)
