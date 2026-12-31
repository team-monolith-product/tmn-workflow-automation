"""
메일 주소마다 받은 메일을 올리고 답장하는 슬랙 채널을 둡니다.

주소마다 SES 수신 규칙이 같은 버킷의 다른 prefix 에 원본을 넣고, 같은 SNS 토픽으로
알립니다(ped-terraform 의 ops_mail_boxes).
"""

import os
from dataclasses import dataclass


@dataclass(frozen=True)
class Mailbox:
    """메일 주소 하나.

    Attributes:
        address: 받고 보내는 주소. IAM 정책이 From 을 이 주소들로만 허용합니다
        name: 받는 사람에게 보이는 보내는 사람 이름
        prefix: SES 수신 규칙이 원본을 넣는 S3 prefix
        channel_env: 메일을 올리고 답장하는 슬랙 채널 ID 가 든 환경 변수
        private: 비공개 채널 주소인지. 지식베이스 질의 도구는 사내 계정이면 누구나
            쓰고 채널 멤버십을 보지 않아서, 이 주소의 메일과 스레드 행은 질의에서
            가립니다(011_ops_mail_s3_key.sql). 가리는 것은 질의 도구의 읽기 전용
            트랜잭션뿐이고 앱 프로세스 안에서 도는 코드(슬랙 봇의 execute_python)는
            지나치므로, 본문은 DB 에 아예 남기지 않습니다.
    """

    address: str
    name: str
    prefix: str
    channel_env: str
    private: bool

    @property
    def from_header(self) -> str:
        return f"{self.name} <{self.address}>"

    @property
    def channel(self) -> str:
        return os.environ[self.channel_env]

    def recorded_body(self, body: str) -> str:
        return "" if self.private else body


MAILBOXES = (
    Mailbox(
        address="ops@team-mono.com",
        name="팀모노리스",
        prefix="ops/",
        channel_env="OPS_MAIL_SLACK_CHANNEL_ID",
        private=False,
    ),
    Mailbox(
        address="easys@team-mono.com",
        name="이지스",
        prefix="easys/",
        channel_env="EASYS_MAIL_SLACK_CHANNEL_ID",
        private=True,
    ),
)


def by_channel(channel: str) -> Mailbox | None:
    """메일 채널이면 그 채널의 주소를 돌려줍니다.

    Args:
        channel: 슬랙 채널 ID

    Returns:
        Mailbox | None: 메일 채널이 아니면 None
    """
    for mailbox in MAILBOXES:
        if os.environ.get(mailbox.channel_env) == channel:
            return mailbox
    return None


def by_key(key: str) -> Mailbox:
    """받은 메일 원본의 S3 객체 키로 받은 주소를 찾습니다.

    Args:
        key: 객체 키

    Returns:
        Mailbox: 키의 prefix 가 같은 주소

    Raises:
        ValueError: 어느 주소의 prefix 도 아님
    """
    for mailbox in MAILBOXES:
        if key.startswith(mailbox.prefix):
            return mailbox
    raise ValueError(f"어느 메일 주소의 원본인지 모릅니다: {key}")


def ses_message_id(key: str) -> str:
    """S3 객체 키의 끝이 SES 메시지 ID 입니다."""
    return key.rsplit("/", 1)[-1]
