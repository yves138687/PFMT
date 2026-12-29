import zipfile
from datetime import timedelta, timezone
from io import BytesIO
from pathlib import Path

import jwt
import pytest
from app.core.config import get_settings
from app.core.database import get_engine
from app.core.security import now_utc
from app.models.audit import AuditLog
from app.models.file import FileInfo, FileTag, FileTagRel
from app.models.system import FileKeyVersion
from app.services.file_key_service import FileKeyRotationService, FileKeyService
from app.services.storage_integrity_service import StorageIntegrityService
from app.services.storage_service import (
    WINDOWS_MAX_COMPONENT_CHARS,
    WINDOWS_SAFE_MAX_PATH_CHARS,
)
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session


def test_upload_uses_random_storage_object_name(client: TestClient, auth_headers: dict[str, str]) -> None:
    """上传文件必须使用随机 storage_object_name，但响应不暴露底层对象名。"""

    payload = b"# Title\nsecret body\n"
    original_name = f"{'long-name-' * 18}.md"
    response = client.post(
        "/api/files/upload",
        headers=auth_headers,
        data={"path_id": "root"},
        files={"file": (original_name, payload, "text/markdown")},
    )

    assert response.status_code == 201
    body = response.json()
    assert body["original_name"] == original_name
    assert "storage_object_name" not in body
    assert "visibility_type" not in body
    assert body["encryption_enabled"] is True

    with Session(get_engine()) as db:
        file_info = db.execute(
            select(FileInfo).where(FileInfo.file_id == body["file_id"])
        ).scalar_one()
        assert file_info.storage_object_name != original_name
        assert "long-name" not in file_info.storage_object_name.lower()
        assert file_info.storage_path.startswith("data/")
        assert len(Path(file_info.storage_path).name) <= WINDOWS_MAX_COMPONENT_CHARS
        object_path = get_settings().storage_root_path / Path(file_info.storage_path)
        assert len(str(object_path)) <= WINDOWS_SAFE_MAX_PATH_CHARS
        stored_bytes = object_path.read_bytes()
        assert payload not in stored_bytes


def test_dashboard_summary_counts_visible_content(
    client: TestClient, auth_headers: dict[str, str]
) -> None:
    """首页统计和最近访问默认排除隐藏文件、隐藏目录及其内容。"""

    visible_path = client.post(
        "/api/paths",
        headers=auth_headers,
        json={"path_name": "Visible", "parent_path_id": "root"},
    ).json()
    hidden_path = client.post(
        "/api/paths",
        headers=auth_headers,
        json={"path_name": "Hidden", "parent_path_id": "root", "is_hidden": True},
    ).json()
    visible_markdown = client.post(
        "/api/files/upload",
        headers=auth_headers,
        data={"path_id": "root", "encryption_enabled": "true"},
        files={"file": ("visible.md", b"# Visible\n", "text/markdown")},
    ).json()
    plain_file = client.post(
        "/api/files/upload",
        headers=auth_headers,
        data={"path_id": visible_path["path_id"], "encryption_enabled": "true"},
        files={"file": ("plain.txt", b"plain", "text/plain")},
    )
    assert plain_file.status_code == 201
    hidden_file = client.post(
        "/api/files/upload",
        headers=auth_headers,
        data={"path_id": "root", "encryption_enabled": "true", "is_hidden": "true"},
        files={"file": ("hidden-root.md", b"# Hidden root\n", "text/markdown")},
    )
    assert hidden_file.status_code == 201
    hidden_path_file = client.post(
        "/api/files/upload",
        headers=auth_headers,
        data={"path_id": hidden_path["path_id"], "encryption_enabled": "true"},
        files={"file": ("hidden-path.md", b"# Hidden path\n", "text/markdown")},
    )
    assert hidden_path_file.status_code == 201

    read_response = client.get(
        f"/api/files/{visible_markdown['file_id']}/markdown",
        headers=auth_headers,
    )
    assert read_response.status_code == 200

    summary_response = client.get("/api/files/dashboard", headers=auth_headers)
    assert summary_response.status_code == 200
    summary = summary_response.json()
    assert summary["file_total"] == 2
    assert summary["path_total"] == 2
    assert summary["markdown_total"] == 1
    assert [item["original_name"] for item in summary["recent_accessed"]] == ["visible.md"]
    assert summary["recent_accessed"][0]["logical_path"] == "/visible.md"

    session_response = client.put(
        "/api/auth/hidden-content",
        headers=auth_headers,
        json={"enabled": True},
    )
    assert session_response.status_code == 200

    visible_summary = client.get("/api/files/dashboard", headers=auth_headers).json()
    assert visible_summary["file_total"] == 4
    assert visible_summary["path_total"] == 3
    assert visible_summary["markdown_total"] == 3


def test_upload_defaults_to_plaintext_when_system_encryption_is_disabled(
    client: TestClient, auth_headers: dict[str, str]
) -> None:
    """系统默认加密关闭且上传未显式选择加密时，文件明文保存且不记录 key_id。"""

    client.put(
        "/api/v1/settings/storage.encryption_enabled",
        headers=auth_headers,
        json={"setting_value": False},
    )

    response = client.post(
        "/api/files/upload",
        headers=auth_headers,
        data={"path_id": "root"},
        files={"file": ("plain.md", b"# Plain\nnot encrypted", "text/markdown")},
    )

    assert response.status_code == 201
    body = response.json()
    assert body["encryption_enabled"] is False

    with Session(get_engine()) as db:
        file_info = db.execute(select(FileInfo).where(FileInfo.file_id == body["file_id"])).scalar_one()
        assert file_info.key_id is None
        stored_bytes = (get_settings().storage_root_path / Path(file_info.storage_path)).read_bytes()
        assert b"# Plain\nnot encrypted" in stored_bytes


def test_upload_requires_configured_key_when_explicit_encryption_is_requested(
    client: TestClient, auth_headers: dict[str, str]
) -> None:
    """上传显式选择加密时，后端必须校验当前 active key 是否存在。"""

    client.put(
        "/api/v1/settings/storage.encryption_enabled",
        headers=auth_headers,
        json={"setting_value": False},
    )
    with Session(get_engine()) as db:
        db.query(FileKeyVersion).delete()
        db.commit()

    response = client.post(
        "/api/files/upload",
        headers=auth_headers,
        data={"path_id": "root", "encryption_enabled": "true"},
        files={"file": ("needs-key.md", b"# Needs key", "text/markdown")},
    )

    assert response.status_code == 400
    assert response.json()["error_code"] == "file_encryption_key_required"


def test_file_encryption_key_is_separate_and_rotates(
    client: TestClient, auth_headers: dict[str, str]
) -> None:
    """文件使用独立 key_id；轮转后旧密钥过期且文件仍可读取。"""

    upload_response = client.post(
        "/api/files/upload",
        headers=auth_headers,
        data={"path_id": "root", "encryption_enabled": "true"},
        files={"file": ("rotate.md", b"# Rotating\nsecret", "text/markdown")},
    )
    assert upload_response.status_code == 201
    file_id = upload_response.json()["file_id"]

    settings = get_settings()
    with Session(get_engine()) as db:
        file_info = db.execute(select(FileInfo).where(FileInfo.file_id == file_id)).scalar_one()
        original_key_id = file_info.key_id
        assert file_info.key_id == original_key_id
        assert file_info.key_id != settings.effective_jwt_secret

        rotated = FileKeyService(db, settings).rotate("rotated-file-master-key")
        rotated_key_id = rotated.key_id

    FileKeyRotationService(settings).rotate_pending_files()

    markdown_response = client.get(f"/api/files/{file_id}/markdown", headers=auth_headers)
    assert markdown_response.status_code == 200
    assert markdown_response.json()["content"] == "# Rotating\nsecret"

    with Session(get_engine()) as db:
        file_info = db.execute(select(FileInfo).where(FileInfo.file_id == file_id)).scalar_one()
        assert file_info.key_id == rotated_key_id
        old_key = db.execute(select(FileKeyVersion).where(FileKeyVersion.key_id == original_key_id)).scalar_one_or_none()
        assert old_key is not None
        assert old_key.status == "expired"
        active_key = db.execute(select(FileKeyVersion).where(FileKeyVersion.key_id == rotated_key_id)).scalar_one()
        assert active_key.is_active is True
        assert active_key.status == "active_completed"


def test_file_encryption_status_api_rotates_key_without_exposing_material(
    client: TestClient, auth_headers: dict[str, str]
) -> None:
    """密钥接口只接受 key 字符串，由系统生成 key_id 并隐藏密钥材料。"""

    disable_response = client.post("/api/v1/settings/file-encryption/disable", headers=auth_headers)
    assert disable_response.status_code == 200
    assert disable_response.json()["encryption_enabled"] is False

    rotate_response = client.post(
        "/api/v1/settings/file-encryption/rotate",
        headers=auth_headers,
        json={"key": "new-ui-provided-key"},
    )

    assert rotate_response.status_code == 200
    body = rotate_response.json()
    assert body["key_configured"] is True
    assert body["active_key_id"].startswith("key_")
    assert "new-ui-provided-key" not in str(body)

    with Session(get_engine()) as db:
        active_keys = db.execute(select(FileKeyVersion).where(FileKeyVersion.is_active.is_(True))).scalars().all()
        assert len(active_keys) == 1
        assert active_keys[0].key_material == "new-ui-provided-key"


def test_uploaded_markdown_can_be_read_after_decryption(
    client: TestClient, auth_headers: dict[str, str]
) -> None:
    """加密上传后的 Markdown 可以通过读取接口解密返回。"""

    content = "# Doc\n\nhello markdown\n"
    upload_response = client.post(
        "/api/files/upload",
        headers=auth_headers,
        data={"path_id": "root"},
        files={"file": ("doc.markdown", content.encode("utf-8"), "text/markdown")},
    )
    assert upload_response.status_code == 201
    file_id = upload_response.json()["file_id"]

    read_response = client.get(f"/api/files/{file_id}/markdown", headers=auth_headers)

    assert read_response.status_code == 200
    assert read_response.json()["content"] == content
    with Session(get_engine()) as db:
        stmt = select(AuditLog).where(
            AuditLog.action_type == "read_markdown",
            AuditLog.action_result == "success",
            AuditLog.target_id == file_id,
        )
        assert db.execute(stmt).scalar_one_or_none() is not None


