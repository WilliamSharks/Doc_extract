"""Local Office rendering for the PDF tools only. Never automate an open Office session."""
from io import BytesIO
from itertools import accumulate
import os
from pathlib import Path
import re
import signal
import subprocess
import sys
import tempfile
import time
from zipfile import ZIP_DEFLATED, ZipFile

from lxml import etree

from backend.pdf_tool_common import checkpoint, pdfium_document, warn


_FILTERS = {".doc": "writer", ".docx": "writer", ".xls": "calc", ".xlsx": "calc",
            ".ppt": "impress", ".pptx": "impress"}
_OLD = {".doc": "WordDocument", ".xls": "Workbook", ".ppt": "PowerPoint Document"}
_OLE = bytes.fromhex("d0 cf 11 e0 a1 b1 1a e1")
_MAX = 50 * 1024 * 1024
_BAD = "文档转换失败，请检查文件格式、密码和完整性。"
_LIMIT = "工作表内容过多，请拆分后重试。"
_NEED_ENGINE = "本机未找到 LibreOffice。请将离线版 LibreOffice 放在工具箱旁，或另存为 DOCX、XLSX、PPTX 并使用内置排版。"
_ACTIVE = "文件包含宏、外部数据或活动内容。请移除这些内容后再转换。"
_FETCH_FIELD = re.compile(r"\b(?:DDEAUTO|DDE|INCLUDEPICTURE|INCLUDETEXT|WEBSERVICE)\b", re.I)
_TIMEOUT = 90


class _Problem(ValueError):
    """Only these conversion diagnostics may be returned to the client."""


def _app_dir():
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parents[1]


def _soffice():
    """Use explicit application locations only, never the upload folder or the shell PATH."""
    path = os.getenv("PDF_TOOLS_SOFFICE")
    if path:
        candidates = [Path(path)]
    else:
        project = _app_dir()
        bases = [project, project.parent / "windows-pack" / "dist" / "offline_pdf"]
        for key in ("ProgramFiles", "ProgramFiles(x86)"):
            if os.getenv(key):
                bases.append(Path(os.environ[key]))
        candidates = [base / "LibreOffice" / "program" / f"soffice.{ext}"
                      for base in bases for ext in ("com", "exe")]
        if os.name != "nt":
            candidates.extend(map(Path, ("/usr/bin/libreoffice", "/usr/bin/soffice",
                                         "/Applications/LibreOffice.app/Contents/MacOS/soffice")))
    for candidate in candidates:
        if (candidate.is_absolute() and not str(candidate).startswith(("\\\\", "//"))
                and candidate.name.lower() in ("soffice", "soffice.exe", "soffice.com", "libreoffice")
                and candidate.is_file()):
            return candidate
    return None


def _private_profile(work):
    profile = work / "p"
    (profile / "user").mkdir(parents=True)
    settings = {
        "Office.Common/Security/Scripting": {
            "MacroSecurityLevel": 3, "DisableMacrosExecution": "true", "DisableActiveContent": "true",
            "BlockUntrustedRefererLinks": "true", "DisablePythonRuntime": "true",
        },
        "Office.Update/Update": {"Enabled": "false", "AutoDownloadEnabled": "false"},
        "Office.Calc/Content/Update": {"Link": 1},
        "Office.Writer/Content/Update": {"Link": 2, "Field": "false", "Chart": "false"},
        "Office.Calc/Formula/Load": {"OOXMLRecalcMode": 1, "ODFRecalcMode": 1},
        "Inet/Settings": {"ooInetProxyType": 2, "ooInetHTTPProxyName": "127.0.0.1",
                          "ooInetHTTPProxyPort": 9, "ooInetHTTPSProxyName": "127.0.0.1",
                          "ooInetHTTPSProxyPort": 9, "ooInetNoProxy": ""},
    }
    xml = ['<oor:items xmlns:oor="http://openoffice.org/2001/registry">']
    for key, values in settings.items():
        xml.append(f'<item oor:path="/org.openoffice.{key}">')
        for name, value in values.items():
            xml.append(f'<prop oor:name="{name}" oor:op="fuse"><value>{value}</value></prop>')
        xml.append("</item>")
    xml.append("</oor:items>")
    (profile / "user" / "registrymodifications.xcu").write_text("".join(xml), encoding="utf-8")
    return profile


