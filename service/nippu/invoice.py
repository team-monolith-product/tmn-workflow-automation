import re
from datetime import date

MAX_ITEMS = 4
EMAIL_RE = re.compile(r"[a-zA-Z0-9._%+\-]+@[a-zA-Z0-9.\-]+\.[a-zA-Z]{2,}")
TEST_EMAIL = "test@example.com"


class InvoiceError(ValueError):
    pass


def split_total(total: int) -> tuple[int, int]:
    supply = round(total / 1.1)
    return supply, total - supply


def clean_unit_price(value) -> int | float | None:
    if value in (None, ""):
        return None
    number = float(re.sub(r"[^\d.]", "", str(value)) or 0)
    if number <= 0:
        return None
    return int(number) if number == int(number) else round(number, 2)


def unit_price(supply: int, quantity: int) -> int | float:
    price = round(supply / quantity, 2)
    return int(price) if price == int(price) else price


def validate(raw: dict) -> dict:
    brn = re.sub(r"\D", "", str(raw.get("identificationNumber") or ""))
    if len(brn) != 10:
        raise InvoiceError("사업자등록번호가 10자리가 아님")
    email = str(raw.get("email") or "").strip()
    if not EMAIL_RE.fullmatch(email):
        raise InvoiceError(f"이메일 형식 오류 '{email}'")

    items = None
    if raw.get("items"):
        if not 1 <= len(raw["items"]) <= MAX_ITEMS:
            raise InvoiceError(f"품목은 1~{MAX_ITEMS}개까지(국세청 한도)")
        items = []
        for item in raw["items"]:
            name = str(item.get("itemName") or "").strip()
            total = int(item.get("total") or 0)
            if not name or total <= 0:
                raise InvoiceError("품목 이름·금액 비어 있음")
            quantity = item.get("quantity")
            items.append(
                {
                    "itemName": name[:100],
                    "quantity": int(quantity) if quantity else None,
                    "total": total,
                    "unitPrice": clean_unit_price(item.get("unitPrice")),
                }
            )
        items_total = sum(i["total"] for i in items)
        if raw.get("total") and int(raw["total"]) != items_total:
            raise InvoiceError(
                f"품목 금액 합 {items_total:,} ≠ 합계 {int(raw['total']):,}"
            )
        raw = {
            **raw,
            "total": items_total,
            "itemName": items[0]["itemName"]
            + (f" 외 {len(items) - 1}건" if len(items) > 1 else ""),
            "quantity": items[0]["quantity"] if len(items) == 1 else None,
        }

    total = int(raw.get("total") or 0)
    if total <= 0:
        raise InvoiceError("합계 금액")
    issue_date = raw.get("date")
    if issue_date:
        try:
            date.fromisoformat(issue_date)
        except ValueError as error:
            raise InvoiceError(f"작성일자 형식 오류 '{issue_date}'") from error
    for key in ("organizationName", "representativeName", "itemName"):
        if not str(raw.get(key) or "").strip():
            raise InvoiceError(f"{key} 비어 있음")
    quantity = raw.get("quantity")
    return {
        "identificationNumber": brn,
        "organizationName": raw["organizationName"].strip(),
        "representativeName": raw["representativeName"].strip(),
        "address": (raw.get("address") or "").strip() or None,
        "email": email,
        "businessType": (raw.get("businessType") or "").strip()[:100] or None,
        "businessItem": (raw.get("businessItem") or "").strip()[:100] or None,
        "itemName": raw["itemName"].strip()[:100],
        "quantity": int(quantity) if quantity else None,
        "unitPrice": None if items else clean_unit_price(raw.get("unitPrice")),
        "total": total,
        "date": issue_date,
        "items": items,
        "uncertain": [str(u) for u in raw.get("uncertain") or []],
    }


def items_of(invoice: dict) -> list[dict]:
    raw = invoice.get("items") or [
        {
            "itemName": invoice["itemName"],
            "quantity": invoice.get("quantity"),
            "unitPrice": invoice.get("unitPrice"),
            "total": invoice["total"],
        }
    ]
    out = []
    for item in raw:
        supply, tax = split_total(item["total"])
        quantity = item.get("quantity") or 1
        price = item.get("unitPrice") or unit_price(supply, quantity)
        out.append(
            {
                **item,
                "quantity": quantity,
                "unitPrice": price,
                "supply": supply,
                "tax": tax,
            }
        )
    return out


def won(amount: int) -> str:
    return f"{amount:,}원"


def format_brn(brn: str) -> str:
    return f"{brn[:3]}-{brn[3:5]}-{brn[5:]}"


def mode_label(live: bool) -> str:
    return (
        "🔴 *실제 발행* (국세청 전송)" if live else "🧪 *연습 모드* (국세청 전송 안 됨)"
    )


