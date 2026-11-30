from __future__ import annotations
from analytics_options import tracks_telegram
from datetime import datetime
import asyncio

from datetime import date, timedelta
from aiogram import Bot, F, Router
from aiogram.filters import Command
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message, InputMediaPhoto

from states import AddClient, LinkPlan, LinkSheet, WeeklyStatsFlow, BaselineFlow, WeeklyAnalyticsFlow, ClientDocsFlow, ClientTermsFlow, ActFlow, BroadcastFlow, StatsWeekCorrection
from keyboards import admin_menu, client_card_kb, confirm_client_kb, skip_photo_kb
from topics import ensure_topic, topic_log
from documents import generate_contract_pdf, generate_act_pdf, temp_pdf, content_service_text
from billing import period, fmt, latest_completed_period
from posts import POSTS_ALREADY_SENT, send_today_posts
from weekly_workflow import (
    analytics_week_for,
    content_week_for,
    current_content_week,
    parse_week_start,
    period_text,
    send_content_question,
    send_next_monday_task,
)

router = Router()
DB = None
SETTINGS = None
SHEETS = None

def configure(db, settings, sheets):
    global DB, SETTINGS, SHEETS
    DB, SETTINGS, SHEETS = db, settings, sheets


def deps(router: Router):
    return DB, SETTINGS

async def is_admin(user_id: int, router: Router) -> bool:
    return user_id == SETTINGS.admin_id


_content_album_tasks = {}
_content_album_files = {}


def telegram_choice_kb(prefix):
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="Да", callback_data=f"{prefix}:1"),
        InlineKeyboardButton(text="Нет", callback_data=f"{prefix}:0"),
    ]])


async def _ask_track_telegram(message, state):
    await state.set_state(AddClient.track_telegram)
    await message.answer("Отслеживаем результаты в Telegram для этого клиента?",
                         reply_markup=telegram_choice_kb("add_track_telegram"))


@router.callback_query(AddClient.track_telegram, F.data.startswith("add_track_telegram:"))
async def add_track_telegram(callback: CallbackQuery, state: FSMContext):
    if not await is_admin(callback.from_user.id, router): return
    value = callback.data.rsplit(":", 1)[1]
    if value not in {"0", "1"}: return
    await state.update_data(track_telegram=value == "1")
    await state.set_state(AddClient.services)
    await callback.message.answer("Какие услуги оказываем клиенту?\n\nНапишите свободным текстом, например: создание веток; аналитика")
    await callback.answer()


@router.callback_query(F.data.startswith("telegram_settings:"))
async def telegram_settings(callback: CallbackQuery):
    if not await is_admin(callback.from_user.id, router): return
    cid = int(callback.data.split(":")[1])
    client = await DB.get_client(cid)
    if not client:
        await callback.answer("Клиент не найден", show_alert=True); return
    current = "Да" if tracks_telegram(client) else "Нет"
    await callback.message.answer(f"Отслеживаем результаты в Telegram? Сейчас: {current}.",
                                 reply_markup=telegram_choice_kb(f"set_track_telegram:{cid}"))
    await callback.answer()


@router.callback_query(F.data.startswith("set_track_telegram:"))
async def set_track_telegram(callback: CallbackQuery):
    if not await is_admin(callback.from_user.id, router): return
    _, cid, value = callback.data.split(":")
    if value not in {"0", "1"}: return
    client = await DB.get_client(int(cid))
    if not client:
        await callback.answer("Клиент не найден", show_alert=True); return
    await DB.set_track_telegram(int(cid), value == "1")
    client = await DB.get_client(int(cid))
    await callback.message.answer(card_text(client), reply_markup=client_card_kb(client["id"], client["topic_id"], SETTINGS.work_group_id))
    await callback.answer("Настройка сохранена")


async def _state_tracks_telegram(state):
    data = await state.get_data()
    return tracks_telegram(await DB.get_client(data["client_id"]))


async def _telegram_screen_or_finish(message, state, baseline):
    if not await _state_tracks_telegram(state):
        await (_finish_baseline(message, state) if baseline else _finish_weekly(message, state))
        return
    await state.set_state(BaselineFlow.telegram_screen if baseline else WeeklyAnalyticsFlow.telegram_screen)
    await message.answer("Пришлите скрин Telegram или нажмите «Пропустить»:",
                         reply_markup=skip_photo_kb("baseline_skip_tg" if baseline else "weekly_skip_tg"))


async def _finish_content_album(message: Message, state: FSMContext, task_key, callback_data: str):
    await asyncio.sleep(1.5)

    files = list(_content_album_files.pop(task_key, []))
    _content_album_tasks.pop(task_key, None)
    if not files:
        return

    current = await state.get_state()
    expected = (
        BaselineFlow.content_screen.state
        if callback_data == "baseline_content_done"
        else WeeklyAnalyticsFlow.content_screen.state
    )
    if current != expected:
        return

    data = await state.get_data()
    existing = list(data.get("content_file_ids") or [])
    for fid in files:
        if fid not in existing:
            existing.append(fid)

    await state.update_data(content_file_ids=existing, content_file_id=existing)

    await _telegram_screen_or_finish(message, state, callback_data == "baseline_content_done")


async def _store_content_photo(message: Message, state: FSMContext, callback_data: str):
    fid = message.photo[-1].file_id

    if message.media_group_id:
        key = (message.chat.id, str(message.media_group_id), callback_data)
        bucket = _content_album_files.setdefault(key, [])
        if fid not in bucket:
            bucket.append(fid)

        old = _content_album_tasks.get(key)
        if old and not old.done():
            old.cancel()

        _content_album_tasks[key] = asyncio.create_task(
            _finish_content_album(message, state, key, callback_data)
        )
        return

    current = await state.get_state()
    expected = (
        BaselineFlow.content_screen.state
        if callback_data == "baseline_content_done"
        else WeeklyAnalyticsFlow.content_screen.state
    )
    if current != expected:
        return

    await state.update_data(content_file_ids=[fid], content_file_id=[fid])
    await _telegram_screen_or_finish(message, state, callback_data == "baseline_content_done")


def content_screens_done_kb(callback_data: str, no_posts_callback: str):
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="✅ Все лучшие посты загружены", callback_data=callback_data)],
        [InlineKeyboardButton(text="🚫 Постов не было", callback_data=no_posts_callback)],
    ])


def resend_posts_confirm_kb(client_id: int):
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(
            text="🔁 Да, отправить повторно",
            callback_data=f"client_resend_posts:{client_id}",
        )],
        [InlineKeyboardButton(
            text="Отмена",
            callback_data=f"client_resend_cancel:{client_id}",
        )],
    ])


def _means_no_posts(value: str | None) -> bool:
    normalized = " ".join((value or "").strip().lower().replace("ё", "е").split())
    return normalized in {"0", "нет", "не было", "нет постов", "постов не было"}


async def _continue_without_best_posts(
    message: Message,
    state: FSMContext,
    *,
    baseline: bool,
) -> None:
    await state.update_data(content_file_ids=[], content_file_id=[])
    await _telegram_screen_or_finish(message, state, baseline)


def card_text(c):
    publish_mode = c["publish_mode"] if "publish_mode" in c.keys() else "client"
    publish_label = "👩‍💻 мы публикуем" if publish_mode == "team" else "👤 клиент публикует сам"
    price_text = f"{c['service_price']:,}".replace(",", " ") + " ₽/мес." if c["service_price"] else "—"
    if c["billing_start"]:
        ps, pe, _ = period(c["billing_start"], 0)
        ns, ne, ndue = period(c["billing_start"], 1)
        billing_text = f"{fmt(ps)}–{fmt(pe)}; следующий {fmt(ns)}–{fmt(ne)}; оплатить до {fmt(ndue)}"
    else:
        billing_text = "—"
    return (f"<b>{c['name']}</b>\n\nThreads: @{c['threads_username_normalized']}\nTelegram: @{c['telegram_username'] or '—'}\n"
            f"Публикация: {publish_label}\n"
            f"Статистика Telegram: {'включена' if tracks_telegram(c) else 'выключена'}\n"
            f"Услуги: {c['services'] or '—'}\n"
            f"Стоимость: {price_text}\n"
            f"Расчётный период: {billing_text}\n"
            f"Кабинет: {'подключён' if c['telegram_id'] else 'не подключён'}\n"
            f"Контент-план: {'подключён' if c['sheet_url'] else 'не подключён'}\n"
            f"Документы: {'✅ загружены' if c['contract_file_id'] and c['policy_file_id'] else '⏳ не загружены'}\nТема: {'создана' if c['topic_id'] else 'не создана'}\nСтатус: {'активен' if c['is_active'] else 'архив'}")


async def _show_active_clients(message: Message) -> None:
    rows = await DB.list_clients(True)
    if not rows:
        await message.answer("Активных клиентов пока нет.", reply_markup=admin_menu())
        return
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=c["name"], callback_data=f"client_view:{c['id']}")]
        for c in rows
    ])
    await message.answer("Активные клиенты:", reply_markup=kb)


async def _show_archived_clients(message: Message) -> None:
    rows = [c for c in await DB.list_clients(False) if not c["is_active"]]
    if not rows:
        await message.answer("Архив пуст.", reply_markup=admin_menu())
        return
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=c["name"], callback_data=f"archive_view:{c['id']}")]
        for c in rows
    ])
    await message.answer("🗂 Клиенты в архиве:", reply_markup=kb)


def _archived_client_kb(client_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="♻️ Восстановить клиента", callback_data=f"client_restore:{client_id}")],
        [
            InlineKeyboardButton(text="📊 История роста", callback_data=f"client_analytics:{client_id}"),
            InlineKeyboardButton(text="🖼 Скрины клиента", callback_data=f"client_screens:{client_id}"),
        ],
        [InlineKeyboardButton(text="⬅️ Назад в архив", callback_data="archive_list")],
    ])


@router.message(Command("admin", "cancel"))
async def admin_home(message: Message, state: FSMContext):
    if not await is_admin(message.from_user.id, router):
        return
    await state.clear()
    await message.answer("Админ-центр Threads Client Center 2.0", reply_markup=admin_menu())


@router.message(F.text == "👥 Клиенты")
async def clients(message: Message, state: FSMContext):
    if not await is_admin(message.from_user.id, router):
        return
    await state.clear()
    await _show_active_clients(message)


@router.message(F.text == "🗂 Архив")
async def archived_clients(message: Message, state: FSMContext):
    if not await is_admin(message.from_user.id, router):
        return
    await state.clear()
    await _show_archived_clients(message)


