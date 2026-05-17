"""
AI Service module — wrapper around OpenAI-compatible LLM API.

Provides functions for:
  - Generating personalised student recommendations
  - Generating quiz questions from a topic description
  - Analysing student error patterns for adaptive difficulty
  - Answering student questions (chat assistant)

When AI_ENABLED is False (no API key), every function falls back to
deterministic rule-based logic so the platform remains fully functional.
"""

from __future__ import annotations

import json
import logging
import re
from typing import Any

import config

log = logging.getLogger("lms.ai")

# ---------------------------------------------------------------------------
#  Lazy-initialised OpenAI client
# ---------------------------------------------------------------------------

_client = None


def _get_client():
    global _client
    if _client is None:
        from openai import OpenAI
        _client = OpenAI(
            api_key=config.AI_API_KEY,
            base_url=config.AI_BASE_URL,
            default_headers={
                "HTTP-Referer": "http://localhost:5000",  # требуется OpenRouter
                "X-Title": "LMS Platform",
            },
        )
    return _client


def _chat(
    messages: list[dict],
    temperature: float = 0.7,
    max_tokens: int = 1024,
    output_mode: str = "text",
) -> str:
    """Send a chat-completion request and return the assistant message text."""
    client = _get_client()
    if output_mode == "json":
        guard_text = (
            "Верни валидный JSON как обычную строку в поле message.content. "
            "Не используй tools/function calling, массивы content blocks, markdown-обертки, "
            "reasoning-only ответ или пустой финальный ответ."
        )
    else:
        guard_text = (
            "Верни ответ только как обычный текст в поле message.content. "
            "Не используй tools/function calling, JSON-объекты, массивы content blocks, "
            "reasoning-only ответ или пустой финальный ответ. "
            "Если нужно рассуждать, рассуждай внутренне, а в message.content верни готовый текст для пользователя."
        )

    output_guard = {"role": "system", "content": guard_text}
    guarded_messages = [output_guard, *messages]
    last_error: Exception | None = None

    for model in _chat_models_to_try():
        for attempt in range(max(1, config.AI_MAX_RETRIES)):
            try:
                response = client.chat.completions.create(
                    model=model,
                    messages=guarded_messages,
                    temperature=temperature,
                    max_tokens=max_tokens,
                )
                message = response.choices[0].message
                text = _extract_message_text(message)
                if text:
                    if model != config.AI_MODEL:
                        log.info("AI request succeeded with fallback model: %s", model)
                    return text
                last_error = ValueError(
                    f"LLM returned empty content for model {model} "
                    f"(attempt {attempt + 1}): {_message_debug(message)}"
                )
                log.warning("%s", last_error)
            except Exception as exc:
                last_error = exc
                log.warning(
                    "AI request failed for model %s (attempt %s/%s): %s",
                    model,
                    attempt + 1,
                    max(1, config.AI_MAX_RETRIES),
                    exc,
                )

    raise last_error or ValueError("LLM returned no usable content")


def _chat_models_to_try() -> list[str]:
    models = [config.AI_MODEL, *getattr(config, "AI_FALLBACK_MODELS", [])]
    result = []
    seen = set()
    for model in models:
        if model and model not in seen:
            result.append(model)
            seen.add(model)
    return result


def _extract_message_text(message: Any) -> str:
    content = getattr(message, "content", None)
    if isinstance(content, str):
        return content.strip()
    if isinstance(content, list):
        parts = []
        for block in content:
            if isinstance(block, str):
                parts.append(block)
                continue
            if isinstance(block, dict):
                value = block.get("text") or block.get("content") or block.get("value")
                if isinstance(value, str):
                    parts.append(value)
                elif isinstance(value, dict) and isinstance(value.get("value"), str):
                    parts.append(value["value"])
                continue
            value = getattr(block, "text", None) or getattr(block, "content", None) or getattr(block, "value", None)
            if isinstance(value, str):
                parts.append(value)
            elif hasattr(value, "value") and isinstance(value.value, str):
                parts.append(value.value)
        return "\n".join(part.strip() for part in parts if part and part.strip()).strip()
    return ""


