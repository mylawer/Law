"""把下载的原文（Word、网页、epub）解析成仓库的 markdown。

各格式的 parser 返回 ParsedDocument（标题、题注、正文各行），content.build 整理成仓库的格式，
content.render 拼成文件内容。
"""
import os
import posixpath
import re
import subprocess
import threading
import zipfile
from pathlib import Path

from docx import Document

from lawref.parse.base import ParsedDocument, ParseError
from lawref.parse.epub import parse_epub
from lawref.parse.html import parse_html
from lawref.parse.word import parse_word

__all__ = ["ParseError", "ParsedDocument", "parse_epub", "parse_file", "parse_html", "parse_word"]

HTML_SUFFIXES = (".htm", ".html", ".shtml")

# 下载时在多个线程里解析，LibreOffice 同一时间只能跑一个转换
_SOFFICE = threading.Lock()


def convert_to_docx(path: Path) -> Path:
    """用 LibreOffice 把 .doc 转成同目录下的 .docx，已经转过的直接用。"""
    docx = path.with_suffix(".docx")
    if docx.exists():
        return docx
    try:
        with _SOFFICE:
            subprocess.run(
                ["soffice", "--headless", "--convert-to", "docx", "--outdir", str(path.parent), str(path)],
                check=True, capture_output=True,
            )
    except (OSError, subprocess.CalledProcessError) as e:
        raise ParseError(f"无法把 .doc 转成 .docx：{e}") from e
    if not docx.exists():
        raise ParseError(f"无法把 .doc 转成 .docx：{path}")
    return docx


def _is_ole(path: Path) -> bool:
    """是不是老式 .doc（OLE 复合文档）——有些站点把 .doc 直接存成 .docx。"""
    try:
        with open(path, "rb") as f:
            return f.read(8) == b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"
    except OSError:
        return False


def _ole_as_docx(path: Path) -> Path:
    """扩展名是 .docx、内容其实是 .doc 的文件，改个 .doc 的名字交给 LibreOffice 转正。"""
    stub = path.with_name(path.stem + ".ole.doc")
    if not stub.exists():
        stub.write_bytes(path.read_bytes())
    return convert_to_docx(stub)


def _sanitize_docx(path: Path) -> None:
    """修掉结构性损坏的 docx（WPS 导出常见）：[Content_Types].xml 与 *.rels 里声明了
    包内并不存在的部件，python-docx 打开时直接 KeyError。把这些声明删掉再解析。

    只在确有声明指向不存在的部件时才重写文件，正常文件一个字节都不动。
    """
    try:
        with zipfile.ZipFile(path) as z:
            names = set(z.namelist())

            def fix_content_types(xml: str) -> str:
                def keep(match: re.Match) -> str:
                    part = re.search(r'PartName="([^"]+)"', match.group(0))
                    return match.group(0) if part and part.group(1).lstrip("/") in names else ""
                return re.sub(r"<Override\b[^>]*/>", keep, xml)

            def fix_rels(name: str, xml: str) -> str:
                folder = posixpath.dirname(name)
                base = posixpath.dirname(folder) if posixpath.basename(folder) == "_rels" else ""

                def keep(match: re.Match) -> str:
                    tag = match.group(0)
                    if 'TargetMode="External"' in tag:
                        return tag
                    target = re.search(r'Target="([^"]+)"', tag)
                    if not target:
                        return tag
                    value = target.group(1)
                    if not value.startswith("/"):
                        value = posixpath.normpath(posixpath.join(base, value))
                    return tag if value.lstrip("/") in names else ""
                return re.sub(r"<Relationship\b[^>]*/>", keep, xml)

            changed = False
            rebuilt: list[tuple[str, bytes]] = []
            for name in z.namelist():
                data = z.read(name)
                if name == "[Content_Types].xml" or name.endswith(".rels"):
                    text = data.decode("utf-8")
                    new = fix_content_types(text) if name == "[Content_Types].xml" else fix_rels(name, text)
                    changed = changed or new != text
                    rebuilt.append((name, new.encode("utf-8")))
                else:
                    rebuilt.append((name, data))
            if not changed:
                return
            tmp = path.with_name(path.name + ".fixed")
            with zipfile.ZipFile(tmp, "w", zipfile.ZIP_DEFLATED) as out:
                for name, data in rebuilt:
                    out.writestr(name, data)
    except Exception:
        # 修不好就按原样交给 python-docx，让调用方拿到本来的报错
        return
    os.replace(tmp, path)


def parse_file(path: Path, title: str | None = None) -> ParsedDocument:
    """按扩展名选 parser。title 不传时 epub、网页取文件里的标题，Word 取文件名。"""
    if path.suffix == ".epub":
        return parse_epub(path, title)
    if path.suffix in HTML_SUFFIXES:
        return parse_html(path, title)
    if path.suffix == ".doc":
        path = convert_to_docx(path)
    elif path.suffix == ".docx" and _is_ole(path):
        path = _ole_as_docx(path)
    _sanitize_docx(path)
    try:
        document = Document(str(path))
    except Exception as e:
        raise ParseError(f"无法解析 Word 文件 {path.name}：{e}") from e
    return parse_word(document, title or path.stem)
