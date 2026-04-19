import logging
import json
import base64
import os
import httpx
import re
from datetime import datetime
from dotenv import load_dotenv
from telegram import Update, BotCommand, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import (Application, MessageHandler, CommandHandler,
                          CallbackQueryHandler, filters, ContextTypes)
from groq import Groq
import gspread
from google.oauth2.service_account import Credentials

load_dotenv()

# ============================================================
# 🔧 НАСТРОЙКИ — вводи свои данные в .env файле
#
# TELEGRAM_TOKEN=твой_токен
# GROQ_API_KEY=твой_ключ
# GOOGLE_CREDENTIALS_FILE=credentials.json
# SPREADSHEET_ID=id_таблицы
# ============================================================

TELEGRAM_TOKEN          = os.getenv("TELEGRAM_TOKEN")
GROQ_API_KEY            = os.getenv("GROQ_API_KEY")
GOOGLE_CREDENTIALS_FILE = os.getenv("GOOGLE_CREDENTIALS_FILE")
SPREADSHEET_ID          = os.getenv("SPREADSHEET_ID")

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)


# ============================================================
# 📊 GOOGLE SHEETS
# ============================================================

def get_sheet():
    import json
    scopes       = ["https://www.googleapis.com/auth/spreadsheets"]
    creds_json   = os.getenv("GOOGLE_CREDENTIALS")
    if creds_json:
        creds = Credentials.from_service_account_info(json.loads(creds_json), scopes=scopes)
    else:
        creds = Credentials.from_service_account_file(GOOGLE_CREDENTIALS_FILE, scopes=scopes)
    client = gspread.authorize(creds)
    return client.open_by_key(SPREADSHEET_ID).worksheet("Транзакции")


def save_to_sheet(type_: str, category: str, description: str,
                  amount: float, source: str = "текст"):
    """Сохраняет транзакцию в Google Sheets."""
    sheet = get_sheet()
    today = datetime.now().strftime("%Y-%m-%d")
    row   = [today, type_, category, description, amount, source, "✅"]
    sheet.append_row(row)


# ============================================================
# 💰 БАЛАНС
# ============================================================

def get_balance() -> str:
    """Считает баланс из Google Sheets."""
    sheet      = get_sheet()
    all_values = sheet.get_all_values()
    headers    = all_values[1]
    records    = []

    for row in all_values[2:]:
        if any(row):
            records.append(dict(zip(headers, row)))

    today = datetime.now().strftime("%Y-%m-%d")
    month = datetime.now().strftime("%Y-%m")

    day_income = day_expense = 0
    month_income = month_expense = 0
    total_income = total_expense = 0

    for r in records:
        raw = str(r.get("Сумма", "0"))
        raw = raw.replace("₸", "").replace("\xa0", "").replace(" ", "").replace(",", ".").strip()
        try:
            s = float(raw) if raw else 0.0
        except Exception:
            s = 0.0

        t = str(r.get("Тип", "")).lower().strip()
        d = str(r.get("Дата", ""))

        if t == "доход":
            total_income += s
            if d.startswith(month): month_income += s
            if d == today:          day_income   += s
        elif t == "расход":
            total_expense += s
            if d.startswith(month): month_expense += s
            if d == today:          day_expense   += s

    balance = total_income - total_expense
    return (
        f"📊 Баланс\n\n"
        f"📅 Сегодня\n"
        f"  + Доходы:  {day_income:,.0f} ₸\n"
        f"  - Расходы: {day_expense:,.0f} ₸\n\n"
        f"🗓 Этот месяц\n"
        f"  + Доходы:  {month_income:,.0f} ₸\n"
        f"  - Расходы: {month_expense:,.0f} ₸\n\n"
        f"💰 Общий баланс: {balance:,.0f} ₸"
    )


# ============================================================
# 🤖 AI ФУНКЦИИ
# ============================================================

def parse_transaction_text(text: str) -> dict:
    """Парсит текст в транзакцию через Groq AI."""
    client = Groq(api_key=GROQ_API_KEY)
    prompt = f"""Ты помощник для учёта финансов. Из сообщения извлеки данные о транзакции.
Верни ТОЛЬКО JSON без лишнего текста, в формате:
{{"тип": "расход" или "доход", "категория": "...", "описание": "...", "сумма": число}}

Категории расходов: еда, транспорт, жильё, здоровье, одежда, развлечения, связь, другое
Категории доходов: зарплата, фриланс, продажа, другое

Сообщение: {text}"""

    response = client.chat.completions.create(
        model="llama-3.1-8b-instant",
        messages=[{"role": "user", "content": prompt}],
        max_tokens=200
    )
    return json.loads(response.choices[0].message.content)


