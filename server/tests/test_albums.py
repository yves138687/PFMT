from unittest.mock import Mock

from app.core.config import get_settings
from app.core.database import get_engine
from app.models.file import DocumentMedia
from app.services.document_media import backfill
from app.services.file_service import FileService
from sqlalchemy import delete
from sqlalchemy.orm import Session


def upload(client, headers, name, content, path="root", managed=False, hidden=False):
    mime = {"md": "text/markdown", "html": "text/html", "png": "image/png"}[name.split(".")[-1]]
    result = client.post(
        "/api/files/upload",
        headers=headers,
        data={"path_id": path, "document_attachment": managed, "is_hidden": hidden},
        files={"file": (name, content.encode(), mime)},
    )
    assert result.status_code == 201, result.text
    return result.json()["file_id"]


def folder(client, headers, name="附件", hidden=False):
    return client.post(
        "/api/paths",
        headers=headers,
        json={"path_name": name, "parent_path_id": "root", "is_hidden": hidden},
    ).json()["path_id"]


def ref(key):
    return f"![图](/api/files/{key}/stream?token=old)"


def albums(client, headers):
    response = client.get("/api/files/albums", headers=headers)
    assert response.status_code == 200
    return response.json()


def plan(client, headers, *ids):
    response = client.post("/api/files/delete-preview", headers=headers, json={"file_ids": ids})
    assert response.status_code == 200
    return response.json()


def test_legacy_encrypted_backfill_and_edit(client, auth_headers):
    h = auth_headers
    path = folder(client, h)
    a = upload(client, h, "a.png", "a", path)
    b = upload(client, h, "b.png", "b", path)
    doc = upload(client, h, "old.md", f"{ref(b)}\n{ref(a)}\n{ref(b)}", hidden=False)
    with Session(get_engine()) as db:
        db.execute(delete(DocumentMedia))
        db.commit()
        backfill(db, FileService(db, get_settings())._read_text_content)
        read = Mock()
        backfill(db, read)
        read.assert_not_called()
    result = albums(client, h)
    assert result["documents"][0]["images"] == [b, a]
    assert "token" not in str(result)
    assert plan(client, h, doc)["attachment_ids"] == []
    assert client.delete(f"/api/files/{a}", headers=h).status_code == 409
    assert client.delete(f"/api/paths/{path}", headers=h).status_code == 409
    assert (
        client.put(
            f"/api/files/{doc}/document",
            headers=h,
            json={"document_format": "markdown", "content": f"{ref(a)}\n\n~~~\n{ref(b)}\n~~~"},
        ).status_code
        == 200
    )
    assert albums(client, h)["documents"][0]["images"] == [a]
    assert client.delete(f"/api/files/{doc}", headers=h).status_code == 204
    assert len(albums(client, h)["images"]) == 2
    assert albums(client, h)["documents"] == []


def test_shared_hidden_refs_and_stale_delete(client, auth_headers):
    h = auth_headers
    path = folder(client, h)
    shared = upload(client, h, "shared.png", "shared", path, True)
    own = upload(client, h, "own.png", "mine", path, True)
    manual = upload(client, h, "manual.png", "independent", path)
    doc = upload(client, h, "first.md", ref(own) + ref(shared) + ref(manual))
    before = plan(client, h, doc)
    assert set(before["attachment_ids"]) == {own, shared}
    other = upload(client, h, "second.html", f'<img src="/api/files/{shared}/stream">', hidden=True)
    assert other not in str(albums(client, h))
    assert (
        client.post(
            "/api/files/delete",
            headers=h,
            json={"file_ids": [doc], "attachment_ids": before["attachment_ids"]},
        ).status_code
        == 409
    )
    assert plan(client, h, doc) == {"image_count": 3, "attachment_ids": [own], "size_bytes": 4}
    assert (
        client.post(
            "/api/files/delete", headers=h, json={"file_ids": [doc], "attachment_ids": [own]}
        ).status_code
        == 204
    )
    assert [i["id"] for i in albums(client, h)["images"]] == [manual]
    assert client.get(f"/api/files/{shared}/preview", headers=h).status_code == 404
    assert client.put("/api/auth/hidden-content", headers=h, json={"enabled": True}).status_code == 200
    assert albums(client, h)["documents"][0]["images"] == [shared]
    assert client.get(f"/api/files/{own}", headers=h).status_code == 404
    client.put("/api/auth/hidden-content", headers=h, json={"enabled": False})
    assert shared not in str(albums(client, h))


