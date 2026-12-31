-- 비공개 채널 주소의 메일은 채널 밖 사람이 보면 안 된다. 지식베이스 질의 도구는 사내
-- 계정이면 누구나 쓰고 앱과 같은 롤로 읽기 전용 트랜잭션을 열어 질의하므로, 롤이
-- 아니라 트랜잭션 모드로 가린다. 읽기 전용 트랜잭션은 쿼리가 시작된 뒤 읽기 쓰기로
-- 바꿀 수 없고, 질의 도구는 문장 하나만 받아 COMMIT 으로 트랜잭션을 끝내지 못한다
-- (service/knowledge/query.py). 롤이 BYPASSRLS 이거나 superuser 면 가려지지 않는다.

SET LOCAL lock_timeout = '5s';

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
