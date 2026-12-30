"""Tests for whisper server client."""

from __future__ import annotations

import httpx
import pytest
import respx

from samwhispers.exceptions import ShutdownRequested
from samwhispers.transcribe import WhisperClient


@pytest.fixture()
def client() -> WhisperClient:
    return WhisperClient("http://localhost:8080", language="en")


@respx.mock
def test_transcribe_success(client: WhisperClient) -> None:
    """Successful transcription returns text."""
    respx.post("http://localhost:8080/inference").mock(
        return_value=httpx.Response(200, json={"text": "hello world"})
    )
    assert client.transcribe(b"fake-wav") == "hello world"


@respx.mock
def test_transcribe_empty_response(client: WhisperClient) -> None:
    """Empty text field returns empty string."""
    respx.post("http://localhost:8080/inference").mock(
        return_value=httpx.Response(200, json={"text": ""})
    )
    assert client.transcribe(b"fake-wav") == ""


@respx.mock
def test_transcribe_server_error(client: WhisperClient) -> None:
    """500 error after retries raises HTTPStatusError."""
    respx.post("http://localhost:8080/inference").mock(
        return_value=httpx.Response(500, text="Internal Server Error")
    )
    with pytest.raises(httpx.HTTPStatusError):
        client.transcribe(b"fake-wav")


@respx.mock
def test_transcribe_retry_on_503(client: WhisperClient) -> None:
    """503 is retried, succeeds on second attempt."""
    route = respx.post("http://localhost:8080/inference")
    route.side_effect = [
        httpx.Response(503, text="Service Unavailable"),
        httpx.Response(200, json={"text": "retried ok"}),
    ]
    assert client.transcribe(b"fake-wav") == "retried ok"
    assert route.call_count == 2


@respx.mock
def test_transcribe_connection_error(client: WhisperClient) -> None:
    """Connection error after retries raises."""
    respx.post("http://localhost:8080/inference").mock(side_effect=httpx.ConnectError("refused"))
    with pytest.raises(httpx.ConnectError):
        client.transcribe(b"fake-wav")


@respx.mock
def test_health_check_ok(client: WhisperClient) -> None:
    """Health check returns True on 200."""
    respx.get("http://localhost:8080/").mock(return_value=httpx.Response(200, text="<html>"))
    assert client.health_check() is True


@respx.mock
def test_health_check_down(client: WhisperClient) -> None:
    """Health check returns False on connection error."""
    respx.get("http://localhost:8080/").mock(side_effect=httpx.ConnectError("refused"))
    assert client.health_check() is False


@respx.mock
def test_language_switch_between_requests() -> None:
    """Language property change is reflected in the next request."""
    client = WhisperClient("http://localhost:8080", language="en")
    assert client.language == "en"

    route = respx.post("http://localhost:8080/inference").mock(
        return_value=httpx.Response(200, json={"text": "ok"})
    )

    client.transcribe(b"wav1")
    assert route.calls[0].request.content  # request was made

    client.language = "fr"
    assert client.language == "fr"

    client.transcribe(b"wav2")
    # Verify the second request used "fr" in the form data
    body = route.calls[1].request.content.decode()
    assert "fr" in body


@respx.mock
def test_retry_exits_early_on_shutdown_event() -> None:
    """Retry sleep is interrupted when shutdown event is set."""
    import threading

    event = threading.Event()
    event.set()  # pre-set so the first retry sleep exits immediately

    client = WhisperClient("http://localhost:8080", language="en", shutdown_event=event)

    respx.post("http://localhost:8080/inference").mock(
        return_value=httpx.Response(503, text="Service Unavailable")
    )
    with pytest.raises(ShutdownRequested, match="Shutdown requested"):
        client.transcribe(b"fake-wav")


# --- Phase 1: Prompt tests ---


def test_prompt_property() -> None:
    """Prompt getter/setter works correctly."""
    client = WhisperClient("http://localhost:8080", language="en")
    assert client.prompt == ""
    client.prompt = "RSSI, pynput"
    assert client.prompt == "RSSI, pynput"


@respx.mock
def test_prompt_sent_when_set() -> None:
    """Prompt is included in POST form data when set."""
    client = WhisperClient("http://localhost:8080", language="en")
    client.prompt = "RSSI, pynput"

    route = respx.post("http://localhost:8080/inference").mock(
        return_value=httpx.Response(200, json={"text": "ok"})
    )
    client.transcribe(b"fake-wav")
    body = route.calls[0].request.content.decode()
    assert "RSSI, pynput" in body


@respx.mock
def test_prompt_not_sent_when_empty() -> None:
    """Empty prompt is not included in POST form data."""
    client = WhisperClient("http://localhost:8080", language="en")
    assert client.prompt == ""

    route = respx.post("http://localhost:8080/inference").mock(
        return_value=httpx.Response(200, json={"text": "ok"})
    )
    client.transcribe(b"fake-wav")
    body = route.calls[0].request.content.decode()
    assert "prompt" not in body


# --- Phase 1: transcribe_verbose tests ---


