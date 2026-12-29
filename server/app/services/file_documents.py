import re
from html import escape
from html.parser import HTMLParser
from pathlib import Path

from app.core.exceptions import (
    NotFoundError,
    UnsupportedFileTypeError,
)
from app.models.file import FileInfo, FilePath
from app.models.user import UserAccount
from app.schemas.file import (
    DocumentConvertRequest,
    DocumentCreateRequest,
    DocumentMergeRequest,
    DocumentReadResponse,
    DocumentReadSection,
    DocumentSaveRequest,
    FileDetailResponse,
    MarkdownReadResponse,
    TextReadResponse,
)
from app.services import document_media
from app.services.file_operations import FileOperations
from app.utils.document_reading import build_read_sections
from app.utils.file_type import (
    detect_document_format,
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


class FileDocuments(FileOperations):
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
        if not document_format or not is_text_file(
            file_info.file_ext, file_info.mime_type, file_info.file_type
        ):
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
                ]
                or None,
                active_section_index=(
                    min(read_section, len(sections) - 1) if read_section is not None else None
                ),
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
        if not document_format or not is_text_file(
            file_info.file_ext, file_info.mime_type, file_info.file_type
        ):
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
            stored_object = self.storage_service.replace_file_content(
                file_info=file_info, content=content_bytes
            )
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
        converted_content = self._convert_document_content(
            source_content, source_format, payload.target_format
        )
        target_name = payload.target_name or self._default_converted_name(
            file_info.original_name, payload.target_format
        )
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
                detail={
                    "source_file_id": file_id,
                    "source_format": source_format,
                    "target_format": payload.target_format,
                },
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
                    extra={
                        "action": "merge_documents",
                        "target_type": "file",
                        "target_id": merged_file.file_id,
                    },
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
                is_hidden=is_hidden
                if is_hidden is not None
                else (source_file.is_hidden if source_file else False),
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
            text = re.sub(r"```.*?```", "", content, flags=re.DOTALL)
            text = re.sub(r"`([^`]*)`", r"\1", text)
            text = re.sub(r"!\[([^\]]*)\]\([^)]+\)", r"\1", text)
            text = re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", text)
            text = re.sub(r"^\s{0,3}#{1,6}\s*", "", text, flags=re.MULTILINE)
            text = re.sub(r"[*_~>#-]+", "", text)
            return "\n".join(line.rstrip() for line in text.splitlines()).strip()
        return content

    @staticmethod
    def _is_safe_embed_src(src: str) -> bool:
        """文档内嵌图片引用仅放行系统内部文件路径或 http(s) 链接。"""

        lowered = src.lower()
        if lowered.startswith(("data:", "javascript:")):
            return False
        if lowered.startswith("/api/files/"):
            return True
        return lowered.startswith(("http://", "https://"))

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
                    if FileDocuments._is_safe_embed_src(src):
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
