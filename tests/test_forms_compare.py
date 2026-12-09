"""Regression suite for v2.1.0 forms / compare / impose core modules.

Run:  .venv/bin/python tests/test_forms_compare.py
Exit code 0 = all green.  No pytest, no Qt, no network.

Covers:
  * core.forms  — AcroForm filling, XFA refusal, unknown fields, read-only
                  skip, checkbox mapping, flatten, encrypted input;
  * core.compare — SHA-256 short-circuit, text diff (pages/words/changed
                  pages/differences), visual pixel diff (changed_ratio/bbox/
                  size_mismatch), HTML escaping, self-contained reports,
                  JSON reports, .pdf report refusal, dpi clamp, page cap;
  * core.impose — booklet page order / blank padding, 2x1 / 2x2 grids,
                  paper sizes, margins, error paths.
"""

import hashlib
import io
import json
import random
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).parent.parent
sys.path.insert(0, str(ROOT))

import fitz  # noqa: E402
from PIL import Image  # noqa: E402

from core.compare import compare_pdfs  # noqa: E402
from core.forms import fill_pdf_form  # noqa: E402
from core.impose import impose_pdf  # noqa: E402

RESULTS = []


def check(name, condition, detail=""):
    RESULTS.append((name, bool(condition), detail))
    mark = "✅" if condition else "❌"
    print(f"  {mark} {name}" + (f"  — {detail}" if detail and not condition else ""))


TMP = Path(tempfile.mkdtemp(prefix="pdfe_forms_compare_"))