@router.message(F.text == "📊 Аналитика")
async def analytics_clients(message: Message, state: FSMContext):
    if not await is_admin(message.from_user.id, router):
        return
    await state.clear()
    rows = await DB.list_clients(True)
    if not rows:
        await message.answer("Активных клиентов пока нет.", reply_markup=admin_menu())
        return
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=c["name"], callback_data=f"client_analytics:{c['id']}")]
        for c in rows
    ])
    await message.answer("📊 Выберите клиента:", reply_markup=kb)


@router.message(F.text == "🗓 План понедельника")
async def monday_plan(message: Message, state: FSMContext):
    if not await is_admin(message.from_user.id, router):
        return
    await state.clear()
    week_start = current_content_week(SETTINGS)
    week_end = week_start + timedelta(days=6)
    await message.answer(
        "🗓 <b>Аналитика → контент</b>\n\n"
        f"Бот проведёт тебя по всем клиентам по очереди и соберёт контент "
        f"на неделю {period_text(week_start, week_end)}."
    )
    await send_next_monday_task(message.bot, DB, SETTINGS, week_start)


@router.message(F.text == "📣 Сообщение всем")
async def broadcast_start(message: Message, state: FSMContext):
    if not await is_admin(message.from_user.id, router):
        return

    rows = await DB.list_clients(True)
    connected = [c for c in rows if c["telegram_id"]]
    if not connected:
        await state.clear()
        await message.answer("Нет активных клиентов с подключённым кабинетом.", reply_markup=admin_menu())
        return

    await state.clear()
    await state.set_state(BroadcastFlow.text)
    await message.answer(
        f"📣 Сообщение получат <b>{len(connected)}</b> активных клиентов.\n\n"
        "Отправьте текст рассылки одним сообщением."
    )

@router.message(F.text == "➕ Добавить клиента")
async def add_start(message: Message, state: FSMContext):
    if not await is_admin(message.from_user.id, router): return
    await state.clear(); await state.set_state(AddClient.name)
    await message.answer("Введите имя клиента:")

@router.message(AddClient.name)
async def add_name(message: Message, state: FSMContext):
    await state.update_data(name=(message.text or "").strip()); await state.set_state(AddClient.threads)
    await message.answer("Введите Threads username:")

@router.message(AddClient.threads)
async def add_threads(message: Message, state: FSMContext):
    value = (message.text or "").strip()
    if not value or value == "-":
        await message.answer("Threads username обязателен.")
        return

    await state.update_data(threads=value)
    await state.set_state(AddClient.publish_mode)

    kb = InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="👤 Клиент публикует сам", callback_data="add_publish_mode:client"),
        InlineKeyboardButton(text="👩‍💻 Ведём мы", callback_data="add_publish_mode:team"),
    ]])
    await message.answer(
        "Кто ведёт публикацию в Threads для этого проекта?",
        reply_markup=kb,
    )


@router.callback_query(AddClient.publish_mode, F.data.startswith("add_publish_mode:"))
async def add_publish_mode(callback: CallbackQuery, state: FSMContext):
    mode = callback.data.split(":", 1)[1]
    if mode not in {"client", "team"}:
        await callback.answer("Неверный вариант", show_alert=True)
        return

    await state.update_data(publish_mode=mode)

    if mode == "client":
        await state.set_state(AddClient.telegram)
        await callback.message.answer(
            "Введите Telegram username клиента: username, @username, ссылка t.me или -"
        )
    else:
        # Для проекта, который ведём мы, Telegram клиента не обязателен.
        await state.update_data(telegram="-")
        await _ask_track_telegram(callback.message, state)

    await callback.answer()


@router.message(AddClient.telegram)
async def add_telegram(message: Message, state: FSMContext):
    telegram = (message.text or "").strip()
    await state.update_data(telegram=telegram)
    await _ask_track_telegram(message, state)


@router.message(AddClient.services)
async def add_services(message: Message, state: FSMContext):
    services = (message.text or "").strip()
    if len(services) < 3:
        await message.answer("Опишите услуги чуть подробнее.")
        return

    await state.update_data(services=services)
    await state.set_state(AddClient.service_price)
    await message.answer(
        "💳 Стоимость услуг за расчётный период?\n\n"
        "Введите сумму, например: 30000"
    )


@router.message(AddClient.service_price)
async def add_service_price(message: Message, state: FSMContext):
    raw = (message.text or "").strip().lower().replace(" ", "").replace("₽", "").replace("рублей", "").replace("руб.", "").replace("руб", "")
    if not raw.isdigit():
        await message.answer("Введите стоимость числом, например: 30000")
        return
    price = int(raw)
    if price <= 0:
        await message.answer("Стоимость должна быть больше 0.")
        return
    await state.update_data(service_price=price)
    await state.set_state(AddClient.billing_start)
    await message.answer("📅 Когда начинается первый расчётный период клиента?\n\nВведите дату ДД.ММ.ГГГГ\nНапример: 15.08.2026")


@router.message(AddClient.billing_start)
async def add_billing_start(message: Message, state: FSMContext):
    try:
        dt = datetime.strptime((message.text or "").strip(), "%d.%m.%Y").date()
    except ValueError:
        await message.answer("Введите дату в формате ДД.ММ.ГГГГ, например: 15.08.2026")
        return
    iso=dt.isoformat()
    await state.update_data(billing_start=iso)
    await state.set_state(AddClient.confirm)
    data=await state.get_data()
    label="👩‍💻 Мы публикуем" if data.get("publish_mode")=="team" else "👤 Клиент сам"
    ps,pe,due=period(iso,0); ns,ne,ndue=period(iso,1)
    price_text=f"{data['service_price']:,}".replace(",", " ")
    await message.answer(
        f"Проверьте данные:\n\nИмя: {data['name']}\nThreads: @{DB.normalize_threads(data['threads'])}\n"
        f"Telegram: @{DB.normalize_telegram(data.get('telegram')) or '—'}\nПубликация: {label}\n"
        f"Статистика Telegram: {'да' if data.get('track_telegram') else 'нет'}\n"
        f"Услуги: {data['services']}\nСтоимость: {price_text} ₽/мес.\n"
        f"Первый период: {fmt(ps)}–{fmt(pe)}\nОплата до: {fmt(due)}\n"
        f"Следующий период: {fmt(ns)}–{fmt(ne)}\nСледующая оплата до: {fmt(ndue)}",
        reply_markup=confirm_client_kb()
    )


@router.callback_query(F.data == "client_confirm_create")
async def add_confirm(callback: CallbackQuery, state: FSMContext, bot: Bot):
    if not await is_admin(callback.from_user.id, router): return
    data = await state.get_data()
    try:
        c = await DB.create_client(
            data["name"], data["threads"], data.get("telegram"),
            data.get("publish_mode", "client"), data.get("services"), data.get("service_price"), data.get("billing_start"), track_telegram=data.get("track_telegram", False)
        )
    except ValueError as exc:
        await callback.message.answer(str(exc), reply_markup=admin_menu()); await state.clear(); await callback.answer(); return
    await ensure_topic(bot, DB, SETTINGS.work_group_id, c["id"])
    c = await DB.get_client(c["id"])
    await DB.log_event(c["id"], "client_created")
    await state.clear()
    me = await bot.get_me()
    invite = f"https://t.me/{me.username}?start=invite_{c['invite_code']}"
    if c["publish_mode"] == "team":
        extra = (
            "\n\nПроект ведём мы.\n"
            "Передайте клиенту эту ссылку: через бот он подпишет договор "
            "и затем сможет получать аналитику по проекту."
            f"\n\nСсылка клиента:\n{invite}"
        )
    else:
        extra = (
            "\n\nПередайте клиенту ссылку для подключения, подписания договора "
            "и получения материалов/аналитики:"
            f"\n\nСсылка клиента:\n{invite}"
        )
    await callback.message.answer(card_text(c) + extra, reply_markup=client_card_kb(c["id"], c["topic_id"], SETTINGS.work_group_id))
    await callback.message.answer("Не забудьте зафиксировать стартовые показатели клиента через кнопку «🚀 Старт проекта».")
    await callback.answer()

@router.callback_query(F.data == "client_confirm_edit")
async def add_edit(callback: CallbackQuery, state: FSMContext):
    await state.set_state(AddClient.name); await callback.message.answer("Введите имя заново:"); await callback.answer()

@router.callback_query(F.data == "client_confirm_cancel")
async def add_cancel(callback: CallbackQuery, state: FSMContext):
    await state.clear(); await callback.message.answer("Создание отменено.", reply_markup=admin_menu()); await callback.answer()


@router.message(BroadcastFlow.text)
async def broadcast_preview(message: Message, state: FSMContext):
    if not await is_admin(message.from_user.id, router):
        return

    text = (message.text or "").strip()
    if not text:
        await message.answer("Отправьте текст сообщения.")
        return

    if len(text) > 4096:
        await message.answer("Сообщение слишком длинное. Максимум — 4096 символов.")
        return

    rows = await DB.list_clients(True)
    connected = [c for c in rows if c["telegram_id"]]
    if not connected:
        await state.clear()
        await message.answer("Нет активных клиентов с подключённым кабинетом.", reply_markup=admin_menu())
        return

    await state.update_data(broadcast_text=text)
    await message.answer(
        f"📣 <b>Предпросмотр рассылки</b>\n\n{text}\n\n"
        f"Получателей: <b>{len(connected)}</b>.\n"
        "Отправить всем?",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="✅ Отправить всем", callback_data="broadcast_confirm")],
            [InlineKeyboardButton(text="❌ Отмена", callback_data="broadcast_cancel")],
        ]),
    )


@router.callback_query(F.data == "broadcast_cancel")
async def broadcast_cancel(callback: CallbackQuery, state: FSMContext):
    if not await is_admin(callback.from_user.id, router):
        return

    await state.clear()
    await callback.message.answer("Рассылка отменена.", reply_markup=admin_menu())
    await callback.answer()


