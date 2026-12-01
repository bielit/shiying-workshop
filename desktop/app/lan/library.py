import re
from pathlib import Path

from .pairing import ApiError


def asset_view(row):
    return {"id": row["id"], "name": row["name"], "mime": row["mime"],
            "sizeBytes": row["size"], "durationMs": row["duration"],
            "sha256": row["sha256"], "createdAt": row["created"]}


def page(repo, cursor, limit):
    if not 1 <= limit <= 100:
        raise ApiError(422, "PARAMETER", "每页可查看一到一百件作品。")
    if cursor:
        previous = repo.one("SELECT created,id FROM assets WHERE id=?", (cursor,))
        if not previous:
            raise ApiError(422, "PARAMETER", "翻页位置已失效，请刷新成品库。")
        query, args = "AND (created,id)<(?,?)", (previous["created"], previous["id"])
    else:
        query, args = "", ()
    rows = repo.rows(f"""SELECT * FROM assets WHERE status='published' AND category='media' {query}
        ORDER BY created DESC,id DESC LIMIT ?""", (*args, limit + 1))
    return {"items": [asset_view(row) for row in rows[:limit]],
            "nextCursor": rows[limit - 1]["id"] if len(rows) > limit else None}


def open_asset(repo, asset_id):
    row = repo.one("SELECT * FROM assets WHERE id=? AND status='published' AND category='media'", (asset_id,))
    if row:
        path = Path(row["path"])
        try:
            stats = path.stat()
            # Recorded content identity is invalid if the file has been replaced or edited.
            if path.is_file() and stats.st_size == row["size"]:
                from shared.engine.download import digest
                if digest(path) == row["sha256"]:
                    return row, path
        except OSError:
            pass
    raise ApiError(404, "ASSET_MISSING", "这件成品找不到了，请刷新列表。")


def byte_range(value, size):
    match = re.fullmatch(r"bytes=([0-9]{0,20})-([0-9]{0,20})", value.strip())
    if not match or not size:
        raise ValueError
    first, last = match.groups()
    if not first:
        if not last or int(last) == 0:
            raise ValueError
        return max(0, size - int(last)), size - 1
    start, end = int(first), min(size - 1, int(last)) if last else size - 1
    if start > end:
        raise ValueError
    return start, end
