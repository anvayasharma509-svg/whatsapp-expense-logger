import os
import json
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from googleapiclient.discovery import build
from google.oauth2 import service_account
import config

SCOPES = ["https://www.googleapis.com/auth/spreadsheets"]
HEADERS = ["Date", "Category", "Amount", "Note"]
RECEIVED_TAB = "Received"
RECEIVED_HEADERS = ["Date", "From", "Amount", "Note", "Message ID"]

_service = None
_spreadsheets_api = None
_values_api = None


def _get_service():
    global _service, _spreadsheets_api, _values_api
    if _service is None:
        creds_json = os.environ.get("GOOGLE_CREDENTIALS_JSON")
        if creds_json:
            info = json.loads(creds_json)
            creds = service_account.Credentials.from_service_account_info(info, scopes=SCOPES)
        else:
            creds = service_account.Credentials.from_service_account_file(
                config.GOOGLE_CREDENTIALS_FILE, scopes=SCOPES
            )
        _service = build("sheets", "v4", credentials=creds)
        # Each service.spreadsheets() or .values() call builds a large new object that
        # Python frees slowly, enough to exceed Render's 512 MB. Build them once and reuse.
        _spreadsheets_api = _service.spreadsheets()
        _values_api = _spreadsheets_api.values()
    return _service


def _spreadsheets():
    _get_service()
    return _spreadsheets_api


def _values():
    _get_service()
    return _values_api


def _current_month_tab() -> str:
    return date.today().strftime("%b %Y")


def _tab_from_entry_date(entry_date: str) -> str:
    try:
        d = datetime.strptime(f"{entry_date} {date.today().year}", "%d %b %Y")
        return d.strftime("%b %Y")
    except (ValueError, TypeError):
        return _current_month_tab()


def _ensure_tab(sheet_id: str, tab_name: str) -> None:
    spreadsheet = _spreadsheets().get(
        spreadsheetId=sheet_id, fields="sheets.properties(sheetId,title)"
    ).execute()
    existing = {s["properties"]["title"] for s in spreadsheet["sheets"]}

    if tab_name not in existing:
        _spreadsheets().batchUpdate(
            spreadsheetId=sheet_id,
            body={"requests": [{"addSheet": {"properties": {"title": tab_name}}}]},
        ).execute()
        _values().update(
            spreadsheetId=sheet_id,
            range=f"'{tab_name}'!A1:D1",
            valueInputOption="RAW",
            body={"values": [HEADERS]},
        ).execute()


def _ensure_usage_tab(sheet_id: str) -> None:
    tab_name = "Usage"
    spreadsheet = _spreadsheets().get(
        spreadsheetId=sheet_id, fields="sheets.properties(sheetId,title)"
    ).execute()
    existing = {s["properties"]["title"] for s in spreadsheet["sheets"]}

    if tab_name not in existing:
        _spreadsheets().batchUpdate(
            spreadsheetId=sheet_id,
            body={"requests": [{"addSheet": {"properties": {"title": tab_name}}}]},
        ).execute()
        _values().update(
            spreadsheetId=sheet_id,
            range="'Usage'!A1:C1",
            valueInputOption="RAW",
            body={"values": [["Timestamp", "Intent", "Category"]]},
        ).execute()


def _ensure_received_tab(sheet_id: str) -> None:
    spreadsheet = _spreadsheets().get(
        spreadsheetId=sheet_id, fields="sheets.properties(sheetId,title)"
    ).execute()
    existing = {s["properties"]["title"] for s in spreadsheet["sheets"]}

    if RECEIVED_TAB not in existing:
        _spreadsheets().batchUpdate(
            spreadsheetId=sheet_id,
            body={"requests": [{"addSheet": {"properties": {"title": RECEIVED_TAB}}}]},
        ).execute()
        _values().update(
            spreadsheetId=sheet_id,
            range=f"'{RECEIVED_TAB}'!A1:E1",
            valueInputOption="RAW",
            body={"values": [RECEIVED_HEADERS]},
        ).execute()


