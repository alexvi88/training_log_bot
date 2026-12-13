"""video_analysis: чистка ответа модели и текст наблюдений для тренера.

Оба сценария в _sanitize взяты с живых прогонов Qwen3-VL, а не придуманы:
модель писала в not_visible «напряжение мышц кора и ягодиц», сама же поясняя,
что это не ограничение ракурса, и одновременно держала usable=true с пустым
problem при списке «судить нельзя» из четырёх пунктов.
"""

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

import config
import video_analysis

pytestmark = pytest.mark.asyncio


@pytest.fixture(autouse=True)
def _novita_path(monkeypatch):
    """Эти тесты — про путь "novita" (видео целиком в Qwen) и общую чистку.
    Путь по кадрам — tests/test_video_frames.py."""
    monkeypatch.setattr(config, "VIDEO_ANALYSIS_BACKEND", "novita")
    monkeypatch.setattr(config, "NOVITA_API_KEY", "test-key")


def _checklist(**verdicts):
    """Семь точек, по умолчанию все пройдены с описанием увиденного."""
    return [
        {
            "point": point,
            "verdict": verdicts.get(point, "норма"),
            "what_i_see": f"по {point} в кадре видно вот это",
            "when": "0:04",
        }
        for point in video_analysis.CHECKPOINTS
    ]


def _analysis(**over):
    base = {
        "exercise": "становая тяга",
        "reps_seen": 3,
        "view": {"angle": "сбоку", "usable": True, "problem": ""},
        "checklist": _checklist(),
        "observations": [],
        "not_visible": [],
        "camera_advice": "",
    }
    base.update(over)
    return base


async def test_unobservable_items_dropped_from_not_visible():
    """«Напряжение мышц» — не ограничение ракурса, и промптом это не лечится."""
    out = video_analysis._sanitize(
        _analysis(
            view={"angle": "сзади", "usable": False, "problem": "спина к камере"},
            not_visible=[
                {"what": "напряжение мышц кора и ягодиц", "why": "не видно по телу"},
                {"what": "дыхание и ритм", "why": "не видно по грудной клетке"},
                {"what": "положение стоп", "why": "обрезаны по щиколотки"},
            ],
        )
    )
    what = [item["what"] for item in out["not_visible"]]
    assert what == ["положение стоп"]


async def test_long_not_visible_trimmed_when_view_declared_fine():
    """usable=true с пустым problem и «судить нельзя» на четыре пункта — отписка."""
    out = video_analysis._sanitize(
        _analysis(
            not_visible=[
                {"what": "изгиб позвоночника", "why": "виден только силуэт"},
                {"what": "положение лопаток", "why": "камера сбоку"},
                {"what": "положение головы", "why": "не разглядеть"},
                {"what": "угол таза", "why": "не определить"},
            ]
        )
    )
    assert len(out["not_visible"]) == 2


async def test_not_visible_kept_when_view_really_bad():
    """А когда ракурс признан плохим — список ограничений законный, не режем."""
    out = video_analysis._sanitize(
        _analysis(
            view={"angle": "сзади", "usable": False, "problem": "обрезано по колено"},
            not_visible=[
                {"what": "изгиб позвоночника", "why": "спина к камере"},
                {"what": "траектория грифа", "why": "обрезано по колено"},
                {"what": "угол в колене", "why": "колени вне кадра"},
            ],
        )
    )
    assert len(out["not_visible"]) == 3


async def test_observation_without_evidence_dropped():
    """Поле evidence — весь смысл затеи: без него наблюдение дописано, а не увидено."""
    out = video_analysis._sanitize(
        _analysis(
            observations=[
                {"what": "круглая спина", "evidence": "на 0:05 поясница выгнута наружу",
                 "severity": "мешает", "confidence": "высокая"},
                {"what": "колени внутрь", "evidence": "   ", "severity": "мешает"},
                {"what": "рывок с пола", "severity": "мелочь"},
            ]
        )
    )
    assert [o["what"] for o in out["observations"]] == ["круглая спина"]


async def test_observations_sorted_by_severity():
    """Тренеру важное подаётся первым, иначе он озвучит мелочь как главное."""
    out = video_analysis._sanitize(
        _analysis(
            observations=[
                {"what": "мелочь", "evidence": "видно", "severity": "мелочь"},
                {"what": "главное", "evidence": "видно", "severity": "мешает"},
                {"what": "среднее", "evidence": "видно", "severity": "стоит поправить"},
            ]
        )
    )
    assert [o["what"] for o in out["observations"]] == ["главное", "среднее", "мелочь"]


async def test_context_block_states_empty_findings_honestly():
    """Пустой разбор не должен превращаться в «идеально» — это разные утверждения."""
    block = video_analysis.to_context_block(_analysis())
    assert "Отклонений не нашли" in block
    assert "Не выдумывай ошибку" in block
    assert "становая тяга" in block
    # Живой провал: на пустом списке тренер сказал «чинить нечего, оставляй
    # такой рисунок и наращивай нагрузку» — похвалил технику и велел грузить её,
    # не имея ни одного наблюдения. Запрет на это должен доезжать до него текстом.
    # Пустой список — не повод хвалить технику вообще: только то, что описано
    # в точках «норма», и ни одной поправки (живой провал — общие советы
    # «контролируй финиш» на чистом жиме).
    assert "Не хвали то, чего в" in block
    assert "не давай ни одной поправки" in block
    assert "максимум ОДНА подсказка" in block


