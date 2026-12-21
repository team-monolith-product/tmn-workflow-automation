import re
from datetime import date

THRESHOLD = 0.60
MAX_LINES = 10
EXCLUDE_RE = re.compile(
    r"(내부\s*인력?\s*인건비|^\s*인건비\s*$|^\s*보수|노무비|임금|부가세|부가가치세|"
    r"간접비|일반관리비|이윤|예비비)"
)
SUMIF_RE = re.compile(r"SUMIF\([^,]+,\s*'?[^'!]*'?!?\$?([A-Z])\$?\d+", re.IGNORECASE)
AMOUNT_RE = re.compile(r"-?\d+(\.\d+)?")


def _num(value) -> float:
    text = re.sub(r"\s+", "", str(value)).replace(",", "").replace("₩", "")
    text = text.removesuffix("원")
    if text in ("", "-"):
        return 0.0
    negative = text.startswith("(") and text.endswith(")")
    if negative:
        text = text[1:-1]
    if not AMOUNT_RE.fullmatch(text):
        raise ValueError(f"금액으로 읽을 수 없는 값: {value!r}")
    return -float(text) if negative else float(text)


def _cell(rows: list[list], row: int, col: int) -> str:
    if row < len(rows) and col < len(rows[row]):
        return rows[row][col]
    return ""


def _space(text) -> str:
    return re.sub(r"\s+", " ", str(text))


def _header(text) -> str:
    return re.sub(r"\s+", "", str(text))


def analyze_budget(values: list[list], formulas: list[list]) -> list[dict]:
    header_row = next(
        i for i, row in enumerate(values) if any(_header(x) == "집행내역" for x in row)
    )
    head = [_header(x) for x in values[header_row]]
    col_exec = head.index("집행내역")
    col_plan = next((i for i, h in enumerate(head) if "집행예정" in h), None)
    col_budget = next(
        (i for i, h in enumerate(head) if "최종" in h and "예산" in h), None
    )
    if col_budget is None:
        col_budget = next((i for i, h in enumerate(head) if "팀모노" in h), None)
    if col_budget is None:
        col_budget = next((i for i, h in enumerate(head) if h == "예산"), None)
    if col_budget is None:
        col_budget = next(
            i for i, x in enumerate(values[header_row + 1]) if _header(x) == "합계"
        )

    items = []
    for row in range(header_row + 1, len(values)):
        match = SUMIF_RE.search(str(_cell(formulas, row, col_exec)))
        if not match:
            continue
        label = str(_cell(values, row, ord(match.group(1)) - 65)).strip()
        context = [str(_cell(values, row, c)).strip() for c in range(4)]
        if not label or any(EXCLUDE_RE.search(x) for x in [label, *context] if x):
            continue
        budget = _num(_cell(values, row, col_budget))
        if budget <= 0:
            continue
        used = _num(_cell(values, row, col_exec))
        if col_plan is not None:
            used += _num(_cell(values, row, col_plan))
        items.append(
            {
                "label": _space(label),
                "budget": budget,
                "used": used,
                "rate": used / budget,
            }
        )
    return items


def _man(amount: float) -> str:
    return f"{amount / 10000:,.0f}만" if abs(amount) >= 10000 else f"{amount:,.0f}원"


def build_budget_message(
    name: str, spreadsheet_id: str, items: list[dict], today: date
) -> str | None:
    low = sorted((i for i in items if i["rate"] <= THRESHOLD), key=lambda x: x["rate"])
    if not low:
        return None
    lines = [
        f":bar_chart: *[{name}] {today.month}월 예산 집행률 점검*",
        f"집행률 60% 이하 항목 *{len(low)}건* (집행+예정 ÷ 우리 예산)",
        "",
    ]
    for item in low[:MAX_LINES]:
        lines.append(
            f"• {item['label']} — *{item['rate'] * 100:.0f}%*"
            f" ({_man(item['budget'])} 중 {_man(item['used'])})"
        )
    if len(low) > MAX_LINES:
        lines.append(f"• 외 {len(low) - MAX_LINES}건")
    lines += [
        "",
        "남은 일정에 집행 계획이 있는지 확인 부탁드려요.",
        f"<https://docs.google.com/spreadsheets/d/{spreadsheet_id}|예산 집행 현황 열기>",
    ]
    return "\n".join(lines)
