from datetime import date
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock
from zoneinfo import ZoneInfo

import pytest

from expense_bot.bot import ExpenseTelegramBot
from expense_bot.categories import ExpenseType
from expense_bot.models import RecentExpense
from expense_bot.services.audit_logger import AuditLogger
from expense_bot.services.expense_service import ExpenseService


class RecordingRepository:
    def __init__(self) -> None:
        self.records = []

    async def append_expense(self, expense) -> None:
        self.records.append(expense)

    async def list_recent_expenses(self, limit: int):
        return list(reversed(self.records))[:limit]


def build_bot(tmp_path: Path) -> ExpenseTelegramBot:
    return ExpenseTelegramBot(
        token="test-token",
        service=ExpenseService(RecordingRepository()),
        audit_logger=AuditLogger(tmp_path / "audit.jsonl"),
        timezone=ZoneInfo("Europe/Moscow"),
        allowed_user_ids=frozenset({42}),
    )


def test_category_keyboard_contains_all_categories_and_safe_callbacks(tmp_path: Path) -> None:
    markup = build_bot(tmp_path)._category_markup("a1b2c3d4e5f6")
    buttons = [button for row in markup.inline_keyboard for button in row]
    assert len(buttons) == len(ExpenseType) == 21
    assert {button.text for button in buttons} == {item.value for item in ExpenseType}
    assert all(button.callback_data and len(button.callback_data.encode("utf-8")) <= 64 for button in buttons)


def test_summary_keyboard_can_edit_every_field(tmp_path: Path) -> None:
    markup = build_bot(tmp_path)._summary_markup("a1b2c3d4e5f6")
    callbacks = {button.callback_data for row in markup.inline_keyboard for button in row}
    for field in ("date", "amount", "category", "description"):
        assert f"e2:edit:a1b2c3d4e5f6:{field}" in callbacks
    assert "e2:save:a1b2c3d4e5f6" in callbacks
    assert "e2:cancel:a1b2c3d4e5f6" in callbacks


def test_summary_table_contains_month_year_and_totals(tmp_path: Path) -> None:
    bot = build_bot(tmp_path)
    text = bot._format_summary(
        {"Транспорт": (1_250, 5_000), "Обед": (700, 3_000)},
        date(2026, 9, 14),
    )

    assert "Сентябрь 2026" in text
    assert "Транспорт" in text
    assert "1 250" in text
    assert "ИТОГО" in text
    assert "8 000" in text
    assert "Без расходов в 2026 году:" in text
    assert "Инвестиции" in text
    assert "2026 год" in text
    assert max(len(line) for line in text.splitlines() if "<" not in line) <= 28


def test_summary_reports_when_every_category_has_expenses(tmp_path: Path) -> None:
    bot = build_bot(tmp_path)
    totals = {expense_type.value: (1, 1) for expense_type in ExpenseType}

    text = bot._format_summary(totals, date(2026, 9, 14))

    assert "<b>Без расходов в 2026 году:</b> нет" in text


def test_recent_expenses_are_formatted_without_markdown(tmp_path: Path) -> None:
    text = build_bot(tmp_path)._format_recent_expenses([
        RecentExpense(date(2026, 9, 15), 12_500, "Транспорт", "такси домой"),
        RecentExpense(date(2026, 9, 14), 300, "Обед", ""),
    ])

    assert "2. 15.09.2026 — 12 500" in text
    assert "1. 14.09.2026 — 300" in text
    assert "Транспорт · такси домой" in text
    assert "Обед · без описания" in text
    assert "<" not in text


def test_ten_recent_expenses_are_numbered_from_ten_to_one(tmp_path: Path) -> None:
    expenses = [
        RecentExpense(date(2026, 9, day), day * 100, "Обед", f"трата {day}")
        for day in range(1, 11)
    ]

    text = build_bot(tmp_path)._format_recent_expenses(expenses)
    numbered_lines = [line for line in text.splitlines() if line[:1].isdigit()]

    assert numbered_lines[0].startswith("10. ")
    assert numbered_lines[-1].startswith("1. ")


def test_start_keyboard_contains_recent_expenses_button(tmp_path: Path) -> None:
    callbacks = {
        button.callback_data
        for row in build_bot(tmp_path)._start_markup().inline_keyboard
        for button in row
    }

    assert "e2:recent" in callbacks
    assert "e2:trend" in callbacks
    assert "e2:lastweek" in callbacks
    assert "e2:thisweek" in callbacks


def test_week_labels_include_iso_number_and_full_dates(tmp_path: Path) -> None:
    bot = build_bot(tmp_path)
    assert bot._week_label(date(2025, 12, 29), True) == (
        "Текущая неделя №1 (2026): 29.12.2025–04.01.2026"
    )
    assert bot._week_label(date(2026, 9, 21), False) == (
        "Прошлая неделя №39 (2026): 21.09.2026–27.09.2026"
    )


