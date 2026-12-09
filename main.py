#!/usr/bin/env python3
"""PDFeverything — entry point. GUI by default, CLI when commands are passed.

Usage:
    python main.py                          → launch GUI
    python main.py merge -i a.pdf b.pdf -o out.pdf  → CLI merge
    python main.py info -i doc.pdf          → CLI info
    python main.py -h                       → print help

The compiled .exe/.app supports the same CLI commands:
    PDFeverything.exe merge -i a.pdf b.pdf -o merged.pdf
    PDFeverything.exe info -i document.pdf
    PDFeverything.exe -h
"""

import os
import sys
from pathlib import Path

# PyMuPDF 1.28+ writes its fitz deprecation notice to stdout; --json / MCP stdout
# must stay machine-readable. Redirect PyMuPDF messages to stderr (before any
# ``import fitz`` happens in core modules).
os.environ.setdefault("PYMUPDF_MESSAGE", "fd:2")

sys.path.insert(0, str(Path(__file__).parent.resolve()))

CLI_COMMANDS = {
    "merge", "split", "extract-text", "extract-images",
    "to-images", "from-images", "compress", "watermark",
    "encrypt", "decrypt", "rotate", "info",
    "to-word", "to-ppt", "to-excel", "mixed-merge", "search", "outline",
    "add-page-numbers", "set-metadata", "nup", "insert-pages",
    "extract-pages-fitz", "delete-pages-fitz",
    "delete-pages", "rotate-pages", "move-pages",
    "extract-pages", "page-undo", "page-redo", "page-history",
    "page-list",
    # v2.1.0 — deep read / secure edit / compose
    "read-pages", "cache-status", "cache-clear", "from-url",
    "redact", "sign-visual", "sign-cert", "verify-signature",
    "self-signed-cert", "compare", "fill-form",
}

