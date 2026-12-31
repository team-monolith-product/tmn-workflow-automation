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
