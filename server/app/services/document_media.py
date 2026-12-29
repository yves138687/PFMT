"""本地文档图片索引。只存文件 ID，不保存正文、访问令牌或图片副本。"""

import logging
import re
from collections import defaultdict
from html.parser import HTMLParser
from urllib.parse import unquote

from cryptography.exceptions import InvalidTag
from markdown_it import MarkdownIt
from sqlalchemy import select
from sqlalchemy.orm import Session, load_only

from app.core.exceptions import AppError, ConflictError
from app.models.file import (
    DocumentMedia,
    FileInfo,
    FilePath,
    ImageAttachment,
    PhotoAlbum,
)
from app.services.path_visibility import collect_visible_path_ids
from app.utils.file_type import detect_document_format

STREAM = re.compile(r"/api/(?:v1/)?files/([\w-]{1,64})/stream\b")


class ImageParser(HTMLParser):
    def __init__(self):
        super().__init__()
        self.sources = []

    def handle_starttag(self, tag, attrs):
        if tag == "img":
            self.sources.append(dict(attrs).get("src") or "")


def extract(content: str, fmt: str | None) -> tuple[list[str], list[str]]:
    sources = []
    if fmt == "html":
        parser = ImageParser()
        parser.feed(content)
        sources = parser.sources
    elif fmt == "markdown" and "/stream" in content:
        for token in MarkdownIt("commonmark").enable("table").parse(content):
            for child in token.children or []:
                if child.type == "image":
                    sources.append(child.attrGet("src") or "")
    ids = []
    for source in sources:
        match = STREAM.match(unquote(source))
        if match:
            ids.append(match[1])
    # 普通链接、旧绝对地址等也应阻止误清理，但不作为相册图片。
    return list(dict.fromkeys(ids)), list(dict.fromkeys(ids + STREAM.findall(unquote(content))))


def index_document(db: Session, file: FileInfo, content: str) -> None:
    fmt = detect_document_format(file.file_ext, file.mime_type)
    images, links = extract(content, fmt)
    db.merge(
        DocumentMedia(
            document_id=file.file_id,
            checksum=file.checksum_sha256 or "",
            image_ids=images,
            reference_ids=links,
        )
    )


def unindexed():
    return (
        select(FileInfo)
        .outerjoin(DocumentMedia, DocumentMedia.document_id == FileInfo.file_id)
        .where(
            FileInfo.status == "active",
            FileInfo.file_type == "text",
            (DocumentMedia.document_id.is_(None))
            | FileInfo.checksum_sha256.is_(None)
            | (DocumentMedia.checksum != FileInfo.checksum_sha256),
        )
    )


def backfill(db, read_text):
    """启动时只读取未登记或摘要变化的文档，读取失败时禁止自动清理。"""
    rows = db.scalars(unindexed().execution_options(yield_per=100))
    for file in rows:
        try:
            index_document(db, file, read_text(file))
        except (OSError, ValueError, RuntimeError, AppError, InvalidTag):
            logging.getLogger("pfmt.business").warning("文档索引未完成，已禁用关联清理")
    sync_visibility(db)
    db.commit()


def visible_paths(db: Session) -> set[str]:
    paths = db.scalars(select(FilePath).where(FilePath.status == "active"))
    return collect_visible_path_ids(paths)



def active_docs(db):
    return db.execute(
        select(
            DocumentMedia, FileInfo.file_id, FileInfo.original_name, FileInfo.path_id, FileInfo.is_hidden
        )
        .join(FileInfo, FileInfo.file_id == DocumentMedia.document_id)
        .where(
            FileInfo.status == "active",
            FileInfo.file_type == "text",
            DocumentMedia.checksum == FileInfo.checksum_sha256,
        )
        .order_by(FileInfo.created_at.desc(), FileInfo.id.desc())
    ).all()