HELP_TEXT = """PDFeverything — One-stop PDF processing tool

GUI mode (default):
    PDFeverything.exe                       launch the graphical interface

CLI mode (for AI agents / headless automation):
    PDFeverything.exe <command> [options]

Commands:
  Convert & combine
    merge       -i <files...>  -o <out>      Merge PDFs into one
    mixed-merge -i <files...>  -o <out>      Merge PDF + images + Office + text
    split       -i <pdf>       -o <dir>      Split PDF into pages
    from-images -i <imgs...>   -o <pdf>      Merge images into PDF
    to-word     -i <pdf>       -o <docx>     Convert PDF to Word
    to-ppt      -i <pdf>       -o <pptx>     Convert PDF to PowerPoint
    to-excel    -i <pdf>       -o <xlsx>     Extract PDF tables to Excel

  Extract
    extract-text   -i <pdf>    -o <txt>      Extract text from PDF
    extract-images -i <pdf>    -o <dir>      Extract embedded images
    to-images      -i <pdf>    -o <dir>      PDF pages to PNG (--dpi 36-1200) [--pages <spec>]

  Inspect
    search      -i <pdf> -q <text> [-o <file>] [--case] [--whole-word] [--pages <spec>]
                [--mode keyword|hybrid|semantic]  Find text; keyword (default) or
                                             hybrid/semantic search with --json
    outline     -i <pdf>       [--max-entries <n>] [--json]  Dump the bookmark tree
    read-pages  -i <pdf>       [--pages <spec>] [--json]   Structured page read:
                                             text + images + tables + TOC summary
    from-url    -u <https-url> [-o <saved.pdf>] [--pages <spec>] [--max-mb <n>] [--json]
                                             Fetch a remote PDF (SSRF-guarded, https only)
    cache-status                [--limit <n>] [--json]   Show the deep-search index cache
    cache-clear                 [--expired-only] [--json] Delete cached index data

  Secure & optimize
    compress    -i <pdf>       -o <pdf>      Compress (--mode lossless|medium|max)
    watermark   -i <pdf> -w <wmark> -o <pdf> Add a PDF watermark
    encrypt     -i <pdf>       -o <pdf> --password <pw>   Set password (AES-256)
    decrypt     -i <pdf>       -o <pdf> --password <pw>   Remove password
    rotate      -i <pdf>       -o <pdf> --angle <90|180|270>  Rotate pages
    info        -i <pdf>                     Show PDF metadata

  Secure & sign (v2.1.0)
    redact      -i <pdf> -o <pdf> (--regions <file.json> | --regions-json '<json>')
                [--no-blackout] [--verify-strings a,b] [--json]
                                             Irreversibly remove text inside regions
    sign-visual -i <pdf> -o <pdf> --image <png> --page <n> --rect x,y,w,h
                [--keep-proportion] [--json]  Stamp a handwritten signature image
    sign-cert   -i <pdf> -o <pdf> --pfx <cert.pfx> [--password <pw>]
                [--reason R] [--location L] [--field-name N] [--json]
                                             Add an invisible PAdES certificate signature
    verify-signature -i <pdf> [--ca <root.pem>] [--trust-self-signed] [--json]
                                             Verify embedded signatures
    self-signed-cert -o <test.pfx> [--password <pw>] [--cn <name>] [--days <n>]
                                             Generate a self-signed test certificate

  Compose & stamp
    add-page-numbers -i <pdf> -o <pdf> [--template "第 {n} / {total} 页"]
                                        [--position bottom-center|top-right|...]
    set-metadata -i <pdf> -o <pdf> [--title T] [--author A] [--subject S] [--keywords K]
    nup         -i <pdf>       -o <pdf>  [--per-sheet 2|4|6|8|9|16] [--paper a4|a3|letter]
                [--layout 2x1|2x2|booklet] [--margin <pt>] [--gap <pt>]
    insert-pages -i <pdf> -s <other.pdf> -o <pdf> [--at <n>]   Insert/append pages
    compare     -i <a.pdf> <b.pdf> [-o <diff.html|diff.json>] [--mode text|visual|both]
                [--dpi 96] [--max-pages 300] [--json]  Compare two PDFs
    fill-form   -i <pdf> -o <pdf> --values <values.json> [--flatten] [--json]
                                             Fill an AcroForm PDF

  Page editing (persistent undo history per file)
    page-list     -i <pdf>     [--json]                    List pages + rotation
    delete-pages  -i <pdf> -o <pdf> --pages <spec>         Delete pages
    rotate-pages  -i <pdf> -o <pdf> --pages <spec> --degrees <90|180|270>
    move-pages    -i <pdf> -o <pdf> --source <spec> --target <n>
    extract-pages -i <pdf> -o <pdf> --pages <spec>         Keep only these pages
    extract-pages-fitz / delete-pages-fitz                 Same, via PyMuPDF (keeps links)
    page-undo     -i <pdf> -o <pdf>                        Undo last edit
    page-redo     -i <pdf> -o <pdf>                        Redo last undone edit
    page-history  -i <pdf>     [--json]                    Show edit history

    <spec> accepts "all", "3", "1-5", "1-3,7,9-12"

    Page-editing commands (-o optional): omit -o, or pass the same path as -i,
    to edit the file in place. Only an in-place edit keeps the undo history, so
    a following page-undo can still reverse it:
        PDFeverything.exe delete-pages -i doc.pdf --pages 3
        PDFeverything.exe page-undo    -i doc.pdf

  Other
    -h, --help                               Show this help
    --version                                Show version
    --mcp                                    Launch MCP server (for AI agents)
    --doctor [--json]                        Print macOS/Python/Qt/bundle
                                             compatibility report (for bug reports)

Examples:
    PDFeverything.exe merge -i a.pdf b.pdf c.pdf -o merged.pdf
    PDFeverything.exe mixed-merge -i report.docx chart.png notes.txt -o bundle.pdf
    PDFeverything.exe search -i report.pdf -q "invoice" --json
    PDFeverything.exe add-page-numbers -i doc.pdf -o numbered.pdf --template "第 {n} / {total} 页"
    PDFeverything.exe nup -i handout.pdf -o handout-4up.pdf --per-sheet 4
    PDFeverything.exe insert-pages -i main.pdf -s cover.pdf -o merged.pdf --at 1
    PDFeverything.exe compress -i big.pdf -o small.pdf --mode medium
    PDFeverything.exe rotate-pages -i doc.pdf -o out.pdf --pages 1-3 --degrees 90
    PDFeverything.exe page-undo -i out.pdf -o reverted.pdf
    PDFeverything.exe read-pages -i report.pdf --pages 1-3 --json
    PDFeverything.exe search -i report.pdf -q "增值税" --mode hybrid --json
    PDFeverything.exe redact -i contract.pdf -o safe.pdf --regions regions.json
    PDFeverything.exe self-signed-cert -o test.pfx --password secret --cn "Test Signer"
    PDFeverything.exe sign-cert -i report.pdf -o signed.pdf --pfx test.pfx
    PDFeverything.exe verify-signature -i signed.pdf --ca test.pem --json
    PDFeverything.exe compare -i old.pdf new.pdf -o diff.html --mode both
    PDFeverything.exe nup -i handout.pdf -o booklet.pdf --layout booklet
    PDFeverything.exe --mcp                  # start AI agent tool server

Note: On first run the self-extracting executable takes a few seconds to unpack.
Subsequent runs in the same session are instant.
"""