def _environment(work):
    env = {k: os.environ[k] for k in ("SYSTEMROOT", "WINDIR", "SYSTEMDRIVE", "LANG", "LC_ALL",
                                      "ProgramFiles", "ProgramFiles(x86)") if os.getenv(k)}
    env.update(dict.fromkeys(("HOME", "TMPDIR", "USERPROFILE", "TEMP", "TMP", "APPDATA", "LOCALAPPDATA",
                             "XDG_CONFIG_HOME", "XDG_CACHE_HOME", "XDG_DATA_HOME"), str(work)))
    env.update(dict.fromkeys(("http_proxy", "https_proxy", "HTTP_PROXY", "HTTPS_PROXY",
                             "ALL_PROXY"), "http://127.0.0.1:9"))
    env.update(SAL_DISABLE_OPENCL="1", SAL_DISABLEGL="1", PATH=os.defpath)
    if os.name == "nt":
        windows = Path(env["SYSTEMROOT"])
        env["PATH"] = os.pathsep.join(map(str, (windows / "System32", windows)))
    else:
        env["SAL_USE_VCLPLUGIN"] = "svp"
    return env


def _stop(process):
    if process.poll() is not None:
        return
    if os.name == "nt":
        # Stop only this private launcher and its converter child, not existing sessions.
        try:
            subprocess.run([str(Path(os.environ["SYSTEMROOT"]) / "System32" / "taskkill.exe"),
                            "/T", "/F", "/PID", str(process.pid)], timeout=5, stdin=subprocess.DEVNULL,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                           creationflags=subprocess.CREATE_NO_WINDOW)
        except (OSError, subprocess.TimeoutExpired):
            pass
    else:
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
    if process.poll() is None:
        process.kill()
    process.wait(timeout=5)


def _convert(program, data, ext, target):
    # Some Windows sandboxes place %TEMP% under a very long path. LibreOffice
    # appends >140 chars under user/extensions which can break creation and cleanup.
    parent = None
    if os.name == "nt" and len(tempfile.gettempdir()) > 60:
        parent = _app_dir()
        if str(parent).startswith("\\\\"):
            raise _Problem("请将离线工具箱放在本机磁盘的较短路径下再试。")
    with tempfile.TemporaryDirectory(prefix=".lo-", dir=parent) as temp:
        work = Path(temp).resolve()
        source = work / ("source" + ext)
        source.write_bytes(data)
        profile = _private_profile(work)
        # Don't provision shared add-ons, dictionaries or remote-help extensions.
        extensions = work / "ext"
        extensions.mkdir()
        output = source.with_suffix("." + target.split(":")[0])
        cmd = [str(program), "-env:UserInstallation=" + profile.as_uri(),
               "-env:BUNDLED_EXTENSIONS=" + extensions.as_uri(),
               "-env:UNO_SHARED_PACKAGES_CACHE=" + extensions.as_uri(),
               "--headless", "--invisible",
               "--nologo", "--nodefault", "--norestore", "--nofirststartwizard",
               "--convert-to", target, "--outdir", str(work), str(source)]
        with subprocess.Popen(cmd, env=_environment(work), cwd=work, stdin=subprocess.DEVNULL,
                              stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                              start_new_session=os.name != "nt",
                              creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)) as process:
            deadline = time.monotonic() + _TIMEOUT
            try:
                while process.poll() is None:
                    checkpoint()
                    if time.monotonic() > deadline:
                        raise _Problem("本地 Office 转换超时，请缩小文件后重试。")
                    try:
                        process.wait(timeout=.15)
                    except subprocess.TimeoutExpired:
                        continue
            finally:
                _stop(process)
        if process.returncode or not output.is_file() or output.is_symlink():
            raise _Problem(_BAD)
        if not 0 < output.stat().st_size <= _MAX:
            raise _Problem("转换结果为空或超过 50 MiB，请拆分后重试。")
        return output.read_bytes()


def _xml(blob):
    node = etree.fromstring(blob, parser=etree.XMLParser(load_dtd=False, no_network=True, resolve_entities=False))
    if node.getroottree().docinfo.doctype:
        raise _Problem(_ACTIVE)
    return node


def _check_fields(root):
    # Restrict Word field *instructions* only. Normal paragraphs, including text
    # describing DDE or macros, must survive conversion.
    instructions = "".join(node.text or "" for node in root.iter("{*}instrText"))
    if _FETCH_FIELD.search(instructions):
        raise _Problem(_ACTIVE)
    for field in root.iter("{*}fldSimple"):
        if any(_FETCH_FIELD.search(value) for value in field.attrib.values()):
            raise _Problem(_ACTIVE)


_WORD_NAMESPACES = ("{http://schemas.openxmlformats.org/wordprocessingml/2006/main}",
                    "{http://purl.oclc.org/ooxml/wordprocessingml/main}")