async def test_flagged_points_without_observations_are_not_called_clean():
    block = video_analysis.to_context_block(
        _analysis(checklist=_checklist(**{"спина": "отклонение"}), observations=[])
    )
    assert "техника чистая" not in block
    assert "по одной подсказке на каждую" in block


async def test_checkpoint_marked_normal_without_evidence_becomes_unseen():
    """«Норма» без описания — проставленная галочка, а не осмотр.

    Дороже любой другой ошибки: тренер верит «норме» и советует грузить вес.
    """
    checklist = _checklist()
    checklist[0]["what_i_see"] = "   "
    out = video_analysis._sanitize(_analysis(checklist=checklist))
    spine = next(item for item in out["checklist"] if item["point"] == "спина")
    assert spine["verdict"] == "не видно"


async def test_skipped_checkpoint_is_not_invented_as_normal():
    """Точку, которую модель не прошла, не достраиваем — тренер узнает правду.

    Ровно этот провал и видели живьём: модель описала стопы, гриф, разгибание,
    фиксацию и повторы, молча пропустив спину, — и вернула ноль отклонений.
    """
    checklist = [item for item in _checklist() if item["point"] != "спина"]
    out = video_analysis._sanitize(_analysis(checklist=checklist))

    assert [item["point"] for item in out["checklist"]] == [
        p for p in video_analysis.CHECKPOINTS if p != "спина"
    ]
    block = video_analysis.to_context_block(out)
    assert "не смотрели вовсе: спина" in block


async def test_checklist_reordered_to_our_order_and_junk_points_dropped():
    checklist = list(reversed(_checklist())) + [
        {"point": "настрой", "verdict": "норма", "what_i_see": "собран"}
    ]
    out = video_analysis._sanitize(_analysis(checklist=checklist))
    assert [item["point"] for item in out["checklist"]] == list(video_analysis.CHECKPOINTS)


async def test_checkpoint_deviation_reaches_coach_even_without_observation():
    """Модель теряет своё наблюдение между шагом 1 и шагом 2 — косяк не должен пропасть."""
    out = video_analysis._sanitize(
        _analysis(checklist=_checklist(**{"спина": "отклонение"}), observations=[])
    )
    block = video_analysis.to_context_block(out)
    assert "спина [ОТКЛОНЕНИЕ]" in block


async def test_context_block_carries_severity_and_confidence():
    block = video_analysis.to_context_block(
        _analysis(
            observations=[{
                "what": "круглая спина", "phase": "съём", "when": "0:05", "reps": [2, 3],
                "evidence": "поясница выгнута наружу", "severity": "мешает",
                "confidence": "низкая",
            }]
        )
    )
    assert "мешает" in block and "низкая" in block
    assert "поясница выгнута наружу" in block
    # Тренеру прямо сказано, как обращаться с неуверенным наблюдением.
    assert "предположение" in block


async def test_analyze_logs_real_usage_for_pricing(monkeypatch):
    """Цену считает дневной отчёт по usage — значит логировать надо настоящий."""
    logged = {}

    async def fake_log(
        user_id, event_type, *, model=None, prompt_tokens=0, completion_tokens=0,
        cached_tokens=0, reasoning_tokens=0,
    ):
        logged.update(
            user_id=user_id, event_type=event_type, model=model,
            prompt_tokens=prompt_tokens, completion_tokens=completion_tokens,
        )

    monkeypatch.setattr(video_analysis.db, "log_cost_event", fake_log)
    monkeypatch.setattr(config, "NOVITA_API_KEY", "test-key")

    client = MagicMock()
    client.chat.completions.create = AsyncMock(
        return_value=SimpleNamespace(
            choices=[SimpleNamespace(message=SimpleNamespace(content=json.dumps(_analysis())))],
            usage=SimpleNamespace(prompt_tokens=24000, completion_tokens=900),
        )
    )
    monkeypatch.setattr(video_analysis, "_get_client", lambda: client)

    out = await video_analysis.analyze(b"fake-mp4-bytes", 42)

    assert out is not None
    assert logged["event_type"] == "llm_call"
    assert logged["model"] == config.NOVITA_VIDEO_MODEL
    assert logged["prompt_tokens"] == 24000
    assert logged["completion_tokens"] == 900
    # Модель в этом прайсе должна быть, иначе отчёт посчитает её по дефолтной
    # ставке Grok и цифра уедет.
    assert config.NOVITA_VIDEO_MODEL in config.LLM_PRICES_USD_PER_1K


async def test_analyze_sends_video_as_data_url_not_telegram_link(monkeypatch):
    """В URL файла Telegram лежит токен бота — наружу он уехать не должен."""
    monkeypatch.setattr(video_analysis.db, "log_cost_event", AsyncMock())
    client = MagicMock()
    client.chat.completions.create = AsyncMock(
        return_value=SimpleNamespace(
            choices=[SimpleNamespace(message=SimpleNamespace(content=json.dumps(_analysis())))],
            usage=SimpleNamespace(prompt_tokens=1, completion_tokens=1),
        )
    )
    monkeypatch.setattr(video_analysis, "_get_client", lambda: client)

    await video_analysis.analyze(b"bytes", 1)

    content = client.chat.completions.create.call_args.kwargs["messages"][1]["content"]
    video_part = next(p for p in content if p["type"] == "video_url")
    assert video_part["video_url"]["url"].startswith("data:video/mp4;base64,")
    assert "api.telegram.org" not in video_part["video_url"]["url"]


