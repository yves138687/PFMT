"""用户收藏、自定义相册和文档封面。所有外部 ID 先经过当前会话的相册可见范围。"""

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm.exc import StaleDataError

from app.core.exceptions import AppError, ConflictError, NotFoundError
from app.models.file import PhotoAlbum
from app.utils.ids import new_business_id


def decorate(db, user_id, library, include_hidden=False):
    visible = {item["id"] for item in library["images"]}
    docs = {doc["id"]: doc for doc in library["documents"]}
    rows = db.scalars(select(PhotoAlbum).where(PhotoAlbum.user_id == user_id).order_by(PhotoAlbum.name))
    for row in rows:
        if row.kind == "custom" and row.is_hidden and not include_hidden:
            continue
        if row.kind == "document":
            album = docs.get(row.album_id)
            if album is None:
                continue
        else:
            images = [key for key in row.images if key in visible]
            if row.kind == "favorites":
                if images:
                    library["favorites"] = images
                continue
            album = {"id": row.album_id, "name": row.name, "images": images}
            album["is_hidden"] = row.is_hidden
            library.setdefault("custom", []).append(album)
        if row.cover in album["images"]:
            album["cover"] = row.cover
    return library


def change(db, user_id, library, payload, include_hidden=False):
    action = payload.action
    keys = list(dict.fromkeys(payload.image_ids))
    visible = {item["id"] for item in library["images"]}
    if not set(keys).issubset(visible):
        raise NotFoundError("图片不可用，请刷新相册")
    name = payload.name.strip()
    if action in ("create", "rename") and not name:
        raise AppError("请输入相册名称")
    if action in ("add", "remove", "favorite", "unfavorite") and not keys:
        raise AppError("请选择图片")

    if action == "create":
        db.add(
            PhotoAlbum(
                user_id=user_id, album_id=new_business_id("album"), kind="custom", name=name, images=keys, is_hidden=payload.is_hidden
            )
        )
    elif action in ("favorite", "unfavorite"):
        row = db.get(PhotoAlbum, (user_id, "favorites"))
        if row is None:
            row = PhotoAlbum(user_id=user_id, album_id="favorites", kind="favorites", images=[])
            db.add(row)
        update_members(row, keys, action == "favorite")
    else:
        row = db.get(PhotoAlbum, (user_id, payload.album_id))
        if row and row.kind == "custom" and row.is_hidden and not include_hidden:
            raise NotFoundError("相册不存在")
        if action == "cover":
            if len(keys) > 1:
                raise AppError("只能选择一张封面")
            if row and row.kind == "custom":
                members = row.images
            else:
                doc = next((d for d in library["documents"] if d["id"] == payload.album_id), None)
                if not doc:
                    raise NotFoundError("相册不存在")
                members = doc["images"]
                if row is None:
                    row = PhotoAlbum(user_id=user_id, album_id=doc["id"], kind="document")
                    db.add(row)
            if keys and keys[0] not in members:
                raise AppError("请从当前相册选择封面")
            row.cover = keys[0] if keys else None
        elif not row or row.kind != "custom":
            raise NotFoundError("相册不存在")
        elif action == "visibility":
            row.is_hidden = payload.is_hidden
        elif action == "delete":
            db.delete(row)
        elif action == "rename":
            row.name = name
        else:
            update_members(row, keys, action == "add")
    try:
        db.commit()
    except (StaleDataError, IntegrityError) as exc:
        db.rollback()
        raise ConflictError("相册已变化，请刷新后重试") from exc


def update_members(row, keys, adding):
    # 只应用增量变更，关闭隐藏显示时不可见的成员和封面保持原样。
    if adding:
        row.images = list(dict.fromkeys(row.images + keys))
    else:
        removed = set(keys)
        row.images = [key for key in row.images if key not in removed]
        if row.cover in removed:
            row.cover = None