def test_week_caption_contains_full_summary_and_fits_telegram_limit(tmp_path: Path) -> None:
    bot = build_bot(tmp_path)
    totals = {category.value: (100, 0) for category in ExpenseType}
    table = bot._format_period_table(totals, 0, len(ExpenseType) * 100)
    caption = bot._format_week_caption(
        bot._week_label(date(2026, 9, 21), True), table, True, 1500, 500
    )
    assert "Текущая неделя №39 (2026): 21.09.2026–27.09.2026" in caption
    assert "<pre>" in caption and "ИТОГО" in caption
    assert "Среднее к сегодня" in caption and "Отклонение: +500" in caption
    assert len(caption) <= 1024


def test_main_uses_sqlite_repository() -> None:
    source = Path("main.py").read_text(encoding="utf-8")
    assert "SQLiteExpenseRepository(settings.sqlite_database_path)" in source


def test_unwritable_audit_log_does_not_break_bot(tmp_path: Path) -> None:
    logger = AuditLogger(tmp_path)  # A directory cannot be opened as a JSONL file.
    logger.log_event("test_event", value=1)


def fake_message(text: str = ""):
    return SimpleNamespace(
        text=text,
        from_user=SimpleNamespace(id=42, username="tester"),
        reply_text=AsyncMock(),
    )


def fake_query(data: str = ""):
    message = fake_message()
    return SimpleNamespace(
        data=data,
        from_user=message.from_user,
        message=message,
        answer=AsyncMock(),
        edit_message_text=AsyncMock(),
    )


@pytest.mark.asyncio
async def test_complete_manual_workflow(tmp_path: Path) -> None:
    bot = build_bot(tmp_path)
    context = SimpleNamespace(user_data={})
    draft = bot._new_draft()
    context.user_data["expense_draft_v2"] = draft
    message = fake_message()

    draft["step"] = "custom_date"
    await bot._accept_custom_date(message, draft, "5")
    assert draft["step"] == "amount"
    assert draft["expense_date"].endswith("-05")

    await bot._accept_amount(message, draft, "1250")
    assert draft["step"] == "description"
    await bot._accept_description(message, draft, "Такси домой")
    assert draft["step"] == "category"
    query = fake_query()
    await bot._choose_category(query, draft, "TRANSPORT")
    assert draft["step"] == "summary"
    assert draft["expense_type"] == "Транспорт"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("field", "expected_step"),
    [("date", "date"), ("amount", "amount"), ("category", "category"), ("description", "description")],
)
async def test_direct_field_editing(tmp_path: Path, field: str, expected_step: str) -> None:
    bot = build_bot(tmp_path)
    draft = {"flow_id": "flow123", "step": "summary"}
    await bot._edit_field(fake_query(), draft, field)
    assert draft["step"] == expected_step
    assert draft["editing"] is True


@pytest.mark.asyncio
async def test_save_is_idempotent_after_draft_is_removed(tmp_path: Path) -> None:
    repository = RecordingRepository()
    bot = ExpenseTelegramBot(
        token="test-token",
        service=ExpenseService(repository),
        audit_logger=AuditLogger(tmp_path / "audit.jsonl"),
        timezone=ZoneInfo("Europe/Moscow"),
        allowed_user_ids=frozenset({42}),
    )
    draft = {
        "flow_id": "flow123",
        "step": "summary",
        "expense_date": "2026-09-04",
        "expense_amount": "650",
        "expense_type": "Транспорт",
        "expense_description": "Такси",
    }
    context = SimpleNamespace(user_data={"expense_draft_v2": draft})
    query = fake_query("e2:save:flow123")
    update = SimpleNamespace(
        callback_query=query,
        effective_user=query.from_user,
        effective_chat=SimpleNamespace(id=100),
    )

    await bot.handle_callback(update, context)
    await bot.handle_callback(update, context)

    assert len(repository.records) == 1
    assert "expense_draft_v2" not in context.user_data


@pytest.mark.asyncio
async def test_new_expense_keeps_previous_message(tmp_path: Path) -> None:
    bot = build_bot(tmp_path)
    context = SimpleNamespace(user_data={})
    query = fake_query("e2:new")
    update = SimpleNamespace(
        callback_query=query,
        effective_user=query.from_user,
        effective_chat=SimpleNamespace(id=100),
    )

    await bot.handle_callback(update, context)

    query.edit_message_text.assert_not_awaited()
    query.message.reply_text.assert_awaited_once()
    assert context.user_data["expense_draft_v2"]["step"] == "date"


