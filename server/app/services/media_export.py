"""PFMT 图文导出。按正文顺序生成独立、可移动的图文目录。"""

import re
import tempfile
import unicodedata
import zipfile
from pathlib import Path

from app.core.exceptions import AppError
from app.services.document_media import extract
from app.utils.file_type import detect_document_format

MB = 1024 * 1024
EXTENSIONS = {"jpeg", "jpg", "png", "gif", "webp", "avif", "bmp", "apng", "heic", "tiff", "tif"}
URL = re.compile(
    r"""(?:https?://[^/\s"'<>]+)?/api/(?:v1/)?files/([\w-]{1,64})/stream\b(?:\?[^()\s"'<>]*)?"""
)
IMAGE = re.compile(
    r"""!\[(?:\\.|[^\]\\])*\]\(\s*<?(/api/(?:v1/)?files/[\w-]+/stream[^\s)>]*)>?(?:\s+["'][^"\n']*["'])?\s*\)|<img\b[^>]*>""",
    re.IGNORECASE,
)


def rewrite(content, paths, blocked, original=False):
    def replace_url(match):
        if match[1] in blocked:
            return "data:,"
        if original:
            return match[0]
        return paths.get(match[1], "data:,")

    # 引用式定义可能同时被多处图片使用。
    labels = set()

    def definition(match):
        link = URL.search(match[0])
        if link and link[1] in blocked:
            labels.add(match[1].casefold())
            return ""
        return match[0]

    if blocked:
        content = re.sub(r"^ {0,3}\[([^\]\n]+)\]:[^\n]*", definition, content, flags=re.MULTILINE)
        if labels:
            content = re.sub(
                r"!\[([^\]\n]*)\](?:\[([^\]\n]*)\])?(?!\()",
                lambda m: "" if (m[2] or m[1]).casefold() in labels else m[0],
                content,
            )

    # 对不可导出的整张图片移除替代文本、标题等，避免保留附件名。
    def image(match):
        url = URL.search(match[0])
        if url and url[1] in blocked:
            return ""
        if url and not original and url[1] not in paths:
            return "（图片不可用）"
        return match[0]

    content = IMAGE.sub(image, content)
    return URL.sub(replace_url, content)


def original_content(service, file, user):
    if detect_document_format(file.file_ext, file.mime_type) in ("markdown", "html"):
        source = service._read_text_content(file)
        keys = set(URL.findall(source))
        if keys:
            visible, hidden = service._media_scope(user)
            blocked = {
                obj.file_id
                for obj in service.repository.list_active_by_file_ids(list(keys))
                if obj.path_id not in visible or (obj.is_hidden and not hidden)
            }
            if blocked:
                data = rewrite(source, {}, blocked, original=True).encode("utf-8")
                return len(data), service._iter_bytes(data)
    return file.size_bytes, service.storage_service.iter_content_chunks(file)


def safe_name(value):
    name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", unicodedata.normalize("NFC", value)).strip(" .")
    if not name or name.startswith("._") or name == "__MACOSX":
        name = "document"
    if re.fullmatch(r"(?i:CON|PRN|AUX|NUL|COM[1-9]|LPT[1-9])", name.split(".")[0]):
        name = "_" + name
    return name[:70].rstrip(" .")


def plan(service, files, user, *, preview_only=False):
    visible, hidden = service._media_scope(user)
    docs = {}
    keys = set()
    total = 0
    for file in files:
        fmt = detect_document_format(file.file_ext, file.mime_type)
        if fmt in ("markdown", "html"):
            total += file.size_bytes
            if preview_only and (total > 200 * MB or file.size_bytes > 5 * MB):
                continue
            if total > 200 * MB:
                raise AppError("正文总量超过 200 MB，请分批导出")
            if file.size_bytes > 5 * MB:
                raise AppError("单篇图文正文超过 5 MB，请使用原文件导出")
            content = service._read_text_content(file)
            ids, _ = extract(content, fmt)
            docs[file.file_id] = (fmt, ids, content)
            keys.update(URL.findall(content))
    images, blocked = {}, set()
    for item in service.repository.list_active_by_file_ids(list(keys)):
        if item.path_id not in visible or (item.is_hidden and not hidden):
            blocked.add(item.file_id)
        elif item.file_type == "image" and service.storage_service.object_exists(item.storage_path):
            images[item.file_id] = item
    return docs, images, blocked


