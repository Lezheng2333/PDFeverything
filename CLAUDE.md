# PDFEVERYTHING — Claude Code 备忘录

## 🎯 Core Philosophy (设计铁律)

每行代码、每个设计决策必须服务于五个核心指标：

| # | 指标 | 英文 | 铁律 |
|---|---|---|---|
| 1 | **清爽** | Clean | 界面零杂乱，按钮数量最小化，视觉噪音最低。阅读模式比操作模式更突出。 |
| 2 | **简约** | Minimal | 一个按钮能完成的事不用两个。合并面板只有 `[Merge→]` 一个按钮。底栏只在需要时出现。 |
| 3 | **全面** | Comprehensive | 30+ 项 PDF 操作、6 种格式互转、3 通道（GUI/CLI/MCP）、2 种阅读模式 + 侧栏（目录/搜索）、18 项 Studio 工具。不多不少，刚好够用。 |
| 4 | **速度快** | Fast | 打开 <0.2s（窗口化渲染，与页数无关），模式切换瞬间（缓存命中小于 5ms），滚轮缩放 60fps，网格框选 0.01ms/事件。 |
| 5 | **轻量化** | Lightweight | 发布包约 73MB（macOS zip，v2.1.0 实测 72.7MB）/ Windows 安装包（v2.1.0 由 CI 实测，预算 ≤100MB），缓存按可见窗口增长（上限 128–400MB），不依赖外部运行时、不捆绑语义模型。PyMuPDF=C 内核，Qt=C++ 内核。 |

> ⚡ 每次修改前自问：**我是在让软件更清爽、更简约、更全面、更快、更轻吗？** 如果答案是"不是"，换方案。

## 项目信息

- **语言**：Python 3.11+（v2.1.0 起因 pyHanko 0.38 下限；打包仍用 python.org 3.14）
- **GUI 框架**：PyQt6
- **主入口**：`main.py`（GUI/CLI/MCP 三模式自动切换）
- **运行命令**：
  ```bash
  python main.py                          # GUI
  python main.py merge -i a.pdf -o out.pdf # CLI
  python main.py -h                        # 帮助
  python main.py --mcp                     # MCP 服务器
  ```
- **macOS 打包**：`python build_macos.py`（预检 → PyInstaller → 签名 → 全包 Mach-O 审计 → zip）
  - 必须用 **python.org 官方 Python**（universal2，基线 macOS 11），不能用 Homebrew / pyenv：
    pyenv 编译的解释器继承构建机系统版本，会把 App 的最低系统悄悄抬到新版本（2.0.1 的 issue #1）
  - 脚本会校验 Python / Qt / 各 wheel 的实际 `minos` ≤ `--min-macos`，构建后再逐文件审计；
    审计不通过直接失败，不会产出 zip
  - 手动复核：`.venv/bin/python -m core.compat dist/PDFeverything.app --max-macos 13.0`
- **Windows 打包**：`python build_windows.py`（在 Windows 上运行，产出免安装 exe + 安装包）
  没装 Inno Setup 6 时自动跳过安装包那步；`--skip-deps` / `--exe-only` 见 `README_WINDOWS.md`
- **Windows 安装包**：`installer_windows.iss`（Inno Setup 6），本机无法交叉编译——
  PyInstaller 不支持从 macOS 构建 Windows 产物，只能用
  `.github/workflows/build-windows-installer.yml`（windows-latest，`gh workflow run` 触发）
- **GitHub 仓库**：`Lezheng2333/PDFeverything`

## 上下文恢复

- 每次对话开始或 compact 之后，必须阅读 `DEVELOPMENT_LOG.md` 了解最新开发进展和最近版本变更
- 阅读本文件中的"项目结构"、"关键架构决策"和"类结构"理解代码组织方式

## 当前开发状态

### 最新版本：v2.1.0（深度检索 + 安全编辑，CLI/MCP 交付 · M1）
- M1 范围：新能力只走 CLI + MCP，**GUI 未接新入口**（gui/ 零改动，M2 再做）。
- 新增 10 个 core 模块（+ 共享契约 `core/errors.py`）：`paths` / `coords` / `search_cache` /
  `deep_read` / `tables` / `urlfetch` / `security` / `compare` / `forms` / `impose`。
- 深度检索：SQLite FTS5 + 自建「单字 + 二元组」CJK tokenizer；`keyword` / `hybrid` / `semantic`
  三模式，hybrid 用 RRF(k=60) 融合可选远程 embedding；未配置端点时 semantic 返回
  `semantic_unavailable`、hybrid 降级并带 `degraded`。
- 结构化读取：`read_pages_structured`（文本 / 真实 PNG 图片路径 / 表格 / 区域 / TOC 摘要）、
  `render_pages`（150 DPI、路径或预算内 base64，给视觉模型）。
- 安全编辑：真涂黑（`apply_redactions` + 重开验证）、pyHanko PAdES-B 签名/验证
  （`intact`/`valid`/`trusted`/`bottom_line`/`coverage`/`modified_after_signing`）、自签名证书、
  AcroForm 填写、原生 compare（文本 difflib + 像素 diff）、2x1/2x2/booklet 拼版。
