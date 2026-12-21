import pytest

from service.kamakama_bot.proposal import (
    APPROVE_RE,
    REJECT_RE,
    ProposalError,
    cell_value,
    dropdown_options,
    is_short_reply,
    plan_apply,
    take_proposal,
    take_upload,
    validate,
    wants_upload,
)

SHEET = "1" * 30


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("승인", True),
        ("승인~", True),
        ("승인하자~ ㅎㅎ", True),
        ("ok", True),
        ("승인 전에 M16 다시 확인해서 세목도 같이 봐 줘", False),
        ("이거 확인해 줘", False),
    ],
)
def test_short_approve(text, expected):
    assert is_short_reply(text, APPROVE_RE) is expected


def test_short_reject():
    assert is_short_reply("반려", REJECT_RE)
    assert not is_short_reply("승인", REJECT_RE)


@pytest.mark.parametrize(
    ("request_text", "transcript", "expected"),
    [
        ("드라이브에 올려줘", "", True),
        ("미분류에 넣으면 돼", "", True),
        ("업로드", "", True),
        ("웅 올려~", "아까 드라이브 얘기", True),
        ("웅 올려~", "영수증 확인", False),
        ("M16 확인해 줘", "드라이브", False),
    ],
)
def test_wants_upload(request_text, transcript, expected):
    assert wants_upload(request_text, transcript) is expected


def test_validate_normalizes_cells():
    spreadsheet_id, changes = validate(
        {
            "spreadsheet_id": SHEET,
            "changes": [
                {"cell": "m16", "from": "FALSE", "to": "TRUE", "why": "확인"},
                {"cell": "J3", "to": "메모"},
            ],
        }
    )
    assert spreadsheet_id == SHEET
    assert changes == [
        {"cell": "M16", "from": "FALSE", "to": "TRUE", "why": "확인"},
        {"cell": "J3", "from": "", "to": "메모", "why": ""},
    ]


@pytest.mark.parametrize(
    "raw",
    [
        {"spreadsheet_id": "짧음", "changes": [{"cell": "J3", "to": "x"}]},
        {"spreadsheet_id": SHEET, "changes": [{"cell": "D3", "to": "x"}]},
        {"spreadsheet_id": SHEET, "changes": [{"cell": "J1", "to": "x"}]},
        {"spreadsheet_id": SHEET, "changes": [{"cell": "M3", "to": "네"}]},
        {"spreadsheet_id": SHEET, "changes": [{"cell": "J3:J9", "to": "x"}]},
        {"spreadsheet_id": SHEET, "changes": []},
    ],
)
def test_validate_rejects(raw):
    with pytest.raises(ProposalError):
        validate(raw)


def test_take_blocks():
    answer = (
        "확인했어요.\n```proposal\n"
        f'{{"spreadsheet_id": "{SHEET}", "changes": []}}\n```\n'
        '```drive_upload\n{"file_ids": ["F1", "F2", "F1"]}\n```'
    )
    rest, raw = take_proposal(answer)
    assert raw == {"spreadsheet_id": SHEET, "changes": []}
    rest, ids = take_upload(rest)
    assert ids == ["F1", "F2"]
    assert rest == "확인했어요."
    assert take_proposal("그냥 답") == ("그냥 답", None)
    assert take_upload("그냥 답") == ("그냥 답", None)


def proposal(cell, from_value, to_value):
    return {
        "spreadsheet_id": SHEET,
        "cell": cell,
        "from_value": from_value,
        "to_value": to_value,
        "why": "",
    }


def test_plan_apply_sorts_each_cell():
    proposals = [
        proposal("M2", "FALSE", "TRUE"),
        proposal("J3", "", "메모"),
        proposal("L4", "영수증", ""),
        proposal("C5", "", "회의비"),
        proposal("C6", "", "없는세목"),
    ]
    current = {
        (SHEET, "M2"): "false",
        (SHEET, "J3"): "메모",
        (SHEET, "L4"): "다른 값",
        (SHEET, "C5"): "",
        (SHEET, "C6"): "",
    }
    dropdowns = {(SHEET, "C5"): {"회의비"}, (SHEET, "C6"): {"회의비"}}
    plan = plan_apply(proposals, current, dropdowns)
    assert [p["cell"] for p in plan["write"]] == ["M2", "C5"]
    assert [p["cell"] for p in plan["already"]] == ["J3"]
    assert plan["stale"] == [
        "L4 지금 값 '다른 값' (제안 당시 '영수증')",
        "C6 세목 '없는세목' 이 드롭다운에 없음",
    ]


def test_cell_value_and_dropdown():
    assert cell_value(proposal("M2", "FALSE", "true")) is True
    assert cell_value(proposal("J2", "", "TRUE")) == "TRUE"
    metadata = {
        "sheets": [
            {
                "data": [
                    {
                        "rowData": [
                            {
                                "values": [
                                    {
                                        "dataValidation": {
                                            "condition": {
                                                "type": "ONE_OF_LIST",
                                                "values": [
                                                    {"userEnteredValue": "회의비"},
                                                    {"userEnteredValue": "여비"},
                                                ],
                                            }
                                        }
                                    }
                                ]
                            }
                        ]
                    }
                ]
            }
        ]
    }
    assert dropdown_options(metadata) == ("ONE_OF_LIST", ["회의비", "여비"])
    assert dropdown_options({"sheets": [{"data": [{}]}]}) == ("", [])
