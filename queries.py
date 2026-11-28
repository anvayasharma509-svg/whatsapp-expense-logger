import anthropic
import calendar
from datetime import date, datetime
from collections import defaultdict
from decimal import Decimal, InvalidOperation, ROUND_DOWN, ROUND_HALF_UP
import config
import sheets

_client = None

# Spend up to this multiple of the day's pace is a caution; beyond it is an alarm.
PACE_CAUTION = Decimal("1.2")
# A single expense above this share of the monthly limit is flagged as a big spend.
BIG_SPEND_SHARE = Decimal("0.10")


def _today() -> date:
    return date.today()


def _get_client() -> anthropic.Anthropic:
    global _client
    if _client is None:
        _client = anthropic.Anthropic(api_key=config.ANTHROPIC_API_KEY)
    return _client


def _current_month() -> str:
    return date.today().strftime("%b %Y")


def _prev_months(n: int) -> list:
    """Return the last n month strings including the current month."""
    today = date.today()
    year, month = today.year, today.month
    result = []
    for _ in range(n):
        result.append(date(year, month, 1).strftime("%b %Y"))
        month -= 1
        if month == 0:
            month = 12
            year -= 1
    return result


def _safe_sum(rows: list) -> float:
    total = 0.0
    for row in rows:
        if len(row) > 2 and row[2]:
            try:
                total += float(row[2])
            except ValueError:
                pass
    return total


def format_inr(amount) -> str:
    """Indian digit grouping: 150000 -> Rs 1,50,000."""
    q = Decimal(str(amount)).quantize(Decimal("0.01"))
    sign = "-" if q < 0 else ""
    whole, _, paise = f"{abs(q):.2f}".partition(".")
    head, tail = whole[:-3], whole[-3:]
    groups = []
    while len(head) > 2:
        groups.insert(0, head[-2:])
        head = head[:-2]
    if head:
        groups.insert(0, head)
    grouped = ",".join(groups + [tail])
    paise_part = f".{paise}" if paise != "00" else ""
    return f"{sign}₹{grouped}{paise_part}"


def _month_spent(sheet_id: str, month: str) -> Decimal:
    total = Decimal(0)
    for row in sheets.get_month_rows(sheet_id, month):
        if len(row) > 2 and row[2] != "":
            try:
                total += Decimal(str(row[2]))
            except InvalidOperation:
                pass
    return total


def _received_by_party(sheet_id: str, month: str):
    """Returns (by_party, display_names, total) for one 'Mon YYYY' month. Raises ValueError on a bad month."""
    prefix = datetime.strptime(month, "%b %Y").strftime("%Y-%m")
    by_party = {}
    names = {}
    total = Decimal(0)
    for row in sheets.get_received_rows(sheet_id):
        if len(row) < 3 or not row[0].startswith(prefix):
            continue
        try:
            amount = Decimal(str(row[2]))
        except InvalidOperation:
            continue
        key = row[1].strip().lower()
        names.setdefault(key, row[1].strip())
        by_party[key] = by_party.get(key, Decimal(0)) + amount
        total += amount
    assert sum(by_party.values()) == total
    return by_party, names, total


def total_received(sheet_id: str, month: str = None) -> str:
    month = month or _current_month()
    try:
        by_party, names, total = _received_by_party(sheet_id, month)
    except ValueError:
        return f"Could not understand the month {month}."

    if not by_party:
        return f"No money received in {month}."

    lines = [f"- {names[k]}: {format_inr(v)}" for k, v in sorted(by_party.items(), key=lambda kv: -kv[1])]
    return f"Received in {month}: {format_inr(total)}\n" + "\n".join(lines)


def month_summary(sheet_id: str, month: str = None) -> str:
    """Received, spent, and net (received minus spent) for one month."""
    month = month or _current_month()
    try:
        _, _, received = _received_by_party(sheet_id, month)
    except ValueError:
        return f"Could not understand the month {month}."
    spent = _month_spent(sheet_id, month)
    net = received - spent

    if net > 0:
        net_line = f"Net: +{format_inr(net)} (more came in than went out)"
    elif net < 0:
        net_line = f"Net: {format_inr(net)} (spent more than came in)"
    else:
        net_line = f"Net: {format_inr(net)}"
    return (
        f"{month} summary\n"
        f"Received: {format_inr(received)}\n"
        f"Spent: {format_inr(spent)}\n"
        f"{net_line}"
    )


def limit_alerts(sheet_id: str, entries: list, limit: Decimal) -> str:
    """Check each month the new entries landed in against the limit."""
    added_by_month = defaultdict(Decimal)
    for entry in entries:
        try:
            added_by_month[sheets._tab_from_entry_date(entry.get("date", ""))] += Decimal(str(entry.get("amount") or 0))
        except InvalidOperation:
            pass
    return "".join(limit_alert(sheet_id, m, added, limit) for m, added in added_by_month.items())


def _rupees(amount: Decimal, rounding=ROUND_HALF_UP) -> Decimal:
    return amount.quantize(Decimal("1"), rounding=rounding)