- URL 读取：仅 HTTPS:443、全 IP 校验 + 连接固定 IP、逐跳重定向重校验、默认不落盘。
- 依赖只新增 **pyhanko**（MIT）；GPL 的 `py-pdf-compare` 已否决（PyPI 元数据写 MIT，
  wheel 内 LICENSE 实为 GPL-3.0），compare 为原生实现。
- MCP 工具 **29 → 40**；CLI 新增 11 命令；源码最低 Python 3.11；macOS 仍声明并审计 13.0。
- 测试：**12 套 897 项**（基线 566 + 新增 331）；macOS zip 72.7MB、136 个 Mach-O 审计通过。
- 发布：GitHub Release v2.1.0（macOS zip + Windows 安装包 + SHA256SUMS）。

### v2.0.3（Office 自动化 TCC 授权不再卡死）
- 根因：macOS 首次向 Word/PPT/Excel 发 Apple Event 会弹「自动化」授权框，`osascript`
  会阻塞到用户响应；无人点击时旧代码要等满 300 秒（PR #2 报告）。
- 2.0.3：每次 AppleScript 转换前做 6 秒 TCC 探测，失败立即回退内置渲染；主转换上限
  300s → 90s；Office 可用性探测改用 LaunchServices（`id of app`），不再启动 Office、
  不再弹授权框（GUI 探测 30s → ~0.1s）。
- 未直接合并 PR #2：其 `script.format(...)` 会把路径拼进脚本，重新引入 AppleScript
  注入（v2.0.1 已修）；且 spec 把最低系统改回 14.0、build_macos.sh 与 2.0.2 的构建链冲突。
- 新回归 4 项（`tests/test_core.py` TCC 段），全套 566 项。

### v2.0.2（macOS 26 / Apple 芯片兼容修复）
- 根因：2.0.1 的 bundle 实际要求 macOS 27（pyenv Python 26.0 + Homebrew OpenSSL 27.0 + pikepdf 14.0），
  Info.plist 却写 11.0；dyld 在 macOS 26 上直接拒绝加载 → issue #1。
- 2.0.2：python.org universal2 Python 构建、移除 pikepdf（无损压缩改走 MuPDF）、显式 arm64、
  `LSMinimumSystemVersion = 13.0`（Qt 6.11 基线，Qt 6.12 会抬到 14.4，故 requirements 钉 `<6.12`）。
- 新模块：`build_macos.py`（预检/签名/审计/打包）、`core/compat.py`（Mach-O 解析、`--doctor`、崩溃日志）。
- 新回归：`tests/test_macos_compat.py` 40 项；全套 562 项；`docs/MACOS_COMPAT.md` 记录诊断与构建。

### v2.0.1（Studio + 三套配色，双平台发布）
- 全新原生 Studio 工作台、明暗主题、文档队列、18 项可搜索工具、⌘/Ctrl+K 快捷命令。
- 三套配色：森林绿 / 暖樱红 / 翡冷翠蓝，均含明暗变体，Settings → 配色方案，QSettings 记忆。
- 阅读欢迎页与最近文档、点击页码跳转、处理结果直达；旧阅读器渲染与三通道引擎保持兼容。
- 新模块：`gui/theme.py`（统一设计系统）、`gui/workspace.py`（插画、工具库、命令面板）、`gui/printing.py`（Qt 原生打印）。
- 新回归：`tests/test_studio.py` 25 项；连同既有套件共 522 项通过。
- 已发布 GitHub Release v2.0.1；本地 `PDFeverything.app` 与 Windows 安装包均为 2.0.1；验收范围见 `docs/RELEASE_QA_2.0.1.md`。

### v1.9.0 引擎能力（继续保留）
- 📖 **PDF 阅读器**：两模式（Scroll 连续滚动 / Grid 3 列缩略图）+ 可折叠侧栏（目录 / 搜索结果）
  - **窗口化渲染**：只渲染可见页 ±3 的环形窗口，1000 页文档与 3 页文档打开成本相同
  - **矢量级画质**：精确分辨率渲染（无 SSAA/无 downscale），MuPDF 原生子像素 AA
  - **HiDPI 原生**：`devicePixelRatio` 驱动渲染矩阵 + `setDevicePixelRatio` 1:1 像素映射
  - 两阶段缩放：Pass 1 瞬时像素拉伸 (<5ms) + Pass 2 精确分辨率渲染 (40ms)
  - LRU OrderedDict 缓存，内存上限按机器自适应（物理内存 1/4，钳制 128–400MB），
    两级淘汰 + 当前渲染窗口驻留保护（v1.9.0 修正了原先上限失效与 4 倍高估的问题）
  - 🔍 全文搜索：命中高亮绘制进位图、侧栏结果列表、⌘F 查找栏（大小写/整词/上下文）
  - 📑 目录侧栏 + 🔁 阅读位置记忆（按文件记录页码与缩放）
  - ⌨️ 快捷键：⌘F 查找 / ⌘B 侧栏 / ⌘+ ⌘− 缩放 / ⌘0 ⌘1 适应 / ⌘G 上下一个 / ←→ 翻页
  - 触控板捏合缩放、拖放打开、欢迎页、双击切换适应模式
