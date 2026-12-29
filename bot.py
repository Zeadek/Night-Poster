import argparse
import asyncio
import datetime
import json
import logging
import os
import random
from pathlib import Path
from zoneinfo import ZoneInfo

from dotenv import load_dotenv
from telegram.error import TelegramError
from telegram.ext import Application, ContextTypes

BASE_DIR = Path(__file__).resolve().parent
POSTS_FILE = BASE_DIR / "posts.json"

logging.basicConfig(
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    level=logging.INFO,
)
logger = logging.getLogger("night_poster")

_last_post: str | None = None


def load_posts() -> list[tuple[str, float]]:
    """Load non-empty post texts and their weights from posts.json."""
    if not POSTS_FILE.exists():
        raise FileNotFoundError(f"Файл с постами не найден: {POSTS_FILE}")

    with POSTS_FILE.open("r", encoding="utf-8") as f:
        data = json.load(f)

    if not isinstance(data, list):
        raise ValueError("posts.json должен содержать JSON-массив.")

    posts: list[tuple[str, float]] = []
    for item in data:
        if isinstance(item, dict):
            text = str(item.get("text", "")).strip()
            weight = float(item.get("weight", 1.0))
        else:
            text = str(item).strip()
            weight = 1.0

        if text and weight > 0:
            posts.append((text, weight))

    if not posts:
        raise ValueError("В posts.json нет ни одного непустого поста с весом > 0.")
    return posts


def pick_random_post() -> str:
    """Pick a random post using weights, avoiding immediate repeats when possible."""
    global _last_post
    posts = load_posts()
    if len(posts) > 1 and any(text == _last_post for text, _ in posts):
        candidates = [(text, w) for text, w in posts if text != _last_post]
    else:
        candidates = posts

    texts = [text for text, _ in candidates]
    weights = [w for _, w in candidates]
    chosen = random.choices(texts, weights=weights, k=1)[0]
    _last_post = chosen
    return chosen


async def delete_post_job(context: ContextTypes.DEFAULT_TYPE) -> None:
    """Delete a previously published post."""
    job_data = context.job.data or {}
    chat_id = job_data["chat_id"]
    message_id = job_data["message_id"]

    try:
        await context.bot.delete_message(chat_id=chat_id, message_id=message_id)
        logger.info("Пост (message_id=%s) удалён из чата %s.", message_id, chat_id)
    except TelegramError as exc:
        logger.error(
            "Не удалось удалить пост (message_id=%s) из чата %s: %s",
            message_id,
            chat_id,
            exc,
        )


async def publish_and_schedule_delete(
    context: ContextTypes.DEFAULT_TYPE,
) -> None:
    """Publish a random post and schedule its deletion."""
    job_data = context.job.data or {}
    chat_id = job_data["chat_id"]
    delete_after_seconds = job_data["delete_after_seconds"]

    try:
        text = pick_random_post()
        sent = await context.bot.send_message(
            chat_id=chat_id, text=text, disable_notification=True
        )
        logger.info(
            "Опубликован пост (message_id=%s) в чат %s. Удаление через %s сек.",
            sent.message_id,
            chat_id,
            delete_after_seconds,
        )
    except Exception as exc:
        logger.exception("Ошибка при публикации поста в чат %s: %s", chat_id, exc)
        return

    context.job_queue.run_once(
        delete_post_job,
        when=delete_after_seconds,
        data={"chat_id": chat_id, "message_id": sent.message_id},
        name=f"delete_{sent.message_id}",
    )