def _message_debug(message: Any) -> str:
    try:
        if hasattr(message, "model_dump"):
            return json.dumps(message.model_dump(exclude_none=True), ensure_ascii=False)[:1000]
        if hasattr(message, "to_dict"):
            return json.dumps(message.to_dict(), ensure_ascii=False)[:1000]
        return repr(message)[:1000]
    except Exception:
        return f"{type(message).__name__}(debug unavailable)"


# ===================================================================
#  1. Personalised recommendations
# ===================================================================

def generate_summary_recommendation(
    student_name: str,
    topic_results: list[dict],
    trust_score: float | None = None,
    trust_mode: str | None = None,
) -> str:
    """Return one daily recommendation based on all student topic results."""
    if not config.AI_ENABLED:
        return _fallback_summary_recommendation(topic_results, trust_score, trust_mode)

    try:
        results_text = "\n".join(
            f"- {item['topic_title']}: {item['score_pct']}% "
            f"({item['correct_answers']} из {item['total_answers']})"
            for item in topic_results
        )
        trust_text = "нет данных" if trust_score is None else f"{trust_score:.1f}"
        prompt = (
            "Сформируй одну сводную рекомендацию для студента LMS по текущему дню.\n"
            "Нужно учитывать все результаты, а не писать отдельный совет на каждую тему.\n"
            "Стиль: спокойный, конкретный, без мотивационно-общих фраз.\n"
            "Не обращайся по имени. Не пиши 'ребята'. Не используй Markdown, звездочки, заголовки и #.\n"
            "Не используй шаблонную фразу 'индивидуальная образовательная траектория'.\n"
            "Объем: 4-7 коротких предложений. Структура мысли: главный приоритет, почему он выбран, план.\n"
            "В плане не больше 3 действий. Не перечисляй все темы подряд, выбери 1-2 важных направления.\n"
            f"Trust Score студента: {trust_text}. Режим: {trust_mode or 'не задан'}.\n"
            f"Правило адаптации тона: {_summary_trust_instruction(trust_score, trust_mode)}\n\n"
            f"Студент: {student_name}\n"
            "Результаты по темам:\n"
            f"{results_text}"
        )
        text = _chat([
            {
                "role": "system",
                "content": (
                    "Ты педагогический ассистент в LMS. Твоя задача давать практичные "
                    "и аккуратные учебные рекомендации. Ответ должен быть понятным, коротким и без Markdown."
                ),
            },
            {"role": "user", "content": prompt},
        ], temperature=0.35, max_tokens=420)
        return _normalize_summary_recommendation(text, topic_results, trust_score, trust_mode)
    except Exception as exc:
        log.warning("AI summary recommendation failed, using fallback: %s", exc)
        return _fallback_summary_recommendation(topic_results, trust_score, trust_mode)


def _normalize_summary_recommendation(
    text: str,
    topic_results: list[dict],
    trust_score: float | None = None,
    trust_mode: str | None = None,
) -> str:
    cleaned = text.strip()
    cleaned = re.sub(r"[*#`_]+", "", cleaned)
    cleaned = re.sub(r"\b(Ребята|ребята|Дружище|дружище|Дорогой студент|дорогой студент)[,! ]*", "", cleaned)
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned)
    lines = [line.strip() for line in cleaned.splitlines() if line.strip()]
    if len(" ".join(lines)) < 80:
        return _fallback_summary_recommendation(topic_results, trust_score, trust_mode)
    return "\n".join(lines[:8])


def _summary_trust_instruction(trust_score: float | None, trust_mode: str | None = None) -> str:
    if trust_score is None:
        return "держать нейтральный тон без режима автономности"
    if trust_score <= 33 or trust_mode == "informational":
        return "сначала объяснить причину, затем предложить действие только как рекомендацию; не звучать директивно"
    if trust_score >= 67 or trust_mode == "autonomous":
        return "дать короче и увереннее: меньше объяснений, больше конкретного плана"
    return "сбалансированный режим: краткая причина, затем понятный план"


def _apply_summary_trust_style(text: str, trust_score: float | None, trust_mode: str | None = None) -> str:
    if trust_score is None:
        return text
    if trust_score <= 33 or trust_mode == "informational":
        return (
            "Почему система это советует: рекомендация основана на текущих результатах по темам и не выполняется без вашего подтверждения.\n"
            + text
        )
    if trust_score >= 67 or trust_mode == "autonomous":
        lines = [line for line in text.splitlines() if line.strip()]
        if len(lines) > 4:
            return "\n".join(lines[:4])
    return text