- GUI 中英文双语切换（Settings → Language）
- 22 个 `PdfOperator` 核心操作 + 页面编辑 / 搜索 / 目录 / 打印，6 种格式转换，三通道（GUI / CLI / MCP）共享同一实现，MCP 暴露 40 个工具
- macOS + Windows 双平台 onedir/onefile 发布
- 液态玻璃艺术风格 1024px 应用图标

### 开发路线
```
✅ CLI原型 ✅ Core重构 ✅ PyQt6 GUI ✅ macOS/Windows发布
✅ i18n双语 ✅ Windows COM ✅ MCP服务器 ✅ PDF反向转换
✅ 批量处理 ✅ 鲁棒性加固 ✅ PDF阅读器 ✅ LRU缓存
✅ 两级缓存淘汰 ✅ 矢量级画质(精确解析度+MuPDF原生AA)
✅ v1.5.0 正确性大修(窗口化渲染/协作取消/CJK/加密/压缩档位) ✅ 回归测试套件
✅ v1.6.0 阅读器搜索+目录侧栏+阅读位置记忆 ✅ v1.7.0 页码/元数据/N-up/插入页面
✅ v1.8.0 界面清爽化(转换菜单/文件列表汇总)
✅ v1.9.0 QA 加固(19 缺陷修复 + 缓存上限/布局/惰性渲染提速)
✅ v2.0.0 Studio工作台/主题/工具搜索/快捷命令/最近阅读/结果入口
✅ v2.0.1 三套配色/旧格式明确报错/压缩与 MCP 修复/文档元数据保留 => 双平台发布
✅ v2.1.0 深度检索(FTS5+CJK)/结构化读取/URL 安全读取/真涂黑/PAdES 签名验证/原生对比/表单/拼版 => CLI+MCP 交付
```

### 测试
```bash
# 既有 8 套
.venv/bin/python tests/test_core.py    # 核心 / CLI / MCP / TCC / 40 工具  148 项
QT_QPA_PLATFORM=offscreen .venv/bin/python tests/test_gui.py     # Worker / 批量 / 对话框  70 项
QT_QPA_PLATFORM=offscreen .venv/bin/python tests/qa_reader.py    # 阅读器 QA  38 项
QT_QPA_PLATFORM=offscreen .venv/bin/python tests/test_reader.py  # 阅读器综合  85 项
.venv/bin/python tests/qa_adversarial.py                         # 鲁棒性/准确性 170 项
QT_QPA_PLATFORM=offscreen .venv/bin/python tests/qa_reader_defects.py  # 阅读器缺陷 37 项
QT_QPA_PLATFORM=offscreen .venv/bin/python tests/test_studio.py  # Studio 工作流 25 项
.venv/bin/python tests/test_macos_compat.py                      # Mach-O 审计 / doctor 40 项

# v2.1.0 新增 4 套
.venv/bin/python tests/test_deep_read.py       # 索引 / CJK / TOC / 语义桩 / 结构化读取  55 项
.venv/bin/python tests/test_secure_edit.py     # 涂黑 0/90/180/270 / PAdES 签验篡改 / alpha  63 项
.venv/bin/python tests/test_urlfetch.py        # SSRF / DNS rebinding / 重定向 / 大小上限  25 项
.venv/bin/python tests/test_forms_compare.py   # 表单 / 对比 / 拼版  141 项
```
发布前十二套门禁必须全绿；改动阅读器或 core 后必须连同对抗性套件一起跑。
当前全套 **897 项**（148 + 70 + 38 + 85 + 170 + 37 + 25 + 40 + 55 + 63 + 25 + 141）。

注：tests/qa_adversarial.py 里的每条探针失败时会打印具体证据，可直接据此定位；
tests/qa_reader_defects.py 中每项都对应 v1.9.0 的一个已修缺陷，修复前必然失败；
tests/test_urlfetch.py 的 25 项默认含 1 项公网冒烟（`PDFE_NET_TESTS=1` 才实跑，否则计 skip）。

### 已知脆弱点补充（v1.5.0+）
- **reader 窗口化渲染**：只渲染可见页 ±3，新增页面渲染入口必须走 `_schedule_render_visible`，
  否则懒渲染环形队列不会重新布防
- **搜索高亮**：命中矩形是 PDF 坐标，绘制时按 `zoom × dpr` 换算；命中页缓存需先失效
  （`_invalidate_pages`）再重绘，否则高亮不会出现
- **page_editor 撤销**：CLI 的撤销依赖 `journal_dir()` 持久化历史，`_journal_init()`
  必须在**改动之前**调用，否则第一次编辑无法撤销；`save()` 必须带 `garbage/clean`
