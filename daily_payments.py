"""Day-level projection of new journal entries, without rewriting legacy balances."""

import math
import re
import threading
from dataclasses import dataclass
from datetime import date, datetime, timedelta

MATRIX = "Розрахуноки"
JOURNAL = "Виплати"
WORKERS = "Працівники"
JOURNAL_HEADERS = (
    "Дата", "Працівник", "Виплачено, грн", "Коригування, грн", "Коментар",
    "Тип операції", "Об’єкт", "Захватка", "Статус захватки", "Хто вніс",
    "Telegram ID", "Отримано від Саші, грн",
)
KEY_HEADER = "Ключ денного запису"
WORKER_FIELDS = ("Частка молодшого майстра, %", "Фонд інструментів, %", "Ключ розрахунків")
EPOCH = date(1899, 12, 30)
FIRST_DAY = date(2026, 12, 26)
LAST_LEGACY_ROW = 77
LOCK = threading.RLock()
MONEY_FORMAT = {"type": "NUMBER", "pattern": "#,##0.00"}
DATE_FORMAT = {"type": "DATE", "pattern": "dd.mm.yyyy"}
PAYMENT_LABELS = {"Аванс": "Аванс", "Повний розрахунок": "Розрахунок", "Розрахунок": "Розрахунок"}
ALIASES = {"сукачов": "володимир сукачов", "романов": "марк"}
ROLES = ("Майстер", "Підсобник", "Молодший майстер")


class NoWorkerBlock(ValueError):
    pass


def normal(value):
    return " ".join(str(value or "").casefold().split())


def col(number):
    name = ""
    while number:
        number, digit = divmod(number - 1, 26)
        name = chr(65 + digit) + name
    return name


def cell(row, column):
    return row[column - 1] if 0 < column <= len(row) else ""


def numeric(value):
    return type(value) in (float, int) and math.isfinite(value)


def parse_day(value):
    if numeric(value) and float(value).is_integer() and 30_000 <= value <= 90_000:
        return EPOCH + timedelta(days=int(value))
    for pattern in ("%d.%m.%Y", "%Y-%m-%d"):
        try:
            return datetime.strptime(str(value).strip(), pattern).date()
        except ValueError:
            pass
    return None


def worker_key(worker):
    uid = str(worker.get("telegram_user_id") or "").strip()
    if re.fullmatch(r"[1-9][0-9]{0,19}", uid):
        return "tg" + uid
    if normal(worker.get("name")) == "поплавський":
        return "poplavskyi"
    return ""


@dataclass(frozen=True)
class Block:
    advance: int
    settlement: int
    balance: int
    key: str
    new: bool


def blocks_for(rows, workers):
    if len(rows) < 2 or normal(cell(rows[1], 1)) != "дата":
        raise ValueError("Не вдалося підтвердити шапку «Розрахунків».")
    headers, fields = rows[:2]
    anchors = [i for i, value in enumerate(headers, 1) if normal(value)]
    names = {}
    for worker in workers:
        names.setdefault(normal(worker["name"]), []).append(worker)
    blocks = {}
    keys = set()
    for index, start in enumerate(anchors):
        label = normal(cell(headers, start))
        stop = anchors[index + 1] if index + 1 < len(anchors) else max(len(fields), len(headers)) + 1
        cols = list(range(start, stop))
        advance = [c for c in cols if normal(cell(fields, c)) == "аванс"]
        settlement = [c for c in cols if normal(cell(fields, c)).startswith("розрахунок")]
        balance = [c for c in cols if normal(cell(fields, c)) == "баланс"]
        if not advance or not settlement:
            continue
        if not balance and label == "резуненко" and start + 2 in cols and not cell(fields, start + 2):
            balance = [start + 2]
        matches = names.get(ALIASES.get(label, label), [])
        if not matches:
            continue
        if len(matches) != 1 or not (len(advance) == len(settlement) == len(balance) == 1):
            raise ValueError(f"Неоднозначна прив'язка блоку «{cell(headers, start)}».")
        worker = matches[0]
        key = worker_key(worker)
        if not key:
            continue
        if key in keys:
            raise ValueError("Один працівник має кілька блоків розрахунку.")
        keys.add(key)
        blocks[normal(worker["name"])] = Block(advance[0], settlement[0], balance[0], key,
                                                worker.get("daily_key") == key)
    return blocks


