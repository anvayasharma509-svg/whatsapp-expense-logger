import threading
from collections import deque
import requests
from flask import Flask, request
import config
import parser as expense_parser
import sheets
import queries

app = Flask(__name__)

TELEGRAM_API = f"https://api.telegram.org/bot{config.TELEGRAM_BOT_TOKEN}"

# Deduplication: remember last 200 update IDs to ignore Telegram retries
_seen_updates: deque = deque(maxlen=200)
_seen_lock = threading.Lock()

# Which tab each chat wrote to last, so 'undo' reverses the right thing.
# In memory only: after a restart, undo falls back to the expense tab.
_last_write: dict = {}


def _send_message(chat_id, text: str) -> None:
    requests.post(
        f"{TELEGRAM_API}/sendMessage",
        json={"chat_id": chat_id, "text": text},
        timeout=10,
    )


def _send_typing(chat_id) -> None:
    requests.post(
        f"{TELEGRAM_API}/sendChatAction",
        json={"chat_id": chat_id, "action": "typing"},
        timeout=5,
    )


def _handle_query(query: dict, sheet_id: str) -> str:
    q_type = query.get("type")
    category = query.get("category")
    month = query.get("month")
    n = int(query.get("n") or 5)
    question = query.get("question") or ""

    if q_type == "summary":
        return queries.month_summary(sheet_id, month)
    if q_type == "total_received":
        return queries.total_received(sheet_id, month)
    if q_type == "total_month":
        return queries.total_month(sheet_id, month)
    if q_type == "total_category" and category:
        return queries.total_category(sheet_id, category, month)
    if q_type == "recent":
        return queries.recent(sheet_id, n, month)
    if q_type == "list_category" and category:
        return queries.list_category(sheet_id, category, month)
    if q_type == "freeform" and question:
        return queries.freeform_query(sheet_id, question)
    return "Could not parse that. Try: flight 8977 delhi trip"


def _download_photo(file_id: str) -> bytes:
    resp = requests.get(
        f"{TELEGRAM_API}/getFile",
        params={"file_id": file_id},
        timeout=10,
    ).json()
    file_path = resp["result"]["file_path"]
    image_resp = requests.get(
        f"https://api.telegram.org/file/bot{config.TELEGRAM_BOT_TOKEN}/{file_path}",
        timeout=30,
    )
    return image_resp.content


def _handle_photo(chat_id: int, message: dict, sheet_id: str) -> None:
    _send_typing(chat_id)
    file_id = message["photo"][-1]["file_id"]
    try:
        image_bytes = _download_photo(file_id)
        items = expense_parser.parse_order_screenshot(image_bytes)
    except Exception:
        app.logger.exception("parse_order_screenshot failed")
        _send_message(chat_id, "Could not read that image. Try a clearer screenshot.")
        return

    if not items:
        _send_message(chat_id, "No items found in the screenshot.")
        return

    try:
        sheets.batch_append_expenses(items, sheet_id)
        _last_write[chat_id] = "expense"
        sheets.log_usage(sheet_id, "log_screenshot", "Groceries")
    except Exception:
        app.logger.exception("screenshot sheet write failed")
        _send_message(chat_id, "Parsed the image but could not log items. Try again.")
        return

    lines = "\n".join(f"- {item.get('note', 'Item')} | {item.get('amount')}" for item in items)
    _send_message(chat_id, f"Logged {len(items)} items:\n{lines}{_limit_note(chat_id, sheet_id, items)}")


def _limit_note(chat_id, sheet_id: str, entries: list) -> str:
    limit = config.MONTHLY_LIMITS.get(str(chat_id))
    if limit is None:
        return ""
    try:
        return queries.limit_alerts(sheet_id, entries, limit)
    except Exception:
        app.logger.exception("limit check failed")
        return ""


def _handle_receive(chat_id: int, message: dict, receipt: dict, sheet_id: str) -> None:
    party = receipt.get("party")
    if not party:
        _send_message(chat_id, "Who did you receive that from?")
        return

    message_key = f"{chat_id}:{message.get('message_id')}"
    try:
        row = sheets.append_receipt(receipt, sheet_id, message_key)
    except ValueError:
        app.logger.warning("bad receipt amount: %r", receipt)
        _send_message(chat_id, "What was the amount for that?")
        return
    except Exception:
        app.logger.exception("append_receipt failed for: %r", receipt)
        _send_message(chat_id, "Something went wrong saving that. Try again in a moment.")
        return

    if row is None:
        _send_message(chat_id, "Already logged that one.")
        return

    _last_write[chat_id] = "receipt"
    sheets.log_usage(sheet_id, "receive")
    note = receipt.get("note")
    note_part = f" | {note}" if note else ""
    _send_message(
        chat_id,
        f"Logged: Received {queries.format_inr(row[2])} from {party}{note_part} | {receipt.get('date')}."
        " Reply 'undo' to reverse.",
    )