def test_visibility_and_batch_delete(client, auth_headers):
    h = auth_headers
    path = folder(client, h)
    a = upload(client, h, "one.png", "abc", path, True)
    b = upload(client, h, "two.png", "b", path, True, True)
    c = upload(client, h, "three.png", "c", folder(client, h, "hidden", True))
    first = upload(client, h, "a.md", ref(b) + ref(a) + ref(c))
    assert albums(client, h)["documents"][0]["images"] == [a]
    assert client.patch(f"/api/files/{first}", headers=h, json={"is_hidden": True}).status_code == 200
    assert albums(client, h) == {"images": [], "documents": []}
    assert client.get(f"/api/files/{a}", headers=h).status_code == 404
    client.put("/api/auth/hidden-content", headers=h, json={"enabled": True})
    assert albums(client, h)["documents"][0]["is_hidden"] is True
    assert albums(client, h)["documents"][0]["images"] == [b, a, c]
    client.patch(f"/api/files/{first}", headers=h, json={"is_hidden": False})
    client.put("/api/auth/hidden-content", headers=h, json={"enabled": False})
    assert albums(client, h)["documents"][0]["images"] == [a]
    assert albums(client, h)["documents"][0]["is_hidden"] is False
    second = upload(client, h, "b.md", ref(a))
    assert plan(client, h, second)["attachment_ids"] == []
    assert plan(client, h, first, second)["attachment_ids"] == [a]
    assert (
        client.post(
            "/api/files/delete", headers=h, json={"file_ids": [first, second], "attachment_ids": [a]}
        ).status_code
        == 204
    )
    assert albums(client, h) == {"images": [], "documents": []}


def test_editor_upload_in_hidden_parent_and_manual_hide(client, auth_headers):
    h = auth_headers
    path = folder(client, h)
    parent = folder(client, h, "上层")
    child = client.post(
        "/api/paths", headers=h, json={"path_name": "下层", "parent_path_id": parent}
    ).json()["path_id"]
    doc = upload(client, h, "doc.md", "text", child)
    assert client.patch(f"/api/paths/{parent}", headers=h, json={"is_hidden": True}).status_code == 200
    client.put("/api/auth/hidden-content", headers=h, json={"enabled": True})
    image = client.post(
        "/api/files/upload",
        headers=h,
        data={"path_id": path, "document_attachment": True, "attachment_document_id": doc},
        files={"file": ("a.png", b"abc", "image/png")},
    ).json()
    assert image["is_hidden"]
    key = image["file_id"]
    assert (
        client.put(
            f"/api/files/{doc}/document",
            headers=h,
            json={"document_format": "markdown", "content": ref(key)},
        ).status_code
        == 200
    )
    client.put("/api/auth/hidden-content", headers=h, json={"enabled": False})
    assert albums(client, h) == {"images": [], "documents": []}
    assert (
        client.post("/api/files/delete-preview", headers=h, json={"file_ids": [doc]}).status_code == 404
    )
    client.put("/api/auth/hidden-content", headers=h, json={"enabled": True})
    assert client.patch(f"/api/files/{key}", headers=h, json={"is_hidden": True}).status_code == 200
    assert client.patch(f"/api/paths/{parent}", headers=h, json={"is_hidden": False}).status_code == 200
    client.put("/api/auth/hidden-content", headers=h, json={"enabled": False})
    assert albums(client, h) == {"images": [], "documents": []}
    assert plan(client, h, doc)["image_count"] == 0