- **`to_word` block 元组**：PyMuPDF 返回 `(x0,y0,x1,y1,text,block_no,block_type)`，
  字段顺序写错会静默丢文字
- **MCP stdout**：任何 `print()` 都会污染 JSON-RPC 流，已全局屏蔽 PyMuPDF 提示，
  新增第三方库调用需注意

### 已知脆弱点补充（v1.9.0+）
- **reader 缓存淘汰**：`_cache_put` 是两级淘汰（先非 base，再屏幕外 base），
  `_protected_pages` 必须由 `_queue_lazy_pre_render` 更新，否则当前页 base 会被淘汰，
  Pass 1 缩放失去源位图而退化为重新渲染
- **reader 网格命中测试**：网格标签的事件坐标是**标签局部**坐标，
  绝不能把 `e.position()` 传给按容器坐标实现的 `_grid_page_at_pos`；
  页面索引必须由布局循环传入（`_make_grid_press(orig, pi)`）
- **reader 文档句柄**：`PdfPageEditor.move_pages` / `undo` / `redo` 会关闭并重建
  `fitz.Document`，阅读器必须重新读取 `self._page_editor.doc`；
  任何在 Qt 槽函数里逃逸的异常都会让 PyQt6 直接 abort 进程
- **page_editor 日志身份**：`journal_dir()` 一旦解析就固定（`_journal_dir`），
  身份来自 identity sidecar（路径哈希 → key），不能用 mtime/大小/inode 现算——
  就地保存会换 inode，现算会立刻丢失刚写入的历史
- **page_editor 保存顺序**：CLI 必须先 `save_journal()` 再 `save(output)`，
  否则输出路径会改变日志键，历史写进另一本日志
- **`_pixmap_bytes`**：Qt6 的 `QPixmap.width()` 已是设备像素，绝不能再乘 dpr²
- **加密 PDF**：新增操作入口必须调用 `_reject_if_encrypted()`，否则会泄漏
  pypdf/MuPDF/pikepdf 的内部错误文本
- **Windows CLI 输出编码**：onefile + GUI 子系统（console=False）的 exe 里 stdout 用的是
  本地代码页（英文系统 cp1252/cp437），打印中文会 `UnicodeEncodeError`，而 windowed 模式
  把未捕获异常变成报错弹窗 → 进程卡死（`PDFeverything.exe -h` 就是这样）；
  靠 `core.utils.make_output_encoding_safe()` 降级为 "?"，`main.py` / `pdf_tool.py`
  两个入口都在打印前调用它——新增入口必须照做，新增中文 print 也要注意
- **Windows 安装包路径**：`installer_windows.iss` 默认装到 `C:\Program Files\PDFeverything`，
  README.md（中英两处）+ mcp/README.md 的 MCP 配置写死了这个路径，改安装目录要同步改三处

### 已知脆弱点补充（v2.1.0+）
- **PyMuPDF 1.28 stdout 污染**：1.28 的 `fitz` shim 会把弃用提示打到 **stdout**
  （v2.1.0 冻结包实测），直接破坏 CLI `--json` 与 MCP JSON-RPC。已双保险：
  `requirements.txt` 钉 `PyMuPDF<1.28.0`，且 `main.py` / `pdf_tool.py` / `mcp/server.py` /
  `core/__init__.py` 在**任何 import fitz 之前** `setdefault("PYMUPDF_MESSAGE", "fd:2")`
  把 PyMuPDF 消息改道 stderr。新增入口必须先做这一步。
- **CJK tokenizer**：索引与查询必须走同一个 `search_cache.tokenize()`（单字 + 二元组）；
  FTS5 内置 `unicode61` 把整段中文当一个 token、`trigram` 不支持 2 字查询，都不能用。
- **归一化坐标 / 旋转**：公开 API 用 0–1 显示页坐标（左上原点），PyMuPDF 编辑 API 用未旋转
  坐标；必须经 `core.coords`（`derotation_matrix`），0/90/180/270 都有单测。MCP 返回的
  `rects` 是**未旋转 PDF 点**（与 `search_for` 一致）。
- **pyHanko（PAdES）**：`trust_roots` 必须是 `asn1crypto.x509.Certificate`（传
  cryptography 证书或 DER bytes 会 AttributeError）；多证书 PEM 先按
  `-----BEGIN CERTIFICATE-----` 拆块再转 DER；**禁用 `skip_diff=True`**（会让被篡改文档
  `bottom_line=True`）；`sign_pdf` 内部 `asyncio.run`，不能在事件循环里调用；
  `SimpleSigner.load_pkcs12` 密码错时返回 **None** 而不抛异常。
- **涂黑验证**：`apply_redactions` 后必须**重新打开输出**并用同一归一化区域验证文本为空
  （`redaction_incomplete` 分支）；输入输出同路径必须拒绝；写文件走同目录 mkstemp +
  `os.replace`，失败清理临时文件。
