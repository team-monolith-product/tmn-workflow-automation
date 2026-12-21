import asyncio
import base64
import io
import tempfile
from pathlib import Path

from langchain_core.language_models import BaseChatModel
from langchain_openai import ChatOpenAI

from service.edu_bid.enrich import clean_text
from service.llm import DEFAULT_MODEL

TEXT_LIMIT = 30000
VISUAL_PAGES = 4
VISUAL_PAGE_TEXT = 300
VISUAL_IMAGE_SHARE = 0.2
IMAGE_SUFFIXES = {
    "png": "png",
    "jpg": "jpeg",
    "jpeg": "jpeg",
    "webp": "webp",
    "gif": "gif",
}
GOOGLE_EXPORTS = {
    "application/vnd.google-apps.document": ("text/plain", "txt"),
    "application/vnd.google-apps.spreadsheet": (
        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        "xlsx",
    ),
    "application/vnd.google-apps.presentation": ("application/pdf", "pdf"),
}
VISION_PROMPT = (
    "정산 증빙 검토용으로 이 이미지에 적힌 내용을 빠짐없이 옮겨 적어라. "
    "상호, 날짜·시각, 품목, 수량, 금액(공급가·부가세·합계), 결제수단, 승인번호, "
    "직인·서명 유무, 출발지·도착지처럼 보이는 것을 그대로 적고, 안 보이면 안 보인다고 적는다. "
    "주민등록번호와 계좌번호는 가린다."
)


def suffix_of(name: str) -> str:
    return Path(name).suffix.lower().lstrip(".")


def _limit(text: str) -> str:
    if len(text) <= TEXT_LIMIT:
        return text
    return text[:TEXT_LIMIT] + f"\n…(이하 {len(text) - TEXT_LIMIT}자 생략)"


def pdf_pages(content: bytes) -> list[str]:
    import pymupdf

    with pymupdf.open(stream=content, filetype="pdf") as doc:
        return [page.get_text() for page in doc]


def _image_share(page) -> float:
    import pymupdf

    area = page.rect.width * page.rect.height
    covered = sum(
        pymupdf.Rect(info["bbox"]).get_area() for info in page.get_image_info()
    )
    return covered / area


def pdf_visual_pages(content: bytes) -> list[int]:
    import pymupdf

    with pymupdf.open(stream=content, filetype="pdf") as doc:
        pages = [
            i
            for i, page in enumerate(doc)
            if not page.get_text().strip()
            or (
                len(page.get_text().strip()) < VISUAL_PAGE_TEXT
                and _image_share(page) >= VISUAL_IMAGE_SHARE
            )
        ]
    return pages[:VISUAL_PAGES]


def pdf_page_images(content: bytes, pages: list[int]) -> list[bytes]:
    import pymupdf

    with pymupdf.open(stream=content, filetype="pdf") as doc:
        return [doc[i].get_pixmap(dpi=110).tobytes("png") for i in pages]


def hwp_text(content: bytes, suffix: str) -> str:
    from gethwp import read_hwp, read_hwpx

    with tempfile.NamedTemporaryFile(suffix=f".{suffix}") as f:
        f.write(content)
        f.flush()
        return read_hwpx(f.name) if suffix == "hwpx" else read_hwp(f.name)


def xlsx_text(content: bytes) -> str:
    from openpyxl import load_workbook

    book = load_workbook(io.BytesIO(content), data_only=True, read_only=True)
    parts = []
    for sheet in book.worksheets:
        parts.append(f"[시트 {sheet.title}]")
        for number, row in enumerate(sheet.iter_rows(values_only=True), start=1):
            cells = ["" if v is None else str(v) for v in row]
            if any(cells):
                parts.append(f"{number}행: " + " | ".join(cells).rstrip(" |"))
    return "\n".join(parts)


def to_text(content: bytes, name: str) -> str | None:
    suffix = suffix_of(name)
    if suffix == "pdf":
        pages = pdf_pages(content)
        if sum(len(p.strip()) for p in pages) < 50:
            return None
        return _limit(
            "\n".join(f"[{i}쪽]\n{clean_text(p)}" for i, p in enumerate(pages, start=1))
        )
    if suffix in ("hwp", "hwpx"):
        return _limit(clean_text(hwp_text(content, suffix)))
    if suffix == "xlsx":
        return _limit(xlsx_text(content))
    if suffix in ("txt", "csv", "md"):
        return _limit(content.decode("utf-8", errors="replace"))
    return None


def image_parts(content: bytes, name: str) -> list[tuple[bytes, str]]:
    suffix = suffix_of(name)
    if suffix in IMAGE_SUFFIXES:
        return [(content, IMAGE_SUFFIXES[suffix])]
    if suffix == "pdf":
        pages = pdf_visual_pages(content)
        return [(png, "png") for png in pdf_page_images(content, pages)]
    return []


def image_block(content: bytes, mime: str) -> dict:
    encoded = base64.b64encode(content).decode()
    return {
        "type": "image_url",
        "image_url": {"url": f"data:image/{mime};base64,{encoded}"},
    }


async def describe_images(
    parts: list[tuple[bytes, str]], name: str, llm: BaseChatModel | None = None
) -> str:
    model = llm or ChatOpenAI(model=DEFAULT_MODEL, temperature=0)
    blocks = [{"type": "text", "text": f"{VISION_PROMPT}\n파일 이름: {name}"}]
    blocks += [image_block(content, mime) for content, mime in parts]
    response = await model.ainvoke([{"role": "user", "content": blocks}])
    return response.text.strip()


async def read_content(
    content: bytes, name: str, llm: BaseChatModel | None = None
) -> str:
    text = await asyncio.to_thread(to_text, content, name)
    parts = []
    if text is None or suffix_of(name) == "pdf":
        parts = await asyncio.to_thread(image_parts, content, name)
    if text is None and not parts:
        return f"(읽을 수 없는 형식이에요: {name})"
    if not parts:
        return text
    seen = await describe_images(parts, name, llm)
    if text is None:
        return seen
    pages = await asyncio.to_thread(pdf_visual_pages, content)
    labels = ", ".join(f"{i + 1}쪽" for i in pages)
    return f"{text}\n\n[그림·표로 들어 있어 이미지로 읽은 쪽: {labels}]\n{seen}"
