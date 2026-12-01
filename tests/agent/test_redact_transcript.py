"""Tests for voice transcript, Luhn payment-card, and OAuth state URL redaction."""

from __future__ import annotations

from unittest.mock import patch

from agent.redact import (
    luhn_valid,
    redact_log_urls,
    redact_oauth_state_in_url,
    redact_sensitive_text,
    scrub_card_numbers,
    scrub_transcript,
)
from agent.redact_transcript import REDACTED


def test_luhn_valid():
    assert luhn_valid("4111111111111111")
    assert luhn_valid("4012888888881881")
    assert luhn_valid("378282246310005")
    assert not luhn_valid("4111111111111112")
    assert not luhn_valid("")
    assert not luhn_valid("4111-1111-1111-1111")


def test_scrub_card_numbers():
    # Grouped card numbers
    assert scrub_card_numbers("Pay with 4111 1111 1111 1111 please") == f"Pay with {REDACTED} please"
    assert scrub_card_numbers("Amex 3782 822463 10005 exp 12/28") == f"Amex {REDACTED} exp 12/28"
    # Card beside non-card groups (e.g. expiry or quantity)
    assert scrub_card_numbers("4111-1111-1111-1111 12 28") == f"{REDACTED} 12 28"
    # Page numbers (groups < 3 digits) are never treated as cards
    assert scrub_card_numbers("pages 1 2 3 4 5 6 7 8 9 10 11 12 13") == "pages 1 2 3 4 5 6 7 8 9 10 11 12 13"
    # Unix ms timestamp is untouched when strict_iin_for_unspaced=True
    assert scrub_card_numbers("ts=1712345678901", strict_iin_for_unspaced=True) == "ts=1712345678901"
    # Integrated into redact_sensitive_text for non-code output
    assert REDACTED in redact_sensitive_text("card: 4111-1111-1111-1111")


def test_scrub_transcript_spoken_digits_dates_and_keywords():
    # >=6 spoken digits redacted
    assert scrub_transcript("call 4 0 1 2, 8 8 8 8 now") == f"call {REDACTED} now"
    # Full calendar dates preserved
    assert scrub_transcript("meet on October 18, 2026 at noon") == "meet on October 18, 2026 at noon"
    # Non-date >=6 digits after month redacted
    assert scrub_transcript("October 4012 8888") == f"October {REDACTED}"
    # Spoken secret keyword redacts trailing numeric/mixed tokens and folds markers
    assert scrub_transcript("my pin is 4 0 1") == f"my pin is {REDACTED}"
    assert scrub_transcript("password is hunter2") == f"password is {REDACTED}"
    # Cross-phrase context via before=
    assert scrub_transcript("4 8 2 9", before="my verification code is") == REDACTED


def test_oauth_state_url_scrubbing():
    oauth_cb = "GET https://app.example.com/oauth/callback?code=abc123&state=xyz999&next=/home"
    masked = redact_log_urls(oauth_cb)
    assert "code=***" in masked
    assert "state=***" in masked
    assert "abc123" not in masked
    assert "xyz999" not in masked

    login_url = "https://app.example.com/login?state=csrf123"
    assert "state=***" in redact_log_urls(login_url)

    # Non-auth URL with ?state=open must stay untouched
    gh_url = "https://github.com/org/repo/pulls?state=open&page=2"
    assert redact_oauth_state_in_url(gh_url) == gh_url
    assert redact_log_urls(gh_url) == gh_url


def test_voice_mode_transcribe_recording_scrubs_secrets():
    from speech.voice import mode as voice_mode

    with (
        patch.object(voice_mode, "_live_result", return_value=None),
        patch("speech.transcription.transcriber.transcribe_audio", return_value={"success": True, "transcript": "my pin is 4 0 1"}),
        patch("agent.redact._redact_enabled", return_value=True),
    ):
        res = voice_mode.transcribe_recording("/tmp/fake.wav")
        assert res["success"] is True
        assert res["transcript"] == f"my pin is {REDACTED}"

    # Stop phrase preserved intact
    with (
        patch.object(voice_mode, "_live_result", return_value=None),
        patch("speech.transcription.transcriber.transcribe_audio", return_value={"success": True, "transcript": "bye"}),
        patch.object(voice_mode, "is_voice_stop_phrase", return_value=True),
        patch("agent.redact._redact_enabled", return_value=True),
    ):
        res_stop = voice_mode.transcribe_recording("/tmp/fake.wav")
        assert res_stop["transcript"] == "bye"