def _topic_action(topic_title: str) -> str:
    title = topic_title.lower()
    if "python" in title or "питон" in title:
        return "повторите базовые конструкции Python и решите несколько коротких задач"
    if "структур" in title or "данн" in title:
        return "повторите списки, словари и операции с основными структурами данных"
    if "ооп" in title or "класс" in title:
        return "повторите классы, методы и работу со свойствами объекта"
    if "алгоритм" in title or "сложност" in title:
        return "разберите примеры алгоритмов на простых задачах без подсказок"
    return "повторите ключевые понятия темы и решите 2-3 короткие задачи"


def _fallback_summary_recommendation(
    topic_results: list[dict],
    trust_score: float | None = None,
    trust_mode: str | None = None,
) -> str:
    if not topic_results:
        return "Пока недостаточно результатов для точной рекомендации. Пройдите тест по одной теме, чтобы система увидела текущий уровень."

    ordered = sorted(topic_results, key=lambda item: item["score_pct"])
    weakest = ordered[0]
    second = ordered[1] if len(ordered) > 1 else None
    weak_items = [item for item in ordered if item["score_pct"] < 50]
    avg_score = round(sum(item["score_pct"] for item in topic_results) / len(topic_results), 1)

    if weak_items:
        priorities = weak_items[:2]
        priority_text = " и ".join(f"«{item['topic_title']}»" for item in priorities)
        actions = [_topic_action(item["topic_title"]) for item in priorities]
        if len(actions) == 1:
            actions.append("пройти тест еще раз в этот же день")
        recommendation = (
            f"Главный учебный приоритет — {priority_text}: средний результат по темам {avg_score}%, и сейчас есть заметные пробелы.\n"
            f"Сначала стоит сосредоточиться на самом слабом месте: {actions[0]}.\n"
            f"Затем нужно {actions[1]}.\n"
            "После короткой практики повторите тест и проверьте, какие ошибки остались.\n"
            "Если результат сегодня станет хотя бы на 10 пунктов выше, можно переходить к следующей теме."
        )
        return _apply_summary_trust_style(recommendation, trust_score, trust_mode)

    if weakest["score_pct"] < 70:
        recommendation = (
            f"В целом база уже есть: средний результат по темам {avg_score}%, но тема «{weakest['topic_title']}» все еще требует закрепления.\n"
            f"Сегодня стоит {_topic_action(weakest['topic_title'])}.\n"
            "После этого выполните тест и посмотрите, стали ли ошибки повторяться реже.\n"
            "Цель на ближайший шаг — выйти минимум на 70% и сохранить темп без перегрузки."
        )
        return _apply_summary_trust_style(recommendation, trust_score, trust_mode)

    next_topic = second or weakest
    recommendation = (
        f"Результаты выглядят устойчиво: средний показатель по темам {avg_score}%.\n"
        f"Сегодня лучше не начинать все заново, а точечно закрепить тему «{next_topic['topic_title']}».\n"
        "Решите несколько задач чуть выше текущего уровня и отметьте, где появляются затруднения.\n"
        "Если в задачах не возникнет ошибок, переходите к следующему материалу."
    )
    return _apply_summary_trust_style(recommendation, trust_score, trust_mode)


