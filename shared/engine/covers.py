import hashlib
import os
import tempfile
from pathlib import Path


def cache_cover(net, item, directory):
    choices = sorted(item.get("covers", []), key=lambda row: abs((row["width"] or 480) - 480))
    if not choices:
        return None
    try:
        data, _ = net.small(choices[0]["url"], limit=1024 * 1024)
        suffix = (".jpg" if data.startswith(b"\xff\xd8\xff") else
                  ".png" if data.startswith(b"\x89PNG\r\n\x1a\n") else
                  ".webp" if data.startswith(b"RIFF") and data[8:12] == b"WEBP" else None)
        if suffix:
            directory = Path(directory)
            directory.mkdir(parents=True, exist_ok=True)
            path = directory / (hashlib.sha256(data).hexdigest() + suffix)
            if not path.is_file():
                writer = tempfile.NamedTemporaryFile(dir=directory, delete=False)
                temporary = Path(writer.name)
                try:
                    with writer:
                        writer.write(data)
                    try:
                        os.rename(temporary, path)
                    except FileExistsError:
                        pass
                finally:
                    temporary.unlink(missing_ok=True)
            return str(path)
    except Exception:
        return None
