"""Secure-edit regression suite — redaction, visual signatures, PAdES, verification.

Run:  .venv/bin/python tests/test_secure_edit.py
Exit code 0 = all green.  No Qt, no display, no network required.
"""

import datetime
import hashlib
import logging
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).parent.parent
sys.path.insert(0, str(ROOT))

import fitz  # noqa: E402
from PIL import Image  # noqa: E402

from core.coords import normalized_bbox, normalized_rect, rect_to_normalized  # noqa: E402
from core.security import (  # noqa: E402
    MAX_IMAGE_BYTES,
    create_self_signed_pfx,
    redact_pdf,
    sign_pdf_certificate,
    sign_pdf_visual,
    verify_pdf_signature,
)

# pyhanko warns loudly (logging last-resort traceback) on wrong passwords and
# non-trusted chains.  Those are expected results in this suite.
logging.getLogger("pyhanko").setLevel(logging.CRITICAL)
logging.getLogger("pyhanko_certvalidator").setLevel(logging.CRITICAL)

RESULTS = []


def check(name, condition, detail=""):
    RESULTS.append((name, bool(condition), detail))
    mark = "✅" if condition else "❌"
    print(f"  {mark} {name}" + (f"  — {detail}" if detail and not condition else ""))


TMP = Path(tempfile.mkdtemp(prefix="pdfeverything_secure_"))


