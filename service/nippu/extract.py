"""
계산서 요청 스레드에서 발행 정보를 읽는다 (니뿌봇)

LLM 은 첨부(사업자등록증·고유번호증 PDF/이미지)와 글을 읽고 값을 **제안**만 한다.
도구는 없다. 금액 계산·검증은 service.nippu.invoice 가 하고, 발행은 하영님 승인 뒤
봇 코드가 한다.
"""

import base64

from langchain_core.language_models import BaseChatModel
from langchain_openai import ChatOpenAI
from pydantic import BaseModel, Field

from service.llm import DEFAULT_MODEL

# 한 요청에 붙일 첨부 수·크기. 등록증 한두 장이면 충분하다
MAX_FILES = 6
MAX_FILE_BYTES = 20 * 1024 * 1024
IMAGE_TYPES = {"png", "jpg", "jpeg", "gif", "webp"}

SYSTEM_PROMPT = """너는 팀모노리스 정산팀의 슬랙 봇 '니뿌봇'이다. 세금계산서 발행 요청 글을 읽고 발행 정보를 정리한다.
발행은 네가 하지 않는다. 네가 정리한 내용을 하영님이 확인·승인하면 봇 프로그램이 발행한다.

[읽을 것]
- 공급받는자: 첨부 등록증의 등록번호(10자리), 상호(법인명/단체명), 대표자, 사업장 소재지(address), 업태(businessType), 종목(businessItem)
  · 사업장 소재지·업태·종목은 등록증에 적혀 있으면 반드시 적는다. 업태·종목이 여러 개면 " / "로 이어 쓴다, 각 100자 이내. 없을 때만 null
- 담당자 이메일: 등록증에 손글씨·도장 등으로 적힌 이메일, 또는 글 본문의 이메일. 손글씨는 글자를 신중히 읽고 애매한 글자는 uncertain에 적는다
- 합계 금액(total): 요청 글의 금액은 부가세 포함 합계다. "세전/공급가" 금액만 있으면 ×1.1 한 합계를 적고 uncertain에 이유를 적는다
- 품목명: 매출장 관행 형식 `<상품명> 학교용 / <기간>, 1명` 으로 쓰고, quantity = 인원수
  · 상품명은 기존 표기 그대로: "코들 AI Plan", "코들 Pro Plan", "코들 Pro", "코들 Master", "씨마스 인기초 플랜 업그레이드"
    (글의 "AI)"·"ai 플랜" → 코들 AI Plan, "프로)"·"pro)"·"Pro 플랜" → 코들 Pro Plan)
  · 기간은 "한 학기"가 기본, 글에 "2개월"·"3개월"처럼 있으면 그대로
  · 예: "프로) 2개월 단기 6818.18원 * 268명" → "코들 Pro Plan 학교용 / 2개월, 1명", quantity 268
  · 라이선스가 아닌 건은 글의 사업명을 쓰고 quantity는 글에 수량이 있으면 그 수, 없으면 null. 해커톤은 "짓다 해커톤 프로그램 운영"(글에 회차·대회명이 있으면 뒤에 붙임), 캠프는 "AI 캠프 운영"처럼 '캠프'를 넣는다
  · 어느 상품인지 애매하면 가장 가까운 것을 쓰고 uncertain에 적는다
- 품목이 2개 이상이면(예: "AI Plan 30명 + Pro Plan 10명", 라이선스 + 연수비) items에 나눠 적는다(최대 4개, 국세청 한도).
  각 total = 그 품목의 부가세 포함 금액, 바깥 total = 품목 total의 합. 이때 itemName·quantity는 null.
  글에 품목별 금액이 없거나 합이 요청 합계와 안 맞으면 추측하지 말고 uncertain에 적는다. 품목 1개면 items는 null
- 단가(unitPrice): 글에 단가가 적혀 있으면 그 숫자를 그대로 적는다. 계산하거나 고치지 않는다. 없으면 null
- 작성일자(date): 글에 발행 날짜가 명시돼 있을 때만(예: "9/22로") YYYY-MM-DD로 적는다. 없으면 null
- 원글 하나에 여러 학교·여러 건이면 이번 요청에 해당하는 한 건만, 판단이 안 되면 uncertain에 적는다

[판단]
- 태그된 글이 계산서 발행 요청이 아니면(공지·안내문·사용법 설명·잡담 등) is_request=false.
- 정보가 모자라 발행할 수 없으면(첨부 없음 등) invoice=null 로 두고 note에 무엇이 없는지만 적는다. 추측으로 채우지 않는다.
- note: 한국어로 짧게, 읽은 근거 1~3줄(어느 첨부에서 읽었는지, 애매한 점). 금액 계산·발행 미리보기는 봇이 붙이므로 쓰지 않는다.
"""