- **URL SSRF**：连接必须固定到已校验的 IP（防 DNS rebinding），每一跳重定向重新校验
  scheme/host/全部 IP，禁止 https→http 降级；不读取代理环境变量（`http.client` 直连）。
- **缓存隐私**：FTS 索引存 PDF 全文文本，目录 0700 / DB 0600；`cache-status` 的本地路径
  不要转发给远端 agent；测试用 `PDFE_DATA_DIR` 指向临时目录隔离。
- **GPL 审计**：PyPI 的 `License:` 字段不可信——`py-pdf-compare` 元数据写 MIT，wheel 内
  LICENSE 实际是 GPL-3.0。不得重新引入该包，也不得复制/翻译其代码；其同类 AGPL/ GPL
  项目只能「只读思路」。
- **`pdf_outline` 页码**：v2.1.0 起统一 1-based（与既有 `OutlineEntry.as_dict()` 一致）。
- **测试用缓存目录**：`test_core.py` 等测试会给 MCP 调用设置 `PDFE_DATA_DIR`；在受限沙箱里
  直接跑 CLI 的 `search`/`cache-*` 若无法写 `~/Library/Application Support`，先设
  `PDFE_DATA_DIR=/tmp/...`。

### 已知脆弱点（修改前必须理解上下文）
- **Reader 缓存键**：`z:1.000` 是 100% base 键，`_cache_put` 的两级淘汰必须**最后**才丢它（v1.9.0 起不再是「永不淘汰」——那会导致缓存无上限增长）；修改 `_zoom_key` 格式会影响所有缓存命中
- **Reader 缩放流水线**：Pass 1 必须从 100% base 出发（`base_key = (pi, "z:1.000")`），不能从 label.pixmap 出发；Pass 2 `_sharp_render` 依赖 `_pending_zoom_pct is not None` 守卫
- **_layout_labels render_missing**：缩放路径必须传 `render_missing=False`，只有 `open_pdf` 传 True；传错会导致 Pass 1 缩放结果被 100% 覆盖
- **_scroll_to_page_top()**：`_set_zoom_pct`、`_apply_fit_mode` 末尾必须调用，否则缩放后滚动位置丢失
- **i18n 接线**：新增按钮/菜单项必须在 `_retranslate_ui()` 中同步添加翻译调用，漏了会导致切语言后按钮变空白
- **MCP 工具计数（v2.1.0 起为 40）**：新增/删除工具必须在 README EN+CN 的所有计数（概览、工具表、MCP 段）、`mcp/README.md` 与 `tests/test_core.py` 的 `len(TOOLS)==40` 同步更新
- **CLI_COMMANDS 集合**：`main.py` 中的 `CLI_COMMANDS` set 决定是否跳过 GUI 启动，新增命令漏加会导致双击 exe 出黑框
- **_run_batch ext 参数**：非 PDF 输出（to-word→.docx / to-ppt→.pptx / to-excel→.xlsx / extract-text→.txt）必须传 ext 参数，否则生成错误后缀文件
- **QSettings 持久化**：`main_window.py` 中的默认输出目录、dpi、语言、主题、配色（`studio_scheme`）、最近文档（`studio_recent`）与处理历史（`studio_history`）等设置通过 QSettings 持久化，修改设置键名会导致用户丢失偏好
- **QSettings 测试隔离**：GUI 测试必须先导入 `tests/settings_isolation.py` 并使用 `gui.i18n.app_settings()`；macOS 下直接 `QSettings("PDFeverything", "PDFeverything")` 会写真实 plist，`setPath(IniFormat)` 无效
- **主题配色**：新增配色必须同时修改 `gui/theme.py` 的 `PALETTES`、`gui/i18n.py` 的 `theme_*` 键与测试；Settings → 配色方案菜单由 `SCHEMES` 自动生成
- **压缩图片流**：`_recompress_images` 必须 `update_stream(..., compress=False)`——新字节已经是 JPEG，再压缩会写成 zlib 却保留 `/DCTDecode`；ColorSpace 按 `im.mode` 选 DeviceGray/DeviceRGB
- **AppleScript 路径**：`_applescript_convert` 用 `on run argv` + `osascript -e ... -- path`；绝不能把路径 `format` 进脚本，否则文件名可注入执行
- **AppleScript / TCC（v2.0.3 起）**：`_applescript_convert` 必须先过 `_automation_granted`
  的短探测再跑长脚本；路径只能经 `osascript` 的 `--` argv 传入，绝不能 `script.format(path)`
  （会重新引入 AppleScript 注入）。缩短/移除探测会让「弹窗无人响应」重新变成长时间卡死
- **macOS 最低系统（v2.0.2 起）**：`LSMinimumSystemVersion` 必须等于全包 Mach-O 的最高
  `LC_BUILD_VERSION.minos`；Python 必须来自 python.org（pyenv / Homebrew 会继承构建机系统）。
  新增原生依赖后必须跑 `python -m core.compat dist/PDFeverything.app --max-macos 13.0`；
  `requirements.txt` 中 PyQt6 钉 `<6.12`（Qt 6.12 基线 macOS 14.4）