def test_upload_duplicate_name_auto_renames_by_default(client: TestClient, auth_headers: dict[str, str]) -> None:
    """同目录上传同名文件默认自动追加序号，不返回冲突。"""

    first = client.post(
        "/api/files/upload",
        headers=auth_headers,
        data={"path_id": "root"},
        files={"file": ("same.txt", b"first", "text/plain")},
    )
    second = client.post(
        "/api/files/upload",
        headers=auth_headers,
        data={"path_id": "root"},
        files={"file": ("same.txt", b"second", "text/plain")},
    )

    assert first.status_code == 201
    assert second.status_code == 201
    assert first.json()["original_name"] == "same.txt"
    assert second.json()["original_name"] == "same(1).txt"
    assert first.json()["file_id"] != second.json()["file_id"]

    export_response = client.get(f"/api/files/{second.json()['file_id']}/export", headers=auth_headers)
    assert export_response.status_code == 200
    assert export_response.content == b"second"


def test_upload_duplicate_name_can_overwrite_existing_file(client: TestClient, auth_headers: dict[str, str]) -> None:
    """用户选择覆盖时，复用同名文件记录并替换文件内容。"""

    first = client.post(
        "/api/files/upload",
        headers=auth_headers,
        data={"path_id": "root"},
        files={"file": ("same.txt", b"first", "text/plain")},
    )
    overwrite = client.post(
        "/api/files/upload",
        headers=auth_headers,
        data={"path_id": "root", "conflict_strategy": "overwrite"},
        files={"file": ("same.txt", b"second", "text/plain")},
    )

    assert first.status_code == 201
    assert overwrite.status_code == 201
    assert overwrite.json()["file_id"] == first.json()["file_id"]
    assert overwrite.json()["original_name"] == "same.txt"
    assert overwrite.json()["size_bytes"] == len(b"second")

    files_response = client.get("/api/files", headers=auth_headers, params={"path_id": "root"})
    assert files_response.status_code == 200
    assert [item["original_name"] for item in files_response.json()] == ["same.txt"]

    export_response = client.get(f"/api/files/{first.json()['file_id']}/export", headers=auth_headers)
    assert export_response.status_code == 200
    assert export_response.content == b"second"


def test_uploaded_file_is_visible_in_folder_list(
    client: TestClient, auth_headers: dict[str, str]
) -> None:
    """上传成功后，目录文件列表返回用户侧元数据，不暴露存储对象名。"""

    upload_response = client.post(
        "/api/files/upload",
        headers=auth_headers,
        data={"path_id": "root"},
        files={"file": ("folder-list.md", b"# Folder List\n", "text/markdown")},
    )
    assert upload_response.status_code == 201
    uploaded = upload_response.json()

    list_response = client.get("/api/files", headers=auth_headers, params={"path_id": "root"})

    assert list_response.status_code == 200
    files = list_response.json()
    assert len(files) == 1
    assert files[0]["file_id"] == uploaded["file_id"]
    assert files[0]["original_name"] == "folder-list.md"
    assert "storage_object_name" not in files[0]
    assert "storage_path" not in files[0]
    assert "visibility_type" not in files[0]
    assert files[0]["updated_at"]


def test_file_detail_returns_logical_path_without_storage_fields(
    client: TestClient, auth_headers: dict[str, str]
) -> None:
    """文件详情返回业务逻辑路径，但不返回底层存储对象信息。"""

    upload_response = client.post(
        "/api/files/upload",
        headers=auth_headers,
        data={"path_id": "root"},
        files={"file": ("detail.md", b"# Detail\n", "text/markdown")},
    )
    assert upload_response.status_code == 201
    file_id = upload_response.json()["file_id"]

    detail_response = client.get(f"/api/files/{file_id}", headers=auth_headers)

    assert detail_response.status_code == 200
    detail = detail_response.json()
    assert detail["file_id"] == file_id
    assert detail["logical_path"] == "/detail.md"
    assert detail["remark"] is None
    assert "storage_object_name" not in detail
    assert "storage_path" not in detail
    assert "visibility_type" not in detail


def test_file_remark_can_be_saved_and_cleared(
    client: TestClient, auth_headers: dict[str, str]
) -> None:
    """文件备注支持保存和清空，并写入文件元数据。"""

    upload_response = client.post(
        "/api/files/upload",
        headers=auth_headers,
        data={"path_id": "root"},
        files={"file": ("remark.md", b"# Remark\n", "text/markdown")},
    )
    assert upload_response.status_code == 201
    file_id = upload_response.json()["file_id"]

    save_response = client.patch(
        f"/api/files/{file_id}",
        headers=auth_headers,
        json={"remark": "第一行\n第二行"},
    )
    assert save_response.status_code == 200
    assert save_response.json()["remark"] == "第一行\n第二行"

    clear_response = client.patch(
        f"/api/files/{file_id}",
        headers=auth_headers,
        json={"remark": "   "},
    )
    assert clear_response.status_code == 200
    assert clear_response.json()["remark"] is None

    with Session(get_engine()) as db:
        file_info = db.execute(select(FileInfo).where(FileInfo.file_id == file_id)).scalar_one()
        assert file_info.remark is None
        stmt = select(AuditLog).where(
            AuditLog.action_type == "update_file_remark",
            AuditLog.action_result == "success",
            AuditLog.target_id == file_id,
        )
        assert db.execute(stmt).scalars().first() is not None


def test_file_metadata_rename_hidden_summary_tags_and_search(
    client: TestClient, auth_headers: dict[str, str]
) -> None:
    """文件元数据更新、标签绑定和搜索都遵守隐藏过滤。"""

    upload_response = client.post(
        "/api/files/upload",
        headers=auth_headers,
        data={"path_id": "root"},
        files={"file": ("draft.md", b"# Draft\n", "text/markdown")},
    )
    assert upload_response.status_code == 201
    file_id = upload_response.json()["file_id"]

    update_response = client.patch(
        f"/api/files/{file_id}",
        headers=auth_headers,
        json={
            "original_name": "renamed.md",
            "remark": "project alpha",
            "summary_content": "manual summary",
            "is_hidden": True,
        },
    )
    assert update_response.status_code == 200
    updated = update_response.json()
    assert updated["original_name"] == "renamed.md"
    assert updated["logical_path"] == "/renamed.md"
    assert updated["summary_content"] == "manual summary"
    assert updated["is_hidden"] is True

    hidden_search = client.get("/api/files/search", headers=auth_headers, params={"q": "alpha"})
    assert hidden_search.status_code == 200
    assert hidden_search.json()["items"] == []

    unauthorized_visible_search = client.get(
        "/api/files/search",
        headers=auth_headers,
        params={"q": "alpha", "show_hidden": "true"},
    )
    assert unauthorized_visible_search.status_code == 200
    assert unauthorized_visible_search.json()["items"] == []

    session_response = client.put(
        "/api/auth/hidden-content",
        headers=auth_headers,
        json={"enabled": True},
    )
    assert session_response.status_code == 200

    tags_response = client.put(
        f"/api/files/{file_id}/tags",
        headers=auth_headers,
        json={"tag_names": ["work", "alpha", "work"]},
    )
    assert tags_response.status_code == 200
    assert [tag["tag_name"] for tag in tags_response.json()["tags"]] == ["alpha", "work"]

    visible_search = client.get(
        "/api/files/search",
        headers=auth_headers,
        params={"q": "alpha"},
    )
    assert visible_search.status_code == 200
    items = visible_search.json()["items"]
    assert len(items) == 1
    assert items[0]["file_id"] == file_id
    assert items[0]["is_hidden"] is True
    assert "visibility_type" not in items[0]

    with Session(get_engine()) as db:
        file_info = db.execute(select(FileInfo).where(FileInfo.file_id == file_id)).scalar_one()
        assert file_info.original_name == "renamed.md"
        assert file_info.summary_source == "manual"
        assert db.execute(select(FileTag).where(FileTag.tag_name == "alpha")).scalar_one_or_none() is not None
        assert len(db.execute(select(FileTagRel).where(FileTagRel.file_id == file_id)).scalars().all()) == 2


def test_file_tag_suggestions_match_existing_tags_and_weight_full_document(
    client: TestClient, auth_headers: dict[str, str]
) -> None:
    """标签建议读取全文：已有标签优先，后半段高频词不能被截断。"""

    tag_response = client.post("/api/tags", headers=auth_headers, json={"tag_name": "知识图谱"})
    assert tag_response.status_code == 201
    first_half = ("普通内容 " * 1200).encode("utf-8")
    second_half = ("向量检索 " * 220 + "知识图谱 " * 8).encode("utf-8")
    upload_response = client.post(
        "/api/files/upload",
        headers=auth_headers,
        data={"path_id": "root", "encryption_enabled": "true"},
        files={"file": ("large.md", "# 文档标题\n".encode("utf-8") + first_half + second_half, "text/markdown")},
    )
    assert upload_response.status_code == 201

    response = client.post(
        f"/api/files/{upload_response.json()['file_id']}/tag-suggestions",
        headers=auth_headers,
    )

    assert response.status_code == 200
    items = response.json()["items"]
    names = [item["tag_name"] for item in items]
    assert names[0] == "知识图谱"
    assert items[0]["source"] == "existing_tag_match"
    assert items[0]["matched_count"] >= 8
    assert "向量检索" in names

    oversized_response = client.post(
        f"/api/files/{upload_response.json()['file_id']}/tag-suggestions",
        headers=auth_headers,
        params={"limit": 81},
    )
    assert oversized_response.status_code == 422


