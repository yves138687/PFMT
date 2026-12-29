import zipfile
from collections.abc import Iterator
from pathlib import Path
from tempfile import TemporaryFile

from app.core.security import now_utc
from app.models.file import FileInfo
from app.models.user import UserAccount
from app.schemas.file import FileExportRequest
from app.services import media_export
from app.services.file_operations import FileOperations


class FileExports(FileOperations):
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
        files = [
            self._get_visible_file_and_path(
                file_id=key, action_type="export_files", current_user=current_user, client_ip=client_ip
            )[0]
            for key in payload.file_ids
        ]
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
                self.audit_service.record(
                    user_id=current_user.user_id,
                    action_type="export_files",
                    target_type="file",
                    result="success",
                    client_ip=client_ip,
                    detail={"mode": payload.mode, "count": len(files), "size_bytes": result[2]},
                )
                self.db.commit()
                return result
            zip_buffer = TemporaryFile()  # noqa: SIM115 - 流式响应结束后由 chunks 关闭。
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

    @staticmethod
    def _unique_export_name(original_name: str, used_names: set[str]) -> str:
        safe_name = original_name.replace("\\", "_").replace("/", "_").strip() or "file"
        candidate = safe_name
        index = 1
        path = Path(safe_name)
        while candidate in used_names:
            candidate = FileExports._numbered_file_name(path, index)
            index += 1
        used_names.add(candidate)
        return candidate