_REVISIONS = {"ins", "del", "moveFrom", "moveTo", "moveFromRangeStart", "moveFromRangeEnd",
              "moveToRangeStart", "moveToRangeEnd", "pPrChange", "rPrChange", "sectPrChange",
              "tblPrChange", "tblPrExChange", "tblGridChange", "trPrChange", "tcPrChange",
              "cellIns", "cellDel", "cellMerge", "numberingChange", "delText", "delInstrText"}


def _accept_edits(edits):
    """Accept WordprocessingML revisions in the export copy, including table row changes."""
    # Process nested wrappers before their enclosing runs/rows. Never turn deleted
    # instructions or text back into ordinary runs, even for malformed input.
    for node in reversed(edits):
        tag = etree.QName(node).localname
        ns = node.tag[:-len(tag)]
        parent = node.getparent()
        if tag in ("cellDel", "cellMerge"):
            raise _Problem("文档含单元格删除或合并修订，请在原软件副本中接受这些修订后再导出最终版。")
        if tag == "del" and parent.tag == ns + "trPr":
            row = parent.getparent()
            row.getparent().remove(row)
        elif tag == "del" and parent.tag == ns + "rPr" and parent.getparent().tag == ns + "pPr":
            # A deleted paragraph mark joins the paragraph to its successor.
            paragraph = parent.getparent().getparent()
            following = paragraph.getnext()
            if following is not None and following.tag == ns + "p":
                position = 1 if following.find(ns + "pPr") is not None else 0
                following[position:position] = [c for c in paragraph if c.tag != ns + "pPr"]
                paragraph.getparent().remove(paragraph)
            else:
                parent.remove(node)
        elif tag in ("ins", "moveTo"):
            for child in list(node):
                node.addprevious(child)
            parent.remove(node)
        else:
            parent.remove(node)


def _word_part(payload, final, features):
    root = _xml(payload)
    _check_fields(root)
    if any(root.find(".//{*}" + tag) is not None for tag in
           ("footnoteReference", "endnoteReference", "instrText", "fldSimple")):
        features.add("脚注、尾注或动态域")
    edits = [node for node in root.iter() if isinstance(node.tag, str)
             and node.tag.startswith(_WORD_NAMESPACES) and node.tag.rsplit("}", 1)[-1] in _REVISIONS]
    if not edits:
        return payload
    features.add("Word 修订")
    if not final:
        return payload
    _accept_edits(edits)
    # Check again after unwrapping runs as their concatenated instructions can change.
    _check_fields(root)
    return etree.tostring(root, encoding="UTF-8", xml_declaration=True)


def _print_features(name, payload, features):
    """Ask the bundled local renderer to handle features absent from the simple layout."""
    if name == "xl/styles.xml":
        for fmt in _xml(payload).iter("{*}numFmt"):
            code = fmt.get("formatCode", "")
            if ";" in code or re.search(r"[#0?],(?![#0?])", code):
                features.add("分段、隐藏或缩放数字格式")
                break
    elif name == "xl/workbook.xml":
        if any(n.get("name", "").lower() in ("_xlnm.print_titles", "print_titles")
               for n in _xml(payload).iter("{*}definedName")):
            features.add("跨页重复标题")
    elif name.startswith("ppt/slides/") and _xml(payload).find(".//{*}grpSp") is not None:
        features.add("组合图形")


def _page_setup(root, orientation, mode):
    # Preserve styles, chart parts, images, column widths and print areas. Changing
    # only worksheet XML avoids open/save loss of drawings and extension elements.
    ns = "{" + etree.QName(root).namespace + "}"
    if mode != "auto":
        props = root.find(ns + "sheetPr")
        if props is None:
            props = etree.Element(ns + "sheetPr")
            root.insert(0, props)
        fit = props.find(ns + "pageSetUpPr")
        if fit is None:
            fit = etree.SubElement(props, ns + "pageSetUpPr")
        fit.set("fitToPage", "1")
        for name in ("colBreaks", "rowBreaks"):
            for item in root.findall(ns + name):
                root.remove(item)
    if orientation == "auto" and mode == "auto":
        return
    setup = root.find(ns + "pageSetup")
    if setup is None:
        setup = etree.Element(ns + "pageSetup")
        after = {"headerFooter", "rowBreaks", "colBreaks", "customProperties", "cellWatches",
                 "ignoredErrors", "smartTags", "drawing", "legacyDrawing", "legacyDrawingHF",
                 "picture", "oleObjects", "controls", "webPublishItems", "tableParts", "extLst"}
        idx = next((i for i, child in enumerate(root)
                    if isinstance(child.tag, str) and etree.QName(child).localname in after), len(root))
        root.insert(idx, setup)
    if orientation != "auto":
        setup.set("orientation", orientation)
    if mode != "auto":
        setup.attrib.pop("scale", None)
        setup.set("fitToWidth", "1")
        setup.set("fitToHeight", "1" if mode == "single" else "0")


