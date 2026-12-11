"""
Импорт PDF-отчёта «Касса» в архив — сценарий в боте.

Пользователь (владелец/админ филиала) присылает боту PDF (свой же отчёт,
сгенерированный ранее через /pdf). Бот:
  1. скачивает и парсит его (pdf_importer.parse_kassa_pdf),
  2. пытается определить филиал по имени администратора из PDF
     (сверяя с sessions.get_branch_admin_names по всем филиалам) —
     если однозначно не получилось, просит выбрать филиал кнопками,
  3. показывает сводку и просит подтверждения (предупреждает, если день
     с такой датой уже есть в архиве — импорт его перезапишет),
  4. по подтверждению — sessions.overwrite_archive_day(...).

Ничего не пишет в архив без явного подтверждения пользователя.
"""
import asyncio

from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import ContextTypes

from config import BRANCHES
from sessions import (get_branch_admin_names, load_archive, overwrite_archive_day,
                      overwrite_archive_days)
from handlers.admin import is_allowed, get_role, get_current_branch
from pdf_importer import parse_kassa_pdf, PdfImportError
import pdf_zip_importer as zimp

_PENDING_KEY = "pdf_import_pending"


def _guess_branches(admin_name: str) -> list[str]:
    if not admin_name:
        return []
    return [b for b in BRANCHES if admin_name in get_branch_admin_names(b)]


def _summary_text(day: dict, branch: str | None) -> str:
    cars = day["cars"]
    total = sum(c["price"] for c in cars) + sum(p["price"] for p in day["products"])
    lines = [
        "📄 *Найден отчёт «Касса»*",
        f"📅 Дата: *{day['date']}*",
        f"🏢 Филиал: *{branch or '— не определён, выбери ниже —'}*",
        f"🚗 Машин: {len(cars)}" + (f" | 🧴 Товаров: {len(day['products'])}" if day["products"] else ""),
        f"💰 Выручка (без вычета скидок): {total}₽",
    ]
    if day["fixed_rates"]:
        sal = ";  ".join(f"{e} — {s}₽" for e, s in day["fixed_rates"].items())
        lines.append(f"👷 Зарплаты мойщиков: {sal}")
    if day["admin_name"]:
        lines.append(f"🧑‍💼 Администратор: {day['admin_name']} — {day['admin_fixed_rate']}₽")
    if day["expenses"]:
        lines.append(f"💸 Расходы: {sum(e['amount'] for e in day['expenses'])}₽")
    if day["incomes"]:
        lines.append(f"➕ Доходы: {sum(i['amount'] for i in day['incomes'])}₽")
    for w in day.get("_warnings", []):
        lines.append(w)
    return "\n".join(lines)