def range_at(sheet_id, row, column, length=1):
    return {"sheetId": sheet_id, "startRowIndex": row - 1, "endRowIndex": row,
            "startColumnIndex": column - 1, "endColumnIndex": column - 1 + length}


def value_at(sheet_id, row, column, value, *, formula=False, number_format=None):
    kind = "formulaValue" if formula else "numberValue" if numeric(value) else "stringValue"
    data = {"userEnteredValue": {kind: value}}
    fields = "userEnteredValue"
    if number_format:
        data["userEnteredFormat"] = {"numberFormat": number_format}
        fields += ",userEnteredFormat.numberFormat"
    return {"updateCells": {"range": range_at(sheet_id, row, column),
                            "rows": [{"values": [data]}], "fields": fields}}


def append_dimensions(sheet_id, dimension, length):
    return {"appendDimension": {"sheetId": sheet_id, "dimension": dimension, "length": length}}


def marker(metadata_id, key, value, sheet_id):
    return {"createDeveloperMetadata": {"developerMetadata": {
        "metadataId": metadata_id, "metadataKey": key, "metadataValue": value,
        "location": {"sheetId": sheet_id}, "visibility": "DOCUMENT",
    }}}


def formula_delimiter(book):
    locale = book.fetch_sheet_metadata(params={"fields": "properties(locale)"})["properties"]["locale"]
    return "," if locale.startswith(("en", "ja", "zh", "ko")) else ";"


def amount_formulas(block, row, previous, sep):
    def total(kind):
        parts = ("'Виплати'!$C$2:$C", "'Виплати'!$M$2:$M", f'"{block.key}:*"',
                 "'Виплати'!$A$2:$A", f"$A{row}", "'Виплати'!$F$2:$F", f'"{kind}"')
        return f"=SUMIFS({sep.join(parts)})"
    return {
        block.advance: total("Аванс"),
        block.settlement: total("Повний розрахунок"),
        block.balance: f"=ROUND({previous}-{col(block.advance)}{row}+{col(block.settlement)}{row}{sep}2)",
    }


@dataclass(frozen=True)
class DayPlan:
    row: int
    blocks: dict
    requests: list


def day_plan(matrix, unformatted, workers, day, *, sheet_id, row_count, sep):
    if day < FIRST_DAY:
        raise ValueError("Денний розрахунок починається з 26.12.2026.")
    if len(matrix) < LAST_LEGACY_ROW or parse_day(cell(matrix[LAST_LEGACY_ROW - 1], 1)) != FIRST_DAY:
        raise ValueError("Не підтверджено історичний рядок 77 за 26.12.2026. Запис зупинено.")
    blocks = blocks_for(matrix, workers)
    if not blocks:
        raise ValueError("Немає підтверджених блоків працівників.")
    dated = [(parse_day(cell(row, 1)), n) for n, row in enumerate(matrix, 1) if n > LAST_LEGACY_ROW
             and any(v != "" and v is not None for v in row)]
    if any(value is None for value, _ in dated) or any(
            a[0] >= b[0] for a, b in zip(dated, dated[1:])):
        raise ValueError("Під рядком 77 є сторонні або повторні рядки. Дані не перезаписано.")
    found = next((n for value, n in dated if value == day), None)
    if not found and dated and day < dated[-1][0]:
        raise ValueError("Дату пропущено між наявними рядками. Потрібна ручна звірка.")
    row = found or max(len(matrix), LAST_LEGACY_ROW) + 1
    requests = []
    if not found:
        if row_count < row:
            requests.append(append_dimensions(sheet_id, "ROWS", row - row_count))
        requests.append(marker(2_000_000_000 + row, "rahuy_daily_row", day.isoformat(), sheet_id))
        requests.append(value_at(sheet_id, row, 1, (day - EPOCH).days, number_format=DATE_FORMAT))
    for block in blocks.values():
        prior = next((n for n in range(min(row - 1, len(unformatted)), 2, -1)
                      if numeric(cell(unformatted[n - 1], block.balance))), None)
        if not prior and not block.new:
            raise ValueError(f"Немає підтвердженого стартового балансу для колонки {col(block.balance)}.")
        previous = f"{col(block.balance)}{prior}" if prior else "0"
        for c, formula in amount_formulas(block, row, previous, sep).items():
            existing = cell(matrix[row - 1], c) if found else ""
            if existing not in ("", None, formula):
                raise ValueError(f"У {col(c)}{row} уже є інший запис. Його не змінено.")
            if existing != formula:
                requests.append(value_at(sheet_id, row, c, formula, formula=True, number_format=MONEY_FORMAT))
    return DayPlan(row, blocks, requests)


