-- 니뿌봇 세금계산서 발행 기록
--
-- 스레드 하나에 계산서 하나다. 하영님 PC 에서는 상태 파일(JSON)과
-- invoice_issued.jsonl 이 하던 일을 이 표가 한다.
--
-- status 흐름:
--   pending   미리보기를 올리고 하영님 승인을 기다림 (다시 태그하면 새 내용으로 덮음)
--   cancelled 하영님이 반려함 (다시 태그하면 pending 으로)
--   issuing   승인을 받아 볼타에 보내는 중. pending → issuing 을 UPDATE 한 번으로
--             잡으므로 "승인" 이 두 번 와도 볼타에는 한 번만 간다
--   unknown   볼타 응답을 못 받음. 발행됐을 수도 있어 다시 보내지 않는다
--   accepted  볼타가 접수함. 국세청 승인번호를 기다림
--   done      국세청 승인번호를 받고 알림·매출장을 마침
--
-- accepted·done·unknown·issuing 인 스레드는 다시 발행할 수 없다.
CREATE TABLE IF NOT EXISTS nippu_invoice (
    channel_id          TEXT NOT NULL,
    thread_ts           TEXT NOT NULL,
    status              TEXT NOT NULL CHECK (
        status IN ('pending', 'cancelled', 'issuing', 'unknown', 'accepted', 'done')
    ),
    -- service.invoice.validate 를 거친 발행 정보
    invoice             JSONB NOT NULL,
    live                BOOLEAN,
    client_reference_id TEXT UNIQUE,
    issuance_key        TEXT UNIQUE,
    nts_transaction_id  TEXT,
    issue_date          DATE,
    -- 60일 안 같은 곳·같은 금액 경고용
    identification_number TEXT NOT NULL,
    total               BIGINT NOT NULL,
    -- 마무리 단계는 하기 전에 표시한다 -- 뒤 단계가 실패해 다시 돌 때 알림·PDF 가
    -- 또 나가지 않게(11/6 하영님 PC 사고)
    notified            BOOLEAN NOT NULL DEFAULT FALSE,
    ledger_tried        BOOLEAN NOT NULL DEFAULT FALSE,
    pdf_state           TEXT NOT NULL DEFAULT 'waiting' CHECK (
        pdf_state IN ('waiting', 'uploading', 'posted', 'failed', 'gave_up')
    ),
    warned              BOOLEAN NOT NULL DEFAULT FALSE,
    created_at          TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at          TIMESTAMPTZ NOT NULL DEFAULT now(),
    accepted_at         TIMESTAMPTZ,
    PRIMARY KEY (channel_id, thread_ts)
);

CREATE INDEX IF NOT EXISTS nippu_invoice_duplicate_idx
    ON nippu_invoice (identification_number, total, accepted_at);