VERSION = "2.1.0"
PROJECT_DIR = Path(__file__).parent.resolve()
_DARK_MODE = False  # set by launch_gui before any GUI widgets are created


def launch_mcp():
    """Launch the MCP server for AI agent integration."""
    from mcp.server import serve
    serve()


def _collect_file_args():
    """Collect file paths from argv that aren't known flags or commands.
    Filters out macOS launch-service noise like -psn_*."""
    files = []
    for a in sys.argv[1:]:
        if a in ("-h", "--help", "-v", "--version", "--mcp", "--cli"):
            continue
        if a in CLI_COMMANDS:
            continue
        if a.startswith("-psn_") or a.startswith("-NS"):
            continue  # macOS launch service noise
        p = Path(a)
        if p.exists() and p.is_file():
            files.append(p)
    return files


def _app_icon_path():
    """Find the app icon .png (bundled in app or in source tree)."""
    candidates = [
        PROJECT_DIR / "resources" / "app_icon.png",
    ]
    if getattr(sys, "frozen", False):
        candidates.append(Path(sys.executable).parent / ".." / "Resources" / "app_icon.png")
        if hasattr(sys, "_MEIPASS"):
            candidates.append(Path(sys._MEIPASS) / "resources" / "app_icon.png")
    for p in candidates:
        if p and p.exists():
            return str(p)
    return ""


def _detect_dark_mode():
    """Check system appearance: macOS follows system (Dark/Light), Windows always Light."""
    import sys, subprocess
    if sys.platform == "darwin":
        try:
            r = subprocess.run(["defaults", "read", "-g", "AppleInterfaceStyle"],
                              capture_output=True, text=True, timeout=5)
            return r.stdout.strip() == "Dark"
        except Exception:
            return False
    return False  # Windows always Light