@router.callback_query(F.data == "broadcast_confirm")
async def broadcast_confirm(callback: CallbackQuery, state: FSMContext):
    if not await is_admin(callback.from_user.id, router):
        return

    data = await state.get_data()
    text = (data.get("broadcast_text") or "").strip()
    if not text:
        await state.clear()
        await callback.answer("Текст рассылки не найден", show_alert=True)
        return

    rows = await DB.list_clients(True)
    connected = [c for c in rows if c["telegram_id"]]

    # Clear first so a repeated callback cannot accidentally reuse the draft.
    await state.clear()
    await callback.answer("Отправляю…")

    sent = 0
    failed = 0
    failed_names = []

    for client in connected:
        try:
            await callback.bot.send_message(
                chat_id=client["telegram_id"],
                text=text,
            )
            sent += 1
            try:
                await DB.log_event(
                    client["id"],
                    "broadcast_sent",
                    {"text": text},
                )
            except Exception:
                pass
        except Exception:
            failed += 1
            failed_names.append(client["name"])

    result = (
        f"📣 Рассылка завершена.\n\n"
        f"✅ Отправлено: {sent}\n"
        f"⚠️ Не доставлено: {failed}"
    )
    if failed_names:
        result += "\n\nНе доставлено:\n" + "\n".join(f"• {name}" for name in failed_names[:20])
        if len(failed_names) > 20:
            result += f"\n…и ещё {len(failed_names) - 20}"

    await callback.message.answer(result, reply_markup=admin_menu())


@router.callback_query(F.data.startswith("client_view:"))
async def view_client(callback: CallbackQuery):
    if not await is_admin(callback.from_user.id, router):
        return
    c = await DB.get_client(int(callback.data.split(":")[1]))
    if not c:
        await callback.answer("Карточка устарела. Обновите список клиентов.", show_alert=True)
        return
    reply_markup = (
        client_card_kb(c["id"], c["topic_id"], SETTINGS.work_group_id)
        if c["is_active"]
        else _archived_client_kb(c["id"])
    )
    await callback.message.answer(card_text(c), reply_markup=reply_markup)
    await callback.answer()

@router.callback_query(F.data.startswith("client_invite:"))
async def invite(callback: CallbackQuery, bot: Bot):
    c = await DB.get_client(int(callback.data.split(":")[1])); me = await bot.get_me(); await callback.message.answer(f"https://t.me/{me.username}?start=invite_{c['invite_code']}"); await callback.answer()

@router.callback_query(F.data.startswith("client_topic:"))
async def topic(callback: CallbackQuery, bot: Bot):
    cid = int(callback.data.split(":")[1]); tid = await ensure_topic(bot, DB, SETTINGS.work_group_id, cid); await callback.answer("Тема создана ✅" if tid else "WORK_GROUP_ID не настроен", show_alert=True)

@router.callback_query(F.data.startswith("client_sheet:"))
async def sheet_start(callback: CallbackQuery, state: FSMContext):
    await state.update_data(client_id=int(callback.data.split(":")[1])); await state.set_state(LinkSheet.url); await callback.message.answer("Пришлите ссылку на Google-таблицу контент-плана:"); await callback.answer()

@router.message(LinkSheet.url)
async def sheet_save(message: Message, state: FSMContext):
    data = await state.get_data()
    client_id = data.get("client_id")
    client = await DB.get_client(client_id) if client_id else None
    if not client:
        await state.clear()
        await message.answer(
            "Эта карточка клиента устарела после обновления базы.\n"
            "Откройте «👥 Клиенты» и выберите клиента заново.",
            reply_markup=admin_menu(),
        )
        return

    url = (message.text or "").strip()
    try:
        check = await SHEETS.validate(url)
    except Exception as exc:
        await message.answer(f"Не удалось подключить контент-план:\n{exc}\n\nИсправьте доступ или ссылку и пришлите её ещё раз.")
        return

    try:
        await DB.update_client_links(client_id, sheet_url=url)
    except LookupError:
        await state.clear()
        await message.answer(
            "Клиент больше не найден в текущей базе. Создайте его заново или откройте актуальную карточку.",
            reply_markup=admin_menu(),
        )
        return

    await DB.log_event(client_id, "sheet_connected", {"rows": check["rows"]})
    await topic_log(message.bot, DB, SETTINGS.work_group_id, client_id, "📄 Контент-план подключён и проверен.")
    await state.clear()
    client = await DB.get_client(client_id)
    await message.answer(
        f"Контент-план подключён ✅\nСтрок на первом листе: {check['rows']}",
        reply_markup=client_card_kb(client["id"], client["topic_id"], SETTINGS.work_group_id),
    )

@router.callback_query(F.data.startswith("client_send_posts:"))
async def send_posts_now(callback: CallbackQuery):
    if not await is_admin(callback.from_user.id, router):
        return
    client = await DB.get_client(int(callback.data.split(":")[1]))
    if not client:
        await callback.answer("Клиент не найден", show_alert=True)
        return
    try:
        ok, text = await send_today_posts(callback.bot, DB, SHEETS, SETTINGS, client, force=False)
    except Exception as exc:
        await callback.message.answer(f"Не удалось отправить ветки:\n{exc}", parse_mode=None)
        await callback.answer()
        return
    if not ok and text == POSTS_ALREADY_SENT:
        await callback.message.answer(
            f"Ветки для <b>{client['name']}</b> сегодня уже отправлялись.\n\n"
            "Отправить их повторно?",
            reply_markup=resend_posts_confirm_kb(client["id"]),
        )
    else:
        await callback.message.answer(("✅ " if ok else "ℹ️ ") + text, parse_mode=None)
    await callback.answer()


@router.callback_query(F.data.startswith("client_resend_posts:"))
async def resend_posts_now(callback: CallbackQuery):
    if not await is_admin(callback.from_user.id, router):
        return
    client = await DB.get_client(int(callback.data.split(":")[1]))
    if not client:
        await callback.answer("Клиент не найден", show_alert=True)
        return

    await callback.answer("Повторно отправляю…")
    try:
        await callback.message.edit_reply_markup(reply_markup=None)
    except Exception:
        pass

    try:
        ok, text = await send_today_posts(callback.bot, DB, SHEETS, SETTINGS, client, force=True)
    except Exception as exc:
        await callback.message.answer(f"Не удалось повторно отправить ветки:\n{exc}")
        return
    prefix = "✅ Повторная отправка выполнена. " if ok else "ℹ️ "
    await callback.message.answer(prefix + text, parse_mode=None)


@router.callback_query(F.data.startswith("client_resend_cancel:"))
async def resend_posts_cancel(callback: CallbackQuery):
    if not await is_admin(callback.from_user.id, router):
        return
    try:
        await callback.message.edit_reply_markup(reply_markup=None)
    except Exception:
        pass
    await callback.answer("Повторная отправка отменена")


@router.callback_query(F.data.startswith("client_plan:"))
async def plan_start(callback: CallbackQuery, state: FSMContext):
    await state.update_data(client_id=int(callback.data.split(":")[1])); await state.set_state(LinkPlan.url); await callback.message.answer("Пришлите ссылку на контент-план:"); await callback.answer()

@router.message(LinkPlan.url)
async def plan_save(message: Message, state: FSMContext):
    data = await state.get_data(); await DB.update_client_links(data["client_id"], content_plan_url=(message.text or "").strip()); await state.clear(); await message.answer("Контент-план подключён ✅", reply_markup=admin_menu())

@router.callback_query(F.data.startswith("client_archive:"))
async def archive(callback: CallbackQuery):
    if not await is_admin(callback.from_user.id, router):
        return
    cid = int(callback.data.split(":")[1])
    c = await DB.get_client(cid)
    if not c or not c["is_active"]:
        await callback.answer("Клиент уже в архиве или не найден.", show_alert=True)
        return
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🔴 Да, переместить в архив", callback_data=f"client_archive_confirm:{cid}")],
        [InlineKeyboardButton(text="Отмена", callback_data=f"client_archive_cancel:{cid}")],
    ])
    await callback.message.answer(
        f"Переместить клиента <b>{c['name']}</b> в архив?\n\n"
        "История и данные сохранятся, клиента можно будет восстановить.",
        reply_markup=kb,
    )
    await callback.answer()


@router.callback_query(F.data.startswith("client_archive_confirm:"))
async def archive_confirm(callback: CallbackQuery):
    if not await is_admin(callback.from_user.id, router):
        return
    cid = int(callback.data.split(":")[1])
    c = await DB.get_client(cid)
    if not c:
        await callback.answer("Клиент не найден.", show_alert=True)
        return
    await DB.archive_client(cid)
    await DB.log_event(cid, "client_archived")
    await callback.message.answer(
        f"Клиент <b>{c['name']}</b> перемещён в архив.\n"
        "Чтобы вернуть его: 🗂 Архив → клиент → ♻️ Восстановить.",
        reply_markup=admin_menu(),
    )
    await callback.answer("Перемещён в архив")


@router.callback_query(F.data.startswith("client_archive_cancel:"))
async def archive_cancel(callback: CallbackQuery):
    if not await is_admin(callback.from_user.id, router):
        return
    cid = int(callback.data.split(":")[1])
    c = await DB.get_client(cid)
    if c:
        await callback.message.answer(
            "Архивация отменена.",
            reply_markup=client_card_kb(c["id"], c["topic_id"], SETTINGS.work_group_id),
        )
    await callback.answer("Отменено")


@router.callback_query(F.data == "archive_list")
async def archive_list(callback: CallbackQuery, state: FSMContext):
    if not await is_admin(callback.from_user.id, router):
        return
    await state.clear()
    await _show_archived_clients(callback.message)
    await callback.answer()


@router.callback_query(F.data.startswith("archive_view:"))
async def archive_view(callback: CallbackQuery):
    if not await is_admin(callback.from_user.id, router):
        return
    cid = int(callback.data.split(":")[1])
    c = await DB.get_client(cid)
    if not c:
        await callback.answer("Клиент не найден.", show_alert=True)
        return
    if c["is_active"]:
        await callback.message.answer(
            card_text(c),
            reply_markup=client_card_kb(c["id"], c["topic_id"], SETTINGS.work_group_id),
        )
    else:
        await callback.message.answer(card_text(c), reply_markup=_archived_client_kb(cid))
    await callback.answer()


@router.callback_query(F.data.startswith("client_restore:"))
async def restore_client(callback: CallbackQuery):
    if not await is_admin(callback.from_user.id, router):
        return
    cid = int(callback.data.split(":")[1])
    try:
        c = await DB.restore_client(cid)
    except (LookupError, ValueError) as exc:
        await callback.answer(str(exc), show_alert=True)
        return
    await DB.log_event(cid, "client_restored")
    await callback.message.answer(
        f"Клиент <b>{c['name']}</b> восстановлен ✅",
        reply_markup=client_card_kb(c["id"], c["topic_id"], SETTINGS.work_group_id),
    )
    await callback.answer("Клиент восстановлен ✅")



