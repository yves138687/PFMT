import logging
import re
import zipfile
from collections.abc import Iterator
from datetime import timedelta, timezone
from html import escape
from html.parser import HTMLParser
from pathlib import Path
from tempfile import TemporaryFile
from typing import Any
from uuid import uuid4

import jwt
from fastapi import UploadFile
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.config import Settings
from app.core.exceptions import (
    AppError,
    AuthenticationError,
    ConflictError,
    NotFoundError,
    UnsupportedFileTypeError,
)
from app.core.security import now_utc
from app.models.file import FileInfo, FilePath, FileTag, ImageAttachment
from app.models.user import UserAccount
from app.repositories.file_repository import FileRepository, FileTagRepository
from app.repositories.path_repository import PathRepository
from app.repositories.session_repository import SessionRepository
from app.schemas.file import (
    DocumentConvertRequest,
    DocumentCreateRequest,
    DocumentMergeRequest,
    DocumentReadResponse,
    DocumentReadSection,
    DocumentSaveRequest,
    FileBatchDeleteRequest,
    FileConflictStrategy,
    FileDashboardSummaryResponse,
    FileDetailResponse,
    FileEmbedTokenResponse,
    FileExportRequest,
    FileListItem,
    FileMoveRequest,
    FilePreviewTokenResponse,
    FileSearchResponse,
    FileTagCreateRequest,
    FileTagImportRequest,
    FileTagImportResponse,
    FileTagItem,
    FileTagSuggestionItem,
    FileTagSuggestionResponse,
    FileTagsUpdateRequest,
    FileTagUpdateRequest,
    FileUpdateRequest,
    FileUploadResponse,
    MarkdownReadResponse,
    TextReadResponse,
)
from app.services import document_media, media_export, photo_albums
from app.services.audit_service import AuditService
from app.services.path_visibility import collect_visible_path_ids
from app.services.setting_service import SettingService
from app.services.storage_service import ContentRange, StorageService, StoredObject
from app.services.tag_suggestion_service import (
    DEFAULT_SUGGESTION_LIMIT,
    MAX_SUGGESTION_LIMIT,
    TagSuggestionService,
)
from app.utils.document_reading import build_read_sections
from app.utils.file_type import (
    detect_document_format,
    detect_file_type,
    document_format_extension,
    document_format_mime_type,
    is_markdown_file,
    is_text_file,
    normalize_extension,
)
from app.utils.ids import new_business_id
from app.utils.markdown_headings import iter_markdown_headings

# Large documents are rendered one section at a time in the browser. Returning a
# second, fully rendered HTML copy for those files wastes bandwidth and keeps a
# large duplicate string alive in the page.
READ_RENDERED_HTML_MAX_BYTES = 512 * 1024


class _PlainTextExtractor(HTMLParser):
    """从 HTML 中提取用于 plain text / Markdown 转换的可读文本。"""

    def __init__(self) -> None:
        super().__init__()
        self.parts: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in {"p", "div", "br", "li", "h1", "h2", "h3", "h4", "h5", "h6"}:
            self.parts.append("\n")

    def handle_data(self, data: str) -> None:
        self.parts.append(data)

    def text(self) -> str:
        lines = [line.strip() for line in "".join(self.parts).splitlines()]
        return "\n".join(line for line in lines if line)


