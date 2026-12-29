"""按活动目录的父子关系计算可见范围。"""

from collections import defaultdict
from collections.abc import Iterable

from app.models.file import FilePath


def collect_visible_path_ids(paths: Iterable[FilePath], *, include_hidden: bool = False) -> set[str]:
    """从根向下遍历，跳过隐藏子树、孤立节点和环，不依赖层级字段或输入顺序。"""
    children: dict[str | None, list[str]] = defaultdict(list)
    for path in paths:
        if include_hidden or not path.is_hidden:
            children[path.parent_path_id].append(path.path_id)

    pending = children.pop(None, [])
    visible = set()
    while pending:
        path_id = pending.pop()
        visible.add(path_id)
        pending.extend(children.pop(path_id, ()))
    return visible