async def _client_analytics_text(client_id: int) -> str:
    show_telegram = tracks_telegram(await DB.get_client(client_id))
    a = await DB.analytics(client_id)
    baseline = await DB.get_baseline(client_id)
    raw_history = await DB.get_weekly_history(client_id, limit=24)

    # Ignore legacy weekly rows where cumulative account statistics were never recorded.
    history = [
        row for row in raw_history
        if any(int(row[k] or 0) > 0 for k in (("total_views", "threads_followers", "telegram_followers") if show_telegram else ("total_views", "threads_followers")))
    ][:12]
    latest = history[0] if history else None

    text = "<b>📊 Статистика аккаунта</b>"

    if latest:
        previous = await DB.previous_account_totals_before(client_id, latest["week_start"])
        total_views = int(latest["total_views"] or 0)
        threads = int(latest["threads_followers"] or 0)
        telegram = int(latest["telegram_followers"] or 0)
        views_change = int(latest["views"] or 0)

        if total_views > 0:
            text += f"\n\n👀 Общие просмотры аккаунта: <b>{total_views:,}</b>"
            text += f"\n📈 Изменение за последнюю неделю: <b>{views_change:+,}</b>"
        if threads > 0:
            text += (
                f"\n👥 Подписчиков Threads: <b>{threads:,}</b> "
                f"(<b>{threads - previous['threads_followers']:+,}</b>)"
            )
        if show_telegram:
            text += (
                f"\n📣 Подписчиков Telegram: <b>{telegram:,}</b> "
                f"(<b>{telegram - previous['telegram_followers']:+,}</b>)"
            )
    elif baseline:
        if int(baseline["total_views"] or 0) > 0:
            text += f"\n\n👀 Общие просмотры аккаунта: <b>{baseline['total_views']:,}</b>"
        if int(baseline["threads_followers"] or 0) > 0:
            text += f"\n👥 Подписчиков Threads: <b>{baseline['threads_followers']:,}</b>"
        if show_telegram:
            text += f"\n📣 Подписчиков Telegram: <b>{baseline['telegram_followers']:,}</b>"
        text += "\n\nНедельная статистика ещё не внесена."
    else:
        text += "\n\nСтартовые показатели ещё не внесены."

    text += (
        f"\n\n<b>Работа с контентом</b>"
        f"\nОтправлено веток: {a['sent']}"
        f"\nОпубликовано: {a['published']}"
        f"\nДисциплина: {a['discipline']}%"
    )

    if history:
        text += "\n\n<b>История роста</b>"
        ordered = list(reversed(history))

        for row in ordered:
            prev = await DB.previous_account_totals_before(client_id, row["week_start"])
            total_views = int(row["total_views"] or 0)
            threads = int(row["threads_followers"] or 0)
            telegram = int(row["telegram_followers"] or 0)
            views_change = int(row["views"] or 0)

            lines = [f"\n\n{row['week_start']}–{row['week_end']}"]
            if total_views > 0:
                lines.append(f"Общие просмотры: {total_views:,}")
                lines.append(f"Изменение просмотров: {views_change:+,}")
            if threads > 0:
                lines.append(f"Threads: {threads:,} ({threads - prev['threads_followers']:+,})")
            if show_telegram:
                lines.append(f"Telegram: {telegram:,} ({telegram - prev['telegram_followers']:+,})")
            text += "\n".join(lines)

    return text


@router.callback_query(F.data.startswith("client_send_analytics:"))
async def client_send_analytics(callback: CallbackQuery):
    if not await is_admin(callback.from_user.id, router):
        return

    cid = int(callback.data.split(":")[1])
    c = await DB.get_client(cid)
    if not c:
        await callback.answer("Клиент не найден", show_alert=True)
        return

    if not c["telegram_id"]:
        me = await callback.bot.get_me()
        invite = f"https://t.me/{me.username}?start=invite_{c['invite_code']}"
        await callback.message.answer(
            "Клиент ещё не подключён к боту.\n\n"
            "Передайте ему ссылку — после подключения он сможет подписать договор "
            "и получать аналитику:\n"
            f"{invite}"
        )
        await callback.answer()
        return

    if not await DB.documents_fully_accepted(cid):
        await callback.message.answer(
            "Клиент подключён, но ещё не завершил оформление документов. "
            "Аналитику отправим после подписания договора и согласия на обработку персональных данных."
        )
        await callback.answer()
        return

    text = await _client_analytics_text(cid)
    await callback.bot.send_message(c["telegram_id"], text)
    await DB.log_event(cid, "analytics_sent_to_client")
    await topic_log(
        callback.bot, DB, SETTINGS.work_group_id, cid,
        "📊 Клиенту отправлена актуальная аналитика по проекту."
    )
    await callback.answer("Аналитика отправлена ✅")

@router.callback_query(F.data.startswith("client_screens:"))
async def client_screens(callback: CallbackQuery):
    if not await is_admin(callback.from_user.id, router):
        return

    cid = int(callback.data.split(":")[1])
    client = await DB.get_client(cid)
    if not client:
        await callback.answer("Клиент не найден", show_alert=True)
        return

    screenshots = await DB.get_client_screenshots(cid)
    await callback.answer()

    if not screenshots:
        await callback.message.answer(
            f"🖼 У клиента «{client['name']}» пока нет сохранённых скринов."
        )
        return

    await callback.message.answer(
        f"🖼 <b>Все сохранённые скрины: {client['name']}</b>\n"
        f"Всего: {len(screenshots)}"
    )

    # Telegram media groups support up to 10 items.
    for offset in range(0, len(screenshots), 10):
        batch = screenshots[offset:offset + 10]
        media = [
            InputMediaPhoto(
                media=item["file_id"],
                caption=item["label"],
            )
            for item in batch
        ]
        try:
            if len(media) == 1:
                await callback.bot.send_photo(
                    callback.message.chat.id,
                    photo=batch[0]["file_id"],
                    caption=batch[0]["label"],
                )
            else:
                await callback.bot.send_media_group(
                    callback.message.chat.id,
                    media=media,
                )
        except Exception:
            # If one old Telegram file_id is no longer available,
            # send the remaining screenshots individually so one broken item
            # does not block the whole archive.
            for item in batch:
                try:
                    await callback.bot.send_photo(
                        callback.message.chat.id,
                        photo=item["file_id"],
                        caption=item["label"],
                    )
                except Exception:
                    await callback.message.answer(
                        f"⚠️ Не удалось открыть скрин: {item['label']}"
                    )


@router.callback_query(F.data.startswith("client_analytics:"))
async def analytics(callback: CallbackQuery):
    if not await is_admin(callback.from_user.id, router):
        return
    cid = int(callback.data.split(":")[1])
    await callback.message.answer(await _client_analytics_text(cid))
    await callback.answer()


@router.callback_query(F.data.startswith("baseline_start:"))
async def baseline_start(callback: CallbackQuery, state: FSMContext):
    if not await is_admin(callback.from_user.id, router): return
    cid = int(callback.data.split(":")[1])
    if not await DB.get_client(cid):
        await callback.answer("Клиент не найден", show_alert=True); return
    await state.clear(); await state.update_data(client_id=cid); await state.set_state(BaselineFlow.total_views)
    await callback.message.answer(
        "👀 Общие просмотры аккаунта на старте проекта:\n\n"
        "Введите число с верхней панели статистики Threads. Например: 78000"
    )
    await callback.answer()

async def _analytics_num(message: Message, state: FSMContext, key: str, next_state, prompt: str):
    try: value = int((message.text or "").replace(" ", ""))
    except ValueError: await message.answer("Введите целое число:"); return
    if value < 0: await message.answer("Число не может быть отрицательным:"); return
    await state.update_data(**{key:value}); await state.set_state(next_state); await message.answer(prompt)

@router.message(BaselineFlow.total_views)
async def baseline_total_views(message: Message, state: FSMContext):
    await _analytics_num(
        message, state, "total_views", BaselineFlow.threads_followers,
        "Количество подписчиков Threads:"
    )

@router.message(BaselineFlow.threads_followers)
async def baseline_1(message: Message, state: FSMContext):
    if await _state_tracks_telegram(state):
        await _analytics_num(message, state, "threads_followers", BaselineFlow.telegram_followers, "Количество подписчиков Telegram:")
    else:
        await state.update_data(telegram_followers=0)
        await _analytics_num(message, state, "threads_followers", BaselineFlow.overview_screen, 'Пришлите скрин «Обзор» из статистики Threads:')
@router.message(BaselineFlow.telegram_followers)
async def baseline_2(message: Message, state: FSMContext): await _analytics_num(message, state,"telegram_followers",BaselineFlow.overview_screen,'Пришлите скрин «Обзор» из статистики Threads:')
@router.message(BaselineFlow.overview_screen, F.photo)
async def baseline_4(message: Message, state: FSMContext):
    await state.update_data(overview_file_id=message.photo[-1].file_id, content_file_ids=[])
    await state.set_state(BaselineFlow.content_screen)
    await message.answer(
        "Выберите сразу все скрины лучших постов и отправьте их одним альбомом.\n\n"
        "Когда загрузите все лучшие посты, нажмите «✅ Все лучшие посты загружены».\n"
        "Если публикаций ещё не было, нажмите «🚫 Постов не было».",
        reply_markup=content_screens_done_kb("baseline_content_done", "baseline_no_posts"),
    )
@router.message(BaselineFlow.overview_screen)
async def baseline_4_bad(message: Message): await message.answer("Нужно отправить изображение.")
@router.message(BaselineFlow.content_screen, F.photo)
async def baseline_5(message: Message, state: FSMContext):
    await _store_content_photo(message, state, "baseline_content_done")

@router.callback_query(F.data == "baseline_content_done")
async def baseline_content_done(callback: CallbackQuery, state: FSMContext):
    data = await state.get_data()
    files = list(data.get("content_file_ids") or [])
    if not files:
        await callback.answer("Сначала загрузите хотя бы один скрин.", show_alert=True)
        return
    await state.update_data(content_file_id=files)
    await _telegram_screen_or_finish(callback.message, state, True)
    await callback.answer()


@router.callback_query(F.data == "baseline_no_posts")
async def baseline_no_posts(callback: CallbackQuery, state: FSMContext):
    if not await is_admin(callback.from_user.id, router):
        return
    if await state.get_state() != BaselineFlow.content_screen.state:
        await callback.answer("Этот шаг уже завершён.", show_alert=True)
        return
    await _continue_without_best_posts(callback.message, state, baseline=True)
    await callback.answer("Отмечено: постов не было")


