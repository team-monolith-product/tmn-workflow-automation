-- 받은 메일 원본 하나는 S3 객체 키 하나다. 한 메일의 envelope 에 우리 주소가 여럿이면
-- 주소마다 수신 규칙이 돌아 주소마다 다른 prefix 에 원본이 하나씩 생긴다. 받은 메일
-- 하나에 SES 메시지 ID 는 하나라 두 원본의 ID 가 같을 수 있고, 메시지 ID 로 가리면
-- 먼저 처리한 주소의 채널에만 올라가고 다른 채널에서는 빠진다. 원본 처리 상태는
-- 객체 키로, 메일 기록은 채널마다 메시지 ID 로 가린다.

SET LOCAL lock_timeout = '5s';

ALTER TABLE ops_mail_inbox DROP CONSTRAINT ops_mail_inbox_pkey;
ALTER TABLE ops_mail_inbox ADD PRIMARY KEY (s3_key);

ALTER TABLE ops_mail_message DROP CONSTRAINT ops_mail_message_ses_message_id_key;
ALTER TABLE ops_mail_message
    ADD CONSTRAINT ops_mail_message_channel_ses_message_id_key
    UNIQUE (channel_id, ses_message_id);

-- 비공개 채널 주소의 메일은 채널 밖 사람이 보면 안 된다. 지식베이스 질의 도구는 사내
-- 계정이면 누구나 쓰고 앱과 같은 롤로 읽기 전용 트랜잭션을 열어 질의하므로, 롤이
-- 아니라 트랜잭션 모드로 가린다. 읽기 전용 트랜잭션에서는 비공개 행이 보이지 않는다.
-- 읽기 전용 트랜잭션은 쿼리가 시작된 뒤 읽기 쓰기로 바꿀 수 없어 질의가 이 조건을
-- 풀지 못한다. 롤이 BYPASSRLS 이거나 superuser 면 가려지지 않는다.
ALTER TABLE ops_mail_message ADD COLUMN private boolean NOT NULL DEFAULT false;
ALTER TABLE ops_mail_thread ADD COLUMN private boolean NOT NULL DEFAULT false;

ALTER TABLE ops_mail_message ENABLE ROW LEVEL SECURITY;
ALTER TABLE ops_mail_message FORCE ROW LEVEL SECURITY;
CREATE POLICY ops_mail_message_private ON ops_mail_message
    USING (NOT private OR current_setting('transaction_read_only') = 'off');

ALTER TABLE ops_mail_thread ENABLE ROW LEVEL SECURITY;
ALTER TABLE ops_mail_thread FORCE ROW LEVEL SECURITY;
CREATE POLICY ops_mail_thread_private ON ops_mail_thread
    USING (NOT private OR current_setting('transaction_read_only') = 'off');