def test_saved_file_tags_join_only_visible_session_tokenizer(
    client: TestClient, auth_headers: dict[str, str], monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.services.tag_suggestion_service import _StreamKeywordAnalyzer

    word = "星际知识编排平台"
    uploaded = client.post(
        "/api/files/upload", headers=auth_headers, data={"path_id": "root"},
        files={"file": ("dictionary.txt", word.encode("utf-8"), "text/plain")},
    )
    assert uploaded.status_code == 201
    file_id = uploaded.json()["file_id"]
    assert client.put(f"/api/files/{file_id}/tags", headers=auth_headers,
                      json={"tag_names": [word]}).status_code == 200
    observed = []
    initialize = _StreamKeywordAnalyzer.__post_init__

    def capture_dictionary(self):
        initialize(self)
        observed.append(word in list(self.tokenizer.cut(word)))

    monkeypatch.setattr(_StreamKeywordAnalyzer, "__post_init__", capture_dictionary)

    def suggest():
        assert client.post(f"/api/files/{visible_id}/tag-suggestions", headers=auth_headers).status_code == 200

    visible_id = file_id
    suggest()
    # 隐藏原文档后，该标签仅关联隐藏文件，不应继续进入普通会话的词典。
    assert client.patch(f"/api/files/{file_id}", headers=auth_headers,
                        json={"is_hidden": True}).status_code == 200
    visible = client.post(
        "/api/files/upload", headers=auth_headers, data={"path_id": "root"},
        files={"file": ("visible.txt", b"visible content", "text/plain")},
    )
    assert visible.status_code == 201
    visible_id = visible.json()["file_id"]
    suggest()
    assert client.put("/api/auth/hidden-content", headers=auth_headers,
                      json={"enabled": True}).status_code == 200
    suggest()
    assert client.put("/api/auth/hidden-content", headers=auth_headers,
                      json={"enabled": False}).status_code == 200
    suggest()
    assert observed == [True, False, True, False]


def test_file_tag_suggestions_respect_hidden_visibility_and_file_type(
    client: TestClient, auth_headers: dict[str, str]
) -> None:
    """标签建议遵守隐藏过滤，且只支持文本型文档。"""

    hidden_upload = client.post(
        "/api/files/upload",
        headers=auth_headers,
        data={"path_id": "root", "encryption_enabled": "true", "is_hidden": "true"},
        files={"file": ("hidden.md", "隐藏内容 知识图谱".encode("utf-8"), "text/markdown")},
    )
    assert hidden_upload.status_code == 201

    hidden_response = client.post(
        f"/api/files/{hidden_upload.json()['file_id']}/tag-suggestions",
        headers=auth_headers,
    )
    assert hidden_response.status_code == 404

    visible_session = client.put(
        "/api/auth/hidden-content",
        headers=auth_headers,
        json={"enabled": True},
    )
    assert visible_session.status_code == 200
    visible_response = client.post(
        f"/api/files/{hidden_upload.json()['file_id']}/tag-suggestions",
        headers=auth_headers,
    )
    assert visible_response.status_code == 200

    image_upload = client.post(
        "/api/files/upload",
        headers=auth_headers,
        data={"path_id": "root", "encryption_enabled": "true"},
        files={"file": ("image.png", b"not-an-image", "image/png")},
    )
    assert image_upload.status_code == 201
    unsupported_response = client.post(
        f"/api/files/{image_upload.json()['file_id']}/tag-suggestions",
        headers=auth_headers,
    )
    assert unsupported_response.status_code == 415
    assert unsupported_response.json()["error_code"] == "unsupported_file_type"


def test_tag_management_usage_respects_hidden_visibility(
    client: TestClient, auth_headers: dict[str, str]
) -> None:
    """标签列表、使用量和标签文章列表都按当前会话可见文件计算。"""

    visible_file = client.post(
        "/api/files/upload",
        headers=auth_headers,
        data={"path_id": "root", "encryption_enabled": "true"},
        files={"file": ("visible.md", b"# Visible\n", "text/markdown")},
    ).json()
    hidden_file = client.post(
        "/api/files/upload",
        headers=auth_headers,
        data={"path_id": "root", "encryption_enabled": "true", "is_hidden": "true"},
        files={"file": ("hidden.md", b"# Hidden\n", "text/markdown")},
    ).json()
    hidden_path = client.post(
        "/api/paths",
        headers=auth_headers,
        json={"path_name": "Hidden Tags", "parent_path_id": "root", "is_hidden": True},
    ).json()
    assert client.post("/api/tags", headers=auth_headers, json={"tag_name": "visible-only"}).is_success
    hidden_tag = client.post("/api/tags", headers=auth_headers, json={"tag_name": "hidden-only"}).json()
    shared_tag = client.post("/api/tags", headers=auth_headers, json={"tag_name": "shared"}).json()
    hidden_path_tag = client.post("/api/tags", headers=auth_headers, json={"tag_name": "hidden-path-only"}).json()
    unused_tag = client.post("/api/tags", headers=auth_headers, json={"tag_name": "unused"}).json()

    session_response = client.put("/api/auth/hidden-content", headers=auth_headers, json={"enabled": True})
    assert session_response.status_code == 200
    hidden_path_file = client.post(
        "/api/files/upload",
        headers=auth_headers,
        data={"path_id": hidden_path["path_id"], "encryption_enabled": "true"},
        files={"file": ("hidden-path.md", b"# Hidden path\n", "text/markdown")},
    ).json()
    assert client.put(
        f"/api/files/{visible_file['file_id']}/tags",
        headers=auth_headers,
        json={"tag_names": ["visible-only", "shared"]},
    ).status_code == 200
    assert client.put(
        f"/api/files/{hidden_file['file_id']}/tags",
        headers=auth_headers,
        json={"tag_names": ["hidden-only", "shared"]},
    ).status_code == 200
    assert client.put(
        f"/api/files/{hidden_path_file['file_id']}/tags",
        headers=auth_headers,
        json={"tag_names": ["hidden-path-only"]},
    ).status_code == 200
    assert client.put("/api/auth/hidden-content", headers=auth_headers, json={"enabled": False}).status_code == 200

    response = client.get(
        "/api/tags",
        headers=auth_headers,
        params={"with_usage": "true", "include_unused": "true"},
    )
    assert response.status_code == 200
    counts = {item["tag_name"]: item["file_count"] for item in response.json()}
    assert counts == {"shared": 1, "unused": 0, "visible-only": 1}
    assert hidden_tag["tag_name"] not in counts
    assert hidden_path_tag["tag_name"] not in counts

    shared_files = client.get(f"/api/tags/{shared_tag['tag_id']}/files", headers=auth_headers)
    assert shared_files.status_code == 200
    assert [item["file_id"] for item in shared_files.json()["items"]] == [visible_file["file_id"]]

    assert client.put("/api/auth/hidden-content", headers=auth_headers, json={"enabled": True}).status_code == 200
    visible_response = client.get(
        "/api/tags",
        headers=auth_headers,
        params={"with_usage": "true", "include_unused": "true"},
    )
    visible_counts = {item["tag_name"]: item["file_count"] for item in visible_response.json()}
    assert visible_counts["shared"] == 2
    assert visible_counts["hidden-only"] == 1
    assert visible_counts["hidden-path-only"] == 1
    assert visible_counts[unused_tag["tag_name"]] == 0


def test_tag_management_import_update_and_delete(
    client: TestClient, auth_headers: dict[str, str]
) -> None:
    """批量导入支持多种分隔符，标签可更新和停用。"""

    existing = client.post("/api/tags", headers=auth_headers, json={"tag_name": "alpha"}).json()
    response = client.post(
        "/api/tags/import",
        headers=auth_headers,
        json={"raw_text": "alpha， beta ，Alpha，gamma", "delimiter": "comma_cn"},
    )
    assert response.status_code == 200
    body = response.json()
    assert body["total_created"] == 2
    assert body["total_reused"] == 1
    assert {item["tag_name"] for item in body["created"]} == {"beta", "gamma"}
    assert [item["tag_id"] for item in body["reused"]] == [existing["tag_id"]]

    delimiter_payloads = [
        ("newline", "line-a\nline-b"),
        ("comma_en", "comma-a,comma-b"),
        ("hash", "hash-a#hash-b"),
        ("slash", "slash-a/slash-b"),
        ("semicolon", "semi-a;semi-b"),
        ("custom", "custom-a|custom-b"),
    ]
    for delimiter, raw_text in delimiter_payloads:
        payload = {"raw_text": raw_text, "delimiter": delimiter}
        if delimiter == "custom":
            payload["custom_delimiter"] = "|"
        import_response = client.post("/api/tags/import", headers=auth_headers, json=payload)
        assert import_response.status_code == 200
        assert import_response.json()["total_created"] == 2

    missing_custom = client.post(
        "/api/tags/import",
        headers=auth_headers,
        json={"raw_text": "a|b", "delimiter": "custom"},
    )
    assert missing_custom.status_code == 422

    too_many = client.post(
        "/api/tags/import",
        headers=auth_headers,
        json={"raw_text": ",".join(f"tag-{index}" for index in range(501)), "delimiter": "comma_en"},
    )
    assert too_many.status_code == 422

    updated = client.patch(
        f"/api/tags/{existing['tag_id']}",
        headers=auth_headers,
        json={"tag_name": "alpha-renamed", "tag_color": "#3366ff"},
    )
    assert updated.status_code == 200
    assert updated.json()["tag_name"] == "alpha-renamed"
    assert updated.json()["tag_color"] == "#3366ff"

    delete_response = client.delete(f"/api/tags/{existing['tag_id']}", headers=auth_headers)
    assert delete_response.status_code == 204
    recreate = client.post("/api/tags", headers=auth_headers, json={"tag_name": "alpha-renamed"})
    assert recreate.status_code == 201


def test_image_preview_stream_decrypts_uploaded_content(
    client: TestClient, auth_headers: dict[str, str]
) -> None:
    """图片预览接口返回解密后的文件内容。"""

    payload = b"\x89PNG\r\n\x1a\nfake-image"
    upload_response = client.post(
        "/api/files/upload",
        headers=auth_headers,
        data={"path_id": "root"},
        files={"file": ("image.png", payload, "image/png")},
    )
    assert upload_response.status_code == 201
    file_id = upload_response.json()["file_id"]

    preview_response = client.get(f"/api/files/{file_id}/preview", headers=auth_headers)

    assert preview_response.status_code == 200
    assert preview_response.headers["content-type"].startswith("image/png")
    assert preview_response.content == payload


def test_single_file_export_streams_decrypted_original_content(
    client: TestClient, auth_headers: dict[str, str]
) -> None:
    """单文件导出返回原始文件名和解密后的文件本体。"""

    payload = "导出正文\nplain export\n".encode("utf-8")
    upload_response = client.post(
        "/api/files/upload",
        headers=auth_headers,
        data={"path_id": "root", "encryption_enabled": "true"},
        files={"file": ("export.txt", payload, "text/plain")},
    )
    assert upload_response.status_code == 201
    file_id = upload_response.json()["file_id"]

    export_response = client.get(f"/api/files/{file_id}/export", headers=auth_headers)

    assert export_response.status_code == 200
    assert export_response.headers["content-type"].startswith("text/plain")
    assert "filename*=UTF-8''export.txt" in export_response.headers["content-disposition"]
    assert export_response.content == payload

    with Session(get_engine()) as db:
        stmt = select(AuditLog).where(
            AuditLog.action_type == "export_file",
            AuditLog.action_result == "success",
            AuditLog.target_id == file_id,
        )
        assert db.execute(stmt).scalar_one_or_none() is not None


def test_batch_export_single_file_returns_original_file_body(
    client: TestClient, auth_headers: dict[str, str]
) -> None:
    """批量导出只有一个文件时直接返回文件本体，不生成 zip。"""

    payload = b"single body"
    upload_response = client.post(
        "/api/files/upload",
        headers=auth_headers,
        data={"path_id": "root"},
        files={"file": ("single.bin", payload, "application/octet-stream")},
    )
    assert upload_response.status_code == 201
    file_id = upload_response.json()["file_id"]

    export_response = client.post(
        "/api/files/export",
        headers=auth_headers,
        json={"file_ids": [file_id]},
    )

    assert export_response.status_code == 200
    assert export_response.headers["content-type"].startswith("application/octet-stream")
    assert "filename*=UTF-8''single.bin" in export_response.headers["content-disposition"]
    assert export_response.content == payload


def test_batch_export_multiple_files_returns_zip_with_unique_names(
    client: TestClient, auth_headers: dict[str, str]
) -> None:
    """多个文件批量导出为 zip，包内平铺文件并处理重名。"""

    path_response = client.post(
        "/api/paths",
        headers=auth_headers,
        json={"path_name": "Export", "parent_path_id": "root"},
    )
    assert path_response.status_code == 201

    first = client.post(
        "/api/files/upload",
        headers=auth_headers,
        data={"path_id": "root"},
        files={"file": ("same.txt", b"first", "text/plain")},
    )
    second = client.post(
        "/api/files/upload",
        headers=auth_headers,
        data={"path_id": path_response.json()["path_id"]},
        files={"file": ("same.txt", b"second", "text/plain")},
    )
    assert first.status_code == 201
    assert second.status_code == 201

    export_response = client.post(
        "/api/files/export",
        headers=auth_headers,
        json={"file_ids": [first.json()["file_id"], second.json()["file_id"]]},
    )

    assert export_response.status_code == 200
    assert export_response.headers["content-type"].startswith("application/zip")
    assert export_response.headers["content-disposition"].endswith(".zip")
    with zipfile.ZipFile(BytesIO(export_response.content)) as archive:
        assert archive.namelist() == ["same.txt", "same(1).txt"]
        assert archive.read("same.txt") == b"first"
        assert archive.read("same(1).txt") == b"second"


def test_export_respects_hidden_visibility_flag(
    client: TestClient, auth_headers: dict[str, str]
) -> None:
    """隐藏文件默认不可导出，开启当前会话隐藏展示后才可导出。"""

    payload = b"hidden export"
    upload_response = client.post(
        "/api/files/upload",
        headers=auth_headers,
        data={"path_id": "root", "is_hidden": "true"},
        files={"file": ("hidden-export.txt", payload, "text/plain")},
    )
    assert upload_response.status_code == 201
    file_id = upload_response.json()["file_id"]

    assert client.get(f"/api/files/{file_id}/export", headers=auth_headers).status_code == 404
    hidden_batch = client.post(
        "/api/files/export",
        headers=auth_headers,
        json={"file_ids": [file_id]},
    )
    assert hidden_batch.status_code == 404

    session_response = client.put(
        "/api/auth/hidden-content",
        headers=auth_headers,
        json={"enabled": True},
    )
    assert session_response.status_code == 200

    visible_export = client.get(f"/api/files/{file_id}/export", headers=auth_headers)
    assert visible_export.status_code == 200
    assert visible_export.content == payload


def test_unencrypted_video_stream_supports_http_range(
    client: TestClient, auth_headers: dict[str, str]
) -> None:
    """未加密视频按 HTTP Range 返回浏览器可拖动播放所需的 206 响应。"""

    payload = b"0123456789" * 30
    upload_response = client.post(
        "/api/files/upload",
        headers=auth_headers,
        data={"path_id": "root", "encryption_enabled": "false"},
        files={"file": ("clip.mp4", payload, "video/mp4")},
    )
    assert upload_response.status_code == 201
    file_id = upload_response.json()["file_id"]

    token_response = client.post(f"/api/files/{file_id}/preview-token", headers=auth_headers)
    assert token_response.status_code == 200
    preview_url = token_response.json()["preview_url"]

    stream_response = client.get(preview_url, headers={"Range": "bytes=10-109"})

    assert stream_response.status_code == 206
    assert stream_response.headers["accept-ranges"] == "bytes"
    assert stream_response.headers["content-range"] == f"bytes 10-109/{len(payload)}"
    assert stream_response.headers["content-length"] == "100"
    assert stream_response.headers["content-type"].startswith("video/mp4")
    assert stream_response.content == payload[10:110]


def test_encrypted_video_stream_supports_cross_chunk_range(
    client: TestClient, auth_headers: dict[str, str]
) -> None:
    """加密视频 Range 跨越多个加密分块时仍返回正确明文片段。"""

    chunk_size = get_settings().upload_chunk_size
    payload = bytes((index % 251 for index in range(chunk_size + 512)))
    upload_response = client.post(
        "/api/files/upload",
        headers=auth_headers,
        data={"path_id": "root", "encryption_enabled": "true"},
        files={"file": ("encrypted.mp4", payload, "video/mp4")},
    )
    assert upload_response.status_code == 201
    file_id = upload_response.json()["file_id"]

    token_response = client.post(f"/api/files/{file_id}/preview-token", headers=auth_headers)
    assert token_response.status_code == 200
    preview_url = token_response.json()["preview_url"]
    start = chunk_size - 64
    end = chunk_size + 127

    stream_response = client.get(preview_url, headers={"Range": f"bytes={start}-{end}"})

    assert stream_response.status_code == 206
    assert stream_response.headers["content-range"] == f"bytes {start}-{end}/{len(payload)}"
    assert stream_response.content == payload[start : end + 1]


def test_video_stream_token_validation_and_type_checks(
    client: TestClient, auth_headers: dict[str, str]
) -> None:
    """视频流只接受短时效视频预览 Token，且拒绝非视频文件。"""

    upload_response = client.post(
        "/api/files/upload",
        headers=auth_headers,
        data={"path_id": "root"},
        files={"file": ("note.txt", b"plain", "text/plain")},
    )
    assert upload_response.status_code == 201
    file_id = upload_response.json()["file_id"]

    assert client.post(f"/api/files/{file_id}/preview-token", headers=auth_headers).status_code == 415
    assert client.get(f"/api/files/{file_id}/video-stream").status_code == 401

    expired = now_utc() - timedelta(minutes=1)
    expired_token = jwt.encode(
        {
            "sub": "user_admin",
            "fid": file_id,
            "purpose": "video_preview",
            "exp": expired.replace(tzinfo=timezone.utc),
        },
        get_settings().effective_jwt_secret,
        algorithm=get_settings().jwt_algorithm,
    )
    assert client.get(f"/api/files/{file_id}/video-stream", params={"token": expired_token}).status_code == 401

    wrong_purpose_token = jwt.encode(
        {
            "sub": "user_admin",
            "fid": file_id,
            "purpose": "image_preview",
            "exp": (now_utc() + timedelta(minutes=5)).replace(tzinfo=timezone.utc),
        },
        get_settings().effective_jwt_secret,
        algorithm=get_settings().jwt_algorithm,
    )
    assert client.get(f"/api/files/{file_id}/video-stream", params={"token": wrong_purpose_token}).status_code == 401


def test_hidden_video_preview_token_respects_visibility_flag(
    client: TestClient, auth_headers: dict[str, str]
) -> None:
    """隐藏视频默认不能签发播放 Token，显式显示隐藏内容后才可播放。"""

    payload = b"hidden-video"
    upload_response = client.post(
        "/api/files/upload",
        headers=auth_headers,
        data={"path_id": "root", "is_hidden": "true"},
        files={"file": ("hidden.mp4", payload, "video/mp4")},
    )
    assert upload_response.status_code == 201
    file_id = upload_response.json()["file_id"]

    hidden_token_response = client.post(f"/api/files/{file_id}/preview-token", headers=auth_headers)
    assert hidden_token_response.status_code == 404

    unauthorized_token_response = client.post(
        f"/api/files/{file_id}/preview-token",
        headers=auth_headers,
        params={"show_hidden": "true"},
    )
    assert unauthorized_token_response.status_code == 404

    session_response = client.put(
        "/api/auth/hidden-content",
        headers=auth_headers,
        json={"enabled": True},
    )
    assert session_response.status_code == 200

    visible_token_response = client.post(
        f"/api/files/{file_id}/preview-token",
        headers=auth_headers,
    )
    assert visible_token_response.status_code == 200
    stream_response = client.get(visible_token_response.json()["preview_url"], headers={"Range": "bytes=0-5"})
    assert stream_response.status_code == 206
    assert stream_response.content == payload[:6]


def test_file_can_be_moved_and_deleted(
    client: TestClient, auth_headers: dict[str, str]
) -> None:
    """文件支持移动目录和删除，删除后不再暴露详情并清理对象。"""

    path_response = client.post(
        "/api/paths",
        headers=auth_headers,
        json={"path_name": "Archive", "parent_path_id": "root"},
    )
    assert path_response.status_code == 201
    target_path_id = path_response.json()["path_id"]

    upload_response = client.post(
        "/api/files/upload",
        headers=auth_headers,
        data={"path_id": "root"},
        files={"file": ("movable.md", b"# Move\n", "text/markdown")},
    )
    assert upload_response.status_code == 201
    file_id = upload_response.json()["file_id"]

    with Session(get_engine()) as db:
        file_info = db.execute(select(FileInfo).where(FileInfo.file_id == file_id)).scalar_one()
        object_path = get_settings().storage_root_path / Path(file_info.storage_path)
        assert object_path.exists()

    move_response = client.patch(
        f"/api/files/{file_id}/move",
        headers=auth_headers,
        json={"path_id": target_path_id},
    )
    assert move_response.status_code == 200
    assert move_response.json()["path_id"] == target_path_id
    assert move_response.json()["logical_path"] == "/Archive/movable.md"

    assert client.get("/api/files", headers=auth_headers, params={"path_id": "root"}).json() == []
    moved_files = client.get(
        "/api/files",
        headers=auth_headers,
        params={"path_id": target_path_id},
    ).json()
    assert [item["file_id"] for item in moved_files] == [file_id]
    with Session(get_engine()) as db:
        moved_file_info = db.execute(select(FileInfo).where(FileInfo.file_id == file_id)).scalar_one()
        moved_object_path = get_settings().storage_root_path / Path(moved_file_info.storage_path)
        assert moved_object_path.exists()
        assert not object_path.exists()

    delete_response = client.delete(f"/api/files/{file_id}", headers=auth_headers)
    assert delete_response.status_code == 204
    assert client.get(f"/api/files/{file_id}", headers=auth_headers).status_code == 404
    assert not moved_object_path.exists()

    with Session(get_engine()) as db:
        file_info = db.execute(select(FileInfo).where(FileInfo.file_id == file_id)).scalar_one()
        assert file_info.status == "deleted"
        stmt = select(AuditLog).where(
            AuditLog.action_type == "delete_file",
            AuditLog.action_result == "success",
            AuditLog.target_id == file_id,
        )
        assert db.execute(stmt).scalar_one_or_none() is not None


def test_files_can_be_deleted_in_batch(
    client: TestClient, auth_headers: dict[str, str]
) -> None:
    """批量删除会软删全部所选文件，并清理对应存储对象。"""

    first = client.post(
        "/api/files/upload",
        headers=auth_headers,
        data={"path_id": "root"},
        files={"file": ("first.md", b"# First\n", "text/markdown")},
    )
    second = client.post(
        "/api/files/upload",
        headers=auth_headers,
        data={"path_id": "root"},
        files={"file": ("second.txt", b"Second", "text/plain")},
    )
    assert first.status_code == 201
    assert second.status_code == 201
    file_ids = [first.json()["file_id"], second.json()["file_id"]]

    with Session(get_engine()) as db:
        object_paths = [
            get_settings().storage_root_path / Path(file_info.storage_path)
            for file_info in db.execute(select(FileInfo).where(FileInfo.file_id.in_(file_ids))).scalars().all()
        ]
        assert all(path.exists() for path in object_paths)

    delete_response = client.post(
        "/api/files/delete",
        headers=auth_headers,
        json={"file_ids": [file_ids[0], file_ids[1], file_ids[0]]},
    )

    assert delete_response.status_code == 204
    assert client.get("/api/files", headers=auth_headers, params={"path_id": "root"}).json() == []
    assert all(not path.exists() for path in object_paths)

    with Session(get_engine()) as db:
        statuses = {
            file_info.file_id: file_info.status
            for file_info in db.execute(select(FileInfo).where(FileInfo.file_id.in_(file_ids))).scalars().all()
        }
        assert statuses == {file_ids[0]: "deleted", file_ids[1]: "deleted"}
        stmt = select(AuditLog).where(
            AuditLog.action_type == "delete_files",
            AuditLog.action_result == "success",
        )
        assert db.execute(stmt).scalar_one_or_none() is not None


def test_move_file_duplicate_name_auto_renames(
    client: TestClient, auth_headers: dict[str, str]
) -> None:
    """移动到已有同名文件的目录时自动改名。"""

    path_response = client.post(
        "/api/paths",
        headers=auth_headers,
        json={"path_name": "Archive", "parent_path_id": "root"},
    )
    assert path_response.status_code == 201
    target_path_id = path_response.json()["path_id"]

    existing = client.post(
        "/api/files/upload",
        headers=auth_headers,
        data={"path_id": target_path_id},
        files={"file": ("same.md", b"# Existing\n", "text/markdown")},
    )
    moving = client.post(
        "/api/files/upload",
        headers=auth_headers,
        data={"path_id": "root"},
        files={"file": ("same.md", b"# Moving\n", "text/markdown")},
    )
    assert existing.status_code == 201
    assert moving.status_code == 201

    move_response = client.patch(
        f"/api/files/{moving.json()['file_id']}/move",
        headers=auth_headers,
        json={"path_id": target_path_id},
    )

    assert move_response.status_code == 200
    assert move_response.json()["original_name"] == "same(1).md"
    assert move_response.json()["logical_path"] == "/Archive/same(1).md"


def test_storage_inventory_warns_when_active_file_is_missing(
    client: TestClient,
    auth_headers: dict[str, str],
    caplog,
) -> None:
    """SQLite 清单内个别文件缺失只记录告警，不阻断校验。"""

    upload_response = client.post(
        "/api/files/upload",
        headers=auth_headers,
        data={"path_id": "root"},
        files={"file": ("missing.md", b"# Missing\n", "text/markdown")},
    )
    assert upload_response.status_code == 201
    file_id = upload_response.json()["file_id"]
    with Session(get_engine()) as db:
        file_info = db.execute(select(FileInfo).where(FileInfo.file_id == file_id)).scalar_one()
        object_path = get_settings().storage_root_path / Path(file_info.storage_path)
    object_path.unlink()

    caplog.set_level("WARNING", logger="pfmt.storage")
    StorageIntegrityService(get_settings()).verify_inventory()

    assert "SQLite 清单中的文件缺失真实存储对象" in caplog.text


def test_hidden_file_detail_and_markdown_respect_visibility_flag(
    client: TestClient, auth_headers: dict[str, str]
) -> None:
    """隐藏文件不能通过详情或 Markdown 读取接口绕过显示隐藏内容开关。"""

    upload_response = client.post(
        "/api/files/upload",
        headers=auth_headers,
        data={"path_id": "root", "is_hidden": "true"},
        files={"file": ("hidden.md", b"# Hidden\n", "text/markdown")},
    )
    assert upload_response.status_code == 201
    file_id = upload_response.json()["file_id"]

    assert client.get(f"/api/files/{file_id}", headers=auth_headers).status_code == 404
    assert client.get(f"/api/files/{file_id}/markdown", headers=auth_headers).status_code == 404

    unauthorized_detail = client.get(
        f"/api/files/{file_id}",
        headers=auth_headers,
        params={"show_hidden": "true"},
    )
    assert unauthorized_detail.status_code == 404

    session_response = client.put(
        "/api/auth/hidden-content",
        headers=auth_headers,
        json={"enabled": True},
    )
    assert session_response.status_code == 200

    visible_detail = client.get(
        f"/api/files/{file_id}",
        headers=auth_headers,
    )
    assert visible_detail.status_code == 200
    assert visible_detail.json()["is_hidden"] is True


def test_hidden_parent_and_ancestor_hide_child_files_from_all_read_paths(
    client: TestClient, auth_headers: dict[str, str]
) -> None:
    """隐藏祖先目录下的非隐藏文件不能通过读取、搜索、导出或嵌入链路绕过会话开关。"""

    hidden_parent = client.post(
        "/api/paths",
        headers=auth_headers,
        json={"path_name": "Hidden Parent", "parent_path_id": "root", "is_hidden": True},
    )
    assert hidden_parent.status_code == 201

    enable_response = client.put(
        "/api/auth/hidden-content",
        headers=auth_headers,
        json={"enabled": True},
    )
    assert enable_response.status_code == 200

    child = client.post(
        "/api/paths",
        headers=auth_headers,
        json={"path_name": "Visible Child", "parent_path_id": hidden_parent.json()["path_id"]},
    )
    assert child.status_code == 201
    child_path_id = child.json()["path_id"]

    text_payload = b"ancestor-hidden searchable alpha"
    text_upload = client.post(
        "/api/files/upload",
        headers=auth_headers,
        data={"path_id": child_path_id},
        files={"file": ("ancestor-note.txt", text_payload, "text/plain")},
    )
    image_upload = client.post(
        "/api/files/upload",
        headers=auth_headers,
        data={"path_id": child_path_id},
        files={"file": ("ancestor-image.png", b"ancestor-png", "image/png")},
    )
    video_upload = client.post(
        "/api/files/upload",
        headers=auth_headers,
        data={"path_id": child_path_id},
        files={"file": ("ancestor-video.mp4", b"ancestor-video", "video/mp4")},
    )
    assert text_upload.status_code == 201
    assert image_upload.status_code == 201
    assert video_upload.status_code == 201
    text_id = text_upload.json()["file_id"]
    image_id = image_upload.json()["file_id"]
    video_id = video_upload.json()["file_id"]

    disable_response = client.put(
        "/api/auth/hidden-content",
        headers=auth_headers,
        json={"enabled": False},
    )
    assert disable_response.status_code == 200

    assert client.get("/api/files", headers=auth_headers, params={"path_id": child_path_id}).status_code == 404
    assert client.get(f"/api/files/{text_id}", headers=auth_headers, params={"show_hidden": "true"}).status_code == 404
    assert client.get(f"/api/files/{text_id}/text", headers=auth_headers).status_code == 404
    assert client.get(f"/api/files/{text_id}/document", headers=auth_headers).status_code == 404
    assert client.get("/api/files/search", headers=auth_headers, params={"q": "ancestor-hidden"}).json()["items"] == []
    assert (
        client.get(
            "/api/files/search",
            headers=auth_headers,
            params={"q": "ancestor-hidden", "show_hidden": "true"},
        ).json()["items"]
        == []
    )
    assert client.get(f"/api/files/{text_id}/export", headers=auth_headers, params={"show_hidden": "true"}).status_code == 404
    assert client.post("/api/files/export", headers=auth_headers, json={"file_ids": [text_id]}).status_code == 404
    assert client.get(f"/api/files/{image_id}/preview", headers=auth_headers).status_code == 404
    assert client.post(f"/api/files/{image_id}/embed-token", headers=auth_headers, params={"show_hidden": "true"}).status_code == 404
    assert client.post(f"/api/files/{video_id}/preview-token", headers=auth_headers).status_code == 404

    enable_again = client.put(
        "/api/auth/hidden-content",
        headers=auth_headers,
        json={"enabled": True},
    )
    assert enable_again.status_code == 200

    visible_list = client.get("/api/files", headers=auth_headers, params={"path_id": child_path_id})
    assert visible_list.status_code == 200
    assert {item["file_id"] for item in visible_list.json()} == {text_id, image_id, video_id}
    assert client.get(f"/api/files/{text_id}/text", headers=auth_headers).json()["content"] == text_payload.decode()
    assert client.get(f"/api/files/{text_id}/export", headers=auth_headers).content == text_payload
    assert client.get(f"/api/files/{image_id}/preview", headers=auth_headers).content == b"ancestor-png"

    embed_token = client.post(f"/api/files/{image_id}/embed-token", headers=auth_headers)
    assert embed_token.status_code == 200
    assert client.get(embed_token.json()["url"]).content == b"ancestor-png"

    preview_token = client.post(f"/api/files/{video_id}/preview-token", headers=auth_headers)
    assert preview_token.status_code == 200
    assert client.get(preview_token.json()["preview_url"]).content == b"ancestor-video"


def test_non_markdown_file_still_rejects_markdown_read(
    client: TestClient, auth_headers: dict[str, str]
) -> None:
    """非 Markdown 文件进入详情后，读取正文接口仍返回不支持。"""

    upload_response = client.post(
        "/api/files/upload",
        headers=auth_headers,
        data={"path_id": "root"},
        files={"file": ("image.png", b"not-a-real-png", "image/png")},
    )
    assert upload_response.status_code == 201
    file_id = upload_response.json()["file_id"]

    read_response = client.get(f"/api/files/{file_id}/markdown", headers=auth_headers)

    assert read_response.status_code == 415


def test_plain_text_file_can_be_read_after_decryption(
    client: TestClient, auth_headers: dict[str, str]
) -> None:
    """普通文本文件可以进入只读查看接口，Markdown 专用接口仍保持收窄。"""

    content = "第一行\nplain text\n"
    upload_response = client.post(
        "/api/files/upload",
        headers=auth_headers,
        data={"path_id": "root", "encryption_enabled": "true"},
        files={"file": ("note.txt", content.encode("utf-8"), "text/plain")},
    )
    assert upload_response.status_code == 201
    file_id = upload_response.json()["file_id"]

    markdown_response = client.get(f"/api/files/{file_id}/markdown", headers=auth_headers)
    assert markdown_response.status_code == 415

    text_response = client.get(f"/api/files/{file_id}/text", headers=auth_headers)

    assert text_response.status_code == 200
    body = text_response.json()
    assert body["file_id"] == file_id
    assert body["original_name"] == "note.txt"
    assert body["content"] == content


def test_document_endpoint_reads_text_markdown_and_html(
    client: TestClient, auth_headers: dict[str, str]
) -> None:
    """统一文档接口覆盖 txt、Markdown 和 HTML。"""

    cases = [
        ("note.txt", "plain text", "text/plain", "plain_text"),
        ("note.md", "# 标题\n正文", "text/markdown", "markdown"),
        ("note.html", "<h1>标题</h1><p>正文</p>", "text/html", "html"),
    ]

    for filename, content, mime_type, expected_format in cases:
        upload_response = client.post(
            "/api/files/upload",
            headers=auth_headers,
            data={"path_id": "root", "encryption_enabled": "true"},
            files={"file": (filename, content.encode("utf-8"), mime_type)},
        )
        assert upload_response.status_code == 201
        file_id = upload_response.json()["file_id"]

        document_response = client.get(f"/api/files/{file_id}/document", headers=auth_headers)

        assert document_response.status_code == 200
        body = document_response.json()
        assert body["file_id"] == file_id
        assert body["document_format"] == expected_format
        assert body["content"] == content
        assert body["editable"] is True
        assert body["rendered_html"]


def test_large_document_read_omits_duplicate_rendered_html(
    client: TestClient, auth_headers: dict[str, str]
) -> None:
    """大文档阅读由前端按章节渲染，接口不应再额外传输整篇 HTML。"""

    content = ("# 章节\n\n" + "正文内容\n\n") * 70_000
    upload_response = client.post(
        "/api/files/upload",
        headers=auth_headers,
        data={"path_id": "root", "encryption_enabled": "true"},
        files={"file": ("large.md", content.encode("utf-8"), "text/markdown")},
    )
    assert upload_response.status_code == 201

    response = client.get(f"/api/files/{upload_response.json()['file_id']}/document", headers=auth_headers)

    assert response.status_code == 200
    assert response.json()["content"] == content
    assert response.json()["rendered_html"] is None


def test_document_read_section_returns_only_requested_chapter(
    client: TestClient, auth_headers: dict[str, str]
) -> None:
    content = "# 第一章\n\n甲\n\n# 第二章\n\n乙\n\n# 第三章\n\n丙"
    upload_response = client.post(
        "/api/files/upload",
        headers=auth_headers,
        data={"path_id": "root", "encryption_enabled": "true"},
        files={"file": ("chapters.md", content.encode("utf-8"), "text/markdown")},
    )
    assert upload_response.status_code == 201

    response = client.get(
        f"/api/files/{upload_response.json()['file_id']}/document?read_section=1",
        headers=auth_headers,
    )

    assert response.status_code == 200
    body = response.json()
    assert body["content"] == "# 第二章\n\n乙\n"
    assert body["active_section_index"] == 1
    assert [item["title"] for item in body["read_sections"]] == ["第一章", "第二章", "第三章"]


def test_txt_upload_auto_converts_to_markdown_when_enabled(
    client: TestClient, auth_headers: dict[str, str]
) -> None:
    """开启系统配置后，上传 .txt 文档会自动保存为 Markdown 元数据。"""

    setting_response = client.put(
        "/api/settings/document.auto_convert_txt_to_md",
        headers=auth_headers,
        json={"setting_value": True},
    )
    assert setting_response.status_code == 200
    assert setting_response.json()["setting_value"] is True

    content = "plain heading\n\nbody"
    upload_response = client.post(
        "/api/files/upload",
        headers=auth_headers,
        data={"path_id": "root", "encryption_enabled": "true"},
        files={"file": ("note.txt", content.encode("utf-8"), "text/plain")},
    )

    assert upload_response.status_code == 201
    uploaded = upload_response.json()
    assert uploaded["original_name"] == "note.md"
    assert uploaded["file_ext"] == ".md"
    assert uploaded["mime_type"] == "text/markdown"
    assert uploaded["file_type"] == "text"
    assert uploaded["size_bytes"] == len(content.encode("utf-8"))

    document_response = client.get(f"/api/files/{uploaded['file_id']}/document", headers=auth_headers)
    assert document_response.status_code == 200
    assert document_response.json()["document_format"] == "markdown"
    assert document_response.json()["content"] == content


def test_create_document_uses_encrypted_generated_file_pipeline(
    client: TestClient, auth_headers: dict[str, str]
) -> None:
    """新建空白文档支持三种格式，并复用随机对象名和加密存储链路。"""

    cases = [
        ("plain_text", "scratch", "scratch.txt", ".txt", "text/plain"),
        ("markdown", "notes.txt", "notes.md", ".md", "text/markdown"),
        ("html", "page", "page.html", ".html", "text/html"),
    ]

    for document_format, requested_name, expected_name, expected_ext, expected_mime in cases:
        response = client.post(
            "/api/files/document",
            headers=auth_headers,
            json={
                "path_id": "root",
                "original_name": requested_name,
                "document_format": document_format,
            },
        )

        assert response.status_code == 201
        body = response.json()
        assert body["original_name"] == expected_name
        assert body["file_ext"] == expected_ext
        assert body["mime_type"] == expected_mime
        assert body["file_type"] == "text"
        assert body["size_bytes"] == 0
        assert body["encryption_enabled"] is True
        assert body["is_hidden"] is False
        assert "storage_object_name" not in body
        assert "storage_path" not in body
        assert "visibility_type" not in body

        read_response = client.get(f"/api/files/{body['file_id']}/document", headers=auth_headers)
        assert read_response.status_code == 200
        assert read_response.json()["document_format"] == document_format
        assert read_response.json()["content"] == ""

        with Session(get_engine()) as db:
            file_info = db.execute(select(FileInfo).where(FileInfo.file_id == body["file_id"])).scalar_one()
            assert file_info.storage_object_name != expected_name
            assert file_info.visibility_type == "normal"
            object_path = get_settings().storage_root_path / Path(file_info.storage_path)
            assert object_path.exists()
            assert object_path.stat().st_size > 0

    duplicate_response = client.post(
        "/api/files/document",
        headers=auth_headers,
        json={
            "path_id": "root",
            "original_name": "scratch",
            "document_format": "plain_text",
        },
    )
    assert duplicate_response.status_code == 201
    assert duplicate_response.json()["original_name"] == "scratch(1).txt"


def test_create_hidden_document_respects_session_visibility(
    client: TestClient, auth_headers: dict[str, str]
) -> None:
    """隐藏文档创建后默认不可见，开启当前会话隐藏展示后才可读取。"""

    response = client.post(
        "/api/files/document",
        headers=auth_headers,
        json={
            "path_id": "root",
            "original_name": "hidden.md",
            "document_format": "markdown",
            "is_hidden": True,
        },
    )
    assert response.status_code == 201
    file_id = response.json()["file_id"]

    list_response = client.get("/api/files", headers=auth_headers, params={"path_id": "root"})
    assert list_response.status_code == 200
    assert [item["file_id"] for item in list_response.json()] == []
    assert client.get(f"/api/files/{file_id}/document", headers=auth_headers).status_code == 404

    session_response = client.put(
        "/api/auth/hidden-content",
        headers=auth_headers,
        json={"enabled": True},
    )
    assert session_response.status_code == 200

    visible_list_response = client.get("/api/files", headers=auth_headers, params={"path_id": "root"})
    assert visible_list_response.status_code == 200
    visible_items = visible_list_response.json()
    assert [item["file_id"] for item in visible_items] == [file_id]
    assert visible_items[0]["is_hidden"] is True

    read_response = client.get(f"/api/files/{file_id}/document", headers=auth_headers)
    assert read_response.status_code == 200
    assert read_response.json()["content"] == ""


def test_document_save_updates_encrypted_content(
    client: TestClient, auth_headers: dict[str, str]
) -> None:
    """保存统一文档会替换加密对象内容，并更新可读正文和文件大小。"""

    original = "before\n"
    updated = "after\n第二行"
    upload_response = client.post(
        "/api/files/upload",
        headers=auth_headers,
        data={"path_id": "root", "encryption_enabled": "true"},
        files={"file": ("editable.txt", original.encode("utf-8"), "text/plain")},
    )
    assert upload_response.status_code == 201
    file_id = upload_response.json()["file_id"]
    old_size = upload_response.json()["size_bytes"]

    save_response = client.put(
        f"/api/files/{file_id}/document",
        headers=auth_headers,
        json={"document_format": "plain_text", "content": updated},
    )

    assert save_response.status_code == 200
    body = save_response.json()
    assert body["content"] == updated
    assert body["size_bytes"] == len(updated.encode("utf-8"))
    assert body["size_bytes"] != old_size

    text_response = client.get(f"/api/files/{file_id}/text", headers=auth_headers)
    assert text_response.status_code == 200
    assert text_response.json()["content"] == updated


def test_hidden_file_cannot_bypass_visibility_through_document_endpoint(
    client: TestClient, auth_headers: dict[str, str]
) -> None:
    """隐藏文件不能通过统一文档接口绕过会话态显示隐藏开关。"""

    upload_response = client.post(
        "/api/files/upload",
        headers=auth_headers,
        data={"path_id": "root", "is_hidden": "true"},
        files={"file": ("hidden.md", b"# hidden", "text/markdown")},
    )
    assert upload_response.status_code == 201
    file_id = upload_response.json()["file_id"]

    assert client.get(f"/api/files/{file_id}/document", headers=auth_headers).status_code == 404


def test_document_convert_creates_new_file_and_keeps_source(
    client: TestClient, auth_headers: dict[str, str]
) -> None:
    """文档转换默认生成新文件，不覆盖源文件。"""

    content = "# Title\nBody"
    upload_response = client.post(
        "/api/files/upload",
        headers=auth_headers,
        data={"path_id": "root", "encryption_enabled": "true"},
        files={"file": ("source.md", content.encode("utf-8"), "text/markdown")},
    )
    assert upload_response.status_code == 201
    source_file_id = upload_response.json()["file_id"]

    convert_response = client.post(
        f"/api/files/{source_file_id}/convert",
        headers=auth_headers,
        json={"target_format": "html", "target_name": "source-copy.html"},
    )

    assert convert_response.status_code == 201
    converted = convert_response.json()
    assert converted["file_id"] != source_file_id
    assert converted["original_name"] == "source-copy.html"
    assert converted["file_ext"] == ".html"
    assert converted["mime_type"] == "text/html"

    source_document = client.get(f"/api/files/{source_file_id}/document", headers=auth_headers)
    converted_document = client.get(f"/api/files/{converted['file_id']}/document", headers=auth_headers)

    assert source_document.status_code == 200
    assert source_document.json()["content"] == content
    assert converted_document.status_code == 200
    assert converted_document.json()["document_format"] == "html"
    assert "<h1>Title</h1>" in converted_document.json()["content"]


def test_document_merge_creates_new_markdown_by_requested_order(
    client: TestClient, auth_headers: dict[str, str]
) -> None:
    """批量合并按请求中的文件 ID 顺序生成新 Markdown 文档，并保留源文件。"""

    first = client.post(
        "/api/files/upload",
        headers=auth_headers,
        data={"path_id": "root", "encryption_enabled": "true"},
        files={"file": ("a.md", b"# A\none", "text/markdown")},
    )
    second = client.post(
        "/api/files/upload",
        headers=auth_headers,
        data={"path_id": "root", "encryption_enabled": "true"},
        files={"file": ("b.txt", "two".encode("utf-8"), "text/plain")},
    )
    assert first.status_code == 201
    assert second.status_code == 201

    merge_response = client.post(
        "/api/files/merge",
        headers=auth_headers,
        json={
            "file_ids": [second.json()["file_id"], first.json()["file_id"]],
            "target_format": "markdown",
            "target_name": "merged.md",
        },
    )

    assert merge_response.status_code == 201
    merged = merge_response.json()
    assert merged["original_name"] == "merged.md"
    assert merged["file_ext"] == ".md"
    assert merged["mime_type"] == "text/markdown"

    merged_document = client.get(f"/api/files/{merged['file_id']}/document", headers=auth_headers)
    assert merged_document.status_code == 200
    content = merged_document.json()["content"]
    assert content.index("# b.txt") < content.index("# a.md")
    assert "two" in content
    assert "# A" in content

    assert client.get(f"/api/files/{first.json()['file_id']}/document", headers=auth_headers).json()["content"] == "# A\none"


def test_document_merge_can_delete_source_files(
    client: TestClient, auth_headers: dict[str, str]
) -> None:
    """用户明确选择后，合并成功会删除源文件。"""

    first = client.post(
        "/api/files/upload",
        headers=auth_headers,
        data={"path_id": "root"},
        files={"file": ("a.txt", b"one", "text/plain")},
    )
    second = client.post(
        "/api/files/upload",
        headers=auth_headers,
        data={"path_id": "root"},
        files={"file": ("b.txt", b"two", "text/plain")},
    )
    assert first.status_code == 201
    assert second.status_code == 201

    merge_response = client.post(
        "/api/files/merge",
        headers=auth_headers,
        json={
            "file_ids": [first.json()["file_id"], second.json()["file_id"]],
            "delete_source_files": True,
        },
    )

    assert merge_response.status_code == 201
    assert client.get(f"/api/files/{first.json()['file_id']}/document", headers=auth_headers).status_code == 404
    assert client.get(f"/api/files/{second.json()['file_id']}/document", headers=auth_headers).status_code == 404


@pytest.mark.parametrize(
    "first_name,target_format,delete_sources,target_name,occupied_name,expected_name",
    [
        ("first.md", "markdown", False, None, None, "first(1).md"),
        ("first.md", "markdown", True, None, None, "first.md"),
        ("first(1).md", "markdown", True, None, None, "first(1).md"),
        ("first.txt", "markdown", True, None, None, "first.md"),
        ("first.md", "plain_text", True, None, None, "first.txt"),
        ("first.md", "html", True, None, None, "first.html"),
        ("first.md", "markdown", True, "custom.md", None, "custom.md"),
        ("first.txt", "markdown", True, None, "first.md", "first(1).md"),
        ("first.md", "markdown", True, None, "first(1).md", "first.md"),
    ],
)
def test_document_merge_resolves_final_name(
    client: TestClient, auth_headers: dict[str, str], first_name: str,
    target_format: str, delete_sources: bool, target_name: str | None,
    occupied_name: str | None, expected_name: str,
) -> None:
    def upload(name: str) -> str:
        response = client.post(
            "/api/files/upload", headers=auth_headers, data={"path_id": "root"},
            files={"file": (name, b"content", "text/plain")},
        )
        assert response.status_code == 201
        return response.json()["file_id"]

    # 请求首项刻意与上传顺序不同，名称以合并列表顺序为准。
    second_id = upload("second.txt")
    first_id = upload(first_name)
    occupied_id = upload(occupied_name) if occupied_name else None
    response = client.post(
        "/api/files/merge", headers=auth_headers,
        json={"file_ids": [first_id, second_id], "target_format": target_format,
              "delete_source_files": delete_sources, "target_name": target_name},
    )
    assert response.status_code == 201
    assert response.json()["original_name"] == expected_name
    document = client.get(f"/api/files/{response.json()['file_id']}/document", headers=auth_headers)
    assert document.status_code == 200
    assert "content" in document.json()["content"]
    for file_id in [first_id, second_id]:
        assert client.get(f"/api/files/{file_id}/document", headers=auth_headers).status_code == (
            404 if delete_sources else 200
        )
    if occupied_id:
        assert client.get(f"/api/files/{occupied_id}/document", headers=auth_headers).status_code == 200


def test_document_merge_name_failure_rolls_back_sources(
    client: TestClient, auth_headers: dict[str, str], monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.services.file_service import FileService

    file_ids = []
    for name in ["first.md", "second.md"]:
        response = client.post(
            "/api/files/upload", headers=auth_headers, data={"path_id": "root"},
            files={"file": (name, b"original", "text/markdown")},
        )
        assert response.status_code == 201
        file_ids.append(response.json()["file_id"])
    storage_root = Path(get_settings().storage_root)
    original_objects = {path for path in storage_root.rglob("*") if path.is_file()}
    available_name = FileService._available_file_name

    def fail_final_name(self, path_id, original_name, *, exclude_file_id=None):
        if exclude_file_id is not None:
            raise RuntimeError("final name failure")
        return available_name(self, path_id, original_name)

    monkeypatch.setattr(FileService, "_available_file_name", fail_final_name)
    with pytest.raises(RuntimeError, match="final name failure"):
        client.post("/api/files/merge", headers=auth_headers,
                    json={"file_ids": file_ids, "delete_source_files": True})
    for file_id in file_ids:
        response = client.get(f"/api/files/{file_id}/document", headers=auth_headers)
        assert response.status_code == 200
        assert response.json()["content"] == "original"
    assert {path for path in storage_root.rglob("*") if path.is_file()} == original_objects
    with Session(get_engine()) as db:
        active_files = db.scalars(select(FileInfo).where(FileInfo.status == "active")).all()
        assert {file.file_id for file in active_files} == set(file_ids)


def test_document_merge_rejects_non_document_file(
    client: TestClient, auth_headers: dict[str, str]
) -> None:
    """非文档文件不能被批量合并。"""

    text_upload = client.post(
        "/api/files/upload",
        headers=auth_headers,
        data={"path_id": "root"},
        files={"file": ("a.txt", b"one", "text/plain")},
    )
    image_upload = client.post(
        "/api/files/upload",
        headers=auth_headers,
        data={"path_id": "root"},
        files={"file": ("image.png", b"not-a-real-png", "image/png")},
    )
    assert text_upload.status_code == 201
    assert image_upload.status_code == 201

    merge_response = client.post(
        "/api/files/merge",
        headers=auth_headers,
        json={"file_ids": [text_upload.json()["file_id"], image_upload.json()["file_id"]]},
    )

    assert merge_response.status_code == 415


def test_document_merge_respects_hidden_visibility(
    client: TestClient, auth_headers: dict[str, str]
) -> None:
    """隐藏文档不能通过合并接口绕过会话态显示隐藏开关。"""

    visible = client.post(
        "/api/files/upload",
        headers=auth_headers,
        data={"path_id": "root"},
        files={"file": ("visible.txt", b"visible", "text/plain")},
    )
    hidden = client.post(
        "/api/files/upload",
        headers=auth_headers,
        data={"path_id": "root", "is_hidden": "true"},
        files={"file": ("hidden.txt", b"hidden", "text/plain")},
    )
    assert visible.status_code == 201
    assert hidden.status_code == 201

    merge_response = client.post(
        "/api/files/merge",
        headers=auth_headers,
        json={"file_ids": [visible.json()["file_id"], hidden.json()["file_id"]]},
    )

    assert merge_response.status_code == 404


def test_non_text_file_rejects_text_read(
    client: TestClient, auth_headers: dict[str, str]
) -> None:
    """图片等非文本类型不能通过文本读取接口误读。"""

    upload_response = client.post(
        "/api/files/upload",
        headers=auth_headers,
        data={"path_id": "root"},
        files={"file": ("image.png", b"not-a-real-png", "image/png")},
    )
    assert upload_response.status_code == 201
    file_id = upload_response.json()["file_id"]

    read_response = client.get(f"/api/files/{file_id}/text", headers=auth_headers)

    assert read_response.status_code == 415


def test_embed_token_streams_image_inline_and_file_attachment(
    client: TestClient, auth_headers: dict[str, str]
) -> None:
    """嵌入访问令牌可流式返回任意文件：图片 inline，其他类型 attachment。"""

    image_payload = b"fake-png-bytes"
    image_upload = client.post(
        "/api/files/upload",
        headers=auth_headers,
        data={"path_id": "root", "encryption_enabled": "true"},
        files={"file": ("pic.png", image_payload, "image/png")},
    )
    assert image_upload.status_code == 201
    image_id = image_upload.json()["file_id"]

    token_response = client.post(f"/api/files/{image_id}/embed-token", headers=auth_headers)
    assert token_response.status_code == 200
    body = token_response.json()
    assert body["file_id"] == image_id
    assert body["url"].startswith(f"/api/files/{image_id}/stream?token=")

    stream_response = client.get(body["url"])
    assert stream_response.status_code == 200
    assert stream_response.content == image_payload
    assert stream_response.headers["content-type"].startswith("image/png")
    assert stream_response.headers["content-disposition"].startswith("inline")

    zip_payload = b"PK\x05\x06fake"
    zip_upload = client.post(
        "/api/files/upload",
        headers=auth_headers,
        data={"path_id": "root", "encryption_enabled": "true"},
        files={"file": ("bundle.zip", zip_payload, "application/zip")},
    )
    assert zip_upload.status_code == 201
    zip_id = zip_upload.json()["file_id"]

    zip_token = client.post(f"/api/files/{zip_id}/embed-token", headers=auth_headers)
    assert zip_token.status_code == 200
    zip_stream = client.get(zip_token.json()["url"])
    assert zip_stream.status_code == 200
    assert zip_stream.content == zip_payload
    assert zip_stream.headers["content-disposition"].startswith("attachment")


def test_embed_stream_rejects_wrong_or_expired_token(
    client: TestClient, auth_headers: dict[str, str]
) -> None:
    """嵌入流只接受 purpose=embed 的短时效令牌。"""

    upload_response = client.post(
        "/api/files/upload",
        headers=auth_headers,
        data={"path_id": "root"},
        files={"file": ("note.txt", b"plain", "text/plain")},
    )
    assert upload_response.status_code == 201
    file_id = upload_response.json()["file_id"]

    assert client.get(f"/api/files/{file_id}/stream").status_code == 401

    expired = jwt.encode(
        {
            "sub": "user_admin",
            "fid": file_id,
            "purpose": "embed",
            "exp": (now_utc() - timedelta(minutes=1)).replace(tzinfo=timezone.utc),
        },
        get_settings().effective_jwt_secret,
        algorithm=get_settings().jwt_algorithm,
    )
    assert client.get(f"/api/files/{file_id}/stream", params={"token": expired}).status_code == 401

    wrong_purpose = jwt.encode(
        {
            "sub": "user_admin",
            "fid": file_id,
            "purpose": "video_preview",
            "exp": (now_utc() + timedelta(minutes=5)).replace(tzinfo=timezone.utc),
        },
        get_settings().effective_jwt_secret,
        algorithm=get_settings().jwt_algorithm,
    )
    assert client.get(f"/api/files/{file_id}/stream", params={"token": wrong_purpose}).status_code == 401


def test_hidden_file_embed_token_respects_visibility_flag(
    client: TestClient, auth_headers: dict[str, str]
) -> None:
    """隐藏文件默认不能签发嵌入令牌，开启会话隐藏展示后才可访问。"""

    upload_response = client.post(
        "/api/files/upload",
        headers=auth_headers,
        data={"path_id": "root", "is_hidden": "true"},
        files={"file": ("hidden.png", b"hidden-png", "image/png")},
    )
    assert upload_response.status_code == 201
    file_id = upload_response.json()["file_id"]

    assert client.post(f"/api/files/{file_id}/embed-token", headers=auth_headers).status_code == 404
    assert (
        client.post(
            f"/api/files/{file_id}/embed-token",
            headers=auth_headers,
            params={"show_hidden": "true"},
        ).status_code
        == 404
    )

    session_response = client.put(
        "/api/auth/hidden-content",
        headers=auth_headers,
        json={"enabled": True},
    )
    assert session_response.status_code == 200

    token_response = client.post(f"/api/files/{file_id}/embed-token", headers=auth_headers)
    assert token_response.status_code == 200
    stream_response = client.get(token_response.json()["url"])
    assert stream_response.status_code == 200
    assert stream_response.content == b"hidden-png"


def test_markdown_document_render_keeps_image_and_blocks_dangerous_src(
    client: TestClient, auth_headers: dict[str, str]
) -> None:
    """Markdown 渲染保留系统内图片引用，拒绝 javascript/data 等危险 src。"""

    safe_id = "file_abc123"
    content = (
        f"# 标题\n\n![示意图](/api/files/{safe_id}/stream)\n\n"
        "![bad](javascript:alert(1))\n\n"
        "![bad2](data:text/html;base64,PHNjcmlwdD4=)"
    )
    upload_response = client.post(
        "/api/files/upload",
        headers=auth_headers,
        data={"path_id": "root", "encryption_enabled": "true"},
        files={"file": ("note.md", content.encode("utf-8"), "text/markdown")},
    )
    assert upload_response.status_code == 201
    file_id = upload_response.json()["file_id"]

    document_response = client.get(f"/api/files/{file_id}/document", headers=auth_headers)
    assert document_response.status_code == 200
    rendered_html = document_response.json()["rendered_html"]

    assert f'<img src="/api/files/{safe_id}/stream" alt="示意图">' in rendered_html
    assert rendered_html.count("<img") == 1


def test_document_save_allows_content_larger_than_5mb(
    client: TestClient, auth_headers: dict[str, str]
) -> None:
    """文档读取/保存不再受 5MB 上限约束。"""

    upload_response = client.post(
        "/api/files/upload",
        headers=auth_headers,
        data={"path_id": "root", "encryption_enabled": "true"},
        files={"file": ("big.md", b"start", "text/markdown")},
    )
    assert upload_response.status_code == 201
    file_id = upload_response.json()["file_id"]

    large_content = "# 大文档\n\n" + ("x" * (6 * 1024 * 1024))
    save_response = client.put(
        f"/api/files/{file_id}/document",
        headers=auth_headers,
        json={"document_format": "markdown", "content": large_content},
    )
    assert save_response.status_code == 200
    assert save_response.json()["content"] == large_content

    read_response = client.get(f"/api/files/{file_id}/document", headers=auth_headers)
    assert read_response.status_code == 200
    assert read_response.json()["content"] == large_content