def _iso_from_entry_date(entry_date: str) -> str:
    """Convert the parser's 'D Mon' to YYYY-MM-DD. A date later than today belongs to last year."""
    today = date.today()
    try:
        d = datetime.strptime(f"{entry_date} {today.year}", "%d %b %Y").date()
    except (ValueError, TypeError):
        return today.isoformat()
    if d > today:
        d = d.replace(year=today.year - 1)
    return d.isoformat()


def _to_amount(value):
    """Whole rupees as int, otherwise a 2-decimal string. Never a float."""
    try:
        d = Decimal(str(value))
    except (InvalidOperation, TypeError):
        raise ValueError(f"bad amount: {value!r}")
    if not d.is_finite() or d <= 0:
        raise ValueError(f"bad amount: {value!r}")
    if d == d.to_integral_value():
        return int(d)
    return str(d.quantize(Decimal("0.01")))


def append_receipt(entry: dict, sheet_id: str, message_key: str):
    """Append money received to the Received tab. Returns the row, or None if message_key was already logged."""
    _ensure_received_tab(sheet_id)

    existing = _values().get(
        spreadsheetId=sheet_id,
        range=f"'{RECEIVED_TAB}'!E2:E",
    ).execute().get("values", [])
    if any(r and r[0] == message_key for r in existing):
        return None

    row = [
        _iso_from_entry_date(entry.get("date", "")),
        entry.get("party") or "",
        _to_amount(entry.get("amount")),
        entry.get("note") or "",
        message_key,
    ]
    _values().append(
        spreadsheetId=sheet_id,
        range=f"'{RECEIVED_TAB}'!A:E",
        valueInputOption="RAW",
        insertDataOption="INSERT_ROWS",
        body={"values": [row]},
    ).execute()
    return row


def get_received_rows(sheet_id: str) -> list:
    try:
        result = _values().get(
            spreadsheetId=sheet_id,
            range=f"'{RECEIVED_TAB}'!A2:E",
        ).execute()
        return result.get("values", [])
    except Exception:
        return []


def delete_last_receipt(sheet_id: str):
    """Delete the last row of the Received tab. Returns the deleted row as a dict, or None."""
    try:
        values = _values().get(
            spreadsheetId=sheet_id,
            range=f"'{RECEIVED_TAB}'!A:E",
        ).execute().get("values", [])
    except Exception:
        return None

    if len(values) <= 1:
        return None

    last_row = values[-1]
    last_row_index = len(values) - 1

    spreadsheet = _spreadsheets().get(
        spreadsheetId=sheet_id, fields="sheets.properties(sheetId,title)"
    ).execute()
    sheet_gid = next(
        (s["properties"]["sheetId"] for s in spreadsheet["sheets"]
         if s["properties"]["title"] == RECEIVED_TAB),
        None,
    )
    if sheet_gid is None:
        return None

    _spreadsheets().batchUpdate(
        spreadsheetId=sheet_id,
        body={
            "requests": [{
                "deleteDimension": {
                    "range": {
                        "sheetId": sheet_gid,
                        "dimension": "ROWS",
                        "startIndex": last_row_index,
                        "endIndex": last_row_index + 1,
                    }
                }
            }]
        },
    ).execute()

    return {
        "date": last_row[0] if len(last_row) > 0 else "",
        "party": last_row[1] if len(last_row) > 1 else "",
        "amount": last_row[2] if len(last_row) > 2 else "",
    }


def append_expense(entry: dict, sheet_id: str) -> None:
    tab_name = _tab_from_entry_date(entry.get("date", ""))
    _ensure_tab(sheet_id, tab_name)

    row = [
        entry.get("date", ""),
        entry.get("category", ""),
        entry.get("amount", 0),
        entry.get("note") or "",
    ]
    _values().append(
        spreadsheetId=sheet_id,
        range=f"'{tab_name}'!A:D",
        valueInputOption="RAW",
        insertDataOption="INSERT_ROWS",
        body={"values": [row]},
    ).execute()