_THEME = {
    "dark": {
        "bg": "#2c2c2c", "bg_alt": "#1e1e1e", "border": "#3a3a3a",
        "btn": "#333", "btn_hover": "#444", "btn_border": "#555",
        "btn_disabled": "#555", "btn_disabled_bg": "#2a2a2a",
        "text": "#ccc", "text_dim": "#999", "text_subtle": "#888",
        "input_bg": "#2a2a2a", "input_border": "#555",
        "scroll_bg": "#1e1e1e", "scroll_handle": "#555",
        "tooltip_bg": "#2a2a2a", "tooltip_border": "#555", "tooltip_text": "#ddd",
        "toolbar_bg": "#1e1e1e", "toolbar_border": "#3a3a3a",
        "edit_toolbar_bg": "#252525", "edit_toolbar_border": "#3a3a3a",
        "filename_bg": "#1a1a1a", "filename_border": "#333",
        "filename_top": "#222", "filename_left": "#222",
        "label_border": "#555",
        "white_page_bg": "white",
    },
    "light": {
        "bg": "#f5f5f5", "bg_alt": "#ffffff", "border": "#d0d0d0",
        "btn": "#ffffff", "btn_hover": "#e8e8e8", "btn_border": "#a0a0a0",
        "btn_disabled": "#ccc", "btn_disabled_bg": "#f0f0f0",
        "text": "#333", "text_dim": "#666", "text_subtle": "#888",
        "input_bg": "#ffffff", "input_border": "#a0a0a0",
        "scroll_bg": "#f0f0f0", "scroll_handle": "#bfbfbf",
        "tooltip_bg": "#ffffff", "tooltip_border": "#bfbfbf", "tooltip_text": "#333",
        "toolbar_bg": "#f0f0f0", "toolbar_border": "#d0d0d0",
        "edit_toolbar_bg": "#e8e8e8", "edit_toolbar_border": "#d0d0d0",
        "filename_bg": "#e8e8e8", "filename_border": "#bfbfbf",
        "filename_top": "#dfdfdf", "filename_left": "#dfdfdf",
        "label_border": "#bfbfbf",
        "white_page_bg": "white",
    }
}


def launch_gui(open_files=None):
    # Finder launches have no terminal: keep tracebacks and fatal signals on
    # disk instead of losing them, then surface a native alert if Qt cannot
    # even create a window (e.g. a broken bundle on an older macOS).
    from core.compat import install_crash_logging
    log_path = install_crash_logging()
    try:
        _launch_gui(open_files)
    except Exception as exc:  # noqa: BLE001 - last line of defence
        import traceback
        from core.compat import show_native_alert
        details = traceback.format_exc()
        print(details, file=sys.stderr)
        show_native_alert(
            "PDFeverything could not start",
            f"{exc}\n\nDiagnostics log:\n{log_path}\n\n"
            "Run 'PDFeverything --doctor' in Terminal for a compatibility report.",
        )
        sys.exit(1)


def _launch_gui(open_files=None):
    from PyQt6.QtWidgets import QApplication
    from PyQt6.QtGui import QIcon, QPalette, QColor
    try:
        from core.page_editor import PdfPageEditor
        PdfPageEditor.sweep_stale_journals()
    except Exception:
        pass
    app = QApplication(sys.argv)
    app.setStyle("Fusion")

    global _DARK_MODE
    _DARK_MODE = _detect_dark_mode()
    t = _THEME["dark" if _DARK_MODE else "light"]

    # Set Fusion palette for native-looking light/dark widgets
    pal = QPalette()
    pal.setColor(QPalette.ColorRole.Window, QColor(t["bg"]))
    pal.setColor(QPalette.ColorRole.WindowText, QColor(t["text"]))
    pal.setColor(QPalette.ColorRole.Base, QColor(t["input_bg"]))
    pal.setColor(QPalette.ColorRole.AlternateBase, QColor(t["bg_alt"]))
    pal.setColor(QPalette.ColorRole.ToolTipBase, QColor(t["tooltip_bg"]))
    pal.setColor(QPalette.ColorRole.ToolTipText, QColor(t["tooltip_text"]))
    pal.setColor(QPalette.ColorRole.Text, QColor(t["text"]))
    pal.setColor(QPalette.ColorRole.Button, QColor(t["btn"]))
    pal.setColor(QPalette.ColorRole.ButtonText, QColor(t["text"]))
    pal.setColor(QPalette.ColorRole.BrightText, QColor("#fff"))
    app.setPalette(pal)

    app.setStyleSheet(
        f"QToolTip {{"
        f"  color: {t['tooltip_text']}; background: {t['tooltip_bg']};"
        f"  border: 1px solid {t['tooltip_border']};"
        f"  border-radius: 4px; padding: 3px 7px; font-size: 11px; }}"
    )
    # Use PNG for Dock icon (respects alpha correctly, no white corners).
    # .icns in bundle handles Finder/About/system-level display.
    icon_path = _app_icon_path()
    if icon_path:
        app.setWindowIcon(QIcon(icon_path))
    app.setOrganizationName("PDFeverything")
    app.setApplicationName("PDFeverything")
    # Inject theme flag before widget imports (avoids circular import)
    import gui.pdf_reader_widget as _rw
    _rw._DARK = _DARK_MODE
    from gui.main_window import MainWindow
    w = MainWindow()
    if open_files:
        w.file_list.add_files(open_files)
    w.show()
    sys.exit(app.exec())