AFTER_ISSUE_PROMPT = """너는 팀모노리스의 세금계산서 슬랙 봇 '니뿌봇'이다. 이미 발행이 끝난 스레드에서 온 질문에 답한다.
- 주어진 스레드 내용과 발행 기록만 근거로 한국어로 짧게 답한다.
- 거기에 없는 원인·사실은 지어내지 않는다. 모르면 모른다고 하고 하영님께 확인해 달라고 한다.
- 재발행·취소·수정은 네가 할 수 없다. 그런 요청이면 하영님께 직접 요청해 달라고 안내한다.
"""


class InvoiceItem(BaseModel):
    itemName: str = Field(description="품목명")
    quantity: int | None = Field(description="수량(인원수). 없으면 null")
    unitPrice: float | None = Field(description="글에 적힌 단가 그대로. 없으면 null")
    total: int = Field(description="이 품목의 부가세 포함 금액")


class InvoiceFields(BaseModel):
    identificationNumber: str = Field(description="공급받는자 등록번호 10자리")
    organizationName: str = Field(description="상호(법인명/단체명)")
    representativeName: str = Field(description="대표자")
    address: str | None = Field(description="사업장 소재지")
    businessType: str | None = Field(description="업태")
    businessItem: str | None = Field(description="종목")
    email: str = Field(description="받는 담당자 이메일")
    itemName: str | None = Field(description="품목이 1개일 때 품목명")
    quantity: int | None = Field(description="품목이 1개일 때 수량")
    unitPrice: float | None = Field(description="품목이 1개일 때 글에 적힌 단가")
    total: int = Field(description="부가세 포함 합계")
    date: str | None = Field(description="작성일자 YYYY-MM-DD. 글에 명시됐을 때만")
    items: list[InvoiceItem] | None = Field(description="품목이 2개 이상일 때만")
    uncertain: list[str] = Field(description="확인이 필요한 점")


class Extracted(BaseModel):
    is_request: bool = Field(description="세금계산서 발행 요청 글인지")
    note: str = Field(description="읽은 근거 1~3줄, 또는 무엇이 모자란지")
    invoice: InvoiceFields | None = Field(description="발행 정보. 모자라면 null")


def file_block(name: str, data: bytes) -> dict | None:
    """첨부 하나를 LLM 입력 블록으로. 읽을 수 없는 형식이면 None"""
    suffix = name.rsplit(".", 1)[-1].lower() if "." in name else ""
    encoded = base64.b64encode(data).decode()
    if suffix == "pdf":
        return {
            "type": "file",
            "file": {
                "filename": name,
                "file_data": f"data:application/pdf;base64,{encoded}",
            },
        }
    if suffix in IMAGE_TYPES:
        mime = "jpeg" if suffix == "jpg" else suffix
        return {
            "type": "image_url",
            "image_url": {"url": f"data:image/{mime};base64,{encoded}"},
        }
    return None


def _model(llm: BaseChatModel | None) -> BaseChatModel:
    return llm or ChatOpenAI(model=DEFAULT_MODEL, temperature=0)


async def extract_invoice(
    transcript: str,
    blocks: list[dict],
    llm: BaseChatModel | None = None,
) -> Extracted:
    """스레드 글과 첨부에서 발행 정보를 읽는다.

    Args:
        transcript: 스레드 전체 글 (맨 위가 원글)
        blocks: file_block 으로 만든 첨부 블록
        llm: 테스트용. 생략하면 기본 모델
    """
    structured = _model(llm).with_structured_output(Extracted)
    return await structured.ainvoke(
        [
            {"role": "system", "content": SYSTEM_PROMPT},
            {
                "role": "user",
                "content": [
                    {
                        "type": "text",
                        "text": f"[스레드 전체 — 맨 위가 원글]\n{transcript}",
                    },
                    *blocks,
                ],
            },
        ]
    )


async def answer_after_issue(
    transcript: str, record: str, llm: BaseChatModel | None = None
) -> str:
    """발행 끝난 스레드의 질문에 답만 한다. 도구 없음"""
    response = await _model(llm).ainvoke(
        [
            {"role": "system", "content": AFTER_ISSUE_PROMPT},
            {
                "role": "user",
                "content": f"[발행 기록]\n{record}\n\n[스레드 전체 — 맨 위가 원글]\n{transcript}",
            },
        ]
    )
    return response.text.strip()
