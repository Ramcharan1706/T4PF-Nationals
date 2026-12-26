from dataclasses import dataclass
import hashlib
import re
from difflib import SequenceMatcher


@dataclass(frozen=True)
class PronunciationResult:
    overall_score: int
    phonemes: list[dict[str, int | str]]
    provider: str = "local-whisper"


class PronunciationScorer:
    def score(
        self,
        *,
        word: str,
        target_sound: str,
        audio_bytes: bytes | None = None,
        transcription: str | None = None,
        content_type: str | None = None,
    ) -> PronunciationResult:
        raise NotImplementedError


class LocalPronunciationScorer(PronunciationScorer):
    """Text recognition similarity only; no acoustic phoneme measurement."""

    @staticmethod
    def _normalize(text: str) -> str:
        return " ".join(re.sub(r"[^a-z0-9\s]", "", text.casefold()).split())

    def score(
        self, *, word: str, target_sound: str, audio_bytes: bytes | None = None,
        transcription: str | None = None, content_type: str | None = None,
    ) -> PronunciationResult:
        if not audio_bytes:
            raise ValueError("Audio recording is required")
        expected = self._normalize(word)
        spoken = self._normalize(transcription or "")
        if not expected:
            raise ValueError("Reference word is required")
        similarity = SequenceMatcher(None, expected, spoken, autojunk=False).ratio() if spoken else 0.0
        return PronunciationResult(
            overall_score=round(similarity * 100),
            # Do not present grapheme similarity as a measured phoneme score.
            phonemes=[],
            provider="transcription-similarity",
        )


class MockPronunciationScorer(PronunciationScorer):
    """Development-only scorer."""

    def score(
        self,
        *,
        word: str,
        target_sound: str,
        audio_bytes: bytes | None = None,
        transcription: str | None = None,
        content_type: str | None = None,
    ) -> PronunciationResult:

        seed = hashlib.sha256(
            f"{word}|{target_sound}|{len(audio_bytes or b'')}".encode()
        ).digest()

        overall = 60 + seed[0] % 31

        return PronunciationResult(
            overall_score=overall,
            phonemes=[
                {
                    "phoneme": target_sound,
                    "score": max(
                        0,
                        min(100, overall + (seed[1] % 11) - 5),
                    ),
                }
            ],
        )