- **MCP stdout**：`_send` 必须 `ensure_ascii=True`，`_configure_stdio` 尝试 UTF-8；新增输出不得绕过 `_send`，否则 Windows 代码页会崩

## 项目结构

```
PDFeverything/
├── main.py                  # 入口：GUI / CLI / MCP 三模式路由
├── pdf_tool.py              # CLI 子命令解析 + 分发
├── core/
│   ├── __init__.py
│   ├── utils.py             # 文件分类、编码检测、临时文件、页码范围解析、Office 检测
│   ├── pdf_ops.py           # PdfOperator — 22 个公开 PDF 方法（所有通道共享）
│   ├── search.py            # 全文搜索 + 目录(书签)解析（GUI/CLI/MCP 共用）
│   ├── converters.py        # ConverterRegistry — 6 种格式→PDF 转换器（CJK 字体感知）
│   ├── compat.py           # Mach-O minos 解析 / bundle 审计 / --doctor / 崩溃日志
│   ├── page_editor.py       # 页面编辑 + 快照撤销 + 持久化历史日志
│   └── merger.py            # merge_mixed_files() — 混合文件→统一 PDF 流水线
├── gui/
│   ├── __init__.py
│   ├── main_window.py       # MainWindow — Studio 三空间 + 进度条 + 语言切换
│   ├── theme.py             # 设计系统：配色、排版、控件样式与明暗主题
│   ├── workspace.py         # WorkspaceHero / ToolLibrary / CommandPalette / HistoryDialog
│   ├── printing.py          # Qt 原生打印：选中页顺序、纸张适配、比例保持
│   ├── file_list_widget.py  # FileListWidget — 拖拽列表 + 工具栏 + 保护层
│   ├── workers.py           # BaseWorker(QThread) — 60min 超时 + 优雅取消
│   ├── dialogs.py           # 9 个操作对话框（加密/解密/水印/旋转/压缩/拆分/信息/页码/属性）
│   ├── pdf_reader_widget.py  # PdfReaderWidget — PDF 阅读器（LRU 缓存 + 两阶段缩放）
│   └── i18n.py              # tr() — 360+ 键位中英文翻译表（格式化异常安全）
├── mcp/
│   ├── __init__.py
│   ├── server.py            # MCP JSON-RPC stdio 服务器 — 40 tools
│   └── README.md            # Claude Desktop / Code 配置指南
├── resources/
│   ├── app_icon.icns        # macOS 图标
│   ├── app_icon.ico         # Windows 图标
│   ├── app_icon.png         # Dock / 应用图标
│   ├── app_icon_readme.png  # README 页首图标
│   ├── macos_entitlements.plist # hardened runtime 签名授权
│   ├── ChineseSimplified.isl # Inno Setup 中文向导（vendored）
│   └── LICENSE.txt          # MIT
├── docs/
│   ├── MACOS_COMPAT.md      # macOS 兼容性诊断 / 构建 / 公证
│   ├── DEEP_READ_AND_SECURE_EDIT.md # v2.1.0 深度检索 / 安全编辑用户指南
│   ├── RELEASE_QA_2.1.0.md  # v2.1.0 验收记录
│   ├── RELEASE_QA_2.0.2.md  # 2.0.2 验收记录
│   ├── RELEASE_QA_2.0.1.md  # 2.0.1 验收记录
│   ├── RELEASE_QA_2.0.0.md  # Studio 2.0 历史验收记录
│   └── studio-*.png         # Studio 截图
├── tests/
│   ├── test_core.py         # 核心 / CLI / MCP / i18n
│   ├── test_gui.py          # Worker / 批量 / 对话框
│   ├── qa_reader.py         # 阅读器 QA
│   ├── test_reader.py       # 阅读器综合
│   ├── qa_adversarial.py    # 对抗性探针
│   ├── qa_reader_defects.py # 阅读器缺陷回归
│   ├── test_studio.py       # Studio 工作流 / 打印
│   ├── test_macos_compat.py # Mach-O 审计 / doctor
│   ├── test_deep_read.py    # v2.1.0 深度检索 / 结构化读取
│   ├── test_secure_edit.py  # v2.1.0 涂黑 / 签名 / 验证
│   ├── test_urlfetch.py     # v2.1.0 URL SSRF 防护
│   ├── test_forms_compare.py # v2.1.0 表单 / 对比 / 拼版
│   └── settings_isolation.py # 测试用 QSettings 隔离
├── PDFeverything.spec       # PyInstaller macOS 构建配置（PDFE_MIN_MACOS / PDFE_TARGET_ARCH）
├── build_macos.py           # macOS 唯一构建入口：预检 → 构建 → 签名 → 审计 → 打包
├── build_windows.spec       # PyInstaller Windows onefile 构建配置
├── build_windows.py         # Windows 一键构建脚本（exe + 安装包）
├── build_windows.bat        # Windows 双击启动器
├── installer_windows.iss    # Inno Setup 6 安装包定义（中英双语向导）
├── README_WINDOWS.md        # Windows 构建指南（双语）
├── .github/
│   └── workflows/
│       └── build-windows-installer.yml  # windows-latest CI，产出安装包产物
├── .claude/
│   └── RELEASE_CHECKLIST.md # 预发布检查清单（本地）
├── CLAUDE.md                # 本文件
├── DEVELOPMENT_LOG.md       # 开发日志
├── README.md                # 双语项目文档
└── requirements.txt         # 依赖清单
```

