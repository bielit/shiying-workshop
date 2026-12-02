from shared.engine.contracts import PRESETS
from shared.engine.presets import codec_family


FIELDS = {
    "maxWidth": "最大宽度（像素）", "maxHeight": "最大高度（像素）", "videoKbps": "视频码率 (kbps)",
    "fps": "帧率 (FPS)", "startMs": "开始时间（毫秒）", "endMs": "结束时间（毫秒）", "gifWidth": "动图宽度（像素）",
}

CODECS = {
    "h264": "H.264", "hevc": "H.265", "vp8": "VP8", "vp9": "VP9", "av1": "AV1",
    "aac": "AAC", "mp3": "MP3", "opus": "Opus", "vorbis": "Vorbis",
    "flac": "FLAC", "alac": "ALAC", "pcm_s16le": "PCM 16 位", "pcm_s24le": "PCM 24 位",
}


def codec_name(value):
    if value == "none":
        return "无"
    return CODECS.get(codec_family(value), value or "未知")


def advanced_values(fields, preset):
    return {key: int(text) for key, (_, editor) in fields.items() if key in PRESETS[preset]["advanced"]
            and (text := editor.text().strip())}