def journal_header(journal):
    header = journal.row_values(1)
    if tuple(map(normal, header[:12])) != tuple(map(normal, JOURNAL_HEADERS)):
        raise ValueError("Не підтверджено колонки A:L журналу «Виплати».")
    return header


def journal_setup(journal):
    if cell(journal_header(journal), 13) == KEY_HEADER:
        return []
    if journal.col_count >= 13 and any(v not in ("", None) for v in journal.col_values(13, value_render_option="FORMULA")):
        raise ValueError("Службова колонка M журналу вже використовується.")
    requests = [append_dimensions(journal.id, "COLUMNS", 13 - journal.col_count)] if journal.col_count < 13 else []
    requests.extend([
        value_at(journal.id, 1, 13, KEY_HEADER),
        {"updateDimensionProperties": {
            "range": {"sheetId": journal.id, "dimension": "COLUMNS", "startIndex": 12, "endIndex": 13},
            "properties": {"hiddenByUser": True}, "fields": "hiddenByUser",
        }},
    ])
    return requests


def get_plan(book, matrix, workers, day, *, rows=None):
    return day_plan(rows if rows is not None else matrix.get_all_values(value_render_option="FORMULA"),
                    matrix.get_all_values(value_render_option="UNFORMATTED_VALUE"),
                    workers, day, sheet_id=matrix.id, row_count=matrix.row_count,
                    sep=formula_delimiter(book))


def worker_block(plan, worker):
    block = plan.blocks.get(normal(worker["name"]))
    if block is None or block.key != worker_key(worker):
        raise NoWorkerBlock("Працівник не прив'язаний до блоку «Розрахунків».")
    return block


def ensure_day(book, workers, worker, day):
    with LOCK:
        matrix, journal = book.worksheet(MATRIX), book.worksheet(JOURNAL)
        rows = matrix.get_all_values(value_render_option="FORMULA")
        if normal(worker["name"]) not in blocks_for(rows, workers):
            raise NoWorkerBlock("Для працівника ще немає окремого блоку.")
        plan = get_plan(book, matrix, workers, day, rows=rows)
        block = worker_block(plan, worker)
        changes = journal_setup(journal) + plan.requests
        if changes:
            book.batch_update({"requests": changes})
        values = matrix.row_values(plan.row, value_render_option="UNFORMATTED_VALUE")
        day_amounts = tuple(cell(values, c) for c in (block.advance, block.settlement, block.balance))
        if not all(map(numeric, day_amounts)):
            raise ValueError("Баланс поки не розрахувався. Перевірте формули у вкладці «Розрахуноки».")
        return day_amounts


def register_payment(book, workers, worker, day, operation_id, journal_values):
    if len(journal_values) != 12 or not numeric(journal_values[2]) or not 0 < journal_values[2] <= 10**12:
        raise ValueError("Перевірте суму операції.")
    with LOCK:
        matches = [w for w in workers if normal(w["name"]) == normal(worker["name"])
                   and worker_key(w) == worker_key(worker)]
        if len(matches) != 1:
            raise ValueError("Працівник змінився у довіднику. Оберіть його повторно.")
        matrix, journal = book.worksheet(MATRIX), book.worksheet(JOURNAL)
        rows = matrix.get_all_values(value_render_option="FORMULA")
        linked = normal(worker["name"]) in blocks_for(rows, workers)
        plan = get_plan(book, matrix, workers, day, rows=rows) if linked else None
        prefix = worker_block(plan, worker).key if plan else "unlinked"
        key = f"{prefix}:{operation_id.hex}"
        setup = journal_setup(journal)
        if not setup and key in journal.col_values(13):
            return linked
        values = [{"userEnteredValue": {"numberValue": (day - EPOCH).days},
                   "userEnteredFormat": {"numberFormat": DATE_FORMAT}}]
        values.extend({"userEnteredValue": {"numberValue" if numeric(x) else "stringValue": x}}
                      for x in [*journal_values[1:], key])
        request = {"appendCells": {"sheetId": journal.id, "rows": [{"values": values}],
                                   "fields": "userEnteredValue,userEnteredFormat.numberFormat"}}
        safeguard = marker(1_000_000_000 + operation_id.int % 1_000_000_000, "rahuy_daily_payment", key, journal.id)
        try:
            book.batch_update({"requests": setup + (plan.requests if plan else []) + [safeguard, request]})
        except Exception:
            if journal.row_values(1)[12:13] == [KEY_HEADER] and key in journal.col_values(13):
                return linked  # A retry after an uncertain response must not append again.
            raise
        return linked


