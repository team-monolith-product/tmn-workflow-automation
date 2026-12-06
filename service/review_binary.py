import difflib
import gzip
import hashlib
import io
import json
import struct
import tarfile
import zlib
import re
import zipfile

import pymupdf
from PIL import Image

from service.pr_security_review import ReviewUnavailable
from service.review_resource import describe_resource

LIMIT = 16_000_000


class OpaqueFormat(ReviewUnavailable):
    pass


def binary_change(before: bytes, after: bytes) -> str:
    def describe(data: bytes, remaining: list[int], depth: int = 0) -> list[str]:
        remaining[0] -= len(data)
        if remaining[0] < 0 or depth > 4:
            raise ReviewUnavailable("압축 해제된 변경이 판독 한도를 초과했습니다.")
        if not data:
            return []
        if data.startswith(b"%PDF-"):
            if not data.rstrip().endswith(b"%%EOF"):
                raise ReviewUnavailable("PDF 끝의 외부 데이터를 확인해야 합니다.")
            with pymupdf.open(stream=data, filetype="pdf") as document:
                if (
                    document.needs_pass
                    or document.version_count != 1
                    or document.is_repaired
                    or document.xref_length() > 4096
                ):
                    raise ReviewUnavailable("PDF 객체를 온전히 판독할 수 없습니다.")
                objects = [
                    document.xref_object(i, compressed=False)
                    for i in range(1, document.xref_length())
                ]
                if any(
                    re.search(
                        r"/(?:JS|JavaScript|Launch|EmbeddedFile|RichMedia|XFA|OpenAction|AA)\b",
                        obj,
                    )
                    for obj in objects
                ):
                    raise ReviewUnavailable(
                        "PDF에 포함된 능동 콘텐츠를 확인해야 합니다."
                    )
                lines = ["PDF objects\n", document.pdf_trailer() + "\n"]
                for i, obj in enumerate(objects, 1):
                    lines.extend(f"{i} {line}\n" for line in obj.splitlines())
                    if not document.xref_is_stream(i):
                        continue
                    payload = document.xref_stream_raw(i)
                    if document.xref_get_key(i, "Subtype") == ("name", "/Image"):
                        lines.append(
                            "image data " + hashlib.sha256(payload).hexdigest() + "\n"
                        )
                        continue
                    encoding = document.xref_get_key(i, "Filter")
                    if encoding == ("name", "/FlateDecode"):
                        decoder = zlib.decompressobj()
                        payload = decoder.decompress(payload, remaining[0] + 1)
                        if not decoder.eof or decoder.unused_data:
                            raise ReviewUnavailable(
                                "PDF 스트림의 내용을 온전히 해제할 수 없습니다."
                            )
                    elif encoding[0] != "null":
                        raise ReviewUnavailable(
                            "PDF 스트림 인코딩을 판독할 수 없습니다."
                        )
                    remaining[0] -= len(payload)
                    if remaining[0] < 0 or b"\0" in payload:
                        raise ReviewUnavailable(
                            "PDF 내부 데이터를 온전히 판독할 수 없습니다."
                        )
                    lines.extend(repr(line) + "\n" for line in payload.splitlines())
                return lines
        if data.startswith(b"RSRC"):
            return describe_resource(data)
        stream = io.BytesIO(data)
        if zipfile.is_zipfile(stream):
            end = data.rfind(b"PK\x05\x06")
            if (
                not data.startswith((b"PK\x03\x04", b"PK\x05\x06"))
                or end < 0
                or end + 22 > len(data)
                or end + 22 + int.from_bytes(data[end + 20 : end + 22], "little")
                != len(data)
            ):
                raise ReviewUnavailable("ZIP 외부 데이터가 포함되어 있습니다.")
            lines = ["ZIP archive\n"]
            with zipfile.ZipFile(stream) as archive:
                if len(archive.infolist()) > 4096:
                    raise ReviewUnavailable("압축 파일의 항목 수가 너무 큽니다.")
                for member in archive.infolist():
                    if member.file_size > remaining[0]:
                        raise ReviewUnavailable("압축 항목이 판독 한도를 초과했습니다.")
                    lines.append(
                        json.dumps([member.filename, member.external_attr]) + "\n"
                    )
                    lines.extend(describe(archive.read(member), remaining, depth + 1))
            return lines
        if data.startswith(b"\x1f\x8b"):
            with gzip.GzipFile(fileobj=stream) as archive:
                uncompressed = archive.read(remaining[0] + 1)
            return describe(uncompressed, remaining, depth + 1)
        if data[257:262] == b"ustar":
            lines = ["TAR archive\n"]
            with tarfile.open(fileobj=stream, mode="r:") as archive:
                for member in archive:
                    lines.append(
                        json.dumps(
                            [
                                member.name,
                                member.mode,
                                member.type.hex(),
                                member.linkname,
                            ]
                        )
                        + "\n"
                    )
                    if member.isfile():
                        if member.size > remaining[0]:
                            raise ReviewUnavailable(
                                "압축 항목이 판독 한도를 초과했습니다."
                            )
                        with archive.extractfile(member) as source:
                            lines.extend(describe(source.read(), remaining, depth + 1))
            return lines
        if data.startswith(b"\x89PNG\r\n\x1a\n"):
            kind = b""
            position = 8
            fields = []
            while position + 12 <= len(data):
                size, kind = struct.unpack_from(">I4s", data, position)
                end = position + 12 + size
                if end > len(data):
                    break
                if kind not in {
                    b"IDAT",
                    b"IHDR",
                    b"IEND",
                    b"PLTE",
                    b"tRNS",
                    b"gAMA",
                    b"sRGB",
                    b"pHYs",
                    b"cHRM",
                    b"bKGD",
                    b"sBIT",
                    b"tIME",
                }:
                    fields.append([kind.hex(), data[position + 8 : end - 4].hex()])
                position = end
                if kind == b"IEND":
                    break
            if position != len(data) or kind != b"IEND":
                raise ReviewUnavailable("이미지 본문 이외의 데이터를 확인해야 합니다.")
            with Image.open(stream) as picture:
                picture.verify()
            return [
                json.dumps(
                    {
                        "format": "PNG",
                        "size": picture.size,
                        "mode": picture.mode,
                        "sha256": hashlib.sha256(data).hexdigest(),
                        "ancillary": fields,
                    }
                )
                + "\n"
            ]
        if data.startswith(b"RIFF") and data[8:12] == b"WEBP":
            if len(data) != 8 + int.from_bytes(data[4:8], "little"):
                raise ReviewUnavailable("WebP 컨테이너 길이가 일치하지 않습니다.")
            chunks = []
            pos = 12
            while pos < len(data):
                if pos + 8 > len(data):
                    raise ReviewUnavailable("WebP 청크가 잘렸습니다.")
                tag = data[pos : pos + 4]
                length = int.from_bytes(data[pos + 4 : pos + 8], "little")
                end = pos + 8 + length
                if end + (length % 2) > len(data):
                    raise ReviewUnavailable("WebP 청크 범위가 올바르지 않습니다.")
                content = data[pos + 8 : end]
                if tag not in (b"VP8 ", b"VP8L", b"ALPH"):
                    chunks.append([tag.hex(), content.hex()])
                pos = end + (length % 2)
            with Image.open(stream) as picture:
                if picture.width * picture.height > 32_000_000:
                    raise ReviewUnavailable(
                        "WebP 이미지 크기가 판독 한도를 초과했습니다."
                    )
                picture.load()
                return [
                    json.dumps(
                        {
                            "format": "WEBP",
                            "size": picture.size,
                            "mode": picture.mode,
                            "sha256": hashlib.sha256(data).hexdigest(),
                            "chunks": chunks,
                        }
                    )
                    + "\n"
                ]
        if data.startswith(b"\xff\xd8") and data.endswith(b"\xff\xd9"):
            with Image.open(stream) as picture:
                if (
                    picture.format == "JPEG"
                    and picture.width * picture.height <= 32_000_000
                ):
                    picture.load()
                    return [
                        json.dumps(
                            {
                                "format": "JPEG",
                                "size": picture.size,
                                "mode": picture.mode,
                                "sha256": hashlib.sha256(data).hexdigest(),
                                "metadata": [
                                    [name, value.hex()]
                                    for name, value in picture.applist
                                ],
                            }
                        )
                        + "\n"
                    ]
        try:
            value = data.decode(
                "utf-16" if data.startswith((b"\xff\xfe", b"\xfe\xff")) else "utf-8"
            )
            if "\0" not in value:
                return [line + "\n" for line in value.split("\n")]
        except UnicodeError:
            pass
        if depth:
            raise ReviewUnavailable("압축 안의 바이너리를 온전히 판독할 수 없습니다.")
        raise OpaqueFormat("판독할 수 없는 바이너리 형식이 포함되어 있습니다.")

    old = describe(before, [LIMIT]) if after else []
    new = describe(after, [LIMIT])
    if not after:
        return "Removed binary object " + hashlib.sha256(before).hexdigest() + "\n"
    return (
        "".join(
            difflib.unified_diff(
                old, new, fromfile="previous contents", tofile="proposed contents"
            )
        )
        or "Equivalent decoded contents.\n"
    )
