"""Audio limits and container formats shared by storage, playback and STT."""
MAX_AUDIO_BYTES = 5 * 1024 * 1024
AUDIO_EXTENSIONS = {
    "audio/webm": "webm",
    "audio/ogg": "ogg",
    "audio/wav": "wav",
    "audio/x-wav": "wav",
    "audio/mpeg": "mp3",
    "audio/mp4": "m4a",
    "audio/aac": "aac",
}


def normalized_audio_type(content_type: str | None) -> str:
    return (content_type or "").split(";", 1)[0].strip().lower()


def playback_type(data: bytes, content_type: str | None = None) -> str | None:
    """Preserve a supported provider type; recognize older .audio files."""
    declared = normalized_audio_type(content_type)
    if declared in AUDIO_EXTENSIONS:
        return "audio/wav" if declared == "audio/x-wav" else declared
    if data.startswith(b"\x1a\x45\xdf\xa3"):
        return "audio/webm"
    if data.startswith(b"OggS"):
        return "audio/ogg"
    if data[:4] == b"RIFF" and data[8:12] == b"WAVE":
        return "audio/wav"
    if data[4:8] == b"ftyp":
        return "audio/mp4"
    if data.startswith(b"ID3"):
        return "audio/mpeg"
    if len(data) >= 2 and data[0] == 0xff:
        if data[1] & 0xf6 == 0xf0:
            return "audio/aac"
        if data[1] & 0xe0 == 0xe0:
            return "audio/mpeg"
    return None
