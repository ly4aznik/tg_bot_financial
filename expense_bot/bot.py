from __future__ import annotations

import asyncio
import logging
from dataclasses import asdict
from datetime import date, datetime, timedelta
from decimal import Decimal
from html import escape
from typing import Any
from uuid import uuid4
from zoneinfo import ZoneInfo

from telegram import BotCommand, CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, InputFile, Message, Update
from telegram.error import BadRequest
from telegram.ext import Application, ApplicationHandlerStop, CallbackQueryHandler, CommandHandler, ContextTypes, MessageHandler, TypeHandler, filters

from expense_bot.categories import ExpenseType
from expense_bot.models import ExpenseRecord, RecentExpense
from expense_bot.polling import MonitoredPollingRequest, cancel_task, watch_polling
from expense_bot.services.audit_logger import AuditLogger
from expense_bot.services.expense_service import ExpenseService
from expense_bot.trend_chart import render_expense_trend, render_weekly_year_trend

LOGGER = logging.getLogger(__name__)
DRAFT_KEY = "expense_draft_v2"
DELETE_KEY = "expense_delete_pending"
CALLBACK_PREFIX = "e2"
SUMMARY_LABELS = {
    ExpenseType.FOOD_DELIVERY: "Общепит/доставка",
    ExpenseType.HEALTH: "Здоровье/уход",
    ExpenseType.BASIC_GROCERIES: "Продукты",
    ExpenseType.MANDATORY_PAYMENTS: "Платежи/подписки",
    ExpenseType.PETS: "Дом. животные",
}


def parse_manual_date(value: str, today: date) -> date:
    """Parse DD or DD.MM using the supplied current date for missing parts."""
    value = value.strip()
    if "." not in value:
        value = f"{value}.{today.month}"
    try:
        return datetime.strptime(f"{value}.{today.year}", "%d.%m.%Y").date()
    except ValueError as exc:
        raise ValueError("Введи существующую дату в формате ДД или ДД.ММ, например 5 или 05.09.") from exc