def _handle_undo(chat_id: int, sheet_id: str) -> None:
    if _last_write.pop(chat_id, None) == "receipt":
        deleted = sheets.delete_last_receipt(sheet_id)
        if deleted:
            _send_message(
                chat_id,
                f"Deleted: Received {queries.format_inr(deleted['amount'])} from {deleted['party']} | {deleted['date']}",
            )
        else:
            _send_message(chat_id, "Nothing to undo.")
        return

    deleted = sheets.delete_last_row(sheet_id)
    if deleted:
        _send_message(
            chat_id,
            f"Deleted: {deleted['category']} | {deleted['amount']} | {deleted['date']}",
        )
    else:
        _send_message(chat_id, "Nothing to undo this month.")


def process_update(update: dict) -> None:
    message = update.get("message") or update.get("edited_message") or {}
    chat = message.get("chat") or {}
    chat_id = chat.get("id")
    body = (message.get("text") or "").strip()

    if chat_id is None:
        return

    sheet_id = config.USER_SHEETS.get(str(chat_id))
    if not sheet_id:
        return

    if message.get("photo"):
        _handle_photo(chat_id, message, sheet_id)
        return

    if not body:
        _send_message(chat_id, "Please send a message to log an expense or query your data.")
        return

    # Typing indicator fires immediately so the user sees the bot is alive
    _send_typing(chat_id)

    # Catch undo before calling Claude to save a round-trip
    if body.lower() in ("undo", "delete last", "undo last"):
        _handle_undo(chat_id, sheet_id)
        return

    try:
        parsed = expense_parser.parse_message(body)
    except Exception:
        app.logger.exception("parse_message failed for: %r", body)
        _send_message(chat_id, "Could not parse that right now. Try again in a moment.")
        return

    error = parsed.get("error")
    if error == "no_amount":
        _send_message(chat_id, "What was the amount for that?")
        return
    if error == "no_party":
        _send_message(chat_id, "Who did you receive that from?")
        return
    if error == "unrecognisable":
        _send_message(chat_id, "Could not parse that. Try: flight 8977 delhi trip")
        return

    intent = parsed.get("intent")

    if intent == "undo":
        _handle_undo(chat_id, sheet_id)

    elif intent == "receive":
        _handle_receive(chat_id, message, parsed.get("receipt") or {}, sheet_id)

    elif intent == "log":
        entry = parsed.get("entry", {})
        try:
            sheets.append_expense(entry, sheet_id)
            _last_write[chat_id] = "expense"
            sheets.log_usage(sheet_id, "log", entry.get("category"))
        except Exception:
            app.logger.exception("append_expense failed for: %r", entry)
            _send_message(chat_id, "Something went wrong saving that. Try again in a moment.")
            return
        note = entry.get("note")
        note_part = f" | {note}" if note else ""
        reply = (
            f"Logged: {entry.get('category')} | {entry.get('amount')}{note_part} | {entry.get('date')}."
            " Reply 'undo' to reverse."
        )
        _send_message(chat_id, reply + _limit_note(chat_id, sheet_id, [entry]))

    elif intent == "query":
        try:
            sheets.log_usage(sheet_id, "query")
            reply = _handle_query(parsed.get("query", {}), sheet_id)
        except Exception:
            app.logger.exception("query failed")
            reply = "Something went wrong reading that. Try again in a moment."
        _send_message(chat_id, reply)

    else:
        _send_message(chat_id, "Could not parse that. Try: flight 8977 delhi trip")


@app.route("/", methods=["GET"])
def health():
    return "OK", 200


@app.route("/webhook", methods=["POST"])
def webhook():
    update = request.get_json(silent=True) or {}
    update_id = update.get("update_id")

    if update_id is not None:
        with _seen_lock:
            if update_id in _seen_updates:
                return "", 200
            _seen_updates.append(update_id)

    process_update(update)
    return "", 200


if __name__ == "__main__":
    app.run(debug=False)
