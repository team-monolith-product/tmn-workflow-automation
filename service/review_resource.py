import io
import json
import struct

from service.pr_security_review import ReviewUnavailable


def describe_resource(data: bytes) -> list[str]:
    stream = io.BytesIO(data)

    def take(n: int) -> bytes:
        if n > len(data) - stream.tell():
            raise ReviewUnavailable("리소스 데이터 길이가 일치하지 않습니다.")
        return stream.read(n)

    def uint() -> int:
        return int.from_bytes(take(4), "little")

    def string() -> str:
        raw = take(uint())
        if not raw.endswith(b"\0") or b"\0" in raw[:-1]:
            raise ReviewUnavailable("리소스 문자열을 판독할 수 없습니다.")
        return raw[:-1].decode("utf8")

    if take(12) != b"RSRC" + b"\0" * 8:
        raise ReviewUnavailable("지원하지 않는 리소스 인코딩입니다.")
    major, minor, version = uint(), uint(), uint()
    name = string()
    import_offset = int.from_bytes(take(8), "little")
    flags = uint()
    uid = int.from_bytes(take(8), "little")
    if major != 4 or version > 6 or import_offset or flags & ~3 or any(take(44)):
        raise ReviewUnavailable("지원하지 않는 리소스 헤더입니다.")
    count = uint()
    if count > 4096:
        raise ReviewUnavailable("리소스 문자열 표가 너무 큽니다.")
    names = [string() for _ in range(count)]
    if uint() != 0 or uint() != 1:
        raise ReviewUnavailable("다른 객체를 참조하는 리소스입니다.")
    path = string()
    offset = int.from_bytes(take(8), "little")
    if stream.tell() != offset or string() != name:
        raise ReviewUnavailable("리소스 객체 위치가 일치하지 않습니다.")
    lines = [json.dumps([name, path, major, minor, version, flags, uid, names]) + "\n"]
    properties = uint()
    if properties > 4096:
        raise ReviewUnavailable("리소스의 속성이 너무 많습니다.")
    for _ in range(properties):
        field, kind = uint(), uint()
        if field >= len(names):
            raise ReviewUnavailable("리소스 속성 이름이 유효하지 않습니다.")
        lines.append(json.dumps([names[field], kind]) + "\n")
        if kind == 1:
            lines.append("null\n")
        elif kind in (5, 44):
            lines.append(json.dumps(string(), ensure_ascii=False) + "\n")
        elif kind in (2, 3):
            lines.append(str(uint()) + "\n")
        elif kind in (31, 32):
            n = uint() * (4 if kind == 32 else 1)
            raw = take(n)
            for i in range(0, n, 64):
                piece = raw[i : i + 64]
                if kind == 31:
                    lines.append(repr(piece) + "\n")
                else:
                    lines.append(
                        str(struct.unpack("<" + "i" * (len(piece) // 4), piece)) + "\n"
                    )
            if any(take((-n) % 4)):
                raise ReviewUnavailable("리소스 패딩 데이터를 확인해야 합니다.")
        else:
            raise ReviewUnavailable("판독할 수 없는 리소스 속성 형식입니다.")
    if stream.read() != b"RSRC":
        raise ReviewUnavailable("리소스의 나머지 내용을 확인해야 합니다.")
    return lines
