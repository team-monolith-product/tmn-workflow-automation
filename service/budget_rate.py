"""
사업 예산 집행률 계산 (카마카마봇 월 1회 알림)

2026-12-07 하영님 확정 규칙:
- 집행률 = (집행내역 + 집행 예정 금액) ÷ 팀모노 몫 예산 ('예산 집행 현황' 탭)
- 인건비·보수·부가세·일반관리비·이윤·간접비·예비비는 제외 (실무자 조치 대상 아님)
"""

import re
from datetime import date

THRESHOLD = 0.60
MAX_LINES = 10
EXCLUDE_RE = re.compile(
    r"(내부\s*인력?\s*인건비|^\s*인건비\s*$|^\s*보수|노무비|임금|부가세|부가가치세|"
    r"간접비|일반관리비|이윤|예비비)"
)
# 집행내역 칸이 SUMIF 로 지출내역을 모으는 세부 행만 본다 (소계·합계는 SUM 이라 빠진다)
SUMIF_RE = re.compile(r"SUMIF\([^,]+,\s*'?[^'!]*'?!?\$?([A-Z])\$?\d+", re.IGNORECASE)


def _num(value) -> float:
    text = str(value or "").replace(",", "").replace("₩", "").strip()
    try:
        return float(text)
    except ValueError:
        return 0.0


def _cell(rows: list[list], row: int, col: int) -> str:
    if row < len(rows) and col < len(rows[row]):
        return rows[row][col]
    return ""


def _space(text) -> str:
    return re.sub(r"\s+", " ", str(text))


def analyze_budget(values: list[list], formulas: list[list]) -> list[dict]:
    """예산 탭 값·수식에서 세부 항목별 집행률을 뽑는다.

    Args:
        values: 표시값 (FORMATTED_VALUE)
        formulas: 수식 (FORMULA), values 와 같은 범위

    Returns:
        list[dict]: label·budget·used·rate

    Raises:
        StopIteration: '집행내역' 머리글이나 예산 열을 못 찾을 때 (시트 구조가 바뀜)
    """
    header_row = next(
        i
        for i, row in enumerate(values)
        if any(str(x).strip() == "집행내역" for x in row)
    )
    head = [_space(x) for x in values[header_row]]
    col_exec = head.index("집행내역")
    col_plan = next((i for i, h in enumerate(head) if "집행 예정" in h), None)
    # 예산 열: 최종 예산 > 팀모노 몫 > '예산' > 머리글 아래 행의 '합계'
    col_budget = next(
        (i for i, h in enumerate(head) if "최종" in h and "예산" in h), None
    )
    if col_budget is None:
        col_budget = next((i for i, h in enumerate(head) if "팀모노" in h), None)
    if col_budget is None:
        col_budget = next((i for i, h in enumerate(head) if h.strip() == "예산"), None)
    if col_budget is None:
        col_budget = next(
            i for i, x in enumerate(values[header_row + 1]) if str(x).strip() == "합계"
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
    """원 → 만원 표기 (1만 미만은 원)"""
    return f"{amount / 10000:,.0f}만" if abs(amount) >= 10000 else f"{amount:,.0f}원"


def build_budget_message(
    name: str, spreadsheet_id: str, items: list[dict], today: date
) -> str | None:
    """집행률 60% 이하 항목 알림. 해당 항목이 없으면 None"""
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
