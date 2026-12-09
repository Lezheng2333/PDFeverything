#!/usr/bin/env python3
"""
PDFeverything — CLI 版本
========================
功能：合并、拆分、提取、格式互转、压缩、加水印/加密等。

用法示例：
    python pdf_tool.py merge -i a.pdf b.pdf -o merged.pdf
    python pdf_tool.py split -i input.pdf -o out_dir/
    python pdf_tool.py extract-text -i input.pdf -o output.txt
    python pdf_tool.py compress -i input.pdf -o compressed.pdf
    python pdf_tool.py to-word -i input.pdf -o output.docx
    python pdf_tool.py to-ppt -i input.pdf -o output.pptx
    python pdf_tool.py to-excel -i input.pdf -o output.xlsx

核心逻辑由 core.pdf_ops.PdfOperator 提供，CLI 和 GUI 共享同一实现。
"""

import argparse
import os
import sys
from pathlib import Path

# PyMuPDF 1.28+ writes its fitz deprecation notice to stdout; --json output
# must stay parseable. Redirect PyMuPDF messages to stderr before any import fitz.
os.environ.setdefault("PYMUPDF_MESSAGE", "fd:2")

from core.pdf_ops import PdfOperator
from core.utils import format_bytes, make_output_encoding_safe, parse_page_ranges

# ── CLI 入口 ────────────────────────────────────────────────


