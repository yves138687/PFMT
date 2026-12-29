from pathlib import Path

from fastapi import UploadFile
from sqlalchemy.exc import IntegrityError

from app.core.exceptions import (
    ConflictError,
    NotFoundError,
)
from app.core.security import now_utc
from app.models.file import FileInfo, ImageAttachment
from app.models.user import UserAccount
from app.schemas.file import (
    FileBatchDeleteRequest,
    FileConflictStrategy,
    FileDetailResponse,
    FileMoveRequest,
    FileUploadResponse,
)
from app.services import document_media, photo_albums
from app.services.file_operations import FileOperations
from app.services.storage_service import StoredObject
from app.utils.file_type import (
    detect_file_type,
    normalize_extension,
)
from app.utils.ids import new_business_id


class FileStorage(FileOperations):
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
                file_id=attachment_document_id,
                action_type="upload_file",
                current_user=current_user,
                client_ip=client_ip,
            )
            if not is_hidden and (
                owner.is_hidden or not self._path_visible(owner_path, include_hidden=False)
            ):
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
        existing_file = self.repository.get_active_by_name(
            path_id=parent_path.path_id, original_name=original_name
        )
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
                extra={
                    "action": "upload_file",
                    "target_type": "file",
                    "target_id": file_id,
                    "result": "success",
                },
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

    def albums(self, current_user):
        library = document_media.albums(self.db, *self._media_scope(current_user))
        return photo_albums.decorate(
            self.db, current_user.user_id, library, self._include_hidden_files(current_user=current_user)
        )

    def change_album(self, current_user, payload):
        library = document_media.albums(self.db, *self._media_scope(current_user))
        photo_albums.change(
            self.db,
            current_user.user_id,
            library,
            payload,
            self._include_hidden_files(current_user=current_user),
        )
        return self.albums(current_user)

    def preview_delete(self, payload, current_user, client_ip):
        for key in payload.file_ids:
            self._get_visible_file_and_path(
                file_id=key, action_type="preview_delete", current_user=current_user, client_ip=client_ip
            )
        count, eligible = document_media.deletion_plan(
            self.db, set(payload.file_ids), *self._media_scope(current_user)
        )
        return {
            "image_count": count,
            "attachment_ids": [item.file_id for item in eligible],
            "size_bytes": sum(item.size_bytes for item in eligible),
        }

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
                    self.db, set(payload.file_ids), *self._media_scope(current_user)
                )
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
