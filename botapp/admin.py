import logging
import random
import asyncio
from datetime import datetime
from telegram import Update
from telegram.ext import ContextTypes
from telegram.error import RetryAfter, Forbidden, BadRequest, TimedOut
from . import storage, config

logger = logging.getLogger(__name__)


def _display_name(user):
    full_name = user.get("full_name")
    if full_name:
        return " ".join(str(full_name).split())
    return " ".join(
        part for part in (user.get("first_name"), user.get("last_name")) if part
    ) or "Имя не указано"


async def _require_admin(update: Update):
    message = update.effective_message
    if message is None:
        return False

    user = update.effective_user
    if not config.ADMIN_IDS:
        await message.reply_text(
            "Команды администратора отключены: задайте ADMIN_IDS в настройках бота."
        )
        return False
    if user is None or user.id not in config.ADMIN_IDS:
        await message.reply_text("Эта команда доступна только администраторам.")
        return False
    chat = update.effective_chat
    if chat is None or chat.type != "private":
        await message.reply_text(
            "Используйте команды администратора в личном чате с ботом."
        )
        return False
    return True


async def _reply_in_chunks(message, text):
    limit = 3500
    for start in range(0, len(text), limit):
        await message.reply_text(text[start : start + limit])


def _has_distribution(users, assignments):
    return bool(assignments) or any(
        isinstance(user, dict) and user.get("assigned")
        for user in users.values()
    )


async def distribute(context: ContextTypes.DEFAULT_TYPE):
    """
    Выполняет распределение тайного санты и рассылает сообщения.
    Вызывается job_queue или вручную через distribute_command.
    """
    app = context.application
    users = storage.load_users()
    ids = list(users.keys())
    if len(ids) < 2:
        logger.info("Недостаточно участников для распределения.")
        return {}

    giver_ids = ids[:]
    recipient_ids = giver_ids[:]

    # Попытка случайного распределения без совпадений свои→свои
    success = False
    for _ in range(1000):
        random.shuffle(recipient_ids)
        if all(giver_ids[i] != recipient_ids[i] for i in range(len(giver_ids))):
            success = True
            break

    # Если 1000 попыток не помогли — циклический сдвиг (гарантированный вариант)
    if not success:
        recipient_ids = giver_ids[1:] + giver_ids[:1]

    assignments = {g: r for g, r in zip(giver_ids, recipient_ids)}
    storage.save_assignments(assignments)

    # Обновить users.json (очистить старые и записать новые назначения)
    try:
        users = storage.load_users()
        now_iso = datetime.utcnow().isoformat()

        for uid in list(users.keys()):
            users[uid].pop("assigned", None)

        for giver, recv in assignments.items():
            if giver in users and recv in users:
                receiver = users[recv]
                users[giver]["assigned"] = {
                    "tg_id": int(recv),
                    "username": receiver.get("username"),
                    "full_name": receiver.get("full_name")
                    or f"{receiver.get('first_name','')} {receiver.get('last_name','')}",
                    "group": receiver.get("group"),
                    "room": receiver.get("room"),
                    "wishes": receiver.get("wishes"),
                    "assigned_at": now_iso,
                }
        storage.save_users(users)
    except Exception:
        logger.exception("Ошибка при обновлении users.json с назначениями:")

    # Рассылка уведомлений
    for giver, recv in assignments.items():
        receiver = users.get(recv)
        if not receiver:
            logger.warning("Receiver %s not found for giver %s", recv, giver)
            continue

        text = (
            "Добрый день! И он действительно добрый, потому что сегодня мы провели жеребьёвку, по итогам которой вам достался подопечный ☃️: {name}\n\n"
            "Вот информация о вашем подопечном:\n"
            "Телеграм: @{username}\n"
            "Группа: {group}\n"
            "Комната: {room}\n"
            "Пожелания: {wishes}"
            "\n\nВажно:\n"

            "🧚 • напоминаю, что рекомендованный диапазон стоимости подарков – 500-1000 рублей\n"
            "👯‍♀ • обмен подарками произойдет в рамках новогоднего ЧГК 20-го декабря!\n"

            "Если возникнут вопросы по проведению или по подарку, смело пишите организаторам: @FloodyMary"            
        ).format(
            name=receiver.get("full_name") or
                 f"{receiver.get('first_name', '')} {receiver.get('last_name', '')}",
            username=receiver.get("username") or "-",
            group=receiver.get("group") or "-",
            room=receiver.get("room") or "-",
            wishes=receiver.get("wishes") or "не указаны",
        )

        attempt = 0
        delay = config.SEND_DELAY

        while attempt <= config.MAX_SEND_RETRIES:
            try:
                await app.bot.send_message(chat_id=int(giver), text=text)
                break

            except RetryAfter as e:
                wait = int(getattr(e, "retry_after", 1))
                logger.warning("RetryAfter for %s: sleeping %s seconds", giver, wait)
                await asyncio.sleep(wait)
                attempt += 1
                delay *= config.RETRY_BACKOFF

            except Forbidden:
                logger.info("Cannot send to %s: Forbidden (bot blocked?)", giver)
                break

            except (TimedOut, BadRequest) as e:
                logger.warning("Temporary error sending to %s: %s (attempt %s)", giver, e, attempt)
                attempt += 1
                await asyncio.sleep(delay)
                delay *= config.RETRY_BACKOFF

            except Exception:
                logger.exception("Unexpected error sending to %s:", giver)
                attempt += 1
                await asyncio.sleep(delay)
                delay *= config.RETRY_BACKOFF

    return assignments