def main():
    # 打印中文进度/报错前先把 stdout 的错误处理降到 replace，否则 Windows 的
    # GUI 子系统 exe 在英文代码页下会 UnicodeEncodeError 崩掉（见 core/utils.py）。
    make_output_encoding_safe()
    try:
        from core.page_editor import PdfPageEditor
        PdfPageEditor.sweep_stale_journals()
    except Exception:
        pass

    parser = argparse.ArgumentParser(
        description="PDFeverything — 合并/拆分/提取/转换/压缩/水印/加密",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=__doc__,
    )
    sub = parser.add_subparsers(dest="command", help="操作命令")

    # --- mixed-merge（混合文件 → 统一 PDF，GUI/ MCP 之外补齐 CLI 通道）---
    p_mix = sub.add_parser("mixed-merge", help="混合文件（PDF/图片/Office/文本）合并为统一 PDF")
    p_mix.add_argument("-i", "--input", nargs="+", required=True,
                       help="输入文件（支持 PDF、图片、Word、PPT、Excel、文本）")
    p_mix.add_argument("-o", "--output", required=True, help="输出 PDF 文件")
    p_mix.add_argument("--json", action="store_true", help="JSON 输出")

    # --- search ---
    p_search = sub.add_parser("search", help="在 PDF 中查找文本")
    p_search.add_argument("-i", "--input", required=True, help="输入 PDF 文件")
    p_search.add_argument("-q", "--query", required=True, help="要查找的文本")
    p_search.add_argument("-o", "--output", help="结果输出文件 (.json 或 .txt)")
    p_search.add_argument("--case", action="store_true", help="区分大小写")
    p_search.add_argument("--whole-word", action="store_true", help="仅整词匹配")
    p_search.add_argument("--pages", help="限定范围: all / 1-5 / 1,3,5")
    p_search.add_argument("--mode", choices=["keyword", "hybrid", "semantic"],
                          default=None,
                          help="检索模式: keyword 关键词（默认，保持既有行为）/ "
                               "hybrid 混合 / semantic 语义")
    p_search.add_argument("--json", action="store_true", help="JSON 输出到终端")

    # --- outline ---
    p_outline = sub.add_parser("outline", help="导出 PDF 目录（书签）")
    p_outline.add_argument("-i", "--input", required=True, help="输入 PDF 文件")
    p_outline.add_argument("--max-entries", type=int, default=500,
                           help="最多返回的扁平条目数 (默认 500)")
    p_outline.add_argument("--json", action="store_true", help="JSON 输出")

    # --- info ---
    p_info = sub.add_parser("info", help="查看 PDF 信息")
    p_info.add_argument("-i", "--input", required=True, help="输入 PDF 文件")

    # --- merge ---
    p_merge = sub.add_parser("merge", help="合并多个 PDF")
    p_merge.add_argument("-i", "--input", nargs="+", required=True,
                         help="输入 PDF 文件（可多个）")
    p_merge.add_argument("-o", "--output", required=True, help="输出 PDF 文件")

    # --- split ---
    p_split = sub.add_parser("split", help="拆分为单页 PDF")
    p_split.add_argument("-i", "--input", required=True, help="输入 PDF 文件")
    p_split.add_argument("-o", "--output", required=True, help="输出目录")

    # --- extract-text ---
    p_text = sub.add_parser("extract-text", help="提取纯文本")
    p_text.add_argument("-i", "--input", required=True, help="输入 PDF 文件")
    p_text.add_argument("-o", "--output", required=True, help="输出文本文件")

    # --- extract-images ---
    p_imgs = sub.add_parser("extract-images", help="提取嵌入图片")
    p_imgs.add_argument("-i", "--input", required=True, help="输入 PDF 文件")
    p_imgs.add_argument("-o", "--output", required=True, help="输出目录")

    # --- to-images ---
    p_ti = sub.add_parser("to-images", help="PDF 每页转图片")
    p_ti.add_argument("-i", "--input", required=True, help="输入 PDF 文件")
    p_ti.add_argument("-o", "--output", required=True, help="输出目录")
    p_ti.add_argument("--dpi", type=int, default=200,
                      help="图片分辨率 36-1200 (默认 200)")
    p_ti.add_argument("--pages",
                      help="只渲染指定页（省略 = 全部页）: 1-3 / 1,4,7 / all")
    p_ti.add_argument("--json", action="store_true")

    # --- from-images ---
    p_fi = sub.add_parser("from-images", help="多张图片合并为 PDF")
    p_fi.add_argument("-i", "--input", nargs="+", required=True,
                      help="输入图片文件（可多个）")
    p_fi.add_argument("-o", "--output", required=True, help="输出 PDF 文件")

    # --- compress ---
    p_comp = sub.add_parser("compress", help="压缩 PDF")
    p_comp.add_argument("-i", "--input", required=True, help="输入 PDF 文件")
    p_comp.add_argument("-o", "--output", required=True, help="输出压缩后的 PDF")
    p_comp.add_argument("--mode", choices=["lossless", "medium", "max"],
                        default="lossless",
                        help="压缩档位: lossless 无损 / medium 中等 / max 最大")

    # --- watermark ---
    p_wm = sub.add_parser("watermark", help="添加水印")
    p_wm.add_argument("-i", "--input", required=True, help="输入 PDF 文件")
    p_wm.add_argument("-w", "--watermark", required=True, help="水印 PDF 文件")
    p_wm.add_argument("-o", "--output", required=True, help="输出 PDF 文件")

    # --- encrypt ---
    p_enc = sub.add_parser("encrypt", help="加密 PDF（设置密码）")
    p_enc.add_argument("-i", "--input", required=True, help="输入 PDF 文件")
    p_enc.add_argument("-o", "--output", required=True, help="输出加密后的 PDF")
    p_enc.add_argument("--password", required=True, help="打开密码")

    # --- decrypt ---
    p_dec = sub.add_parser("decrypt", help="解密 PDF（移除密码）")
    p_dec.add_argument("-i", "--input", required=True, help="输入加密的 PDF")
    p_dec.add_argument("-o", "--output", required=True, help="输出解密后的 PDF")
    p_dec.add_argument("--password", required=True, help="打开密码")

    # --- rotate ---
    p_rot = sub.add_parser("rotate", help="旋转页面")
    p_rot.add_argument("-i", "--input", required=True, help="输入 PDF 文件")
    p_rot.add_argument("-o", "--output", required=True, help="输出 PDF 文件")
    p_rot.add_argument("--angle", type=int, required=True,
                       choices=[90, 180, 270], help="旋转角度")
    p_rot.add_argument("--pages", type=int, nargs="*",
                       help="目标页码（默认全部）")

    # --- to-word ---
    p_tw = sub.add_parser("to-word", help="PDF 转 Word")
    p_tw.add_argument("-i", "--input", required=True, help="输入 PDF 文件")
    p_tw.add_argument("-o", "--output", required=True, help="输出 .docx 文件")

    # --- to-ppt ---
    p_tp = sub.add_parser("to-ppt", help="PDF 转 PowerPoint")
    p_tp.add_argument("-i", "--input", required=True, help="输入 PDF 文件")
    p_tp.add_argument("-o", "--output", required=True, help="输出 .pptx 文件")
    p_tp.add_argument("--dpi", type=int, default=200,
                      help="图片分辨率 36-1200 (默认 200)")

    # --- to-excel ---
    p_te = sub.add_parser("to-excel", help="PDF 转 Excel（提取表格）")
    p_te.add_argument("-i", "--input", required=True, help="输入 PDF 文件")
    p_te.add_argument("-o", "--output", required=True, help="输出 .xlsx 文件")

    # --- page-numbers / metadata / nup / insert ---
    p_pn = sub.add_parser("add-page-numbers", help="添加页码/页眉页脚")
    p_pn.add_argument("-i", "--input", required=True)
    p_pn.add_argument("-o", "--output", required=True)
    p_pn.add_argument("--position", default="bottom-center",
                      choices=["bottom-center", "bottom-left", "bottom-right",
                               "top-center", "top-left", "top-right"])
    p_pn.add_argument("--template", default="{n}",
                      help="支持 {n} 当前序号 / {total} 总页数 / {page} 原始页码")
    p_pn.add_argument("--start", type=int, default=1, help="起始编号 (默认 1)")
    p_pn.add_argument("--font-size", type=int, default=10)
    p_pn.add_argument("--margin", type=float, default=28.0)
    p_pn.add_argument("--pages", help="限定页面: all / 1-5 / 1,3,5")
    p_pn.add_argument("--json", action="store_true")

    p_md = sub.add_parser("set-metadata", help="修改 PDF 元数据（标题/作者等）")
    p_md.add_argument("-i", "--input", required=True)
    p_md.add_argument("-o", "--output", required=True)
    p_md.add_argument("--title")
    p_md.add_argument("--author")
    p_md.add_argument("--subject")
    p_md.add_argument("--keywords")
    p_md.add_argument("--creator")
    p_md.add_argument("--producer")
    p_md.add_argument("--json", action="store_true")

    p_nup = sub.add_parser("nup", help="N 页拼版到一张纸（省纸打印）")
    p_nup.add_argument("-i", "--input", required=True)
    p_nup.add_argument("-o", "--output", required=True)
    p_nup.add_argument("--per-sheet", type=int, default=2,
                       choices=[2, 4, 6, 8, 9, 16], help="每张纸页数 (默认 2)")
    p_nup.add_argument("--layout", choices=["2x1", "2x2", "booklet"],
                       help="拼版布局: 2x1 / 2x2 / booklet（给出时覆盖 --per-sheet）")
    p_nup.add_argument("--margin", type=float, default=18.0,
                       help="页边距（pt，默认 18，仅 --layout 时生效）")
    p_nup.add_argument("--gap", type=float, default=8.0,
                       help="格间距（pt，默认 8，仅 --layout 时生效）")
    p_nup.add_argument("--paper", default="a4", choices=["a4", "a3", "letter"])
    p_nup.add_argument("--json", action="store_true")

    p_ins = sub.add_parser("insert-pages", help="把另一个 PDF 插入到指定位置")
    p_ins.add_argument("-i", "--input", required=True, help="目标 PDF")
    p_ins.add_argument("-s", "--source", required=True, help="要插入的 PDF")
    p_ins.add_argument("-o", "--output", required=True)
    p_ins.add_argument("--at", type=int, default=-1,
                       help="插入位置（1-based，默认追加到末尾）")
    p_ins.add_argument("--json", action="store_true")

    p_ex = sub.add_parser("extract-pages-fitz", help="抽取页面为新 PDF（PyMuPDF 实现）")
    p_ex.add_argument("-i", "--input", required=True)
    p_ex.add_argument("-o", "--output", required=True)
    p_ex.add_argument("--pages", required=True)
    p_ex.add_argument("--json", action="store_true")

    p_dl = sub.add_parser("delete-pages-fitz", help="删除页面（PyMuPDF 实现）")
    p_dl.add_argument("-i", "--input", required=True)
    p_dl.add_argument("-o", "--output", required=True)
    p_dl.add_argument("--pages", required=True)
    p_dl.add_argument("--json", action="store_true")

    # --- page editing ---
    p_del = sub.add_parser("delete-pages", help="删除指定页面")
    p_del.add_argument("-i", "--input", required=True)
    p_del.add_argument("-o", "--output",
                       help="输出 PDF（省略或与 -i 相同 = 就地修改，可被 page-undo 撤销）")
    p_del.add_argument("--pages", required=True, help="1,3,5 或 1-5 或 all")
    p_del.add_argument("--json", action="store_true", help="JSON 输出")

    p_rotp = sub.add_parser("rotate-pages", help="旋转指定页面")
    p_rotp.add_argument("-i", "--input", required=True)
    p_rotp.add_argument("-o", "--output",
                       help="输出 PDF（省略或与 -i 相同 = 就地修改）")
    p_rotp.add_argument("--pages", required=True, help="1,3,5 或 1-5 或 all")
    p_rotp.add_argument("--degrees", type=int, required=True, choices=[90,180,270])
    p_rotp.add_argument("--json", action="store_true")

    p_mov = sub.add_parser("move-pages", help="移动页面到目标位置")
    p_mov.add_argument("-i", "--input", required=True)
    p_mov.add_argument("-o", "--output",
                       help="输出 PDF（省略或与 -i 相同 = 就地修改）")
    p_mov.add_argument("--source", required=True, help="1,2")
    p_mov.add_argument("--target", type=int, required=True, help="目标位置 (1-based)")
    p_mov.add_argument("--json", action="store_true")

    p_ext = sub.add_parser("extract-pages", help="提取所选页面到新PDF")
    p_ext.add_argument("-i", "--input", required=True)
    p_ext.add_argument("-o", "--output", required=True)
    p_ext.add_argument("--pages", required=True, help="1,3,5 或 1-5 或 all")
    p_ext.add_argument("--json", action="store_true")

    p_undo = sub.add_parser("page-undo", help="撤销上次页面编辑")
    p_undo.add_argument("-i", "--input", required=True)
    p_undo.add_argument("-o", "--output",
                       help="输出 PDF（省略或与 -i 相同 = 就地修改）")
    p_undo.add_argument("--json", action="store_true")

    p_redo = sub.add_parser("page-redo", help="重做上次撤销")
    p_redo.add_argument("-i", "--input", required=True)
    p_redo.add_argument("-o", "--output",
                       help="输出 PDF（省略或与 -i 相同 = 就地修改）")
    p_redo.add_argument("--json", action="store_true")

    p_hist = sub.add_parser("page-history", help="查看操作历史")
    p_hist.add_argument("-i", "--input", required=True)
    p_hist.add_argument("--json", action="store_true")

    p_list = sub.add_parser("page-list", help="列出所有页面状态")
    p_list.add_argument("-i", "--input", required=True)
    p_list.add_argument("--json", action="store_true")

    # --- v2.1.0: 深度读取 ---
    p_rp = sub.add_parser("read-pages", help="结构化读取指定页（文本/图片/表格/图表区域）")
    p_rp.add_argument("-i", "--input", required=True, help="输入 PDF 文件")
    p_rp.add_argument("--pages", default="1", help="页码范围: 1-3 / 1,4,7 / all (默认 1)")
    p_rp.add_argument("--no-images", action="store_true", help="跳过嵌入图片提取")
    p_rp.add_argument("--no-tables", action="store_true", help="跳过表格检测")
    p_rp.add_argument("--max-chars", type=int, default=200000,
                      help="响应字符上限 (默认 200000)")
    p_rp.add_argument("--json", action="store_true")

    p_cs = sub.add_parser("cache-status", help="查看深度检索缓存状态")
    p_cs.add_argument("--limit", type=int, default=100, help="最多列出的文档数 (默认 100)")
    p_cs.add_argument("--no-documents", action="store_true", help="不列出文档明细")
    p_cs.add_argument("--json", action="store_true")

    p_cc = sub.add_parser("cache-clear", help="清理深度检索缓存")
    p_cc.add_argument("--expired-only", action="store_true",
                      help="只清理已失效（文件消失/大小或 mtime 变化）的条目")
    p_cc.add_argument("--json", action="store_true")

    p_url = sub.add_parser("from-url", help="通过 HTTPS 读取远端 PDF（SSRF 防护）")
    p_url.add_argument("-u", "--url", required=True, help="https:// 开头的 PDF 链接")
    p_url.add_argument("-o", "--save-to", dest="save_to",
                       help="保存到指定路径（省略则只在内存解析，不落盘）")
    p_url.add_argument("--pages", default="1-3", help="读取页: 1-3 / all（上限 20 页）")
    p_url.add_argument("--max-mb", type=int, default=50, help="大小上限 MiB (默认 50)")
    p_url.add_argument("--json", action="store_true")

    # --- v2.1.0: 安全编辑与签名 ---
    p_red = sub.add_parser("redact", help="涂黑（真正删除区域内的文本/图像像素）")
    p_red.add_argument("-i", "--input", required=True, help="源 PDF（不会修改）")
    p_red.add_argument("-o", "--output", required=True, help="输出 PDF")
    regions = p_red.add_mutually_exclusive_group(required=True)
    regions.add_argument("--regions", help='区域 JSON 文件: {"2": [[0.1,0.1,0.5,0.2]]}')
    regions.add_argument("--regions-json", dest="regions_json",
                         help='直接给出区域 JSON 字符串: {"1": [[0,0.4,1,0.6]]}')
    p_red.add_argument("--no-blackout", action="store_true",
                       help="只删除内容，不填充黑色")
    p_red.add_argument("--no-verify", action="store_true",
                       help="跳过保存后的重新打开验证（默认验证）")
    p_red.add_argument("--verify-strings",
                       help="额外检查的敏感串（逗号分隔）")
    p_red.add_argument("--json", action="store_true")

    p_sv = sub.add_parser("sign-visual", help="插入手写签名图片（仅视觉，无证书身份）")
    p_sv.add_argument("-i", "--input", required=True, help="源 PDF（不会修改）")
    p_sv.add_argument("-o", "--output", required=True, help="输出 PDF")
    p_sv.add_argument("--image", required=True, help="PNG/JPEG 签名图片")
    p_sv.add_argument("--page", type=int, required=True, help="目标页码 (1-based)")
    p_sv.add_argument("--rect", required=True,
                      help="归一化位置 x,y,width,height，如 0.6,0.8,0.25,0.08")
    p_sv.add_argument("--keep-proportion", action=argparse.BooleanOptionalAction,
                      default=True, help="框内等比缩放并居中（默认开启）")
    p_sv.add_argument("--json", action="store_true")

    p_sc = sub.add_parser("sign-cert", help="写入 PAdES 证书签名（不可见字段）")
    p_sc.add_argument("-i", "--input", required=True, help="源 PDF（不会修改）")
    p_sc.add_argument("-o", "--output", required=True, help="输出 PDF")
    p_sc.add_argument("--pfx", required=True, help="PKCS#12 证书 (.pfx/.p12)")
    p_sc.add_argument("--password",
                      help="PFX 密码（省略时读 PDFE_PFX_PASSWORD 或交互输入，不会回显）")
    p_sc.add_argument("--reason", help="签名原因")
    p_sc.add_argument("--location", help="签名地点")
    p_sc.add_argument("--field-name", dest="field_name", default="Signature1",
                      help="签名字段名 (默认 Signature1)")
    p_sc.add_argument("--json", action="store_true")

    p_vs = sub.add_parser("verify-signature", help="验证 PDF 中的数字签名")
    p_vs.add_argument("-i", "--input", required=True, help="已签名 PDF")
    p_vs.add_argument("--ca", help="信任根 PEM/DER（不给则 trusted=false）")
    p_vs.add_argument("--trust-self-signed", dest="trust_self_signed",
                      action="store_true", help="把签名者自签名证书当作信任根（演示用）")
    p_vs.add_argument("--json", action="store_true")

    p_ssc = sub.add_parser("self-signed-cert", help="生成自签名测试证书 (.pfx + .pem)")
    p_ssc.add_argument("-o", "--output", required=True, help="输出 .pfx 路径")
    p_ssc.add_argument("--password",
                       help="PFX 密码（省略时读 PDFE_PFX_PASSWORD 或交互输入，不会回显）")
    p_ssc.add_argument("--cn", default="PDFeverything Self-Signed",
                       help="证书 CN (默认 PDFeverything Self-Signed)")
    p_ssc.add_argument("--days", type=int, default=365, help="有效期天数 (默认 365)")
    p_ssc.add_argument("--json", action="store_true")

    # --- v2.1.0: 对比与表单 ---
    p_cmp = sub.add_parser("compare", help="比较两个 PDF（文本/视觉差异 + HTML/JSON 报告）")
    p_cmp.add_argument("-i", "--input", nargs=2, required=True,
                       metavar=("ORIGINAL", "MODIFIED"), help="两个 PDF 路径")
    p_cmp.add_argument("-o", "--output", help="报告输出 .html / .json（省略只回摘要）")
    p_cmp.add_argument("--mode", choices=["text", "visual", "both"], default="text",
                       help="对比模式 (默认 text)")
    p_cmp.add_argument("--dpi", type=int, default=96,
                       help="视觉模式渲染 DPI 72-200 (默认 96)")
    p_cmp.add_argument("--max-pages", dest="max_pages", type=int, default=300,
                       help="页数上限 (默认 300)")
    p_cmp.add_argument("--json", action="store_true")

    p_ff = sub.add_parser("fill-form", help="填写 AcroForm 表单")
    p_ff.add_argument("-i", "--input", required=True, help="源 PDF（不会修改）")
    p_ff.add_argument("-o", "--output", required=True, help="输出 PDF")
    p_ff.add_argument("--values", required=True, help='字段值 JSON 文件: {"name": "张三"}')
    p_ff.add_argument("--flatten", action="store_true", help="把字段外观固化到页面")
    p_ff.add_argument("--json", action="store_true")

    args = parser.parse_args()

    if not args.command:
        parser.print_help()
        sys.exit(1)

    def _validate_dpi(value: int) -> int:
        if not 36 <= value <= 1200:
            sys.exit(f"❌ 错误: DPI 必须在 36-1200 之间，收到 {value}")
        return value

    def _emit(args, op: str, message: str, data=None):
        """统一的人类可读 / JSON 输出。"""
        if getattr(args, "json", False):
            import json as _json
            payload = {"success": True, "operation": op, "message": message}
            if data:
                payload["data"] = data
            print(_json.dumps(payload, ensure_ascii=False))
        else:
            print(f"✅ {message}")

    # ── v2.1.0 core 结果（success/code/error/hint）的 CLI 输出 ──
    def _core_fail(result: dict):
        """把 core 的 error dict 打到 stderr，并以非零退出（不打印 traceback）。

        错误码单独用方括号标出，便于脚本 / 验收清单按 code 断言
        （如 `unsupported_xfa`、`url_scheme`）。"""
        code = result.get("code")
        prefix = f"[{code}] " if code else ""
        print(f"❌ 错误 {prefix}{result.get('error') or code or '未知错误'}",
              file=sys.stderr)
        if result.get("hint"):
            print(f"  提示: {result['hint']}", file=sys.stderr)
        for warning in result.get("warnings") or []:
            print(f"  ⚠️  {warning}", file=sys.stderr)
        sys.exit(1)

    def _core_out(args, result: dict, message):
        """打印 core 返回的 dict：--json 原样输出，否则输出简洁中文。"""
        if not result.get("success"):
            _core_fail(result)
        if getattr(args, "json", False):
            import json as _json
            print(_json.dumps(result, ensure_ascii=False))
        else:
            text = message(result) if callable(message) else message
            print(f"✅ {text}")
        return result

    def _read_json_arg(raw: str, what: str):
        import json as _json
        try:
            data = _json.loads(raw)
        except (TypeError, ValueError) as exc:
            sys.exit(f"❌ 错误: {what}不是合法 JSON: {exc}")
        if not isinstance(data, dict):
            sys.exit(f"❌ 错误: {what}必须是 JSON 对象")
        return data

    def _load_json_file(path_value: str, what: str):
        path = Path(path_value)
        if not path.is_file():
            sys.exit(f"❌ 错误: {what}文件不存在: {path}")
        return _read_json_arg(path.read_text(encoding="utf-8"), what)

    def _parse_rect(text: str):
        parts = [p.strip() for p in str(text).split(",")]
        if len(parts) != 4:
            sys.exit("❌ 错误: --rect 需要 4 个数字: x,y,width,height")
        try:
            return tuple(float(p) for p in parts)
        except ValueError:
            sys.exit("❌ 错误: --rect 的 4 个值都必须是数字: x,y,width,height")

    def _resolve_pfx_password(explicit, pfx_path=None):
        """--password → PDFE_PFX_PASSWORD → 交互输入；密码不上屏、不打印。"""
        if explicit:
            return explicit
        env = os.environ.get("PDFE_PFX_PASSWORD")
        if env:
            return env
        if pfx_path is not None and not Path(pfx_path).is_file():
            return ""   # 先让 core 报 certificate_required，不要卡在交互输入
        import getpass
        password = getpass.getpass("PKCS#12 密码: ")
        if not password:
            sys.exit("❌ 错误: 需要 PKCS#12 密码（--password / PDFE_PFX_PASSWORD / 交互输入）")
        return password

    # 命令分发 — 全部委托给 PdfOperator
    try:
        if args.command == "mixed-merge":
            from core.merger import merge_mixed_files

            paths = [Path(p) for p in args.input]
            result = merge_mixed_files(paths, Path(args.output))
            if getattr(args, "json", False):
                import json
                print(json.dumps(result, ensure_ascii=False))
            else:
                print(f"✅ 已合并 {result['converted']}/{result['total_files']} 个文件 "
                      f"→ {args.output}")
                for f in result.get("failed", []):
                    print(f"  ⚠️  {Path(f['path']).name}: {f['reason']}")

        elif args.command == "search":
            if args.mode is None:
                # 默认路径（v2.0.x 行为，脚本/JSON 输出保持兼容）：keyword 检索
                from core.search import search_pdf

                pages = None
                if args.pages and args.pages.strip().lower() not in ("all", "*", "全部", "所有"):
                    pages = parse_page_ranges(args.pages, one_based=True)
                result = search_pdf(Path(args.input), args.query,
                                    case_sensitive=args.case,
                                    whole_word=args.whole_word,
                                    pages=pages)
                if args.output:
                    out_path = Path(args.output)
                    if out_path.suffix.lower() == ".json":
                        import json
                        out_path.write_text(
                            json.dumps(result.as_dict(), ensure_ascii=False, indent=2),
                            encoding="utf-8")
                    else:
                        lines = [f"# {result.query} — {result.count} matches "
                                 f"on {len(result.pages_with_hits())} page(s)"]
                        for hit in result.hits:
                            lines.append(f"p.{hit.page + 1}\t{hit.context or hit.text}")
                        out_path.write_text("\n".join(lines), encoding="utf-8")
                    print(f"✅ 找到 {result.count} 处 → {args.output}")
                elif args.json:
                    import json
                    print(json.dumps(result.as_dict(), ensure_ascii=False))
                else:
                    if not result.count:
                        print(f"未找到「{result.query}」")
                    else:
                        heads = ", ".join(str(p + 1) for p in result.pages_with_hits()[:20])
                        more = "…" if len(result.pages_with_hits()) > 20 else ""
                        print(f"找到 {result.count} 处，位于第 {heads}{more} 页"
                              + ("（已截断）" if result.truncated else ""))
                        for hit in result.hits[:30]:
                            print(f"  p.{hit.page + 1}  {hit.context or hit.text}")
            else:
                # --mode keyword|hybrid|semantic：输出 core.deep_read.search_hybrid 结构
                if args.mode in ("hybrid", "semantic"):
                    # 任务书 §7.5 的隐私要求：显式提示文档文本会离开本机。
                    # 只打到 stderr，--json 的 stdout 保持机器可读。
                    from core.search_cache import semantic_config

                    _cfg = semantic_config()
                    if _cfg:
                        print(f"⚠️  隐私提示：语义检索会把文档文本发送到 {_cfg.get('host')}",
                              file=sys.stderr)
                from core.deep_read import search_hybrid

                result = search_hybrid(Path(args.input), args.query,
                                       mode=args.mode, pages=args.pages)
                if result.get("success") and args.output:
                    import json
                    Path(args.output).write_text(
                        json.dumps(result, ensure_ascii=False, indent=2),
                        encoding="utf-8")

                def _hybrid_msg(r):
                    hits = r.get("results") or []
                    hit_pages = sorted({h.get("page") for h in hits if h.get("page")})
                    text = f"找到 {r.get('count', 0)} 处（{r.get('mode', args.mode)} 模式）"
                    if hit_pages:
                        text += "，位于第 " + ", ".join(str(p) for p in hit_pages[:20]) + " 页"
                    if "semantic_unavailable" in (r.get("degraded") or []):
                        text += "（未配置语义端点，已降级为关键词）"
                    return text

                _core_out(args, result, _hybrid_msg)

        elif args.command == "outline":
            from core.deep_read import get_toc

            result = get_toc(Path(args.input), max_entries=args.max_entries)
            if not result.get("success"):
                _core_fail(result)
            if args.json:
                import json
                print(json.dumps(result, ensure_ascii=False))
            else:
                outline = result.get("outline") or []

                def _walk(nodes, depth=0):
                    for node in nodes:
                        page = f"  p.{node['page']}" if node.get("page") else ""
                        print(f"{'  ' * depth}- {node.get('title', '')}{page}")
                        _walk(node.get("children") or [], depth + 1)

                if not outline:
                    print("(此文档没有书签目录)")
                _walk(outline)
                if result.get("toc_truncated"):
                    print(f"（已截断，仅显示前 {args.max_entries} 条；可用 --max-entries 调大）")

        # ── v2.1.0：深度读取 ──────────────────────────────
        elif args.command == "read-pages":
            from core.deep_read import read_pages_structured

            result = read_pages_structured(
                Path(args.input), pages=args.pages,
                include_images=not args.no_images,
                include_tables=not args.no_tables,
                max_chars=args.max_chars)

            def _read_msg(r):
                text = f"已读取 {len(r.get('pages') or [])} 页，共 {r.get('total_chars', 0)} 字符"
                if r.get("truncated"):
                    text += "（已截断）"
                if r.get("no_text_layer"):
                    text += "；未检测到文本层（可能是扫描件）"
                return text

            _core_out(args, result, _read_msg)

        elif args.command == "cache-status":
            from core.deep_read import cache_status

            result = cache_status(limit=args.limit,
                                  include_documents=not args.no_documents)

            def _cache_msg(r):
                text = (f"检索缓存: {r.get('total_docs', 0)} 篇 / "
                        f"{r.get('total_pages', 0)} 页 / {r.get('total_chars', 0)} 字符，"
                        f"{format_bytes(r.get('db_bytes', 0))}"
                        f"（FTS5 {'可用' if r.get('fts5') else '不可用'}，"
                        f"命中 {r.get('hits', 0)} 次）")
                if not (r.get("semantic") or {}).get("available"):
                    text += "；语义检索未配置"
                return text

            _core_out(args, result, _cache_msg)

        elif args.command == "cache-clear":
            from core.deep_read import cache_clear

            result = cache_clear(expired_only=args.expired_only)
            _core_out(args, result, lambda r: (
                f"已清理 {r.get('removed_docs', 0)} 篇文档的缓存"
                + ("（仅失效条目）" if r.get("expired_only") else "（含提取图片与渲染页）")))

        elif args.command == "from-url":
            from core.urlfetch import fetch_pdf

            result = fetch_pdf(args.url, pages=args.pages,
                               save_to=args.save_to, max_mb=args.max_mb)
            _core_out(args, result, lambda r: (
                f"已获取 {r.get('pages', 0)} 页"
                f"（{format_bytes(r.get('bytes', 0))}）"
                + (f" → {r.get('saved_to')}" if r.get("saved_to") else "，仅在内存解析，未落盘")))

        # ── v2.1.0：涂黑 / 签名 / 验证 ────────────────────
        elif args.command == "redact":
            from core.security import redact_pdf

            if args.regions_json:
                page_regions = _read_json_arg(args.regions_json, "涂黑区域")
            else:
                page_regions = _load_json_file(args.regions, "涂黑区域")
            extra = None
            if args.verify_strings:
                extra = [s.strip() for s in args.verify_strings.split(",") if s.strip()]

            def _redact_msg(r):
                pages = r.get("pages_redacted") or []
                return (f"已涂黑 {len(pages)} 页 / {r.get('regions', 0)} 个区域 → "
                        f"{r.get('output')}（原文件未修改；涂黑不可逆）")

            result = redact_pdf(Path(args.input), Path(args.output), page_regions,
                                blackout=not args.no_blackout,
                                verify=not args.no_verify,
                                verify_strings=extra)
            _core_out(args, result, _redact_msg)

        elif args.command == "sign-visual":
            from core.security import sign_pdf_visual

            x, y, width, height = _parse_rect(args.rect)
            result = sign_pdf_visual(
                Path(args.input), Path(args.output), args.page,
                Path(args.image), x, y, width, height,
                keep_proportion=args.keep_proportion)
            _core_out(args, result, lambda r: (
                f"已把签名图片放到第 {r.get('page')} 页 → {r.get('output')}"
                "（仅视觉签名，无证书身份；原文件未修改）"))

        elif args.command == "sign-cert":
            from core.security import sign_pdf_certificate

            password = _resolve_pfx_password(args.password, args.pfx)
            result = sign_pdf_certificate(
                Path(args.input), Path(args.output), Path(args.pfx), password,
                reason=args.reason, location=args.location,
                field_name=args.field_name)
            _core_out(args, result, lambda r: (
                f"已写入 PAdES 签名（{r.get('field_name', '')} / "
                f"{r.get('subfilter', '')}）→ {r.get('output')}（原文件未修改）"))

        elif args.command == "verify-signature":
            from core.security import verify_pdf_signature

            result = verify_pdf_signature(Path(args.input), ca_file=args.ca,
                                          trust_self_signed=args.trust_self_signed)

            def _verify_msg(r):
                signatures = r.get("signatures") or []
                if not r.get("signed"):
                    return "未发现数字签名"
                parts = []
                for sig in signatures:
                    verdict = "可信" if sig.get("trusted") else "不可信"
                    intact = "完整" if sig.get("intact") else "已损坏"
                    modified = "签署后被修改" if sig.get("modified_after_signing") else "签署后未修改"
                    parts.append(f"#{sig.get('index')} {sig.get('signer') or '未知签名者'}: "
                                 f"{intact}, {verdict}, {modified}")
                return f"发现 {len(signatures)} 个签名 — " + "；".join(parts)

            _core_out(args, result, _verify_msg)

        elif args.command == "self-signed-cert":
            from core.security import create_self_signed_pfx

            password = _resolve_pfx_password(args.password)
            result = create_self_signed_pfx(Path(args.output), password,
                                            common_name=args.cn, days=args.days)
            _core_out(args, result, lambda r: (
                f"已生成自签名证书 {r.get('output')}（PEM: {r.get('pem_path')}；"
                "自签名默认不被第三方信任）"))

        # ── v2.1.0：对比 / 表单 ───────────────────────────
        elif args.command == "compare":
            from core.compare import compare_pdfs

            result = compare_pdfs(args.input[0], args.input[1],
                                  output=args.output, mode=args.mode,
                                  max_pages=args.max_pages, dpi=args.dpi)

            def _compare_msg(r):
                if r.get("identical"):
                    return "两个 PDF 完全相同（无差异）"
                summary = r.get("summary") or {}
                return (f"发现差异：新增页 {summary.get('pages_added', 0)} / "
                        f"删除页 {summary.get('pages_removed', 0)} / "
                        f"修改页 {summary.get('pages_modified', 0)}；"
                        f"词 +{summary.get('words_added', 0)} / "
                        f"-{summary.get('words_removed', 0)}"
                        + (f" → {r.get('report')}" if r.get("report") else ""))

            _core_out(args, result, _compare_msg)

        elif args.command == "fill-form":
            from core.forms import fill_pdf_form

            values = _load_json_file(args.values, "表单值")
            result = fill_pdf_form(Path(args.input), Path(args.output), values,
                                   flatten=args.flatten)
            _core_out(args, result, lambda r: (
                f"已填写 {len(r.get('filled') or {})} 个字段"
                f"（共 {r.get('field_count', 0)} 个）→ {r.get('output')}（原文件未修改）"))

        elif args.command == "add-page-numbers":
            pages = (parse_page_ranges(args.pages, one_based=True)
                     if args.pages and args.pages.strip().lower()
                     not in ("all", "*", "全部", "所有") else None)
            count = PdfOperator.add_page_numbers(
                Path(args.input), Path(args.output), position=args.position,
                start_number=args.start, font_size=args.font_size,
                template=args.template, margin=args.margin, pages=pages)
            msg = f"已为 {count} 页添加页码 ({args.position})"
            _emit(args, "add-page-numbers", msg, {"pages": count})

        elif args.command == "set-metadata":
            fields = {k: v for k, v in (
                ("title", args.title), ("author", args.author),
                ("subject", args.subject), ("keywords", args.keywords),
                ("creator", args.creator), ("producer", args.producer)) if v is not None}
            result = PdfOperator.set_metadata(Path(args.input), Path(args.output), fields)
            _emit(args, "set-metadata",
                  "已更新元数据: " + ", ".join(f"{k}={v}" for k, v in fields.items()),
                  {"metadata": result})

        elif args.command == "nup":
            if args.layout:
                from core.impose import impose_pdf

                result = impose_pdf(Path(args.input), Path(args.output),
                                    layout=args.layout, margin=args.margin,
                                    gap=args.gap, paper=args.paper)
                _core_out(args, result, lambda r: (
                    f"已按 {r.get('layout')} 拼版：{r.get('sheets', 0)} 张纸 / "
                    f"{r.get('sides', 0)} 面"
                    + (f"，补空白页 {r['blank_pages']} 页" if r.get("blank_pages") else "")
                    + f" → {r.get('output')}"))
            else:
                sheets = PdfOperator.nup(Path(args.input), Path(args.output),
                                         per_sheet=args.per_sheet, paper=args.paper)
                _emit(args, "nup",
                      f"已拼版为 {sheets} 张（每张 {args.per_sheet} 页, {args.paper.upper()}）",
                      {"sheets": sheets})

        elif args.command == "insert-pages":
            inserted = PdfOperator.insert_pages(
                Path(args.input), Path(args.source), Path(args.output),
                at=None if args.at < 0 else args.at - 1)
            _emit(args, "insert-pages", f"已插入 {inserted} 页", {"inserted": inserted})

        elif args.command == "extract-pages-fitz":
            pages = parse_page_ranges(args.pages, one_based=True)
            count = PdfOperator.extract_pages(Path(args.input), Path(args.output), pages)
            _emit(args, "extract-pages-fitz", f"已提取 {count} 页", {"extracted": count})

        elif args.command == "delete-pages-fitz":
            pages = parse_page_ranges(args.pages, one_based=True)
            left = PdfOperator.delete_pages(Path(args.input), Path(args.output), pages)
            _emit(args, "delete-pages-fitz", f"已删除 {len(pages)} 页，剩余 {left} 页",
                  {"remaining": left})

        elif args.command == "info":
            info = PdfOperator.get_info(Path(args.input))
            if not info.get("readable", True):
                sys.exit(f"❌ 错误: {info.get('error') or '无法读取 PDF'}")
            print(f"文件: {info['path']}")
            print(f"页数: {info['pages']}")
            print(f"文件大小: {format_bytes(info['size_bytes'])}")
            print(f"是否加密: {'是' if info['encrypted'] else '否'}")
            print(f"标题: {info['title'] or 'N/A'}")
            print(f"作者: {info['author'] or 'N/A'}")
            print(f"主题: {info['subject'] or 'N/A'}")
            print(f"创建者: {info['creator'] or 'N/A'}")
            print(f"生成工具: {info['producer'] or 'N/A'}")

        elif args.command == "merge":
            paths = [Path(p) for p in args.input]
            PdfOperator.merge(paths, Path(args.output))
            print(f"✅ 已合并 {len(paths)} 个文件 → {args.output}")

        elif args.command == "split":
            outputs = PdfOperator.split(Path(args.input), Path(args.output))
            print(f"✅ 已拆分 {len(outputs)} 份 → {args.output}")

        elif args.command == "extract-text":
            PdfOperator.extract_text(Path(args.input), Path(args.output))
            print(f"✅ 文本已提取 → {args.output}")

        elif args.command == "extract-images":
            count = PdfOperator.extract_images(Path(args.input), Path(args.output))
            print(f"✅ 已提取 {count} 张图片 → {args.output}")

        elif args.command == "to-images":
            dpi = _validate_dpi(args.dpi)
            if args.pages:
                from core.deep_read import render_pages

                result = render_pages(Path(args.input), pages=args.pages, dpi=dpi,
                                      output_dir=args.output)
                _core_out(args, result, lambda r: (
                    f"已渲染 {len(r.get('images') or [])} 页 ({dpi} DPI) → {args.output}"))
            else:
                count = PdfOperator.to_images(Path(args.input), Path(args.output),
                                              dpi=dpi)
                print(f"✅ 已转换 {count} 页为图片 ({args.dpi} DPI) → {args.output}")

        elif args.command == "from-images":
            paths = [Path(p) for p in args.input]
            PdfOperator.from_images(paths, Path(args.output))
            print(f"✅ 已将 {len(paths)} 张图片合并 → {args.output}")

        elif args.command == "compress":
            result = PdfOperator.compress(Path(args.input), Path(args.output),
                                          mode=args.mode)
            print(f"✅ 压缩完成 [{args.mode}]: {result['before_bytes']:,} → "
                  f"{result['after_bytes']:,} 字节 ({result['ratio']:.1f}% 减小) "
                  f"→ {args.output}")

        elif args.command == "watermark":
            PdfOperator.watermark(Path(args.input), Path(args.watermark), Path(args.output))
            print(f"✅ 水印已添加 → {args.output}")

        elif args.command == "encrypt":
            PdfOperator.encrypt(Path(args.input), Path(args.output), args.password)
            print(f"✅ 已加密 → {args.output}")

        elif args.command == "decrypt":
            PdfOperator.decrypt(Path(args.input), Path(args.output), args.password)
            print(f"✅ 已解密 → {args.output}")

        elif args.command == "rotate":
            PdfOperator.rotate(Path(args.input), Path(args.output),
                               args.angle, args.pages)
            print(f"✅ 已旋转 → {args.output}")

        elif args.command == "to-word":
            pages = PdfOperator.to_word(Path(args.input), Path(args.output))
            print(f"✅ 已转换 {pages} 页 → {args.output}")

        elif args.command == "to-ppt":
            pages = PdfOperator.to_ppt(Path(args.input), Path(args.output),
                                       dpi=_validate_dpi(args.dpi))
            print(f"✅ 已转换 {pages} 页 → {args.output}")

        elif args.command == "to-excel":
            sheets = PdfOperator.to_excel(Path(args.input), Path(args.output))
            print(f"✅ 已提取 {sheets} 个工作表 → {args.output}")

        elif args.command in ("delete-pages", "rotate-pages", "move-pages",
                              "extract-pages", "page-undo", "page-redo",
                              "page-history", "page-list"):
            from core.page_editor import PdfPageEditor

            def _parse_pages(pages_str: str, total: int) -> list[int]:
                """页码范围 → 0-based 序号列表（复用 core.utils 的解析器）。"""
                try:
                    return parse_page_ranges(pages_str, total=total, one_based=True)
                except ValueError as e:
                    sys.exit(f"❌ 错误: {e}")

            def _json_output(success: bool, op: str, msg: str, data=None, error=None, code=None):
                import json
                out = {"success": success, "operation": op, "message": msg}
                if data: out["data"] = data
                if error: out.update({"error": error, "code": code})
                print(json.dumps(out, ensure_ascii=False))

            input_path = Path(args.input)
            # Omitting -o edits the file in place. That is not just convenience:
            # the undo journal is keyed to the document, so an in-place edit is
            # the only form the next `page-undo` invocation can still reverse.
            output_path = (Path(args.output)
                           if getattr(args, "output", None) else input_path)
            editor = PdfPageEditor(input_path)
            # Continue the session recorded by an earlier CLI call so
            # page-undo/page-redo/page-history actually have a history.
            editor.load_journal()

            if args.command == "page-list":
                import json
                pages = []
                for i in range(editor.page_count):
                    rotation = editor.page_rotation(i)
                    pages.append({"index": i + 1, "rotation": rotation})
                if getattr(args, "json", False):
                    print(json.dumps({"success": True, "operation": "list",
                                      "pageCount": editor.page_count, "pages": pages},
                                     ensure_ascii=False))
                else:
                    print(f"总页数: {editor.page_count}")
                    for p in pages:
                        rot = f" (旋转 {p['rotation']}°)" if p['rotation'] else ""
                        print(f"  第 {p['index']} 页{rot}")
                editor.close()
                return

            if args.command == "page-history":
                import json

                states = editor.history
                cursor = editor.history_cursor
                if getattr(args, "json", False):
                    print(json.dumps({"success": True, "operation": "history",
                                      "history": [s["desc"] for s in states],
                                      "cursor": cursor, "count": len(states)},
                                     ensure_ascii=False))
                else:
                    if not states:
                        print("  (空 — 还没有记录任何编辑)")
                    for i, item in enumerate(states):
                        marker = "  ← 当前" if i == cursor else ""
                        print(f"  {i + 1}. {item['desc'] or '(初始状态)'}{marker}")
                editor.close()
                return

            total = editor.page_count

            if args.command == "delete-pages":
                pages = _parse_pages(args.pages, total)
                if not pages:
                    editor.close()
                    sys.exit(f"❌ 错误: --pages 没有匹配任何页面 (共 {total} 页)")
                editor.delete_pages(pages)
                msg = f"已删除 {len(pages)} 页"
            elif args.command == "rotate-pages":
                pages = _parse_pages(args.pages, total)
                if not pages:
                    editor.close()
                    sys.exit(f"❌ 错误: --pages 没有匹配任何页面 (共 {total} 页)")
                editor.rotate_pages(pages, args.degrees)
                msg = f"已旋转 {len(pages)} 页 ({args.degrees}°)"
            elif args.command == "move-pages":
                source = _parse_pages(args.source, total)
                if not source:
                    editor.close()
                    sys.exit(f"❌ 错误: --source 没有匹配任何页面 (共 {total} 页)")
                target = args.target - 1
                editor.move_pages(source, target)
                msg = f"已移动 {len(source)} 页到位置 {args.target}"
            elif args.command == "extract-pages":
                pages = _parse_pages(args.pages, total)
                if not pages:
                    editor.close()
                    sys.exit(f"❌ 错误: --pages 没有匹配任何页面 (共 {total} 页)")
                editor.extract_pages(pages, output_path)
                editor.close()
                msg = f"已提取 {len(pages)} 页 → {output_path}"
                if getattr(args, "json", False):
                    _json_output(True, args.command, msg, {"extracted": len(pages)})
                else:
                    print(f"✅ {msg}")
                return
            elif args.command == "page-undo":
                desc = editor.undo()
                if not desc:
                    editor.close()
                    sys.exit("❌ 错误: 没有可撤销的操作（历史记录为空或已丢失）")
                msg = f"撤销: {desc}"
            elif args.command == "page-redo":
                desc = editor.redo()
                if not desc:
                    editor.close()
                    sys.exit("❌ 错误: 没有可重做的操作")
                msg = f"重做: {desc}"

            # Order matters: the journal must be recorded while the editor still
            # points at its input, otherwise saving to a new -o path would move
            # the journal key and the history would be written to a fresh journal
            # that the next invocation never reads.
            if args.command in ("delete-pages", "rotate-pages", "move-pages",
                                "page-undo", "page-redo"):
                editor.save_journal()
            if output_path and args.command != "extract-pages":
                editor.save(output_path)
            editor.close()

            if getattr(args, "json", False):
                _json_output(True, args.command, msg)
            else:
                print(f"✅ {msg}")

    except Exception as e:
        sys.exit(f"❌ 错误: {e}")


if __name__ == "__main__":
    main()
