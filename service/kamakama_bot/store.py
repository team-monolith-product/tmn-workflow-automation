from service.db import connect, fetch_all, fetch_one


def save_proposals(
    channel: str, thread: str, spreadsheet_id: str, changes: list[dict]
) -> None:
    with connect() as conn:
        for change in changes:
            conn.execute(
                "INSERT INTO kamakama_proposal"
                " (channel_id, thread_ts, spreadsheet_id, cell, from_value, to_value, why)"
                " VALUES (%s, %s, %s, %s, %s, %s, %s)"
                " ON CONFLICT (channel_id, thread_ts, spreadsheet_id, cell) DO UPDATE"
                " SET from_value = EXCLUDED.from_value, to_value = EXCLUDED.to_value,"
                " why = EXCLUDED.why, created_at = now()",
                (
                    channel,
                    thread,
                    spreadsheet_id,
                    change["cell"],
                    change["from"],
                    change["to"],
                    change["why"],
                ),
            )


def list_proposals(channel: str, thread: str) -> list[dict]:
    with connect() as conn:
        return fetch_all(
            conn,
            "SELECT spreadsheet_id, cell, from_value, to_value, why"
            " FROM kamakama_proposal WHERE channel_id = %s AND thread_ts = %s"
            " ORDER BY created_at, spreadsheet_id, cell",
            (channel, thread),
        )


def delete_proposals(channel: str, thread: str, keys: list[tuple[str, str]]) -> None:
    with connect() as conn:
        for spreadsheet_id, cell in keys:
            conn.execute(
                "DELETE FROM kamakama_proposal WHERE channel_id = %s AND thread_ts = %s"
                " AND spreadsheet_id = %s AND cell = %s",
                (channel, thread, spreadsheet_id, cell),
            )


def clear_proposals(channel: str, thread: str) -> int:
    with connect() as conn:
        return conn.execute(
            "DELETE FROM kamakama_proposal WHERE channel_id = %s AND thread_ts = %s",
            (channel, thread),
        ).rowcount


def claim_upload(slack_file_id: str, folder_id: str, name: str) -> bool:
    with connect() as conn:
        row = fetch_one(
            conn,
            "INSERT INTO kamakama_upload (slack_file_id, folder_id, name)"
            " VALUES (%s, %s, %s) ON CONFLICT DO NOTHING RETURNING slack_file_id",
            (slack_file_id, folder_id, name),
        )
    return row is not None


def finish_upload(slack_file_id: str, drive_file_id: str) -> None:
    with connect() as conn:
        conn.execute(
            "UPDATE kamakama_upload SET drive_file_id = %s WHERE slack_file_id = %s",
            (drive_file_id, slack_file_id),
        )


def release_upload(slack_file_id: str) -> None:
    with connect() as conn:
        conn.execute(
            "DELETE FROM kamakama_upload WHERE slack_file_id = %s AND drive_file_id IS NULL",
            (slack_file_id,),
        )


def uploaded_ids(slack_file_ids: list[str]) -> set[str]:
    with connect() as conn:
        rows = fetch_all(
            conn,
            "SELECT slack_file_id FROM kamakama_upload"
            " WHERE slack_file_id = ANY(%s) AND drive_file_id IS NOT NULL",
            (slack_file_ids,),
        )
    return {row["slack_file_id"] for row in rows}
