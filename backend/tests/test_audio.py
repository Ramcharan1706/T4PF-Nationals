import asyncio

import pytest

from app.providers.stt import LocalWhisperProvider, OpenAIWhisperProvider, SpeechNotDetected
from app.services.audio import playback_type, normalized_audio_type


@pytest.mark.parametrize(("sample", "mime"), [
    (b"\x1a\x45\xdf\xa3", "audio/webm"),
    (b"OggS", "audio/ogg"),
    (b"RIFF0000WAVE", "audio/wav"),
    (b"0000ftyp", "audio/mp4"),
    (b"ID3", "audio/mpeg"),
])
def test_legacy_recording_mime(sample, mime):
    assert playback_type(sample, "application/octet-stream") == mime


def test_audio_mime_normalization():
    assert normalized_audio_type("audio/webm; codecs=opus") == "audio/webm"
    assert playback_type(b"fake", "audio/x-wav") == "audio/wav"
    assert playback_type(b"<script>", "text/html") is None


def test_local_whisper_no_speech(monkeypatch):
    provider = LocalWhisperProvider()
    monkeypatch.setattr(provider, "_transcribe_file", lambda _: "")
    with pytest.raises(SpeechNotDetected):
        asyncio.run(provider.transcribe(b"synthetic"))


def test_hosted_whisper_uses_mp4_extension(monkeypatch):
    from app.providers import stt
    class MockClient:
        def __init__(self, **kwargs): pass
        async def __aenter__(self): return self
        async def __aexit__(self, *args): pass
        async def post(self, url, **kwargs):
            import httpx
            assert kwargs["files"]["file"] == ("recording.m4a", b"synthetic", "audio/mp4")
            return httpx.Response(200, json={"text":"sun"})
    monkeypatch.setattr(stt.httpx, "AsyncClient", MockClient)
    assert asyncio.run(OpenAIWhisperProvider("fake").transcribe(b"synthetic", "audio/mp4")) == "sun"