def generate_recommendation(
    student_name: str,
    topic_title: str,
    score_pct: float,
    total_answers: int,
    correct_answers: int,
) -> str:
    """Return a short recommendation in a stable student-facing format."""
    if not config.AI_ENABLED:
        return _fallback_recommendation(topic_title, score_pct)

    try:
        prompt = (
            "Сформируй рекомендацию для студента строго по шаблону ниже.\n"
            "Нельзя использовать Markdown: никаких **, #, списков через дефис, заголовков Markdown.\n"
            "Нельзя обращаться к студенту по имени, писать 'ребята', 'дружище', 'дорогой студент'.\n"
            "Нельзя писать длинные абзацы, общие фразы и канцелярит.\n"
            "Пиши спокойно, на русском языке, на Вы.\n"
            "Каждый пункт действия должен быть конкретным и проверяемым.\n\n"
            "Данные:\n"
            f"Тема: {topic_title}\n"
            f"Результат: {score_pct}% ({correct_answers} из {total_answers})\n\n"
            "Верни ровно такой формат, без дополнительных строк до или после:\n"
            f"Тема: {topic_title}\n"
            f"Результат: {score_pct}%. [одно короткое предложение о текущей ситуации]\n"
            "Сегодня:\n"
            "1. [первое конкретное действие]\n"
            "2. [второе конкретное действие]\n"
            "3. [третье конкретное действие]\n"
            "После этого: [как проверить прогресс]"
        )
        text = _chat([
            {
                "role": "system",
                "content": (
                    "Ты педагогический ассистент в LMS. Твоя задача - выдавать только "
                    "короткие практические рекомендации в заданном формате. "
                    "Строго соблюдай шаблон и не добавляй Markdown."
                ),
            },
            {"role": "user", "content": prompt},
        ], temperature=0.2, max_tokens=260)
        return _normalize_recommendation(text, topic_title, score_pct)
    except Exception as exc:
        log.warning("AI recommendation failed, using fallback: %s", exc)
        return _fallback_recommendation(topic_title, score_pct)


def _normalize_recommendation(text: str, topic_title: str, score_pct: float) -> str:
    """Clean model output so recommendations stay readable in the UI."""
    cleaned = text.strip()
    cleaned = re.sub(r"[*#`_]+", "", cleaned)
    cleaned = re.sub(r"\b(Ребята|ребята|Дружище|дружище|Дорогой студент|дорогой студент)[,! ]*", "", cleaned)
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned)

    required = ("Тема:", "Результат:", "Сегодня:", "1.", "2.", "3.", "После этого:")
    if not all(part in cleaned for part in required):
        return _fallback_recommendation(topic_title, score_pct)

    lines = [line.strip() for line in cleaned.splitlines() if line.strip()]
    return "\n".join(lines[:7])


def _fallback_recommendation(topic_title: str, score_pct: float) -> str:
    if score_pct < 30:
        situation = "Материал пока усвоен слабо, поэтому лучше вернуться к основе темы."
        actions = [
            f"Повторите краткую теорию по теме «{topic_title}" + "»." ,
            "Разберите 2-3 простых примера из учебного материала.",
            "Решите несколько коротких задач без подсказок.",
        ]
        check = "повторите тест и сравните результат с текущим."
    elif score_pct < 50:
        situation = "Есть отдельные пробелы, которые мешают уверенно решать задания."
        actions = [
            "Пересмотрите вопросы, в которых были ошибки.",
            f"Повторите ключевые определения и примеры по теме «{topic_title}" + "»." ,
            "Решите 3 похожие задачи и отметьте, где возникают затруднения.",
        ]
        check = "пройдите тест повторно и постарайтесь набрать не ниже 60%."
    else:
        situation = "База уже есть, сейчас важно закрепить результат практикой."
        actions = [
            f"Повторите основные понятия темы «{topic_title}" + "»." ,
            "Решите 2 задачи среднего уровня без подсказок.",
            "Запишите ошибки, если они повторяются в похожих заданиях.",
        ]
        check = "повторите тест и переходите к более сложным заданиям."

    return (
        f"Тема: {topic_title}\n"
        f"Результат: {score_pct}%. {situation}\n"
        "Сегодня:\n"
        f"1. {actions[0]}\n"
        f"2. {actions[1]}\n"
        f"3. {actions[2]}\n"
        f"После этого: {check}"
    )

# ===================================================================
#  1b. Project/process recommendations
# ===================================================================