def limit_alert(sheet_id: str, month: str, added: Decimal, limit: Decimal) -> str:
    """Compare the month's spend to an even daily pace of the limit and return alert lines."""
    total = _month_spent(sheet_id, month)
    first = datetime.strptime(month, "%b %Y").date()
    days = calendar.monthrange(first.year, first.month)[1]
    today = _today()
    if (first.year, first.month) == (today.year, today.month):
        day = today.day
    elif first < today:
        day = days
    else:
        day = 1

    daily = limit / days
    expected = daily * day
    days_left = days - day
    date_label = f"{day} {first.strftime('%b')}"
    lines = []

    if added > limit * BIG_SPEND_SHARE:
        lines.append(f"\U0001f4b8 Big spend: {format_inr(added)} is {added / daily:.1f} days of budget in one go.")

    if total > limit:
        if total - added <= limit:
            msg = (
                f"\U0001f6a8\U0001f6a8 BUDGET BLOWN \U0001f6a8\U0001f6a8\n"
                f"You just crossed your {format_inr(limit)} limit for {month}. Spent: {format_inr(total)}."
            )
            if days_left:
                msg += f"\n{days_left} days still left. Stop all non-essential spending."
            lines.append(msg)
        else:
            lines.append(
                f"\U0001f6a8 Over budget by {format_inr(total - limit)} ({month} total {format_inr(total)}). "
                "Every rupee now is overspending."
            )
        return "".join(f"\n\n{line}" for line in lines)

    remaining = limit - total
    if days_left:
        allowance = _rupees(remaining / days_left, ROUND_DOWN)
        allowance_line = f"To stay within {format_inr(limit)}, spend under {format_inr(allowance)}/day for the next {days_left} days."
    else:
        allowance_line = f"{format_inr(remaining)} left for today."

    if total <= expected:
        lines.append(f"✅ On track: {format_inr(_rupees(expected - total))} under pace for {date_label}.")
    elif total <= expected * PACE_CAUTION:
        lines.append(
            f"⚠️ Ahead of pace by {format_inr(_rupees(total - expected))} "
            f"(budget up to {date_label} was {format_inr(_rupees(expected))}). Go easy.\n{allowance_line}"
        )
    else:
        lines.append(
            f"\U0001f6a8 OVERSPENDING ALERT \U0001f6a8\n"
            f"{date_label}: you've spent {format_inr(total)}. Your budget up to today was "
            f"{format_inr(_rupees(expected))} ({(total / expected - 1) * 100:.0f}% over pace).\n"
            f"You've used {total / daily:.0f} days of budget in {day} days.\n{allowance_line}"
        )
    return "".join(f"\n\n{line}" for line in lines)


def total_month(sheet_id: str, month: str = None) -> str:
    month = month or _current_month()
    rows = sheets.get_month_rows(sheet_id, month)
    if not rows:
        return f"No entries found for {month}."
    return f"{month} total: {int(_safe_sum(rows)):,}"


def total_category(sheet_id: str, category: str, month: str = None) -> str:
    month = month or _current_month()
    rows = sheets.get_month_rows(sheet_id, month)
    filtered = [r for r in rows if len(r) > 1 and r[1].lower() == category.lower()]
    if not filtered:
        return f"No {category} entries found for {month}."
    return f"{category} total for {month}: {int(_safe_sum(filtered)):,}"


def recent(sheet_id: str, n: int = 5, month: str = None) -> str:
    month = month or _current_month()
    rows = sheets.get_month_rows(sheet_id, month)
    if not rows:
        return f"No entries found for {month}."
    last_n = rows[-n:]
    lines = []
    for row in last_n:
        date_str = row[0] if len(row) > 0 else ""
        cat = row[1] if len(row) > 1 else ""
        amt = row[2] if len(row) > 2 else ""
        note = row[3] if len(row) > 3 else ""
        line = f"{date_str} - {cat} {amt}"
        if note:
            line += f" ({note})"
        lines.append(line)
    return f"Last {len(last_n)} entries:\n" + "\n".join(lines)


def list_category(sheet_id: str, category: str, month: str = None) -> str:
    month = month or _current_month()
    rows = sheets.get_month_rows(sheet_id, month)
    filtered = [r for r in rows if len(r) > 1 and r[1].lower() == category.lower()]
    if not filtered:
        return f"No {category} entries found for {month}."
    lines = []
    for row in filtered:
        date_str = row[0] if len(row) > 0 else ""
        amt = row[2] if len(row) > 2 else ""
        note = row[3] if len(row) > 3 else ""
        line = f"{date_str} - {amt}"
        if note:
            line += f" ({note})"
        lines.append(line)
    return f"{category} this month:\n" + "\n".join(lines)


def freeform_query(sheet_id: str, question: str) -> str:
    """Answer any spending question by passing 3 months of data to Claude."""
    months = _prev_months(3)
    all_data = sheets.get_months_data(sheet_id, months)

    data_lines = []
    for month in months:
        rows = all_data.get(month, [])
        if rows:
            data_lines.append(f"{month}:")
            for row in rows:
                d = row[0] if len(row) > 0 else ""
                cat = row[1] if len(row) > 1 else ""
                amt = row[2] if len(row) > 2 else ""
                note = row[3] if len(row) > 3 else ""
                line = f"  {d} | {cat} | {amt}"
                if note:
                    line += f" | {note}"
                data_lines.append(line)

    if not data_lines:
        return "No data found for the last 3 months."

    data_text = "\n".join(data_lines)
    response = _get_client().messages.create(
        model="claude-sonnet-4-6",
        max_tokens=512,
        system=(
            "You are a personal expense analyst. Answer the user's question about their spending data concisely. "
            "Use plain text only, no markdown. Format amounts as plain numbers without currency symbols."
        ),
        messages=[{"role": "user", "content": f"My expense data:\n{data_text}\n\nQuestion: {question}"}],
    )
    return response.content[0].text.strip()