async def run_once(
    bot_token: str,
    chat_id: str,
    tz: ZoneInfo,
    post_hour: int,
    post_minute: int,
    delete_after_seconds: int,
) -> None:
    """Wait until target time (if within 2h before it), post once, wait, and delete."""
    now = datetime.datetime.now(tz)
    target = now.replace(hour=post_hour, minute=post_minute, second=0, microsecond=0)
    if target < now:
        # If we started after target today, check if it's a slight cron delay or tomorrow's window
        next_target = target + datetime.timedelta(days=1)
        if (next_target - now).total_seconds() <= 7200:
            target = next_target

    wait_seconds = (target - now).total_seconds()
    if 0 < wait_seconds <= 7200:
        logger.info(
            "Ожидание %.0f сек до %s (%s)...",
            wait_seconds,
            target.strftime("%H:%M:%S"),
            tz.key,
        )
        await asyncio.sleep(wait_seconds)
    elif wait_seconds > 7200:
        logger.info(
            "До целевого времени больше 2 часов (ручной или внеплановый запуск) — публикация сразу."
        )
    else:
        logger.info(
            "Старт произошёл на %.0f сек позже %s — публикация сразу.",
            abs(wait_seconds),
            target.strftime("%H:%M:%S"),
        )

    app = Application.builder().token(bot_token).build()
    async with app:
        text = pick_random_post()
        sent = await app.bot.send_message(
            chat_id=chat_id, text=text, disable_notification=True
        )
        logger.info(
            "Опубликован пост (message_id=%s) в %s. Удаление через %s сек...",
            sent.message_id,
            chat_id,
            delete_after_seconds,
        )
        await asyncio.sleep(delete_after_seconds)
        try:
            await app.bot.delete_message(chat_id=chat_id, message_id=sent.message_id)
            logger.info("Пост (message_id=%s) успешно удалён.", sent.message_id)
        except TelegramError as exc:
            logger.error(
                "Не удалось удалить пост (message_id=%s): %s", sent.message_id, exc
            )


def main() -> None:
    load_dotenv(BASE_DIR / ".env")

    parser = argparse.ArgumentParser(description="Telegram Night Poster Bot")
    parser.add_argument(
        "--test",
        action="store_true",
        help="Отправить тестовый пост сейчас и удалить через 10 секунд.",
    )
    parser.add_argument(
        "--once",
        action="store_true",
        help="Одноразовый цикл для GitHub Actions / cron: дождаться времени поста, отправить, подождать и удалить.",
    )
    args = parser.parse_args()

    bot_token = os.getenv("BOT_TOKEN", "").strip()
    chat_id = os.getenv("CHAT_ID", "").strip()
    tz_name = os.getenv("TIMEZONE", "Europe/Moscow").strip()
    post_hour = int(os.getenv("POST_HOUR", "3"))
    post_minute = int(os.getenv("POST_MINUTE", "0"))
    delete_after_minutes = int(os.getenv("DELETE_AFTER_MINUTES", "10"))

    if not bot_token or not chat_id:
        raise RuntimeError(
            "Заполните BOT_TOKEN и CHAT_ID в файле .env или переменных окружения."
        )

    tz = ZoneInfo(tz_name)
    delete_after_seconds = delete_after_minutes * 60

    if args.test:
        asyncio.run(run_once(bot_token, chat_id, tz, post_hour, post_minute, 10))
        return

    if args.once:
        asyncio.run(
            run_once(
                bot_token,
                chat_id,
                tz,
                post_hour,
                post_minute,
                delete_after_seconds,
            )
        )
        return

    post_time = datetime.time(hour=post_hour, minute=post_minute, tzinfo=tz)

    app = Application.builder().token(bot_token).build()

    app.job_queue.run_daily(
        publish_and_schedule_delete,
        time=post_time,
        data={
            "chat_id": chat_id,
            "delete_after_seconds": delete_after_seconds,
        },
        name="daily_night_post",
    )

    logger.info(
        "Бот запущен. Ежедневная публикация в %02d:%02d (%s), удаление через %d мин. Чат: %s",
        post_hour,
        post_minute,
        tz_name,
        delete_after_minutes,
        chat_id,
    )
    app.run_polling(drop_pending_updates=True)


if __name__ == "__main__":
    main()