@router.message(BaselineFlow.content_screen)
async def baseline_5_bad(message: Message, state: FSMContext):
    if _means_no_posts(message.text):
        await _continue_without_best_posts(message, state, baseline=True)
        return
    await message.answer(
        "Отправьте скрин лучшего поста, нажмите кнопку завершения после загрузки "
        "или выберите «🚫 Постов не было».",
        reply_markup=content_screens_done_kb("baseline_content_done", "baseline_no_posts"),
    )

async def _finish_baseline(message: Message, state: FSMContext, telegram_file_id=None):
    d=await state.get_data()
    d["telegram_file_id"]=telegram_file_id
    # Legacy DB compatibility only; applications/leads are no longer part of analytics.
    d["weekly_leads"]=0
    await DB.save_baseline(d["client_id"],d); await DB.log_event(d["client_id"],"baseline_saved")
    await topic_log(message.bot,DB,SETTINGS.work_group_id,d["client_id"],"🚀 Стартовые показатели клиента зафиксированы.")
    await state.clear(); await message.answer("Стартовые показатели сохранены ✅",reply_markup=admin_menu())

@router.message(BaselineFlow.telegram_screen, F.photo)
async def baseline_6(message: Message, state: FSMContext): await _finish_baseline(message, state, message.photo[-1].file_id)
@router.callback_query(F.data=="baseline_skip_tg")
async def baseline_skip(callback: CallbackQuery,state:FSMContext):
    await _finish_baseline(callback.message,state,None); await callback.answer()
@router.message(BaselineFlow.telegram_screen)
async def baseline_6_bad(message: Message): await message.answer("Отправьте изображение или нажмите «Пропустить».",reply_markup=skip_photo_kb("baseline_skip_tg"))

async def _begin_weekly_analytics(
    callback: CallbackQuery,
    state: FSMContext,
    cid: int,
    workflow_week_start: date | None = None,
    report_week_start: date | None = None,
) -> None:
    if not await DB.get_client(cid):
        await callback.answer("Клиент не найден", show_alert=True)
        return
    if workflow_week_start is None and report_week_start is None:
        today = datetime.now(SETTINGS.tz).date()
        current = today - timedelta(days=today.weekday())
        previous_week = current - timedelta(days=7)
        await state.clear()
        await callback.message.answer("За какую неделю вносим статистику?", reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text=f"Прошлая: {fmt(previous_week)}–{fmt(previous_week+timedelta(days=6))}", callback_data=f"stats_week:{cid}:{previous_week.isoformat()}")],
            [InlineKeyboardButton(text=f"Текущая: {fmt(current)}–{fmt(current+timedelta(days=6))}", callback_data=f"stats_week:{cid}:{current.isoformat()}")],
        ]))
        await callback.answer()
        return
    if workflow_week_start:
        analytics_start, analytics_end = analytics_week_for(workflow_week_start)
    else:
        analytics_start = report_week_start
        analytics_end = analytics_start + timedelta(days=6)
    previous = await DB.previous_account_totals_before(cid, analytics_start.isoformat())
    await state.clear()
    state_data = dict(
        client_id=cid,
        analytics_week_start=analytics_start.isoformat(),
        analytics_week_end=analytics_end.isoformat(),
        previous_total_views=previous["total_views"],
        previous_threads_followers=previous["threads_followers"],
        previous_telegram_followers=previous["telegram_followers"],
    )
    if workflow_week_start:
        analytics_start, analytics_end = analytics_week_for(workflow_week_start)
        state_data.update(
            monday_workflow_week=workflow_week_start.isoformat(),
            analytics_week_start=analytics_start.isoformat(),
            analytics_week_end=analytics_end.isoformat(),
        )
    await state.update_data(**state_data)
    await state.set_state(WeeklyAnalyticsFlow.total_views)
    await callback.message.answer(
        f"Статистика за {fmt(analytics_start)}–{fmt(analytics_end)}\n\n"
        "👀 Текущие общие просмотры аккаунта:\n\n"
        f"Предыдущее значение: {previous['total_views']:,}\n"
        "Введите новое число с верхней панели статистики Threads."
    )
    await callback.answer()


@router.callback_query(F.data.startswith("stats_week:"))
async def stats_week_selected(callback: CallbackQuery, state: FSMContext):
    if not await is_admin(callback.from_user.id, router): return
    _, cid, raw = callback.data.split(":")
    try:
        week = parse_week_start(raw)
    except ValueError:
        await callback.answer("Неверная неделя", show_alert=True); return
    await _begin_weekly_analytics(callback, state, int(cid), report_week_start=week)


@router.callback_query(F.data.startswith("stats_dates:"))
async def stats_dates(callback: CallbackQuery, state: FSMContext):
    if not await is_admin(callback.from_user.id, router): return
    cid = int(callback.data.split(":")[1])
    rows = await DB.get_weekly_history(cid, limit=24)
    await state.clear()
    if not rows:
        await callback.message.answer("У этого клиента нет сохранённой недельной статистики.")
    else:
        await callback.message.answer("Выберите запись, у которой неверно указана неделя:", reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text=f"{row['week_start']}–{row['week_end']} · просмотры {row['total_views']:,}", callback_data=f"stats_date_edit:{cid}:{row['week_start']}")] for row in rows
        ]))
    await callback.answer()


@router.callback_query(F.data.startswith("stats_date_edit:"))
async def stats_date_edit(callback: CallbackQuery, state: FSMContext):
    if not await is_admin(callback.from_user.id, router): return
    _, cid, source = callback.data.split(":")
    rows = await DB.get_weekly_history(int(cid), limit=10000)
    row = next((row for row in rows if row["week_start"] == source), None)
    if row is None:
        await callback.answer("Запись не найдена", show_alert=True); return
    await state.clear()
    await state.update_data(client_id=int(cid),source_week=source,source_updated_at=row['updated_at'])
    await state.set_state(StatsWeekCorrection.target_date)
    await callback.message.answer(f"Запись за {row['week_start']}–{row['week_end']}:\nПросмотры: {row['total_views']:,}\nПодписчики Threads: {row['threads_followers']:,}\n\nВведите дату понедельника правильной недели: ДД.ММ.ГГГГ. Цифры и скриншоты будут сохранены.")
    await callback.answer()


@router.message(StatsWeekCorrection.target_date)
async def stats_date_input(message: Message, state: FSMContext):
    if not await is_admin(message.from_user.id, router): return
    try:
        target = datetime.strptime((message.text or "").strip(), "%d.%m.%Y").date()
        if target.weekday() != 0: raise ValueError()
    except ValueError:
        await message.answer("Введите дату понедельника в формате ДД.ММ.ГГГГ."); return
    data = await state.get_data()
    if await DB.has_weekly_stats(data['client_id'], target.isoformat()):
        await message.answer("На эту неделю уже есть запись. Обе записи сохранены, перезаписи не будет."); return
    await state.update_data(target_week=target.isoformat())
    await state.set_state(StatsWeekCorrection.confirm)
    await message.answer(f"Перенести статистику с недели {data['source_week']} на {fmt(target)}–{fmt(target+timedelta(days=6))}?",reply_markup=InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="✅ Перенести",callback_data="stats_date_confirm"),InlineKeyboardButton(text="Отмена",callback_data="stats_date_cancel")]
    ]))


@router.callback_query(StatsWeekCorrection.confirm, F.data == "stats_date_confirm")
async def stats_date_confirm(callback: CallbackQuery, state: FSMContext):
    if not await is_admin(callback.from_user.id, router): return
    data = await state.get_data()
    try:
        await DB.move_statistics_week(data['client_id'], data['source_week'], data['target_week'], data['source_updated_at'])
    except ValueError as exc:
        await callback.message.answer(str(exc))
    else:
        await callback.message.answer("Неделя исправлена. Цифры и скриншоты сохранены. Сформируйте неподписанный акт заново, чтобы он подтянул статистику.")
    await state.clear()
    await callback.answer()


@router.callback_query(StatsWeekCorrection.confirm, F.data == "stats_date_cancel")
async def stats_date_cancel(callback: CallbackQuery, state: FSMContext):
    if not await is_admin(callback.from_user.id, router): return
    await state.clear()
    await callback.answer("Перенос отменён")


@router.callback_query(F.data.startswith("weekly_analytics:"))
async def weekly_analytics_start(callback: CallbackQuery, state: FSMContext):
    if not await is_admin(callback.from_user.id, router):
        return
    cid = int(callback.data.split(":")[1])
    await _begin_weekly_analytics(callback, state, cid)


@router.callback_query(F.data.startswith("monday_stats:"))
async def monday_stats_start(callback: CallbackQuery, state: FSMContext):
    if not await is_admin(callback.from_user.id, router):
        return
    _, cid_raw, week_raw = callback.data.split(":", 2)
    try:
        week_start = parse_week_start(week_raw)
    except ValueError:
        await callback.answer("Дата задачи повреждена. Запустите план заново.", show_alert=True)
        return
    await _begin_weekly_analytics(callback, state, int(cid_raw), week_start)


@router.message(WeeklyAnalyticsFlow.total_views)
async def weekly_total_views(message: Message, state: FSMContext):
    try:
        current = int((message.text or "").replace(" ", ""))
    except ValueError:
        await message.answer("Введите целое число, например: 89000")
        return
    if current < 0:
        await message.answer("Введите текущее общее значение статистики, оно не может быть меньше нуля.")
        return

    data = await state.get_data()
    previous = int(data.get("previous_total_views", 0))
    weekly_growth = current - previous
    await state.update_data(total_views=current, views=weekly_growth)
    await state.set_state(WeeklyAnalyticsFlow.threads_followers)
    await message.answer(
        f"Изменение просмотров за неделю: {weekly_growth:+,} ✅\n\n"
        "Текущее количество подписчиков Threads:"
    )

@router.message(WeeklyAnalyticsFlow.threads_followers)
async def wa1(message: Message, state: FSMContext):
    try:
        current = int((message.text or "").replace(" ", ""))
    except ValueError:
        await message.answer("Введите целое число, например: 1493")
        return
    if current < 0:
        await message.answer("Число не может быть отрицательным.")
        return

    data = await state.get_data()
    previous = int(data.get("previous_threads_followers", 0))
    growth = current - previous
    await state.update_data(
        threads_followers=current,
        threads_followers_growth=growth,
    )
    if not await _state_tracks_telegram(state):
        await state.update_data(telegram_followers=data.get("previous_telegram_followers", 0), telegram_followers_growth=0)
        await state.set_state(WeeklyAnalyticsFlow.overview_screen)
        await message.answer('Пришлите скрин «Обзор» из статистики Threads:')
        return
    await state.set_state(WeeklyAnalyticsFlow.telegram_followers)
    await message.answer(
        f"Изменение подписчиков Threads: {growth:+,} ✅\n\n"
        "Текущее количество подписчиков Telegram (если канала нет — 0):"
    )


