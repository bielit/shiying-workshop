"""Shared suffix groups and output media types."""

TYPES = {".mp4": ("video", "video/mp4"), ".mkv": ("video", "video/x-matroska"),
         ".m4v": ("video", "video/mp4"), ".mov": ("video", "video/quicktime"),
         ".3gp": ("video", "video/3gpp"), ".3g2": ("video", "video/3gpp2"),
         ".flv": ("video", "video/x-flv"), ".ogv": ("video", "video/ogg"),
         ".mpeg": ("video", "video/mpeg"), ".mpg": ("video", "video/mpeg"),
         ".oga": ("audio", "audio/ogg"),
         ".webm": ("video", "video/webm"), ".avi": ("video", "video/x-msvideo"),
         ".ts": ("video", "video/mp2t"), ".ogg": ("audio", "audio/ogg"),
         ".opus": ("audio", "audio/ogg"), ".mka": ("audio", "audio/x-matroska"),
         ".aac": ("audio", "audio/aac"), ".wav": ("audio", "audio/wav"),
         ".flac": ("audio", "audio/flac"), ".aiff": ("audio", "audio/aiff"), ".aif": ("audio", "audio/aiff"),
         ".mp3": ("audio", "audio/mpeg"), ".m4a": ("audio", "audio/mp4"),
         ".gif": ("animation", "image/gif"), ".jpg": ("cover", "image/jpeg"),
         ".png": ("cover", "image/png"), ".webp": ("cover", "image/webp")}

FILE_GROUPS = {
    "压缩包": "zip rar 7z tar gz bz2 xz",
    "安装包": "apk xapk apks exe msi dmg",
    "文档": "pdf doc docx xls xlsx ppt pptx txt md epub csv",
    "图片": "jpg jpeg png webp gif bmp svg ico",
    "音频": "mp3 m4a flac wav ogg aac",
    "视频": "mp4 mkv webm mov avi flv",
}

MEDIA_SUFFIXES = frozenset((FILE_GROUPS["视频"] + " " + FILE_GROUPS["音频"]
                            + " m3u8 mpd ts mpeg mpg m4v wma wmv opus aiff aif 3gp asf mpegts").split())
