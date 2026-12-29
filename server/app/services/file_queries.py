from app.core.exceptions import NotFoundError
from app.models.file import ImageAttachment
from app.models.user import UserAccount
from app.schemas.file import (
    FileDashboardSummaryResponse,
    FileDetailResponse,
    FileListItem,
    FileSearchResponse,
    FileUpdateRequest,
)
from app.services import document_media
from app.services.file_operations import FileOperations


class FileQueries(FileOperations):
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
            extra={
                "action": "get_file_detail",
                "target_type": "file",
                "target_id": file_id,
                "result": "success",
            },
        )
        return self._to_detail_response(file_info, parent_path)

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
            extra={
                "action": "update_file_remark",
                "target_type": "file",
                "target_id": file_id,
                "result": "success",
            },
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
            detail={
                "query_length": len(normalized_query),
                "count": len(visible_files),
                "show_hidden": include_hidden,
            },
            client_ip=client_ip,
        )
        self.db.commit()
        items: list[FileDetailResponse] = []
        for file_info in visible_files:
            parent_path = self.path_repository.get_active_by_path_id(file_info.path_id)
            if parent_path is not None:
                items.append(self._to_detail_response(file_info, parent_path))
        return FileSearchResponse(items=items, total=len(items))