async def test_analyze_returns_none_on_non_json(monkeypatch):
    """Мусор вместо JSON — тренер отвечает без видео, а не падает."""
    monkeypatch.setattr(video_analysis.db, "log_cost_event", AsyncMock())
    client = MagicMock()
    client.chat.completions.create = AsyncMock(
        return_value=SimpleNamespace(
            choices=[SimpleNamespace(message=SimpleNamespace(content="Оценка техники: 8.5/10 💪"))],
            usage=SimpleNamespace(prompt_tokens=1, completion_tokens=1),
        )
    )
    monkeypatch.setattr(video_analysis, "_get_client", lambda: client)

    assert await video_analysis.analyze(b"bytes", 1) is None


async def test_analyze_returns_none_when_provider_fails(monkeypatch):
    monkeypatch.setattr(video_analysis.db, "log_cost_event", AsyncMock())
    client = MagicMock()
    client.chat.completions.create = AsyncMock(side_effect=RuntimeError("502"))
    monkeypatch.setattr(video_analysis, "_get_client", lambda: client)

    assert await video_analysis.analyze(b"bytes", 1) is None


# ---------- ответ thinking-модели ----------


async def test_reasoning_block_is_stripped_before_parsing():
    """Thinking печатает цепочку в тот же content, что и ответ. Без чистки
    json.loads падает, и разбор целиком уходит в None — то есть переключение на
    thinking просто выключило бы фичу."""
    raw = '<think>Смотрю на поясницу, к середине подъёма она круглится.</think>\n{"exercise": "становая"}'

    assert json.loads(video_analysis._strip_reasoning(raw)) == {"exercise": "становая"}


async def test_json_fence_and_chatter_around_the_object_are_stripped():
    """Модель то обрамляет ответ ```json, то дописывает текст до и после."""
    fenced = '```json\n{"exercise": "присед"}\n```'
    chatty = 'Вот разбор:\n{"exercise": "присед"}\nГотово.'

    assert json.loads(video_analysis._strip_reasoning(fenced)) == {"exercise": "присед"}
    assert json.loads(video_analysis._strip_reasoning(chatty)) == {"exercise": "присед"}


async def test_analyze_parses_a_thinking_response(monkeypatch):
    """Полный путь: ответ с рассуждением доезжает до разобранной структуры."""
    monkeypatch.setattr(video_analysis.db, "log_cost_event", AsyncMock())
    content = "<think>долго думаю</think>\n" + json.dumps(_analysis())
    client = MagicMock()
    client.chat.completions.create = AsyncMock(
        return_value=SimpleNamespace(
            choices=[SimpleNamespace(message=SimpleNamespace(content=content))],
            usage=SimpleNamespace(prompt_tokens=1, completion_tokens=1),
        )
    )
    monkeypatch.setattr(video_analysis, "_get_client", lambda: client)

    out = await video_analysis.analyze(b"bytes", 1)

    assert out is not None
    assert out["exercise"] == "становая тяга"


async def test_the_prompt_biases_doubt_towards_flagging_not_towards_praise():
    """Калибровка, ради которой промпт и правился: сомнение округляется в
    «отклонение с низкой уверенностью», а не в «норму». Молчание тренер читает
    как «техника в порядке» и советует добавить вес."""
    assert "confidence" in video_analysis.SYSTEM_PROMPT
    assert "Сомневаешься" in video_analysis.SYSTEM_PROMPT


async def test_the_prompt_no_longer_hands_out_per_exercise_failure_lists():
    """Список типовых провалов по упражнениям убран, и это не упрощение.

    Живой провал: тягу штанги к поясу модель приняла за становую — и выдала
    ровно три пункта, которые мы сами же перечислили в промпте для становой
    (круглая поясница, таз раньше плеч, гриф от голени). Не потому что видела
    их, а потому что для становой это самый частый набор. Список превратился в
    шпаргалку с «правильными ответами» под неверную догадку.

    Та же ловушка, из-за которой мы отказывались подавать сюда техничку из
    exercise_descriptions, просто с другой стороны: не «как надо», а «как
    обычно ломается». Пересказывается и то и другое одинаково охотно.
    """
    prompt = video_analysis.SYSTEM_PROMPT
    assert "таз стреляет" not in prompt
    assert "колени сваливаются внутрь на подъёме" not in prompt
    assert "НЕ подгоняй наблюдения под типовые ошибки" in prompt


async def test_named_exercise_from_the_caption_beats_the_models_eyes(monkeypatch):
    """Подпись атлета надёжнее глаз модели, и она обрывает подгонку."""
    monkeypatch.setattr(video_analysis.db, "log_cost_event", AsyncMock())
    client = MagicMock()
    client.chat.completions.create = AsyncMock(
        return_value=SimpleNamespace(
            choices=[SimpleNamespace(message=SimpleNamespace(content=json.dumps(_analysis())))],
            usage=SimpleNamespace(prompt_tokens=1, completion_tokens=1),
        )
    )
    monkeypatch.setattr(video_analysis, "_get_client", lambda: client)

    await video_analysis.analyze(b"bytes", 1, exercise_hint="тяга штанги к поясу")

    content = client.chat.completions.create.call_args.kwargs["messages"][1]["content"]
    text = next(part["text"] for part in content if part["type"] == "text")
    assert "тяга штанги к поясу" in text
    assert "верь подписи" in text


async def test_low_exercise_confidence_makes_the_coach_ask_first():
    """Не уверен в упражнении — спроси, а не разбирай наугад."""
    block = video_analysis.to_context_block(_analysis(exercise_confidence="низкая"))
    assert "уверенность низкая" in block
    assert "сначала спроси" in block