async def handle_pdf_document(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.effective_user.id
    if not is_allowed(user_id):
        return  # тихо игнорируем — как и остальной бот для неавторизованных

    branch_ctx = get_current_branch(context)
    role = get_role(user_id, branch_ctx)
    if role not in ("owner", "admin"):
        await update.message.reply_text(
            "⛔ Импорт PDF в архив доступен только владельцу или администратору филиала.")
        return

    doc = update.message.document
    if not doc or not (doc.file_name or "").lower().endswith(".pdf"):
        return

    status = await update.message.reply_text("⏳ Читаю PDF…")
    try:
        tg_file = await context.bot.get_file(doc.file_id)
        file_bytes = bytes(await tg_file.download_as_bytearray())
    except Exception as e:
        await status.edit_text(f"❌ Не удалось скачать файл: {e}")
        return

    try:
        day = parse_kassa_pdf(file_bytes)
    except PdfImportError as e:
        await status.edit_text(f"❌ {e}")
        return
    except Exception as e:
        await status.edit_text(f"❌ Не получилось разобрать PDF: {e}")
        return

    candidates = _guess_branches(day.get("_admin_name_hint") or "")

    context.user_data[_PENDING_KEY] = day

    if len(candidates) == 1:
        day["branch"] = candidates[0]
        await status.delete()
        await _ask_confirm(update.message, context, day)
    else:
        await status.delete()
        note = ("не нашёл филиал, где " + (day.get("_admin_name_hint") or "этот админ") + " числится администратором"
                if not candidates else "нашлось несколько филиалов с таким админом")
        buttons = [[InlineKeyboardButton(b, callback_data=f"impbr_{b}")] for b in BRANCHES]
        buttons.append([InlineKeyboardButton("❌ Отмена", callback_data="impcancel")])
        await update.message.reply_text(
            _summary_text(day, None) + f"\n\n🏢 Не смог определить филиал автоматически ({note}) — выбери вручную:",
            parse_mode="Markdown",
            reply_markup=InlineKeyboardMarkup(buttons))


async def _ask_confirm(message, context: ContextTypes.DEFAULT_TYPE, day: dict):
    branch = day["branch"]
    archive = load_archive()
    exists = branch in archive and day["date"] in archive[branch]
    text = _summary_text(day, branch)
    if exists:
        text += f"\n\n⚠️ *День {day['date']} уже есть в архиве филиала «{branch}» — импорт полностью его перезапишет.*"
    buttons = InlineKeyboardMarkup([[
        InlineKeyboardButton("✅ Сохранить в архив", callback_data="impconfirm"),
        InlineKeyboardButton("❌ Отмена", callback_data="impcancel"),
    ]])
    await message.reply_text(text, parse_mode="Markdown", reply_markup=buttons)


async def cb_import_branch(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    day = context.user_data.get(_PENDING_KEY)
    if not day:
        await query.edit_message_text("⚠️ Данные импорта устарели, пришли PDF ещё раз.")
        return
    branch = query.data.replace("impbr_", "")
    day["branch"] = branch
    await query.message.delete()
    await _ask_confirm(query.message, context, day)


async def cb_import_confirm(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    day = context.user_data.pop(_PENDING_KEY, None)
    if not day:
        await query.edit_message_text("⚠️ Данные импорта устарели, пришли PDF ещё раз.")
        return

    branch = day["branch"]
    day.pop("_warnings", None)
    day.pop("_admin_name_hint", None)

    overwrite_archive_day(branch, day["date"], day)

    try:
        from history_log import log_action
        log_action(branch, "pdf_import", update.effective_user.id,
                    update.effective_user.full_name, details=f"дата {day['date']}")
    except Exception:
        pass

    await query.edit_message_text(
        f"✅ День *{day['date']}* филиала *{branch}* сохранён в архив из PDF.",
        parse_mode="Markdown")


async def cb_import_cancel(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    context.user_data.pop(_PENDING_KEY, None)
    await query.edit_message_text("🚫 Импорт отменён.")


# ═══════════════════════════════════════════════════════════════════════════
#  Пакетный импорт: ZIP с несколькими PDF (10, 30, 100 отчётов за раз)
# ═══════════════════════════════════════════════════════════════════════════
# Тот же принцип, что и для одного PDF: ничего не пишется в архив без явного
# подтверждения. Но подтверждение ОДНО на весь пакет, а не по кнопке на каждый
# файл: бот разбирает все PDF, показывает общую сводку и спрашивает один раз.

_ZIP_KEY = "pdf_zip_pending"
_MAX_LIST_LINES = 40     # строк со списком дней в сообщении (лимит Telegram 4096 символов)
_MAX_ERR_LINES = 12


def _can_import_to(user_id: int, branch: str) -> bool:
    return get_role(user_id, branch) in ("owner", "admin")


def _clip(lines: list[str], limit: int) -> list[str]:
    if len(lines) <= limit:
        return lines
    return lines[:limit] + [f"… и ещё {len(lines) - limit}"]


async def _safe_edit(msg, text: str):
    try:
        await msg.edit_text(text)
    except Exception:
        pass


async def handle_zip_document(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.effective_user.id
    if not is_allowed(user_id):
        return
    # Импорт доступен владельцу и администратору хотя бы одного филиала.
    # Права на КОНКРЕТНЫЕ филиалы проверяются ниже по каждому дню отдельно.
    if not any(_can_import_to(user_id, b) for b in BRANCHES):
        await update.message.reply_text(
            "⛔ Импорт PDF в архив доступен только владельцу или администратору филиала.")
        return

    doc = update.message.document
    if not doc or not (doc.file_name or "").lower().endswith(".zip"):
        return
    if doc.file_size and doc.file_size > zimp.MAX_ZIP_BYTES:
        await update.message.reply_text(
            f"❌ Архив больше {zimp.MAX_ZIP_BYTES // (1024 * 1024)} МБ — Telegram не даёт боту "
            f"скачивать файлы крупнее. Раздели его на несколько архивов.")
        return

    status = await update.message.reply_text("⏳ Скачиваю архив…")
    try:
        tg_file = await context.bot.get_file(doc.file_id)
        zip_bytes = bytes(await tg_file.download_as_bytearray())
    except Exception as e:
        await status.edit_text(f"❌ Не удалось скачать файл: {e}")
        return

    loop = asyncio.get_running_loop()

    def _progress(i: int, n: int):
        if i % 5 == 0 and i < n:
            asyncio.run_coroutine_threadsafe(_safe_edit(status, f"⏳ Разобрано {i} из {n} PDF…"), loop)

    await _safe_edit(status, "⏳ Читаю PDF из архива…")
    try:
        # разбор PDF — тяжёлая синхронная работа, уводим из event loop,
        # чтобы бот не «замирал» для остальных пользователей
        result = await asyncio.to_thread(zimp.parse_zip, zip_bytes, _progress)
    except zimp.ZipImportError as e:
        await status.edit_text(f"❌ {e}")
        return
    except Exception as e:
        await status.edit_text(f"❌ Не получилось обработать архив: {e}")
        return

    items = result["items"]
    if not items:
        lines = ["❌ Ни один PDF из архива не удалось разобрать."]
        lines += [f"• {n}: {m}" for n, m in result["errors"][:_MAX_ERR_LINES]]
        lines += [f"ℹ️ {n}" for n in result["notes"][:_MAX_ERR_LINES]]
        await status.edit_text("\n".join(lines)[:3900])
        return

    for it in items:
        cands = _guess_branches(it["day"].get("_admin_name_hint") or "")
        it["day"]["branch"] = cands[0] if len(cands) == 1 else None

    context.user_data[_ZIP_KEY] = {
        "items": items, "errors": list(result["errors"]), "notes": list(result["notes"]),
        "skipped": [],  # [(файл, причина)] — то, что бот сам исключил
    }
    await status.delete()
    await _zip_next_step(update.message, context, user_id)


async def _zip_next_step(message, context: ContextTypes.DEFAULT_TYPE, user_id: int):
    pend = context.user_data.get(_ZIP_KEY)
    if not pend:
        return
    unresolved = [it for it in pend["items"] if not it["day"].get("branch")]
    if unresolved:
        buttons = [[InlineKeyboardButton(b, callback_data=f"impzbr_{b}")] for b in BRANCHES]
        buttons.append([InlineKeyboardButton("⏭ Пропустить эти файлы", callback_data="impzskip")])
        buttons.append([InlineKeyboardButton("❌ Отмена", callback_data="impzcancel")])
        names = _clip([f"• {it['file']}" for it in unresolved], 15)
        await message.reply_text(
            f"📦 Разобрано отчётов: {len(pend['items'])}.\n"
            f"🏢 Для {len(unresolved)} из них не удалось определить филиал по имени администратора:\n"
            + "\n".join(names)
            + "\n\nВыбери филиал — он будет применён ко ВСЕМ этим файлам "
              "(остальные уже определены автоматически):",
            reply_markup=InlineKeyboardMarkup(buttons))
        return
    await _zip_confirm_screen(message, context, user_id)


async def _zip_confirm_screen(message, context: ContextTypes.DEFAULT_TYPE, user_id: int):
    pend = context.user_data.get(_ZIP_KEY)
    if not pend:
        return

    ok_items, denied = [], []
    for it in pend["items"]:
        branch = it["day"]["branch"]
        if _can_import_to(user_id, branch):
            ok_items.append(it)
        else:
            denied.append((it["file"], f"нет прав на филиал «{branch}»"))
    final, dup_warns = zimp.dedupe(ok_items)
    pend["final"] = final

    if not final:
        context.user_data.pop(_ZIP_KEY, None)
        lines = ["❌ Нечего сохранять."]
        lines += [f"• {f}: {r}" for f, r in (denied + pend["skipped"] + pend["errors"])[:_MAX_ERR_LINES]]
        await message.reply_text("\n".join(lines)[:3900])
        return

    archive = load_archive()
    overwrites = 0
    lines = []
    total_money = 0
    per_branch: dict[str, int] = {}
    for it in sorted(final, key=lambda x: (x["day"]["branch"], _date_key(x["day"]["date"]))):
        d = it["day"]
        money = sum(c["price"] for c in d["cars"]) + sum(p["price"] for p in d["products"])
        total_money += money
        per_branch[d["branch"]] = per_branch.get(d["branch"], 0) + 1
        exists = d["date"] in archive.get(d["branch"], {})
        overwrites += exists
        lines.append(f"• {d['date']} · {d['branch']} · {len(d['cars'])} маш. · {money}₽"
                     + (" ♻️" if exists else ""))

    head = [
        "📦 Пакетный импорт из ZIP",
        f"✅ К сохранению: {len(final)} дн. · выручка {total_money}₽",
        "🏢 " + "; ".join(f"{b}: {n}" for b, n in per_branch.items()),
    ]
    if overwrites:
        head.append(f"⚠️ ♻️ {overwrites} дн. уже есть в архиве — импорт ПОЛНОСТЬЮ их перезапишет.")
    body = _clip(lines, _MAX_LIST_LINES)

    problems = [f"• {f}: {r}" for f, r in pend["errors"] + pend["skipped"] + denied]
    tail = []
    if problems:
        tail.append(f"\n❌ Не будет импортировано ({len(problems)}):")
        tail += _clip(problems, _MAX_ERR_LINES)
    if dup_warns:
        tail.append("\n⚠️ Дубли внутри архива:")
        tail += _clip([f"• {w}" for w in dup_warns], 6)
    tail += [f"ℹ️ {n}" for n in pend["notes"]]
    n_warn = sum(1 for it in final if it["day"].get("_warnings"))
    if n_warn:
        tail.append(f"ℹ️ У {n_warn} отчётов есть предупреждения разбора (например, скидка лояльности "
                    f"привязана приближённо) — итоговые суммы и зарплаты сохраняются точно.")

    text = "\n".join(head + [""] + body + tail)[:4000]
    buttons = InlineKeyboardMarkup([[
        InlineKeyboardButton(f"✅ Сохранить все ({len(final)})", callback_data="impzconfirm"),
        InlineKeyboardButton("❌ Отмена", callback_data="impzcancel"),
    ]])
    await message.reply_text(text, reply_markup=buttons)


def _date_key(d: str):
    try:
        dd, mm, yy = d.split(".")
        return (int(yy), int(mm), int(dd))
    except Exception:
        return (0, 0, 0)


async def cb_zip_branch(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    pend = context.user_data.get(_ZIP_KEY)
    if not pend:
        await query.edit_message_text("⚠️ Данные импорта устарели, пришли ZIP ещё раз.")
        return
    branch = query.data.replace("impzbr_", "", 1)
    if branch not in BRANCHES:
        await query.answer("Неизвестный филиал", show_alert=True)
        return
    for it in pend["items"]:
        if not it["day"].get("branch"):
            it["day"]["branch"] = branch
    await query.message.delete()
    await _zip_next_step(query.message, context, update.effective_user.id)


async def cb_zip_skip(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    pend = context.user_data.get(_ZIP_KEY)
    if not pend:
        await query.edit_message_text("⚠️ Данные импорта устарели, пришли ZIP ещё раз.")
        return
    keep = []
    for it in pend["items"]:
        if it["day"].get("branch"):
            keep.append(it)
        else:
            pend["skipped"].append((it["file"], "филиал не выбран"))
    pend["items"] = keep
    await query.message.delete()
    await _zip_next_step(query.message, context, update.effective_user.id)


async def cb_zip_confirm(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    pend = context.user_data.pop(_ZIP_KEY, None)
    if not pend or not pend.get("final"):
        await query.edit_message_text("⚠️ Данные импорта устарели, пришли ZIP ещё раз.")
        return
    user_id = update.effective_user.id

    batch, per_branch = [], {}
    for it in pend["final"]:
        d = it["day"]
        if not _can_import_to(user_id, d["branch"]):   # права могли поменяться, пока висел диалог
            continue
        branch, date = d["branch"], d["date"]
        d.pop("_warnings", None)
        d.pop("_admin_name_hint", None)
        batch.append((branch, date, d))
        per_branch.setdefault(branch, []).append(date)

    try:
        overwrite_archive_days(batch)
    except Exception as e:
        await query.edit_message_text(f"❌ Не удалось записать в архив: {e}\nНичего не сохранено — "
                                      f"можно прислать ZIP ещё раз.")
        return

    try:
        from history_log import log_action
        for branch, dates in per_branch.items():
            log_action(branch, "pdf_import", user_id, update.effective_user.full_name,
                       details=f"пакетный импорт из ZIP: {len(dates)} дн. ({dates[0]} … {dates[-1]})")
    except Exception:
        pass

    await query.edit_message_text(
        f"✅ Сохранено в архив: {len(batch)} дн.\n"
        + "\n".join(f"• {b}: {len(ds)}" for b, ds in per_branch.items()))


async def cb_zip_cancel(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    context.user_data.pop(_ZIP_KEY, None)
    await query.edit_message_text("🚫 Пакетный импорт отменён. В архиве ничего не изменилось.")