def history(book, workers, worker, today):
    matrix, journal = book.worksheet(MATRIX), book.worksheet(JOURNAL)
    rows = matrix.get_all_values(value_render_option="UNFORMATTED_VALUE")
    block = blocks_for(rows, workers).get(normal(worker["name"]))
    if block is None:
        return None
    journal_header(journal)
    entries = {}
    for row in journal.get_all_values(value_render_option="UNFORMATTED_VALUE")[1:]:
        day, kind, amount = parse_day(cell(row, 1)), cell(row, 6), cell(row, 3)
        key = str(cell(row, 13) or "")
        matches = key.startswith(block.key + ":") or (
            (not key or key.startswith("unlinked:")) and normal(cell(row, 2)) == normal(worker["name"])
        )
        if matches and day and day <= today and kind in PAYMENT_LABELS and numeric(amount):
            entries.setdefault(day, []).append((PAYMENT_LABELS[kind], amount))
    balances = {}
    for row in rows[LAST_LEGACY_ROW:]:
        day, amount = parse_day(cell(row, 1)), cell(row, block.balance)
        if day and day <= today and numeric(amount):
            balances[day] = amount
    days = sorted(set(entries) | set(balances), reverse=True)[:10]
    return [(day, entries.get(day, [])[-10:], balances.get(day)) for day in days]


def colored_header(sheet_id, row, first, count, *, title=False):
    color = {"red": .91, "green": .94, "blue": .99} if title else {"red": .945, "green": .952, "blue": .96}
    return {"repeatCell": {"range": range_at(sheet_id, row, first, count), "cell": {"userEnteredFormat": {
        "backgroundColorStyle": {"rgbColor": color}, "textFormat": {"bold": True, "fontSize": 11 if title else 10},
        "horizontalAlignment": "CENTER", "verticalAlignment": "MIDDLE", "wrapStrategy": "WRAP",
    }}, "fields": "userEnteredFormat(backgroundColorStyle,textFormat,horizontalAlignment,verticalAlignment,wrapStrategy)"}}