@respx.mock
def test_transcribe_verbose_parses_word_timestamps() -> None:
    """transcribe_verbose returns TranscribeResult with word timestamps."""
    from samwhispers.streaming import TranscribeResult

    response_json = {
        "text": "hello world",
        "segments": [
            {
                "text": "hello world",
                "words": [
                    {"word": " hello", "start": 0.0, "end": 0.5},
                    {"word": " world", "start": 0.5, "end": 1.0},
                ],
            }
        ],
    }
    respx.post("http://localhost:8080/inference").mock(
        return_value=httpx.Response(200, json=response_json)
    )
    client = WhisperClient("http://localhost:8080", language="en")
    result = client.transcribe_verbose(b"fake-wav")
    assert isinstance(result, TranscribeResult)
    assert result.text == "hello world"
    assert len(result.words) == 2
    assert result.words[0].word == "hello"
    assert result.words[0].start == 0.0
    assert result.words[0].end == 0.5
    assert result.words[1].word == "world"


@respx.mock
def test_transcribe_verbose_skips_zero_duration_punctuation() -> None:
    """Zero-duration punctuation-only tokens are filtered out."""

    response_json = {
        "text": "hello, world",
        "segments": [
            {
                "text": "hello, world",
                "words": [
                    {"word": " hello", "start": 0.0, "end": 0.5},
                    {"word": ",", "start": 0.5, "end": 0.5},  # zero-duration punct
                    {"word": " world", "start": 0.5, "end": 1.0},
                ],
            }
        ],
    }
    respx.post("http://localhost:8080/inference").mock(
        return_value=httpx.Response(200, json=response_json)
    )
    client = WhisperClient("http://localhost:8080", language="en")
    result = client.transcribe_verbose(b"fake-wav")
    assert len(result.words) == 2
    assert result.words[0].word == "hello"
    assert result.words[1].word == "world"


@respx.mock
def test_transcribe_verbose_raises_on_non_numeric_timestamps() -> None:
    """Non-numeric timestamps raise StreamingUnavailableError."""
    from samwhispers.exceptions import StreamingUnavailableError

    response_json = {
        "text": "hello",
        "segments": [
            {
                "text": "hello",
                "words": [
                    {"word": "hello", "start": None, "end": None},
                ],
            }
        ],
    }
    respx.post("http://localhost:8080/inference").mock(
        return_value=httpx.Response(200, json=response_json)
    )
    client = WhisperClient("http://localhost:8080", language="en")
    with pytest.raises(StreamingUnavailableError, match="non-numeric"):
        client.transcribe_verbose(b"fake-wav")


@respx.mock
def test_transcribe_verbose_raises_when_no_words() -> None:
    """Raises StreamingUnavailableError when text exists but no words array."""
    from samwhispers.exceptions import StreamingUnavailableError

    response_json = {
        "text": "hello world",
        "segments": [{"text": "hello world"}],  # no 'words' key
    }
    respx.post("http://localhost:8080/inference").mock(
        return_value=httpx.Response(200, json=response_json)
    )
    client = WhisperClient("http://localhost:8080", language="en")
    with pytest.raises(StreamingUnavailableError, match="no word timestamps"):
        client.transcribe_verbose(b"fake-wav")


@respx.mock
def test_transcribe_verbose_empty_text_no_error() -> None:
    """Empty transcription with no words does not raise."""

    response_json = {"text": "", "segments": []}
    respx.post("http://localhost:8080/inference").mock(
        return_value=httpx.Response(200, json=response_json)
    )
    client = WhisperClient("http://localhost:8080", language="en")
    result = client.transcribe_verbose(b"fake-wav")
    assert result.text == ""
    assert result.words == []


@respx.mock
def test_transcribe_verbose_multi_segment() -> None:
    """Words from multiple segments are concatenated."""

    response_json = {
        "text": "hello world foo bar",
        "segments": [
            {"text": "hello world", "words": [
                {"word": " hello", "start": 0.0, "end": 0.5},
                {"word": " world", "start": 0.5, "end": 1.0},
            ]},
            {"text": " foo bar", "words": [
                {"word": " foo", "start": 1.0, "end": 1.5},
                {"word": " bar", "start": 1.5, "end": 2.0},
            ]},
        ],
    }
    respx.post("http://localhost:8080/inference").mock(
        return_value=httpx.Response(200, json=response_json)
    )
    client = WhisperClient("http://localhost:8080", language="en")
    result = client.transcribe_verbose(b"fake-wav")
    assert len(result.words) == 4
    assert result.words[2].word == "foo"
    assert result.words[3].start == 1.5


@respx.mock
def test_words_split_across_lines_are_rejoined(client: WhisperClient) -> None:
    """whisper-server can break a line inside a word; only real new words keep a gap."""
    respx.post("http://localhost:8080/inference").mock(
        return_value=httpx.Response(200, json={"text": " donc regard\nent la carte\n et rient\n"})
    )
    assert client.transcribe(b"fake-wav") == "donc regardent la carte\n et rient"
