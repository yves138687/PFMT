from collections.abc import Iterator
from datetime import timedelta, timezone
from typing import Any
from uuid import uuid4

import jwt

from app.core.exceptions import (
    AuthenticationError,
    NotFoundError,
    UnsupportedFileTypeError,
)
from app.core.security import now_utc
from app.models.file import FileInfo, FilePath
from app.models.user import UserAccount
from app.schemas.file import (
    FileEmbedTokenResponse,
    FilePreviewTokenResponse,
)
from app.services.file_operations import FileOperations
from app.services.storage_service import ContentRange


class FilePreview(FileOperations):
    def issue_preview_token(
        self,
        *,
        file_id: str,
        current_user: UserAccount,
        client_ip: str | None,
    ) -> FilePreviewTokenResponse:
        """签发短时效视频预览 Token，供原生 video 标签使用。"""

        file_info, _parent_path = self._get_visible_file_and_path(
            file_id=file_id,
            action_type="issue_preview_token",
            current_user=current_user,
            client_ip=client_ip,
        )
        if file_info.file_type != "video":
            self.audit_service.record(
                user_id=current_user.user_id,
                action_type="issue_preview_token",
                target_type="file",
                target_id=file_id,
                result="failed",
                detail={"reason": "unsupported_file_type"},
                client_ip=client_ip,
            )
            self.db.commit()
            raise UnsupportedFileTypeError("当前文件类型暂不支持视频播放")

        expires_at = now_utc() + timedelta(minutes=5)
        payload: dict[str, Any] = {
            "sub": current_user.user_id,
            "sid": getattr(current_user, "_pfmt_session_id", None),
            "fid": file_id,
            "purpose": "video_preview",
            "show_hidden": self._include_hidden_files(current_user=current_user),
            "jti": uuid4().hex,
            "exp": expires_at.replace(tzinfo=timezone.utc),
            "iat": now_utc().replace(tzinfo=timezone.utc),
        }
        token = jwt.encode(payload, self.settings.effective_jwt_secret, algorithm=self.settings.jwt_algorithm)
        self.audit_service.record(
            user_id=current_user.user_id,
            action_type="issue_preview_token",
            target_type="file",
            target_id=file_id,
            result="success",
            detail={"purpose": "video_preview", "show_hidden": payload["show_hidden"]},
            client_ip=client_ip,
        )
        self.db.commit()
        return FilePreviewTokenResponse(
            file_id=file_id,
            preview_url=f"/api/files/{file_id}/video-stream?token={token}",
            expires_at=expires_at,
        )

    def issue_embed_token(
        self,
        *,
        file_id: str,
        current_user: UserAccount,
        client_ip: str | None,
    ) -> FileEmbedTokenResponse:
        """签发短时效嵌入访问令牌，供文档内 <img>/<a> 无需登录头读取文件。"""

        file_info, _parent_path = self._get_visible_file_and_path(
            file_id=file_id,
            action_type="issue_embed_token",
            current_user=current_user,
            client_ip=client_ip,
        )
        expires_at = now_utc() + timedelta(minutes=self.settings.embed_token_minutes)
        payload: dict[str, Any] = {
            "sub": current_user.user_id,
            "sid": getattr(current_user, "_pfmt_session_id", None),
            "fid": file_id,
            "purpose": "embed",
            "show_hidden": self._include_hidden_files(current_user=current_user),
            "jti": uuid4().hex,
            "exp": expires_at.replace(tzinfo=timezone.utc),
            "iat": now_utc().replace(tzinfo=timezone.utc),
        }
        token = jwt.encode(payload, self.settings.effective_jwt_secret, algorithm=self.settings.jwt_algorithm)
        self.audit_service.record(
            user_id=current_user.user_id,
            action_type="issue_embed_token",
            target_type="file",
            target_id=file_id,
            result="success",
            detail={"file_type": file_info.file_type, "show_hidden": payload["show_hidden"]},
            client_ip=client_ip,
        )
        self.db.commit()
        return FileEmbedTokenResponse(
            file_id=file_id,
            url=f"/api/files/{file_id}/stream?token={token}",
            expires_at=expires_at,
        )

    def stream_video_content(
        self,
        *,
        file_id: str,
        token: str,
        content_range: ContentRange | None,
        client_ip: str | None,
    ) -> tuple[FileInfo, Iterator[bytes], ContentRange | None]:
        """校验短期 Token 后返回视频明文流。"""

        payload = self._decode_preview_token(token=token, file_id=file_id)
        user_id = str(payload["sub"])
        session_id = str(payload["sid"])
        session = self.session_repository.get_active(session_id)
        if session is None or session.user_id != user_id:
            raise AuthenticationError("视频预览链接无效或已过期")
        include_hidden = self.setting_service.get_bool("hidden.feature_enabled", True) and bool(
            session.show_hidden_enabled
        )
        file_info, _parent_path = self._get_visible_file_for_token(
            file_id=file_id,
            include_hidden=include_hidden,
            user_id=user_id,
            client_ip=client_ip,
            action_type="stream_video",
        )
        if file_info.file_type != "video":
            self.audit_service.record(
                user_id=user_id,
                action_type="stream_video",
                target_type="file",
                target_id=file_id,
                result="failed",
                detail={"reason": "unsupported_file_type"},
                client_ip=client_ip,
            )
            self.db.commit()
            raise UnsupportedFileTypeError("当前文件类型暂不支持视频播放")

        selected_range = content_range
        if selected_range is not None and selected_range.total != file_info.size_bytes:
            selected_range = ContentRange(
                start=selected_range.start, end=selected_range.end, total=file_info.size_bytes
            )

        chunks = (
            self.storage_service.iter_plain_range(file_info, selected_range)
            if selected_range is not None
            else self.storage_service.iter_content_chunks(file_info)
        )
        self.repository.mark_accessed(file_info)
        self.audit_service.record(
            user_id=user_id,
            action_type="stream_video",
            target_type="file",
            target_id=file_id,
            result="success",
            detail={
                "range_start": selected_range.start if selected_range else None,
                "range_end": selected_range.end if selected_range else None,
                "size_bytes": file_info.size_bytes,
            },
            client_ip=client_ip,
        )
        self.db.commit()
        return file_info, chunks, selected_range

    def stream_embed_content(
        self,
        *,
        file_id: str,
        token: str,
        client_ip: str | None,
    ) -> tuple[FileInfo, Iterator[bytes]]:
        """校验嵌入令牌后返回任意文件明文流，供文档内图片/附件引用。"""

        payload = self._decode_preview_token(token=token, file_id=file_id, purpose="embed")
        user_id = str(payload["sub"])
        session_id = str(payload["sid"])
        session = self.session_repository.get_active(session_id)
        if session is None or session.user_id != user_id:
            raise AuthenticationError("嵌入访问链接无效或已过期")
        include_hidden = self.setting_service.get_bool("hidden.feature_enabled", True) and bool(
            session.show_hidden_enabled
        )
        file_info, _parent_path = self._get_visible_file_for_token(
            file_id=file_id,
            include_hidden=include_hidden,
            user_id=user_id,
            client_ip=client_ip,
            action_type="stream_embed",
        )
        self.repository.mark_accessed(file_info)
        self.audit_service.record(
            user_id=user_id,
            action_type="stream_embed",
            target_type="file",
            target_id=file_id,
            result="success",
            detail={"file_type": file_info.file_type, "size_bytes": file_info.size_bytes},
            client_ip=client_ip,
        )
        self.db.commit()
        return file_info, self.storage_service.iter_content_chunks(file_info)

    def preview_content(
        self,
        *,
        file_id: str,
        current_user: UserAccount,
        client_ip: str | None,
    ) -> tuple[FileInfo, Iterator[bytes]]:
        """返回图片/PDF预览流；不支持的类型由业务错误处理。"""

        file_info, _parent_path = self._get_visible_file_and_path(
            file_id=file_id,
            action_type="preview_file",
            current_user=current_user,
            client_ip=client_ip,
        )
        if file_info.file_type not in {"image", "pdf"}:
            self.audit_service.record(
                user_id=current_user.user_id,
                action_type="preview_file",
                target_type="file",
                target_id=file_id,
                result="failed",
                detail={"reason": "unsupported_file_type"},
                client_ip=client_ip,
            )
            self.db.commit()
            raise UnsupportedFileTypeError("当前文件类型暂不支持预览")
        self.repository.mark_accessed(file_info)
        self.audit_service.record(
            user_id=current_user.user_id,
            action_type="preview_file",
            target_type="file",
            target_id=file_id,
            result="success",
            detail={"file_type": file_info.file_type},
            client_ip=client_ip,
        )
        self.db.commit()
        return file_info, self.storage_service.iter_content_chunks(file_info)

    def _decode_preview_token(
        self, *, token: str, file_id: str, purpose: str = "video_preview"
    ) -> dict[str, Any]:
        try:
            payload = jwt.decode(
                token, self.settings.effective_jwt_secret, algorithms=[self.settings.jwt_algorithm]
            )
        except jwt.PyJWTError as exc:
            raise AuthenticationError("预览链接无效或已过期") from exc

        if (
            payload.get("purpose") != purpose
            or payload.get("fid") != file_id
            or not payload.get("sub")
            or not payload.get("sid")
        ):
            raise AuthenticationError("预览链接无效或已过期")
        return payload

    def _get_visible_file_for_token(
        self,
        *,
        file_id: str,
        include_hidden: bool,
        user_id: str,
        client_ip: str | None,
        action_type: str,
    ) -> tuple[FileInfo, FilePath]:
        file_info = self.repository.get_active_by_file_id(file_id)
        if file_info is None:
            self._record_file_action_failure(
                user_id=user_id,
                client_ip=client_ip,
                file_id=file_id,
                action_type=action_type,
                reason="file_not_found",
            )
            raise NotFoundError("文件不存在")

        parent_path = self.path_repository.get_active_by_path_id(file_info.path_id)
        if parent_path is None:
            self._record_file_action_failure(
                user_id=user_id,
                client_ip=client_ip,
                file_id=file_id,
                action_type=action_type,
                reason="path_not_found",
            )
            raise NotFoundError("文件不存在")

        if file_info.is_hidden and not include_hidden:
            self._record_file_action_failure(
                user_id=user_id,
                client_ip=client_ip,
                file_id=file_id,
                action_type=action_type,
                reason="hidden_file_not_allowed",
            )
            raise NotFoundError("文件不存在")

        if not self._path_visible(parent_path, include_hidden=include_hidden):
            self._record_file_action_failure(
                user_id=user_id,
                client_ip=client_ip,
                file_id=file_id,
                action_type=action_type,
                reason="hidden_file_not_allowed",
            )
            raise NotFoundError("文件不存在")

        return file_info, parent_path