def _check_grid(root):
    """Check sparse rows and merged-cell expansion before normal workbook loading."""
    from openpyxl.utils import range_boundaries
    cells = bottom = right = 0
    for name, attr in (("c", "r"), ("mergeCell", "ref")):
        for node in root.iter("{*}" + name):
            ref = node.get(attr)
            if not ref:
                raise _Problem(_BAD)
            x, y, x2, y2 = range_boundaries(ref)
            if None in (x, y, x2, y2) or not (1 <= x <= x2 <= 128 and 1 <= y <= y2 <= 50000):
                raise _Problem(_LIMIT)
            bottom = max(bottom, y2)
            right = max(right, x2)
            cells += (x2 - x + 1) * (y2 - y + 1)
            if cells > 160000 or bottom * right > 80000:
                raise _Problem(_LIMIT)
    return bottom * right


def _prepare(data, ext, orientation, mode, *, lightweight=False, final=False, features=None):
    """Sanitize a private copy of OOXML before handing it to a renderer."""
    from backend.file_storage import validate_office_archive
    validate_office_archive(BytesIO(data), ext)
    if features is None:
        features = set()
    stream = BytesIO()
    count = 0
    with ZipFile(BytesIO(data)) as archive, ZipFile(stream, "w", compression=ZIP_DEFLATED) as out:
        for info in archive.infolist():
            checkpoint()
            name = info.filename.lower()
            if name.endswith(("vbaproject.bin", "connections.xml")) or "/activex/" in name:
                raise _Problem(_ACTIVE)
            payload = archive.read(info)
            if name.endswith(".rels"):
                root = _xml(payload)
                for link in list(root):
                    target = link.get("Target", "").strip()
                    if (link.get("TargetMode", "").lower() == "external" or ":" in target or
                            target.startswith(("//", "\\"))):
                        root.remove(link)
                payload = etree.tostring(root, encoding="UTF-8", xml_declaration=True)
            elif name.startswith("xl/worksheets/") and name.endswith(".xml"):
                if len(payload) > 32 * 1024**2:
                    raise _Problem(_LIMIT)
                root = _xml(payload)
                if lightweight:
                    if any(re.search(r"&(?:N|\[Pages\])", item.text or "", re.I)
                           for item in root.findall("{*}headerFooter/*")):
                        features.add("页眉页脚总页数")
                    count += _check_grid(root)
                    if count > 80_000:
                        raise _Problem(_LIMIT)
                _page_setup(root, orientation, mode)
                for links in root.findall("{*}hyperlinks"):
                    root.remove(links)
                # Display saved results, never run formulas or fetch live linked values.
                addresses = {False: [], True: []}
                for formula in root.findall(".//{*}c/{*}f"):
                    cell = formula.getparent()
                    cached = bool(cell.findtext("{*}v"))
                    ref = cell.get("r", "")
                    addresses[cached].append(ref if re.fullmatch(r"[A-Z]{1,3}\d{1,7}", ref) else "?")
                    if cached:
                        cell.remove(formula)
                    else:
                        cell.set("t", "str")
                        value = cell.find("{*}v")
                        if value is None:
                            value = etree.SubElement(cell, f"{{{etree.QName(cell).namespace}}}v")
                        value.text = "=" + formula.text if formula.text else "［公式缺少缓存］"
                        cell.remove(formula)
                sheet_id = re.fullmatch(r"xl/worksheets/sheet(\d+)\.xml", name)
                for cached, refs in addresses.items():
                    if not refs:
                        continue
                    sheet = f"工作表文件 {sheet_id[1]}" if sheet_id else "工作表"
                    label = "使用未核验的保存值，可能已过期" if cached else "缺少缓存，仅显示公式或占位提示"
                    sample = "、".join(refs[:7]) + ("…" if len(refs) > 7 else "")
                    warn(f"{sheet} · {sample} 共 {len(refs)} 个公式{label}。本机不执行公式，请复核。")
                payload = etree.tostring(root, encoding="UTF-8", xml_declaration=True)
            elif name.endswith((".xml", ".vml")):
                if b"<!DOCTYPE" in payload:
                    raise _Problem(_ACTIVE)
                if name.startswith("word/"):
                    payload = _word_part(payload, final, features)
                elif name.startswith(("ppt/slidemasters/", "ppt/slidelayouts/")) and name.endswith(".xml"):
                    from backend.pdf_print_slides import _drop_hidden_shapes
                    root = _xml(payload)
                    if _drop_hidden_shapes(root):
                        payload = etree.tostring(root, encoding="UTF-8", xml_declaration=True)
                    tree = root.find("{*}cSld/{*}spTree")
                    if lightweight and tree is not None and any(
                            isinstance(n.tag, str) and etree.QName(n).localname in
                            ("sp", "pic", "grpSp", "graphicFrame", "cxnSp")
                            and n.find("./*/{*}nvPr/{*}ph") is None for n in tree):
                        features.add("母版或版式图形")
                elif lightweight and name.endswith(".xml"):
                    _print_features(name, payload, features)
            out.writestr(info.filename, payload)
            if stream.tell() > _MAX:
                raise _Problem(_LIMIT)
    return stream.getvalue()