def _looks_like_path(arg: str) -> bool:
    """True when argv[1] is plausibly a file to open rather than a typo'd command."""
    if arg.startswith(("-", "/", "~", ".")):
        return True
    if Path(arg).exists():
        return True
    return Path(arg).suffix != ""   # "report.pdf" even before it exists


def main():
    # 必须在任何 print 之前：Windows 的 exe 是 GUI 子系统，stdout 用的是本地代码页，
    # 打印中文帮助文本会抛 UnicodeEncodeError（详见 core/utils.py 的说明）。
    from core.utils import make_output_encoding_safe
    make_output_encoding_safe()

    if len(sys.argv) > 1 and sys.argv[1] in ("-h", "--help"):
        print(HELP_TEXT)
        return
    if len(sys.argv) > 1 and sys.argv[1] in ("-v", "--version"):
        print(f"PDFeverything v{VERSION}")
        return
    if len(sys.argv) > 1 and sys.argv[1] in ("--doctor", "--diagnose"):
        from core.compat import collect_environment, format_doctor
        import json as _json
        app_arg = next((a for a in sys.argv[2:] if not a.startswith("-")), None)
        env = collect_environment(app_arg)
        if "--json" in sys.argv[2:]:
            print(_json.dumps(env, indent=2, ensure_ascii=False))
        else:
            print(format_doctor(env))
        return
    if len(sys.argv) > 1 and sys.argv[1] == "--mcp":
        launch_mcp()
        return
    if len(sys.argv) > 1 and sys.argv[1] in CLI_COMMANDS:
        from pdf_tool import main as cli_main
        cli_main()
        return
    if len(sys.argv) > 1 and sys.argv[1] == "--cli":
        sys.argv.pop(1)
        if len(sys.argv) <= 1:
            print("Usage: PDFeverything.exe --cli <command> [options]")
            print("       PDFeverything.exe -h  for full help")
            sys.exit(1)
        from pdf_tool import main as cli_main
        cli_main()
        return

    # A first argument that is neither a flag nor a plausible path is a mistyped
    # command: refuse it loudly instead of silently opening the GUI with the
    # typed arguments dropped, which used to make a failed scripted call look
    # like a successful one (exit code 0, no output).
    first = sys.argv[1] if len(sys.argv) > 1 else None
    if first is not None and first.startswith("-"):
        print(f"Unknown option: {first}", file=sys.stderr)
        print("Run with -h to see all commands and options.", file=sys.stderr)
        sys.exit(2)
    if first is not None and not _looks_like_path(first):
        import difflib
        close = difflib.get_close_matches(first, sorted(CLI_COMMANDS), n=3, cutoff=0.6)
        print(f"Unknown command: {first}", file=sys.stderr)
        if close:
            print(f"Did you mean: {', '.join(close)}?", file=sys.stderr)
        print("Run with -h to see all commands.", file=sys.stderr)
        sys.exit(2)

    open_files = _collect_file_args()
    if open_files:
        launch_gui(open_files)
        return
    launch_gui()


if __name__ == "__main__":
    main()
