from slack_sdk import WebClient

from service.config import ScrumSquadConfig


def get_scrum_members(client: WebClient, squad: ScrumSquadConfig) -> list[str]:
    group_id = squad.squad.slack_usergroup_id
    if group_id is None:
        return []
    users = client.usergroups_users_list(usergroup=group_id)["users"]
    return [user_id for user_id in users if user_id not in squad.excluded_members]


def get_scrum_mention(client: WebClient, squad: ScrumSquadConfig) -> str:
    group_id = squad.squad.slack_usergroup_id
    if group_id is not None and not squad.excluded_members:
        return f"<!subteam^{group_id}>"
    return " ".join(f"<@{user_id}>" for user_id in get_scrum_members(client, squad))