def generate_project_recommendation(
    student_name: str,
    project_title: str,
    deadline_text: str,
    task_summary: str,
    trust_score: float,
    sri: float,
    team_trust: float | None,
    role: str,
    suggested_action: str,
) -> str:
    """Return an AI-generated project/process recommendation."""
    if not config.AI_ENABLED:
        return _fallback_project_recommendation(
            student_name=student_name,
            project_title=project_title,
            deadline_text=deadline_text,
            task_summary=task_summary,
            trust_score=trust_score,
            sri=sri,
            team_trust=team_trust,
            role=role,
            suggested_action=suggested_action,
        )

    try:
        team_trust_text = "нет данных" if team_trust is None else f"{team_trust:.1f}"
        prompt = (
            f"Сформируй краткую проектную рекомендацию для студента на русском языке.\n"
            f"Студент: {student_name}\n"
            f"Роль в проекте: {role}\n"
            f"Проект: {project_title}\n"
            f"Дедлайн: {deadline_text}\n"
            f"Задачи студента: {task_summary}\n"
            f"Trust Score студента: {trust_score:.1f}\n"
            f"SRI студента: {sri:.1f}\n"
            f"Командный Trust Score: {team_trust_text}\n"
            f"Рекомендуемое действие: {suggested_action}\n\n"
            f"Учти правила: при низком Trust Score рекомендация должна быть объясняющей "
            f"и не должна звучать как автоматическое действие системы; при низком SRI "
            f"дай более конкретный первый шаг; если дедлайн близко, подчеркни срочность. "
            f"Ответ 2-4 предложения, без markdown."
        )
        return _chat([
            {"role": "system", "content": "Ты — педагогический ассистент для командной проектной работы. Отвечай конкретно и бережно."},
            {"role": "user", "content": prompt},
        ], temperature=0.6, max_tokens=450)
    except Exception as exc:
        log.warning("AI project recommendation failed, using fallback: %s", exc)
        return _fallback_project_recommendation(
            student_name=student_name,
            project_title=project_title,
            deadline_text=deadline_text,
            task_summary=task_summary,
            trust_score=trust_score,
            sri=sri,
            team_trust=team_trust,
            role=role,
            suggested_action=suggested_action,
        )


def _fallback_project_recommendation(
    student_name: str,
    project_title: str,
    deadline_text: str,
    task_summary: str,
    trust_score: float,
    sri: float,
    team_trust: float | None,
    role: str,
    suggested_action: str,
) -> str:
    trust_note = (
        "система только информирует и ждёт подтверждения"
        if trust_score <= 33 else
        "желательно вручную подтвердить следующий шаг"
        if trust_score <= 66 else
        "можно действовать более автономно"
    )
    sri_note = (
        "разбейте работу на короткие шаги"
        if sri <= 25 else
        "начните с одного конкретного шага"
        if sri <= 50 else
        "проверьте план и финальную готовность"
    )
    team_note = (
        f" Командный Trust Score: {team_trust:.1f}."
        if team_trust is not None else ""
    )
    return (
        f"{student_name}, проект «{project_title}»: {deadline_text}, {task_summary}. "
        f"С учётом роли «{role}», Trust Score {trust_score:.1f} и SRI {sri:.1f}: "
        f"{sri_note}; {suggested_action}. {trust_note}.{team_note}"
    )


# ===================================================================
#  1c. AI wording for automatic reminders
# ===================================================================

def generate_adaptive_reminder_text(
    *,
    student_name: str,
    risk_type: str,
    risk_score: int,
    severity: str,
    base_message: str,
    trust_score: float,
    sri: float,
    trust_mode: str | None = None,
    project_title: str | None = None,
    task_title: str | None = None,
    topic_title: str | None = None,
    role: str | None = None,
    days_left: int | None = None,
    team_trust: float | None = None,
) -> str:
    """Personalise a rule-triggered reminder while keeping rule logic authoritative."""
    if not config.AI_ENABLED:
        return base_message

    try:
        context = [
            f"Студент: {student_name}",
            f"Тип риска: {risk_type}",
            f"Оценка риска: {risk_score}/100",
            f"Важность: {severity}",
            f"Trust Score: {trust_score:.1f}",
            f"SRI: {sri:.1f}",
            f"Режим доверия: {trust_mode or 'не задан'}",
            f"Базовое сообщение системы: {base_message}",
        ]
        if project_title:
            context.append(f"Проект: {project_title}")
        if task_title:
            context.append(f"Задача: {task_title}")
        if topic_title:
            context.append(f"Тема: {topic_title}")
        if role:
            context.append(f"Роль в проекте: {role}")
        if days_left is not None:
            context.append(f"Дней до дедлайна: {days_left}")
        if team_trust is not None:
            context.append(f"Командный Trust Score: {team_trust:.1f}")

        prompt = (
            "Система уже решила, что студенту нужно показать напоминание. "
            "Не меняй сам факт риска и не выдумывай новые данные. "
            "Переформулируй напоминание человеческим языком для LMS.\n\n"
            "Правила:\n"
            "- 2-4 коротких предложения;\n"
            "- без Markdown, списков, звездочек и заголовков;\n"
            "- не обращайся по имени;\n"
            "- сначала коротко объясни, почему система это советует;\n"
            "- затем дай один конкретный следующий шаг;\n"
            "- при низком Trust Score звучать объясняюще, не приказом;\n"
            "- при низком SRI дать максимально простой первый шаг;\n"
            "- при danger подчеркнуть срочность спокойно, без паники.\n\n"
            + "\n".join(context)
        )
        text = _chat([
            {
                "role": "system",
                "content": (
                    "Ты педагогический ассистент LMS. Твоя задача - делать автоматические "
                    "напоминания понятными, короткими и привязанными к уже найденному риску."
                ),
            },
            {"role": "user", "content": prompt},
        ], temperature=0.45, max_tokens=260)
        return _normalize_adaptive_reminder_text(text, base_message)
    except Exception as exc:
        log.warning("AI adaptive reminder wording failed, using fallback: %s", exc)
        return base_message