def test_export_media_order_visibility_and_batch(client, auth_headers):
    from io import BytesIO
    from zipfile import ZipFile

    h = auth_headers
    a = upload(client, h, "a.png", "first")
    b = upload(client, h, "b.png", "second")
    secret = upload(client, h, "private.png", "never-export", hidden=True)
    nested = upload(client, h, "folder.png", "never-export", folder(client, h, "hidden", True))
    text = (
        f"开头{ref(b)}中间{ref(a)}结尾{ref(b)}" + ref(secret).replace("图", "private.png") + ref(nested)
    )
    doc = upload(client, h, "测试.md", text)
    html = upload(client, h, "测试.html", f'<p>前<img src="/api/files/{a}/stream">后</p>')
    payload = {"file_ids": [doc], "mode": "portable"}
    preview = client.post("/api/files/export-preview", headers=h, json=payload).json()
    assert preview["images"] == 2
    assert preview["image_bytes"] == 11
    raw = client.get(f"/api/files/{doc}/export", headers=h)
    assert secret not in raw.text and "private.png" not in raw.text and nested not in raw.text
    assert len(raw.content) == int(raw.headers["content-length"])

    def package(data):
        response = client.post("/api/files/export", headers=h, json=data)
        assert response.status_code == 200, response.text
        assert len(response.content) == int(response.headers["content-length"])
        return ZipFile(BytesIO(response.content))

    with package(payload) as z:
        assert z.read("images/001.png") == b"second"
        assert z.read("images/002.png") == b"first"
        assert (
            z.read("测试.md").decode()
            == "开头![图](images/001.png)中间![图](images/002.png)结尾![图](images/001.png)"
        )
        assert len(z.namelist()) == 3
    with package({"file_ids": [doc, html], "mode": "portable"}) as z:
        assert z.read("002-测试/images/001.png") == b"first"
        assert z.read("002-测试/测试.html").decode() == '<p>前<img src="images/001.png">后</p>'
        assert len(z.namelist()) == 5
    with package({"file_ids": [doc, html], "mode": "images"}) as z:
        assert z.namelist() == ["001.png", "002.png"]
    assert client.put("/api/auth/hidden-content", headers=h, json={"enabled": True}).status_code == 200
    with package(payload) as z:
        assert len(z.namelist()) == 5
    client.put("/api/auth/hidden-content", headers=h, json={"enabled": False})
    assert (
        client.post(
            "/api/files/export", headers=h, json={"file_ids": [secret], "mode": "images"}
        ).status_code
        == 404
    )


def test_custom_albums_favorites_and_hidden_covers(client, auth_headers):
    h = auth_headers
    path = folder(client, h)
    a = upload(client, h, "a.png", "a", path, True)
    b = upload(client, h, "b.png", "b", path, True)
    c = upload(client, h, "c.png", "c")
    doc = upload(client, h, "a.md", ref(a) + ref(b))

    def change(action, album_id="", ids=(), name="", status=200):
        result = client.post(
            "/api/files/albums",
            headers=h,
            json={"action": action, "album_id": album_id, "image_ids": ids, "name": name},
        )
        assert result.status_code == status, result.text
        return result.json()

    change("create", name="   ", status=400)
    key = change("create", ids=[a, b, a], name="旅行")["custom"][0]["id"]
    assert change("rename", key, name="假日")["custom"][0]["name"] == "假日"
    assert change("cover", key, [b])["custom"][0]["images"] == [a, b]
    assert change("cover", doc, [b])["documents"][0]["cover"] == b
    change("cover", key, [c], status=400)
    assert change("favorite", ids=[b, b])["favorites"] == [b]
    assert plan(client, h, doc)["attachment_ids"] == []
    assert client.patch(f"/api/files/{b}", headers=h, json={"is_hidden": True}).status_code == 200
    filtered = albums(client, h)
    assert b not in str(filtered)
    assert filtered["custom"][0]["images"] == [a]
    change("favorite", ids=[b], status=404)
    change("cover", key, [b], status=404)
    change("add", key, [c])
    client.put("/api/auth/hidden-content", headers=h, json={"enabled": True})
    shown = albums(client, h)
    assert shown["custom"][0]["images"] == [a, b, c]
    assert shown["custom"][0]["cover"] == shown["documents"][0]["cover"] == b
    assert shown["favorites"] == [b]
    assert "cover" not in change("remove", key, [b])["custom"][0]
    assert "cover" not in change("cover", doc)["documents"][0]
    change("delete", doc, status=404)
    assert "custom" not in change("delete", key)
    assert plan(client, h, doc)["attachment_ids"] == [a]
    change("unfavorite", ids=[b])
    assert set(plan(client, h, doc)["attachment_ids"]) == {a, b}
    assert len(albums(client, h)["images"]) == 3