@router.message(WeeklyAnalyticsFlow.telegram_followers)
async def wa2(message: Message, state: FSMContext):
    try:
        current = int((message.text or "").replace(" ", ""))
    except ValueError:
        await message.answer("Введите целое число, например: 401")
        return
    if current < 0:
        await message.answer("Число не может быть отрицательным.")
        return

    data = await state.get_data()
    previous = int(data.get("previous_telegram_followers", 0))
    growth = current - previous
    await state.update_data(
        telegram_followers=current,
        telegram_followers_growth=growth,
    )
    await state.set_state(WeeklyAnalyticsFlow.overview_screen)
    await message.answer(
        f"Изменение подписчиков Telegram: {growth:+,} ✅\n\n"
        'Пришлите скрин «Обзор» из статистики Threads:'
    )
@router.message(WeeklyAnalyticsFlow.overview_screen,F.photo)
async def wa5(message: Message, state: FSMContext):
    await state.update_data(overview_file_id=message.photo[-1].file_id, content_file_ids=[])
    await state.set_state(WeeklyAnalyticsFlow.content_screen)
    await message.answer(
        "Выберите сразу все скрины лучших постов за неделю и отправьте их одним альбомом.\n\n"
        "Когда всё загрузите, нажмите «✅ Все лучшие посты загружены».\n"
        "Если публикаций не было, нажмите «🚫 Постов не было».",
        reply_markup=content_screens_done_kb("weekly_content_done", "weekly_no_posts"),
    )
@router.message(WeeklyAnalyticsFlow.overview_screen)
async def wa5_bad(message: Message): await message.answer("Нужно отправить изображение.")
@router.message(WeeklyAnalyticsFlow.content_screen, F.photo)
async def wa6(message: Message, state: FSMContext):
    await _store_content_photo(message, state, "weekly_content_done")

@router.callback_query(F.data == "weekly_content_done")
async def weekly_content_done(callback: CallbackQuery, state: FSMContext):
    data = await state.get_data()
    files = list(data.get("content_file_ids") or [])
    if not files:
        await callback.answer("Сначала загрузите хотя бы один скрин.", show_alert=True)
        return
    await state.update_data(content_file_id=files)
    await _telegram_screen_or_finish(callback.message, state, False)
    await callback.answer()


@router.callback_query(F.data == "weekly_no_posts")
async def weekly_no_posts(callback: CallbackQuery, state: FSMContext):
    if not await is_admin(callback.from_user.id, router):
        return
    if await state.get_state() != WeeklyAnalyticsFlow.content_screen.state:
        await callback.answer("Этот шаг уже завершён.", show_alert=True)
        return
    await _continue_without_best_posts(callback.message, state, baseline=False)
    await callback.answer("Отмечено: постов не было")


@router.message(WeeklyAnalyticsFlow.content_screen)
async def wa6_bad(message: Message, state: FSMContext):
    if _means_no_posts(message.text):
        await _continue_without_best_posts(message, state, baseline=False)
        return
    await message.answer(
        "Отправьте скрин лучшего поста, нажмите кнопку завершения после загрузки "
        "или выберите «🚫 Постов не было».",
        reply_markup=content_screens_done_kb("weekly_content_done", "weekly_no_posts"),
    )

async def _finish_weekly(message:Message,state:FSMContext,telegram_file_id=None):
    d=await state.get_data()
    d["telegram_file_id"]=telegram_file_id
    # Legacy DB compatibility only; applications are no longer requested or reported.
    d["applications"]=0
    if d.get("analytics_week_start") and d.get("analytics_week_end"):
        start = date.fromisoformat(d["analytics_week_start"])
        end = date.fromisoformat(d["analytics_week_end"])
    else:
        today = datetime.now(SETTINGS.tz).date()
        start = today - timedelta(days=today.weekday())
        end = start + timedelta(days=6)
    workflow_week_raw = d.get("monday_workflow_week")
    await DB.save_weekly_analytics(d["client_id"],start.isoformat(),end.isoformat(),d); await DB.log_event(d["client_id"],"weekly_analytics_saved",{"week_start":start.isoformat()})
    await topic_log(message.bot,DB,SETTINGS.work_group_id,d["client_id"],"📈 Администратор внёс недельную статистику.")
    views_growth = int(d.get("views", 0))
    total_views = int(d.get("total_views", 0))
    threads_growth = int(d.get("threads_followers_growth", 0))
    telegram_growth = int(d.get("telegram_followers_growth", 0))
    show_telegram = await _state_tracks_telegram(state)
    await state.clear()
    await message.answer(
        f"Статистика сохранена за {fmt(start)}–{fmt(end)} ✅\n\n"
        f"👀 Общие просмотры: {total_views:,}\n"
        f"📈 Изменение просмотров за неделю: {views_growth:+,}\n"
        f"👥 Threads: {d['threads_followers']:,} ({threads_growth:+,})\n"
        + (f"📣 Telegram: {d['telegram_followers']:,} ({telegram_growth:+,})" if show_telegram else ""),
        reply_markup=admin_menu(),
    )
    if workflow_week_raw:
        await send_content_question(
            message.bot,
            DB,
            SETTINGS,
            d["client_id"],
            parse_week_start(workflow_week_raw),
        )
@router.message(WeeklyAnalyticsFlow.telegram_screen,F.photo)
async def wa7(message: Message, state: FSMContext): await _finish_weekly(message, state, message.photo[-1].file_id)
@router.callback_query(F.data=="weekly_skip_tg")
async def weekly_skip(callback:CallbackQuery,state:FSMContext): await _finish_weekly(callback.message,state,None); await callback.answer()
@router.message(WeeklyAnalyticsFlow.telegram_screen)
async def wa7_bad(message: Message): await message.answer("Отправьте изображение или нажмите «Пропустить».",reply_markup=skip_photo_kb("weekly_skip_tg"))


@router.callback_query(F.data.startswith("monday_content_yes:"))
async def monday_content_yes(callback: CallbackQuery):
    if not await is_admin(callback.from_user.id, router):
        return
    _, cid_raw, week_raw = callback.data.split(":", 2)
    try:
        cid = int(cid_raw)
        week_start = parse_week_start(week_raw)
    except ValueError:
        await callback.answer("Задача повреждена. Запустите план заново.", show_alert=True)
        return
    if await DB.weekly_content_done(cid, week_start.isoformat()):
        await callback.answer("Уже отмечено ✅")
        return
    client = await DB.get_client(cid)
    if not client:
        await callback.answer("Клиент не найден.", show_alert=True)
        return
    await DB.mark_weekly_content_done(cid, week_start.isoformat())
    content_start, content_end = content_week_for(week_start)
    await DB.log_event(cid, "weekly_content_done", {"week_start": week_start.isoformat()})
    await topic_log(
        callback.bot,
        DB,
        SETTINGS.work_group_id,
        cid,
        f"✅ Контент на неделю {period_text(content_start, content_end)} подготовлен.",
    )
    await callback.answer("Контент отмечен ✅")
    await callback.message.answer(f"✅ <b>{client['name']}</b>: контент готов. Перехожу к следующему клиенту.")
    await send_next_monday_task(callback.bot, DB, SETTINGS, week_start)


@router.callback_query(F.data.startswith("monday_content_no:"))
async def monday_content_no(callback: CallbackQuery):
    if not await is_admin(callback.from_user.id, router):
        return
    await callback.answer("Не переключаюсь. Закончи контент и нажми «Да».", show_alert=True)

@router.callback_query(F.data.startswith("weekly_stats:"))
async def weekly_start(callback: CallbackQuery, state: FSMContext):
    # Legacy callback: use the same cumulative-account flow as the current
    # "Обновить статистику" button, so old Telegram cards cannot reset comparisons to zero.
    if not await is_admin(callback.from_user.id, router):
        return
    cid = int(callback.data.split(":")[1])
    await _begin_weekly_analytics(callback, state, cid)

async def _num(message: Message, state: FSMContext, key: str, next_state, prompt: str):
    try: value = int((message.text or "").replace(" ", ""))
    except ValueError: await message.answer("Введите целое число:"); return
    await state.update_data(**{key: value}); await state.set_state(next_state); await message.answer(prompt)

@router.message(WeeklyStatsFlow.views)
async def ws1(m: Message,s: FSMContext): await _num(m,s,"views",WeeklyStatsFlow.likes,"Лайки:")
@router.message(WeeklyStatsFlow.likes)
async def ws2(m: Message,s: FSMContext): await _num(m,s,"likes",WeeklyStatsFlow.replies,"Ответы:")
@router.message(WeeklyStatsFlow.replies)
async def ws3(m: Message,s: FSMContext): await _num(m,s,"replies",WeeklyStatsFlow.reposts,"Репосты:")
@router.message(WeeklyStatsFlow.reposts)
async def ws4(m: Message,s: FSMContext): await _num(m,s,"reposts",WeeklyStatsFlow.quotes,"Цитирования:")
@router.message(WeeklyStatsFlow.quotes)
async def ws5(m: Message,s: FSMContext): await _num(m,s,"quotes",WeeklyStatsFlow.new_followers,"Новые подписчики:")
@router.message(WeeklyStatsFlow.new_followers)
async def ws6(m: Message,s: FSMContext):
    if await _state_tracks_telegram(s):
        await _num(m,s,"new_followers",WeeklyStatsFlow.telegram_clicks,"Переходы в Telegram:")
    else:
        await s.update_data(telegram_clicks=0)
        await _num(m,s,"new_followers",WeeklyStatsFlow.best_post,"Лучшая ветка или -:")
@router.message(WeeklyStatsFlow.telegram_clicks)
async def ws7(m: Message,s: FSMContext): await _num(m,s,"telegram_clicks",WeeklyStatsFlow.best_post,"Лучшая ветка или -:")
@router.message(WeeklyStatsFlow.best_post)
async def ws8(m: Message,s: FSMContext): await s.update_data(best_post=None if m.text=="-" else m.text); await s.set_state(WeeklyStatsFlow.manager_comment); await m.answer("Комментарий менеджера или -:")
@router.message(WeeklyStatsFlow.manager_comment)
async def ws9(m: Message,s: FSMContext):
    d=await s.get_data(); d["manager_comment"]=None if m.text=="-" else m.text; today=date.today(); start=today-timedelta(days=today.weekday()); end=start+timedelta(days=6); await DB.save_weekly_stats(d["client_id"],start.isoformat(),end.isoformat(),d); await topic_log(m.bot,DB,SETTINGS.work_group_id,d["client_id"],"📈 Администратор внёс недельную статистику."); await s.clear(); await m.answer("Статистика сохранена ✅",reply_markup=admin_menu())




