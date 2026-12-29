from app.services.file_documents import FileDocuments
from app.services.file_exports import FileExports
from app.services.file_preview import FilePreview
from app.services.file_queries import FileQueries
from app.services.file_storage import FileStorage
from app.services.file_tags import FileTags


class FileService(FilePreview, FileDocuments, FileExports, FileTags, FileStorage, FileQueries):
    """统一文件服务入口，各业务模块共享同一请求的数据库会话和存储服务。"""
