import io
import json
import sys
import zipfile
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    import pymupdf
    from pptx.shapes.shapetree import GroupShapes, SlideShapes

MAX_BYTES = 100 * 1024 * 1024
MAX_CHARS = 500_000
IMAGES = {".png", ".jpg", ".jpeg", ".webp", ".tif", ".tiff", ".bmp", ".gif"}
TEXT = {".txt", ".md", ".csv", ".tsv", ".json", ".log", ".srt", ".vtt"}
OFFICE = {".docx", ".pptx", ".xlsx"}
SUPPORTED = IMAGES | TEXT | OFFICE | {".pdf", ".hwp", ".hwpx", ".zip"}


class PasswordRequired(Exception):
    pass


@contextmanager
def _open_pdf(content: bytes) -> Iterator["pymupdf.Document"]:
    import pymupdf

    with pymupdf.open(stream=content, filetype="pdf") as doc:
        if doc.needs_pass:
            raise PasswordRequired
        yield doc


def _pdf(content: bytes) -> str:
    with _open_pdf(content) as doc:
        parts = []
        size = 0
        for page in doc:
            text = page.get_text().strip()
            if text:
                parts.append(text)
                size += len(text)
            if size > MAX_CHARS:
                break
        return "\n".join(parts)


def _check_archive(archive: zipfile.ZipFile) -> None:
    if (
        len(archive.filelist) > 5000
        or sum(entry.file_size for entry in archive.filelist) > 300 * 1024 * 1024
    ):
        raise ValueError("archive limit")


def _slide_text(shapes: "GroupShapes | SlideShapes") -> Iterator[str]:
    from pptx.enum.shapes import MSO_SHAPE_TYPE

    for shape in shapes:
        if shape.shape_type == MSO_SHAPE_TYPE.GROUP:
            yield from _slide_text(shape.shapes)
        elif shape.has_text_frame:
            yield shape.text
        elif shape.has_table:
            for row in shape.table.rows:
                yield "\t".join(cell.text for cell in row.cells)


def _office(content: bytes, suffix: str) -> str:
    if suffix == ".docx":
        from docx import Document

        doc = Document(io.BytesIO(content))
        return "\n".join(
            [p.text for p in doc.paragraphs]
            + [
                "\t".join(cell.text for cell in row.cells)
                for table in doc.tables
                for row in table.rows
            ]
        )
    if suffix == ".pptx":
        from pptx import Presentation

        parts = []
        for i, slide in enumerate(Presentation(io.BytesIO(content)).slides, 1):
            parts.append(f"[슬라이드 {i}]")
            parts.extend(_slide_text(slide.shapes))
            if slide.has_notes_slide and slide.notes_slide.notes_text_frame:
                parts.append(slide.notes_slide.notes_text_frame.text)
        return "\n".join(parts)

    from openpyxl import load_workbook

    book = load_workbook(
        io.BytesIO(content), read_only=True, data_only=True, keep_links=False
    )
    try:
        output = io.StringIO()
        for sheet in book:
            output.write(f"[{sheet.title}]\n")
            for row in sheet.values:
                output.write(
                    "\t".join(
                        "" if value is None else str(value) for value in row
                    ).rstrip()
                    + "\n"
                )
                if output.tell() > MAX_CHARS:
                    return output.getvalue()
        return output.getvalue()
    finally:
        book.close()


@dataclass(frozen=True)
class Extraction:
    text: str = ""
    partial: bool = False
    more: bool = False
    password_required: bool = False