async def test_coach_is_told_not_to_relabel_findings_onto_a_corrected_exercise():
    """Живой провал: атлет поправил упражнение, и тренер переклеил на него те же
    три наблюдения — собранные под другое движение и, возможно, подогнанные под
    его типовые ошибки."""
    block = video_analysis.to_context_block(_analysis())
    assert "НЕ переклеивай" in block


async def test_json_mode_is_off_by_default(monkeypatch):
    """Прод лёг ровно на этом: Novita отдаёт 400 INVALID_REQUEST_BODY —
    «qwen3-vl-235b-a22b-thinking does not support feature: structured-outputs».
    Instruct фичу умел, thinking нет, и переключение модели положило КАЖДЫЙ
    разбор. Неподдерживаемый параметр провайдер не игнорирует, а роняет запрос,
    поэтому по умолчанию его не шлём вовсе."""
    monkeypatch.setattr(video_analysis.db, "log_cost_event", AsyncMock())
    monkeypatch.setattr(config, "VIDEO_ANALYSIS_JSON_MODE", False)
    client = MagicMock()
    client.chat.completions.create = AsyncMock(
        return_value=SimpleNamespace(
            choices=[SimpleNamespace(message=SimpleNamespace(content=json.dumps(_analysis())))],
            usage=SimpleNamespace(prompt_tokens=1, completion_tokens=1),
        )
    )
    monkeypatch.setattr(video_analysis, "_get_client", lambda: client)

    await video_analysis.analyze(b"bytes", 1)

    assert "response_format" not in client.chat.completions.create.call_args.kwargs


async def test_json_mode_can_be_switched_back_on(monkeypatch):
    """Флаг — чтобы вернуть строгий JSON одной переменной, когда модель его умеет."""
    monkeypatch.setattr(video_analysis.db, "log_cost_event", AsyncMock())
    monkeypatch.setattr(config, "VIDEO_ANALYSIS_JSON_MODE", True)
    client = MagicMock()
    client.chat.completions.create = AsyncMock(
        return_value=SimpleNamespace(
            choices=[SimpleNamespace(message=SimpleNamespace(content=json.dumps(_analysis())))],
            usage=SimpleNamespace(prompt_tokens=1, completion_tokens=1),
        )
    )
    monkeypatch.setattr(video_analysis, "_get_client", lambda: client)

    await video_analysis.analyze(b"bytes", 1)

    kwargs = client.chat.completions.create.call_args.kwargs
    assert kwargs["response_format"] == {"type": "json_object"}


async def test_bare_json_without_strict_mode_still_parses(monkeypatch):
    """Раз строгий режим выключен, разбор ответа держится на нашем парсере —
    он и есть страховка, а не response_format."""
    monkeypatch.setattr(video_analysis.db, "log_cost_event", AsyncMock())
    monkeypatch.setattr(config, "VIDEO_ANALYSIS_JSON_MODE", False)
    content = "Разбор готов:\n```json\n" + json.dumps(_analysis()) + "\n```\nВсё."
    client = MagicMock()
    client.chat.completions.create = AsyncMock(
        return_value=SimpleNamespace(
            choices=[SimpleNamespace(message=SimpleNamespace(content=content))],
            usage=SimpleNamespace(prompt_tokens=1, completion_tokens=1),
        )
    )
    monkeypatch.setattr(video_analysis, "_get_client", lambda: client)

    out = await video_analysis.analyze(b"bytes", 1)

    assert out is not None
    assert out["exercise"] == "становая тяга"


async def test_no_false_alarm_when_observation_wording_differs_from_point_name(caplog):
    """Живой прогон: точка «порядок движения» → наблюдение «таз поднимается
    раньше плеч». Названия точек наши, формулировки модели свободные, совпадать
    они не обязаны — и прежняя проверка по подстроке кричала о потере на
    каждом ролике. Лог, срабатывающий всегда, приучает не смотреть."""
    import logging

    with caplog.at_level(logging.WARNING, logger="video_analysis"):
        video_analysis._sanitize(
            _analysis(
                checklist=_checklist(**{"порядок движения": "отклонение"}),
                observations=[{
                    "what": "таз поднимается раньше плеч",
                    "evidence": "на 0:03 таз вверху, гриф ниже колен",
                    "severity": "мешает",
                }],
            )
        )

    assert not caplog.records


async def test_warns_when_deviations_exist_but_observations_empty(caplog):
    """А вот это настоящая потеря — про неё предупредить обязаны."""
    import logging

    with caplog.at_level(logging.WARNING, logger="video_analysis"):
        video_analysis._sanitize(
            _analysis(checklist=_checklist(**{"спина": "отклонение"}), observations=[])
        )

    assert any("observations пуст" in r.message for r in caplog.records)


async def test_context_block_tells_the_coach_to_stay_out_of_the_log():
    """Живой прогон: на «разбери технику» Grok сходил в базу дважды.

    Из данных он взял ровно одну фразу — «веса рабочие серьёзные, значит косяк
    не мелочь». Стоила она двух лишних раундов (~6.4¢) и девяти секунд ожидания
    человека в зале, притом что блины видно прямо на видео. Не запрет: спросят
    про прогресс — сходит.
    """
    block = video_analysis.to_context_block(_analysis())
    assert "в дневник без надобности не лезь" in block
    assert "прогресс" in block