async def users_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await _require_admin(update):
        return

    message = update.effective_message
    if message is None:
        return

    users = storage.load_users()
    if not users:
        await message.reply_text("Зарегистрированных участников пока нет.")
        return

    assignments = storage.load_assignments()
    distributed = _has_distribution(users, assignments)
    if distributed:
        lines = ["Участники и распределение (кто кому дарит):"]
    else:
        lines = ["Зарегистрированные участники:"]

    for user_id, user in sorted(users.items(), key=lambda item: _display_name(item[1]).casefold()):
        name = _display_name(user)
        if not distributed:
            lines.append(f"{name} — ID: {user_id}")
            continue

        recipient_id = assignments.get(user_id)
        if recipient_id is None:
            lines.append(f"{name} (ID: {user_id}) — назначение не найдено")
            continue

        recipient_id = str(recipient_id)
        recipient = users.get(recipient_id)
        recipient_name = _display_name(recipient) if recipient else "не найден"
        lines.append(
            f"{name} (ID: {user_id}) дарит → "
            f"{recipient_name} (ID: {recipient_id})"
        )

    await _reply_in_chunks(message, "\n".join(lines))


async def delete_user_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await _require_admin(update):
        return

    message = update.effective_message
    if message is None:
        return

    if len(context.args) != 1 or not context.args[0].isdigit():
        await message.reply_text("Использование: /del_user <telegram_id>")
        return

    users = storage.load_users()
    assignments = storage.load_assignments()
    if _has_distribution(users, assignments):
        await message.reply_text(
            "Удаление доступно только до распределения. "
            "После распределения нужно заново согласовать жеребьёвку."
        )
        return

    user_id = str(int(context.args[0]))
    if user_id not in users:
        await message.reply_text(f"Участник с ID {user_id} не найден.")
        return

    removed_user = users.pop(user_id)
    storage.save_users(users)
    logger.info(
        "Admin %s deleted participant %s",
        update.effective_user.id,
        user_id,
    )
    await message.reply_text(
        f"Участник {_display_name(removed_user)} (ID: {user_id}) удалён."
    )


async def distribute_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """
    Обёртка для запуска распределения вручную через команду /distribute_now
    (так как distribute(context) принимает только один аргумент).
    """
    if not await _require_admin(update):
        return

    message = update.effective_message
    if message is None:
        return

    await distribute(context)
    await message.reply_text("Распределение выполнено вручную.")