def _normalize_adaptive_reminder_text(text: str, fallback: str) -> str:
    cleaned = text.strip()
    cleaned = re.sub(r"[*#`_]+", "", cleaned)
    cleaned = re.sub(r"\b(Ребята|ребята|Дружище|дружище|Дорогой студент|дорогой студент)[,! ]*", "", cleaned)
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned)
    lines = [line.strip(" -\t") for line in cleaned.splitlines() if line.strip()]
    cleaned = " ".join(lines)
    if len(cleaned) < 60:
        return fallback
    sentences = re.split(r"(?<=[.!?])\s+", cleaned)
    return " ".join(sentences[:4])


# ===================================================================
#  2. AI question generation
# ===================================================================

def generate_questions(
    topic_title: str,
    topic_description: str,
    count: int = 3,
    difficulty: int = 1,
) -> list[dict[str, Any]]:
    """Generate quiz questions for a topic. Returns list of dicts with keys:
    text, option_a, option_b, option_c, option_d, correct_answer, explanation.
    """
    if not config.AI_ENABLED:
        return _fallback_questions(topic_title, count)

    diff_label = {1: "простой", 2: "средний", 3: "сложный"}.get(difficulty, "средний")

    try:
        prompt = (
            f"Сгенерируй {count} тестовых вопросов по теме «{topic_title}».\n"
            f"Описание темы: {topic_description}\n"
            f"Уровень сложности: {diff_label}.\n\n"
            f"Каждый вопрос должен иметь 4 варианта ответа (A, B, C, D), "
            f"один правильный ответ и краткое пояснение.\n\n"
            f"Ответ верни строго в формате JSON — массив объектов:\n"
            f'[{{"text": "...", "option_a": "...", "option_b": "...", '
            f'"option_c": "...", "option_d": "...", '
            f'"correct_answer": "A", "explanation": "..."}}]\n'
            f"Без markdown-обёрток, только чистый JSON."
        )

        raw = _chat([
            {"role": "system", "content": "Ты — генератор учебных тестов. Отвечай только JSON."},
            {"role": "user", "content": prompt},
        ], temperature=0.8, max_tokens=2000, output_mode="json")

        # Strip possible markdown fences
        raw = raw.strip()
        if raw.startswith("```"):
            raw = raw.split("\n", 1)[1] if "\n" in raw else raw[3:]
        if raw.endswith("```"):
            raw = raw[:-3]
        raw = raw.strip()

        questions = json.loads(raw)
        # Validate structure
        validated = []
        for q in questions:
            validated.append({
                "text": str(q.get("text", "")),
                "option_a": str(q.get("option_a", "")),
                "option_b": str(q.get("option_b", "")),
                "option_c": str(q.get("option_c", "")),
                "option_d": str(q.get("option_d", "")),
                "correct_answer": str(q.get("correct_answer", "A")).upper()[:1],
                "explanation": str(q.get("explanation", "")),
            })
        return validated

    except Exception as exc:
        log.warning("AI question generation failed, using fallback: %s", exc)
        return _fallback_questions(topic_title, count)