def test_storage_and_hidden_collections(client, auth_headers):
    h = auth_headers
    url = "/api/files/albums"

    def scan():
        return client.get(url + "/storage", headers=h).json()

    def change(action, **kwargs):
        return client.post(url, headers=h, json=dict(action=action, **kwargs))

    def clean(*ids):
        return client.post(url + "/cleanup", headers=h, json={"file_ids": ids, "confirm": True})

    path = folder(client, h)
    a = upload(client, h, "a.png", "same", path, True)
    b = upload(client, h, "b.png", "same", path, True)
    pending = upload(client, h, "new.png", "pending", path, True)
    manual = upload(client, h, "manual.png", "manual")
    secret = upload(client, h, "secret.png", "same", hidden=True)
    doc = upload(client, h, "post.md", ref(a) + ref(b))
    assert secret not in str(scan())
    assert scan()["duplicates"] == [[a, b]]
    assert set(scan()["unused"]) == {pending, manual}
    assert clean(a).status_code == 409
    assert (
        client.put(
            f"/api/files/{doc}/document",
            headers=h,
            json={"document_format": "markdown", "content": "plain"},
        ).status_code
        == 200
    )
    assert set(scan()["eligible"]) == {a, b}
    key = change("create", name="A", image_ids=[a]).json()["custom"][0]["id"]
    assert not change("visibility", album_id=key, is_hidden=True).json().get("custom")
    assert change("delete", album_id=key).status_code == 404
    assert scan()["eligible"] == [b]
    assert clean(a, b).status_code == 409
    assert change("favorite", image_ids=[b]).status_code == 200
    assert clean(b).status_code == 409
    assert change("unfavorite", image_ids=[b]).status_code == 200
    assert clean(b).json() == {"count": 1, "size_bytes": 4}
    assert scan()["duplicates"] == []
    client.put("/api/auth/hidden-content", headers=h, json={"enabled": True})
    assert albums(client, h)["custom"][0]["is_hidden"]
    assert secret in scan()["sizes"]
    assert not change("visibility", album_id=key, is_hidden=False).json()["custom"][0]["is_hidden"]


def test_incomplete_index_blocks_cleanup(client, auth_headers):
    h = auth_headers
    key = upload(client, h, "photo.png", "data", folder(client, h), True)
    doc = upload(client, h, "old.md", ref(key))
    with Session(get_engine()) as db:
        db.execute(delete(DocumentMedia).where(DocumentMedia.document_id == doc))
        db.commit()
    url = "/api/files/albums"
    report = client.get(url + "/storage", headers=h).json()
    assert not report["complete"] and not report["unused"] and not report["eligible"]
    payload = {"file_ids": [key]}
    assert client.post(url + "/cleanup", headers=h, json=payload).status_code == 422
    payload["confirm"] = True
    assert client.post(url + "/cleanup", headers=h, json=payload).status_code == 409


def test_create_empty_album_and_add_first_image(client, auth_headers):
    h = auth_headers
    url = "/api/files/albums"
    created = client.post(url, headers=h, json={"action": "create", "name": "test", "image_ids": [], "is_hidden": False})
    album = created.json()["custom"][0]
    assert album["images"] == []
    assert albums(client, h)["custom"] == [album]
    key = upload(client, h, "first.png", "image")
    payload = {"action": "add", "album_id": album["id"], "image_ids": [key]}
    assert client.post(url, headers=h, json=payload).status_code == 200
    assert albums(client, h)["custom"][0]["images"] == [key]
