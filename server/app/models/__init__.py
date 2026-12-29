"""集中导入模型，确保 Base.metadata.create_all 能发现全部表。"""

from app.models.ai import AiMessage, AiTask
from app.models.audit import AuditLog
from app.models.file import FileInfo, FilePath, FileTag, FileTagRel
from app.models.system import FileKeyVersion, SystemSetting
from app.models.user import UserAccount, UserSession

__all__ = [
    "AiMessage",
    "AiTask",
    "AuditLog",
    "FileInfo",
    "FileKeyVersion",
    "FilePath",
    "FileTag",
    "FileTagRel",
    "SystemSetting",
    "UserAccount",
    "UserSession",
]