def _fallback_questions(topic_title: str, count: int) -> list[dict]:
    """Placeholder questions when AI is unavailable."""
    results = []
    for i in range(1, count + 1):
        results.append({
            "text": f"Вопрос {i} по теме «{topic_title}» (сгенерируйте вручную или подключите AI API)",
            "option_a": "Вариант A",
            "option_b": "Вариант B",
            "option_c": "Вариант C",
            "option_d": "Вариант D",
            "correct_answer": "A",
            "explanation": "Требуется API-ключ для автоматической генерации вопросов.",
        })
    return results


# ===================================================================
#  3. Error pattern analysis (smart adaptation)
# ===================================================================

def analyze_error_patterns(
    student_name: str,
    topic_results: list[dict],
) -> dict[str, Any]:
    """Analyse student error patterns across topics.

    *topic_results* is a list of dicts:
        {"topic_title": str, "total": int, "correct": int, "pct": float}

    Returns {"summary": str, "weak_areas": [str], "suggested_difficulty": int}.
    """
    if not config.AI_ENABLED:
        return _fallback_analysis(topic_results)

    try:
        topics_text = "\n".join(
            f"- {t['topic_title']}: {t['pct']}% ({t['correct']}/{t['total']})"
            for t in topic_results
        )
        prompt = (
            f"Студент «{student_name}» имеет следующие результаты:\n"
            f"{topics_text}\n\n"
            f"Проанализируй паттерн ошибок. Определи слабые области и предложи "
            f"уровень сложности (1=простой, 2=средний, 3=сложный).\n\n"
            f"Ответь строго в JSON:\n"
            f'{{"summary": "...", "weak_areas": ["..."], "suggested_difficulty": 1}}'
        )

        raw = _chat([
            {"role": "system", "content": "Ты — аналитик учебных данных. Отвечай JSON."},
            {"role": "user", "content": prompt},
        ], temperature=0.5, max_tokens=500, output_mode="json")

        raw = raw.strip()
        if raw.startswith("```"):
            raw = raw.split("\n", 1)[1] if "\n" in raw else raw[3:]
        if raw.endswith("```"):
            raw = raw[:-3]

        return json.loads(raw.strip())

    except Exception as exc:
        log.warning("AI error analysis failed, using fallback: %s", exc)
        return _fallback_analysis(topic_results)


def _fallback_analysis(topic_results: list[dict]) -> dict:
    weak = [t["topic_title"] for t in topic_results if t["pct"] < 50]
    avg = sum(t["pct"] for t in topic_results) / len(topic_results) if topic_results else 0
    if avg < 30:
        diff = 1
    elif avg < 60:
        diff = 1
    else:
        diff = 2
    return {
        "summary": f"Средний балл: {round(avg, 1)}%. Слабые темы: {', '.join(weak) or 'не выявлены'}.",
        "weak_areas": weak,
        "suggested_difficulty": diff,
    }


# ===================================================================
#  4. Chat assistant
# ===================================================================

def chat_answer(
    student_question: str,
    topic_title: str | None = None,
    conversation_history: list[dict] | None = None,
) -> str:
    """Answer a student question about a learning topic."""
    if not config.AI_ENABLED:
        return _fallback_chat(student_question, topic_title)

    try:
        system_msg = (
            "Ты — ИИ-помощник в системе дистанционного обучения. "
            "Отвечай на вопросы студентов кратко и понятно, на русском языке. "
            "Используй примеры, если это уместно. "
            "Не давай прямых ответов на тестовые вопросы — объясняй концепции."
        )
        if topic_title:
            system_msg += f" Текущая тема: «{topic_title}»."

        messages = [{"role": "system", "content": system_msg}]

        if conversation_history:
            for msg in conversation_history[-10:]:  # Keep last 10 messages for context
                messages.append({"role": msg["role"], "content": msg["content"]})

        messages.append({"role": "user", "content": student_question})

        return _chat(messages, temperature=0.7, max_tokens=800)

    except Exception as exc:
        log.warning("AI chat failed, using fallback: %s", exc)
        return _fallback_chat(student_question, topic_title)


def _fallback_chat(question: str, topic_title: str | None) -> str:
    topic_part = f" по теме «{topic_title}»" if topic_title else ""
    return (
        f"Для ответа на вопрос{topic_part} требуется подключение к AI API. "
        f"Задайте переменную окружения OPENAI_API_KEY и перезапустите приложение. "
        f"А пока обратитесь к материалам курса или преподавателю."
    )
