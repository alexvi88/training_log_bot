"""video_analysis, путь "astra": ролик целиком в GPT-6.3 Astra через video_read.

Форма запроса — по доке OpenAI (guides/tools-video-understanding, 12.12.2026):
файл в Files API с purpose=user_data, в /responses — input_video_reference и
инструмент video_read, оба с execution=server. Здесь держим ровно это, плюс
учёт цены по usage, удаление файла и запасной путь кадрами.
"""

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

import ai_trainer
import config
import video_analysis

pytestmark = pytest.mark.asyncio


def _analysis() -> dict:
    return {
        "exercise": "становая тяга",
        "reps_seen": 3,
        "view": {"angle": "сбоку", "usable": True, "problem": ""},
        "checklist": [
            {"point": p, "verdict": "норма", "what_i_see": f"по {p} в кадре видно вот это", "when": "0:04"}
            for p in video_analysis.CHECKPOINTS
        ],
        "observations": [],
        "not_visible": [],
        "camera_advice": "",
    }


def _response(text: str) -> dict:
    return {
        "status": "completed",
        "output": [
            {
                "type": "video_read_call", "status": "completed", "start_seconds": 0, "end_seconds": 8,
                "modalities": ["frames"], "frames": {"fps": 2, "size": {"width": 768, "height": 432}},
            },
            {"type": "message", "content": [{"type": "output_text", "text": text}]},
        ],
        "usage": {
            "input_tokens": 9000, "output_tokens": 1500,
            "input_tokens_details": {"cached_tokens": 0},
            "output_tokens_details": {"reasoning_tokens": 700},
        },
    }


@pytest.fixture
def astra(monkeypatch):
    monkeypatch.setattr(config, "VIDEO_ANALYSIS_BACKEND", "astra")
    monkeypatch.setattr(config, "OPENAI_API_KEY", "test-key")
    monkeypatch.setattr(config, "NOVITA_API_KEY", "")
    logged: list[dict] = []

    async def fake_log(user_id, event_type, *, model=None, prompt_tokens=0, completion_tokens=0, **_):
        logged.append(dict(event_type=event_type, model=model, prompt=prompt_tokens, completion=completion_tokens))

    monkeypatch.setattr(video_analysis.db, "log_cost_event", fake_log)
    monkeypatch.setattr(ai_trainer.db, "log_cost_event", fake_log)
    monkeypatch.setattr(ai_trainer.db, "is_open", lambda: True)
    monkeypatch.setattr(video_analysis, "_count_attempt", AsyncMock())
    client = MagicMock()
    client.files.create = AsyncMock(return_value=SimpleNamespace(id="file-abc123"))
    client.files.delete = AsyncMock()
    client.post = AsyncMock(return_value=_response(json.dumps(_analysis(), ensure_ascii=False)))
    monkeypatch.setattr(ai_trainer, "_get_client", lambda: client)
    return SimpleNamespace(client=client, logged=logged)


async def test_backend_choice_astra_needs_openai_key(monkeypatch):
    monkeypatch.setattr(config, "VIDEO_ANALYSIS_BACKEND", "astra")
    monkeypatch.setattr(config, "OPENAI_API_KEY", "k")
    assert config.video_analysis_backend() == "astra"
    monkeypatch.setattr(config, "OPENAI_API_KEY", "")
    monkeypatch.setattr(config, "NOVITA_API_KEY", "n")
    assert config.video_analysis_backend() == "novita"


async def test_request_shape_matches_openai_docs(astra):
    out = await video_analysis.analyze(b"fake-mp4", 42, mime_type="video/quicktime", exercise_hint="становая")

    assert out is not None and out["exercise"]
    upload = astra.client.files.create.call_args.kwargs
    assert upload["purpose"] == "user_data"
    assert upload["file"][0] == "set.mov" and upload["file"][1] == b"fake-mp4"
    path = astra.client.post.call_args.args[0]
    body = astra.client.post.call_args.kwargs["body"]
    assert path == "/responses"
    assert body["model"] == config.ASTRA_VIDEO_MODEL == "gpt-6.3-astra"
    assert body["tools"] == [{"type": "video_read", "execution": "server"}]
    video, text = body["input"][0]["content"]
    assert video == {"type": "input_video_reference", "execution": "server", "file_id": "file-abc123"}
    assert text["type"] == "input_text" and "становая" in text["text"]
    assert body["reasoning"] == {"effort": config.ASTRA_VIDEO_REASONING_EFFORT}
    # Ролик атлета у OpenAI не оставляем.
    astra.client.files.delete.assert_awaited_once_with("file-abc123")


async def test_cost_logged_from_real_usage_and_priced(astra):
    await video_analysis.analyze(b"x", 7)

    call = next(e for e in astra.logged if e["event_type"] == "llm_call")
    assert call["model"] == "gpt-6.3-astra"
    assert call["prompt"] == 9000 and call["completion"] == 1500
    assert "gpt-6.3-astra" in config.LLM_PRICES_USD_PER_1K
    assert "gpt-6.3-astra" in config.REASONING_INCLUDED_IN_COMPLETION


async def test_astra_failure_falls_back_to_frames_and_still_deletes_file(astra, monkeypatch):
    astra.client.post = AsyncMock(side_effect=RuntimeError("500"))
    frames = AsyncMock(return_value={"exercise": "из кадров"})
    monkeypatch.setattr(video_analysis, "_analyze_frames", frames)

    out = await video_analysis.analyze(b"x", 7)

    assert out == {"exercise": "из кадров"}
    frames.assert_awaited_once()
    astra.client.files.delete.assert_awaited_once()


async def test_non_json_answer_falls_back_to_frames(astra, monkeypatch):
    astra.client.post = AsyncMock(return_value=_response("Отличная техника! 💪"))
    frames = AsyncMock(return_value=None)
    monkeypatch.setattr(video_analysis, "_analyze_frames", frames)

    assert await video_analysis.analyze(b"x", 7) is None
    frames.assert_awaited_once()


async def test_explicit_backend_has_no_fallback(astra, monkeypatch):
    """scripts/video_eval.py сравнивает пути — подмешивать кадры туда нельзя."""
    astra.client.post = AsyncMock(side_effect=RuntimeError("500"))
    frames = AsyncMock()
    monkeypatch.setattr(video_analysis, "_analyze_frames", frames)

    assert await video_analysis.analyze(b"x", 7, backend="astra") is None
    frames.assert_not_awaited()