## 架构：三通道模型

```
          ┌─────────┐
          │  main   │
          └────┬────┘
               │
   ┌───────────┼───────────┐
   ▼           ▼           ▼
 GUI模式    CLI模式     MCP模式
   │           │           │
   │    (pdf_tool.py)  (mcp/server.py)
   │           │           │
   └───────────┴───────────┘
               │
               ▼
       core/pdf_ops.py    ← 所有通道共享同一实现
      core/converters.py
       core/merger.py
```

- **GUI**：`main.py` 无参数启动 → `launch_gui()` → PyQt6 QApplication
- **CLI**：`main.py merge -i a.pdf -o out.pdf` → 识别 `CLI_COMMANDS` → 路由到 `pdf_tool.main()`
- **MCP**：`main.py --mcp` → `launch_mcp()` → stdin/stdout JSON-RPC

## 关键架构决策

- **core 层零 GUI 依赖**：`core/` 下所有模块不导入 PyQt，CLI/GUI/MCP 共享
- **Converter 注册表模式**：新增文件格式只需实现 `BaseConverter` → `ConverterRegistry.register()`
- **progress_callback 回调注入**：所有耗时方法接受 `progress_callback(msg, pct)`，GUI 通过 worker 注入，CLI 传 None
- **QSettings 语言持久化**：`gui/i18n.py` 的 `_load_lang()` 读 QSettings，`set_language()` 写入
- **_retranslate_ui() 全局刷新**：语言切换时遍历所有 widget 调用 `tr()` 重新设文本
- **批处理决策**：1 个文件→文件对话框，多个文件→输出目录，通过 `_run_batch()` 统一处理
- **Studio 工具库表驱动**：`gui/workspace.py` 的 `TOOLS` 是工具卡片的唯一清单，新增工具需同步 TOOLS、对应 QAction、i18n 文案与 `_retranslate_ui()`
- **`.app` 二进制即 CLI**：`PDFeverything.app/Contents/MacOS/PDFeverything merge ...` 直接运行 CLI，同一文件三种用法

## 类结构

### core

```
PdfOperator (static methods, 22 个公开方法)
  ├── 查看/合并/拆分: get_info / merge / split
  ├── 提取: extract_text / extract_images
  ├── 图片互转: to_images / from_images
  ├── 优化与安全: compress(lossless|medium|max) / encrypt(AES-256) / decrypt
  ├── 水印: watermark(PDF 叠加) / text_watermark(文字, 支持透明度与角度)
  ├── 旋转: rotate
  ├── 排版与信息: add_page_numbers / set_metadata / nup / insert_pages
  ├── 页面增删: extract_pages / delete_pages（PyMuPDF，保留链接）
  └── 反向转换: to_word / to_ppt / to_excel

core/search.py
  ├── search_pdf() — 命中页/矩形/文字/上下文（大小写、整词、范围、上限）
  └── get_outline() — 书签树（嵌套层级 + 目标页）

core/deep_read.py — search_hybrid / read_pages_structured / get_toc / cache_status / cache_clear / render_pages
core/search_cache.py — tokenize / ensure_indexed / search_keyword / 向量存取 / cache_status / cache_clear / evict
core/security.py — redact_pdf / sign_pdf_visual / sign_pdf_certificate / verify_pdf_signature / create_self_signed_pfx
core/urlfetch.py — fetch_pdf（仅 HTTPS + SSRF 防护，默认不落盘）
core/compare.py — compare_pdfs（text / visual / both → HTML/JSON）
core/forms.py / core/impose.py — fill_pdf_form / impose_pdf

BaseConverter (ABC) → ConverterRegistry
  ├── ImageConverter (.png/.jpg/.gif/...)
  ├── TextConverter (.txt/.md/.json/...)
  ├── WordConverter (.docx/.doc/.rtf) — macOS AppleScript / Windows COM / python-docx 回退
  ├── PowerPointConverter (.pptx/.ppt) — AppleScript / COM / python-pptx 回退
  ├── ExcelConverter (.xlsx/.xls) — AppleScript / COM / openpyxl 回退
  └── PdfPassThroughConverter (.pdf) — 直通

merge_mixed_files() — 混合文件→统一 PDF 流水线
```

### gui

