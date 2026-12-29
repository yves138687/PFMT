from app.core.exceptions import (
    AppError,
    ConflictError,
    NotFoundError,
    UnsupportedFileTypeError,
)
from app.core.security import now_utc
from app.models.file import FileTag
from app.models.user import UserAccount
from app.schemas.file import (
    FileDetailResponse,
    FileSearchResponse,
    FileTagCreateRequest,
    FileTagImportRequest,
    FileTagImportResponse,
    FileTagItem,
    FileTagSuggestionItem,
    FileTagSuggestionResponse,
    FileTagsUpdateRequest,
    FileTagUpdateRequest,
)
from app.services.file_operations import FileOperations
from app.services.tag_suggestion_service import (
    DEFAULT_SUGGESTION_LIMIT,
    MAX_SUGGESTION_LIMIT,
    TagSuggestionService,
)
from app.utils.file_type import (
    detect_document_format,
    is_text_file,
)
from app.utils.ids import new_business_id


class FileTags(FileOperations):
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
        if not document_format or not is_text_file(
            file_info.file_ext, file_info.mime_type, file_info.file_type
        ):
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
            detail={
                "count": len(suggestions),
                "document_format": document_format,
                "size_bytes": file_info.size_bytes,
            },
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