@router.callback_query(F.data.startswith("client_terms:"))
async def client_terms_start(callback: CallbackQuery, state: FSMContext):
    if not await is_admin(callback.from_user.id, router):
        return
    cid = int(callback.data.split(":")[1])
    c = await DB.get_client(cid)
    if not c:
        await callback.answer("Клиент не найден", show_alert=True)
        return
    price_text = f"{c['service_price']:,}".replace(",", " ") + " ₽/мес." if c["service_price"] else "—"
    await state.clear()
    await state.update_data(client_id=cid)
    await state.set_state(ClientTermsFlow.services)
    await callback.message.answer(
        "<b>Услуги и стоимость</b>\n\n"
        f"Сейчас:\nУслуги: {c['services'] or '—'}\nСтоимость: {price_text}\n\n"
        "Введите новый список услуг:"
    )
    await callback.answer()


@router.message(ClientTermsFlow.services)
async def client_terms_services(message: Message, state: FSMContext):
    services = (message.text or "").strip()
    if len(services) < 3:
        await message.answer("Опишите услуги чуть подробнее.")
        return
    await state.update_data(services=services)
    await state.set_state(ClientTermsFlow.service_price)
    await message.answer("Введите новую стоимость в месяц, например: 30000")


@router.message(ClientTermsFlow.service_price)
async def client_terms_price(message: Message, state: FSMContext):
    raw=(message.text or "").strip().lower().replace(" ","").replace("₽","").replace("рублей","").replace("руб.","").replace("руб","")
    if not raw.isdigit() or int(raw)<=0:
        await message.answer("Введите стоимость числом, например: 30000")
        return
    await state.update_data(service_price=int(raw))
    await state.set_state(ClientTermsFlow.billing_start)
    await message.answer("📅 Введите дату начала первого расчётного периода клиента.\nФормат: ДД.ММ.ГГГГ\nНапример: 15.08.2026")


@router.message(ClientTermsFlow.billing_start)
async def client_terms_billing(message: Message, state: FSMContext):
    try:
        dt=datetime.strptime((message.text or "").strip(), "%d.%m.%Y").date()
    except ValueError:
        await message.answer("Введите дату в формате ДД.ММ.ГГГГ, например: 15.08.2026")
        return
    data=await state.get_data(); cid=int(data["client_id"]); iso=dt.isoformat(); price=int(data["service_price"])
    await DB.update_client_terms(cid,data["services"],price,iso)
    await DB.log_event(cid,"client_terms_updated",{"services":data["services"],"service_price":price,"billing_start":iso})
    c=await DB.get_client(cid)
    if c["telegram_id"]:
        kb=InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="📑 Открыть документы",callback_data="docs_begin")]])
        try:
            await message.bot.send_message(c["telegram_id"],"📑 <b>Обновлены условия проекта</b>\n\nСформирован новый договор. Ознакомьтесь и подтвердите документы.",reply_markup=kb)
        except Exception:
            import logging; logging.exception("Не удалось отправить документы")
    await state.clear()
    await message.answer("Условия клиента обновлены ✅\n\n"+card_text(c),reply_markup=client_card_kb(c["id"],c["topic_id"],SETTINGS.work_group_id))


@router.callback_query(F.data.startswith("client_contract_preview:"))
async def client_contract_preview(callback: CallbackQuery):
    if not await is_admin(callback.from_user.id, router):
        return
    cid = int(callback.data.split(":")[1])
    c = await DB.get_client(cid)
    if not c:
        await callback.answer("Клиент не найден", show_alert=True)
        return
    if not c["services"] or not c["service_price"] or not c["billing_start"]:
        await callback.answer("Сначала заполните услуги и стоимость", show_alert=True)
        return

    signer = c["legal_name"] or c["name"]
    path = temp_pdf(f"contract_preview_{cid}_")
    try:
        generate_contract_pdf(c, signer, SETTINGS, path, draft=True)
        await callback.message.answer_document(
            __import__("aiogram.types", fromlist=["FSInputFile"]).FSInputFile(path),
            caption="📄 Предварительный просмотр договора"
        )
    finally:
        try:
            __import__("os").remove(path)
        except OSError:
            pass
    await callback.answer()


@router.callback_query(F.data.startswith("client_docs_send:"))
async def client_docs_send(callback: CallbackQuery):
    if not await is_admin(callback.from_user.id, router):
        return
    cid = int(callback.data.split(":")[1])
    c = await DB.get_client(cid)
    if not c:
        await callback.answer("Клиент не найден", show_alert=True)
        return
    if not c["telegram_id"]:
        await callback.answer("Клиент ещё не подключён к боту", show_alert=True)
        return
    if not c["services"] or not c["service_price"] or not c["billing_start"]:
        await callback.answer("Сначала заполните услуги и стоимость", show_alert=True)
        return

    kb = InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="📑 Открыть документы", callback_data="docs_begin")
    ]])
    await callback.bot.send_message(
        c["telegram_id"],
        "📑 Для вас подготовлены документы по проекту. "
        "Откройте их, проверьте условия и подтвердите.",
        reply_markup=kb,
    )
    await topic_log(
        callback.bot, DB, SETTINGS.work_group_id, cid,
        "📨 Документы вручную направлены клиенту на подтверждение."
    )
    await callback.answer("Отправлено ✅")



@router.callback_query(F.data.startswith("client_act:"))
async def client_act_start(callback: CallbackQuery, state: FSMContext):
    if not await is_admin(callback.from_user.id, router):
        return

    cid = int(callback.data.split(":")[1])
    c = await DB.get_client(cid)
    if not c:
        await callback.answer("Клиент не найден", show_alert=True)
        return
    if not c["billing_start"]:
        await callback.answer("Не указана дата расчётного периода", show_alert=True)
        return

    completed = latest_completed_period(c["billing_start"])
    if not completed:
        await callback.answer("Первый расчётный период ещё не завершён", show_alert=True)
        return

    start_date, end_date, _ = completed
    await state.clear()
    await state.update_data(
        client_id=cid,
        period_start=start_date.isoformat(),
        period_end=end_date.isoformat(),
    )
    await state.set_state(ActFlow.content)
    await callback.message.answer(
        f"<b>Акт за период {fmt(start_date)}–{fmt(end_date)}</b>\n\n"
        "Напишите, какие услуги фактически указываем в акте.\n\n"
        "Например:\n"
        "1. Создание и передача веток (постов) для Threads.\n"
        "2. Подготовка и предоставление еженедельной аналитики."
    )
    await callback.answer()


@router.message(ActFlow.content)
async def client_act_content(message: Message, state: FSMContext):
    services_text = (message.text or "").strip()
    if len(services_text) < 10:
        await message.answer("Опишите содержание акта чуть подробнее.")
        return

    data = await state.get_data()
    cid = int(data["client_id"])
    c = await DB.get_client(cid)
    if not c:
        await state.clear()
        await message.answer("Клиент не найден.")
        return

    await state.update_data(services_text=content_service_text(services_text))
    await _ask_act_count(message, state, c)


async def _ask_act_count(message, state, client):
    data = await state.get_data()
    await state.update_data(suggested_count=None)
    await state.set_state(ActFlow.prepared_count)
    text = "Сколько веток создано за период " + data["period_start"] + " — " + data["period_end"] + "?\n\n"
    keyboard = None
    if client["sheet_url"]:
        try:
            info = await SHEETS.count_content(client["sheet_url"], date.fromisoformat(data["period_start"]), date.fromisoformat(data["period_end"]))
            count = info["count"]
            await state.update_data(suggested_count=count)
            text += f"В контент-плане найдено строк с текстом за этот период: {count}.\n"
            text += "Проверьте, что это завершённые ветки, а не черновики. Подтвердите число или введите правильное."
            if info["invalid_dates"]:
                text += f"\nСтрок с текстом и нераспознанной датой: {info['invalid_dates']} — они не включены в подсчёт."
            keyboard = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text=f"✅ Подтвердить: {count}",callback_data="act_count_confirm")]])
        except Exception:
            text += "Контент-план сейчас прочитать не удалось. Введите фактическое количество созданных веток числом."
    else:
        text += "Контент-план не подключён. Введите фактическое количество созданных веток числом."
    await message.answer(text, reply_markup=keyboard, parse_mode=None)


@router.callback_query(ActFlow.prepared_count, F.data == "act_count_confirm")
async def act_count_confirm(callback: CallbackQuery, state: FSMContext):
    if not await is_admin(callback.from_user.id, router): return
    data = await state.get_data()
    count = data.get("suggested_count")
    if count is None:
        await callback.answer("Введите количество числом", show_alert=True); return
    await callback.answer()
    await _finish_act_with_count(callback.message, state, count)


@router.message(ActFlow.prepared_count)
async def act_count_input(message: Message, state: FSMContext):
    if not await is_admin(message.from_user.id, router): return
    raw = (message.text or "").strip().replace(" ", "")
    if not raw.isascii() or not raw.isdigit() or len(raw) > 7:
        await message.answer("Введите целое неотрицательное число созданных веток."); return
    await _finish_act_with_count(message, state, int(raw))


async def _finish_act_with_count(message, state, count):
    data = await state.get_data()
    cid = int(data["client_id"])
    c = await DB.get_client(cid)
    if not c:
        await state.clear(); await message.answer("Клиент не найден"); return
    services_text = data["services_text"]
    results = await DB.act_results(cid, data["period_start"], data["period_end"])
    results["prepared_posts"] = count
    results["prepared_posts_source"] = "admin_confirmed"
    act = await DB.save_service_act(
        cid,
        data["period_start"],
        data["period_end"],
        services_text,
        int(c["service_price"] or 0),
        results,
    )
    await state.clear()

    path = temp_pdf(f"act_preview_{act['id']}_")
    try:
        generate_act_pdf(c, act, SETTINGS, path, signed=False)
        FSInputFile = __import__("aiogram.types", fromlist=["FSInputFile"]).FSInputFile
        await message.answer_document(
            FSInputFile(path),
            caption=(
                f"🧾 <b>Предварительный просмотр акта</b>\n"
                f"Период: {act['period_start']}–{act['period_end']}\n"
                f"Стоимость: {act['amount']:,} ₽"
            ),
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(text="📨 Отправить клиенту", callback_data=f"act_send:{act['id']}")],
                [InlineKeyboardButton(text="✏️ Изменить содержание", callback_data=f"act_edit:{act['id']}")],
                [InlineKeyboardButton(text="🔢 Изменить количество веток", callback_data=f"act_count_edit:{act['id']}")],
            ]),
        )
    finally:
        try:
            __import__("os").remove(path)
        except OSError:
            pass