def build_preview(invoice: dict, live: bool, duplicate_on: str | None) -> str:
    items = items_of(invoice)
    supply = sum(i["supply"] for i in items)
    tax = sum(i["tax"] for i in items)
    item_lines = [
        f"• 품목{n if len(items) > 1 else ''}: {i['itemName']}"
        f" × {i['quantity']:,} (단가 {i['unitPrice']:,}원)"
        + (f" — 합계 {won(i['total'])}" if len(items) > 1 else "")
        for n, i in enumerate(items, 1)
    ]
    lines = [
        f"*세금계산서 발행 미리보기* — {mode_label(live)}",
        (
            f"• 받는 곳: {invoice['organizationName']}"
            f" ({format_brn(invoice['identificationNumber'])},"
            f" 대표 {invoice['representativeName']})"
        ),
        (
            f"• 주소: {invoice['address'] or '(등록증에 없음)'}"
            f" · 업태 {invoice.get('businessType') or '-'}"
            f" · 종목 {invoice.get('businessItem') or '-'}"
        ),
        f"• 받는 메일: {invoice['email']}",
        *item_lines,
        f"• 공급가액 {won(supply)} + 세액 {won(tax)} = *합계 {won(invoice['total'])}*",
        f"• 작성일자: {invoice['date'] or '승인하는 날'} · 청구 · 과세",
    ]
    for item in items:
        product = item["unitPrice"] * item["quantity"]
        if abs(product - item["supply"]) > item["quantity"]:
            lines.append(
                f"⚠️ {item['itemName'][:30]}: 단가 {item['unitPrice']:,} × 수량"
                f" {item['quantity']:,} = {round(product):,}원이라 공급가액"
                f" {item['supply']:,}원과 달라요. 적어 주신 단가 그대로 넣을게요."
            )
    if invoice["uncertain"]:
        lines.append("⚠️ 확인할 점: " + " / ".join(invoice["uncertain"]))
    if duplicate_on:
        lines.append(
            f"⚠️ 같은 곳·같은 금액을 {duplicate_on}에 이미 발행했어요. 중복이 아닌지 꼭 확인해 주세요."
        )
    return "\n".join(lines)


def build_issue_spec(
    invoice: dict, issue_date: str, supplier: dict, live: bool
) -> dict:
    items = items_of(invoice)
    email = invoice["email"] if live else TEST_EMAIL
    return {
        "date": issue_date,
        "purpose": "CLAIM",
        "taxType": "TAXABLE",
        "supplier": supplier,
        "supplied": {
            "identificationNumber": invoice["identificationNumber"],
            "organizationName": invoice["organizationName"],
            "representativeName": invoice["representativeName"],
            "address": invoice["address"],
            "businessType": invoice.get("businessType"),
            "businessItem": invoice.get("businessItem"),
            "managers": [{"email": email}],
        },
        "items": [
            {
                "date": issue_date,
                "name": i["itemName"],
                "quantity": i["quantity"],
                "unitPrice": i["unitPrice"],
                "supplyCost": i["supply"],
                "tax": i["tax"],
            }
            for i in items
        ],
    }


def customer_type(organization: str) -> str:
    if re.search(r"학교$", organization) and not organization.endswith("대학교"):
        return "school"
    if "대학" in organization:
        return "univ"
    if re.search(
        r"교육청|교육지원청|교육원|교육연구정보원|시청|구청|도청", organization
    ):
        return "office"
    return "etc"


def ledger_category(item_name: str, organization: str) -> tuple[str, str]:
    kind = customer_type(organization)
    if "캠프" in item_name:
        return "10. AI 캠프(코들)", {
            "school": "학교",
            "univ": "대학",
            "office": "교육청",
        }.get(kind, "기타 기관")
    if "해커톤" in item_name or "짓다" in item_name:
        return "2. 해커톤(짓다)", {
            "school": "학교",
            "univ": "대학",
            "office": "교육청",
        }.get(kind, "기타 기관")
    if item_name.startswith(("코들", "씨마스")):
        return "1. 코들 라이선스", {
            "school": "학교 판매(초·중·고)",
            "univ": "대학",
            "office": "교육청·지자체 단위",
        }.get(kind, "기타 기관")
    return "", ""


def ledger_rows(invoice: dict, issue_date: str) -> list[list]:
    rows = []
    for item in items_of(invoice):
        category, sub = ledger_category(item["itemName"], invoice["organizationName"])
        rows.append(
            [
                issue_date,
                invoice["organizationName"],
                item["itemName"],
                item["quantity"],
                item["unitPrice"],
                item["supply"],
                item["tax"],
                None,
                category,
                sub,
            ]
        )
    return rows


def find_ledger_target(rows: list[list], count: int) -> int:

    def first(i: int) -> str:
        return str(rows[i - 1][0]) if i <= len(rows) and rows[i - 1] else ""

    def empty(i: int) -> bool:
        return not any((rows[i - 1] if i <= len(rows) else [])[:3])

    dated = [
        i
        for i in range(1, len(rows) + 1)
        if first(i) and first(i) != "예정" and not first(i).startswith("계산서")
    ]
    planned = [i for i in range(1, len(rows) + 1) if first(i) == "예정"]
    limit = min(planned) if planned else len(rows) + count + 1
    start = max(dated) + 1 if dated else 1
    for i in range(start, limit - count + 1):
        if all(empty(i + k) for k in range(count)):
            return i
    raise InvoiceError(f"발행분과 예정 사이에 연속 빈 행 {count}개가 없음")