class ExpenseTelegramBot:
    def __init__(
        self,
        token: str,
        service: ExpenseService,
        audit_logger: AuditLogger,
        timezone: ZoneInfo,
        allowed_user_ids: frozenset[int],
    ) -> None:
        self._token = token
        self._service = service
        self._audit_logger = audit_logger
        self._timezone = timezone
        self._allowed_user_ids = allowed_user_ids
        self._polling_request = MonitoredPollingRequest()
        self._polling_watchdog_task: asyncio.Task[None] | None = None

    def build_application(self) -> Application:
        application = (
            Application.builder()
            .token(self._token)
            .get_updates_request(self._polling_request)
            .post_init(self._post_init)
            .post_shutdown(self._post_shutdown)
            .build()
        )
        application.add_handler(TypeHandler(Update, self._authorize_update), group=-1)
        application.add_handler(CommandHandler("start", self.start))
        application.add_handler(CommandHandler("help", self.start))
        application.add_handler(CommandHandler("add", self.add))
        application.add_handler(CommandHandler("cancel", self.cancel))
        application.add_handler(CommandHandler("summary", self.summary))
        application.add_handler(CommandHandler("recent", self.recent))
        application.add_handler(CommandHandler("delete_last", self.delete_last))
        application.add_handler(CommandHandler("edit_last", self.edit_last))
        application.add_handler(CommandHandler("trend", self.trend))
        application.add_handler(CommandHandler("lastweek", self.lastweek))
        application.add_handler(CommandHandler("thisweek", self.thisweek))
        application.add_handler(CommandHandler(["categories", "types"], self.show_categories))
        application.add_handler(CallbackQueryHandler(self.handle_callback, pattern=r"^e2:"))
        application.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, self.handle_text))
        application.add_error_handler(self.handle_error)
        return application

    async def _authorize_update(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        del context
        user = update.effective_user
        if user and user.id in self._allowed_user_ids:
            return

        self._audit("access_denied", update)
        if update.callback_query:
            await update.callback_query.answer("Доступ запрещён.", show_alert=True)
        elif update.message:
            await update.message.reply_text("Доступ к боту запрещён.")
        raise ApplicationHandlerStop

    async def _post_init(self, application: Application) -> None:
        await application.bot.set_my_commands([
            BotCommand("add", "Добавить расход"),
            BotCommand("cancel", "Отменить текущий ввод"),
            BotCommand("summary", "Сводка за месяц и год"),
            BotCommand("recent", "Последние 10 расходов"),
            BotCommand("delete_last", "Удалить последний расход"),
            BotCommand("edit_last", "Изменить последний расход"),
            BotCommand("trend", "График расходов и тренда"),
            BotCommand("lastweek", "Прошлая неделя и тренд за год"),
            BotCommand("thisweek", "Текущая неделя и тренд за год"),
            BotCommand("categories", "Показать категории"),
            BotCommand("help", "Показать справку"),
        ])
        self._polling_watchdog_task = asyncio.create_task(
            watch_polling(application, self._polling_request),
            name="telegram-polling-watchdog",
        )

    async def _post_shutdown(self, application: Application) -> None:
        del application
        await cancel_task(self._polling_watchdog_task)
        self._polling_watchdog_task = None

    async def start(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not update.message:
            return
        await update.message.reply_text(
            "Бот учёта расходов 2.0. Используй /add для пошагового ввода или одной строкой:\n"
            "/add 5 350 Обед в кафе Обед\n"
            "Если указать только день, месяц и год будут текущими.\n"
            "Категории: /categories. Перед сохранением можно проверить и изменить данные.",
            reply_markup=self._start_markup(),
        )

    async def add(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not update.message or not update.effective_user:
            return
        parts = (update.message.text or "").split(maxsplit=1)
        fields = None
        if len(parts) == 2:
            try:
                fields = self._parse_inline_expense(parts[1])
            except ValueError as exc:
                await update.message.reply_text(
                    f"{exc}\n\nФормат: /add дата сумма описание категория\n"
                    "Например: /add 5 350 Обед в кафе Обед\n"
                    "Если указать только день, месяц и год будут текущими. Категории: /categories."
                )
                return
        draft = self._new_draft()
        if fields is not None:
            draft.update(fields, step="summary")
        context.user_data[DRAFT_KEY] = draft
        self._audit("expense_started", update, flow_id=draft["flow_id"])
        if fields is not None:
            await update.message.reply_text(self._summary(draft), reply_markup=self._summary_markup(draft["flow_id"]))
        else:
            await update.message.reply_text("Выбери дату траты:", reply_markup=self._date_markup(draft["flow_id"]))

    def _parse_inline_expense(self, text: str) -> dict[str, str]:
        parts = text.split(maxsplit=2)
        if len(parts) != 3:
            raise ValueError("Укажи дату, сумму, описание и категорию.")
        date_text, amount_text, remainder = parts
        today = datetime.now(self._timezone).date()
        try:
            if date_text.casefold() == "сегодня":
                expense_date = today
            elif date_text.casefold() == "вчера":
                expense_date = today - timedelta(days=1)
            else:
                expense_date = (
                    parse_manual_date(date_text, today)
                    if date_text.count(".") <= 1
                    else datetime.strptime(date_text, "%d.%m.%Y").date()
                )
        except ValueError as exc:
            raise ValueError("Введи сегодня, вчера или существующую дату в формате ДД, ДД.ММ или ДД.ММ.ГГГГ.") from exc
        amount = ExpenseRecord.validate_expense_amount(ExpenseRecord.parse_expense_amount(amount_text))
        # Match complete category names at the end, including names with spaces.
        words = remainder.split()
        for category in sorted(ExpenseType, key=lambda item: len(item.value), reverse=True):
            category_words = category.value.split()
            if [word.casefold() for word in words[-len(category_words):]] == [
                word.casefold() for word in category_words
            ]:
                description = ExpenseRecord.validate_expense_description(" ".join(words[:-len(category_words)]))
                return {
                    "expense_date": expense_date.isoformat(),
                    "expense_amount": str(amount),
                    "expense_description": description,
                    "expense_type": category.value,
                }
        raise ValueError("Категория не найдена. Укажи полное название в конце строки; список: /categories.")

    async def cancel(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        draft = self._draft(context)
        pending_delete = context.user_data.pop(DELETE_KEY, None)
        context.user_data.pop(DRAFT_KEY, None)
        if update.message:
            await update.message.reply_text(
                "Удаление отменено." if pending_delete else (
                    "Ввод расхода отменён." if draft else "Сейчас нет незавершённого расхода."
                ),
                reply_markup=self._start_markup(),
            )
        if draft:
            self._audit("expense_cancelled", update, flow_id=draft["flow_id"], source="command")

    async def show_categories(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if update.message:
            await update.message.reply_text(
                "Доступные категории:\n"
                + "\n".join(f"• {expense_type.value}" for expense_type in ExpenseType)
            )

    async def summary(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not update.message:
            return
        today = datetime.now(self._timezone).date()
        month_start = today.replace(day=1)
        next_month_start = (
            date(today.year + 1, 1, 1)
            if today.month == 12
            else date(today.year, today.month + 1, 1)
        )
        year_start = date(today.year, 1, 1)
        next_year_start = date(today.year + 1, 1, 1)
        totals = await self._service.summarize_expenses(
            month_start,
            next_month_start,
            year_start,
            next_year_start,
        )
        await update.message.reply_text(
            self._format_summary(totals, today),
            parse_mode="HTML",
        )
        self._audit("summary_requested", update, month=today.month, year=today.year)

    async def recent(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not update.message:
            return
        expenses = await self._service.list_recent_expenses()
        await update.message.reply_text(self._format_recent_expenses(expenses))
        self._audit("recent_expenses_requested", update, count=len(expenses))

    async def delete_last(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if update.message:
            await self._request_delete(update.message, update, context)

    async def edit_last(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if update.message:
            await self._request_edit(update.message, update, context)

    async def _request_edit(self, message: Message, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        expense = await self._service.get_last_expense()
        if expense is None:
            await message.reply_text("Сохранённых расходов пока нет.", reply_markup=self._start_markup())
            return
        context.user_data.pop(DELETE_KEY, None)
        draft = {
            **self._new_draft(), "step": "summary", "original_expense": expense,
            "expense_date": expense.expense_date.isoformat(),
            "expense_amount": str(expense.expense_amount),
            "expense_type": expense.expense_type,
            "expense_description": expense.expense_description,
        }
        context.user_data[DRAFT_KEY] = draft
        await message.reply_text(
            "Изменение последнего расхода.\n\n" + self._summary(draft),
            reply_markup=self._summary_markup(draft["flow_id"]),
        )
        self._audit("expense_edit_started", update, expense_id=expense.id)

    async def _request_delete(self, message: Message, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        context.user_data.pop(DELETE_KEY, None)
        expense = await self._service.get_last_expense()
        if expense is None:
            await message.reply_text("Сохранённых расходов пока нет.", reply_markup=self._start_markup())
            return
        token = uuid4().hex[:12]
        context.user_data[DELETE_KEY] = {
            "token": token, "expense": expense, "chat_id": update.effective_chat.id,
        }
        markup = InlineKeyboardMarkup([[
            InlineKeyboardButton("Удалить", callback_data=f"e2:delete_confirm:{token}"),
            InlineKeyboardButton("Отмена", callback_data=f"e2:delete_cancel:{token}"),
        ]])
        await message.reply_text(
            "Удалить последний добавленный расход?\n\n" + self._format_expense(expense),
            reply_markup=markup,
        )
        self._audit("expense_delete_requested", update, expense_id=expense.id)

    async def _confirm_delete(
        self, query: CallbackQuery, update: Update, context: ContextTypes.DEFAULT_TYPE,
        token: str, cancel: bool,
    ) -> None:
        pending = context.user_data.get(DELETE_KEY)
        if (
            not pending or pending["token"] != token
            or pending["chat_id"] != update.effective_chat.id
            or pending.get("deleting")
        ):
            await self._edit(query, "Подтверждение устарело. Используй /delete_last заново.", self._start_markup())
            return
        if cancel:
            context.user_data.pop(DELETE_KEY, None)
            await self._edit(query, "Удаление отменено.", self._start_markup())
            return
        pending["deleting"] = True
        expense = pending["expense"]
        try:
            deleted = await self._service.delete_last_expense(expense)
        except Exception:
            pending["deleting"] = False
            LOGGER.exception("Failed to delete last expense")
            if query.message:
                await query.message.reply_text("Не удалось удалить расход. Попробуй подтвердить ещё раз.")
            return
        context.user_data.pop(DELETE_KEY, None)
        if not deleted:
            await self._edit(
                query, "Последняя запись изменилась. Ничего не удалено. Используй /delete_last заново.",
                self._start_markup(),
            )
            return
        self._audit("expense_deleted", update, expense=asdict(expense))
        await self._edit(query, "Расход удалён.\n\n" + self._format_expense(expense), self._start_markup())

    async def trend(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not update.message:
            return
        await self._send_trend_chart(update.message, update)

    async def lastweek(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not update.message:
            return
        await self._send_week(update.message, update, current=False)

    async def thisweek(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not update.message:
            return
        await self._send_week(update.message, update, current=True)

    async def _send_week(self, message: Message, update: Update, current: bool) -> None:
        today = datetime.now(self._timezone).date()
        current_week_start = today - timedelta(days=today.weekday())
        week_start = current_week_start if current else current_week_start - timedelta(weeks=1)
        period_end = today + timedelta(days=1) if current else current_week_start
        week_label = self._week_label(week_start, current)
        totals = await self._service.category_expense_totals(week_start, period_end)
        table = self._format_period_table({key: (value, 0) for key, value in totals.items()}, 0, sum(totals.values()))
        trend = await self._service.build_weekly_trend(today, current=current)
        image = await asyncio.to_thread(render_weekly_year_trend, trend)
        day_index = today.weekday() if current else 6
        current_total = trend.current_cumulative[day_index]
        assert current_total is not None
        average = trend.average_cumulative[day_index]
        difference = current_total - average
        caption = self._format_week_caption(week_label, table, current, average, difference)
        await message.reply_photo(
            photo=InputFile(image, filename=f"weekly-trend-{week_start:%Y-%m-%d}.png"),
            caption=caption,
            parse_mode="HTML",
        )
        self._audit("this_week_requested" if current else "last_week_requested", update, week_start=week_start.isoformat())

    @staticmethod
    def _format_week_caption(week_label: str, table: str, current: bool, average: float, difference: float) -> str:
        comparison = (
            f"Среднее к {'сегодня' if current else 'концу недели'} за предыдущие 52 недели: {average:,.0f}\n"
            f"Отклонение: {difference:+,.0f}"
        ).replace(",", " ")
        return f"<b>{escape(week_label)}</b>\n<pre>{escape(table)}</pre>\n{comparison}"

    @staticmethod
    def _week_label(week_start: date, current: bool) -> str:
        iso_year, week_number, _ = week_start.isocalendar()
        title = "Текущая" if current else "Прошлая"
        return f"{title} неделя №{week_number} ({iso_year}): {week_start:%d.%m.%Y}–{week_start + timedelta(days=6):%d.%m.%Y}"

    async def handle_text(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not update.message or not update.effective_user:
            return
        draft = self._draft(context)
        if not draft:
            await update.message.reply_text("Нажми «Добавить расход» или используй /add.", reply_markup=self._start_markup())
            return
        text = update.message.text.strip()
        step = draft["step"]
        if step == "custom_date":
            await self._accept_custom_date(update.message, draft, text)
        elif step == "amount":
            await self._accept_amount(update.message, draft, text)
        elif step == "description":
            await self._accept_description(update.message, draft, text)
        else:
            await update.message.reply_text("Используй кнопки под текущим сообщением или /cancel.")

    async def handle_callback(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        query = update.callback_query
        if not query or not query.data:
            return
        try:
            await query.answer()
        except BadRequest as exc:
            if "query is too old" not in str(exc).lower() and "query id is invalid" not in str(exc).lower():
                raise
            if query.message:
                await query.message.reply_text("Нажатие устарело. Повтори команду или используй /add для нового расхода.")
            return
        parts = query.data.split(":")
        action = parts[1] if len(parts) > 1 else ""
        if action == "edit_last":
            if query.message:
                await self._request_edit(query.message, update, context)
            return
        if action == "delete_last":
            if query.message:
                await self._request_delete(query.message, update, context)
            return
        if action in {"delete_confirm", "delete_cancel"}:
            await self._confirm_delete(
                query, update, context, parts[2] if len(parts) == 3 else "",
                cancel=action == "delete_cancel",
            )
            return
        if action == "new":
            draft = self._new_draft()
            context.user_data[DRAFT_KEY] = draft
            self._audit("expense_started", update, flow_id=draft["flow_id"])
            # Keep the previous saved-expense message in chat history. Starting
            # another expense must create a fresh message instead of editing it.
            if query.message:
                await query.message.reply_text(
                    "Выбери дату траты:",
                    reply_markup=self._date_markup(draft["flow_id"]),
                )
            return
        if action == "recent":
            expenses = await self._service.list_recent_expenses()
            if query.message:
                await query.message.reply_text(self._format_recent_expenses(expenses))
            self._audit("recent_expenses_requested", update, count=len(expenses))
            return
        if action == "trend":
            if query.message:
                await self._send_trend_chart(query.message, update)
            return
        if action == "lastweek":
            if query.message:
                await self._send_week(query.message, update, current=False)
            return
        if action == "thisweek":
            if query.message:
                await self._send_week(query.message, update, current=True)
            return

        draft = self._draft(context)
        flow_id = parts[2] if len(parts) > 2 else ""
        if not draft or flow_id != draft["flow_id"]:
            await self._edit(query, "Этот сценарий уже завершён или устарел. Начни новый расход.", self._start_markup())
            return

        if action == "date" and len(parts) == 4:
            await self._choose_date(query, draft, parts[3])
        elif action == "cat" and len(parts) == 4:
            await self._choose_category(query, draft, parts[3])
        elif action == "edit" and len(parts) == 4:
            await self._edit_field(query, draft, parts[3])
        elif action == "save":
            await self._save(query, context, draft, update)
        elif action == "cancel":
            context.user_data.pop(DRAFT_KEY, None)
            self._audit("expense_cancelled", update, flow_id=flow_id, source="button")
            await self._edit(query, "Ввод расхода отменён.", self._start_markup())
        else:
            await self._edit(query, "Неизвестное или устаревшее действие.", self._start_markup())

    async def _choose_date(self, query: CallbackQuery, draft: dict[str, Any], choice: str) -> None:
        today = datetime.now(self._timezone).date()
        if choice == "today":
            draft["expense_date"] = today.isoformat()
        elif choice == "yesterday":
            draft["expense_date"] = (today - timedelta(days=1)).isoformat()
        elif choice == "custom":
            draft["step"] = "custom_date"
            await self._edit(
                query,
                "Введи день, например 5, или дату в формате ДД.ММ, например 05.09. "
                "Пропущенные месяц и год будут текущими.",
            )
            return
        else:
            return
        self._log_step(query, draft, "date_selected", expense_date=draft["expense_date"])
        await self._after_field(query, draft, "amount", "Введи целую сумму траты, например 650 или 1250:")

    async def _accept_custom_date(self, message: Message, draft: dict[str, Any], text: str) -> None:
        try:
            parsed = parse_manual_date(text, datetime.now(self._timezone).date())
        except ValueError as exc:
            await message.reply_text(str(exc))
            return
        draft["expense_date"] = parsed.isoformat()
        self._log_step(message, draft, "date_selected", expense_date=draft["expense_date"])
        await self._after_text_field(message, draft, "amount", "Введи целую сумму траты, например 650 или 1250:")

    async def _accept_amount(self, message: Message, draft: dict[str, Any], text: str) -> None:
        try:
            amount = ExpenseRecord.parse_expense_amount(text)
            amount = ExpenseRecord.validate_expense_amount(amount)
        except (TypeError, ValueError) as exc:
            await message.reply_text(str(exc))
            return
        draft["expense_amount"] = str(amount)
        self._log_step(message, draft, "amount_entered", expense_amount=str(amount))
        if draft.pop("editing", False):
            draft["step"] = "summary"
            await message.reply_text(self._summary(draft), reply_markup=self._summary_markup(draft["flow_id"]))
        else:
            draft["step"] = "description"
            await message.reply_text("Введи короткое описание траты:")

    async def _choose_category(self, query: CallbackQuery, draft: dict[str, Any], code: str) -> None:
        try:
            category = ExpenseType[code]
        except KeyError:
            await self._edit(query, "Категория не найдена. Выбери категорию заново.", self._category_markup(draft["flow_id"]))
            return
        draft["expense_type"] = category.value
        self._log_step(query, draft, "category_selected", expense_type=category.value)
        draft.pop("editing", None)
        draft["step"] = "summary"
        await self._edit(query, self._summary(draft), self._summary_markup(draft["flow_id"]))

    async def _accept_description(self, message: Message, draft: dict[str, Any], text: str) -> None:
        try:
            description = ExpenseRecord.validate_expense_description(text)
        except ValueError as exc:
            await message.reply_text(str(exc))
            return
        draft["expense_description"] = description
        self._log_step(message, draft, "description_entered")
        if draft.pop("editing", False):
            draft["step"] = "summary"
            await message.reply_text(self._summary(draft), reply_markup=self._summary_markup(draft["flow_id"]))
        else:
            draft["step"] = "category"
            await message.reply_text("Выбери категорию:", reply_markup=self._category_markup(draft["flow_id"]))

    async def _edit_field(self, query: CallbackQuery, draft: dict[str, Any], field: str) -> None:
        draft["editing"] = True
        if field == "date":
            draft["step"] = "date"
            await self._edit(query, "Выбери новую дату:", self._date_markup(draft["flow_id"]))
        elif field == "amount":
            draft["step"] = "amount"
            await self._edit(query, "Введи новую сумму:")
        elif field == "category":
            draft["step"] = "category"
            await self._edit(query, "Выбери новую категорию:", self._category_markup(draft["flow_id"]))
        elif field == "description":
            draft["step"] = "description"
            await self._edit(query, "Введи новое описание:")

    async def _after_field(self, query: CallbackQuery, draft: dict[str, Any], next_step: str, prompt: str) -> None:
        if draft.pop("editing", False):
            draft["step"] = "summary"
            await self._edit(query, self._summary(draft), self._summary_markup(draft["flow_id"]))
        else:
            draft["step"] = next_step
            markup = self._category_markup(draft["flow_id"]) if next_step == "category" else None
            await self._edit(query, prompt, markup)

    async def _after_text_field(self, message: Message, draft: dict[str, Any], next_step: str, prompt: str) -> None:
        if draft.pop("editing", False):
            draft["step"] = "summary"
            await message.reply_text(self._summary(draft), reply_markup=self._summary_markup(draft["flow_id"]))
        else:
            draft["step"] = next_step
            await message.reply_text(prompt)

    async def _save(self, query: CallbackQuery, context: ContextTypes.DEFAULT_TYPE, draft: dict[str, Any], update: Update) -> None:
        if draft.get("step") != "summary" or draft.get("saving"):
            await self._edit(query, "Эта запись уже обрабатывается или данные ещё не заполнены.")
            return
        draft["saving"] = True
        try:
            record = ExpenseRecord.model_validate({
                **draft,
                "telegram_user_id": query.from_user.id,
                "telegram_username": query.from_user.username,
            })
            original = draft.get("original_expense")
            if original is not None:
                updated = await self._service.update_last_expense(original, record)
                if not updated:
                    context.user_data.pop(DRAFT_KEY, None)
                    await self._edit(
                        query, "Последняя запись изменилась. Ничего не сохранено. Используй /edit_last заново.",
                        self._start_markup(),
                    )
                    return
            else:
                await self._service.persist_expense(record)
        except Exception as exc:
            draft["saving"] = False
            LOGGER.exception("Failed to persist development expense")
            self._audit("expense_persist_failed", update, flow_id=draft["flow_id"], error=str(exc))
            await self._edit(query, "Не удалось обработать запись. Попробуй сохранить ещё раз.", self._summary_markup(draft["flow_id"]))
            return
        context.user_data.pop(DRAFT_KEY, None)
        if original is not None:
            self._audit("expense_updated", update, expense_id=original.id, before=asdict(original), expense=record)
        else:
            self._audit("expense_persisted", update, flow_id=draft["flow_id"], storage="sqlite", expense=record)
        title = "Расход изменён." if original is not None else "Расход сохранён."
        await self._edit(query, title + "\n\n" + self._format_expense(record), self._start_markup())

    def _new_draft(self) -> dict[str, Any]:
        return {"flow_id": uuid4().hex[:12], "step": "date"}

    @staticmethod
    def _draft(context: ContextTypes.DEFAULT_TYPE) -> dict[str, Any] | None:
        value = context.user_data.get(DRAFT_KEY)
        return value if isinstance(value, dict) else None

    @staticmethod
    def _start_markup() -> InlineKeyboardMarkup:
        return InlineKeyboardMarkup([
            [InlineKeyboardButton("➕ Добавить расход", callback_data=f"{CALLBACK_PREFIX}:new")],
            [InlineKeyboardButton("🕘 Последние 10", callback_data=f"{CALLBACK_PREFIX}:recent")],
            [InlineKeyboardButton("🗑 Удалить последний", callback_data=f"{CALLBACK_PREFIX}:delete_last")],
            [InlineKeyboardButton("✏️ Изменить последний", callback_data=f"{CALLBACK_PREFIX}:edit_last")],
            [InlineKeyboardButton("📈 Расходы и тренд", callback_data=f"{CALLBACK_PREFIX}:trend")],
            [InlineKeyboardButton("📊 Прошлая неделя", callback_data=f"{CALLBACK_PREFIX}:lastweek")],
            [InlineKeyboardButton("📊 Текущая неделя", callback_data=f"{CALLBACK_PREFIX}:thisweek")],
        ])

    @staticmethod
    def _date_markup(flow_id: str) -> InlineKeyboardMarkup:
        return InlineKeyboardMarkup([[
            InlineKeyboardButton("Сегодня", callback_data=f"e2:date:{flow_id}:today"),
            InlineKeyboardButton("Вчера", callback_data=f"e2:date:{flow_id}:yesterday"),
        ], [InlineKeyboardButton("Другая дата", callback_data=f"e2:date:{flow_id}:custom")]])

    @staticmethod
    def _category_markup(flow_id: str) -> InlineKeyboardMarkup:
        buttons = [InlineKeyboardButton(item.value, callback_data=f"e2:cat:{flow_id}:{item.name}") for item in ExpenseType]
        return InlineKeyboardMarkup([buttons[index:index + 2] for index in range(0, len(buttons), 2)])

    @staticmethod
    def _summary_markup(flow_id: str) -> InlineKeyboardMarkup:
        return InlineKeyboardMarkup([
            [InlineKeyboardButton("✅ Сохранить", callback_data=f"e2:save:{flow_id}"), InlineKeyboardButton("❌ Отмена", callback_data=f"e2:cancel:{flow_id}")],
            [InlineKeyboardButton("Изменить дату", callback_data=f"e2:edit:{flow_id}:date"), InlineKeyboardButton("Изменить сумму", callback_data=f"e2:edit:{flow_id}:amount")],
            [InlineKeyboardButton("Изменить категорию", callback_data=f"e2:edit:{flow_id}:category")],
            [InlineKeyboardButton("Изменить описание", callback_data=f"e2:edit:{flow_id}:description")],
        ])

    def _summary(self, draft: dict[str, Any]) -> str:
        return "Проверь расход:\n\n" + self._format_expense(draft) + "\n\nСохранить или изменить данные?"

    @staticmethod
    def _format_summary(totals: dict[str, tuple[int, int]], today: date) -> str:
        month_labels = [
            "",
            "Январь",
            "Февраль",
            "Март",
            "Апрель",
            "Май",
            "Июнь",
            "Июль",
            "Август",
            "Сентябрь",
            "Октябрь",
            "Ноябрь",
            "Декабрь",
        ]
        month_total = sum(value[0] for value in totals.values())
        year_total = sum(value[1] for value in totals.values())
        month_table = ExpenseTelegramBot._format_period_table(totals, 0, month_total)
        year_table = ExpenseTelegramBot._format_period_table(totals, 1, year_total)
        empty_categories = [
            expense_type.value
            for expense_type in ExpenseType
            if totals.get(expense_type.value, (0, 0)) == (0, 0)
        ]
        empty_text = ", ".join(empty_categories) if empty_categories else "нет"
        return (
            f"<b>{month_labels[today.month]} {today.year}</b>\n"
            f"<pre>{escape(month_table)}</pre>\n"
            f"<b>{today.year} год</b>\n"
            f"<pre>{escape(year_table)}</pre>\n"
            f"<b>Без расходов в {today.year} году:</b> {escape(empty_text)}"
        )

    @staticmethod
    def _format_period_table(
        totals: dict[str, tuple[int, int]],
        period_index: int,
        grand_total: int,
    ) -> str:
        rows = []
        for expense_type in ExpenseType:
            amount = totals.get(expense_type.value, (0, 0))[period_index]
            if amount:
                label = SUMMARY_LABELS.get(expense_type, expense_type.value)
                rows.append(f"{label:<18} {amount:>9,}")
        divider = "-" * 28
        table = [
            f"{'Категория':<18} {'Сумма':>9}",
            divider,
            *rows,
            divider,
            f"{'ИТОГО':<18} {grand_total:>9,}",
        ]
        return "\n".join(table).replace(",", " ")

    @staticmethod
    def _format_expense(expense: Any) -> str:
        def get(name: str) -> Any:
            return expense.get(name) if isinstance(expense, dict) else getattr(expense, name)
        return (
            f"Дата: {get('expense_date')}\n"
            f"Сумма: {Decimal(str(get('expense_amount'))):.0f}\n"
            f"Категория: {get('expense_type').value if isinstance(get('expense_type'), ExpenseType) else get('expense_type')}\n"
            f"Описание: {get('expense_description')}"
        )

    @staticmethod
    def _format_recent_expenses(expenses: list[RecentExpense]) -> str:
        if not expenses:
            return "Сохранённых расходов пока нет."
        blocks = ["Последние 10 расходов:"]
        for index, expense in zip(range(len(expenses), 0, -1), expenses):
            blocks.append(
                f"{index}. {expense.expense_date:%d.%m.%Y} — {expense.expense_amount:,}".replace(",", " ")
                + f"\n{expense.expense_type} · {expense.expense_description or 'без описания'}"
            )
        return "\n\n".join(blocks)

    async def _send_trend_chart(self, message: Message, update: Update) -> None:
        today = datetime.now(self._timezone).date()
        trend = await self._service.build_expense_trend(today)
        image = await asyncio.to_thread(render_expense_trend, trend)
        current_total = next(
            value for value in reversed(trend.current_cumulative) if value is not None
        )
        average_today = trend.average_cumulative[today.day - 1]
        difference = average_today - current_total
        sign = "+" if difference > 0 else ""
        caption = (
            f"На {today:%d.%m.%Y}: {current_total:,.0f}\n"
            f"Среднее на этот день: {average_today:,.0f}\n"
            f"Отклонение: {sign}{difference:,.0f}"
        ).replace(",", " ")
        await message.reply_photo(
            photo=InputFile(image, filename=f"expense-trend-{today:%Y-%m}.png"),
            caption=caption,
        )
        self._audit("expense_trend_requested", update, month=today.month, year=today.year)

    async def _edit(self, query: CallbackQuery, text: str, markup: InlineKeyboardMarkup | None = None) -> None:
        try:
            await query.edit_message_text(text, reply_markup=markup)
        except BadRequest:
            if query.message:
                await query.message.reply_text(text, reply_markup=markup)

    def _audit(self, event: str, update: Update, **payload: Any) -> None:
        self._audit_logger.log_event(event, telegram_user_id=update.effective_user.id if update.effective_user else None, chat_id=update.effective_chat.id if update.effective_chat else None, **payload)

    def _log_step(self, source: Message | CallbackQuery, draft: dict[str, Any], event: str, **payload: Any) -> None:
        user = source.from_user
        self._audit_logger.log_event(event, telegram_user_id=user.id if user else None, flow_id=draft["flow_id"], **payload)

    async def handle_error(self, update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
        LOGGER.error("Unhandled telegram error", exc_info=context.error)