async def test_client_disables_sdk_retries(monkeypatch):
    """The SDK's own default (2 retries) would silently re-fire a paid video
    analysis call on timeout/5xx — up to three billed calls for one video."""
    captured = {}

    class FakeClient:
        def __init__(self, **kwargs):
            captured.update(kwargs)

    monkeypatch.setattr(video_analysis, "AsyncOpenAI", FakeClient)
    monkeypatch.setattr(video_analysis, "_client", None)

    video_analysis._get_client()

    assert captured["max_retries"] == 0


def test_pose_summary_block_is_capped_and_labelled():
    block = video_analysis.pose_summary_block("x" * 5000)
    assert "Apple Vision" in block
    assert block.count("x") == video_analysis.POSE_SUMMARY_MAX_CHARS


async def test_model_gone_falls_back_to_the_next_and_remembers(monkeypatch):
    """9.10.2026 Novita сняла модель разбора видео: 404 MODEL_NOT_FOUND на
    каждом ролике. Теперь 404 уводит к следующей модели из списка, цена
    пишется по той, что ответила, а снятая больше не дёргается."""
    import httpx
    from openai import NotFoundError

    logged = []

    async def fake_log(user_id, event_type, *, model, **kwargs):
        logged.append(model)

    monkeypatch.setattr(video_analysis.db, "log_cost_event", fake_log)
    monkeypatch.setattr(config, "NOVITA_API_KEY", "test-key")
    monkeypatch.setattr(config, "NOVITA_VIDEO_MODEL", "gone/model")
    monkeypatch.setattr(config, "NOVITA_VIDEO_FALLBACK_MODELS", ["alive/model"])
    monkeypatch.setattr(video_analysis, "_gone_models", set())

    ok = SimpleNamespace(
        choices=[SimpleNamespace(message=SimpleNamespace(content=json.dumps(_analysis())))],
        usage=SimpleNamespace(prompt_tokens=100, completion_tokens=50),
    )

    async def create(*, model, **kwargs):
        if model == "gone/model":
            raise NotFoundError(
                "model not found",
                response=httpx.Response(404, request=httpx.Request("POST", "https://x")),
                body=None,
            )
        return ok

    client = MagicMock()
    client.chat.completions.create = AsyncMock(side_effect=create)
    monkeypatch.setattr(video_analysis, "_get_client", lambda: client)

    assert await video_analysis.analyze(b"fake-mp4-bytes", 42) is not None
    assert logged == ["alive/model"]
    assert [c.kwargs["model"] for c in client.chat.completions.create.call_args_list] == [
        "gone/model", "alive/model",
    ]

    assert await video_analysis.analyze(b"fake-mp4-bytes", 42) is not None
    assert client.chat.completions.create.call_args.kwargs["model"] == "alive/model"
    assert client.chat.completions.create.call_count == 3


async def test_every_video_model_has_a_price():
    for model in (config.NOVITA_VIDEO_MODEL, *config.NOVITA_VIDEO_FALLBACK_MODELS):
        assert model in config.LLM_PRICES_USD_PER_1K, model


async def test_coach_is_told_to_be_decisive_about_what_is_visible():
    """Живой провал: становая снята низко и с перекрытием, а тренер ответил
    «бёдра, кажется, поднимаются раньше плеч… гриф, возможно, уходит… не могу
    надёжно оценить… пересними». Атлет взорвался, второй ответ начался с «Fair —
    I hedged too much» и снова мялся. Видимое — фактом, оговорка одна."""
    block = video_analysis.to_context_block(_analysis())
    assert "утверждением" in block
    for hedge in ("«похоже»", "«кажется»", "«возможно»", "«seems»", "«appears»", "«may»"):
        assert hedge in block, hedge
    assert "максимум ОДНА" in block
    assert "не больше одного раза" in block


async def test_coach_is_given_a_fixed_answer_structure():
    """Главная ошибка одной строкой → 2–3 повелительные подсказки на следующий
    подход → при плохом ракурсе одна строка про съёмку в конце, и никогда
    только «пересними»."""
    block = video_analysis.to_context_block(
        _analysis(camera_advice="сбоку на уровне бедра")
    )
    assert "Первая строка — главная ошибка" in block
    assert "по одной на КАЖДОЕ отклонение" in block
    assert "Подсказок не больше, чем отклонений" in block
    assert "Плечи над грифом" in block
    assert "в самом конце ОДНА" in block
    assert "одним «пересними»" in block
    assert block.index("Как переснять (одной строкой в самом конце") > 0


async def test_coach_is_banned_from_meta_talk_and_apologies():
    block = video_analysis.to_context_block(_analysis())
    assert "Fair — I hedged too much" in block
    assert "справедливо, я перестраховался" in block
    assert "извиняться" in block
    assert "I can't reliably assess" in block


async def test_pushback_gets_best_effort_analysis_without_commentary():
    """«давай анализируй» — это просьба о разборе, а не о самоанализе. Второй
    ход разговора видео-контекста уже не несёт, поэтому правило стоит и в
    шапке основного чата."""
    import ai_trainer

    block = video_analysis.to_context_block(_analysis())
    assert "«давай анализируй»" in block
    assert "без комментариев о себе" in block
    prompt = ai_trainer.SYSTEM_PROMPT
    assert "«давай анализируй»" in prompt
    assert "Fair — I hedged" in prompt
    assert "никогда не\n  сводится к «пересними»" in prompt