@pytest.mark.parametrize("category", list(ExpenseType))
def test_inline_expense_supports_every_category(tmp_path: Path, category: ExpenseType) -> None:
    fields = build_bot(tmp_path)._parse_inline_expense(
        f"19.10.2026 350 Описание с пробелами {category.value.upper()}"
    )
    assert fields == {
        "expense_date": "2026-10-19", "expense_amount": "350",
        "expense_description": "описание с пробелами", "expense_type": category.value,
    }


def test_inline_short_date_uses_current_year(tmp_path: Path) -> None:
    from datetime import datetime
    bot = build_bot(tmp_path)
    fields = bot._parse_inline_expense("19.10 350 Обед в кафе Обед")
    assert fields["expense_date"] == f"{datetime.now(bot._timezone).year}-10-19"


@pytest.mark.parametrize("text", [
    "19.10", "31.02.2026 350 Обед в кафе Обед",
    "19.10.2026 0 Обед в кафе Обед", "19.10.2026 -1 Обед в кафе Обед",
    "19.10.2026 3.50 Обед в кафе Обед", "19.10.2026 350 я Обед",
    "19.10.2026 350 Обед", "19.10.2026 350 Обед в кафе Несуществующая",
])
def test_inline_invalid_fields(tmp_path: Path, text: str) -> None:
    with pytest.raises(ValueError):
        build_bot(tmp_path)._parse_inline_expense(text)


@pytest.mark.asyncio
async def test_inline_add_can_be_confirmed_and_saved(tmp_path: Path) -> None:
    bot = build_bot(tmp_path)
    context = SimpleNamespace(user_data={})
    message = fake_message("/add@expense_bot 19.10.2026 350 Обед в кафе Обед")
    update = SimpleNamespace(message=message, effective_user=message.from_user,
                             effective_chat=SimpleNamespace(id=100))
    await bot.add(update, context)
    draft = context.user_data["expense_draft_v2"]
    assert draft["step"] == "summary"
    assert "Проверь расход" in message.reply_text.call_args.args[0]
    query = fake_query(f"e2:save:{draft['flow_id']}")
    update.callback_query = query
    await bot.handle_callback(update, context)
    records = bot._service._repository.records
    assert len(records) == 1
    assert records[0].expense_description == "обед в кафе"
    assert records[0].expense_type == ExpenseType.LUNCH
    assert "expense_draft_v2" not in context.user_data


@pytest.mark.asyncio
async def test_invalid_inline_add_preserves_existing_draft(tmp_path: Path) -> None:
    bot = build_bot(tmp_path)
    draft = bot._new_draft()
    context = SimpleNamespace(user_data={"expense_draft_v2": draft})
    message = fake_message("/add 31.02.2026 350 Обед в кафе Обед")
    await bot.add(SimpleNamespace(message=message, effective_user=message.from_user), context)
    assert context.user_data["expense_draft_v2"] is draft
    assert "Формат:" in message.reply_text.call_args.args[0]


@pytest.mark.asyncio
async def test_bare_add_still_starts_date_selection(tmp_path: Path) -> None:
    bot = build_bot(tmp_path)
    context = SimpleNamespace(user_data={})
    message = fake_message("/add")
    update = SimpleNamespace(message=message, effective_user=message.from_user,
                             effective_chat=SimpleNamespace(id=100))
    await bot.add(update, context)
    assert context.user_data["expense_draft_v2"]["step"] == "date"
    assert message.reply_text.call_args.args[0] == "Выбери дату траты:"


@pytest.mark.parametrize(("word", "expected"), [
    ("сегодня", "2026-01-01"), ("СЕГОДНЯ", "2026-01-01"),
    ("вчера", "2025-12-31"), ("Вчера", "2025-12-31"),
    ("5", "2026-01-05"),
])
def test_inline_dates_with_default_parts_use_bot_timezone(tmp_path: Path, monkeypatch, word: str, expected: str) -> None:
    from datetime import datetime

    class FixedDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            assert tz == ZoneInfo("Europe/Moscow")
            return cls(2026, 1, 1, 0, 30, tzinfo=tz)

    monkeypatch.setattr("expense_bot.bot.datetime", FixedDatetime)
    fields = build_bot(tmp_path)._parse_inline_expense(f"{word} 350 Обед в кафе Обед")
    assert fields["expense_date"] == expected


@pytest.mark.asyncio
async def test_expired_callback_does_not_process_action(tmp_path: Path) -> None:
    from telegram.error import BadRequest
    bot = build_bot(tmp_path)
    query = fake_query("e2:new")
    query.answer.side_effect = BadRequest("Query is too old and response timeout expired or query id is invalid")
    context = SimpleNamespace(user_data={})
    await bot.handle_callback(SimpleNamespace(callback_query=query), context)
    assert context.user_data == {}
    assert "устарело" in query.message.reply_text.call_args.args[0]
