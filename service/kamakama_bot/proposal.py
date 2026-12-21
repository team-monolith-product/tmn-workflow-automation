import json
import re

SHEET_NAME = "지출내역"
WRITABLE_COLUMNS = {
    "C": "세목",
    "J": "비고",
    "K": "업로드 증빙서류",
    "L": "누락 증빙서류",
    "M": "증빙 완료 체크",
}
PROPOSAL_RE = re.compile(r"```proposal\s*(\{.*?\})\s*```", re.DOTALL)
UPLOAD_BLOCK_RE = re.compile(r"```drive_upload\s*(\{.*?\})\s*```", re.DOTALL)
APPROVE_RE = re.compile(r"승인|반영|ㄱㄱ|진행|ㅇㅋ|오케이|\bok\b", re.IGNORECASE)
REJECT_RE = re.compile(r"반려|거절|취소")
UPLOAD_VERB = r"(올려|올리|오려|옮겨|옮기|넣어|넣으|넣고|넣기|저장|보내|다운|업로드|아카이빙|아카이브)"
UPLOAD_RE = re.compile(
    r"(드라이브|투입구|미분류|폴더).*" + UPLOAD_VERB + r"|업로드|아카이빙|아카이브",
    re.DOTALL,
)
UPLOAD_VERB_RE = re.compile(UPLOAD_VERB)
UPLOAD_CONTEXT_RE = re.compile(r"드라이브|투입구|미분류|업로드|아카이빙")
NEEDS_APPROVAL = "[승인필요]"


class ProposalError(ValueError):
    pass


def is_short_reply(text: str, word_re: re.Pattern) -> bool:
    if not word_re.search(text):
        return False
    rest = re.sub(r"[\s~!.?,ㅎㅋ^]", "", word_re.sub("", text))
    return len(rest) <= 6


def wants_upload(request: str, transcript: str) -> bool:
    if UPLOAD_RE.search(request):
        return True
    return bool(UPLOAD_VERB_RE.search(request) and UPLOAD_CONTEXT_RE.search(transcript))


def validate(raw: dict) -> tuple[str, list[dict]]:
    spreadsheet_id = str(raw.get("spreadsheet_id", ""))
    if not re.fullmatch(r"[\w-]{20,}", spreadsheet_id):
        raise ProposalError("시트 ID 형식이 아니에요")
    changes = []
    for change in raw.get("changes") or []:
        cell = str(change["cell"]).upper()
        if not re.fullmatch(rf"[{''.join(WRITABLE_COLUMNS)}]\d+", cell):
            raise ProposalError(f"{cell} 은 바꿀 수 없는 칸이에요")
        if int(cell[1:]) < 2:
            raise ProposalError(f"{cell} 은 머리글이에요")
        to = str(change["to"])
        if cell[0] == "M" and to.upper() not in ("TRUE", "FALSE"):
            raise ProposalError(f"{cell} 값은 TRUE 나 FALSE 여야 해요")
        changes.append(
            {
                "cell": cell,
                "from": str(change.get("from", "")),
                "to": to,
                "why": str(change.get("why", "")),
            }
        )
    if not changes:
        raise ProposalError("바꿀 칸이 없어요")
    return spreadsheet_id, changes


def take_proposal(answer: str) -> tuple[str, dict | None]:
    match = PROPOSAL_RE.search(answer)
    if not match:
        return answer, None
    return PROPOSAL_RE.sub("", answer).rstrip(), json.loads(match.group(1))


def take_upload(answer: str) -> tuple[str, list[str] | None]:
    match = UPLOAD_BLOCK_RE.search(answer)
    if not match:
        return answer, None
    ids = json.loads(match.group(1))["file_ids"]
    return UPLOAD_BLOCK_RE.sub("", answer).rstrip(), list(dict.fromkeys(map(str, ids)))


def _same(a: str, b: str) -> bool:
    return str(a).strip().upper() == str(b).strip().upper()


def plan_apply(
    proposals: list[dict], current: dict[tuple[str, str], str], dropdowns: dict
) -> dict:
    write, already, stale = [], [], []
    for p in proposals:
        key = (p["spreadsheet_id"], p["cell"])
        now = current[key]
        if _same(now, p["to_value"]):
            already.append(p)
        elif not _same(now, p["from_value"]):
            stale.append(f"{p['cell']} 지금 값 '{now}' (제안 당시 '{p['from_value']}')")
        elif p["cell"][0] == "C" and p["to_value"].strip() not in dropdowns.get(
            key, set()
        ):
            stale.append(f"{p['cell']} 세목 '{p['to_value']}' 이 드롭다운에 없음")
        else:
            write.append(p)
    return {"write": write, "already": already, "stale": stale}


def cell_value(proposal: dict) -> str | bool:
    if proposal["cell"][0] == "M":
        return proposal["to_value"].upper() == "TRUE"
    return proposal["to_value"]


def dropdown_options(metadata: dict) -> tuple[str, list[str]]:
    sheets = metadata.get("sheets") or [{}]
    data = (sheets[0].get("data") or [{}])[0]
    rows = data.get("rowData") or [{}]
    values = rows[0].get("values") or [{}]
    condition = values[0].get("dataValidation", {}).get("condition", {})
    options = [v.get("userEnteredValue", "") for v in condition.get("values", [])]
    return condition.get("type", ""), options


def proposal_lines(changes: list[dict]) -> list[str]:
    return [
        f"• {c['cell']} ({WRITABLE_COLUMNS[c['cell'][0]]}): "
        f"{c['from'] or '(빈칸)'} → {c['to'] or '(빈칸)'} — {c['why']}"
        for c in changes
    ]