```
MainWindow(QMainWindow)
  ├── QTabWidget — Workspace / Reader / All tools 三空间
  ├── WorkspaceHero / ToolLibrary / CommandPalette / HistoryDialog（gui/workspace.py）
  ├── PdfReaderWidget — 阅读器（LRU 缓存 + 两阶段缩放 + 搜索/目录/编辑/打印）
  ├── FileListWidget — 拖拽列表 + 工具栏 + 保护层
  │     ├── MAX_FILES=200, MAX_SIZE_BYTES=500MB
  │     ├── add_files / get_file_paths / retranslate_ui
  │     └── 工具栏按钮 / 右键菜单 / 外部拖入
  ├── BaseWorker(QThread) — MAX_RUNTIME_SECONDS=3600
  │     ├── progress(msg,pct) / finished(result) / error(msg)
  │     └── cancel() — 5s grace → terminate
  ├── EncryptDialog / DecryptDialog
  ├── WatermarkDialog — 文字水印 / PDF 叠加
  ├── RotateDialog — 角度选择 + 页码范围
  ├── CompressDialog — 无损 / 中等 / 最大
  ├── SplitRangeDialog — 每页 / 每N页 / 自定义
  ├── InfoDialog — PDF 元数据显示
  ├── PageNumberDialog — 页码/页眉页脚（模板 + 预览）
  └── MetadataDialog — 文档属性（仅提交改动字段）
```

### mcp

```
TOOLS (40 entries) — JSON-RPC tools/list 响应
_run_tool(name, args) → JSON result string
serve() — stdin/stdout JSON-RPC 主循环（initialize / tools/list / tools/call / shutdown）
```

## 开发日志格式规范

`DEVELOPMENT_LOG.md` 遵循以下格式规则：

1. **标题行**：`Ver X.X.X | YYYY-MM-DD — 简短概括`（不超过一行）
2. **大版本分节**：`----------------------------------------------------------------` 分隔符 + 版本号标题
3. **条目**：全部使用 `- ` 开头，2 空格缩进
4. **顺序**：新功能/优化/enhancement 在前，**BUGFIX 统一在最后**
5. **BUGFIX 格式**：`- BUGFIX: 问题描述 + 修复方法`，与其他条目同级缩进
6. 每个条目尽量控制在一行内，避免不必要的多行展开

## 发布流程

每次发布新版本时，按以下步骤操作：

1. **功能接线检查**（参照 `.claude/RELEASE_CHECKLIST.md`）：
   - 新功能是否在 9 处注册（core > CLI > main.py > MCP > GUI QAction > `gui/workspace.py` TOOLS > i18n > README EN/CN > docs）
   - MCP 工具计数是否与 README EN/CN、`mcp/README.md` 一致
   - 版本字符串是否在 `main.py` / `gui/main_window.py` / `mcp/server.py` / `PDFeverything.spec` / `installer_windows.iss` / README / README_WINDOWS / `mcp/README.md` / docs 全部更新
2. **开发日志**：在 `DEVELOPMENT_LOG.md` 末尾写入新版本条目（遵循本文"开发日志格式规范"）
3. **测试**：
   ```bash
   # 十二套门禁，共 897 项（见上文「测试」）
   python main.py -h                           # CLI 帮助
   python pdf_tool.py <new-command> -i test.pdf -o out   # 新命令
   python -c "from mcp.server import TOOLS; print(len(TOOLS))"  # MCP 工具数 = 40
   ```
4. **macOS 构建**：
   ```bash
   python build_macos.py          # 预检 + 构建 + 签名 + 审计 + zip（失败即中止）
   cp -R dist/PDFeverything.app . && rm -rf build
   ```
5. **打标签并创建 GitHub Release**：
   ```bash
   git tag -a vX.Y.Z -m "PDFeverything vX.Y.Z"
   git push origin vX.Y.Z
   git rev-parse vX.Y.Z          # 必须指向发布提交（曾出现 tag 指向前一版本的情况）
   zip -r /tmp/PDFeverything_macOS_vX.Y.Z.zip PDFeverything.app/
   shasum -a 256 /tmp/PDFeverything_macOS_vX.Y.Z.zip > /tmp/SHA256SUMS.txt
   gh release create vX.Y.Z /tmp/PDFeverything_macOS_vX.Y.Z.zip \
     --title "PDFeverything vX.Y.Z" --notes "..."
   ```
6. **Windows 安装包**（不需要 Windows 机器，走 CI）：
   ```bash
   gh workflow run build-windows-installer.yml
   gh run watch
   gh run download <run-id> -n PDFeverything-Setup -D /tmp/win
   shasum -a 256 /tmp/win/PDFeverything_Setup_vX.Y.Z.exe >> /tmp/SHA256SUMS.txt
   gh release upload vX.Y.Z /tmp/win/PDFeverything_Setup_vX.Y.Z.exe /tmp/SHA256SUMS.txt
   # 重新下载已上传资产，核对 SHA-256 / 大小 / uploaded 状态
   ```
   （也可以在 Windows 上本地构建：`python build_windows.py`，产物同样是
   `PDFeverything_Setup_vX.Y.Z.exe`；推 `v*` 标签会自动触发 CI）