def sha256(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def make_pdf(path, lines=("Hello PDFeverything",), pages=1, rotation=0,
             width=400, height=600, line_gap=24):
    doc = fitz.open()
    for _ in range(pages):
        page = doc.new_page(width=width, height=height)
        if rotation:
            page.set_rotation(rotation)
        for i, line in enumerate(lines):
            page.insert_text((72, 72 + i * line_gap), line, fontsize=14)
    doc.save(path)
    doc.close()
    return path


def expect_error(name, fn, code):
    """Call ``fn``; assert it returns the shared error dict with ``code``."""
    try:
        result = fn()
    except Exception as exc:  # noqa: BLE001 - tests assert the dict contract
        check(name, False, f"raised {type(exc).__name__}: {exc}")
        return None
    ok = result.get("success") is False and result.get("code") == code
    check(name, ok, f"code={result.get('code')!r} result={str(result)[:180]}")
    return result


def rects_close(a, b, tol=1.0):
    return all(abs(float(x) - float(y)) <= tol for x, y in zip(a, b))


def mixed_pixel(px):
    """True when px is a semi-transparent red over white, not pure red/black."""
    r, g, b = px[0], px[1], px[2]
    return r > 200 and 60 <= g <= 200 and abs(g - b) <= 3


# ═══════════════════════════════════════════════════════════
print("\n═══ 1. Redaction — input validation ═══")

SRC = make_pdf(TMP / "src.pdf",
               lines=("Hello PDFeverything", "SECRET-TOKEN-12345 appears here"),
               pages=1, line_gap=48)
SRC_HASH = sha256(SRC)
REDACTED = TMP / "redacted.pdf"
# covers only the second text line (baseline y=120), not "Hello PDFeverything"
TOKEN_REGION = [0.05, 0.17, 0.95, 0.23]

expect_error("missing input -> not_found",
             lambda: redact_pdf(TMP / "nope.pdf", REDACTED,
                                {"1": [[0.1, 0.1, 0.5, 0.2]]}), "not_found")
expect_error("input == output -> same_input_output",
             lambda: redact_pdf(SRC, SRC, {"1": [[0.1, 0.1, 0.5, 0.2]]}),
             "same_input_output")
expect_error("empty page_regions -> invalid_page_regions",
             lambda: redact_pdf(SRC, REDACTED, {}), "invalid_page_regions")
expect_error("non-dict page_regions -> invalid_page_regions",
             lambda: redact_pdf(SRC, REDACTED, ["not", "a", "dict"]),
             "invalid_page_regions")

_out_of_range = [
    redact_pdf(SRC, REDACTED, {"0": [[0.1, 0.1, 0.5, 0.2]]}),
    redact_pdf(SRC, REDACTED, {"99": [[0.1, 0.1, 0.5, 0.2]]}),
]
check("page out of range -> invalid_page",
      all(r.get("code") == "invalid_page" for r in _out_of_range),
      str([r.get("code") for r in _out_of_range]))

_bad_coords = [
    redact_pdf(SRC, REDACTED, {"1": [[0.9, 0.1, 1.5, 0.2]]}),   # outside 0–1
    redact_pdf(SRC, REDACTED, {"1": [[0.5, 0.5, 0.1, 0.2]]}),   # inverted
    redact_pdf(SRC, REDACTED, {"1": [[0.1, 0.2]]}),             # wrong length
]
check("bad coordinates -> invalid_coordinates",
      all(r.get("code") == "invalid_coordinates" for r in _bad_coords),
      str([r.get("code") for r in _bad_coords]))

ENCRYPTED = TMP / "encrypted.pdf"
_enc = fitz.open()
_enc.new_page().insert_text((72, 72), "secret", fontsize=12)
_enc.save(ENCRYPTED, encryption=fitz.PDF_ENCRYPT_AES_256,
          owner_pw="owner", user_pw="user")
_enc.close()
expect_error("encrypted PDF -> encrypted_pdf",
             lambda: redact_pdf(ENCRYPTED, REDACTED,
                                {"1": [[0.1, 0.1, 0.5, 0.2]]}), "encrypted_pdf")

# ═══════════════════════════════════════════════════════════
print("\n═══ 2. Redaction — text really removed ═══")

result = redact_pdf(SRC, REDACTED, {"1": [TOKEN_REGION]},
                    verify_strings=["SECRET-TOKEN-12345"])
check("redact succeeds with expected counters",
      result.get("success") is True
      and result.get("pages_redacted") == [1]
      and result.get("regions") == 1
      and result.get("text_removed") is True,
      str({k: result.get(k) for k in ("success", "pages_redacted", "regions",
                                      "text_removed")}))
check("original file untouched",
      sha256(SRC) == SRC_HASH and result.get("bytes_before") > 0,
      sha256(SRC))

_out = fitz.open(REDACTED)
_page = _out[0]
_out_text = _page.get_text()
check("secret string gone from page text",
      "SECRET-TOKEN-12345" not in _out_text
      and not _page.search_for("SECRET-TOKEN-12345"),
      repr(_out_text))
check("redacted region extracts no text",
      _page.get_text("text", clip=normalized_bbox(_page, TOKEN_REGION)).strip() == "")
check("unrelated text kept on the page", "Hello PDFeverything" in _out_text,
      repr(_out_text))
check("verification reports zero regions with text",
      result["verification"]["regions_checked"] == 1
      and result["verification"]["regions_with_text"] == 0,
      str(result["verification"]))
check("irreversibility caveat present", "不可逆" in (result.get("caveat") or "")
      or "irreversible" in (result.get("caveat") or "").lower(),
      repr(result.get("caveat")))
_out.close()

# Both str and int page keys are accepted; every page/region is verified.
TWO = make_pdf(TMP / "two_pages.pdf", lines=("SECRET-TOKEN-12345",), pages=2)
_result_mixed = redact_pdf(
    TWO, TMP / "two_redacted.pdf",
    {"1": [[0.05, 0.05, 0.95, 0.2]], 2: [[0.05, 0.05, 0.95, 0.2]]},
    verify_strings=["SECRET-TOKEN-12345"])
check("mixed str/int page keys + two regions verified",
      _result_mixed.get("success") is True
      and _result_mixed.get("pages_redacted") == [1, 2]
      and _result_mixed["verification"]["regions_checked"] == 2
      and _result_mixed["verification"]["string_hits"] == 0,
      str(_result_mixed.get("verification")))

_no_verify = redact_pdf(SRC, TMP / "no_verify.pdf", {"1": [TOKEN_REGION]},
                        verify=False)
check("verify=False leaves text_removed unset",
      _no_verify.get("success") is True and _no_verify.get("text_removed") is None,
      str({k: _no_verify.get(k) for k in ("success", "text_removed")}))

# ═══════════════════════════════════════════════════════════
print("\n═══ 3. Redaction — /Rotate 0/90/180/270 ═══")

for rot in (0, 90, 180, 270):
    rot_src = TMP / f"rot{rot}.pdf"
    _doc = fitz.open()
    _page = _doc.new_page(width=400, height=600)
    _page.set_rotation(rot)
    _page.insert_text((72, 200), "SECRET-TOKEN-12345", fontsize=14)
    _page.insert_text((72, 400), "KEEP-ME", fontsize=14)
    _doc.save(rot_src)
    _doc.close()
    rot_out = TMP / f"rot{rot}_out.pdf"
    _doc = fitz.open(rot_src)
    _hit = _doc[0].search_for("SECRET-TOKEN-12345")[0]
    _norm = rect_to_normalized(_doc[0], _hit)
    _doc.close()
    # pad slightly so the whole text run is covered
    norm = [max(0.0, _norm[0] - 0.03), max(0.0, _norm[1] - 0.02),
            min(1.0, _norm[2] + 0.03), min(1.0, _norm[3] + 0.02)]
    rot_result = redact_pdf(rot_src, rot_out, {"1": [norm]})
    _doc = fitz.open(rot_out)
    page = _doc[0]
    text = page.get_text()
    check(f"rotate {rot}°: secret text removed",
          rot_result.get("success") is True
          and "SECRET-TOKEN-12345" not in text,
          repr(text))
    expected = normalized_bbox(page, norm)
    black_rects = [d["rect"] for d in page.get_drawings()
                   if tuple(round(v, 3) for v in (d.get("fill") or ())) == (0.0, 0.0, 0.0)]
    check(f"rotate {rot}°: blackout at the requested rect",
          bool(black_rects) and rects_close(black_rects[0], expected),
          f"expected={expected} drawings={black_rects[:1]}")
    _doc.close()

# ═══════════════════════════════════════════════════════════
print("\n═══ 4. Redaction — image pixels and blackout flag ═══")

IMG_SRC = TMP / "image.pdf"
_red = Image.new("RGB", (200, 100), (255, 0, 0))
_red.save(TMP / "red_square.png")
_doc = fitz.open()
_page = _doc.new_page(width=400, height=600)
_page.insert_image(fitz.Rect(100, 100, 300, 200), filename=str(TMP / "red_square.png"))
_doc.save(IMG_SRC)
_doc.close()

IMG_OUT = TMP / "image_redacted.pdf"
img_result = redact_pdf(IMG_SRC, IMG_OUT, {"1": [[0.2, 0.15, 0.8, 0.35]]})
_doc = fitz.open(IMG_OUT)
_page = _doc[0]
_pix = _page.get_pixmap(dpi=72)
check("image pixels removed from redacted area",
      _doc[0].get_images() == [] and _pix.pixel(200, 150) == (0, 0, 0)
      and _pix.pixel(350, 500) == (255, 255, 255),
      f"images={_page.get_images()} center={_pix.pixel(200, 150)} "
      f"outside={_pix.pixel(350, 500)}")
check("image redaction still verifies clean",
      img_result.get("success") is True
      and img_result["verification"]["regions_with_text"] == 0,
      str(img_result.get("verification")))
_doc.close()

NOFILL_OUT = TMP / "no_fill.pdf"
nofill = redact_pdf(SRC, NOFILL_OUT, {"1": [TOKEN_REGION]},
                    blackout=False)
_doc = fitz.open(NOFILL_OUT)
check("blackout=False removes text without black fill",
      nofill.get("success") is True
      and "SECRET-TOKEN-12345" not in _doc[0].get_text()
      and _doc[0].get_drawings() == [],
      f"drawings={_doc[0].get_drawings()}")
_doc.close()

# ═══════════════════════════════════════════════════════════
print("\n═══ 5. Redaction — verify_strings counting ═══")

_strings_one = redact_pdf(TWO, TMP / "strings_one.pdf",
                          {"1": [[0.05, 0.05, 0.95, 0.2]]},
                          verify_strings=["SECRET-TOKEN-12345"])
check("remaining occurrence counted outside redacted region",
      _strings_one["verification"]["string_hits"] == 1
      and _strings_one["verification"]["string_hits_outside_region"] == 1,
      str(_strings_one["verification"]))
check("nothing reported after redacting every page",
      _result_mixed["verification"]["string_hits"] == 0,
      str(_result_mixed["verification"]))
_no_verify_strings = redact_pdf(TWO, TMP / "no_verify_strings.pdf",
                                {"1": [[0.05, 0.05, 0.95, 0.2]]},
                                verify=False,
                                verify_strings=["SECRET-TOKEN-12345"])
check("verify_strings works with verify=False (counts only)",
      _no_verify_strings.get("success") is True
      and _no_verify_strings["verification"]["string_hits"] == 1,
      str(_no_verify_strings["verification"]))

# ═══════════════════════════════════════════════════════════
print("\n═══ 6. Visual signature ═══")

VSIG_SRC = make_pdf(TMP / "vsig_base.pdf", lines=("UNDER-TEXT-UNDER",))
VSIG_HASH = sha256(VSIG_SRC)
SIG_PNG = TMP / "signature.png"
Image.new("RGBA", (600, 200), (255, 0, 0, 128)).save(SIG_PNG)

VSIG_OUT = TMP / "visual_signed.pdf"
vsig = sign_pdf_visual(VSIG_SRC, VSIG_OUT, 1, SIG_PNG,
                       0.5, 0.5, 0.4, 0.2, keep_proportion=False)
placed = vsig.get("placed_bbox_points") or []
check("visual signature inserted at requested rect",
      vsig.get("success") is True
      and vsig.get("page") == 1
      and len(placed) == 4
      and VSIG_OUT.is_file(),
      str(vsig)[:200])
check("visual signature carries the no-identity caveat",
      vsig.get("caveat") == "Visual signature only; it carries no cryptographic identity.",
      repr(vsig.get("caveat")))
check("image metadata (size + alpha) reported",
      vsig.get("image") == {"width": 600, "height": 200, "has_alpha": True},
      str(vsig.get("image")))
check("visual signature leaves the input untouched", sha256(VSIG_SRC) == VSIG_HASH)

_doc = fitz.open(VSIG_OUT)
_page = _doc[0]
_expected = normalized_rect(_page, 0.5, 0.5, 0.4, 0.2)
check("rotate 0°: placed bbox round-trips (<1 pt)",
      rects_close(placed, _expected), f"placed={placed} expected={_expected}")
_pix = _page.get_pixmap(dpi=72)
center = _pix.pixel(280, 360)
check("rotate 0°: semi-transparent pixels blend (not pure red/black)",
      mixed_pixel(center), f"pixel={center}")
_doc.close()

VSIG_ROT90 = make_pdf(TMP / "vsig_rot90.pdf", lines=("UNDER-TEXT-UNDER",),
                      rotation=90)
VSIG_ROT90_OUT = TMP / "visual_signed_rot90.pdf"
vsig90 = sign_pdf_visual(VSIG_ROT90, VSIG_ROT90_OUT, 1, SIG_PNG,
                         0.5, 0.5, 0.4, 0.2, keep_proportion=False)
_doc = fitz.open(VSIG_ROT90_OUT)
_page = _doc[0]
_expected = normalized_rect(_page, 0.5, 0.5, 0.4, 0.2)
check("rotate 90°: placed bbox round-trips (<1 pt)",
      vsig90.get("success") is True
      and rects_close(vsig90["placed_bbox_points"], _expected),
      f"placed={vsig90.get('placed_bbox_points')} expected={_expected}")
_pix = _page.get_pixmap(dpi=72)
center = _pix.pixel(420, 240)
check("rotate 90°: pixels blend at the displayed center",
      mixed_pixel(center), f"pixel={center}")
_doc.close()

# keep_proportion=True, image aspect (3:1) matches the requested frame.
KP_OUT = TMP / "visual_keep_proportion.pdf"
kp = sign_pdf_visual(VSIG_SRC, KP_OUT, 1, SIG_PNG, 0.5, 0.5, 0.4,
                     0.4 * 400 / 3.0 / 600, keep_proportion=True)
_doc = fitz.open(KP_OUT)
_expected = normalized_rect(_doc[0], 0.5, 0.5, 0.4, 0.4 * 400 / 3.0 / 600)
check("keep_proportion=True fits the matching frame exactly",
      kp.get("success") is True
      and rects_close(kp["placed_bbox_points"], _expected),
      f"placed={kp.get('placed_bbox_points')} expected={_expected}")
_doc.close()

KP_MISMATCH_OUT = TMP / "visual_keep_proportion_mismatch.pdf"
kpm = sign_pdf_visual(VSIG_SRC, KP_MISMATCH_OUT, 1, SIG_PNG,
                      0.25, 0.3, 0.4, 0.2, keep_proportion=True)
_doc = fitz.open(KP_MISMATCH_OUT)
_req = normalized_rect(_doc[0], 0.25, 0.3, 0.4, 0.2)
_got = fitz.Rect(kpm.get("placed_bbox_points") or [0, 0, 0, 0])
check("keep_proportion=True shrinks + centers inside the frame",
      _req.contains(_got)
      and abs((_req.y0 + _req.y1) / 2 - (_got.y0 + _got.y1) / 2) < 0.5
      and abs(_got.width / _got.height - 3.0) < 0.05,
      f"requested={_req} placed={_got}")
_doc.close()

# A fully transparent PNG must not paint anything and must not hide text.
CLEAR_PNG = TMP / "transparent.png"
Image.new("RGBA", (200, 100), (0, 0, 0, 0)).save(CLEAR_PNG)
CLEAR_OUT = TMP / "transparent_stamp.pdf"
clear = sign_pdf_visual(VSIG_SRC, CLEAR_OUT, 1, CLEAR_PNG, 0.1, 0.1, 0.5, 0.3)
_doc = fitz.open(CLEAR_OUT)
_page = _doc[0]
_pix = _page.get_pixmap(dpi=72)
check("fully transparent area stays transparent and keeps text visible",
      clear.get("success") is True
      and "UNDER-TEXT-UNDER" in _page.get_text()
      and _pix.pixel(140, 150) == (255, 255, 255),
      f"text={_page.get_text()!r} pixel={_pix.pixel(140, 150)}")
_doc.close()

expect_error("visual signature: missing image -> not_found",
             lambda: sign_pdf_visual(VSIG_SRC, TMP / "v1.pdf", 1,
                                     TMP / "missing.png", 0.1, 0.1, 0.2, 0.2),
             "not_found")
expect_error("visual signature: bad coords -> invalid_coordinates",
             lambda: sign_pdf_visual(VSIG_SRC, TMP / "v2.pdf", 1, SIG_PNG,
                                     0.9, 0.1, 0.2, 0.2),
             "invalid_coordinates")
expect_error("visual signature: page out of range -> invalid_page",
             lambda: sign_pdf_visual(VSIG_SRC, TMP / "v3.pdf", 9, SIG_PNG,
                                     0.1, 0.1, 0.2, 0.2),
             "invalid_page")

BIG_IMAGE = TMP / "too_big.png"
BIG_IMAGE.write_bytes(b"\0" * (MAX_IMAGE_BYTES + 1))
expect_error("visual signature: image >10 MB -> image_too_large",
             lambda: sign_pdf_visual(VSIG_SRC, TMP / "v4.pdf", 1, BIG_IMAGE,
                                     0.1, 0.1, 0.2, 0.2),
             "image_too_large")
BIG_IMAGE.unlink()

SIG_JPEG = TMP / "signature.jpg"
Image.new("RGB", (100, 50), (255, 0, 0)).save(SIG_JPEG, "JPEG")
jpeg = sign_pdf_visual(VSIG_SRC, TMP / "jpeg_signed.pdf", 1, SIG_JPEG,
                       0.1, 0.1, 0.2, 0.1)
check("JPEG signature reports has_alpha=False",
      jpeg.get("success") is True and jpeg["image"]["has_alpha"] is False,
      str(jpeg.get("image")))

# ═══════════════════════════════════════════════════════════
print("\n═══ 7. Self-signed PFX ═══")

PFX = TMP / "test_cert.pfx"
PASSWORD = "corr3ct-horse-battery"
pfx_result = create_self_signed_pfx(PFX, PASSWORD)
PEM = Path(pfx_result.get("pem_path") or "")
check("PFX and PEM files created",
      pfx_result.get("success") is True and PFX.is_file() and PEM.is_file()
      and "PDFeverything Self-Signed" in (pfx_result.get("subject") or ""),
      str(pfx_result)[:220])
_not_after = datetime.datetime.fromisoformat(pfx_result.get("not_valid_after"))
check("certificate metadata is sensible",
      bool(pfx_result.get("serial"))
      and _not_after > datetime.datetime.now(datetime.timezone.utc)
      and PEM.read_text().startswith("-----BEGIN CERTIFICATE-----"),
      str(pfx_result.get("not_valid_after")))

from pyhanko.sign import signers  # noqa: E402

check("wrong PFX password loads as None (pyhanko contract)",
      signers.SimpleSigner.load_pkcs12(str(PFX), passphrase=b"definitely-wrong")
      is None)

# ═══════════════════════════════════════════════════════════
print("\n═══ 8. PAdES signing + verification ═══")

SIGNED = TMP / "signed.pdf"
signed = sign_pdf_certificate(SRC, SIGNED, PFX, PASSWORD,
                              reason="unit test", location="Shanghai")
check("PAdES signing succeeds: invisible field + /ETSI.CAdES.detached",
      signed.get("success") is True
      and signed.get("field_name") == "Signature1"
      and signed.get("subfilter") == "ETSI.CAdES.detached"
      and "PDFeverything" in (signed.get("signer") or "")
      and datetime.datetime.fromisoformat(signed["signed_at"])
      and signed.get("bytes") == SIGNED.stat().st_size
      and b"/ETSI.CAdES.detached" in SIGNED.read_bytes()
      and signed.get("signature_count_before") == 0
      and sha256(SRC) == SRC_HASH,
      str(signed)[:240])

verified = verify_pdf_signature(SIGNED, ca_file=str(PEM))
check("verify with ca_file finds the signature",
      verified.get("success") is True and verified.get("signed") is True
      and len(verified.get("signatures") or []) == 1,
      str(verified)[:200])
sig = (verified.get("signatures") or [{}])[0]
check("ca_file trust: intact/valid/trusted/bottom_line all True",
      sig.get("intact") is True and sig.get("valid") is True
      and sig.get("trusted") is True and sig.get("bottom_line") is True,
      str({k: sig.get(k) for k in ("intact", "valid", "trusted", "bottom_line")}))
check("ca_file trust: coverage ENTIRE_FILE, no post-signing changes",
      sig.get("coverage") == "ENTIRE_FILE"
      and sig.get("modified_after_signing") is False
      and sig.get("docmdp_ok") is True
      and sig.get("modification_level") == "NONE",
      str({k: sig.get(k) for k in ("coverage", "modified_after_signing",
                                   "docmdp_ok", "modification_level")}))
check("ca_file trust: PAdES subfilter, sha256, self-signed anchor",
      sig.get("subfilter") == "ETSI.CAdES.detached"
      and sig.get("digest_algorithm") == "sha256"
      and sig.get("self_signed") is True
      and sig.get("trust_anchor") == "ca_file"
      and sig.get("revocation_checked") is False,
      str({k: sig.get(k) for k in ("subfilter", "digest_algorithm",
                                   "self_signed", "trust_anchor")}))

unrooted = verify_pdf_signature(SIGNED)
sig_unrooted = (unrooted.get("signatures") or [{}])[0]
check("no trust root: trusted=False and bottom_line=False",
      sig_unrooted.get("trusted") is False
      and sig_unrooted.get("bottom_line") is False
      and sig_unrooted.get("trust_anchor") is None,
      str({k: sig_unrooted.get(k) for k in ("trusted", "bottom_line",
                                            "trust_anchor", "errors")}))

self_trusted = verify_pdf_signature(SIGNED, trust_self_signed=True)
sig_self = (self_trusted.get("signatures") or [{}])[0]
check("trust_self_signed=True: trusted and bottom_line True",
      sig_self.get("trusted") is True
      and sig_self.get("bottom_line") is True
      and sig_self.get("trust_anchor") == "self_signed",
      str({k: sig_self.get(k) for k in ("trusted", "bottom_line", "trust_anchor")}))

_wrong = sign_pdf_certificate(SRC, TMP / "wrong.pdf", PFX, "WRONG-pass-XYZ")
check("wrong password -> invalid_certificate, password never echoed",
      _wrong.get("success") is False
      and _wrong.get("code") == "invalid_certificate"
      and "WRONG-pass-XYZ" not in str(_wrong)
      and not (TMP / "wrong.pdf").exists(),
      str(_wrong)[:160])
expect_error("missing PFX -> certificate_required",
             lambda: sign_pdf_certificate(SRC, TMP / "nopfx.pdf",
                                          TMP / "missing.pfx", PASSWORD),
             "certificate_required")
_enc_sign = sign_pdf_certificate(ENCRYPTED, TMP / "enc_signed.pdf",
                                 PFX, PASSWORD)
_enc_verify = verify_pdf_signature(ENCRYPTED)
check("encrypted PDF rejected by signing and verification",
      _enc_sign.get("code") == "encrypted_pdf"
      and _enc_verify.get("code") == "encrypted_pdf",
      str({k: _enc_sign.get(k) for k in ("code",)}) + str({k: _enc_verify.get(k)
                                                           for k in ("code",)}))

unsigned = verify_pdf_signature(SRC)
check("unsigned PDF: signed=False with no signatures",
      unsigned.get("success") is True and unsigned.get("signed") is False
      and unsigned.get("signatures") == [],
      str(unsigned)[:160])

# Tamper: append an incremental update after signing (original bytes kept).
TAMPERED = TMP / "tampered.pdf"
shutil.copy(SIGNED, TAMPERED)
_doc = fitz.open(TAMPERED)
_doc[0].insert_text((60, 300), "TAMPERED AFTER SIGNING", fontsize=14)
_doc.saveIncr()
_doc.close()
tampered = verify_pdf_signature(TAMPERED, ca_file=str(PEM))
sig_t = (tampered.get("signatures") or [{}])[0]
check("tampered PDF: bottom_line=False, modified_after_signing=True",
      sig_t.get("bottom_line") is False
      and sig_t.get("modified_after_signing") is True,
      str({k: sig_t.get(k) for k in ("intact", "valid", "trusted", "bottom_line",
                                     "coverage", "docmdp_ok",
                                     "modified_after_signing")}))
check("tampered PDF: coverage ENTIRE_REVISION, docmdp_ok False",
      sig_t.get("coverage") == "ENTIRE_REVISION"
      and sig_t.get("docmdp_ok") is False
      and sig_t.get("intact") is True,
      str({k: sig_t.get(k) for k in ("coverage", "docmdp_ok", "intact",
                                     "modification_level")}))
# ═══════════════════════════════════════════════════════════
print("\n═══ 9. Import weight (GUI startup must stay fast) ═══")

_probe = subprocess.run(
    [sys.executable, "-c",
     "import sys; import core.security; "
     "print(int('pyhanko' in sys.modules), int('cryptography' in sys.modules))"],
    cwd=str(ROOT), capture_output=True, text=True, timeout=120,
)
check("importing core.security does not import pyhanko/cryptography",
      _probe.returncode == 0 and _probe.stdout.strip() == "0 0",
      f"rc={_probe.returncode} out={_probe.stdout!r} err={_probe.stderr[-200:]!r}")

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