def _bands(positions, span):
    """Break only between neighboring rows or columns, never across a glyph."""
    start = 0
    for end in range(1, len(positions)):
        if end > start + 1 and positions[end] - positions[start] > span + 1e-6:
            yield start, end - 1
            start = end - 1
    yield start, len(positions) - 1


def _color(color, default):
    rgb = getattr(color, "rgb", None)
    return "#" + rgb[-6:] if isinstance(rgb, str) and re.fullmatch("[0-9a-fA-F]{8}", rgb) else default


def _print_ranges(data):
    """Refuse print names the built-in engine cannot resolve to fixed cells.

    openpyxl may silently drop dynamic print areas, leaving the entire sheet visible.
    Parse the original definition before deciding to use a full sheet.
    """
    from openpyxl.utils import range_boundaries
    with ZipFile(BytesIO(data)) as source:
        workbook = _xml(source.read("xl/workbook.xml"))
    names = [sheet.get("name") for sheet in workbook.findall("{*}sheets/{*}sheet")]
    result = {}
    unsafe = "简化排版无法可靠确定 Excel 打印区域，已停止导出。请使用本机高保真引擎或设置固定打印区域。"
    area = re.compile(r"\s*(?:(?:'((?:[^']|'')+)'|([^!,']+))!)?"
                      r"(\$?[A-Za-z]{1,3}\$?\d+(?::\$?[A-Za-z]{1,3}\$?\d+)?)\s*(?:,|$)")
    for item in workbook.findall(".//{*}definedName"):
        if item.get("name", "").casefold() not in {"_xlnm.print_area", "print_area"}:
            continue
        index = item.get("localSheetId", "")
        if not index.isdecimal() or int(index) >= len(names):
            raise _Problem(unsafe)
        title = names[int(index)]
        value = (item.text or "").strip().removeprefix("=")
        if not value or title in result:
            raise _Problem(unsafe)
        result[title] = []
        pos = 0
        while pos < len(value):
            match = area.match(value, pos)
            if not match or len(result[title]) >= 32:
                raise _Problem(unsafe)
            origin = (match[1] or match[2] or title).replace("''", "'")
            if origin.casefold() != title.casefold():
                raise _Problem(unsafe)
            bounds = range_boundaries(match[3])
            x, y, right, bottom = bounds
            if not (1 <= x <= right <= 16384 and 1 <= y <= bottom <= 1048576):
                raise _Problem(unsafe)
            result[title].append(bounds)
            pos = match.end()
    return result


def _sheet_margins(out, sheet, page):
    from backend.pdf_office import _font
    from reportlab.pdfbase.pdfmetrics import stringWidth
    alternate = sheet.HeaderFooter
    variant = ("first" if page == 1 and alternate.differentFirst else
               "even" if page % 2 == 0 and alternate.differentOddEven else "odd")
    for kind, y in (("Header", out.h - 22), ("Footer", 17)):
        elements = getattr(sheet, variant + kind)
        for align in ("left", "center", "right"):
            value = getattr(elements, align).text
            if not value:
                continue
            # Do not substitute the converter's temporary file name or local paths.
            value = re.sub(r"&(?:[Pp]|\[Page\])", str(page), value)
            value = re.sub(r"&(?:[Aa]|\[Tab\])", lambda _: sheet.title, value)
            value = out.budget.text(value.replace("&&", "&").replace("\n", " "))
            size = min(9, out.width / (3 * max(1, stringWidth(value, _font(), 1))))
            width = stringWidth(value, _font(), size)
            x = {"left": out.margin, "center": (out.w - width) / 2, "right": out.w - out.margin - width}[align]
            out.line(value, x, y, size)


