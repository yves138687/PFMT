"""相册存储分析。展示范围随会话变化，清理保护范围始终包括不可见引用。"""

from collections import defaultdict

from sqlalchemy import select, update

from app.core.exceptions import ConflictError
from app.models.file import FileInfo, FilePath, ImageAttachment, PhotoAlbum
from app.schemas.file import FileBatchDeleteRequest
from app.services import document_media


def report(service, user):
    db = service.db
    visible = {item["id"]: item["name"] for item in service.albums(user)["images"]}
    public = document_media.visible_paths(db)
    complete = db.scalar(document_media.unindexed().limit(1)) is None
    protected = set()
    for media, *_ in document_media.active_docs(db):
        protected.update(media.reference_ids)
    for album in db.scalars(select(PhotoAlbum)):
        if album.kind in ("favorites", "custom"):
            protected.update(album.images)
        if album.cover:
            protected.add(album.cover)

    rows = db.execute(
        select(
            FileInfo.file_id,
            FileInfo.size_bytes,
            FileInfo.checksum_sha256,
            FileInfo.is_hidden,
            FileInfo.path_id,
            FilePath.full_path,
            FilePath.path_name,
            ImageAttachment.managed,
            ImageAttachment.was_linked,
        )
        .join(FilePath, FilePath.path_id == FileInfo.path_id)
        .outerjoin(ImageAttachment, ImageAttachment.image_id == FileInfo.file_id)
        .where(FileInfo.status == "active", FileInfo.file_type == "image")
        .order_by(FileInfo.created_at, FileInfo.id)
    )
    groups = defaultdict(list)
    sizes, folders = {}, {}
    unused, eligible = [], []
    for row in rows:
        key = row.file_id
        if key not in visible:
            continue
        sizes[key] = row.size_bytes
        folders[key] = row.full_path
        if row.checksum_sha256 and row.size_bytes:
            groups[row.checksum_sha256, row.size_bytes].append(key)
        if complete and key not in protected:
            unused.append(key)
            if (
                row.managed
                and row.was_linked
                and row.path_name == "附件"
                and not row.is_hidden
                and row.path_id in public
            ):
                eligible.append(key)

    duplicates = [ids for ids in groups.values() if len(ids) > 1]
    duplicates.sort(key=lambda ids: sizes[ids[0]] * (len(ids) - 1), reverse=True)
    return {
        "complete": complete,
        "names": visible,
        "sizes": sizes,
        "folders": folders,
        "total_bytes": sum(sizes.values()),
        "unused": unused,
        "eligible": eligible,
        "unused_bytes": sum(sizes[key] for key in unused),
        "eligible_bytes": sum(sizes[key] for key in eligible),
        "duplicates": duplicates,
        "duplicate_bytes": sum(sizes[ids[0]] * (len(ids) - 1) for ids in duplicates),
    }


def cleanup(service, user, payload, client_ip):
    db = service.db
    # SQLite 先取得写锁，避免在检查引用与提交删除之间写入新的收藏或关联。
    if db.get_bind().dialect.name == "sqlite":
        db.execute(update(FileInfo).where(False).values(status="active"))
    ids = set(payload.file_ids)
    current = report(service, user)
    if not current["complete"] or not ids.issubset(current["eligible"]):
        db.rollback()
        raise ConflictError("图片已不符合清理条件，请重新扫描。此次未删除任何图片。")
    service.delete_files(
        payload=FileBatchDeleteRequest(file_ids=list(dict.fromkeys(payload.file_ids))),
        current_user=user,
        client_ip=client_ip,
    )
    return {"count": len(ids), "size_bytes": sum(current["sizes"][key] for key in ids)}
