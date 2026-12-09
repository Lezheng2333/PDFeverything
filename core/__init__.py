# PyMuPDF 1.28+ 的 ``fitz`` shim 会把弃用提示写到 **stdout**。CLI 的 --json 输出与
# MCP 的 JSON-RPC 都走 stdout，这一行会直接破坏它们（冻结包实测）。把 PyMuPDF 的
# 用户消息改道到 stderr；必须在任何 ``import fitz`` 之前设置，所以放在入口最前面。
import os as _os
_os.environ.setdefault("PYMUPDF_MESSAGE", "fd:2")