def preview(service, files, user):
    docs, images, _ = plan(service, files, user, preview_only=True)
    sizes = [images[key].size_bytes for _, ids, _ in docs.values() for key in ids if key in images]
    return {
        "documents": len(docs),
        "images": len(sizes),
        "image_bytes": sum(sizes),
        "size_bytes": sum(file.size_bytes for file in files) + sum(sizes),
    }


def chunks(stream):
    with stream:
        stream.seek(0)
        while block := stream.read(MB):
            yield block


def package(service, files, user, mode):
    docs, images, blocked = plan(service, files, user)
    total = 0
    used = set()
    photo_ids = set()
    batch = len(files) > 1
    if mode == "portable" and not docs:
        raise AppError("完整图文包至少需要一篇 Markdown 或 HTML 文档")
    title = safe_name(Path(files[0].original_name).stem) if not batch else "PFMT"
    output = tempfile.TemporaryFile()  # noqa: SIM115 - chunks 负责在响应读取结束时关闭
    try:
        with zipfile.ZipFile(output, "w", compression=zipfile.ZIP_STORED) as archive:

            def write(name, item=None, data=None):
                nonlocal total
                total += item.size_bytes if item else len(data)
                if total > 200 * MB or len(archive.filelist) >= 1000:
                    raise AppError("超过导入上限（200 MB 或 1000 项），请分批导出")
                with archive.open(name, "w") as entry:
                    if item:
                        for block in service.storage_service.iter_content_chunks(item):
                            entry.write(block)
                    else:
                        entry.write(data)

            for number, file in enumerate(files, 1):
                doc = docs.get(file.file_id)
                if not doc and mode == "portable":
                    path = Path(file.original_name)
                    filename = safe_name(path.stem) + (
                        "." + safe_name(path.suffix[1:]) if path.suffix else ""
                    )
                    name = service._unique_export_name(filename, used)
                    write("files/" + name, item=file)
                    continue
                fmt, ids, content = doc or (None, [file.file_id], "")
                if not doc and file.file_type != "image":
                    continue
                stem = safe_name(Path(file.original_name).stem)
                folder = f"{number:03d}-{stem}/" if batch else ""
                paths = {}
                for key in ids:
                    image = images.get(key) if doc else file
                    if not image or (mode == "images" and key in photo_ids):
                        continue
                    ext = (image.file_ext or "").lower().lstrip(".")
                    if ext not in EXTENSIONS:
                        ext = (image.mime_type or "").split("/")[-1].lower()
                    if ext not in EXTENSIONS or not 0 < image.size_bytes <= 32 * MB:
                        raise AppError("图片格式不支持或超过 32 MB，请单独导出原图")
                    if mode == "images":
                        write(f"{len(photo_ids)+1:03d}.{ext}", item=image)
                        photo_ids.add(key)
                    else:
                        path = f"images/{len(paths)+1:03d}.{ext}"
                        write(folder + path, item=image)
                        paths[key] = path
                if mode == "portable":
                    data = rewrite(content, paths, blocked).encode("utf-8")
                    if len(data) > 5 * MB:
                        raise AppError("转换后的正文超过 5 MB")
                    write(folder + stem + (".html" if fmt == "html" else ".md"), data=data)
            if not archive.filelist:
                raise AppError("没有可导出的图片")
        size = output.tell()
        if size > 200 * MB:
            raise AppError("压缩包超过 200 MB，请分批导出")
        return (
            title + ("_配图.zip" if mode == "images" else ".zip"),
            "application/zip",
            size,
            chunks(output),
        )
    except BaseException:
        output.close()
        raise