@router.callback_query(F.data.startswith("act_count_edit:"))
async def act_count_edit(callback: CallbackQuery, state: FSMContext):
    if not await is_admin(callback.from_user.id, router): return
    act = await DB.get_service_act(int(callback.data.split(":")[1]))
    if not act or act["status"] == "signed":
        await callback.answer("Акт не найден или уже подписан", show_alert=True); return
    client = await DB.get_client(act["client_id"])
    if not client:
        await callback.answer("Клиент не найден", show_alert=True); return
    await state.clear()
    await state.update_data(client_id=act["client_id"], period_start=act["period_start"], period_end=act["period_end"], services_text=content_service_text(act["services_text"]))
    await callback.answer()
    await _ask_act_count(callback.message, state, client)


@router.callback_query(F.data.startswith("act_edit:"))
async def act_edit(callback: CallbackQuery, state: FSMContext):
    act_id = int(callback.data.split(":")[1])
    act = await DB.get_service_act(act_id)
    if not act:
        await callback.answer("Акт не найден", show_alert=True)
        return

    await state.clear()
    await state.update_data(
        client_id=act["client_id"],
        period_start=act["period_start"],
        period_end=act["period_end"],
    )
    await state.set_state(ActFlow.content)
    await callback.message.answer(
        "Введите новое содержание акта:\n\n"
        f"Сейчас:\n{act['services_text']}"
    )
    await callback.answer()


@router.callback_query(F.data.startswith("act_send:"))
async def act_send(callback: CallbackQuery):
    if not await is_admin(callback.from_user.id, router):
        return

    act_id = int(callback.data.split(":")[1])
    act = await DB.get_service_act(act_id)
    if not act:
        await callback.answer("Акт не найден", show_alert=True)
        return
    c = await DB.get_client(act["client_id"])
    if not c or not c["telegram_id"]:
        await callback.answer("Клиент ещё не подключён к боту", show_alert=True)
        return
    if not await DB.documents_fully_accepted(c["id"]):
        await callback.answer("Сначала клиент должен подписать договор", show_alert=True)
        return

    path = temp_pdf(f"act_{act_id}_")
    try:
        generate_act_pdf(c, act, SETTINGS, path, signed=False)
        FSInputFile = __import__("aiogram.types", fromlist=["FSInputFile"]).FSInputFile
        sent = await callback.bot.send_document(
            chat_id=c["telegram_id"],
            document=FSInputFile(path),
            caption=(
                f"🧾 <b>Акт оказанных услуг</b>\n"
                f"Период: {act['period_start']}–{act['period_end']}\n\n"
                "Ознакомьтесь с PDF и подтвердите приёмку услуг."
            ),
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(text="✅ Подписать акт", callback_data=f"act_accept:{act_id}")],
                [InlineKeyboardButton(text="💬 Есть замечания", callback_data=f"act_remark:{act_id}")],
            ]),
        )
        await DB.set_service_act_sent(act_id, sent.document.file_id)
        await DB.log_event(c["id"], "service_act_sent", {"act_id": act_id})
        await topic_log(
            callback.bot, DB, SETTINGS.work_group_id, c["id"],
            f"🧾 Клиенту отправлен акт № {act['act_number']} за период "
            f"{act['period_start']}–{act['period_end']}."
        )
    finally:
        try:
            __import__("os").remove(path)
        except OSError:
            pass

    await callback.answer("Акт отправлен ✅")


@router.callback_query(F.data.startswith("client_docs:"))
async def client_docs_start(callback: CallbackQuery, state: FSMContext):
    if not await is_admin(callback.from_user.id, router):
        return
    cid = int(callback.data.split(":")[1])
    c = await DB.get_client(cid)
    if not c:
        await callback.answer("Клиент не найден", show_alert=True)
        return

    consent = await DB.get_client_consent(cid)
    contract_ok = bool(consent and consent["contract_accepted_at"])
    pd_ok = bool(consent and consent["pd_consent_at"])

    status = (
        f"Услуги: {c['services'] or '—'}\n"
        f"Стоимость: {f'{c['service_price']:,}'.replace(',', ' ') + ' ₽/мес.' if c['service_price'] else '—'}\n"
        f"ФИО клиента: {c['legal_name'] or 'клиент ещё не подтвердил'}\n\n"
        f"Договор: {'✅ подписан' if contract_ok else '⏳ не подписан'}\n"
        f"Согласие ПД: {'✅ получено' if pd_ok else '⏳ не получено'}"
    )

    buttons = [
        [InlineKeyboardButton(text="👁 Просмотреть договор", callback_data=f"client_contract_preview:{cid}")],
        [InlineKeyboardButton(text="📨 Отправить на подписание", callback_data=f"client_docs_send:{cid}")],
        [InlineKeyboardButton(text="📄 Загрузить договор вручную", callback_data=f"client_docs_contract:{cid}")],
        [InlineKeyboardButton(text="🔐 Загрузить политику вручную", callback_data=f"client_docs_policy:{cid}")],
    ]
    await callback.message.answer(
        f"<b>Документы клиента</b>\n\n{status}",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=buttons),
    )
    await callback.answer()


@router.callback_query(F.data.startswith("client_docs_contract:"))
async def client_docs_contract(callback: CallbackQuery, state: FSMContext):
    cid = int(callback.data.split(":")[1])
    await state.clear()
    await state.update_data(client_id=cid)
    await state.set_state(ClientDocsFlow.contract)
    await callback.message.answer("Пришлите договор PDF-файлом:")
    await callback.answer()


@router.message(ClientDocsFlow.contract, F.document)
async def client_docs_contract_save(message: Message, state: FSMContext):
    doc = message.document
    if not doc or (doc.mime_type and doc.mime_type != "application/pdf"):
        await message.answer("Нужен PDF-файл договора.")
        return
    data = await state.get_data()
    cid = data["client_id"]
    await DB.set_client_documents(cid, contract_file_id=doc.file_id)
    await DB.log_event(cid, "contract_uploaded")
    await topic_log(message.bot, DB, SETTINGS.work_group_id, cid, "📄 Договор загружен/обновлён. Требуется подтверждение клиента.")
    await state.clear()
    await message.answer("Договор сохранён ✅\nПредыдущее подтверждение клиента, если было, сброшено.", reply_markup=admin_menu())


@router.message(ClientDocsFlow.contract)
async def client_docs_contract_bad(message: Message):
    await message.answer("Пришлите договор именно PDF-файлом.")


@router.callback_query(F.data.startswith("client_docs_policy:"))
async def client_docs_policy(callback: CallbackQuery, state: FSMContext):
    cid = int(callback.data.split(":")[1])
    await state.clear()
    await state.update_data(client_id=cid)
    await state.set_state(ClientDocsFlow.policy)
    await callback.message.answer("Пришлите политику обработки персональных данных PDF-файлом:")
    await callback.answer()


@router.message(ClientDocsFlow.policy, F.document)
async def client_docs_policy_save(message: Message, state: FSMContext):
    doc = message.document
    if not doc or (doc.mime_type and doc.mime_type != "application/pdf"):
        await message.answer("Нужен PDF-файл политики.")
        return
    data = await state.get_data()
    cid = data["client_id"]
    await DB.set_client_documents(cid, policy_file_id=doc.file_id)
    await DB.log_event(cid, "policy_uploaded")
    await topic_log(message.bot, DB, SETTINGS.work_group_id, cid, "🔐 Политика загружена/обновлена. Требуется подтверждение клиента.")
    await state.clear()
    await message.answer("Политика сохранена ✅\nПредыдущее подтверждение клиента, если было, сброшено.", reply_markup=admin_menu())


@router.message(ClientDocsFlow.policy)
async def client_docs_policy_bad(message: Message):
    await message.answer("Пришлите политику именно PDF-файлом.")


async def show_members(message, client_id):
    from html import escape
    c = await DB.get_client(client_id)
    if not c:
        await message.answer("Клиент не найден")
        return
    members = await DB.list_members(client_id)
    lines = [f"👥 <b>{escape(c['name'])}</b>", "Ветки: " + ("всем участникам" if c['posts_audience']=='all' else "только ответственному")]
    buttons = []
    for m in members:
        uid = m['telegram_id']
        label = m['display_name'] or str(uid)
        lines.append(f"{'⭐' if uid == c['responsible_id'] else '👤'} {escape(label)} ({uid})")
        if uid != c['responsible_id']:
            buttons.append([InlineKeyboardButton(text=f"⭐ Назначить: {label}"[:60], callback_data=f"member_owner:{client_id}:{uid}")])
        if uid not in (c['telegram_id'], c['responsible_id']):
            buttons.append([InlineKeyboardButton(text=f"Удалить: {label}"[:60], callback_data=f"member_remove:{client_id}:{uid}")])
    buttons += [
        [InlineKeyboardButton(text="Всем",callback_data=f"member_mode:{client_id}:all"), InlineKeyboardButton(text="Ответственному",callback_data=f"member_mode:{client_id}:responsible")],
        [InlineKeyboardButton(text="🔗 Пригласить участника",callback_data=f"client_invite:{client_id}")],
        [InlineKeyboardButton(text="🔄 Обновить",callback_data=f"members:{client_id}")],
    ]
    await message.answer("\n".join(lines),reply_markup=InlineKeyboardMarkup(inline_keyboard=buttons))


@router.callback_query(F.data.startswith("members:"))
async def members_view(callback: CallbackQuery):
    if not await is_admin(callback.from_user.id, router): return
    await callback.answer()
    await show_members(callback.message, int(callback.data.split(':')[1]))


@router.callback_query(F.data.startswith("member_"))
async def members_change(callback: CallbackQuery):
    if not await is_admin(callback.from_user.id, router): return
    action, cid, value = callback.data.split(':')
    cid = int(cid)
    try:
        if action == 'member_mode': await DB.set_posts_audience(cid, value)
        elif action == 'member_owner': await DB.set_responsible(cid, int(value))
        elif action == 'member_remove': await DB.remove_member(cid, int(value))
    except ValueError as exc:
        await callback.answer(str(exc), show_alert=True)
        return
    await callback.answer("Сохранено")
    await show_members(callback.message, cid)
