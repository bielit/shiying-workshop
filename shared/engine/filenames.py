"""Windows-compatible display and publication names."""
import re
import unicodedata

from .errors import MediaError

RESERVED = re.compile(r"^(?:CON|PRN|AUX|NUL|COM[0-9¹²³]|LPT[0-9¹²³]|CONIN\$|CONOUT\$)$", re.I)
INVALID = re.compile(r'[<>:"/\\|?*\x00-\x1f\x7f]')


def reserved_name(name):
    return bool(RESERVED.fullmatch(name.split(".", 1)[0].rstrip()))


def clean_name(title, *, fallback="直存作品", replace_hash=True):
    title = INVALID.sub("_", title)
    if replace_hash:
        title = title.replace("#", "_")
    title = "".join(ch for ch in title if unicodedata.category(ch) not in ("Cf", "Cs"))
    title = unicodedata.normalize("NFC", title).strip(" .")
    if reserved_name(title):
        title = "_" + title
    return title or fallback


def utf16_length(text):
    return len(text.encode("utf-16-le")) // 2


def truncate_utf16(text, limit):
    return text.encode("utf-16-le")[:2 * limit].decode("utf-16-le", errors="ignore")


def candidate(folder, title, suffix, index):
    if suffix and (not suffix.startswith(".") or INVALID.search(suffix)):
        raise MediaError("DESTINATION")
    tail = (f" ({index})" if index > 1 else "") + suffix.rstrip(" .")
    limit = min(240 - utf16_length(str(folder)) - 1, 220) - utf16_length(tail)
    if limit < 8:
        raise MediaError("DESTINATION")
    stem = truncate_utf16(clean_name(title), limit).rstrip(" .") or "直存作品"
    if reserved_name(stem + tail):
        stem = "_" + truncate_utf16(stem, limit - 1).rstrip(" .")
    return folder / (stem + tail)
