import logging
from collections.abc import Iterator
from pathlib import Path

from sqlalchemy.orm import Session

from app.core.config import Settings
from app.core.exceptions import NotFoundError
from app.core.security import now_utc
from app.models.file import FileInfo, FilePath, FileTag
from app.models.user import UserAccount
from app.repositories.file_repository import FileRepository, FileTagRepository
from app.repositories.path_repository import PathRepository
from app.repositories.session_repository import SessionRepository
from app.schemas.file import (
    FileDetailResponse,
    FileListItem,
    FileTagItem,
)
from app.services.audit_service import AuditService
from app.services.path_visibility import collect_visible_path_ids
from app.services.setting_service import SettingService
from app.services.storage_service import StorageService


class FileOperations:
    def __init__(self, db: Session, settings: Settings):
        self.db = db
        self.settings = settings
        self.repository = FileRepository(db)
        self.tag_repository = FileTagRepository(db)
        self.path_repository = PathRepository(db)
        self.session_repository = SessionRepository(db)
        self.setting_service = SettingService(db)
        self.audit_service = AuditService(db)
        self.storage_service = StorageService(settings)
        self.logger = logging.getLogger("pfmt.business")

    def _record_failed_upload(self, user_id: str, client_ip: str | None, reason: str) -> None:
        """上传失败时单独写入失败审计，避免吞掉关键安全事件。"""

        self.audit_service.record(
            user_id=user_id,
            action_type="upload_file",
            target_type="file",
            result="failed",
            detail={"reason": reason},
            client_ip=client_ip,
        )
        self.db.commit()

    def _record_failed_list(
        self,
        user_id: str,
        client_ip: str | None,
        path_id: str,
        reason: str,
    ) -> None:
        """文件列表读取失败时记录目录与失败原因，便于排查权限或路径问题。"""

        self.audit_service.record(
            user_id=user_id,
            action_type="list_files",
            target_type="file_path",
            target_id=path_id,
            result="failed",
            detail={"reason": reason},
            client_ip=client_ip,
        )
        self.db.commit()
        self.logger.warning(
            "文件列表读取失败",
            extra={
                "action": "list_files",
                "target_type": "file_path",
                "target_id": path_id,
                "result": "failed",
                "reason": reason,
            },
        )

    def _record_file_action_failure(
        self,
        *,
        user_id: str,
        client_ip: str | None,
        file_id: str,
        action_type: str,
        reason: str,
    ) -> None:
        """文件详情类操作失败时记录统一审计和业务日志。"""

        self.audit_service.record(
            user_id=user_id,
            action_type=action_type,
            target_type="file",
            target_id=file_id,
            result="failed",
            detail={"reason": reason},
            client_ip=client_ip,
        )
        self.db.commit()
        self.logger.warning(
            "文件操作失败",
            extra={
                "action": action_type,
                "target_type": "file",
                "target_id": file_id,
                "result": "failed",
                "reason": reason,
            },
        )

    def _include_hidden_files(self, *, current_user: UserAccount) -> bool:
        """依据隐藏功能开关和当前会话状态决定是否返回隐藏文件。"""

        hidden_feature_enabled = self.setting_service.get_bool("hidden.feature_enabled", True)
        session_enabled = bool(getattr(current_user, "_pfmt_show_hidden_enabled", False))
        return hidden_feature_enabled and session_enabled

    def _visible_path_ids(self, *, paths: list[FilePath], include_hidden: bool) -> list[str]:
        """返回当前会话可见的目录 ID；隐藏祖先目录下的内容也不暴露。"""

        visible = collect_visible_path_ids(paths, include_hidden=include_hidden)
        return [path.path_id for path in paths if path.path_id in visible]

    def _get_visible_file_and_path(
        self,
        *,
        file_id: str,
        action_type: str,
        current_user: UserAccount,
        client_ip: str | None,
    ) -> tuple[FileInfo, FilePath]:
        """查询文件并按隐藏规则校验可见性，避免详情或读取接口绕过列表过滤。"""

        file_info = self.repository.get_active_by_file_id(file_id)
        if file_info is None:
            self._record_file_action_failure(
                user_id=current_user.user_id,
                client_ip=client_ip,
                file_id=file_id,
                action_type=action_type,
                reason="file_not_found",
            )
            raise NotFoundError("文件不存在")

        parent_path = self.path_repository.get_active_by_path_id(file_info.path_id)
        if parent_path is None:
            self._record_file_action_failure(
                user_id=current_user.user_id,
                client_ip=client_ip,
                file_id=file_id,
                action_type=action_type,
                reason="path_not_found",
            )
            raise NotFoundError("文件不存在")

        include_hidden = self._include_hidden_files(current_user=current_user)
        if file_info.is_hidden and not include_hidden:
            self._record_file_action_failure(
                user_id=current_user.user_id,
                client_ip=client_ip,
                file_id=file_id,
                action_type=action_type,
                reason="hidden_file_not_allowed",
            )
            raise NotFoundError("文件不存在")

        if not self._path_visible(parent_path, include_hidden=include_hidden):
            self._record_file_action_failure(
                user_id=current_user.user_id,
                client_ip=client_ip,
                file_id=file_id,
                action_type=action_type,
                reason="hidden_file_not_allowed",
            )
            raise NotFoundError("文件不存在")

        return file_info, parent_path

    @staticmethod
    def _normalize_optional_text(value: str | None) -> str | None:
        """空白字符串按未填写处理，非空内容保留换行。"""

        if value is None:
            return None
        return value if value.strip() else None

    def _read_text_content(self, file_info: FileInfo) -> str:
        content_bytes = bytearray()
        for chunk in self.storage_service.iter_content_chunks(file_info):
            content_bytes.extend(chunk)

        try:
            return bytes(content_bytes).decode("utf-8-sig")
        except UnicodeDecodeError:
            return bytes(content_bytes).decode("utf-8", errors="replace")

    def _available_file_name(
        self, path_id: str, original_name: str, *, exclude_file_id: str | None = None
    ) -> str:
        """生成同目录内可用展示文件名，避免向用户返回重名冲突。"""

        safe_name = Path(original_name).name.strip() or "unnamed"
        candidate = safe_name
        index = 1
        path = Path(safe_name)
        while (
            self.repository.get_active_by_name(
                path_id=path_id,
                original_name=candidate,
                exclude_file_id=exclude_file_id,
            )
            is not None
        ):
            candidate = self._numbered_file_name(path, index)
            index += 1
        return candidate

    @staticmethod
    def _numbered_file_name(path: Path, index: int) -> str:
        return f"{path.stem}({index}){path.suffix}"

    @staticmethod
    def _iter_bytes(content: bytes) -> Iterator[bytes]:
        chunk_size = 64 * 1024
        for start in range(0, len(content), chunk_size):
            yield content[start : start + chunk_size]

    def _path_visible_for_file(self, file_info: FileInfo, *, include_hidden: bool) -> bool:
        parent_path = self.path_repository.get_active_by_path_id(file_info.path_id)
        if parent_path is None:
            return False
        return self._path_visible(parent_path, include_hidden=include_hidden)

    def _path_visible(self, path: FilePath, *, include_hidden: bool) -> bool:
        paths = self.path_repository.list_active(include_hidden=include_hidden)
        return path.path_id in collect_visible_path_ids(paths, include_hidden=include_hidden)

    @staticmethod
    def _logical_path(parent_path: FilePath, file_info: FileInfo) -> str:
        """拼接用户可理解的业务逻辑路径。"""

        if parent_path.full_path == "/":
            return f"/{file_info.original_name}"
        return f"{parent_path.full_path.rstrip('/')}/{file_info.original_name}"

    def _to_list_items(self, files: list[FileInfo]) -> list[FileListItem]:
        tags_by_file_id = self.tag_repository.get_active_by_file_ids(
            [file_info.file_id for file_info in files]
        )
        return [
            self._to_list_item(file_info, tags_by_file_id.get(file_info.file_id, [])) for file_info in files
        ]

    def _to_list_item(self, file_info: FileInfo, tags: list[FileTag] | None = None) -> FileListItem:
        """将文件模型转换为列表响应，刻意不返回底层存储对象名。"""

        return FileListItem(
            file_id=file_info.file_id,
            path_id=file_info.path_id,
            original_name=file_info.original_name,
            mime_type=file_info.mime_type,
            file_ext=file_info.file_ext,
            file_type=file_info.file_type,
            size_bytes=file_info.size_bytes,
            encryption_enabled=file_info.encryption_enabled,
            is_hidden=file_info.is_hidden,
            status=file_info.status,
            remark=file_info.remark,
            summary_content=file_info.summary_content,
            tags=[
                self._to_tag_item(tag)
                for tag in (tags or self.tag_repository.get_active_by_file_id(file_info.file_id))
            ],
            created_at=file_info.created_at or now_utc(),
            updated_at=file_info.updated_at or now_utc(),
            last_accessed_at=file_info.last_accessed_at,
        )

    def _to_detail_response(self, file_info: FileInfo, parent_path: FilePath) -> FileDetailResponse:
        """将文件模型转换为详情响应，补充业务逻辑路径。"""

        return FileDetailResponse(
            **self._to_list_item(file_info).model_dump(),
            logical_path=self._logical_path(parent_path, file_info),
            checksum_sha256=file_info.checksum_sha256,
        )

    @staticmethod
    def _to_tag_item(tag: FileTag, *, file_count: int | None = None) -> FileTagItem:
        return FileTagItem(
            tag_id=tag.tag_id, tag_name=tag.tag_name, tag_color=tag.tag_color, file_count=file_count
        )

    def _media_scope(self, current_user):
        hidden = self._include_hidden_files(current_user=current_user)
        paths = self.path_repository.list_active(include_hidden=True)
        return set(self._visible_path_ids(paths=paths, include_hidden=hidden)), hidden
