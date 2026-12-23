#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Telegram-бот «Психологическая опора педагога».

Python 3.11+; python-telegram-bot 22.8.
Хранит только Telegram ID и статус подписки на рассылку. Выборы практик
не сохраняются. Не является медицинским/психотерапевтическим сервисом.
"""

from __future__ import annotations

import asyncio
import html
import logging
import os
import re
import random
import sqlite3
import sys
from pathlib import Path
from typing import Iterable
from urllib.parse import urlparse

from content_catalog import ARTICLES, VIDEOS, EXPERT_ADVICE, ADVICE_SITUATIONS, ADVICE_PAIR_GUIDANCE
from practice_library import MOOD_PRACTICES, BREATHING_PRACTICES, next_variant, get_detailed_steps

from telegram import (
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    ReplyKeyboardMarkup,
    Update,
)
from telegram.constants import ParseMode
from telegram.error import Forbidden, TelegramError
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

APP_DIR = Path(__file__).resolve().parent
DB_PATH = Path(os.getenv("DATABASE_PATH", str(APP_DIR / "data" / "bot.sqlite3")))
WEEK_SECONDS = 7 * 24 * 60 * 60
MAX_MESSAGE_LENGTH = 3900

logging.basicConfig(
    format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
    level=os.getenv("LOG_LEVEL", "INFO").upper(),
)
logger = logging.getLogger("teacher_wellbeing_bot")


def load_local_env() -> None:
    """Минимальная загрузка .env без дополнительной зависимости."""
    env_file = APP_DIR / ".env"
    if not env_file.exists():
        return
    for raw_line in env_file.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip().strip('"').strip("'")
        if key and key not in os.environ:
            os.environ[key] = value


def parse_admin_ids() -> set[int]:
    result: set[int] = set()
    raw = os.getenv("ADMIN_IDS", "")
    for value in raw.split(","):
        value = value.strip()
        if value:
            try:
                result.add(int(value))
            except ValueError:
                logger.warning("Некорректный ADMIN_IDS элемент: %s", value)
    return result


ADMIN_IDS = parse_admin_ids()


# Материалы и экспертные рекомендации вынесены в content_catalog.py.
# Статьи и видео в пользовательском каталоге подобраны на русском языке.

MOODS = {
    "tense": "Напряжение / тревожность",
    "tired": "Усталость / перегрузка",
    "irritated": "Раздражение",
    "scattered": "Трудно сосредоточиться",
    "overwhelmed": "Слишком много задач",
    "uncertain": "Неуверенность / сомнения",
    "unsupported": "Не хватает поддержки",
}

SITUATIONS = {
    "before_class": "Перед занятием",
    "between_classes": "Перерыв между занятиями",
    "after_talk": "После сложного разговора",
    "after_work": "После рабочего дня",
    "quiet_place": "Есть спокойное место и несколько минут",
}

DURATIONS = {
    "short": "1–3 минуты",
    "medium": "Около 5 минут",
    "long": "Около 10 минут",
}


BREATHING_GOALS = {
    "calm": "😌 Успокоиться",
    "reset": "🌿 Прийти в себя",
    "focus": "🎯 Сосредоточиться",
}

BREATHING_IMAGE_MAP = {
    "calm": "calm",
    "reset": "tired",
    "focus": "scattered",
}

BREATHING_IMAGE_CAPTIONS = {
    "calm": "Котик напоминает: можно немного замедлиться",
    "reset": "Небольшая пауза, чтобы вернуться к настоящему моменту",
    "focus": "Спокойный старт для одного следующего дела",
}


# Спокойные иллюстрации для коротких практик. Раздел советов специалистов
# использует собственную неизменённую логику и эти изображения не затрагивает.
PRACTICE_IMAGE_CAPTIONS = {
    "tense": "Тихая пауза у спокойной воды",
    "tired": "Мягкий свет и возможность немного передохнуть",
    "irritated": "Внимание к спокойным деталям вокруг",
    "scattered": "Небольшое пространство для переключения внимания",
    "overwhelmed": "Спокойное место, чтобы разложить задачи по порядку",
    "uncertain": "Шаг за шагом, без необходимости торопиться",
    "unsupported": "Напоминание, что поддержку можно попросить",
}


def practice_image_path(mood: str) -> Path:
    """Возвращает локальный путь к иллюстрации выбранного состояния."""
    filename = f"{mood}.jpg" if mood in MOODS else "calm.jpg"
    path = APP_DIR / "assets" / "practices" / filename
    if not path.is_file():
        logger.warning("Иллюстрация практики не найдена: %s", path)
        path = APP_DIR / "assets" / "practices" / "calm.jpg"
    return path


MAIN_KEYBOARD = ReplyKeyboardMarkup(
    [
        ["🌿 Подобрать практику", "📚 Статьи"],
        ["🎬 Видео и аудио", "🧠 Советы психологов"],
        ["📩 Рассылка", "ℹ️ О проекте"],
    ],
    resize_keyboard=True,
    is_persistent=True,
)


# ------------------------------ База данных ------------------------------

def get_connection() -> sqlite3.Connection:
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(DB_PATH, timeout=30)
    connection.row_factory = sqlite3.Row
    return connection


def init_db() -> None:
    with get_connection() as conn:
        conn.execute(
            """CREATE TABLE IF NOT EXISTS users (
                user_id INTEGER PRIMARY KEY,
                subscribed INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            )"""
        )
        conn.execute(
            """CREATE TABLE IF NOT EXISTS tips (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                author TEXT NOT NULL,
                qualification TEXT NOT NULL,
                source_url TEXT NOT NULL,
                body TEXT NOT NULL,
                created_by INTEGER NOT NULL,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            )"""
        )
        conn.execute(
            """CREATE TABLE IF NOT EXISTS weekly_tip (
                singleton_id INTEGER PRIMARY KEY CHECK (singleton_id = 1),
                author TEXT NOT NULL,
                qualification TEXT NOT NULL,
                source_url TEXT NOT NULL,
                body TEXT NOT NULL,
                active INTEGER NOT NULL DEFAULT 1,
                updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            )"""
        )


def register_user(user_id: int) -> None:
    with get_connection() as conn:
        conn.execute(
            "INSERT OR IGNORE INTO users (user_id) VALUES (?)", (user_id,)
        )
        conn.execute(
            "UPDATE users SET updated_at = CURRENT_TIMESTAMP WHERE user_id = ?",
            (user_id,),
        )


def is_subscribed(user_id: int) -> bool:
    with get_connection() as conn:
        row = conn.execute(
            "SELECT subscribed FROM users WHERE user_id = ?", (user_id,)
        ).fetchone()
    return bool(row and row["subscribed"])


def set_subscription(user_id: int, subscribed: bool) -> None:
    register_user(user_id)
    with get_connection() as conn:
        conn.execute(
            "UPDATE users SET subscribed = ?, updated_at = CURRENT_TIMESTAMP WHERE user_id = ?",
            (1 if subscribed else 0, user_id),
        )


def delete_user(user_id: int) -> None:
    with get_connection() as conn:
        conn.execute("DELETE FROM users WHERE user_id = ?", (user_id,))


def get_subscribers() -> list[int]:
    with get_connection() as conn:
        rows = conn.execute(
            "SELECT user_id FROM users WHERE subscribed = 1"
        ).fetchall()
    return [int(row["user_id"]) for row in rows]


def subscriber_count() -> int:
    with get_connection() as conn:
        row = conn.execute(
            "SELECT COUNT(*) AS n FROM users WHERE subscribed = 1"
        ).fetchone()
    return int(row["n"])


def save_tip(author: str, qualification: str, source_url: str, body: str, admin_id: int) -> None:
    with get_connection() as conn:
        conn.execute(
            "INSERT INTO tips (author, qualification, source_url, body, created_by) VALUES (?, ?, ?, ?, ?)",
            (author, qualification, source_url, body, admin_id),
        )


def recent_tips(limit: int = 5) -> list[sqlite3.Row]:
    with get_connection() as conn:
        return conn.execute(
            "SELECT author, qualification, source_url, body, created_at FROM tips ORDER BY id DESC LIMIT ?",
            (limit,),
        ).fetchall()


def activate_weekly_tip(author: str, qualification: str, source_url: str, body: str) -> None:
    with get_connection() as conn:
        conn.execute(
            """INSERT INTO weekly_tip (singleton_id, author, qualification, source_url, body, active, updated_at)
               VALUES (1, ?, ?, ?, ?, 1, CURRENT_TIMESTAMP)
               ON CONFLICT(singleton_id) DO UPDATE SET
                 author=excluded.author,
                 qualification=excluded.qualification,
                 source_url=excluded.source_url,
                 body=excluded.body,
                 active=1,
                 updated_at=CURRENT_TIMESTAMP""",
            (author, qualification, source_url, body),
        )


def deactivate_weekly_tip() -> None:
    with get_connection() as conn:
        conn.execute("DELETE FROM weekly_tip WHERE singleton_id = 1")


def get_weekly_tip() -> sqlite3.Row | None:
    with get_connection() as conn:
        return conn.execute(
            "SELECT author, qualification, source_url, body FROM weekly_tip WHERE singleton_id=1 AND active=1"
        ).fetchone()


# ---------------------------- Интерфейс меню -----------------------------

def is_admin(user_id: int | None) -> bool:
    # Читаем ADMIN_IDS после загрузки .env, а не при импорте модуля.
    return user_id is not None and user_id in parse_admin_ids()


def main_text() -> str:
    return (
        "<b>Психологическая опора педагога</b>\n\n"
        "Здесь собраны профилактические материалы и короткие практики, "
        "которые можно выбрать под своё состояние и текущую ситуацию.\n\n"
        "Выберите раздел в меню ниже.\n\n"
        "<i>Бот носит информационно-профилактический характер и не заменяет консультацию психолога или медицинского специалиста.</i>"
    )


def catalog_keyboard(items: list[dict[str, str]], kind: str, page: int, page_size: int = 5) -> InlineKeyboardMarkup:
    total_pages = max(1, (len(items) + page_size - 1) // page_size)
    start = page * page_size
    page_items = items[start:start + page_size]
    rows = [[InlineKeyboardButton(item["title"], url=item["url"])] for item in page_items]
    nav = []
    if page > 0:
        nav.append(InlineKeyboardButton("⬅️ Назад", callback_data=f"catalog:{kind}:{page - 1}"))
    if page + 1 < total_pages:
        nav.append(InlineKeyboardButton("Далее ➡️", callback_data=f"catalog:{kind}:{page + 1}"))
    if nav:
        rows.append(nav)
    rows.append([InlineKeyboardButton("⬅️ Главное меню", callback_data="menu:main")])
    return InlineKeyboardMarkup(rows)


async def show_catalog(message, kind: str, page: int = 0, edit: bool = False) -> None:
    if kind == "articles":
        items = ARTICLES
        heading = "📚 Проверенные статьи и руководства"
        page_size = 5
    else:
        items = VIDEOS
        heading = "🎬 Видео и аудиопрактики"
        page_size = 5
    total_pages = max(1, (len(items) + page_size - 1) // page_size)
    page = max(0, min(page, total_pages - 1))
    page_items = items[page * page_size:(page + 1) * page_size]
    lines = [f"<b>{heading}</b>", ""]
    for number, item in enumerate(page_items, start=page * page_size + 1):
        lines.append(f"<b>{number}. {html.escape(item['title'])}</b>")
        lines.append(html.escape(item["description"]))
        lines.append("")
    lines.append(f"<i>Страница {page + 1} из {total_pages}. Все материалы этого каталога представлены на русском языке. Откройте нужную публикацию кнопкой ниже.</i>")
    text = "\n".join(lines).strip()
    keyboard = catalog_keyboard(items, kind, page, page_size)
    if edit:
        await message.edit_text(text, reply_markup=keyboard, parse_mode=ParseMode.HTML, disable_web_page_preview=True)
    else:
        await message.reply_text(text, reply_markup=keyboard, parse_mode=ParseMode.HTML, disable_web_page_preview=True)


async def show_articles(message, edit: bool = False, page: int = 0) -> None:
    await show_catalog(message, "articles", page=page, edit=edit)


async def show_videos(message, edit: bool = False, page: int = 0) -> None:
    await show_catalog(message, "videos", page=page, edit=edit)


def practice_type_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("🧭 Подбор по состоянию и ситуации", callback_data="practice:by_state")],
        [InlineKeyboardButton("🌬 Дыхательные практики", callback_data="breath:menu")],
        [InlineKeyboardButton("⬅️ Главное меню", callback_data="menu:main")],
    ])


def breathing_goal_keyboard() -> InlineKeyboardMarkup:
    rows = [
        [InlineKeyboardButton(label, callback_data=f"breath:goal:{key}")]
        for key, label in BREATHING_GOALS.items()
    ]
    rows.append([InlineKeyboardButton("⬅️ К выбору практик", callback_data="practice:choose")])
    return InlineKeyboardMarkup(rows)


def breathing_duration_keyboard() -> InlineKeyboardMarkup:
    rows = [
        [InlineKeyboardButton(label, callback_data=f"breath:duration:{key}")]
        for key, label in DURATIONS.items()
    ]
    rows.append([InlineKeyboardButton("⬅️ Назад", callback_data="breath:menu")])
    return InlineKeyboardMarkup(rows)


def mood_keyboard() -> InlineKeyboardMarkup:
    rows = [
        [InlineKeyboardButton(label, callback_data=f"mood:{key}")]
        for key, label in MOODS.items()
    ]
    rows.append([InlineKeyboardButton("⬅️ Главное меню", callback_data="menu:main")])
    return InlineKeyboardMarkup(rows)


def situation_keyboard() -> InlineKeyboardMarkup:
    rows = [
        [InlineKeyboardButton(label, callback_data=f"situation:{key}")]
        for key, label in SITUATIONS.items()
    ]
    rows.append([InlineKeyboardButton("⬅️ Назад", callback_data="practice:restart")])
    return InlineKeyboardMarkup(rows)


def duration_keyboard() -> InlineKeyboardMarkup:
    rows = [
        [InlineKeyboardButton(label, callback_data=f"duration:{key}")]
        for key, label in DURATIONS.items()
    ]
    rows.append([InlineKeyboardButton("⬅️ Назад", callback_data="practice:back_situation")])
    return InlineKeyboardMarkup(rows)


def expert_mood_keyboard() -> InlineKeyboardMarkup:
    rows = [[InlineKeyboardButton(label, callback_data=f"expert:mood:{key}")] for key, label in MOODS.items()]
    rows.append([InlineKeyboardButton("📚 Последние публикации специалистов", callback_data="expert:latest")])
    rows.append([InlineKeyboardButton("⬅️ Главное меню", callback_data="menu:main")])
    return InlineKeyboardMarkup(rows)


def expert_situation_keyboard() -> InlineKeyboardMarkup:
    rows = [[InlineKeyboardButton(item["label"], callback_data=f"expert:situation:{key}")] for key, item in ADVICE_SITUATIONS.items()]
    rows.append([InlineKeyboardButton("⬅️ Выбрать другое состояние", callback_data="expert:restart")])
    return InlineKeyboardMarkup(rows)


async def show_expert_advice_menu(message, edit: bool = False) -> None:
    text = (
        "<b>🧠 Советы психологов</b>\n\n"
        "Сначала выберите состояние, которое ближе всего к тому, что вы чувствуете сейчас. "
        "Затем укажите рабочую ситуацию. Для каждой связки подготовлено несколько рекомендаций "
        "разных специалистов: можно листать их по одной, пока варианты не закончатся.\n\n"
        "Каждая карточка содержит краткий пересказ публикации, сведения об авторе и ссылку на первоисточник. "
        "Пересказы не являются дословными цитатами или индивидуальной психологической консультацией."
    )
    if edit:
        await message.edit_text(text, reply_markup=expert_mood_keyboard(), parse_mode=ParseMode.HTML)
    else:
        await message.reply_text(text, reply_markup=expert_mood_keyboard(), parse_mode=ParseMode.HTML)


def next_expert_recommendation(mood: str, situation: str, user_data: dict) -> tuple[dict, int, int]:
    """Выдать следующий совет для точной связки, не повторяя его в текущем цикле."""
    options = EXPERT_ADVICE[mood]
    cycle_key = f"{mood}:{situation}"
    cycles = user_data.setdefault("expert_advice_cycles", {})
    state = cycles.get(cycle_key, {})
    order = state.get("order", [])
    position = state.get("position", 0)
    last_index = state.get("last_index")

    if not order or position >= len(order):
        order = list(range(len(options)))
        random.shuffle(order)
        # Не начинаем новый круг с карточки, показанной последней в прошлом круге.
        if len(order) > 1 and last_index is not None and order[0] == last_index:
            order[0], order[1] = order[1], order[0]
        position = 0

    selected_index = order[position]
    position += 1
    cycles[cycle_key] = {
        "order": order,
        "position": position,
        "last_index": selected_index,
    }
    user_data["expert_advice_cycles"] = cycles
    return options[selected_index], position, len(options)


async def show_expert_advice(message, mood: str, situation: str, user_data: dict) -> None:
    if mood not in EXPERT_ADVICE or situation not in ADVICE_SITUATIONS:
        await show_expert_advice_menu(message, edit=True)
        return

    expert, number, total = next_expert_recommendation(mood, situation, user_data)
    context = ADVICE_SITUATIONS[situation]
    application = ADVICE_PAIR_GUIDANCE[mood][situation]
    body = (
        f"<b>🧠 Рекомендация специалиста · {number} из {total}</b>\n\n"
        f"<b>Ваше состояние:</b> {html.escape(MOODS[mood])}\n"
        f"<b>Ситуация:</b> {html.escape(context['label'])}\n\n"
        f"<b>{html.escape(expert['title'])}</b>\n"
        f"{html.escape(expert['body'])}\n\n"
        f"<b>Как применить в этой ситуации</b>\n{html.escape(application)}\n\n"
        f"<b>Специалист:</b> {html.escape(expert['author'])}\n"
        f"<b>Профессиональная информация:</b> {html.escape(expert['qualification'])}\n\n"
        "<i>Текст карточки — адаптированный пересказ указанной публикации, а не дословная цитата. "
        "Раздел «Как применить в этой ситуации» подготовлен авторами бота как контекстное пояснение. "
        "Материал носит информационный характер, не является диагностикой, лечением или индивидуальной консультацией. "
        "Если состояние долго сохраняется, усиливается или мешает повседневной жизни, стоит обратиться за поддержкой к квалифицированному специалисту.</i>"
    )
    keyboard = InlineKeyboardMarkup([
        [InlineKeyboardButton("🔄 Ещё один совет для этой ситуации", callback_data="expert:next")],
        [InlineKeyboardButton("📖 Открыть первоисточник", url=expert["source"])],
        [InlineKeyboardButton("↩️ Выбрать другое состояние", callback_data="expert:restart")],
        [InlineKeyboardButton("⬅️ Главное меню", callback_data="menu:main")],
    ])
    await message.edit_text(body, parse_mode=ParseMode.HTML, reply_markup=keyboard, disable_web_page_preview=True)

def practice_menu_text() -> str:
    return (
        "<b>🌿 Подбор короткой практики</b>\n\n"
        "Можно подобрать упражнение по состоянию и рабочей ситуации или выбрать одну из дыхательных практик. "
        "Все упражнения короткие, не требуют физической нагрузки и выполняются в комфортном темпе. "
        "Для одного и того же выбора бот предлагает несколько разных способов и не повторяет их, пока варианты не закончатся.\n\n"
        "Порядок вариантов хранится только в памяти текущего запуска бота, не в базе подписчиков."
    )


def breathing_menu_text() -> str:
    return (
        "<b>🌬 Дыхательные практики</b>\n\n"
        "Выберите, чего вам сейчас хочется: немного успокоиться, прийти в себя после напряжённого момента "
        "или собраться с мыслями. Затем укажите удобную продолжительность.\n\n"
        "Для каждой цели подготовлено три разных дыхательных способа. В библиотеке есть диафрагмальное и боковое рёберное "
        "дыхание, мягкий и гудящий выдох, выдох через слегка сомкнутые губы, попеременное дыхание через ноздри, "
        "ровный ритм и способы счёта или мягкого сопровождения дыхательного цикла. "
        "Бот не повторяет выбранный способ, пока не покажет остальные варианты этой цели и длительности.\n\n"
        "Дышите только в комфортном темпе. Не делайте максимальных или частых вдохов, не задерживайте дыхание "
        "и не пытайтесь любой ценой выдержать счёт. Если возникает дискомфорт, прекратите упражнение и вернитесь к обычному дыханию."
    )


def _duration_text(duration: str) -> str:
    if duration == "short":
        return ("<b>Время:</b> 1–3 минуты. Пройдите шаги в спокойном темпе, не задерживаясь надолго на одном пункте. "
                "Если времени мало, выполните первые шаги и перейдите к завершению.")
    if duration == "medium":
        return ("<b>Время:</b> около 5 минут. Выделите примерно полминуты на подготовку, затем последовательно выполните пункты. "
                "На записи или обдумывании можно остановиться немного дольше.")
    if duration == "long":
        return ("<b>Время:</b> около 10 минут. Выполняйте пункты последовательно, делая короткие паузы между ними. "
                "При желании повторите только тот этап, который оказался полезным; не нужно повторять всё упражнение механически.")
    raise ValueError(f"Неизвестная продолжительность: {duration}")


def make_breathing_practice(goal: str, duration: str, user_data) -> str:
    """Выбирает новый дыхательный способ без повторов до исчерпания набора."""
    if goal not in BREATHING_PRACTICES:
        raise ValueError(f"Неизвестная цель дыхательной практики: {goal}")
    practice, number, total = next_variant(
        user_data,
        f"breathing:{goal}:{duration}",
        BREATHING_PRACTICES[goal],
    )
    steps = "\n".join(
        f"{i}. {html.escape(step)}" for i, step in enumerate(get_detailed_steps(practice), 1)
    )
    safety = (
        "<i>Важно: дыхание должно оставаться естественным и комфортным. Не делайте максимально глубоких или частых вдохов, "
        "не задерживайте дыхание и не пытайтесь выдержать счёт через силу. Если появилось головокружение, нехватка воздуха, "
        "тревога или другой дискомфорт, прекратите упражнение и вернитесь к обычному дыханию. Это профилактическая практика, "
        "а не диагностика или лечение.</i>"
    )
    return (
        f"<b>🌬 {html.escape(practice['title'])}</b>\n\n"
        f"{html.escape(practice['summary'])}\n\n"
        f"{steps}\n\n"
        f"{_duration_text(duration)}\n\n"
        f"<i>Вариант {number} из {total} для выбранной цели и времени.</i>\n\n"
        f"{safety}"
    )


def make_practice(mood: str, situation: str, duration: str, user_data) -> str:
    """Подбирает одну из нескольких практик под настроение, ситуацию и время."""
    if mood not in MOOD_PRACTICES or situation not in SITUATIONS:
        raise ValueError("Неизвестное состояние или рабочая ситуация")
    practice, number, total = next_variant(
        user_data,
        f"state:{mood}:{situation}:{duration}",
        MOOD_PRACTICES[mood],
    )
    steps = "\n".join(
        f"{i}. {html.escape(step)}" for i, step in enumerate(get_detailed_steps(practice), 1)
    )

    situation_notes = {
        "before_class": (
            "Перед занятием сосредоточьтесь на самом начале: назовите первую фразу или первое действие, "
            "с которого начнёте. Не нужно заранее прокручивать всё занятие целиком."
        ),
        "between_classes": (
            "В перерыве не заполняйте каждую минуту новой задачей. По возможности отложите предыдущий вопрос, "
            "переведите взгляд вдаль и выберите, что действительно нужно сделать до следующего занятия."
        ),
        "after_talk": (
            "После сложного разговора не обязательно сразу продолжать спор или принимать решение. "
            "Если это уместно, запишите факты отдельно от оценок и вернитесь к обсуждению позже."
        ),
        "after_work": (
            "После рабочего дня запишите один следующий рабочий шаг, к которому вернётесь в рабочее время. "
            "Затем переключитесь на личные дела и не требуйте от себя немедленно решить всё оставшееся."
        ),
        "quiet_place": (
            "Раз у вас есть спокойное место и несколько минут, выполняйте шаги без спешки. "
            "При желании сделайте небольшую паузу между ними."
        ),
    }
    disclaimer = (
        "<i>Это профилактическая практика для самоподдержки, а не диагностика и не лечение. "
        "Пропустите любой шаг, который вам не подходит. При стойком или усиливающемся ухудшении самочувствия "
        "обратитесь к квалифицированному специалисту.</i>"
    )
    return (
        f"<b>🌿 {html.escape(practice['title'])}</b>\n\n"
        f"{html.escape(practice['summary'])}\n\n"
        f"{steps}\n\n"
        f"<b>С учётом ситуации «{html.escape(SITUATIONS[situation])}»</b>\n"
        f"{html.escape(situation_notes[situation])}\n\n"
        f"{_duration_text(duration)}\n\n"
        f"<i>Вариант {number} из {total} для выбранного состояния, ситуации и времени.</i>\n\n"
        f"{disclaimer}"
    )


async def send_breathing_result(query, context: ContextTypes.DEFAULT_TYPE) -> None:
    goal = context.user_data.get("breath_goal")
    duration = context.user_data.get("breath_duration")
    if goal not in BREATHING_GOALS or duration not in DURATIONS:
        await query.edit_message_text(
            "Похоже, выбор был прерван. Начните подбор дыхательной практики заново.",
            reply_markup=breathing_goal_keyboard(),
        )
        return

    result = make_breathing_practice(goal, duration, context.user_data)
    image_key = BREATHING_IMAGE_MAP[goal]
    image_path = practice_image_path(image_key)
    caption = (
        f"{html.escape(BREATHING_IMAGE_CAPTIONS[goal])}\n"
        f"<i>{html.escape(BREATHING_GOALS[goal])} · {html.escape(DURATIONS[duration])}</i>"
    )
    await query.edit_message_text("Иллюстрация и новая дыхательная практика отправлены ниже.")
    try:
        with image_path.open("rb") as photo:
            await query.message.reply_photo(photo=photo, caption=caption, parse_mode=ParseMode.HTML)
    except (OSError, TelegramError) as exc:
        logger.warning("Не удалось отправить иллюстрацию дыхательной практики: %s", exc)
    await query.message.reply_text(
        result,
        parse_mode=ParseMode.HTML,
        reply_markup=InlineKeyboardMarkup([
            [InlineKeyboardButton("🔁 Ещё один способ для этого же выбора", callback_data="breath:again")],
            [InlineKeyboardButton("🎯 Изменить цель или время", callback_data="breath:restart")],
            [InlineKeyboardButton("🧭 Другие практики", callback_data="practice:choose")],
            [InlineKeyboardButton("⬅️ Главное меню", callback_data="menu:main")],
        ]),
        disable_web_page_preview=True,
    )


async def send_standard_practice_result(query, context: ContextTypes.DEFAULT_TYPE) -> None:
    mood = context.user_data.get("practice_mood")
    situation = context.user_data.get("practice_situation")
    duration = context.user_data.get("practice_duration")
    if mood not in MOODS or situation not in SITUATIONS or duration not in DURATIONS:
        await query.edit_message_text(
            "Похоже, выбор был прерван. Начните подбор практики заново.",
            reply_markup=mood_keyboard(),
        )
        return

    result = make_practice(mood, situation, duration, context.user_data)
    image_path = practice_image_path(mood)
    image_caption = (
        f"{html.escape(PRACTICE_IMAGE_CAPTIONS.get(mood, 'Визуальная пауза'))}\n"
        f"<i>{html.escape(MOODS[mood])} · {html.escape(SITUATIONS[situation])}</i>"
    )
    await query.edit_message_text(
        "Иллюстрация и новая инструкция к практике отправлены ниже.",
        parse_mode=ParseMode.HTML,
    )
    try:
        with image_path.open("rb") as photo:
            await query.message.reply_photo(
                photo=photo,
                caption=image_caption,
                parse_mode=ParseMode.HTML,
            )
    except (OSError, TelegramError) as exc:
        logger.warning("Не удалось отправить иллюстрацию практики: %s", exc)
    await query.message.reply_text(
        result,
        parse_mode=ParseMode.HTML,
        reply_markup=InlineKeyboardMarkup([
            [InlineKeyboardButton("🔁 Ещё один способ для этого же выбора", callback_data="practice:again")],
            [InlineKeyboardButton("🔄 Изменить состояние, ситуацию или время", callback_data="practice:choose")],
            [InlineKeyboardButton("⬅️ Главное меню", callback_data="menu:main")],
        ]),
        disable_web_page_preview=True,
    )


# --------------------------- Подписки и рассылка -------------------------
def format_tip(author: str, qualification: str, source_url: str, body: str) -> str:
    return (
        "🧠 <b>Материал специалиста</b>\n\n"
        f"<b>Автор:</b> {html.escape(author)}\n"
        f"<b>Указанная квалификация / организация:</b> {html.escape(qualification)}\n\n"
        f"{html.escape(body)}\n\n"
        f"🔗 <a href=\"{html.escape(source_url, quote=True)}\">Источник материала</a>\n\n"
        "<i>Материал носит информационный характер и не заменяет индивидуальную консультацию.</i>"
    )


async def send_tip_to_subscribers(
    application: Application, author: str, qualification: str, source_url: str, body: str
) -> tuple[int, int]:
    recipients = get_subscribers()
    sent = 0
    failed = 0
    message = format_tip(author, qualification, source_url, body)
    for user_id in recipients:
        try:
            await application.bot.send_message(
                chat_id=user_id,
                text=message,
                parse_mode=ParseMode.HTML,
                disable_web_page_preview=True,
            )
            sent += 1
            await asyncio.sleep(0.04)
        except Forbidden:
            set_subscription(user_id, False)
            failed += 1
        except TelegramError as exc:
            logger.warning("Не удалось отправить рассылку пользователю %s: %s", user_id, exc)
            failed += 1
    return sent, failed


async def weekly_tip_job(context: ContextTypes.DEFAULT_TYPE) -> None:
    tip = get_weekly_tip()
    if not tip:
        return
    sent, failed = await send_tip_to_subscribers(
        context.application,
        tip["author"],
        tip["qualification"],
        tip["source_url"],
        tip["body"],
    )
    logger.info("Еженедельная рассылка: отправлено %s, ошибок %s", sent, failed)


def replace_weekly_job(application: Application) -> None:
    job_queue = application.job_queue
    if job_queue is None:
        logger.error("JobQueue недоступен. Установите пакет с extra [job-queue].")
        return
    for job in job_queue.get_jobs_by_name("weekly_expert_tip"):
        job.schedule_removal()
    if get_weekly_tip():
        job_queue.run_repeating(
            weekly_tip_job,
            interval=WEEK_SECONDS,
            first=WEEK_SECONDS,
            name="weekly_expert_tip",
        )


async def parse_tip_payload(update: Update, context: ContextTypes.DEFAULT_TYPE):
    message = update.effective_message
    if not message or not message.text:
        return None
    parts = message.text.split(maxsplit=1)
    if len(parts) < 2:
        await message.reply_text(
            "Формат команды:\n"
            "/publish_tip Автор | квалификация/организация | https://ссылка-на-источник | текст совета\n\n"
            "Для еженедельной рассылки используйте /schedule_tip с тем же форматом."
        )
        return None
    fields = [part.strip() for part in parts[1].split("|", 3)]
    if len(fields) != 4 or any(not field for field in fields):
        await message.reply_text(
            "Нужно указать все 4 поля через символ |:\n"
            "Автор | квалификация/организация | ссылка | текст"
        )
        return None
    author, qualification, source_url, body = fields
    parsed = urlparse(source_url)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        await message.reply_text("Ссылка на источник должна начинаться с https:// или http://.")
        return None
    if len(body) > 2500:
        await message.reply_text("Текст слишком длинный. Ограничение для одного совета — 2500 символов.")
        return None
    return author, qualification, source_url, body


# -------------------------------- Команды ---------------------------------
async def start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = update.effective_user
    if user:
        register_user(user.id)
    await update.effective_message.reply_text(
        main_text(), reply_markup=MAIN_KEYBOARD, parse_mode=ParseMode.HTML
    )


async def help_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    text = (
        "<b>Команды бота</b>\n"
        "/start — главное меню\n"
        "/help — справка\n"
        "/myid — показать ваш Telegram ID\n"
        "/delete_me — удалить ваш ID и подписку из базы бота\n\n"
        "<b>Команды администратора</b>\n"
        "/publish_tip — разово отправить материал подписчикам\n"
        "/schedule_tip — включить еженедельную рассылку выбранного материала\n"
        "/cancel_schedule — остановить еженедельную рассылку\n"
        "/stats — число активных подписчиков\n\n"
        "Для публикации используйте формат:\n"
        "<code>/publish_tip Автор | квалификация/организация | https://источник | текст</code>"
    )
    await update.effective_message.reply_text(text, parse_mode=ParseMode.HTML)


async def myid_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = update.effective_user
    if not user:
        return
    await update.effective_message.reply_text(
        f"Ваш Telegram ID: <code>{user.id}</code>\n"
        "Для назначения администратором добавьте этот номер в ADMIN_IDS в файле .env, "
        "затем перезапустите бота.",
        parse_mode=ParseMode.HTML,
    )


async def delete_me_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = update.effective_user
    if user:
        delete_user(user.id)
    await update.effective_message.reply_text(
        "Ваш Telegram ID и статус подписки удалены из локальной базы этого бота. "
        "Чтобы снова пользоваться ботом, отправьте /start."
    )


async def publish_tip_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = update.effective_user
    if not user or not is_admin(user.id):
        await update.effective_message.reply_text("Эта команда доступна только администратору бота.")
        return
    parsed = await parse_tip_payload(update, context)
    if not parsed:
        return
    author, qualification, source_url, body = parsed
    save_tip(author, qualification, source_url, body, user.id)
    sent, failed = await send_tip_to_subscribers(
        context.application, author, qualification, source_url, body
    )
    await update.effective_message.reply_text(
        f"Публикация сохранена. Отправлено: {sent}. Не доставлено: {failed}.\n"
        "Перед публикацией администратор должен проверить авторство, квалификацию специалиста и соответствие текста исходному материалу."
    )


async def schedule_tip_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = update.effective_user
    if not user or not is_admin(user.id):
        await update.effective_message.reply_text("Эта команда доступна только администратору бота.")
        return
    parsed = await parse_tip_payload(update, context)
    if not parsed:
        return
    author, qualification, source_url, body = parsed
    activate_weekly_tip(author, qualification, source_url, body)
    replace_weekly_job(context.application)
    await update.effective_message.reply_text(
        "Еженедельная рассылка включена. Выбранный материал будет отправляться подписчикам раз в 7 дней; первая отправка запланирована через 7 дней.\n"
        "Новый /schedule_tip заменит предыдущий материал. Для разовой отправки используйте /publish_tip."
    )


async def cancel_schedule_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = update.effective_user
    if not user or not is_admin(user.id):
        await update.effective_message.reply_text("Эта команда доступна только администратору бота.")
        return
    deactivate_weekly_tip()
    if context.application.job_queue:
        for job in context.application.job_queue.get_jobs_by_name("weekly_expert_tip"):
            job.schedule_removal()
    await update.effective_message.reply_text("Еженедельная рассылка остановлена.")


async def stats_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = update.effective_user
    if not user or not is_admin(user.id):
        await update.effective_message.reply_text("Эта команда доступна только администратору бота.")
        return
    await update.effective_message.reply_text(
        f"Активных подписчиков на рассылку: {subscriber_count()}"
    )


# ------------------------------- Сообщения --------------------------------
async def newsletter_info(message, user_id: int) -> None:
    status = is_subscribed(user_id)
    if status:
        text = "Вы подписаны на рассылку экспертных материалов. Отписаться можно в любой момент."
        rows = [[InlineKeyboardButton("🔕 Отписаться", callback_data="newsletter:off")]]
    else:
        text = (
            "Рассылка добровольная. После подписки бот сможет присылать вам новые материалы "
            "психологов и специалистов, авторство и источник которых проверяет администратор. "
            "Подписку можно отменить в любой момент."
        )
        rows = [[InlineKeyboardButton("📩 Подписаться", callback_data="newsletter:on")]]
    rows.append([InlineKeyboardButton("⬅️ Главное меню", callback_data="menu:main")])
    await message.reply_text(text, reply_markup=InlineKeyboardMarkup(rows))


async def show_recent_tips(message) -> None:
    tips = recent_tips(5)
    if not tips:
        await message.reply_text(
            "Пока нет опубликованных материалов специалистов. Новые проверенные публикации появятся здесь после их добавления администратором.",
            reply_markup=MAIN_KEYBOARD,
        )
        return
    await message.reply_text("<b>🧠 Последние материалы специалистов</b>", parse_mode=ParseMode.HTML)
    for tip in tips:
        await message.reply_text(
            format_tip(tip["author"], tip["qualification"], tip["source_url"], tip["body"]),
            parse_mode=ParseMode.HTML,
            disable_web_page_preview=True,
        )


async def text_router(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    message = update.effective_message
    user = update.effective_user
    if not message or not message.text or not user:
        return
    register_user(user.id)
    text = message.text.strip()

    if text == "🌿 Подобрать практику":
        context.user_data.pop("practice_mood", None)
        context.user_data.pop("practice_situation", None)
        context.user_data.pop("breath_goal", None)
        context.user_data.pop("breath_duration", None)
        context.user_data.pop("practice_duration", None)
        await message.reply_text(practice_menu_text(), reply_markup=practice_type_keyboard(), parse_mode=ParseMode.HTML)
    elif text == "📚 Статьи":
        await show_articles(message)
    elif text == "🎬 Видео и аудио":
        await show_videos(message)
    elif text == "🧠 Советы психологов":
        await show_expert_advice_menu(message)
    elif text == "📩 Рассылка":
        await newsletter_info(message, user.id)
    elif text == "ℹ️ О проекте":
        await message.reply_text(
            "<b>О проекте</b>\n\n"
            "«Психологическая опора педагога» — информационно-профилактический Telegram-бот. "
            "Он помогает находить статьи и видео, выбирать короткие практики самоподдержки "
            "по состоянию и ситуации, а также получать добровольную рассылку экспертных материалов.\n\n"
            "Бот не проводит диагностику, не назначает лечение и не заменяет психологическую или медицинскую помощь. "
            "Выборы практик не записываются; в локальной базе хранятся только Telegram ID и статус подписки.\n\n"
            "Каталог статей и видео содержит русскоязычные материалы научных журналов, вузов, психологических служб и профессиональных организаций. "
            "В разделе советов представлены адаптированные пересказы рекомендаций конкретных психологов с указанием первоисточника.",
            parse_mode=ParseMode.HTML,
            reply_markup=MAIN_KEYBOARD,
        )
    else:
        await message.reply_text("Выберите раздел с помощью кнопок меню ниже.", reply_markup=MAIN_KEYBOARD)


# ----------------------------- Callback-кнопки ----------------------------
async def callback_router(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    if not query:
        return
    await query.answer()
    user = update.effective_user
    if user:
        register_user(user.id)
    data = query.data or ""

    if data == "menu:main":
        context.user_data.pop("practice_mood", None)
        context.user_data.pop("practice_situation", None)
        context.user_data.pop("breath_goal", None)
        await query.message.reply_text(main_text(), reply_markup=MAIN_KEYBOARD, parse_mode=ParseMode.HTML)
    elif data == "practice:choose":
        context.user_data.pop("practice_mood", None)
        context.user_data.pop("practice_situation", None)
        context.user_data.pop("breath_goal", None)
        context.user_data.pop("breath_duration", None)
        context.user_data.pop("practice_duration", None)
        await query.edit_message_text(practice_menu_text(), reply_markup=practice_type_keyboard(), parse_mode=ParseMode.HTML)
    elif data == "practice:by_state":
        context.user_data.pop("practice_mood", None)
        context.user_data.pop("practice_situation", None)
        await query.edit_message_text(
            "<b>Выберите состояние</b>\n\nВ какой момент вам сейчас нужна короткая поддержка?",
            reply_markup=mood_keyboard(),
            parse_mode=ParseMode.HTML,
        )
    elif data == "breath:menu":
        context.user_data.pop("breath_goal", None)
        context.user_data.pop("breath_duration", None)
        await query.edit_message_text(breathing_menu_text(), reply_markup=breathing_goal_keyboard(), parse_mode=ParseMode.HTML)
    elif data == "breath:restart":
        await query.edit_message_text(breathing_menu_text(), reply_markup=breathing_goal_keyboard(), parse_mode=ParseMode.HTML)
    elif data.startswith("breath:goal:"):
        goal = data.split(":", 2)[2]
        if goal not in BREATHING_GOALS:
            return
        context.user_data["breath_goal"] = goal
        context.user_data.pop("breath_duration", None)
        await query.edit_message_text(
            f"Вы выбрали: <b>{html.escape(BREATHING_GOALS[goal])}</b>\n\nСколько времени вам удобно выделить?",
            reply_markup=breathing_duration_keyboard(),
            parse_mode=ParseMode.HTML,
        )
    elif data.startswith("breath:duration:"):
        duration = data.split(":", 2)[2]
        goal = context.user_data.get("breath_goal")
        if duration not in DURATIONS or goal not in BREATHING_GOALS:
            await query.edit_message_text(
                "Похоже, выбор был прерван. Начните заново.",
                reply_markup=breathing_goal_keyboard(),
            )
            return
        context.user_data["breath_duration"] = duration
        await send_breathing_result(query, context)
    elif data == "breath:again":
        await send_breathing_result(query, context)
    elif data == "practice:restart":
        context.user_data.pop("practice_mood", None)
        context.user_data.pop("practice_situation", None)
        await query.edit_message_text(
            "<b>Выберите состояние</b>\n\nВ какой момент вам сейчас нужна короткая поддержка?",
            reply_markup=mood_keyboard(),
            parse_mode=ParseMode.HTML,
        )
    elif data == "practice:back_situation":
        await query.edit_message_text("В какой ситуации нужна поддержка?", reply_markup=situation_keyboard())
    elif data.startswith("mood:"):
        key = data.split(":", 1)[1]
        if key not in MOODS:
            return
        context.user_data["practice_mood"] = key
        context.user_data.pop("practice_situation", None)
        context.user_data.pop("practice_duration", None)
        await query.edit_message_text(
            f"Состояние: <b>{html.escape(MOODS[key])}</b>\n\nВ какой ситуации вы сейчас находитесь?",
            reply_markup=situation_keyboard(),
            parse_mode=ParseMode.HTML,
        )
    elif data.startswith("situation:"):
        key = data.split(":", 1)[1]
        if key not in SITUATIONS:
            return
        context.user_data["practice_situation"] = key
        context.user_data.pop("practice_duration", None)
        await query.edit_message_text(
            f"Ситуация: <b>{html.escape(SITUATIONS[key])}</b>\n\nСколько времени у вас есть?",
            reply_markup=duration_keyboard(),
            parse_mode=ParseMode.HTML,
        )
    elif data.startswith("duration:"):
        key = data.split(":", 1)[1]
        mood = context.user_data.get("practice_mood")
        situation = context.user_data.get("practice_situation")
        if key not in DURATIONS or mood not in MOODS or situation not in SITUATIONS:
            await query.edit_message_text(
                "Похоже, выбор был прерван. Начните подбор практики заново.",
                reply_markup=mood_keyboard(),
            )
            return
        context.user_data["practice_duration"] = key
        await send_standard_practice_result(query, context)
    elif data == "practice:again":
        await send_standard_practice_result(query, context)
    elif data.startswith("catalog:"):
        parts = data.split(":")
        if len(parts) != 3 or parts[1] not in {"articles", "videos"}:
            return
        try:
            page = int(parts[2])
        except ValueError:
            return
        await show_catalog(query.message, parts[1], page=page, edit=True)
    elif data == "expert:restart":
        context.user_data.pop("expert_mood", None)
        context.user_data.pop("expert_situation", None)
        await show_expert_advice_menu(query.message, edit=True)
    elif data == "expert:next":
        mood = context.user_data.get("expert_mood")
        situation = context.user_data.get("expert_situation")
        if mood not in EXPERT_ADVICE or situation not in ADVICE_SITUATIONS:
            await show_expert_advice_menu(query.message, edit=True)
            return
        await show_expert_advice(query.message, mood, situation, context.user_data)
    elif data.startswith("expert:mood:"):
        mood = data.split(":", 2)[2]
        if mood not in EXPERT_ADVICE:
            return
        context.user_data["expert_mood"] = mood
        context.user_data.pop("expert_situation", None)
        await query.edit_message_text(
            f"Состояние: <b>{html.escape(MOODS[mood])}</b>\n\nВ какой ситуации вам сейчас нужна поддержка?",
            reply_markup=expert_situation_keyboard(),
            parse_mode=ParseMode.HTML,
        )
    elif data.startswith("expert:situation:"):
        situation = data.split(":", 2)[2]
        mood = context.user_data.get("expert_mood")
        if situation not in ADVICE_SITUATIONS or mood not in EXPERT_ADVICE:
            await show_expert_advice_menu(query.message, edit=True)
            return
        context.user_data["expert_situation"] = situation
        await show_expert_advice(query.message, mood, situation, context.user_data)
    elif data == "expert:latest":
        await query.message.reply_text("Последние материалы, опубликованные администратором:")
        await show_recent_tips(query.message)
    elif data == "newsletter:on":
        if user:
            set_subscription(user.id, True)
        await query.edit_message_text(
            "Вы подписались на рассылку. Новые материалы будут приходить по мере публикации. "
            "Еженедельная рассылка отправляется только при активной публикации от администратора."
        )
    elif data == "newsletter:off":
        if user:
            set_subscription(user.id, False)
        await query.edit_message_text("Подписка отменена. Вы больше не будете получать рассылку от бота.")
    else:
        await query.message.reply_text("Действие не распознано. Откройте главное меню: /start", reply_markup=MAIN_KEYBOARD)


# ------------------------------- Запуск -----------------------------------
async def post_init(application: Application) -> None:
    commands = [
        ("start", "Открыть главное меню"),
        ("help", "Справка и команды"),
        ("myid", "Показать Telegram ID"),
        ("delete_me", "Удалить мои данные из базы бота"),
    ]
    from telegram import BotCommand
    await application.bot.set_my_commands([BotCommand(command, description) for command, description in commands])
    replace_weekly_job(application)
    logger.info("Бот запущен. База данных: %s", DB_PATH)


async def error_handler(update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
    logger.exception("Ошибка при обработке обновления: %s", context.error)


def main() -> None:
    global DB_PATH
    load_local_env()
    DB_PATH = Path(os.getenv("DATABASE_PATH", str(APP_DIR / "data" / "bot.sqlite3")))
    token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    if not token:
        print(
            "ОШИБКА: не задан TELEGRAM_BOT_TOKEN.\n"
            "Скопируйте .env.example в .env и вставьте токен, полученный у @BotFather.",
            file=sys.stderr,
        )
        raise SystemExit(1)

    init_db()
    application = (
        Application.builder()
        .token(token)
        .post_init(post_init)
        .build()
    )

    application.add_handler(CommandHandler("start", start))
    application.add_handler(CommandHandler("help", help_command))
    application.add_handler(CommandHandler("myid", myid_command))
    application.add_handler(CommandHandler("delete_me", delete_me_command))
    application.add_handler(CommandHandler("publish_tip", publish_tip_command))
    application.add_handler(CommandHandler("schedule_tip", schedule_tip_command))
    application.add_handler(CommandHandler("cancel_schedule", cancel_schedule_command))
    application.add_handler(CommandHandler("stats", stats_command))
    application.add_handler(CallbackQueryHandler(callback_router))
    application.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, text_router))
    application.add_error_handler(error_handler)

    logger.info("Запуск long polling...")
    application.run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    main()