def batch_append_expenses(entries: list, sheet_id: str) -> None:
    """Append multiple expense rows, grouping by tab to minimise API calls."""
    if not entries:
        return
    from collections import defaultdict
    by_tab = defaultdict(list)
    for entry in entries:
        tab = _tab_from_entry_date(entry.get("date", ""))
        by_tab[tab].append([
            entry.get("date", ""),
            entry.get("category", ""),
            entry.get("amount", 0),
            entry.get("note") or "",
        ])
    for tab_name, rows in by_tab.items():
        _ensure_tab(sheet_id, tab_name)
        _values().append(
            spreadsheetId=sheet_id,
            range=f"'{tab_name}'!A:D",
            valueInputOption="RAW",
            insertDataOption="INSERT_ROWS",
            body={"values": rows},
        ).execute()


def get_month_rows(sheet_id: str, month: str = None) -> list:
    tab_name = month or _current_month_tab()

    try:
        result = _values().get(
            spreadsheetId=sheet_id,
            range=f"'{tab_name}'!A2:D",
        ).execute()
        return result.get("values", [])
    except Exception:
        return []


def get_months_data(sheet_id: str, months: list) -> dict:
    """Fetch data from multiple month tabs. Returns {month: [rows]}."""
    result = {}
    for month in months:
        try:
            r = _values().get(
                spreadsheetId=sheet_id,
                range=f"'{month}'!A2:D",
            ).execute()
            result[month] = r.get("values", [])
        except Exception:
            result[month] = []
    return result


def delete_last_row(sheet_id: str):
    """Delete the last data row from the current month tab. Returns the deleted row or None."""
    tab_name = _current_month_tab()

    try:
        result = _values().get(
            spreadsheetId=sheet_id,
            range=f"'{tab_name}'!A:D",
        ).execute()
        values = result.get("values", [])
    except Exception:
        return None

    # values[0] is header row; need at least one data row
    if len(values) <= 1:
        return None

    last_row = values[-1]
    last_row_index = len(values) - 1  # 0-based index in the sheet

    # Get the numeric sheet ID (sheetId) for the tab
    spreadsheet = _spreadsheets().get(
        spreadsheetId=sheet_id, fields="sheets.properties(sheetId,title)"
    ).execute()
    sheet_gid = None
    for s in spreadsheet["sheets"]:
        if s["properties"]["title"] == tab_name:
            sheet_gid = s["properties"]["sheetId"]
            break

    if sheet_gid is None:
        return None

    _spreadsheets().batchUpdate(
        spreadsheetId=sheet_id,
        body={
            "requests": [{
                "deleteDimension": {
                    "range": {
                        "sheetId": sheet_gid,
                        "dimension": "ROWS",
                        "startIndex": last_row_index,
                        "endIndex": last_row_index + 1,
                    }
                }
            }]
        },
    ).execute()

    return {
        "date": last_row[0] if len(last_row) > 0 else "",
        "category": last_row[1] if len(last_row) > 1 else "",
        "amount": last_row[2] if len(last_row) > 2 else "",
        "note": last_row[3] if len(last_row) > 3 else "",
    }


def log_usage(sheet_id: str, intent: str, category: str = None) -> None:
    """Append a row to the Usage tab tracking message activity per user."""
    try:
        _ensure_usage_tab(sheet_id)
        now = datetime.utcnow().strftime("%Y-%m-%d %H:%M UTC")
        _values().append(
            spreadsheetId=sheet_id,
            range="'Usage'!A:C",
            valueInputOption="RAW",
            insertDataOption="INSERT_ROWS",
            body={"values": [[now, intent, category or ""]]},
        ).execute()
    except Exception:
        pass  # usage logging must never break the main flow