def _sheet(out, sheet, mode, area, *, picture_data):
    """Render an A4 worksheet when no local desktop engine is needed or available."""
    from openpyxl.utils import column_index_from_string
    from backend.pdf_office import _display, _font, _wrap

    images = []
    if sheet.sheet_format.zeroHeight:
        raise _Problem("工作表默认隐藏所有行，简化排版无法确认打印范围。请改用本机高保真引擎。")
    rows, cols = sheet.max_row, sheet.max_column
    for item in sheet._images:
        at = getattr(item.anchor, "_from", None)
        if at is None or min(at.row, at.col) < 0:
            raise _Problem("图片没有可靠的单元格位置。请改用本机高保真引擎。")
        row, col = at.row, at.col
        rows, cols = max(rows, row + 1), max(cols, col + 1)
        images.append((item, row, col))
    if rows > 50000 or cols > 128 or rows * cols > 80000:
        raise _Problem(_LIMIT)
    widths = [75.] * cols
    for label, dim in sheet.column_dimensions.items():
        start = dim.min or column_index_from_string(label)
        for j in range(start - 1, min(cols, dim.max or start)):
            widths[j] = 0 if dim.hidden else max(32, min(265, (dim.width or 13) * 5.4))
    heights = [18.] * rows
    for i, dim in sheet.row_dimensions.items():
        if 1 <= i <= rows:
            heights[i - 1] = 0 if dim.hidden else max(15, min(365, dim.height or 18))
    if area:
        left, top, right, bottom = area
        widths = [w if left <= j <= right else 0 for j, w in enumerate(widths, 1)]
        heights = [h if top <= i <= bottom else 0 for i, h in enumerate(heights, 1)]
    for item, row, col in images:
        if heights[row] and widths[col]:
            if area:
                end = getattr(item.anchor, "to", None)
                at = item.anchor._from
                if end is not None:
                    within = ((end.col, end.colOff) <= (area[2], 0) and
                              (end.row, end.rowOff) <= (area[3], 0))
                else:
                    extent = item.anchor.ext
                    within = ((extent.cx+at.colOff)/12700 <= sum(widths[col:area[2]]) and
                              (extent.cy+at.rowOff)/12700 <= sum(heights[row:area[3]]))
                if not within or min(at.rowOff, at.colOff) < 0:
                    raise _Problem("打印区域内图片可能跨越边界，已停止简化导出。请改用本机高保真引擎。")
            heights[row] = max(heights[row], min(300, item.height * .75))
            widths[col] = max(widths[col], min(300, item.width * .75))
    x = list(accumulate(widths, initial=0))
    merged, occupied = {}, set()
    for block in sheet.merged_cells.ranges:
        merged[block.min_row - 1, block.min_col - 1] = (block.max_row, block.max_col)
        occupied.update((i - 1, j - 1) for i, j in block.cells)
    canvas = out.canvas
    cells = {}
    for i, row in enumerate(sheet.iter_rows()):
        if i % 100 == 0:
            checkpoint()
        if not heights[i]:
            continue
        for j, cell in enumerate(row):
            if not widths[j] or ((i, j) in occupied and (i, j) not in merged):
                continue
            bottom, right = merged.get((i, j), (i + 1, j + 1))
            value = _display(cell.value, cell.number_format)
            text = out.budget.text(value)
            size = min(24, max(7, cell.font.sz or 10))
            lines = _wrap(text, x[right] - x[j] - 6, size)
            required = 6 + size * 1.25 * len(lines)
            heights[i] = max(heights[i], required - sum(heights[i + 1:bottom]))
            fill = _color(cell.fill.fgColor, "#FFFFFF") if cell.fill.patternType == "solid" else "#FFFFFF"
            align = cell.alignment.horizontal or ("right" if isinstance(cell.value, (float, int)) else "left")
            cells[i, j] = (bottom, right, lines, size, fill, _color(cell.font.color, "#172636"), align)

    y = list(accumulate(heights, initial=0))
    available = out.top - out.margin - 25
    scale = min(1., out.width / max(1, x[-1])) if mode != "auto" else 1.
    if mode == "single":
        scale = min(scale, available / max(1, y[-1]))
    else:
        scale = min(scale, available / max(1, max(heights)))
    first_page = canvas.getPageNumber()
    first = True
    for left, right in _bands(x, out.width / scale):
        for top, bottom in _bands(y, available / scale):
            checkpoint()
            if not first:
                out.new_page()
            first = False
            _sheet_margins(out, sheet, canvas.getPageNumber() - first_page + 1)
            out.line(sheet.title, out.margin, out.top - 14, 13, "#155B73")
            canvas.saveState()
            canvas.translate(out.margin, out.top - 25)
            canvas.scale(scale, scale)
            canvas.setStrokeColor("#BAC8CE")
            canvas.setLineWidth(.35)
            for i in range(top, bottom):
                for j in range(left, right):
                    if (i, j) not in cells:
                        continue
                    end, last, lines, size, fill, fg, align = cells[i, j]
                    X, Y = x[j] - x[left], y[top] - y[i]
                    width = x[min(last, right)] - x[j]
                    height = y[min(end, bottom)] - y[i]
                    canvas.setFillColor(fill)
                    canvas.rect(X, Y - height, width, height, fill=1, stroke=1)
                    text_size = min(size, (height - 4) / (1.25 * len(lines)))
                    if last > right:
                        text_size *= width / (x[last] - x[j])
                    canvas.setFont(_font(), text_size)
                    canvas.setFillColor(fg)
                    for n, line in enumerate(lines):
                        baseline = Y - 2 - (1 + 1.25 * n) * text_size
                        if align in ("center", "centerContinuous"):
                            canvas.drawCentredString(X + width / 2, baseline, line)
                        elif align == "right":
                            canvas.drawRightString(X + width - 3, baseline, line)
                        else:
                            canvas.drawString(X + 3, baseline, line)
            for image, row, col in images:
                if top <= row < bottom and left <= col < right and widths[col] and heights[row]:
                    if image not in picture_data:
                        picture_data[image] = image._data()
                    out.picture(picture_data[image], (x[col] - x[left], y[top] - y[row + 1], widths[col], heights[row]))
            canvas.restoreState()