def extract(content: bytes, suffix: str) -> Extraction:
    if suffix in TEXT:
        try:
            return Extraction(content.decode("utf-8-sig"))
        except UnicodeDecodeError:
            return Extraction(content.decode("cp949"))
    if suffix in IMAGES:
        return Extraction()
    if suffix == ".pdf":
        return Extraction(_pdf(content))
    if suffix in OFFICE | {".hwpx", ".zip"}:
        with zipfile.ZipFile(io.BytesIO(content)) as archive:
            _check_archive(archive)
            if suffix == ".zip":
                parts = []
                partial = False
                size = 0
                for info in archive.filelist:
                    if info.is_dir():
                        continue
                    name = info.filename
                    ext = Path(name).suffix.lower()
                    parts.append(name)
                    size += len(name) + 1
                    if (
                        ext in SUPPORTED
                        and ext != ".zip"
                        and info.file_size <= MAX_BYTES
                    ):
                        try:
                            member = extract(archive.read(info), ext)
                        except Exception:
                            partial = True
                        else:
                            parts.append(member.text)
                            size += len(member.text) + 1
                    elif ext in SUPPORTED:
                        partial = True
                    if size > MAX_CHARS + 1:
                        break
                return Extraction("\n".join(parts), partial=partial)
    if suffix in OFFICE:
        return Extraction(_office(content, suffix))
    if suffix in {".hwp", ".hwpx"}:
        from tempfile import TemporaryDirectory

        from gethwp import read_hwp, read_hwpx

        with TemporaryDirectory() as temp:
            path = Path(temp) / ("file" + suffix)
            path.write_bytes(content)
            return Extraction(
                read_hwp(str(path)) if suffix == ".hwp" else read_hwpx(str(path))
            )
    raise ValueError(suffix)


def render_pages(
    content: bytes, suffix: str, start: int = 0
) -> Iterator[tuple[bytes, str] | None]:
    if suffix == ".pdf":
        import pymupdf

        with _open_pdf(content) as doc:
            for number in range(start, len(doc)):
                page = doc[number]
                scale = 1500 / max(page.rect.width, page.rect.height, 1)
                yield page.get_pixmap(matrix=pymupdf.Matrix(scale, scale)).tobytes(
                    "png"
                ), page.get_text()[:30000]
    elif suffix in IMAGES:
        from PIL import Image

        with Image.open(io.BytesIO(content)) as image:
            image.thumbnail((1500, 1500))
            output = io.BytesIO()
            image.convert("RGB").save(output, "PNG")
            yield output.getvalue(), ""
    elif suffix in OFFICE | {".hwpx", ".zip"}:
        with zipfile.ZipFile(io.BytesIO(content)) as archive:
            _check_archive(archive)
            for entry in archive.filelist:
                ext = Path(entry.filename).suffix.lower()
                if entry.file_size > MAX_BYTES or entry.is_dir():
                    continue
                if suffix == ".zip":
                    if ext not in SUPPORTED - TEXT - {".zip"}:
                        continue
                elif ext not in IMAGES or not entry.filename.lower().startswith(
                    ("word/media/", "ppt/media/", "xl/media/", "bindata/")
                ):
                    continue
                try:
                    yield from render_pages(archive.read(entry), ext)
                except Exception:
                    yield None


def render_batch(data: bytes, suffix: str, folder: Path, start: int) -> Extraction:
    partial = False
    number = 0
    offset = start if suffix == ".pdf" else 0
    for page in render_pages(data, suffix, offset):
        if page is None:
            partial = True
            continue
        if offset < start:
            offset += 1
            continue
        if number == 5:
            return Extraction(partial=partial, more=True)
        png, text = page
        path = folder / f"{number:04d}.png"
        path.write_bytes(png)
        path.with_suffix(".txt").write_text(text, encoding="utf8")
        number += 1
    return Extraction(partial=partial)


if __name__ == "__main__":
    if sys.platform == "linux":
        import resource

        resource.setrlimit(resource.RLIMIT_AS, (1024**3, 1024**3))
        resource.setrlimit(resource.RLIMIT_CPU, (65, 65))
    data = sys.stdin.buffer.read(MAX_BYTES + 1)
    try:
        if len(sys.argv) == 2:
            native = extract(data, sys.argv[1])
            result = Extraction(
                native.text.replace("\x00", " ")[: MAX_CHARS + 1],
                partial=native.partial,
            )
        else:
            result = render_batch(
                data, sys.argv[1], Path(sys.argv[2]), int(sys.argv[3])
            )
    except PasswordRequired:
        result = Extraction(password_required=True)
    sys.stdout.buffer.write(
        json.dumps(asdict(result), ensure_ascii=False).encode("utf-8")
    )