async def test_decisiveness_does_not_license_inventing_faults():
    import ai_trainer

    block = video_analysis.to_context_block(_analysis())
    assert "ошибку, которой нет в списке, не придумывай" in block
    assert "Чего в наблюдениях не\n  было, не выдумывай" in ai_trainer.SYSTEM_PROMPT


async def test_watcher_writes_findings_as_statements_not_guesses():
    """Хедж рождается ещё у глаз: «seems to rise» в evidence тренер честно
    пересказывал. Неуверенность — в поле confidence, а не в словах; видимое
    целиком хотя бы на одном повторе — «высокая» даже при плохом ракурсе."""
    prompt = video_analysis.SYSTEM_PROMPT
    assert "Неуверенность выражает поле confidence" in prompt
    assert "«высокая», даже если ракурс низкий" in prompt


def _live_row_checklist():
    """Живой разбор горизонтальной тяги в тренажёре: «спина» и «амплитуда»
    описывают лопатки на кадре 0:02 противоположно."""
    checklist = _checklist(**{"спина": "отклонение", "порядок движения": "отклонение"})
    texts = {
        "спина": "В начале движения (0:01) спина прямая. В фазе пикового сокращения (0:02) атлет активно "
                 "округляет грудной отдел и плечи вперед, уводя лопатки от позвоночника.",
        "амплитуда": "Полная амплитуда соблюдается: руки полностью выпрямляются в нижней точке (0:03), вес "
                     "касается стопоров, затем следует полное сведение лопаток в верхней точке (0:02).",
        "порядок движения": "Движение начинается с инерционного рывка корпусом вперед и назад (0:01).",
    }
    for item in checklist:
        if item["point"] in texts:
            item["what_i_see"] = texts[item["point"]]
    return checklist


async def test_contradicting_deviation_is_demoted_and_its_observation_dropped():
    observations = [
        {"what": "округляет грудь в верхней точке", "evidence": "на 0:02 плечи уходят вперёд, лопатки от позвоночника",
         "severity": "стоит поправить"},
        {"what": "рывок корпусом в начале", "evidence": "на 0:01 корпус качается вперёд-назад", "severity": "мешает"},
    ]
    out = video_analysis._sanitize(_analysis(checklist=_live_row_checklist(), observations=observations))
    by_point = {i["point"]: i for i in out["checklist"]}
    assert by_point["спина"]["verdict"] == "не видно"
    assert "округляет" not in by_point["спина"]["what_i_see"]
    # честное отклонение без спора остаётся
    assert by_point["порядок движения"]["verdict"] == "отклонение"
    assert by_point["амплитуда"]["verdict"] == "норма"
    assert [o["what"] for o in out["observations"]] == ["рывок корпусом в начале"]
    assert "округляет" not in video_analysis.to_context_block(out)


async def test_no_contradiction_on_different_frames_keeps_the_deviation():
    checklist = _live_row_checklist()
    for item in checklist:
        if item["point"] == "амплитуда":
            item["what_i_see"] = item["what_i_see"].replace("(0:02)", "(0:05)")
    observations = [{"what": "округляет грудь", "evidence": "на 0:02 лопатки от позвоночника", "severity": "мелочь"}]
    out = video_analysis._sanitize(_analysis(checklist=checklist, observations=observations))
    assert {i["point"]: i for i in out["checklist"]}["спина"]["verdict"] == "отклонение"
    assert len(out["observations"]) == 1


def test_prompt_pins_bench_path_direction():
    """Живой провал: в жиме лёжа гриф на опускании шёл от лица к низу груди,
    а разбор написал «уходит к лицу» и выдал норму за ошибку. Промпт держит
    калибровку: дуга к ногам на опускании — норма, направление — двумя
    точками по телу."""
    prompt = video_analysis.SYSTEM_PROMPT
    assert "НАПРАВЛЕНИЕ ДВИЖЕНИЯ" in prompt
    assert "ДВЕ" in prompt and "точки по телу" in prompt
    assert "ЗАКОННО уходит в сторону ног" in prompt


def _bench(bar_path, observations=None, trajectory="отклонение"):
    checklist = _checklist()
    for item in checklist:
        if item["point"] == "траектория снаряда":
            item["verdict"] = trajectory
            item["what_i_see"] = "гриф уходит к лицу на подъёме вместо плеч"
    return _analysis(
        exercise="жим лёжа", checklist=checklist, bar_path=bar_path,
        observations=observations if observations is not None else [{
            "what": "гриф уходит к лицу на подъёме", "phase": "подъём", "when": "0:03",
            "evidence": "на 0:03 гриф над лицом", "severity": "стоит поправить", "confidence": "высокая",
        }],
    )


async def test_bench_arc_over_shoulders_to_lower_chest_is_normal_whatever_the_model_said():
    """Живой провал: обычную дугу жима (верх над плечами, касание на низе груди)
    модель назвала «уходит к лицу», и тренер выдал норму за ошибку."""
    out = video_analysis._sanitize(_bench({"top": "над плечами", "touch": "низ груди"}))
    trajectory = next(i for i in out["checklist"] if i["point"] == "траектория снаряда")
    assert trajectory["verdict"] == "норма"
    assert "к лицу" not in trajectory["what_i_see"]
    assert out["observations"] == []


async def test_bench_arc_over_the_face_stays_a_fault():
    out = video_analysis._sanitize(_bench({"top": "над лицом или шеей", "touch": "низ груди"}))
    trajectory = next(i for i in out["checklist"] if i["point"] == "траектория снаряда")
    assert trajectory["verdict"] == "отклонение"
    assert len(out["observations"]) == 1