def onboarding_requests(roster, matrix, *, roster_id, roster_cols, matrix_id, matrix_cols, day, draft, sep):
    name, uid, role = (draft[key] for key in ("name", "telegram_user_id", "role"))
    if (not re.fullmatch(r"[1-9][0-9]{0,19}", uid) or
            not re.fullmatch(r"[^\d\n\r|=+@<>]{2,80}", name.strip()) or role not in ROLES):
        raise ValueError("Перевірте ім'я, Telegram ID і роль працівника.")
    if (not roster or normal(cell(roster[0], 1)) not in {"", "telegram_user_id", "telegram id"}
            or tuple(normal(v) for v in roster[0][1:5]) != ("піб", "роль", "бригада", "active")
            or normal(cell(roster[0], 7)) != "ставка, грн/год"
            or normal(cell(roster[0], 8)) != "початковий баланс, грн"):
        raise ValueError("Не підтверджено структуру довідника працівників.")
    if role == "Підсобник" and (not numeric(draft.get("rate")) or not 0 < draft["rate"] <= 100_000):
        raise ValueError("Для підсобника потрібен тариф у грн/год.")
    if role == "Молодший майстер":
        share, fund = draft.get("share"), draft.get("fund")
        if (not numeric(share) or not numeric(fund) or not 0 < share <= 100 or not 0 <= fund <= 100
                or round(share * 100) + round(fund * 100) > 10_000):
            raise ValueError("Частка працівника й фонд разом не можуть перевищувати 100%.")
    if any(str(cell(row, 1)).strip() == uid or normal(cell(row, 2)) == normal(name) for row in roster[1:]):
        raise ValueError("Працівник з таким ім'ям або Telegram ID уже є.")
    if (len(matrix) < LAST_LEGACY_ROW or parse_day(cell(matrix[LAST_LEGACY_ROW - 1], 1)) != FIRST_DAY
            or normal(cell(matrix[1], 1)) != "дата" or any(normal(v) == normal(name) for v in matrix[0] if v)):
        raise ValueError("Не вдалося підтвердити новий блок працівника.")

    requests = []
    if roster_cols < 15:
        requests.append(append_dimensions(roster_id, "COLUMNS", 15 - roster_cols))
    for c, label in enumerate(WORKER_FIELDS, start=13):
        header = cell(roster[0], c)
        if header not in ("", None, label) or (not header and any(cell(row, c) not in ("", None) for row in roster[1:])):
            raise ValueError("Службові колонки довідника вже зайняті. Дані не змінено.")
        if not header:
            requests.append(value_at(roster_id, 1, c, label))

    key = "tg" + uid
    worker = [uid, name, role, "", True, "", draft.get("rate", ""), 0, "", "", "", "",
              draft["share"] / 100 if role == "Молодший майстер" else "",
              draft["fund"] / 100 if role == "Молодший майстер" else "", key]
    values = []
    for c, value in enumerate(worker, start=1):
        kind = "boolValue" if type(value) is bool else "numberValue" if numeric(value) else "stringValue"
        item = {"userEnteredValue": {kind: value}}
        if c in (13, 14) and numeric(value):
            item["userEnteredFormat"] = {"numberFormat": {"type": "PERCENT", "pattern": "0.##%"}}
        values.append(item)
    requests.append({"appendCells": {"sheetId": roster_id, "rows": [{"values": values}],
                                     "fields": "userEnteredValue,userEnteredFormat.numberFormat"}})

    # Grow only at the far right; all historical coordinates remain unchanged.
    start = matrix_cols + 1
    requests.append(append_dimensions(matrix_id, "COLUMNS", 3))
    requests.append(value_at(matrix_id, 1, start, name))
    requests.append({"mergeCells": {"range": range_at(matrix_id, 1, start, 3), "mergeType": "MERGE_ALL"}})
    requests.append(colored_header(matrix_id, 1, start, 3, title=True))
    for c, label, width in zip(range(start, start + 3), ("Аванс", "Розрахунок", "Баланс"), (75, 105, 83)):
        requests.extend([value_at(matrix_id, 2, c, label), {"updateDimensionProperties": {
            "range": {"sheetId": matrix_id, "dimension": "COLUMNS", "startIndex": c - 1, "endIndex": c},
            "fields": "pixelSize", "properties": {"pixelSize": width},
        }}])
    requests.append(colored_header(matrix_id, 2, start, 3))
    today_rows = [n for n, row in enumerate(matrix, 1) if n > LAST_LEGACY_ROW and parse_day(cell(row, 1)) == day]
    if len(today_rows) > 1:
        raise ValueError("За сьогодні є кілька нових рядків. Спочатку звірте дати.")
    if today_rows:
        row = today_rows[0]
        block = Block(start, start + 1, start + 2, key, True)
        for c, formula in amount_formulas(block, row, "0", sep).items():
            requests.append(value_at(matrix_id, row, c, formula, formula=True, number_format=MONEY_FORMAT))
    return requests


def add_worker(book, draft, day):
    with LOCK:
        roster, matrix, journal = (book.worksheet(name) for name in (WORKERS, MATRIX, JOURNAL))
        requests = journal_setup(journal) + onboarding_requests(
            roster.get_all_values(value_render_option="FORMULA"),
            matrix.get_all_values(value_render_option="FORMULA"),
            roster_id=roster.id, roster_cols=roster.col_count, matrix_id=matrix.id,
            matrix_cols=matrix.col_count, day=day, draft=draft, sep=formula_delimiter(book),
        )
        book.batch_update({"requests": requests})