class FileService:
    """文件服务，编排上传、加密存储、元数据和 Markdown 读取。"""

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
        include_hidden = self.setting_service.get_bool("hidden.feature_enabled", True) and bool(session.show_hidden_enabled)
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
            selected_range = ContentRange(start=selected_range.start, end=selected_range.end, total=file_info.size_bytes)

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
        include_hidden = self.setting_service.get_bool("hidden.feature_enabled", True) and bool(session.show_hidden_enabled)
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

    async def upload_file(
        self,
        *,
        upload_file: UploadFile,
        path_id: str,
        current_user: UserAccount,
        client_ip: str | None,
        encryption_enabled: bool | None,
        is_hidden: bool,
        conflict_strategy: FileConflictStrategy = "rename",
        document_attachment: bool = False,
        attachment_document_id: str | None = None,
    ) -> FileUploadResponse:
        """上传文件：先流式落盘，再在同一事务内写元数据和审计。"""

        parent_path = self.path_repository.get_active_by_path_id(path_id)
        if parent_path is None:
            self._record_failed_upload(current_user.user_id, client_ip, "path_not_found")
            raise NotFoundError("目录不存在")

        inherited_from = []
        if document_attachment and attachment_document_id:
            owner, owner_path = self._get_visible_file_and_path(
                file_id=attachment_document_id, action_type="upload_file",
                current_user=current_user, client_ip=client_ip,
            )
            if not is_hidden and (owner.is_hidden or not self._path_visible(owner_path, include_hidden=False)):
                inherited_from = [owner.file_id]
                is_hidden = True

        file_id = new_business_id("file")
        original_name = Path(upload_file.filename or "unnamed").name or "unnamed"
        file_ext = normalize_extension(original_name)
        mime_type = upload_file.content_type
        auto_converted_txt_to_md = False
        if file_ext == ".txt" and self.setting_service.get_bool("document.auto_convert_txt_to_md", False):
            original_name = f"{Path(original_name).stem}.md"
            file_ext = ".md"
            mime_type = "text/markdown"
            auto_converted_txt_to_md = True
        file_type = detect_file_type(file_ext, mime_type)
        existing_file = self.repository.get_active_by_name(path_id=parent_path.path_id, original_name=original_name)
        should_encrypt = (
            self.setting_service.get_bool("storage.encryption_enabled", True)
            if encryption_enabled is None
            else encryption_enabled
        )

        if existing_file is not None and conflict_strategy == "overwrite":
            old_storage_path = existing_file.storage_path
            try:
                stored_object = await self.storage_service.save_upload_file(
                    upload_file=upload_file,
                    file_id=existing_file.file_id,
                    encryption_enabled=should_encrypt,
                    parent_storage_path=parent_path.storage_path,
                )
                self.repository.update_upload_content_metadata(
                    existing_file,
                    mime_type=mime_type,
                    file_ext=file_ext,
                    file_type=file_type,
                    storage_object_name=stored_object.storage_object_name,
                    storage_path=stored_object.storage_path,
                    size_bytes=stored_object.size_bytes,
                    checksum_sha256=stored_object.checksum_sha256,
                    encryption_enabled=should_encrypt,
                    key_wrap_version=stored_object.key_wrap_version,
                    key_id=stored_object.key_id,
                    is_hidden=is_hidden,
                    user_id=current_user.user_id,
                )
                self.audit_service.record(
                    user_id=current_user.user_id,
                    action_type="upload_file",
                    target_type="file",
                    target_id=existing_file.file_id,
                    result="success",
                    detail={
                        "path_id": parent_path.path_id,
                        "file_type": file_type,
                        "size_bytes": stored_object.size_bytes,
                        "encryption_enabled": should_encrypt,
                        "conflict_strategy": conflict_strategy,
                        "auto_converted_txt_to_md": auto_converted_txt_to_md,
                    },
                    client_ip=client_ip,
                )
                marker = self.db.get(ImageAttachment, existing_file.file_id)
                if marker:
                    self.db.delete(marker)
                self._index_upload(existing_file)
                self.db.commit()
                self.db.refresh(existing_file)
                if old_storage_path != stored_object.storage_path:
                    self.storage_service.delete_object(old_storage_path)
                self.logger.info(
                    "文件覆盖上传完成",
                    extra={
                        "action": "upload_file",
                        "target_type": "file",
                        "target_id": existing_file.file_id,
                        "result": "success",
                    },
                )
                return self._to_upload_response(existing_file)
            except Exception:
                self.db.rollback()
                self._record_failed_upload(current_user.user_id, client_ip, "upload_failed")
                raise

        original_name = self._available_file_name(parent_path.path_id, original_name)
        file_ext = normalize_extension(original_name)
        file_type = detect_file_type(file_ext, mime_type)

        stored_object: StoredObject | None = None
        try:
            stored_object = await self.storage_service.save_upload_file(
                upload_file=upload_file,
                file_id=file_id,
                encryption_enabled=should_encrypt,
                parent_storage_path=parent_path.storage_path,
            )
            file_info = FileInfo(
                file_id=file_id,
                path_id=parent_path.path_id,
                original_name=original_name,
                storage_object_name=stored_object.storage_object_name,
                storage_path=stored_object.storage_path,
                storage_provider="local",
                mime_type=mime_type,
                file_ext=file_ext,
                file_type=file_type,
                size_bytes=stored_object.size_bytes,
                checksum_sha256=stored_object.checksum_sha256,
                encryption_enabled=should_encrypt,
                key_wrap_version=stored_object.key_wrap_version,
                key_id=stored_object.key_id,
                is_hidden=is_hidden,
                visibility_type="normal",
                created_by=current_user.user_id,
                updated_by=current_user.user_id,
            )
            self.repository.create(file_info)
            if document_attachment and file_type == "image" and parent_path.path_name == "附件":
                self.db.flush()
                self.db.add(ImageAttachment(image_id=file_id, managed=True, inherited_from=inherited_from))
            self._index_upload(file_info)
            self.audit_service.record(
                user_id=current_user.user_id,
                action_type="upload_file",
                target_type="file",
                target_id=file_id,
                result="success",
                detail={
                    "path_id": parent_path.path_id,
                    "file_type": file_type,
                    "size_bytes": stored_object.size_bytes,
                    "encryption_enabled": should_encrypt,
                    "auto_converted_txt_to_md": auto_converted_txt_to_md,
                },
                client_ip=client_ip,
            )
            self.db.commit()
            self.db.refresh(file_info)
            self.logger.info(
                "文件上传完成",
                extra={"action": "upload_file", "target_type": "file", "target_id": file_id, "result": "success"},
            )
            return self._to_upload_response(file_info)
        except IntegrityError as exc:
            self.db.rollback()
            if stored_object is not None:
                self.storage_service.delete_object(stored_object.storage_path)
            self._record_failed_upload(current_user.user_id, client_ip, "metadata_conflict")
            raise ConflictError("文件元数据写入冲突") from exc
        except Exception:
            self.db.rollback()
            if stored_object is not None:
                self.storage_service.delete_object(stored_object.storage_path)
            self._record_failed_upload(current_user.user_id, client_ip, "upload_failed")
            raise

    def _index_upload(self, file: FileInfo) -> None:
        if file.file_type == "text":
            self.db.flush()
            document_media.index_document(self.db, file, self._read_text_content(file))
            document_media.sync_visibility(self.db)

    def create_document(
        self,
        *,
        payload: DocumentCreateRequest,
        current_user: UserAccount,
        client_ip: str | None,
    ) -> FileDetailResponse:
        """创建空白文档，复用随机对象名和可选加密写入链路。"""

        parent_path = self.path_repository.get_active_by_path_id(payload.path_id)
        if parent_path is None:
            self._record_file_action_failure(
                user_id=current_user.user_id,
                client_ip=client_ip,
                file_id="",
                action_type="create_document",
                reason="path_not_found",
            )
            raise NotFoundError("目录不存在")

        target_name = payload.original_name
        target_ext = normalize_extension(target_name)
        expected_ext = document_format_extension(payload.document_format)
        if target_ext != expected_ext:
            target_name = f"{Path(target_name).stem}{expected_ext}"

        created_file: FileInfo | None = None
        try:
            created_file = self._create_generated_document_file(
                path_id=parent_path.path_id,
                target_name=target_name,
                target_format=payload.document_format,
                content="",
                current_user=current_user,
                is_hidden=payload.is_hidden,
            )
            self.audit_service.record(
                user_id=current_user.user_id,
                action_type="create_document",
                target_type="file",
                target_id=created_file.file_id,
                result="success",
                detail={
                    "path_id": parent_path.path_id,
                    "document_format": payload.document_format,
                    "is_hidden": payload.is_hidden,
                },
                client_ip=client_ip,
            )
            self.db.commit()
            self.db.refresh(created_file)
            return self._to_detail_response(created_file, parent_path)
        except Exception:
            self.db.rollback()
            if created_file is not None:
                self.storage_service.delete_object(created_file.storage_path)
            self.audit_service.record(
                user_id=current_user.user_id,
                action_type="create_document",
                target_type="file",
                result="failed",
                detail={"reason": "create_failed", "path_id": parent_path.path_id},
                client_ip=client_ip,
            )
            self.db.commit()
            raise

    def read_markdown(
        self,
        *,
        file_id: str,
        current_user: UserAccount,
        client_ip: str | None,
    ) -> MarkdownReadResponse:
        """读取 Markdown 文件，必要时按加密 envelope 分块解密。"""

        file_info, _parent_path = self._get_visible_file_and_path(
            file_id=file_id,
            action_type="read_markdown",
            current_user=current_user,
            client_ip=client_ip,
        )

        if not is_markdown_file(file_info.file_ext, file_info.mime_type):
            self.audit_service.record(
                user_id=current_user.user_id,
                action_type="read_markdown",
                target_type="file",
                target_id=file_id,
                result="failed",
                detail={"reason": "unsupported_file_type"},
                client_ip=client_ip,
            )
            self.db.commit()
            raise UnsupportedFileTypeError("仅支持 Markdown 文件读取")

        try:
            content = self._read_text_content(file_info)
            self.repository.mark_accessed(file_info)
            self.audit_service.record(
                user_id=current_user.user_id,
                action_type="read_markdown",
                target_type="file",
                target_id=file_id,
                result="success",
                detail={"size_bytes": file_info.size_bytes},
                client_ip=client_ip,
            )
            self.db.commit()
            return MarkdownReadResponse(
                file_id=file_info.file_id,
                original_name=file_info.original_name,
                mime_type=file_info.mime_type,
                size_bytes=file_info.size_bytes,
                content=content,
            )
        except Exception:
            self.db.rollback()
            self.audit_service.record(
                user_id=current_user.user_id,
                action_type="read_markdown",
                target_type="file",
                target_id=file_id,
                result="failed",
                detail={"reason": "read_failed"},
                client_ip=client_ip,
            )
            self.db.commit()
            raise

    def read_document(
        self,
        *,
        file_id: str,
        read_section: int | None = None,
        current_user: UserAccount,
        client_ip: str | None,
    ) -> DocumentReadResponse:
        """统一读取可编辑文档，覆盖纯文本、Markdown 和 HTML。"""

        file_info, _parent_path = self._get_visible_file_and_path(
            file_id=file_id,
            action_type="read_document",
            current_user=current_user,
            client_ip=client_ip,
        )
        document_format = detect_document_format(file_info.file_ext, file_info.mime_type)
        if not document_format or not is_text_file(file_info.file_ext, file_info.mime_type, file_info.file_type):
            self.audit_service.record(
                user_id=current_user.user_id,
                action_type="read_document",
                target_type="file",
                target_id=file_id,
                result="failed",
                detail={"reason": "unsupported_file_type"},
                client_ip=client_ip,
            )
            self.db.commit()
            raise UnsupportedFileTypeError("当前文件类型暂不支持文档编辑")

        try:
            content = self._read_text_content(file_info)
            self.repository.mark_accessed(file_info)
            self.audit_service.record(
                user_id=current_user.user_id,
                action_type="read_document",
                target_type="file",
                target_id=file_id,
                result="success",
                detail={"document_format": document_format, "size_bytes": file_info.size_bytes},
                client_ip=client_ip,
            )
            self.db.commit()
            sections = build_read_sections(content, document_format) if read_section is not None else []
            active_section = None
            if read_section is not None:
                active_section = sections[min(read_section, len(sections) - 1)]
                content = active_section.content
            return DocumentReadResponse(
                file_id=file_info.file_id,
                original_name=file_info.original_name,
                mime_type=file_info.mime_type,
                size_bytes=file_info.size_bytes,
                is_hidden=file_info.is_hidden,
                document_format=document_format,
                content=content,
                rendered_html=(
                    self._render_document_html(content, document_format)
                    if read_section is not None or file_info.size_bytes < READ_RENDERED_HTML_MAX_BYTES
                    else None
                ),
                read_sections=[
                    DocumentReadSection(
                        title=section.title,
                        source_line=section.source_line,
                        level=section.level,
                        detected_by=section.detected_by,
                    )
                    for section in sections
                ] or None,
                active_section_index=(min(read_section, len(sections) - 1) if read_section is not None else None),
            )
        except Exception:
            self.db.rollback()
            self.audit_service.record(
                user_id=current_user.user_id,
                action_type="read_document",
                target_type="file",
                target_id=file_id,
                result="failed",
                detail={"reason": "read_failed"},
                client_ip=client_ip,
            )
            self.db.commit()
            raise

    def read_ai_document_context(
        self,
        *,
        file_id: str,
        current_user: UserAccount,
        client_ip: str | None,
    ) -> tuple[FileInfo, FilePath, str, str]:
        """为 AI 服务读取当前可见文档内容，复用文件可见性和解密链路。"""

        file_info, parent_path = self._get_visible_file_and_path(
            file_id=file_id,
            action_type="ai_read_document",
            current_user=current_user,
            client_ip=client_ip,
        )
        document_format = detect_document_format(file_info.file_ext, file_info.mime_type)
        if not document_format or not is_text_file(file_info.file_ext, file_info.mime_type, file_info.file_type):
            self.audit_service.record(
                user_id=current_user.user_id,
                action_type="ai_read_document",
                target_type="file",
                target_id=file_id,
                result="failed",
                detail={"reason": "unsupported_file_type"},
                client_ip=client_ip,
            )
            self.db.commit()
            raise UnsupportedFileTypeError("当前文件类型暂不支持 AI 处理")
        return file_info, parent_path, document_format, self._read_text_content(file_info)

    def write_ai_summary(
        self,
        *,
        file_info: FileInfo,
        summary_content: str,
        current_user: UserAccount,
        client_ip: str | None,
    ) -> FileDetailResponse:
        """把用户确认的 AI 总结写入文件摘要字段。"""

        parent_path = self.path_repository.get_active_by_path_id(file_info.path_id)
        if parent_path is None:
            raise NotFoundError("文件不存在")
        self.repository.update_summary(
            file_info,
            summary_content=summary_content,
            summary_source="ai",
            user_id=current_user.user_id,
        )
        self.audit_service.record(
            user_id=current_user.user_id,
            action_type="ai_write_summary",
            target_type="file",
            target_id=file_info.file_id,
            result="success",
            detail={"summary_length": len(summary_content)},
            client_ip=client_ip,
        )
        self.db.commit()
        self.db.refresh(file_info)
        return self._to_detail_response(file_info, parent_path)

    def save_document(
        self,
        *,
        file_id: str,
        payload: DocumentSaveRequest,
        current_user: UserAccount,
        client_ip: str | None,
    ) -> DocumentReadResponse:
        """保存统一文档内容，保持当前文件格式不变。"""

        file_info, _parent_path = self._get_visible_file_and_path(
            file_id=file_id,
            action_type="save_document",
            current_user=current_user,
            client_ip=client_ip,
        )
        document_format = detect_document_format(file_info.file_ext, file_info.mime_type)
        if document_format is None or document_format != payload.document_format:
            self._record_file_action_failure(
                user_id=current_user.user_id,
                client_ip=client_ip,
                file_id=file_id,
                action_type="save_document",
                reason="document_format_mismatch",
            )
            raise UnsupportedFileTypeError("保存格式必须与当前文件格式一致")

        content_bytes = payload.content.encode("utf-8")
        try:
            stored_object = self.storage_service.replace_file_content(file_info=file_info, content=content_bytes)
            self.repository.update_content_metadata(
                file_info,
                size_bytes=stored_object.size_bytes,
                checksum_sha256=stored_object.checksum_sha256,
                key_wrap_version=stored_object.key_wrap_version,
                key_id=stored_object.key_id,
                user_id=current_user.user_id,
            )
            self.audit_service.record(
                user_id=current_user.user_id,
                action_type="save_document",
                target_type="file",
                target_id=file_id,
                result="success",
                detail={"document_format": document_format, "size_bytes": stored_object.size_bytes},
                client_ip=client_ip,
            )
            document_media.index_document(self.db, file_info, payload.content)
            document_media.sync_visibility(self.db)
            self.db.commit()
            self.db.refresh(file_info)
            return DocumentReadResponse(
                file_id=file_info.file_id,
                original_name=file_info.original_name,
                mime_type=file_info.mime_type,
                size_bytes=file_info.size_bytes,
                is_hidden=file_info.is_hidden,
                document_format=document_format,
                content=payload.content,
                rendered_html=(
                    self._render_document_html(payload.content, document_format)
                    if file_info.size_bytes < READ_RENDERED_HTML_MAX_BYTES
                    else None
                ),
            )
        except Exception:
            self.db.rollback()
            self.audit_service.record(
                user_id=current_user.user_id,
                action_type="save_document",
                target_type="file",
                target_id=file_id,
                result="failed",
                detail={"reason": "save_failed"},
                client_ip=client_ip,
            )
            self.db.commit()
            raise

    def convert_document(
        self,
        *,
        file_id: str,
        payload: DocumentConvertRequest,
        current_user: UserAccount,
        client_ip: str | None,
    ) -> FileDetailResponse:
        """将文档转换为新文件，默认不覆盖原文件。"""

        file_info, parent_path = self._get_visible_file_and_path(
            file_id=file_id,
            action_type="convert_document",
            current_user=current_user,
            client_ip=client_ip,
        )
        source_format = detect_document_format(file_info.file_ext, file_info.mime_type)
        if source_format is None:
            self._record_file_action_failure(
                user_id=current_user.user_id,
                client_ip=client_ip,
                file_id=file_id,
                action_type="convert_document",
                reason="unsupported_file_type",
            )
            raise UnsupportedFileTypeError("当前文件类型暂不支持转换")

        source_content = self._read_text_content(file_info)
        converted_content = self._convert_document_content(source_content, source_format, payload.target_format)
        target_name = payload.target_name or self._default_converted_name(file_info.original_name, payload.target_format)
        target_ext = normalize_extension(target_name)
        expected_ext = document_format_extension(payload.target_format)
        if target_ext != expected_ext:
            target_name = f"{Path(target_name).stem}{expected_ext}"
        converted_file: FileInfo | None = None
        try:
            converted_file = self._create_generated_document_file(
                path_id=file_info.path_id,
                target_name=target_name,
                target_format=payload.target_format,
                content=converted_content,
                current_user=current_user,
                source_file=file_info,
            )
            self.audit_service.record(
                user_id=current_user.user_id,
                action_type="convert_document",
                target_type="file",
                target_id=converted_file.file_id,
                result="success",
                detail={"source_file_id": file_id, "source_format": source_format, "target_format": payload.target_format},
                client_ip=client_ip,
            )
            self.db.commit()
            self.db.refresh(converted_file)
            return self._to_detail_response(converted_file, parent_path)
        except Exception:
            self.db.rollback()
            if converted_file is not None:
                self.storage_service.delete_object(converted_file.storage_path)
            self.audit_service.record(
                user_id=current_user.user_id,
                action_type="convert_document",
                target_type="file",
                target_id=file_id,
                result="failed",
                detail={"reason": "convert_failed"},
                client_ip=client_ip,
            )
            self.db.commit()
            raise

    def merge_documents(
        self,
        *,
        payload: DocumentMergeRequest,
        current_user: UserAccount,
        client_ip: str | None,
    ) -> FileDetailResponse:
        """按传入顺序将多个统一文档合并为同目录新文件。"""

        source_files: list[tuple[FileInfo, str, str]] = []
        parent_path: FilePath | None = None
        for file_id in payload.file_ids:
            file_info, current_parent_path = self._get_visible_file_and_path(
                file_id=file_id,
                action_type="merge_documents",
                current_user=current_user,
                client_ip=client_ip,
            )
            source_format = detect_document_format(file_info.file_ext, file_info.mime_type)
            if source_format is None:
                self._record_file_action_failure(
                    user_id=current_user.user_id,
                    client_ip=client_ip,
                    file_id=file_id,
                    action_type="merge_documents",
                    reason="unsupported_file_type",
                )
                raise UnsupportedFileTypeError("只能合并文本、Markdown 或 HTML 文档")
            content = self._read_text_content(file_info)
            source_files.append((file_info, source_format, content))
            parent_path = parent_path or current_parent_path

        if parent_path is None:
            raise NotFoundError("文件不存在")

        merged_content = self._merge_document_contents(source_files, payload.target_format)
        target_name = payload.target_name or source_files[0][0].original_name
        target_ext = normalize_extension(target_name)
        expected_ext = document_format_extension(payload.target_format)
        if target_ext != expected_ext:
            target_name = f"{Path(target_name).stem}{expected_ext}"

        merged_file: FileInfo | None = None
        source_storage_paths: list[str] = []
        try:
            merged_file = self._create_generated_document_file(
                path_id=parent_path.path_id,
                target_name=target_name,
                target_format=payload.target_format,
                content=merged_content,
                current_user=current_user,
            )
            if payload.delete_source_files:
                source_file_ids: set[str] = set()
                for file_info, _source_format, _content in source_files:
                    if file_info.file_id in source_file_ids:
                        continue
                    source_file_ids.add(file_info.file_id)
                    source_storage_paths.append(file_info.storage_path)
                    self.repository.soft_delete(file_info, user_id=current_user.user_id)
                # 先落盘再释放源文件名称，最后按剩余有效文件重新确定展示名称。
                self.db.flush()
                merged_file.original_name = self._available_file_name(
                    parent_path.path_id, target_name, exclude_file_id=merged_file.file_id
                )
            self.audit_service.record(
                user_id=current_user.user_id,
                action_type="merge_documents",
                target_type="file",
                target_id=merged_file.file_id,
                result="success",
                detail={
                    "source_file_ids": payload.file_ids,
                    "target_format": payload.target_format,
                    "source_count": len(source_files),
                    "delete_source_files": payload.delete_source_files,
                },
                client_ip=client_ip,
            )
            document_media.sync_visibility(self.db)
            self.db.commit()
            self.db.refresh(merged_file)
        except Exception:
            self.db.rollback()
            if merged_file is not None:
                self.storage_service.delete_object(merged_file.storage_path)
            self.audit_service.record(
                user_id=current_user.user_id,
                action_type="merge_documents",
                target_type="file",
                result="failed",
                detail={"reason": "merge_failed", "source_file_ids": payload.file_ids},
                client_ip=client_ip,
            )
            self.db.commit()
            raise

        for storage_path in source_storage_paths:
            try:
                self.storage_service.delete_object(storage_path)
            except Exception:
                self.logger.exception(
                    "合并后清理源文件存储对象失败",
                    extra={"action": "merge_documents", "target_type": "file", "target_id": merged_file.file_id},
                )
        return self._to_detail_response(merged_file, parent_path)

    def read_text(
        self,
        *,
        file_id: str,
        current_user: UserAccount,
        client_ip: str | None,
    ) -> TextReadResponse:
        """读取普通文本文件，按既有存储管线解密后返回只读内容。"""

        file_info, _parent_path = self._get_visible_file_and_path(
            file_id=file_id,
            action_type="read_text",
            current_user=current_user,
            client_ip=client_ip,
        )

        if not is_text_file(file_info.file_ext, file_info.mime_type, file_info.file_type):
            self.audit_service.record(
                user_id=current_user.user_id,
                action_type="read_text",
                target_type="file",
                target_id=file_id,
                result="failed",
                detail={"reason": "unsupported_file_type"},
                client_ip=client_ip,
            )
            self.db.commit()
            raise UnsupportedFileTypeError("仅支持纯文本文件读取")

        try:
            content = self._read_text_content(file_info)
            self.repository.mark_accessed(file_info)
            self.audit_service.record(
                user_id=current_user.user_id,
                action_type="read_text",
                target_type="file",
                target_id=file_id,
                result="success",
                detail={"size_bytes": file_info.size_bytes},
                client_ip=client_ip,
            )
            self.db.commit()
            return TextReadResponse(
                file_id=file_info.file_id,
                original_name=file_info.original_name,
                mime_type=file_info.mime_type,
                size_bytes=file_info.size_bytes,
                content=content,
            )
        except Exception:
            self.db.rollback()
            self.audit_service.record(
                user_id=current_user.user_id,
                action_type="read_text",
                target_type="file",
                target_id=file_id,
                result="failed",
                detail={"reason": "read_failed"},
                client_ip=client_ip,
            )
            self.db.commit()
            raise

    def list_files(
        self,
        *,
        path_id: str,
        current_user: UserAccount,
        client_ip: str | None,
    ) -> list[FileListItem]:
        """读取指定目录下的文件元数据列表，前端用它展示文件列表和逻辑地址。"""

        include_hidden = self._include_hidden_files(current_user=current_user)
        parent_path = self.path_repository.get_active_by_path_id(path_id)
        if parent_path is None:
            self._record_failed_list(current_user.user_id, client_ip, path_id, "path_not_found")
            raise NotFoundError("目录不存在")

        if not self._path_visible(parent_path, include_hidden=include_hidden):
            self._record_failed_list(current_user.user_id, client_ip, path_id, "hidden_path_not_allowed")
            raise NotFoundError("目录不存在")

        files = self.repository.list_active_by_path_id(path_id, include_hidden=include_hidden)
        self.audit_service.record(
            user_id=current_user.user_id,
            action_type="list_files",
            target_type="file_path",
            target_id=path_id,
            result="success",
            detail={"count": len(files), "show_hidden": include_hidden},
            client_ip=client_ip,
        )
        self.db.commit()
        self.logger.info(
            "文件列表读取完成",
            extra={
                "action": "list_files",
                "target_type": "file_path",
                "target_id": path_id,
                "result": "success",
                "count": len(files),
            },
        )
        return self._to_list_items(files)

    def get_dashboard_summary(
        self,
        *,
        current_user: UserAccount,
        client_ip: str | None,
    ) -> FileDashboardSummaryResponse:
        """读取首页统计和最近访问，隐藏内容只按当前会话开关决定是否纳入。"""

        include_hidden = self._include_hidden_files(current_user=current_user)
        paths = self.path_repository.list_active(include_hidden=True)
        visible_path_ids = self._visible_path_ids(paths=paths, include_hidden=include_hidden)
        file_total = self.repository.count_active_by_path_ids(
            visible_path_ids,
            include_hidden=include_hidden,
        )
        markdown_total = self.repository.count_markdown_active_by_path_ids(
            visible_path_ids,
            include_hidden=include_hidden,
        )
        recent_files = self.repository.list_recent_accessed_by_path_ids(
            visible_path_ids,
            include_hidden=include_hidden,
            limit=8,
        )
        path_by_id = {path.path_id: path for path in paths}
        recent_accessed = [
            self._to_detail_response(file_info, parent_path)
            for file_info in recent_files
            if (parent_path := path_by_id.get(file_info.path_id)) is not None
        ]
        self.audit_service.record(
            user_id=current_user.user_id,
            action_type="get_dashboard_summary",
            target_type="dashboard",
            result="success",
            detail={
                "file_total": file_total,
                "path_total": len(visible_path_ids),
                "markdown_total": markdown_total,
                "recent_count": len(recent_accessed),
                "show_hidden": include_hidden,
            },
            client_ip=client_ip,
        )
        self.db.commit()
        return FileDashboardSummaryResponse(
            file_total=file_total,
            path_total=len(visible_path_ids),
            markdown_total=markdown_total,
            recent_accessed=recent_accessed,
        )

    def get_file_detail(
        self,
        *,
        file_id: str,
        current_user: UserAccount,
        client_ip: str | None,
    ) -> FileDetailResponse:
        """读取文件详情；只返回业务元数据和逻辑路径，不返回加密对象路径。"""

        file_info, parent_path = self._get_visible_file_and_path(
            file_id=file_id,
            action_type="get_file_detail",
            current_user=current_user,
            client_ip=client_ip,
        )
        self.audit_service.record(
            user_id=current_user.user_id,
            action_type="get_file_detail",
            target_type="file",
            target_id=file_id,
            result="success",
            detail={"path_id": file_info.path_id},
            client_ip=client_ip,
        )
        self.db.commit()
        self.logger.info(
            "文件详情读取完成",
            extra={"action": "get_file_detail", "target_type": "file", "target_id": file_id, "result": "success"},
        )
        return self._to_detail_response(file_info, parent_path)

    def export_file_content(
        self,
        *,
        file_id: str,
        current_user: UserAccount,
        client_ip: str | None,
    ) -> tuple[FileInfo, int, Iterator[bytes]]:
        """导出单个文件本体，返回解密后的明文流。"""

        file_info, _parent_path = self._get_visible_file_and_path(
            file_id=file_id,
            action_type="export_file",
            current_user=current_user,
            client_ip=client_ip,
        )
        self.repository.mark_accessed(file_info)
        self.audit_service.record(
            user_id=current_user.user_id,
            action_type="export_file",
            target_type="file",
            target_id=file_id,
            result="success",
            detail={"size_bytes": file_info.size_bytes},
            client_ip=client_ip,
        )
        self.db.commit()
        length, content = media_export.original_content(self, file_info, current_user)
        return file_info, length, content

    def preview_export(self, payload, current_user, client_ip):
        files = [self._get_visible_file_and_path(
            file_id=key, action_type="export_files", current_user=current_user, client_ip=client_ip
        )[0] for key in payload.file_ids]
        return media_export.preview(self, files, current_user)

    def export_files_content(
        self,
        *,
        payload: FileExportRequest,
        current_user: UserAccount,
        client_ip: str | None,
    ) -> tuple[str, str, int, Iterator[bytes]]:
        """批量导出文件：单文件返回本体，多文件返回 zip 压缩包。"""

        if len(payload.file_ids) == 1 and payload.mode == "original":
            file_info, length, chunks = self.export_file_content(
                file_id=payload.file_ids[0],
                current_user=current_user,
                client_ip=client_ip,
            )
            return (
                file_info.original_name,
                file_info.mime_type or "application/octet-stream",
                length,
                chunks,
            )

        files: list[FileInfo] = []
        zip_buffer = None
        try:
            for file_id in payload.file_ids:
                file_info, _parent_path = self._get_visible_file_and_path(
                    file_id=file_id,
                    action_type="export_files",
                    current_user=current_user,
                    client_ip=client_ip,
                )
                files.append(file_info)

            if payload.mode != "original":
                result = media_export.package(self, files, current_user, payload.mode)
                for file in files:
                    self.repository.mark_accessed(file)
                self.audit_service.record(user_id=current_user.user_id, action_type="export_files",
                    target_type="file", result="success", client_ip=client_ip,
                    detail={"mode": payload.mode, "count": len(files), "size_bytes": result[2]})
                self.db.commit()
                return result
            zip_buffer = TemporaryFile()
            used_names: set[str] = set()
            with zipfile.ZipFile(zip_buffer, mode="w", compression=zipfile.ZIP_DEFLATED) as archive:
                for file_info in files:
                    archive_name = self._unique_export_name(file_info.original_name, used_names)
                    with archive.open(archive_name, mode="w") as zip_entry:
                        _, content = media_export.original_content(self, file_info, current_user)
                        for chunk in content:
                            zip_entry.write(chunk)
                    self.repository.mark_accessed(file_info)

            length = zip_buffer.tell()
            export_name = f"pfmt-export-{now_utc().strftime('%Y%m%d-%H%M%S')}.zip"
            self.audit_service.record(
                user_id=current_user.user_id,
                action_type="export_files",
                target_type="file",
                result="success",
                detail={"count": len(files), "size_bytes": length},
                client_ip=client_ip,
            )
            self.db.commit()
            return export_name, "application/zip", length, media_export.chunks(zip_buffer)
        except Exception:
            if zip_buffer is not None:
                zip_buffer.close()
            self.db.rollback()
            self.audit_service.record(
                user_id=current_user.user_id,
                action_type="export_files",
                target_type="file",
                result="failed",
                detail={"count": len(payload.file_ids), "reason": "export_failed"},
                client_ip=client_ip,
            )
            self.db.commit()
            raise

    def update_file_remark(
        self,
        *,
        file_id: str,
        payload: FileUpdateRequest,
        current_user: UserAccount,
        client_ip: str | None,
    ) -> FileDetailResponse:
        """更新文件业务元数据，不修改文件本体和存储对象。"""

        file_info, parent_path = self._get_visible_file_and_path(
            file_id=file_id,
            action_type="update_file_remark",
            current_user=current_user,
            client_ip=client_ip,
        )
        remark = self._normalize_optional_text(payload.remark)
        summary_content = self._normalize_optional_text(payload.summary_content)
        original_name = payload.original_name.strip() if payload.original_name is not None else None
        if original_name is not None:
            original_name = self._available_file_name(
                parent_path.path_id,
                original_name,
                exclude_file_id=file_info.file_id,
            )
        self.repository.update_metadata(
            file_info,
            original_name=original_name,
            remark=remark,
            summary_content=summary_content,
            is_hidden=payload.is_hidden,
            user_id=current_user.user_id,
        )
        self.audit_service.record(
            user_id=current_user.user_id,
            action_type="update_file_remark",
            target_type="file",
            target_id=file_id,
            result="success",
            detail={
                "has_remark": remark is not None,
                "has_summary": summary_content is not None,
                "renamed": original_name is not None,
                "is_hidden": file_info.is_hidden,
            },
            client_ip=client_ip,
        )
        if payload.is_hidden is not None:
            state = self.db.get(ImageAttachment, file_id)
            if state:
                state.inherited_from = []
            document_media.sync_visibility(self.db)
        self.db.commit()
        self.db.refresh(file_info)
        self.logger.info(
            "文件备注更新完成",
            extra={"action": "update_file_remark", "target_type": "file", "target_id": file_id, "result": "success"},
        )
        return self._to_detail_response(file_info, parent_path)

    def search_files(
        self,
        *,
        query: str,
        limit: int,
        current_user: UserAccount,
        client_ip: str | None,
    ) -> FileSearchResponse:
        """按元数据搜索文件，不读取加密文件本体内容。"""

        normalized_query = query.strip()
        if not normalized_query:
            return FileSearchResponse(items=[], total=0)
        include_hidden = self._include_hidden_files(current_user=current_user)
        files = self.repository.search_active(
            query=normalized_query,
            include_hidden=include_hidden,
            limit=min(max(limit, 1), 100),
        )
        visible_files = [
            file_info
            for file_info in files
            if self._path_visible_for_file(file_info, include_hidden=include_hidden)
        ]
        self.audit_service.record(
            user_id=current_user.user_id,
            action_type="search_files",
            target_type="file",
            result="success",
            detail={"query_length": len(normalized_query), "count": len(visible_files), "show_hidden": include_hidden},
            client_ip=client_ip,
        )
        self.db.commit()
        items: list[FileDetailResponse] = []
        for file_info in visible_files:
            parent_path = self.path_repository.get_active_by_path_id(file_info.path_id)
            if parent_path is not None:
                items.append(self._to_detail_response(file_info, parent_path))
        return FileSearchResponse(items=items, total=len(items))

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

    def list_tags(
        self,
        *,
        current_user: UserAccount,
        with_usage: bool = False,
        include_unused: bool = True,
    ) -> list[FileTagItem]:
        """读取当前会话可见的活动标签。"""

        tags, visible_counts, _all_counts = self._visible_tags_with_counts(
            current_user=current_user,
            include_unused=include_unused,
        )
        return [
            self._to_tag_item(tag, file_count=visible_counts.get(tag.tag_id, 0) if with_usage else None)
            for tag in tags
            if include_unused or visible_counts.get(tag.tag_id, 0) > 0
        ]

    def create_tag(
        self,
        *,
        payload: FileTagCreateRequest,
        current_user: UserAccount,
        client_ip: str | None,
    ) -> FileTagItem:
        """创建标签；同名标签直接复用。"""

        tag_name = payload.tag_name.strip()
        existing = self.tag_repository.get_active_by_name_ci(tag_name)
        if existing is not None:
            return self._to_tag_item(existing)
        tag = FileTag(
            tag_id=new_business_id("tag"),
            tag_name=tag_name,
            tag_color=self._normalize_optional_text(payload.tag_color),
        )
        self.tag_repository.create(tag)
        self.audit_service.record(
            user_id=current_user.user_id,
            action_type="create_tag",
            target_type="file_tag",
            target_id=tag.tag_id,
            result="success",
            client_ip=client_ip,
        )
        self.db.commit()
        self.db.refresh(tag)
        return self._to_tag_item(tag)

    def update_tag(
        self,
        *,
        tag_id: str,
        payload: FileTagUpdateRequest,
        current_user: UserAccount,
        client_ip: str | None,
    ) -> FileTagItem:
        """更新标签名和颜色。"""

        tag = self.tag_repository.get_active_by_tag_id(tag_id)
        if tag is None:
            raise NotFoundError("标签不存在")
        if payload.tag_name is not None:
            existing = self.tag_repository.get_active_by_name_ci(payload.tag_name)
            if existing is not None and existing.tag_id != tag_id:
                raise ConflictError("标签名已存在")
            tag.tag_name = payload.tag_name
        if "tag_color" in payload.model_fields_set:
            tag.tag_color = self._normalize_optional_text(payload.tag_color)
        tag.updated_at = now_utc()
        self.audit_service.record(
            user_id=current_user.user_id,
            action_type="update_tag",
            target_type="file_tag",
            target_id=tag.tag_id,
            result="success",
            client_ip=client_ip,
        )
        self.db.commit()
        self.db.refresh(tag)
        return self._to_tag_item(tag)

    def delete_tag(
        self,
        *,
        tag_id: str,
        current_user: UserAccount,
        client_ip: str | None,
    ) -> None:
        """停用标签并移除所有文件关联。"""

        tag = self.tag_repository.get_active_by_tag_id(tag_id)
        if tag is None:
            raise NotFoundError("标签不存在")
        self.tag_repository.remove_relations_by_tag_id(tag_id)
        suffix = f"__deleted__{tag.tag_id}"
        tag.tag_name = f"{tag.tag_name[: 128 - len(suffix)]}{suffix}"
        tag.status = "deleted"
        tag.updated_at = now_utc()
        self.audit_service.record(
            user_id=current_user.user_id,
            action_type="delete_tag",
            target_type="file_tag",
            target_id=tag.tag_id,
            result="success",
            client_ip=client_ip,
        )
        self.db.commit()

    def import_tags(
        self,
        *,
        payload: FileTagImportRequest,
        current_user: UserAccount,
        client_ip: str | None,
    ) -> FileTagImportResponse:
        """按指定分隔符批量导入标签，只维护标签库，不关联文件。"""

        delimiter = self._tag_import_delimiter(payload)
        raw_items = payload.raw_text.split(delimiter)
        normalized: list[str] = []
        seen: set[str] = set()
        invalid: list[str] = []
        for item in raw_items:
            tag_name = item.strip()
            if not tag_name:
                continue
            if len(tag_name) > 128:
                invalid.append(tag_name)
                continue
            lowered = tag_name.lower()
            if lowered in seen:
                continue
            seen.add(lowered)
            normalized.append(tag_name)

        if not normalized and not invalid:
            raise AppError("导入内容不能为空", status_code=422, error_code="validation_error")
        if invalid:
            raise AppError("标签名不能超过 128 个字符", status_code=422, error_code="validation_error")
        if len(normalized) > 500:
            raise AppError("单次最多导入 500 个标签", status_code=422, error_code="validation_error")

        created: list[FileTagItem] = []
        reused: list[FileTagItem] = []
        for tag_name in normalized:
            existing = self.tag_repository.get_active_by_name_ci(tag_name)
            if existing is not None:
                reused.append(self._to_tag_item(existing))
                continue
            tag = FileTag(tag_id=new_business_id("tag"), tag_name=tag_name)
            self.tag_repository.create(tag)
            created.append(self._to_tag_item(tag))

        self.audit_service.record(
            user_id=current_user.user_id,
            action_type="import_tags",
            target_type="file_tag",
            result="success",
            detail={"created": len(created), "reused": len(reused)},
            client_ip=client_ip,
        )
        self.db.commit()
        return FileTagImportResponse(
            created=created,
            reused=reused,
            invalid=[],
            total_created=len(created),
            total_reused=len(reused),
            total_invalid=0,
        )

    def list_files_by_tag(
        self,
        *,
        tag_id: str,
        current_user: UserAccount,
        client_ip: str | None,
    ) -> FileSearchResponse:
        """按标签读取当前会话可见文件。"""

        tag = self.tag_repository.get_active_by_tag_id(tag_id)
        if tag is None:
            raise NotFoundError("标签不存在")
        include_hidden = self._include_hidden_files(current_user=current_user)
        paths = self.path_repository.list_active(include_hidden=True)
        visible_path_ids = self._visible_path_ids(paths=paths, include_hidden=include_hidden)
        files = self.tag_repository.list_active_files_by_tag_id(
            tag_id=tag_id,
            path_ids=visible_path_ids,
            include_hidden=include_hidden,
        )
        items: list[FileDetailResponse] = []
        for file_info in files:
            parent_path = self.path_repository.get_active_by_path_id(file_info.path_id)
            if parent_path is not None:
                items.append(self._to_detail_response(file_info, parent_path))
        self.audit_service.record(
            user_id=current_user.user_id,
            action_type="list_files_by_tag",
            target_type="file_tag",
            target_id=tag_id,
            result="success",
            detail={"count": len(items), "show_hidden": include_hidden},
            client_ip=client_ip,
        )
        self.db.commit()
        return FileSearchResponse(items=items, total=len(items))

    def update_file_tags(
        self,
        *,
        file_id: str,
        payload: FileTagsUpdateRequest,
        current_user: UserAccount,
        client_ip: str | None,
    ) -> FileDetailResponse:
        """替换文件标签集合。"""

        file_info, parent_path = self._get_visible_file_and_path(
            file_id=file_id,
            action_type="update_file_tags",
            current_user=current_user,
            client_ip=client_ip,
        )
        tags: list[FileTag] = []
        for tag_name in payload.tag_names:
            existing = self.tag_repository.get_active_by_name_ci(tag_name)
            if existing is None:
                existing = FileTag(tag_id=new_business_id("tag"), tag_name=tag_name)
                self.tag_repository.create(existing)
            tags.append(existing)
        self.tag_repository.replace_file_tags(file_id=file_id, tags=tags)
        self.audit_service.record(
            user_id=current_user.user_id,
            action_type="update_file_tags",
            target_type="file",
            target_id=file_id,
            result="success",
            detail={"count": len(tags)},
            client_ip=client_ip,
        )
        self.db.commit()
        self.db.refresh(file_info)
        return self._to_detail_response(file_info, parent_path)

    def suggest_file_tags(
        self,
        *,
        file_id: str,
        limit: int = DEFAULT_SUGGESTION_LIMIT,
        current_user: UserAccount,
        client_ip: str | None,
    ) -> FileTagSuggestionResponse:
        """读取文档全文并生成候选标签，不修改标签关系。"""

        file_info, _parent_path = self._get_visible_file_and_path(
            file_id=file_id,
            action_type="suggest_file_tags",
            current_user=current_user,
            client_ip=client_ip,
        )
        document_format = detect_document_format(file_info.file_ext, file_info.mime_type)
        if not document_format or not is_text_file(file_info.file_ext, file_info.mime_type, file_info.file_type):
            self.audit_service.record(
                user_id=current_user.user_id,
                action_type="suggest_file_tags",
                target_type="file",
                target_id=file_id,
                result="failed",
                detail={"reason": "unsupported_file_type"},
                client_ip=client_ip,
            )
            self.db.commit()
            raise UnsupportedFileTypeError("当前文件类型暂不支持标签生成")

        existing_tags, _visible_counts, _all_counts = self._visible_tags_with_counts(
            current_user=current_user,
            include_unused=True,
        )
        suggestions = TagSuggestionService().suggest(
            content_chunks=self.storage_service.iter_content_chunks(file_info),
            document_format=document_format,
            existing_tags=existing_tags,
            limit=min(max(limit, 1), MAX_SUGGESTION_LIMIT),
        )
        self.audit_service.record(
            user_id=current_user.user_id,
            action_type="suggest_file_tags",
            target_type="file",
            target_id=file_id,
            result="success",
            detail={"count": len(suggestions), "document_format": document_format, "size_bytes": file_info.size_bytes},
            client_ip=client_ip,
        )
        self.db.commit()
        return FileTagSuggestionResponse(
            items=[
                FileTagSuggestionItem(
                    tag_name=item.tag_name,
                    score=item.score,
                    source=item.source,
                    existing_tag_id=item.existing_tag_id,
                    matched_count=item.matched_count,
                )
                for item in suggestions
            ]
        )

    def move_file(
        self,
        *,
        file_id: str,
        payload: FileMoveRequest,
        current_user: UserAccount,
        client_ip: str | None,
    ) -> FileDetailResponse:
        """移动文件到新的业务目录，不改变底层存储对象。"""

        file_info, parent_path = self._get_visible_file_and_path(
            file_id=file_id,
            action_type="move_file",
            current_user=current_user,
            client_ip=client_ip,
        )
        target_path = self.path_repository.get_active_by_path_id(payload.path_id)
        include_hidden = self._include_hidden_files(current_user=current_user)
        if target_path is None or not self._path_visible(target_path, include_hidden=include_hidden):
            self._record_file_action_failure(
                user_id=current_user.user_id,
                client_ip=client_ip,
                file_id=file_id,
                action_type="move_file",
                reason="target_path_not_found",
            )
            raise NotFoundError("目标目录不存在")

        target_name = self._available_file_name(
            target_path.path_id,
            file_info.original_name,
            exclude_file_id=file_info.file_id,
        )

        original_storage_path = file_info.storage_path
        new_storage_path = original_storage_path
        if target_path.path_id != parent_path.path_id:
            new_storage_path = self.storage_service.move_object(
                source_storage_path=original_storage_path,
                target_parent_storage_path=target_path.storage_path,
                storage_object_name=file_info.storage_object_name,
            )
        self.repository.move_to_path(
            file_info,
            path_id=target_path.path_id,
            original_name=target_name,
            visibility_type="normal",
            user_id=current_user.user_id,
        )
        self.repository.update_storage_path(
            file_info,
            storage_path=new_storage_path,
            user_id=current_user.user_id,
        )
        self.audit_service.record(
            user_id=current_user.user_id,
            action_type="move_file",
            target_type="file",
            target_id=file_id,
            result="success",
            detail={"path_id": target_path.path_id},
            client_ip=client_ip,
        )
        try:
            state = self.db.get(ImageAttachment, file_id)
            if state and target_path.path_id != parent_path.path_id:
                state.managed = False
            document_media.sync_visibility(self.db)
            self.db.commit()
        except Exception:
            self.db.rollback()
            if new_storage_path != original_storage_path:
                self.storage_service.move_object(
                    source_storage_path=new_storage_path,
                    target_parent_storage_path=parent_path.storage_path,
                    storage_object_name=file_info.storage_object_name,
                )
            raise
        self.db.refresh(file_info)
        self.logger.info(
            "文件移动完成",
            extra={"action": "move_file", "target_type": "file", "target_id": file_id, "result": "success"},
        )
        return self._to_detail_response(file_info, target_path)

    def _media_scope(self, current_user):
        hidden = self._include_hidden_files(current_user=current_user)
        paths = self.path_repository.list_active(include_hidden=True)
        return set(self._visible_path_ids(paths=paths, include_hidden=hidden)), hidden

    def albums(self, current_user):
        library = document_media.albums(self.db, *self._media_scope(current_user))
        return photo_albums.decorate(self.db, current_user.user_id, library, self._include_hidden_files(current_user=current_user))

    def change_album(self, current_user, payload):
        library = document_media.albums(self.db, *self._media_scope(current_user))
        photo_albums.change(self.db, current_user.user_id, library, payload, self._include_hidden_files(current_user=current_user))
        return self.albums(current_user)

    def preview_delete(self, payload, current_user, client_ip):
        for key in payload.file_ids:
            self._get_visible_file_and_path(file_id=key, action_type="preview_delete",
                                            current_user=current_user, client_ip=client_ip)
        count, eligible = document_media.deletion_plan(
            self.db, set(payload.file_ids), *self._media_scope(current_user))
        return {"image_count": count, "attachment_ids": [item.file_id for item in eligible],
                "size_bytes": sum(item.size_bytes for item in eligible)}

    def delete_file(
        self,
        *,
        file_id: str,
        current_user: UserAccount,
        client_ip: str | None,
    ) -> None:
        """软删除文件元数据，并在提交成功后删除本地存储对象。"""

        file_info, _parent_path = self._get_visible_file_and_path(
            file_id=file_id,
            action_type="delete_file",
            current_user=current_user,
            client_ip=client_ip,
        )
        document_media.protect_referenced_images(self.db, [file_info])
        storage_path = file_info.storage_path
        self.repository.soft_delete(file_info, user_id=current_user.user_id)
        self.audit_service.record(
            user_id=current_user.user_id,
            action_type="delete_file",
            target_type="file",
            target_id=file_id,
            result="success",
            detail={"path_id": file_info.path_id},
            client_ip=client_ip,
        )
        document_media.sync_visibility(self.db)
        self.db.commit()
        self.storage_service.delete_object(storage_path)
        self.logger.info(
            "文件删除完成",
            extra={"action": "delete_file", "target_type": "file", "target_id": file_id, "result": "success"},
        )

    def delete_files(
        self,
        *,
        payload: FileBatchDeleteRequest,
        current_user: UserAccount,
        client_ip: str | None,
    ) -> None:
        """批量软删除文件元数据，提交成功后清理本地存储对象。"""

        files_to_delete: list[FileInfo] = []
        try:
            for file_id in payload.file_ids:
                file_info, _parent_path = self._get_visible_file_and_path(
                    file_id=file_id,
                    action_type="delete_files",
                    current_user=current_user,
                    client_ip=client_ip,
                )
                files_to_delete.append(file_info)

            document_media.protect_referenced_images(self.db, files_to_delete)
            if payload.attachment_ids:
                _, eligible = document_media.deletion_plan(
                    self.db, set(payload.file_ids), *self._media_scope(current_user))
                approved = set(payload.attachment_ids)
                if not approved.issubset({item.file_id for item in eligible}):
                    raise ConflictError("配图引用已变化，请重新确认删除")
                files_to_delete.extend(item for item in eligible if item.file_id in approved)
            storage_paths = [file_info.storage_path for file_info in files_to_delete]
            for file_info in files_to_delete:
                self.repository.soft_delete(file_info, user_id=current_user.user_id)

            self.audit_service.record(
                user_id=current_user.user_id,
                action_type="delete_files",
                target_type="file",
                result="success",
                detail={
                    "file_ids": payload.file_ids,
                    "count": len(files_to_delete),
                    "attachment_ids": payload.attachment_ids,
                },
                client_ip=client_ip,
            )
            document_media.sync_visibility(self.db)
            self.db.commit()
        except Exception:
            self.db.rollback()
            self.audit_service.record(
                user_id=current_user.user_id,
                action_type="delete_files",
                target_type="file",
                result="failed",
                detail={"reason": "delete_failed", "file_ids": payload.file_ids},
                client_ip=client_ip,
            )
            self.db.commit()
            raise

        for storage_path in storage_paths:
            self.storage_service.delete_object(storage_path)
        self.logger.info(
            "文件批量删除完成",
            extra={"action": "delete_files", "target_type": "file", "result": "success"},
        )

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

    def _decode_preview_token(self, *, token: str, file_id: str, purpose: str = "video_preview") -> dict[str, Any]:
        try:
            payload = jwt.decode(token, self.settings.effective_jwt_secret, algorithms=[self.settings.jwt_algorithm])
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

    def _convert_document_content(self, content: str, source_format: str, target_format: str) -> str:
        if source_format == target_format:
            return content
        if target_format == "plain_text":
            return self._document_to_plain_text(content, source_format)
        if target_format == "html":
            return self._render_document_html(content, source_format) or ""
        if target_format == "markdown":
            if source_format == "html":
                return self._document_to_plain_text(content, source_format)
            return content
        raise UnsupportedFileTypeError("不支持的目标格式")

    def _merge_document_contents(
        self,
        source_files: list[tuple[FileInfo, str, str]],
        target_format: str,
    ) -> str:
        sections: list[str] = []
        for file_info, source_format, content in source_files:
            converted_content = self._convert_document_content(content, source_format, target_format).strip()
            if target_format == "html":
                sections.append(
                    f'<section data-source-file-id="{escape(file_info.file_id)}">'
                    f"<h1>{escape(file_info.original_name)}</h1>\n{converted_content}</section>"
                )
            elif target_format == "markdown":
                sections.append(f"# {file_info.original_name}\n\n{converted_content}")
            else:
                sections.append(f"{file_info.original_name}\n\n{converted_content}")
        separator = "\n\n---\n\n" if target_format == "markdown" else "\n\n"
        return separator.join(sections).strip() + "\n"

    def _create_generated_document_file(
        self,
        *,
        path_id: str,
        target_name: str,
        target_format: str,
        content: str,
        current_user: UserAccount,
        source_file: FileInfo | None = None,
        is_hidden: bool | None = None,
    ) -> FileInfo:
        target_file_id = new_business_id("file")
        should_encrypt = self.setting_service.get_bool("storage.encryption_enabled", True)
        parent_path = self.path_repository.get_active_by_path_id(path_id)
        if parent_path is None:
            raise NotFoundError("目录不存在")
        target_name = self._available_file_name(path_id, target_name)
        stored_object = self.storage_service.save_bytes(
            content=content.encode("utf-8"),
            file_id=target_file_id,
            encryption_enabled=should_encrypt,
            parent_storage_path=parent_path.storage_path,
        )
        generated = self.repository.create(
            FileInfo(
                file_id=target_file_id,
                path_id=path_id,
                original_name=target_name,
                storage_object_name=stored_object.storage_object_name,
                storage_path=stored_object.storage_path,
                storage_provider="local",
                mime_type=document_format_mime_type(target_format),
                file_ext=document_format_extension(target_format),
                file_type="text",
                size_bytes=stored_object.size_bytes,
                checksum_sha256=stored_object.checksum_sha256,
                encryption_enabled=should_encrypt,
                key_wrap_version=stored_object.key_wrap_version,
                key_id=stored_object.key_id,
                remark=source_file.remark if source_file else None,
                summary_content=source_file.summary_content if source_file else None,
                summary_source=source_file.summary_source if source_file else None,
                summary_updated_at=source_file.summary_updated_at if source_file else None,
                is_hidden=is_hidden if is_hidden is not None else (source_file.is_hidden if source_file else False),
                visibility_type="normal",
                created_by=current_user.user_id,
                updated_by=current_user.user_id,
            )
        )

        self.db.flush()
        document_media.index_document(self.db, generated, content)
        document_media.sync_visibility(self.db)
        return generated

    @staticmethod
    def _document_to_plain_text(content: str, source_format: str) -> str:
        if source_format == "html":
            parser = _PlainTextExtractor()
            parser.feed(content)
            return parser.text()
        if source_format == "markdown":
            text = re.sub(r"```.*?```", "", content, flags=re.S)
            text = re.sub(r"`([^`]*)`", r"\1", text)
            text = re.sub(r"!\[([^\]]*)\]\([^)]+\)", r"\1", text)
            text = re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", text)
            text = re.sub(r"^\s{0,3}#{1,6}\s*", "", text, flags=re.M)
            text = re.sub(r"[*_~>#-]+", "", text)
            return "\n".join(line.rstrip() for line in text.splitlines()).strip()
        return content

    @staticmethod
    def _is_safe_embed_src(src: str) -> bool:
        """文档内嵌图片引用仅放行系统内部文件路径或 http(s) 链接。"""

        lowered = src.lower()
        if lowered.startswith("data:") or lowered.startswith("javascript:"):
            return False
        if lowered.startswith("/api/files/"):
            return True
        return lowered.startswith("http://") or lowered.startswith("https://")

    @staticmethod
    def _render_document_html(content: str, document_format: str) -> str | None:
        if document_format == "html":
            return content
        if document_format == "plain_text":
            paragraphs = escape(content).splitlines() or [""]
            return "\n".join(f"<p>{line}</p>" if line else "<p><br></p>" for line in paragraphs)
        if document_format == "markdown":
            html_lines: list[str] = []
            in_list = False
            headings = {index: (level, title) for index, level, title in iter_markdown_headings(content)}
            for index, raw_line in enumerate(content.splitlines()):
                line = raw_line.strip()
                if not line:
                    if in_list:
                        html_lines.append("</ul>")
                        in_list = False
                    continue
                image_match = re.match(r"^!\[([^\]]*)\]\(([^)\s]+)\)$", line)
                if image_match:
                    if in_list:
                        html_lines.append("</ul>")
                        in_list = False
                    src = image_match.group(2)
                    if FileService._is_safe_embed_src(src):
                        html_lines.append(f'<p><img src="{src}" alt="{escape(image_match.group(1))}"></p>')
                    else:
                        html_lines.append(f"<p>{escape(line)}</p>")
                    continue
                heading = headings.get(index)
                if heading:
                    if in_list:
                        html_lines.append("</ul>")
                        in_list = False
                    level, title = heading
                    html_lines.append(f"<h{level}>{escape(title)}</h{level}>")
                    continue
                list_item = re.match(r"^[-*]\s+(.+)$", line)
                if list_item:
                    if not in_list:
                        html_lines.append("<ul>")
                        in_list = True
                    html_lines.append(f"<li>{escape(list_item.group(1))}</li>")
                    continue
                if in_list:
                    html_lines.append("</ul>")
                    in_list = False
                html_lines.append(f"<p>{escape(line)}</p>")
            if in_list:
                html_lines.append("</ul>")
            return "\n".join(html_lines)
        return None

    @staticmethod
    def _default_converted_name(original_name: str, target_format: str) -> str:
        stem = Path(original_name).stem or "document"
        return f"{stem}{document_format_extension(target_format)}"

    @staticmethod
    def _unique_export_name(original_name: str, used_names: set[str]) -> str:
        safe_name = original_name.replace("\\", "_").replace("/", "_").strip() or "file"
        candidate = safe_name
        index = 1
        path = Path(safe_name)
        while candidate in used_names:
            candidate = FileService._numbered_file_name(path, index)
            index += 1
        used_names.add(candidate)
        return candidate

    def _available_file_name(self, path_id: str, original_name: str, *, exclude_file_id: str | None = None) -> str:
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
        tags_by_file_id = self.tag_repository.get_active_by_file_ids([file_info.file_id for file_info in files])
        return [self._to_list_item(file_info, tags_by_file_id.get(file_info.file_id, [])) for file_info in files]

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
            tags=[self._to_tag_item(tag) for tag in (tags or self.tag_repository.get_active_by_file_id(file_info.file_id))],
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

    def _visible_tags_with_counts(
        self,
        *,
        current_user: UserAccount,
        include_unused: bool,
    ) -> tuple[list[FileTag], dict[str, int], dict[str, int]]:
        include_hidden = self._include_hidden_files(current_user=current_user)
        tags = self.tag_repository.list_active()
        tag_ids = [tag.tag_id for tag in tags]
        paths = self.path_repository.list_active(include_hidden=True)
        all_path_ids = [path.path_id for path in paths]
        visible_path_ids = self._visible_path_ids(paths=paths, include_hidden=include_hidden)
        visible_counts = self.tag_repository.count_active_files_by_tag_ids(
            tag_ids=tag_ids,
            path_ids=visible_path_ids,
            include_hidden=include_hidden,
        )
        all_counts = self.tag_repository.count_active_files_by_tag_ids(
            tag_ids=tag_ids,
            path_ids=all_path_ids,
            include_hidden=True,
        )
        visible_tags: list[FileTag] = []
        for tag in tags:
            visible_count = visible_counts.get(tag.tag_id, 0)
            all_count = all_counts.get(tag.tag_id, 0)
            if visible_count > 0 or (include_unused and all_count == 0) or include_hidden:
                visible_tags.append(tag)
        return visible_tags, visible_counts, all_counts

    @staticmethod
    def _tag_import_delimiter(payload: FileTagImportRequest) -> str:
        delimiters = {
            "newline": "\n",
            "comma_cn": "，",
            "comma_en": ",",
            "hash": "#",
            "slash": "/",
            "semicolon": ";",
        }
        if payload.delimiter == "custom":
            if not payload.custom_delimiter:
                raise AppError("请选择或输入自定义分隔符", status_code=422, error_code="validation_error")
            return payload.custom_delimiter
        return delimiters[payload.delimiter]

    @staticmethod
    def _to_tag_item(tag: FileTag, *, file_count: int | None = None) -> FileTagItem:
        return FileTagItem(tag_id=tag.tag_id, tag_name=tag.tag_name, tag_color=tag.tag_color, file_count=file_count)

    @staticmethod
    def _to_upload_response(file_info: FileInfo) -> FileUploadResponse:
        """将文件元数据模型转换为上传响应。"""

        return FileUploadResponse(
            file_id=file_info.file_id,
            path_id=file_info.path_id,
            original_name=file_info.original_name,
            storage_provider=file_info.storage_provider,
            mime_type=file_info.mime_type,
            file_ext=file_info.file_ext,
            file_type=file_info.file_type,
            size_bytes=file_info.size_bytes,
            checksum_sha256=file_info.checksum_sha256,
            encryption_enabled=file_info.encryption_enabled,
            key_wrap_version=file_info.key_wrap_version,
            is_hidden=file_info.is_hidden,
            status=file_info.status,
            created_at=file_info.created_at or now_utc(),
            updated_at=file_info.updated_at or now_utc(),
            last_accessed_at=file_info.last_accessed_at,
        )