async def test_bench_arc_rule_leaves_other_bar_faults_alone():
    obs = [{
        "what": "гриф перекашивается вправо", "phase": "подъём", "when": "0:02",
        "evidence": "на 0:02 правый край грифа ниже левого", "severity": "стоит поправить",
        "confidence": "высокая",
    }]
    out = video_analysis._sanitize(_bench({"top": "над плечами", "touch": "середина груди"}, observations=obs))
    assert [o["what"] for o in out["observations"]] == ["гриф перекашивается вправо"]


async def test_bar_path_is_ignored_outside_lying_presses():
    checklist = _checklist()
    for item in checklist:
        if item["point"] == "траектория снаряда":
            item["verdict"] = "отклонение"
            item["what_i_see"] = "гриф уходит от голени на 0:02"
    out = video_analysis._sanitize(
        _analysis(checklist=checklist, bar_path={"top": "над плечами", "touch": "низ груди"})
    )
    trajectory = next(i for i in out["checklist"] if i["point"] == "траектория снаряда")
    assert trajectory["verdict"] == "отклонение"


async def test_prompt_asks_for_bar_path_by_body_landmarks():
    assert '"bar_path"' in video_analysis.SYSTEM_PROMPT
    assert "по телу атлета, а не по кадру" in video_analysis.SYSTEM_PROMPT


def test_deadlift_lockout_fault_survives_body_landmark_filter():
    """Живой случай 12.12.2026 (тяга, Astra): «наклон корпуса вперёд,
    плечи остаются впереди таза» — это нет замка через тело, а не высота
    снаряда в кадре. Фильтр, заточенный под локти в жиме, его снимал."""
    from video_analysis import _require_body_landmarks

    text = (
        "В верхней точке сохраняется небольшой наклон корпуса вперёд, "
        "плечи остаются впереди таза. Особенно заметно это в третьем повторе."
    )
    checklist = [{"point": "амплитуда", "verdict": "отклонение", "what_i_see": text}]
    observations = [{
        "point": "амплитуда",
        "what": "В верхней точке сохраняется небольшой наклон корпуса вперёд "
                "без полного выпрямления в тазобедренных суставах.",
        "evidence": "",
    }]
    checklist, kept = _require_body_landmarks(checklist, observations)
    assert checklist[0]["verdict"] == "отклонение"
    assert len(kept) == 1


def test_bar_height_comparison_still_dropped():
    from video_analysis import _require_body_landmarks

    text = "Верхняя точка в третьем повторе ниже, чем в первом."
    checklist = [{"point": "амплитуда", "verdict": "отклонение", "what_i_see": text}]
    observations = [{"point": "амплитуда", "what": text, "evidence": ""}]
    checklist, kept = _require_body_landmarks(checklist, observations)
    assert checklist[0]["verdict"] == "не видно"
    assert kept == []


def test_video_extra_body_env(monkeypatch):
    import importlib

    import config as cfg

    monkeypatch.setenv("NOVITA_VIDEO_EXTRA_BODY", '{"enable_thinking": false}')
    assert cfg._video_extra_body() == {"enable_thinking": False}
    monkeypatch.setenv("NOVITA_VIDEO_EXTRA_BODY", "[1, 2]")
    assert cfg._video_extra_body() == {}
    monkeypatch.setenv("NOVITA_VIDEO_EXTRA_BODY", "{oops")
    assert cfg._video_extra_body() == {}
    monkeypatch.delenv("NOVITA_VIDEO_EXTRA_BODY")
    assert cfg._video_extra_body() == {}
    assert importlib.import_module("config") is cfg


async def test_chain_moves_on_after_empty_reasoning_and_400(monkeypatch):
    """12.12.2026: Qwen4-Max прорассуждала весь потолок и не дала JSON — разбор
    ушёл в кадры, человек ждал 129 с. Теперь пустой ответ и 400 (модель не
    приняла выключатель рассуждения) ведут к следующей модели Novita; цена
    пишется за каждый состоявшийся вызов; рассуждение у Qwen4 выключено."""
    import httpx
    from openai import BadRequestError

    logged = []

    async def fake_log(user_id, event_type, *, model, **kwargs):
        logged.append(model)

    monkeypatch.setattr(video_analysis.db, "log_cost_event", fake_log)
    monkeypatch.setattr(config, "NOVITA_API_KEY", "test-key")
    monkeypatch.setattr(config, "NOVITA_VIDEO_MODEL", "qwen/qwen4-max")
    monkeypatch.setattr(config, "NOVITA_VIDEO_FALLBACK_MODELS", ["qwen/qwen3.8-flash", "qwen/qwen3.5-122b-a10b"])
    monkeypatch.setattr(config, "NOVITA_VIDEO_EXTRA_BODY", {})
    monkeypatch.setattr(video_analysis, "_gone_models", set())

    empty = SimpleNamespace(
        choices=[SimpleNamespace(message=SimpleNamespace(content=""))],
        usage=SimpleNamespace(prompt_tokens=6000, completion_tokens=8000),
    )
    ok = SimpleNamespace(
        choices=[SimpleNamespace(message=SimpleNamespace(content=json.dumps(_analysis())))],
        usage=SimpleNamespace(prompt_tokens=6000, completion_tokens=900),
    )

    async def create(*, model, **kwargs):
        if model == "qwen/qwen4-max":
            return empty
        if model == "qwen/qwen3.8-flash":
            raise BadRequestError(
                "unknown param",
                response=httpx.Response(400, request=httpx.Request("POST", "https://x")),
                body=None,
            )
        return ok

    client = MagicMock()
    client.chat.completions.create = AsyncMock(side_effect=create)
    monkeypatch.setattr(video_analysis, "_get_client", lambda: client)

    assert await video_analysis.analyze(b"fake-mp4-bytes", 42, backend="novita") is not None
    calls = client.chat.completions.create.call_args_list
    assert [c.kwargs["model"] for c in calls] == [
        "qwen/qwen4-max", "qwen/qwen3.8-flash", "qwen/qwen3.5-122b-a10b",
    ]
    assert calls[0].kwargs["extra_body"] == config.NOVITA_VIDEO_MODEL_EXTRA["qwen/qwen4-max"]
    assert calls[1].kwargs["extra_body"] == {"enable_thinking": False}
    assert "extra_body" not in calls[2].kwargs
    assert logged == ["qwen/qwen4-max", "qwen/qwen3.5-122b-a10b"]
    # 400 модель не снимает — следующий ролик снова начнёт с неё
    assert video_analysis._gone_models == set()