def sha256(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def make_pdf(path, texts, size=(595.0, 842.0), fontname="helv"):
    """One text line per page (``fontname="china-s"`` for CJK text)."""
    doc = fitz.open()
    for text in texts:
        page = doc.new_page(width=size[0], height=size[1])
        page.insert_text((72, 72), text, fontsize=14, fontname=fontname)
    doc.save(str(path))
    doc.close()
    return Path(path)


def make_multiline_pdf(path, lines):
    doc = fitz.open()
    page = doc.new_page(width=595, height=2200)
    y = 30.0
    for line in lines:
        page.insert_text((50, y), line, fontsize=6)
        y += 8.0
    doc.save(str(path))
    doc.close()
    return Path(path)


def make_form(path):
    """Two text fields + one checkbox + one read-only text field."""
    doc = fitz.open()
    page = doc.new_page(width=595, height=842)

    def widget(kind, name, value, rect, flags=0):
        field = fitz.Widget()
        field.field_type = kind
        field.field_name = name
        field.field_value = value
        field.rect = fitz.Rect(*rect)
        field.field_flags = flags
        page.add_widget(field)

    widget(fitz.PDF_WIDGET_TYPE_TEXT, "name", "", (72, 72, 300, 100))
    widget(fitz.PDF_WIDGET_TYPE_TEXT, "city", "", (72, 120, 300, 148))
    widget(fitz.PDF_WIDGET_TYPE_CHECKBOX, "agree", False, (72, 170, 92, 190))
    widget(fitz.PDF_WIDGET_TYPE_TEXT, "locked", "fixed", (72, 220, 300, 248),
           flags=1)  # /Ff bit 1 = ReadOnly
    doc.save(str(path))
    doc.close()
    return Path(path)


def add_xfa(source, path):
    """Simulate an XFA payload: put /XFA into /AcroForm with pypdf."""
    from pypdf import PdfReader, PdfWriter
    from pypdf.generic import NameObject, TextStringObject

    reader = PdfReader(str(source))
    writer = PdfWriter()
    writer.append(reader)
    acro = writer._root_object["/AcroForm"]
    acro[NameObject("/XFA")] = TextStringObject("<xdp:xdp/>")
    with open(path, "wb") as handle:
        writer.write(handle)
    return Path(path)


def make_encrypted(path):
    doc = fitz.open()
    doc.new_page().insert_text((72, 72), "secret")
    doc.save(str(path), encryption=fitz.PDF_ENCRYPT_AES_256,
             owner_pw="owner", user_pw="user")
    doc.close()
    return Path(path)


def make_noise_pdf(path, seed):
    random.seed(seed)
    raw = bytes(random.getrandbits(8) for _ in range(300 * 400 * 3))
    image = Image.frombytes("RGB", (300, 400), raw)
    buffer = io.BytesIO()
    image.save(buffer, format="PNG")
    doc = fitz.open()
    page = doc.new_page(width=300, height=400)
    page.insert_image(page.rect, stream=buffer.getvalue())
    doc.save(str(path))
    doc.close()
    return Path(path)


def faces_text(path):
    """Per output page: extracted words ordered left→right."""
    doc = fitz.open(str(path))
    try:
        result = []
        for page in doc:
            words = sorted(page.get_text("words"), key=lambda word: word[0])
            result.append([word[4] for word in words])
        return result
    finally:
        doc.close()


def page_count(path):
    doc = fitz.open(str(path))
    try:
        return doc.page_count
    finally:
        doc.close()


# ═══════════════════════════════════════════════════════════
print("\n═══ 1. core.forms — AcroForm filling ═══")
FORM = make_form(TMP / "form.pdf")
FORM_HASH = sha256(FORM)
FILLED = TMP / "filled.pdf"

filled = fill_pdf_form(FORM, FILLED, {"name": "Zhang San", "city": "Beijing",
                                      "agree": "on"})
check("fill succeeds", filled.get("success") is True, str(filled)[:300])
check("output file written", FILLED.is_file())
check("filled reports the text values",
      filled.get("filled", {}).get("name") == "Zhang San"
      and filled.get("filled", {}).get("city") == "Beijing")
check("checkbox maps on -> Yes", filled.get("filled", {}).get("agree") == "Yes")
check("field_count counts all form fields", filled.get("field_count") == 4,
      str(filled.get("field_count")))
check("text_visible is True for a healthy form",
      filled.get("verification", {}).get("text_visible") is True)
read_back = filled.get("verification", {}).get("fields_read_back", {})
check("pypdf read-back matches filled values",
      read_back.get("name") == "Zhang San" and read_back.get("city") == "Beijing",
      str(read_back))
check("nothing skipped when only writable fields are filled",
      filled.get("skipped") == [], str(filled.get("skipped")))

doc = fitz.open(str(FILLED))
rendered = doc[0].get_text()
doc.close()
check("PyMuPDF sees the filled text", "Zhang San" in rendered, repr(rendered))
check("read-only value was not overwritten", "fixed" in rendered)

# raw /V round-trip (checkbox states are NameObjects)
from pypdf import PdfReader  # noqa: E402

raw_fields = PdfReader(str(FILLED)).get_fields()
check("checkbox /V is /Yes after on", str(raw_fields["agree"].get("/V")) == "/Yes",
      str(raw_fields["agree"].get("/V")))

OFF_FILLED = TMP / "filled_off.pdf"
off_result = fill_pdf_form(FORM, OFF_FILLED, {"agree": "off"})
raw_off = PdfReader(str(OFF_FILLED)).get_fields()
check("checkbox off maps to /Off", str(raw_off["agree"].get("/V")) == "/Off",
      str(raw_off["agree"].get("/V")))
check("checkbox off fill succeeds", off_result.get("success") is True)

bad_check = fill_pdf_form(FORM, TMP / "bad.pdf", {"agree": "maybe"})
check("invalid checkbox value -> invalid_field_value",
      bad_check.get("code") == "invalid_field_value", str(bad_check)[:200])

unknown = fill_pdf_form(FORM, TMP / "unknown.pdf", {"nope": "x"})
check("unknown field -> unknown_fields", unknown.get("code") == "unknown_fields",
      str(unknown)[:200])
check("unknown_fields lists available fields",
      unknown.get("available_fields") == ["agree", "city", "locked", "name"],
      str(unknown.get("available_fields")))
check("unknown_fields hint mentions the available fields",
      "可用字段" in (unknown.get("hint") or ""))

readonly = fill_pdf_form(FORM, TMP / "readonly.pdf",
                         {"locked": "hacked", "name": "Alice"})
check("readonly-only value goes to skipped",
      readonly.get("skipped") == ["locked"], str(readonly.get("skipped")))
raw_locked = PdfReader(str(TMP / "readonly.pdf")).get_fields()
check("readonly value unchanged in output",
      str(raw_locked["locked"].get("/V")) == "fixed")

plain = make_pdf(TMP / "plain.pdf", ["plain page, no form"])
no_form = fill_pdf_form(plain, TMP / "n_form.pdf", {"name": "x"})
check("no AcroForm -> no_acroform", no_form.get("code") == "no_acroform",
      str(no_form)[:200])

xfa = add_xfa(FORM, TMP / "xfa.pdf")
xfa_result = fill_pdf_form(xfa, TMP / "xfa_out.pdf", {"name": "x"})
check("XFA -> unsupported_xfa", xfa_result.get("code") == "unsupported_xfa",
      str(xfa_result)[:200])
check("XFA message matches the spec",
      xfa_result.get("error") == "不支持 XFA 表单；请先用 AcroForm 工具扁平化，"
      "或让表单提供方导出 AcroForm 版本。",
      str(xfa_result.get("error")))

check("input == output rejected",
      fill_pdf_form(FORM, FORM, {"name": "x"}).get("code") == "same_input_output")
check("missing input -> not_found",
      fill_pdf_form(TMP / "missing.pdf", TMP / "x.pdf", {"name": "x"}).get("code")
      == "not_found")
check("encrypted input -> encrypted_pdf",
      fill_pdf_form(make_encrypted(TMP / "enc.pdf"), TMP / "x.pdf",
                    {"name": "x"}).get("code") == "encrypted_pdf")
check("non-mapping field_values rejected",
      fill_pdf_form(FORM, TMP / "x.pdf", ["name"]).get("code")
      == "invalid_field_values")

FLAT = TMP / "flat.pdf"
flat_result = fill_pdf_form(FORM, FLAT, {"name": "Zhang San", "agree": "on"},
                            flatten=True)
check("flatten=True succeeds", flat_result.get("success") is True,
      str(flat_result)[:300])
check("flattened output opens in PyMuPDF", page_count(FLAT) == 1)
flat_reader = PdfReader(str(FLAT))
flat_page = flat_reader.pages[0]
xobjects = flat_page.get("/Resources", {}).get("/XObject", {}) or {}
check("flatten bakes appearance XObjects into the page",
      any(str(key).startswith("/Fm_") for key in xobjects), str(list(xobjects)))
normal_reader = PdfReader(str(FILLED))
normal_xobjects = normal_reader.pages[0].get("/Resources", {}).get("/XObject", {}) or {}
check("non-flattened output has no baked XObjects",
      not any(str(key).startswith("/Fm_") for key in normal_xobjects))
check("flattened fields still readable via pypdf",
      str((flat_reader.get_fields() or {})["name"].get("/V")) == "Zhang San")

nested = TMP / "nested" / "deeper" / "out.pdf"
check("output parent directory is created",
      fill_pdf_form(FORM, nested, {"name": "Bob"}).get("success") is True
      and nested.is_file())
check("original form file is never modified", sha256(FORM) == FORM_HASH)

# ═══════════════════════════════════════════════════════════
print("\n═══ 2. core.compare — text diff ═══")
A = make_pdf(TMP / "a.pdf", ["Alpha beta gamma", "Second page same"])
B = make_pdf(TMP / "b.pdf", ["Alpha beta delta", "Second page same"])
C = make_pdf(TMP / "c.pdf", ["Alpha beta gamma", "Second page same",
                             "Third extra page"])
A_HASH = sha256(A)

text_result = compare_pdfs(A, B)
check("text compare succeeds", text_result.get("success") is True,
      str(text_result)[:300])
check("different text -> identical False", text_result.get("identical") is False)
check("mode echoed", text_result.get("mode") == "text")
summary = text_result.get("summary", {})
check("one modified page", summary.get("pages_modified") == 1, str(summary))
check("changed_pages is 1-based", text_result.get("changed_pages") == [1],
      str(text_result.get("changed_pages")))
check("words_added counted", summary.get("words_added") == 3, str(summary))
check("words_removed counted", summary.get("words_removed") == 3, str(summary))
check("no output -> report is None",
      text_result.get("report") is None
      and text_result.get("report_format") is None,
      str((text_result.get("report"), text_result.get("report_format"))))
diffs = text_result.get("differences") or []
check("differences entry for the changed page",
      len(diffs) == 1 and diffs[0].get("page") == 1
      and diffs[0].get("kind") == "changed", str(diffs)[:300])
ops = {row.get("op") for row in diffs[0].get("lines", [])} if diffs else set()
check("changed page lines carry - and + opcodes",
      {"-", "+"} <= ops, str(ops))

same_result = compare_pdfs(A, A)
check("same file -> identical True", same_result.get("identical") is True)
check("same file -> summary all zero",
      all(value == 0 for value in (same_result.get("summary") or {}).values()),
      str(same_result.get("summary")))
same_html = TMP / "same.html"
same_report = compare_pdfs(A, A, output=same_html)
check("identical input still writes a no-difference HTML report",
      same_html.is_file() and same_report.get("report_format") == "html")
same_html_text = same_html.read_text(encoding="utf-8")
check("no-difference report says the files are identical",
      "相同" in same_html_text or "无差异" in same_html_text)

added = compare_pdfs(A, C)
check("extra page -> pages_added 1",
      added.get("summary", {}).get("pages_added") == 1, str(added.get("summary")))
check("extra page -> pages_removed 0",
      added.get("summary", {}).get("pages_removed") == 0)
added_kinds = [(entry.get("kind"), entry.get("page"))
               for entry in (added.get("differences") or [])]
check("added page appears as kind=added page=3",
      ("added", 3) in added_kinds, str(added_kinds))

removed = compare_pdfs(C, A)
check("missing page -> pages_removed 1",
      removed.get("summary", {}).get("pages_removed") == 1,
      str(removed.get("summary")))
removed_kinds = [(entry.get("kind"), entry.get("page"))
                 for entry in (removed.get("differences") or [])]
check("removed page appears as kind=removed page=3",
      ("removed", 3) in removed_kinds, str(removed_kinds))

# same text, different bytes (metadata only) -> text-identical
copy = TMP / "a_copy.pdf"
doc = fitz.open(str(A))
doc.set_metadata({"title": "copy with different metadata"})
doc.save(str(copy))
doc.close()
copy_result = compare_pdfs(A, copy)
check("same text / different bytes -> identical True",
      copy_result.get("identical") is True, str(copy_result.get("summary")))
check("same text / different bytes -> summary zero",
      all(value == 0 for value in copy_result.get("summary", {}).values()))

# ── HTML report: diff marks, escaping, self-contained ──────
HTML = TMP / "diff.html"
html_result = compare_pdfs(A, B, output=HTML)
check("HTML report exists", HTML.is_file())
check("HTML report format is html", html_result.get("report_format") == "html")
check("HTML report path returned as str",
      isinstance(html_result.get("report"), str)
      and Path(html_result["report"]) == HTML)
html_text = HTML.read_text(encoding="utf-8")
check("HTML uses <del>/<ins> for text differences",
      "<del>" in html_text and "<ins>" in html_text)
check("HTML has inline CSS", "<style>" in html_text)
check("HTML is self-contained (no external URLs)",
      "http://" not in html_text and "https://" not in html_text
      and "cdn" not in html_text.lower())

script_a = make_pdf(TMP / "script_a.pdf", ["<script>alert(1)</script> first"])
script_b = make_pdf(TMP / "script_b.pdf", ["<script>alert(2)</script> second"])
SCRIPT_HTML = TMP / "script.html"
compare_pdfs(script_a, script_b, output=SCRIPT_HTML)
script_text = SCRIPT_HTML.read_text(encoding="utf-8")
check("HTML escapes PDF text (<script> -> &lt;script&gt;)",
      "&lt;script&gt;" in script_text)
check("HTML contains no raw <script> tag", "<script" not in script_text.lower())
check("HTML carries the untrusted-content warning",
      "untrusted" in script_text.lower())

# ── JSON report ────────────────────────────────────────────
JSON_OUT = TMP / "diff.json"
json_result = compare_pdfs(A, B, output=JSON_OUT)
check("JSON report exists", JSON_OUT.is_file())
check("JSON report format is json", json_result.get("report_format") == "json")
json_data = json.loads(JSON_OUT.read_text(encoding="utf-8"))
check("JSON report has summary/differences/changed_pages",
      {"summary", "differences", "changed_pages", "identical",
       "missing_text_layer", "content_warning"} <= set(json_data))
check("JSON summary matches the returned summary",
      json_data["summary"] == json_result["summary"])
check("JSON differences round-trip",
      json_data["differences"] == json_result["differences"])

zh_a = make_pdf(TMP / "zh_a.pdf", ["增值税发票 alpha 金额100"],
                fontname="china-s")
zh_b = make_pdf(TMP / "zh_b.pdf", ["增值税发票 beta 金额200"],
                fontname="china-s")
ZH_JSON = TMP / "zh.json"
compare_pdfs(zh_a, zh_b, output=ZH_JSON)
zh_text = ZH_JSON.read_text(encoding="utf-8")
check("JSON keeps Chinese unescaped (ensure_ascii=False)",
      "增值税发票" in zh_text and "\\u589e" not in zh_text)

same_json = TMP / "same.json"
compare_pdfs(A, A, output=same_json)
same_json_data = json.loads(same_json.read_text(encoding="utf-8"))
check("identical JSON report marks identical=True",
      same_json_data.get("identical") is True
      and all(value == 0 for value in same_json_data["summary"].values()))

# ── unsupported report formats ─────────────────────────────
pdf_report = compare_pdfs(A, B, output=TMP / "diff.pdf")
check(".pdf report -> unsupported_report_format",
      pdf_report.get("code") == "unsupported_report_format", str(pdf_report)[:200])
check(".pdf report hint suggests html/json",
      ".html" in (pdf_report.get("hint") or "")
      and ".json" in (pdf_report.get("hint") or ""))
txt_report = compare_pdfs(A, B, output=TMP / "diff.txt")
check("other extension -> unsupported_report_format",
      txt_report.get("code") == "unsupported_report_format")

# ── text-mode error paths ──────────────────────────────────
check("too many pages -> too_many_pages",
      compare_pdfs(C, A, max_pages=2).get("code") == "too_many_pages")
check("encrypted input -> encrypted_pdf",
      compare_pdfs(TMP / "enc.pdf", B).get("code") == "encrypted_pdf")
check("missing input -> not_found",
      compare_pdfs(TMP / "missing.pdf", B).get("code") == "not_found")
check("output == input -> same_input_output",
      compare_pdfs(A, B, output=A).get("code") == "same_input_output")
check("invalid mode -> invalid_mode",
      compare_pdfs(A, B, mode="bogus").get("code") == "invalid_mode")

# ── long page -> per-page line cap ─────────────────────────
long_a = make_multiline_pdf(
    TMP / "long_a.pdf", [f"line {index} alpha" for index in range(250)])
long_b = make_multiline_pdf(
    TMP / "long_b.pdf",
    [f"line {index} beta" if index == 120 else f"line {index} alpha"
     for index in range(250)])
long_result = compare_pdfs(long_a, long_b)
long_diff = (long_result.get("differences") or [{}])[0]
check("oversized page diff is capped at 200 lines",
      len(long_diff.get("lines", [])) == 200,
      str(len(long_diff.get("lines", []))))
check("capped page diff sets truncated=True",
      long_diff.get("truncated") is True)

# ═══════════════════════════════════════════════════════════
print("\n═══ 3. core.compare — visual diff ═══")
def make_visual_pdf(path, draw=False):
    doc = fitz.open()
    page = doc.new_page(width=595, height=842)
    page.insert_text((72, 72), "Visual page one", fontsize=14)
    if draw:
        page.draw_rect(fitz.Rect(100, 200, 300, 350), color=(0, 0, 0),
                       fill=(0, 0, 0))
    doc.save(str(path))
    doc.close()
    return Path(path)


V_BASE = make_visual_pdf(TMP / "visual_a.pdf")
V_CHANGED = make_visual_pdf(TMP / "visual_b.pdf", draw=True)

VIS_HTML = TMP / "visual.html"
visual = compare_pdfs(V_BASE, V_CHANGED, output=VIS_HTML, mode="visual")
check("visual compare succeeds", visual.get("success") is True,
      str(visual)[:300])
check("visual difference -> identical False", visual.get("identical") is False)
visual_pages = (visual.get("visual") or {}).get("pages") or []
check("visual page marked changed",
      visual_pages and visual_pages[0].get("status") == "changed",
      str(visual_pages)[:300])
check("visual changed_ratio > 0.01",
      float(visual_pages[0].get("changed_ratio") or 0) > 0.01,
      str(visual_pages[0].get("changed_ratio")))
bbox = visual_pages[0].get("bbox")
check("visual bbox is a 4-int region",
      isinstance(bbox, list) and len(bbox) == 4
      and all(isinstance(value, int) for value in bbox)
      and bbox[2] > bbox[0] and bbox[3] > bbox[1], str(bbox))
check("visual summary counts the modified page",
      visual.get("summary", {}).get("pages_modified") == 1,
      str(visual.get("summary")))
check("visual HTML report exists", VIS_HTML.is_file())
vis_html = VIS_HTML.read_text(encoding="utf-8")
check("visual HTML inlines a base64 thumbnail",
      "data:image/png;base64," in vis_html)
check("visual HTML embeds <img> tags", "<img" in vis_html)
check("visual HTML is self-contained (no external URLs)",
      "http://" not in vis_html and "https://" not in vis_html)

visual_same = compare_pdfs(V_BASE, V_BASE, mode="visual")
check("visual compare of the same file -> identical True",
      visual_same.get("identical") is True)
doc = fitz.open(str(V_BASE))
doc.set_metadata({"title": "metadata only change"})
doc.save(str(TMP / "visual_copy.pdf"))
doc.close()
visual_copy = compare_pdfs(V_BASE, TMP / "visual_copy.pdf", mode="visual")
check("visual identical despite different bytes", visual_copy.get("identical") is True,
      str(visual_copy.get("visual", {}) or {})[:200])

doc = fitz.open()
page = doc.new_page(width=612, height=792)
page.insert_text((72, 72), "Visual page one", fontsize=14)
doc.save(str(TMP / "visual_letter.pdf"))
doc.close()
size_result = compare_pdfs(V_BASE, TMP / "visual_letter.pdf", mode="visual")
size_pages = (size_result.get("visual") or {}).get("pages") or []
check("different page size -> size_mismatch",
      size_pages and size_pages[0].get("status") == "size_mismatch",
      str(size_pages)[:300])
check("size mismatch counts as modified page",
      size_result.get("summary", {}).get("pages_modified") == 1)
check("size mismatch -> identical False", size_result.get("identical") is False)

added_visual = compare_pdfs(A, C, mode="visual")
check("visual page-count difference -> pages_added 1",
      added_visual.get("summary", {}).get("pages_added") == 1,
      str(added_visual.get("summary")))
check("visual page-count difference -> identical False",
      added_visual.get("identical") is False)

D_HIGH = compare_pdfs(V_BASE, V_CHANGED, mode="visual", dpi=500)
check("dpi above range clamps to 200",
      (D_HIGH.get("visual") or {}).get("dpi") == 200)
D_LOW = compare_pdfs(V_BASE, V_CHANGED, mode="visual", dpi=10)
check("dpi below range clamps to 72", (D_LOW.get("visual") or {}).get("dpi") == 72)
check("invalid dpi -> invalid_parameter",
      compare_pdfs(V_BASE, V_CHANGED, mode="visual", dpi="abc").get("code")
      == "invalid_parameter")

BOTH_HTML = TMP / "both.html"
both = compare_pdfs(V_BASE, V_CHANGED, output=BOTH_HTML, mode="both")
check("both mode combines text and visual evidence",
      both.get("identical") is False
      and (both.get("visual") or {}).get("pages"), str(both)[:300])
both_html = BOTH_HTML.read_text(encoding="utf-8")
check("both-mode HTML includes the visual thumbnail",
      "data:image/png;base64," in both_html
      and "视觉差异" in both_html)

# noisy scan-like pages: thumbnails > 200 KB must spill to sibling files
noise_a = make_noise_pdf(TMP / "noise_a.pdf", seed=1)
noise_b = make_noise_pdf(TMP / "noise_b.pdf", seed=2)
NOISE_HTML = TMP / "noise.html"
compare_pdfs(noise_a, noise_b, output=NOISE_HTML, mode="visual", dpi=72)
external = sorted(path.name for path in TMP.glob("noise_p*.png"))
check("oversized thumbnails are written as sibling PNG files",
      len(external) >= 2, str(external))
check("HTML references the external thumbnail by relative path",
      NOISE_HTML.is_file()
      and f'src="{external[0]}"' in NOISE_HTML.read_text(encoding="utf-8")
      if external else False)

# missing text layer must never be reported as "no differences"
blank_a = TMP / "blank_a.pdf"
blank_b = TMP / "blank_b.pdf"
for blank in (blank_a, blank_b):
    doc = fitz.open()
    doc.new_page()
    doc.new_page()
    doc.save(str(blank))
    doc.close()
missing = compare_pdfs(blank_a, blank_b)
check("no text layer -> missing_text_layer True",
      missing.get("missing_text_layer") is True)
check("no text layer -> not reported identical",
      missing.get("identical") is False)
check("no text layer -> warning explains the scan case",
      bool(missing.get("warnings"))
      and any("文字层" in warning or "扫描" in warning
              for warning in missing.get("warnings")),
      str(missing.get("warnings")))

check("compare never modifies the original", sha256(A) == A_HASH)

# ═══════════════════════════════════════════════════════════
print("\n═══ 4. core.impose — n-up / booklet ═══")
EIGHT = make_pdf(TMP / "eight.pdf", [f"PAGE{i}" for i in range(1, 9)])
EIGHT_HASH = sha256(EIGHT)

BOOK = TMP / "booklet.pdf"
book = impose_pdf(EIGHT, BOOK, layout="booklet")
check("booklet succeeds", book.get("success") is True, str(book)[:300])
check("booklet layout echoed", book.get("layout") == "booklet")
check("booklet 8 pages -> 2 sheets", book.get("sheets") == 2)
check("booklet 8 pages -> 4 sides", book.get("sides") == 4)
check("booklet 8 pages -> no blank padding", book.get("blank_pages") == 0)
check("booklet output has 4 pages", page_count(BOOK) == 4)
check("booklet face order is [8,1],[2,7],[6,3],[4,5]",
      faces_text(BOOK) == [["PAGE8", "PAGE1"], ["PAGE2", "PAGE7"],
                           ["PAGE6", "PAGE3"], ["PAGE4", "PAGE5"]],
      str(faces_text(BOOK)))
doc = fitz.open(str(BOOK))
book_rect = doc[0].rect
doc.close()
check("booklet uses landscape paper",
      book_rect.width > book_rect.height
      and abs(book_rect.width - 841.89) < 0.5
      and abs(book_rect.height - 595.28) < 0.5, str(book_rect))

TEN = make_pdf(TMP / "ten.pdf", [f"PAGE{i}" for i in range(1, 11)])
TEN_BOOK = TMP / "ten_booklet.pdf"
ten = impose_pdf(TEN, TEN_BOOK, layout="booklet")
check("10 pages -> padded to 12 (blank_pages 2)", ten.get("blank_pages") == 2,
      str(ten))
check("10 pages -> 3 sheets / 6 sides",
      ten.get("sheets") == 3 and ten.get("sides") == 6, str(ten))
check("10-page booklet output has 6 pages", page_count(TEN_BOOK) == 6)
check("10-page booklet leaves padded cells blank",
      faces_text(TEN_BOOK) == [["PAGE1"], ["PAGE2"], ["PAGE10", "PAGE3"],
                               ["PAGE4", "PAGE9"], ["PAGE8", "PAGE5"],
                               ["PAGE6", "PAGE7"]],
      str(faces_text(TEN_BOOK)))

FOUR = make_pdf(TMP / "four.pdf", [f"PAGE{i}" for i in range(1, 5)])
FOUR_BOOK = TMP / "four_booklet.pdf"
four = impose_pdf(FOUR, FOUR_BOOK, layout="booklet")
check("4 pages -> no padding", four.get("blank_pages") == 0, str(four))
check("4-page booklet order [4,1],[2,3]",
      faces_text(FOUR_BOOK) == [["PAGE4", "PAGE1"], ["PAGE2", "PAGE3"]],
      str(faces_text(FOUR_BOOK)))

NUP2 = TMP / "nup_2x1.pdf"
nup2 = impose_pdf(EIGHT, NUP2, layout="2x1")
check("2x1 8 pages -> 4 sheets", nup2.get("sheets") == 4, str(nup2))
check("2x1 sides == sheets", nup2.get("sides") == nup2.get("sheets"))
check("2x1 blank_pages is 0", nup2.get("blank_pages") == 0)
check("2x1 output has ceil(8/2)=4 pages", page_count(NUP2) == 4)
check("2x1 first sheet holds pages 1-2",
      faces_text(NUP2)[0] == ["PAGE1", "PAGE2"], str(faces_text(NUP2)[0]))

NUP4 = TMP / "nup_2x2.pdf"
nup4 = impose_pdf(TEN, NUP4, layout="2x2")
check("2x2 10 pages -> 3 sheets", nup4.get("sheets") == 3, str(nup4))
check("2x2 output has ceil(10/4)=3 pages", page_count(NUP4) == 3)
check("2x2 first sheet holds 4 pages", len(faces_text(NUP4)[0]) == 4,
      str(faces_text(NUP4)[0]))

per_sheet = impose_pdf(EIGHT, TMP / "per_sheet.pdf", layout=None, per_sheet=4)
check("layout=None + per_sheet=4 -> 2x2",
      per_sheet.get("layout") == "2x2"
      and per_sheet.get("sheets") == 2, str(per_sheet))

A3 = TMP / "a3.pdf"
impose_pdf(EIGHT, A3, layout="2x1", paper="a3")
doc = fitz.open(str(A3))
a3_rect = doc[0].rect
doc.close()
check("paper=a3 page size honoured",
      abs(a3_rect.width - 841.89) < 0.5 and abs(a3_rect.height - 1190.55) < 0.5,
      str(a3_rect))
LETTER = TMP / "letter.pdf"
impose_pdf(EIGHT, LETTER, layout="2x1", paper="letter")
doc = fitz.open(str(LETTER))
letter_rect = doc[0].rect
doc.close()
check("paper=letter page size honoured",
      abs(letter_rect.width - 612.0) < 0.5
      and abs(letter_rect.height - 792.0) < 0.5, str(letter_rect))

MARGIN = TMP / "margin.pdf"
impose_pdf(EIGHT, MARGIN, layout="2x1", margin=100)
doc = fitz.open(str(MARGIN))
margin_words = doc[0].get_text("words")
doc.close()
check("margin parameter moves content inward",
      bool(margin_words) and margin_words[0][0] > 100,
      str(margin_words[0][:2] if margin_words else None))

check("invalid layout rejected",
      impose_pdf(EIGHT, TMP / "x.pdf", layout="3x5").get("code")
      == "invalid_layout")
check("invalid paper rejected",
      impose_pdf(EIGHT, TMP / "x.pdf", paper="legal").get("code")
      == "invalid_paper")
check("impose input == output rejected",
      impose_pdf(EIGHT, EIGHT, layout="2x1").get("code") == "same_input_output")
check("impose missing input -> not_found",
      impose_pdf(TMP / "missing.pdf", TMP / "x.pdf").get("code") == "not_found")
check("impose encrypted input -> encrypted_pdf",
      impose_pdf(TMP / "enc.pdf", TMP / "x.pdf").get("code") == "encrypted_pdf")
nested_impose = TMP / "nested" / "imp" / "out.pdf"
check("impose creates the output directory",
      impose_pdf(EIGHT, nested_impose, layout="2x1").get("success") is True
      and nested_impose.is_file())
check("impose never modifies the original", sha256(EIGHT) == EIGHT_HASH)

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
