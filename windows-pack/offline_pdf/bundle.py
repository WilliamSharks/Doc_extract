"""Create the portable release offline. Run after building and testing the EXE.

    python -B -X utf8 windows-pack/offline_pdf/bundle.py
"""
import hashlib
import os
from pathlib import Path
import stat
import tempfile
from zipfile import ZIP_DEFLATED, ZipFile


HERE = Path(__file__).resolve().parent
DIST = HERE.parent / "dist"
EXE = "本地PDF工具箱.exe"
OUTPUT = DIST / "本地PDF工具箱-完整离线版.zip"

# Only the installed LibreOffice runtime belongs in this archive. In particular
# the administrative MSI extraction also leaves a copy of the installer behind.
RUNTIME_DIRS = {"Fonts", "help", "presets", "program", "readmes", "share", "System", "System64"}
NOTICES = {"CREDITS.fodt", "LICENSE.html", "license.txt", "NOTICE"}
IGNORE = {
    "__pycache__", "appdata", "backup", "cache", "crash", "dumps", "history", "logs",
    "profile", "profiles", "temp", "tmp", "user", "users", "desktop.ini", "thumbs.db",
    "registrymodifications.xcu", "credentials", "passwords", "recently-used.xbel",
}
IGNORE_SUFFIXES = (
    "~", ".bak", ".dmp", ".dump", ".lnk", ".lock", ".log", ".msi", ".msp", ".mst",
    ".old", ".part", ".pyc", ".pyo", ".sqlite", ".sqlite3", ".temp", ".tmp",
    ".csv", ".doc", ".docx", ".docm", ".xls", ".xlsx", ".xlsm", ".ppt", ".pptx",
    ".pptm", ".pdf", ".rtf", ".eml",
)


def _check_path(path, *, directory=False):
    info = path.lstat()
    valid = stat.S_ISDIR(info.st_mode) if directory else stat.S_ISREG(info.st_mode)
    if (not valid or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
            or any(c in path.name for c in "\\:") or path.name.endswith((" ", "."))):
        raise ValueError(f"无法打包链接、特殊文件或不安全的路径 {path}")
    return info.st_size


def _runtime_files(root, directory):
    _check_path(directory, directory=True)
    with os.scandir(directory) as entries:
        for entry in sorted(entries, key=lambda p: p.name.casefold()):
            if directory == root and entry.name not in RUNTIME_DIRS | NOTICES | {"update-settings.ini"}:
                continue
            name = entry.name.casefold()
            # The shipped help extensions use .dir as a placeholder.
            if (name in IGNORE or name.endswith(IGNORE_SUFFIXES) or name.startswith("~")
                    or (name.startswith(".") and name != ".dir")):
                continue
            path = Path(entry.path)
            if entry.is_dir(follow_symlinks=False):
                yield from _runtime_files(root, path)
            else:
                yield path


def _manifest(source, readme):
    _check_path(source, directory=True)
    files = {EXE: source / EXE, "README.md": readme}
    root = source / "LibreOffice"
    for path in _runtime_files(root, root):
        files[path.relative_to(source).as_posix()] = path
    if len({name.casefold() for name in files}) != len(files):
        raise ValueError("存在 Windows 解压时会重名的文件。")
    sizes = {name: _check_path(path) for name, path in files.items()}
    required = {EXE, "README.md", "LibreOffice/program/soffice.bin", "LibreOffice/share/registry/main.xcd"}
    required.update("LibreOffice/" + notice for notice in NOTICES)
    for name in sorted(required):
        if not sizes.get(name):
            raise ValueError(f"必要文件缺失或为空 {name}")
    if not any(sizes.get("LibreOffice/program/soffice." + ext) for ext in ("com", "exe")):
        raise ValueError("未找到 LibreOffice 本地启动程序。")
    return files, sizes


def _verify(archive, sizes):
    with ZipFile(archive) as bundle:
        entries = [(item.filename, item.file_size) for item in bundle.infolist()]
        if entries != list(sizes.items()):
            raise ValueError("压缩包条目或文件大小与打包清单不符。")
        bad = bundle.testzip()
        if bad is not None:
            raise ValueError(f"压缩包 CRC 校验失败 {bad}")
    with archive.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def build(source, readme, output):
    files, sizes = _manifest(source, readme)
    print(f"正在打包 {len(files):,} 个文件，原始大小 {sum(sizes.values()):,} 字节", flush=True)
    # Validate the entire temporary file first, preserving any prior working ZIP
    # if the build is interrupted or the integrity check fails.
    with tempfile.NamedTemporaryFile(dir=output.parent, suffix=".zip.part", delete=False) as f:
        temporary = Path(f.name)
    try:
        with ZipFile(temporary, "w", compression=ZIP_DEFLATED, compresslevel=6) as bundle:
            for name, path in files.items():
                bundle.write(path, name)
        print("正在校验条目、CRC 和 SHA-256", flush=True)
        digest = _verify(temporary, sizes)
        os.replace(temporary, output)
    finally:
        temporary.unlink(missing_ok=True)
    print(f"已生成 {output}")
    print(f"条目和 CRC 校验通过，共 {len(files):,} 个文件，压缩包大小 {output.stat().st_size:,} 字节")
    print(f"SHA-256  {digest}")


if __name__ == "__main__":
    build(DIST / "offline_pdf", HERE / "README.md", OUTPUT)