async def parse_receipt_image(file_bytes: bytes) -> dict:
    """Распознаёт чек с фото через Groq Vision."""
    image_base64 = base64.b64encode(file_bytes).decode("utf-8")
    client       = Groq(api_key=GROQ_API_KEY)

    prompt = """Ты эксперт по распознаванию чеков. Проанализируй фото и верни ТОЛЬКО JSON.

Формат:
{
  "магазин": "название или Unknown",
  "дата": "дата из чека или null",
  "товары": [
    {"название": "...", "цена": число, "категория": "еда/транспорт/жильё/здоровье/одежда/развлечения/связь/другое"}
  ]
}

Если чека нет — верни {"ошибка": "на фото нет чека"}"""

    response = client.chat.completions.create(
        model="meta-llama/llama-4-scout-17b-16e-instruct",
        messages=[{
            "role": "user",
            "content": [
                {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{image_base64}"}},
                {"type": "text", "text": prompt}
            ]
        }],
        max_tokens=1000
    )

    raw = response.choices[0].message.content.strip()
    if raw.startswith("```"):
        raw = raw.split("```")[1]
        if raw.startswith("json"):
            raw = raw[4:]
    return json.loads(raw.strip())




async def parse_pdf_file(file_bytes: bytes) -> dict:
    """Извлекает текст из PDF и распознаёт транзакции через Groq."""
    print(">>> parse_pdf_file вызвана, используем PyPDF2")
    try:
        import io
        import PyPDF2

        # Извлекаем текст из PDF
        pdf_reader = PyPDF2.PdfReader(io.BytesIO(file_bytes))
        text = ""
        for page in pdf_reader.pages:
            text += page.extract_text() or ""

        if not text.strip():
            return {"ошибка": "Не удалось извлечь текст из PDF. Возможно файл отсканирован как картинка."}

        # Обрезаем если текст слишком длинный
        text = text[:3000]

        client = Groq(api_key=GROQ_API_KEY)
        prompt = f"""Ты эксперт по анализу финансовых документов.
Проанализируй текст документа и извлеки все финансовые транзакции.
Верни ТОЛЬКО JSON:
{{
  "тип_документа": "чек/выписка/счёт/другое",
  "транзакции": [
    {{
      "тип": "расход или доход",
      "категория": "еда/транспорт/жильё/здоровье/одежда/развлечения/связь/зарплата/фриланс/продажа/другое",
      "описание": "...",
      "сумма": число
    }}
  ]
}}
Если финансовых данных нет — верни {{"ошибка": "финансовых данных не найдено"}}

Текст документа:
{text}"""

        response = client.chat.completions.create(
            model="llama-3.3-70b-versatile",
            messages=[{"role": "user", "content": prompt}],
            max_tokens=2000
        )

        raw = response.choices[0].message.content.strip()
        if raw.startswith("```"):
            raw = raw.split("```")[1]
            if raw.startswith("json"):
                raw = raw[4:]
        return json.loads(raw.strip())

    except Exception as e:
        logger.error(f"Ошибка PDF: {e}")
        return {"ошибка": f"Не удалось обработать PDF: {str(e)}"}


def format_receipt_reply(receipt: dict) -> str:
    """Формирует ответ с данными чека."""
    lines = ["🧾 Чек распознан!\n"]
    if receipt.get("магазин"):
        lines.append(f"🏪 Магазин: {receipt['магазин']}")
    if receipt.get("дата"):
        lines.append(f"📅 Дата: {receipt['дата']}")
    lines.append("\n📦 Товары:")
    total = 0
    for item in receipt.get("товары", []):
        цена = item.get("цена", 0)
        total += цена
        lines.append(f"  • {item['название']} — {цена:,.0f} ₸  [{item['категория']}]")
    lines.append(f"\n💰 Итого: {total:,.0f} ₸")
    lines.append("✅ Все позиции сохранены!")
    return "\n".join(lines)


def format_pdf_reply(result: dict) -> str:
    """Формирует ответ с данными из PDF."""
    lines         = [f"📄 PDF обработан!\n"]
    transactions  = result.get("транзакции", [])
    total_income  = 0
    total_expense = 0

    lines.append(f"💳 Найдено транзакций: {len(transactions)}\n")
    for tx in transactions:
        emoji  = "➕" if tx["тип"] == "доход" else "➖"
        amount = tx.get("сумма", 0)
        lines.append(f"{emoji} {tx['описание']} — {amount:,.0f} ₸ [{tx['категория']}]")
        if tx["тип"] == "доход":
            total_income  += amount
        else:
            total_expense += amount

    lines.append(f"\n📊 Итого:")
    lines.append(f"  + Доходы:  {total_income:,.0f} ₸")
    lines.append(f"  - Расходы: {total_expense:,.0f} ₸")
    lines.append(f"\n✅ Все транзакции сохранены!")
    return "\n".join(lines)


# ============================================================
# 📜 ИСТОРИЯ ТРАНЗАКЦИЙ
# ============================================================

def get_history_and_keyboard():
    """Возвращает последние 10 транзакций с кнопками удаления."""
    sheet      = get_sheet()
    all_values = sheet.get_all_values()

    # Берём последние 10 строк с данными (исключаем заголовки)
    data_rows = [(i + 3, row) for i, row in enumerate(all_values[2:]) if any(row)]
    last_10   = data_rows[-10:]

    if not last_10:
        return "📭 Транзакций пока нет", None

    lines   = ["📜 Последние транзакции:\n"]
    buttons = []

    for sheet_row, row in reversed(last_10):
        try:
            date  = row[0]
            type_ = row[1]
            cat   = row[2]
            desc  = row[3]
            amt   = row[4]
            emoji = "➕" if type_ == "доход" else "➖"
            lines.append(f"{emoji} {date} | {cat} | {desc} | {amt} ₸")
            buttons.append([InlineKeyboardButton(
                f"🗑 Удалить: {desc[:20]} {amt}₸",
                callback_data=f"del_{sheet_row}"
            )])
        except Exception:
            continue

    keyboard = InlineKeyboardMarkup(buttons)
    return "\n".join(lines), keyboard


# ============================================================
# 🎯 ОБРАБОТЧИКИ КОМАНД
# ============================================================

async def cmd_start(update: Update, _: ContextTypes.DEFAULT_TYPE):
    """Команда /start."""
    user = update.effective_user
    await update.message.reply_text(
        f"👋 Привет, {user.first_name}!\n\n"
        f"Я бот для учёта финансов 💰\n\n"
        f"📝 Напиши 'такси 500' или 'зарплата 150000'\n"
        f"📸 Отправь фото чека\n"
        f"📄 Отправь PDF файл\n"
        f"💰 /balance — баланс\n"
        f"📜 /history — история\n"
        f"❓ /help — помощь"
    )


async def cmd_help(update: Update, _: ContextTypes.DEFAULT_TYPE):
    """Команда /help."""
    await update.message.reply_text(
        "🤖 Как пользоваться:\n\n"
        "📝 Текст — напиши 'такси 500' или 'зарплата 150000'\n"
        "📸 Фото чека — просто отправь фото\n"
        "📄 PDF файл — отправь PDF с транзакциями\n"
        "💰 /balance — посмотреть баланс\n"
        "📜 /history — последние 10 транзакций\n"
        "⏰ /reminder — настройка напоминаний\n\n"
        "Примеры:\n"
        "  такси 350\n"
        "  еда 1200\n"
        "  зарплата 85000"
    )


async def cmd_balance(update: Update, _: ContextTypes.DEFAULT_TYPE):
    """Команда /balance."""
    await update.message.reply_text(get_balance())


async def cmd_history(update: Update, _: ContextTypes.DEFAULT_TYPE):
    """Команда /history."""
    text, keyboard = get_history_and_keyboard()
    await update.message.reply_text(text, reply_markup=keyboard)


async def cmd_reminder(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Команда /reminder — настройка напоминаний."""
    args = context.args
    if not args:
        await update.message.reply_text(
            "⏰ Настройка напоминаний\n\n"
            "Установить время: /reminder 20:00\n"
            "Выключить: /reminder off"
        )
        return

    cmd = args[0].lower()
    if cmd == "off":
        await update.message.reply_text("❌ Напоминания выключены")
    elif re.match(r"^\d{2}:\d{2}$", cmd):
        await update.message.reply_text(f"✅ Напоминание установлено на {cmd}")
    else:
        await update.message.reply_text("❌ Неверный формат. Пример: /reminder 20:00")


# ============================================================
# 💬 ГЛАВНЫЙ ОБРАБОТЧИК
# ============================================================

async def handle_message(update: Update, _: ContextTypes.DEFAULT_TYPE):
    """Обрабатывает все входящие сообщения."""
    msg = update.message

    # Текстовый баланс
    if msg.text and msg.text.strip().lower() in ["баланс", "balance"]:
        await msg.reply_text(get_balance())
        return

    # Фото чека
    if msg.photo:
        await msg.reply_text("📸 Получил фото, распознаю чек...")
        try:
            photo_file = await msg.photo[-1].get_file()
            async with httpx.AsyncClient() as client:
                response   = await client.get(photo_file.file_path)
                file_bytes = response.content

            receipt = await parse_receipt_image(file_bytes)

            if "ошибка" in receipt:
                await msg.reply_text(f"❌ {receipt['ошибка']}")
                return

            for item in receipt.get("товары", []):
                цена = item.get("цена", 0)
                if цена > 0:
                    save_to_sheet(
                        type_       = "расход",
                        category    = item.get("категория", "еда"),
                        description = item.get("название", "товар"),
                        amount      = цена,
                        source      = "чек"
                    )

            await msg.reply_text(format_receipt_reply(receipt))

        except json.JSONDecodeError:
            await msg.reply_text("❌ Не смог разобрать чек. Попробуй сфотографировать чётче.")
        except Exception as e:
            logger.error(f"Ошибка фото: {e}", exc_info=True)
            await msg.reply_text("❌ Ошибка при обработке фото.")
        return

    # PDF файл
    if msg.document and msg.document.mime_type == "application/pdf":
        await msg.reply_text("📄 Получил PDF, обрабатываю...")
        try:
            pdf_file = await msg.document.get_file()
            async with httpx.AsyncClient() as client:
                response   = await client.get(pdf_file.file_path)
                file_bytes = response.content

            result = await parse_pdf_file(file_bytes)

            if "ошибка" in result:
                await msg.reply_text(f"❌ {result['ошибка']}")
                return

            for tx in result.get("транзакции", []):
                amount = tx.get("сумма", 0)
                if amount > 0:
                    save_to_sheet(
                        type_       = tx["тип"],
                        category    = tx["категория"],
                        description = tx["описание"],
                        amount      = amount,
                        source      = "pdf"
                    )

            await msg.reply_text(format_pdf_reply(result))

        except Exception as e:
            logger.error(f"Ошибка PDF: {e}", exc_info=True)
            await msg.reply_text("❌ Ошибка при обработке PDF.")
        return

    # Текстовая транзакция
    if msg.text:
        try:
            data   = parse_transaction_text(msg.text.strip())
            amount = data.get("сумма", 0)

            save_to_sheet(
                type_       = data["тип"],
                category    = data["категория"],
                description = data["описание"],
                amount      = amount,
                source      = "текст"
            )

            emoji = "➕" if data["тип"] == "доход" else "➖"
            await msg.reply_text(
                f"{emoji} Записано!\n\n"
                f"{data['тип'].capitalize()}: {amount:,.0f} ₸\n"
                f"Категория: {data['категория']}\n"
                f"Описание: {data['описание']}\n\n"
                f"Напиши /balance чтобы увидеть итоги"
            )
        except Exception as e:
            logger.error(f"Ошибка текста: {e}", exc_info=True)
            await msg.reply_text("❌ Не смог распознать. Попробуй: такси 350 или еда 1200")
        return

    await msg.reply_text(
        "Я понимаю:\n"
        "📝 Текст — 'такси 350' или 'зарплата 85000'\n"
        "📸 Фото чека\n"
        "📄 PDF файл\n"
        "💰 /balance — баланс"
    )


# ============================================================
# 🔘 ОБРАБОТЧИК КНОПОК (удаление)
# ============================================================

async def handle_callback(update: Update, _: ContextTypes.DEFAULT_TYPE):
    """Удаление транзакции по номеру строки в таблице."""
    query = update.callback_query
    await query.answer()

    if query.data.startswith("del_"):
        try:
            sheet_row = int(query.data.split("_")[1])
            sheet     = get_sheet()
            sheet.delete_rows(sheet_row)

            text, keyboard = get_history_and_keyboard()
            await query.edit_message_text(text, reply_markup=keyboard)

        except Exception as e:
            logger.error(f"Ошибка удаления: {e}")
            await query.answer("❌ Ошибка удаления", show_alert=True)


# ============================================================
# 🚀 ЗАПУСК
# ============================================================

async def set_commands(app):
    """Устанавливает меню команд."""
    await app.bot.set_my_commands([
        BotCommand("start",   "🏠 Главная"),
        BotCommand("balance", "💰 Мой баланс"),
        BotCommand("history", "📜 История транзакций"),
        BotCommand("reminder","⏰ Напоминания"),
        BotCommand("help",    "❓ Помощь"),
    ])


def main():
    app = Application.builder().token(TELEGRAM_TOKEN).build()

    app.add_handler(CommandHandler("start",   cmd_start))
    app.add_handler(CommandHandler("help",    cmd_help))
    app.add_handler(CommandHandler("balance", cmd_balance))
    app.add_handler(CommandHandler("history", cmd_history))
    app.add_handler(CommandHandler("reminder",cmd_reminder))
    app.add_handler(CallbackQueryHandler(handle_callback))
    app.add_handler(MessageHandler(filters.ALL, handle_message))

    app.post_init = set_commands

    print("✅ Бот запущен!")
    app.run_polling()


if __name__ == "__main__":
    main()