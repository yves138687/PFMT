from app.models.file import FilePath
from app.services.path_visibility import collect_visible_path_ids


def test_visibility_requires_an_unbroken_chain_to_root():
    paths = [
        FilePath(path_id="child", parent_path_id="hidden"),
        FilePath(path_id="hidden", parent_path_id="root", is_hidden=True),
        FilePath(path_id="public", parent_path_id="root"),
        FilePath(path_id="root", parent_path_id=None),
        FilePath(path_id="orphan", parent_path_id="missing"),
        FilePath(path_id="a", parent_path_id="b"),
        FilePath(path_id="b", parent_path_id="a"),
    ]
    assert collect_visible_path_ids(paths) == {"root", "public"}
    assert collect_visible_path_ids(paths, include_hidden=True) == {"root", "public", "hidden", "child"}
    assert collect_visible_path_ids(reversed(paths)) == {"root", "public"}