async def test_last_model_without_json_still_returns_none(monkeypatch):
    monkeypatch.setattr(video_analysis.db, "log_cost_event", AsyncMock())
    monkeypatch.setattr(config, "NOVITA_API_KEY", "test-key")
    monkeypatch.setattr(config, "NOVITA_VIDEO_MODEL", "only/model")
    monkeypatch.setattr(config, "NOVITA_VIDEO_FALLBACK_MODELS", [])
    monkeypatch.setattr(video_analysis, "_gone_models", set())
    client = MagicMock()
    client.chat.completions.create = AsyncMock(return_value=SimpleNamespace(
        choices=[SimpleNamespace(message=SimpleNamespace(content="not json"))],
        usage=SimpleNamespace(prompt_tokens=1, completion_tokens=1),
    ))
    monkeypatch.setattr(video_analysis, "_get_client", lambda: client)
    assert await video_analysis.analyze(b"x", 42, backend="novita") is None


async def test_answer_shows_what_was_seen_not_two_sentences():
    """Владелец 12.12.2026: «анализ оч короткий, будто по тексту выдаёт» —
    на чистую тягу ушло два предложения. Тренер обязан показать, что смотрел:
    блок «что получается» по точкам «норма» с конкретикой, а у подсказки —
    что в кадре её требует."""
    block = video_analysis.to_context_block(_analysis())
    assert "«что получается»" in block
    assert "что в кадре её требует" in block
    clean = video_analysis.to_context_block(_analysis(observations=[], checklist=[]))
    assert "два-три предложения" not in clean


async def test_video_answer_has_good_then_fix_sections():
    """13.12.2026, владелец: «почему нет разделения разделов — сначала что
    хорошо, потом что плохо». Поправка ехала одной строкой под похвалой."""
    block = video_analysis.to_context_block(_analysis())
    assert block.index("### Что хорошо") < block.index("### Что поправить")
    assert "Других заголовков нет" in block
    assert "Отклонений нет — этого раздела нет вовсе" in block


async def test_slow_model_times_out_to_the_next_one(monkeypatch):
    """13.12.2026: Flash с рассуждением съедала все 75 с цепочки, следующая
    модель не получала ни секунды, разбор уходил в кадры — 105–110 с. Теперь
    одна модель ждёт не дольше VIDEO_NOVITA_MODEL_SECONDS, потом — следующая."""
    import asyncio

    monkeypatch.setattr(video_analysis.db, "log_cost_event", AsyncMock())
    monkeypatch.setattr(config, "NOVITA_API_KEY", "test-key")
    monkeypatch.setattr(config, "NOVITA_VIDEO_MODEL", "slow/model")
    monkeypatch.setattr(config, "NOVITA_VIDEO_FALLBACK_MODELS", ["fast/model"])
    monkeypatch.setattr(config, "VIDEO_NOVITA_MODEL_SECONDS", 0.05)
    monkeypatch.setattr(video_analysis, "_gone_models", set())
    ok = SimpleNamespace(
        choices=[SimpleNamespace(message=SimpleNamespace(content=json.dumps(_analysis())))],
        usage=SimpleNamespace(prompt_tokens=100, completion_tokens=50),
    )

    async def create(*, model, **kwargs):
        if model == "slow/model":
            await asyncio.sleep(10)
        return ok

    client = MagicMock()
    client.chat.completions.create = AsyncMock(side_effect=create)
    monkeypatch.setattr(video_analysis, "_get_client", lambda: client)

    assert await video_analysis.analyze(b"x", 42, backend="novita") is not None
    assert [c.kwargs["model"] for c in client.chat.completions.create.call_args_list] == ["slow/model", "fast/model"]


def test_video_chain_defaults_max_thinking_with_budget():
    assert config.NOVITA_VIDEO_MODEL == "qwen/qwen4-max" or "NOVITA_VIDEO_MODEL" in __import__("os").environ
    # Max думает, но с потолком: без потолка 12.12 ушла в 8000 токенов без ответа.
    assert config.NOVITA_VIDEO_MODEL_EXTRA["qwen/qwen4-max"] == {
        "enable_thinking": True, "thinking_budget": 2000,
    }
    assert config.VIDEO_NOVITA_MODEL_SECONDS < config.VIDEO_NOVITA_CHAIN_SECONDS
    assert config.NOVITA_VIDEO_MODEL_EXTRA["qwen/qwen3.8-flash"] == {"enable_thinking": False}
