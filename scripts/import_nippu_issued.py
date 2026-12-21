"""
하영님 PC 의 니뿌봇 발행 기록(invoice_issued.jsonl)을 nippu_invoice 로 옮긴다.

옮긴 스레드는 다시 발행되지 않고, 60일 중복 경고도 이어진다.
PC 의 니뿌봇을 끈 **뒤에** 받은 파일로 돌린다(끄기 전 발행분이 빠지지 않게).

    python scripts/import_nippu_issued.py path/to/invoice_issued.jsonl --dry-run
    python scripts/import_nippu_issued.py path/to/invoice_issued.jsonl
"""

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from dotenv import load_dotenv  # noqa: E402

from service.nippu import store  # noqa: E402


def main(path: str, dry_run: bool = False) -> None:
    records = [
        json.loads(line)
        for line in Path(path).read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    print(f"기록 {len(records)}건 (live {sum(r['live'] for r in records)}건)")
    if dry_run:
        return
    inserted = sum(store.import_issued(record) for record in records)
    print(f"새로 넣음 {inserted}건, 이미 있음 {len(records) - inserted}건")


if __name__ == "__main__":
    load_dotenv()
    parser = argparse.ArgumentParser()
    parser.add_argument("path")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()
    main(args.path, args.dry_run)