def sync_visibility(db: Session):
    """把专属附件的隐藏状态落实到 is_hidden，供列表、流、搜索、AI 共用。"""
    db.flush()
    visible = visible_paths(db)
    owners = defaultdict(set)
    shown = set()
    for media, doc_id, _, path_id, hidden in active_docs(db):
        if not hidden and path_id in visible:
            shown.add(doc_id)
        for image_id in media.image_ids:
            owners[image_id].add(doc_id)
    if not owners:
        return
    rows = db.execute(
        select(FileInfo, ImageAttachment)
        .options(load_only(FileInfo.file_id, FileInfo.is_hidden))
        .join(FilePath, FilePath.path_id == FileInfo.path_id)
        .outerjoin(ImageAttachment, ImageAttachment.image_id == FileInfo.file_id)
        .where(
            FileInfo.status == "active",
            FileInfo.file_type == "image",
            (FilePath.path_name == "附件") | (ImageAttachment.image_id.is_not(None)),
        )
    )
    for image, state in rows:
        refs = owners.get(image.file_id)
        if not refs:
            continue
        if state and state.managed:
            state.was_linked = True
        if not refs & shown and not image.is_hidden:
            if state is None:
                state = ImageAttachment(image_id=image.file_id, managed=False)
                db.add(state)
            state.inherited_from = sorted(refs)
            image.is_hidden = True
        elif state and state.inherited_from and refs & shown & set(state.inherited_from):
            # 新文档引用一个隐藏 ID 不能将其公开；只恢复原文档自动隐藏的附件。
            image.is_hidden = False
            state.inherited_from = []


def albums(db, paths, include_hidden):
    rows = db.execute(
        select(FileInfo.file_id, FileInfo.path_id, FileInfo.original_name, FileInfo.is_hidden)
        .where(FileInfo.status == "active", FileInfo.file_type == "image")
        .order_by(FileInfo.created_at.desc(), FileInfo.id.desc())
    )
    images = {
        i.file_id: {"id": i.file_id, "name": i.original_name, "path_id": i.path_id}
        for i in rows
        if i.path_id in paths and (include_hidden or not i.is_hidden)
    }
    public_paths = visible_paths(db) if include_hidden else paths
    documents = []
    hidden_refs, shown_refs = set(), set()
    for media, doc_id, name, path_id, hidden in active_docs(db):
        if path_id not in paths or (hidden and not include_hidden):
            hidden_refs.update(media.image_ids)
            continue
        ids = [key for key in media.image_ids if key in images]
        if ids:
            shown_refs.update(ids)
            documents.append({"id": doc_id, "name": name, "path_id": path_id, "images": ids,
                              "is_hidden": hidden or path_id not in public_paths})
    for key in hidden_refs - shown_refs:
        images.pop(key, None)
    return {"images": list(images.values()), "documents": documents}


def protect_referenced_images(db, files):
    """直接删除图片或整个目录也不能破坏选区以外文档的引用。"""
    images = {file.file_id for file in files if file.file_type == "image"}
    if not images:
        return
    selected = {file.file_id for file in files}
    for media, doc_id, *_ in active_docs(db):
        if doc_id not in selected and images.intersection(media.image_ids):
            raise ConflictError("选中的图片仍在使用中，请先移除文档中的引用")


def deletion_plan(db, selected, paths, include_hidden):
    docs = active_docs(db)
    protected, linked = set(), set()
    for media, doc_id, *_ in docs:
        if doc_id in selected:
            linked.update(media.image_ids)
        else:
            protected.update(media.reference_ids)
    linked -= selected
    if linked:
        for members in db.scalars(select(PhotoAlbum.images).where(PhotoAlbum.kind.in_(["custom", "favorites"]))):
            protected.update(members)
    complete = db.scalar(unindexed().limit(1)) is None
    eligible = []
    count = 0
    if linked:
        rows = db.execute(
            select(FileInfo, ImageAttachment.managed)
            .outerjoin(ImageAttachment, ImageAttachment.image_id == FileInfo.file_id)
            .where(
                FileInfo.file_id.in_(linked), FileInfo.status == "active", FileInfo.file_type == "image"
            )
        )
        for image, managed in rows:
            if image.path_id not in paths or (image.is_hidden and not include_hidden):
                continue
            count += 1
            if complete and managed and image.file_id not in protected:
                eligible.append(image)
    return count, eligible