def _lightweight_excel(data, orientation, mode, budget=None):
    from openpyxl import load_workbook
    from backend.pdf_office import _Budget, _Paper
    from reportlab.lib.pagesizes import A3, A4, A5, LEGAL, LETTER

    print_ranges = _print_ranges(data)
    book = load_workbook(BytesIO(data), data_only=True, keep_links=False)
    try:
        if not print_ranges.keys() <= set(book.sheetnames):
            raise _Problem("工作表名称和打印区域无法匹配。请使用本机高保真引擎。")
        sheets = [sheet for sheet in book.worksheets if sheet.sheet_state == "visible"]
        if not sheets:
            raise _Problem("没有可见的工作表。")
        out = _Paper(budget or _Budget())
        for index, sheet in enumerate(sheets):
            checkpoint(index, len(sheets))
            if index:
                out.new_page()
            direction = orientation
            if direction == "auto":
                direction = sheet.page_setup.orientation or ("landscape" if sheet.max_column > 7 else "portrait")
            setup = sheet.page_setup
            size = {"1": LETTER, "5": LEGAL, "8": A3, "9": A4, "11": A5}.get(str(setup.paperSize), A4)
            out.w, out.h = size[::-1] if direction == "landscape" else size
            out.canvas.setPageSize((out.w, out.h))
            out.width, out.top = out.w - 2 * out.margin, out.h - out.margin
            fit = mode
            page_props = sheet.sheet_properties.pageSetUpPr
            if mode == "auto" and page_props and page_props.fitToPage and setup.fitToWidth == 1:
                fit = "single" if setup.fitToHeight == 1 else "width"
            pictures = {}
            for part, bounds in enumerate(print_ranges.get(sheet.title, [None])):
                if part:
                    out.new_page()
                _sheet(out, sheet, fit, bounds, picture_data=pictures)
        return out.finish()
    finally:
        book.close()


def _validate_legacy(ext, data, engine, program):
    if ext in _OLD:
        if not data.startswith(_OLE) or not (_OLD[ext].encode("utf-16le") in data
                                            or (ext == ".xls" and "Book".encode("utf-16le") in data)):
            raise _Problem("文件内容与旧版 Office 格式不符，请检查扩展名或文件密码。")
        if any(name.encode("utf-16le") in data for name in ("_VBA_PROJECT", "_VBA_PROJECT_CUR")):
            raise _Problem(_ACTIVE)
        if engine == "simple":
            raise _Problem("旧版 Office 文件需要使用本机 LibreOffice，请选择自动或高保真引擎。")
        if not program:
            raise _Problem(_NEED_ENGINE)


def slide_proof(filename, data, offset, *, visible_only=False):
    """Rasterize one original slide independently from the PDF export filter."""
    from PIL import Image
    from base64 import b64encode
    program = _soffice()
    if not program:
        raise _Problem(_NEED_ENGINE)
    ext = Path(filename).suffix.lower()
    _validate_legacy(ext, data, "native", program)
    if ext == ".ppt":
        data = _convert(program, data, ext, "pptx:Impress Office Open XML")
    elif ext != ".pptx":
        raise _Problem(_BAD)
    data = _prepare(data, ".pptx", "auto", "auto")
    # Impress exports the first slide to PNG. Restrict the ordered slide
    # list in a private copy, keeping masters, layouts, themes and media.
    from backend.pdf_print_slides import printable_slides
    if type(offset) is not int:
        raise _Problem("请检查幻灯片页码。")
    data, total, page, count = printable_slides(data, offset=offset, visible_only=visible_only)
    image = _convert(program, data, ".pptx", "png:impress_png_Export")
    with Image.open(BytesIO(image), formats=("PNG",)) as rendered:
        if rendered.width * rendered.height > 25000000:
            raise _Problem(_LIMIT)
        rendered.thumbnail((1350, 1350))
        out = BytesIO()
        rendered.convert("RGB").save(out, "PNG")
    return {"total": total, "offset": offset, "sourcePage": page, "sourceTotal": count,
            "image": b64encode(out.getvalue()).decode()}


def _export(ext, data, engine, orientation, mode, budget=None, *, final=False):
    program = _soffice() if engine != "simple" else None
    _validate_legacy(ext, data, engine, program)
    if ext == ".doc" and final:
        data = _convert(program, data, ext, "docx:Office Open XML Text")
        ext = ".docx"
    if ext == ".xls":
        data = _convert(program, data, ext, "xlsx:Calc Office Open XML")
        ext = ".xlsx"
    if ext == ".ppt":
        data = _convert(program, data, ext, "pptx:Impress Office Open XML")
        ext = ".pptx"
    if not program:
        if engine == "native":
            raise _Problem(_NEED_ENGINE)
        if not data and ext != ".xlsx":
            return None
    if ext not in _OLD:
        features = set()
        data = _prepare(data, ext, orientation, mode, lightweight=not program, final=final, features=features)
        if "Word 修订" in features:
            warn("已在临时副本中接受修订，导出最终版。" if final else "保留修订痕迹，删除和新增的内容可能同时可见。")
        if not program and features:
            reason = "、".join(sorted(features))
            program = _soffice()
            if not program:
                raise _Problem(f"文件含{reason}，简化排版可能遗漏或误印内容。请恢复工具箱随附的离线 LibreOffice。")
            if ext == ".xlsx":
                _print_ranges(data)
            warn(f"检测到{reason}，已切换到本机 LibreOffice 高保真排版。")
    if ext == ".pptx":
        from backend.pdf_print_slides import printable_slides
        data, visible_count, _, _ = printable_slides(data)
    if not program:
        if ext in (".docx", ".pptx"):
            from backend.pdf_office import _word_pdf, _ppt_pdf, _Budget
            renderer = _word_pdf if ext == ".docx" else _ppt_pdf
            return renderer(data, budget or _Budget())
        return _lightweight_excel(data, orientation, mode, budget)
    result = _convert(program, data, ext, "pdf:" + _FILTERS[ext] + "_pdf_Export")
    if not result.startswith(b"%PDF-"):
        raise _Problem(_BAD)
    with pdfium_document(result) as (_, count):
        if not 1 <= count <= 500:
            raise _Problem("转换结果超过 500 页或为空，请检查文档和打印范围。")
        if ext == ".pptx" and count != visible_count:
            raise _Problem("转换结果与可见幻灯片数量不一致，已停止导出。请检查隐藏页和打印范围。")
    return result


def export_pdf(filename: str, data: bytes, options: dict, *, budget=None) -> bytes | None:
    """Sanitize once before either the native or built-in renderer."""
    ext = Path(filename).suffix.lower()
    engine = options.get("officeEngine", "auto" if ext in _OLD else "simple")
    orientation = options.get("orientation", "auto")
    mode = options.get("sheetMode", "auto")
    revision = options.get("revisionMode", "markup")
    if (ext not in _FILTERS or engine not in ("auto", "native", "simple")
            or orientation not in ("auto", "portrait", "landscape")
            or mode not in ("auto", "width", "single") or revision not in ("markup", "final")):
        raise _Problem("请检查 Office 转换选项。")
    try:
        checkpoint()
        return _export(ext, data, engine, orientation, mode, budget, final=revision == "final")
    except (InterruptedError, ImportError, _Problem):
        raise
    except Exception:
        raise _Problem(_BAD) from None
