import argparse
import asyncio
import json
import os
import re
from collections.abc import Iterator
from pathlib import Path

import boto3
from dotenv import load_dotenv

from api.redash import (
    create_query_result,
    get_job,
    get_query,
    list_data_sources,
    search_queries,
    update_query_sql,
)

CATALOGS = {
    "prd_apne2_user": (("jce_prd", "user_"),),
    "prd_apne2_user_aidt": (("jce_prd", "user_aidt_"),),
    "prd_apne2_ai_prd": (("datadb_prd", "public_"),),
    "prd_apne2_hackathon_prd": (("enk_hackathon_prd", "public_"),),
    "prd_euw2_user": (("jce_prd_uk", "user_"), ("datadb_prd_uk", "public_")),
    "prd_euw2_ai_prd": (("datadb_prd_uk", "public_"),),
}
TOKENS = re.compile(
    r"""--[^\r\n]*|/\*.*?\*/|'(?:''|[^'])*'|"(?:\"\"|[^"])*"|"""
    r"""[\x60](?:[\x60][\x60]|[^\x60])*[\x60]|[a-z_][\w$]*|\S""",
    re.I | re.S,
)
LEGACY_PREFIXES = {route for routes in CATALOGS.values() for route in routes}


def sql_tokens(query: str) -> Iterator[re.Match[str]]:
    return (
        token
        for token in TOKENS.finditer(query)
        if not token.group().startswith(("--", "/*"))
    )


def replacement_tables() -> dict[tuple[str, str], tuple[str, str]]:
    glue = boto3.client("glue", region_name="ap-northeast-2")
    replacements = {}
    for catalog, sources in CATALOGS.items():
        tables = {
            table["Name"]
            for page in glue.get_paginator("get_tables").paginate(DatabaseName=catalog)
            for table in page["TableList"]
            if table["Name"].startswith("public_")
        }
        if not tables:
            raise ValueError(f"{catalog} has no exported tables")
        for old_catalog, old_prefix in sources:
            for table in tables:
                old_table = old_prefix + table.removeprefix("public_")
                key = (old_catalog, old_table)
                if key in replacements:
                    raise ValueError(f"Ambiguous source table: {'.'.join(key)}")
                replacements[key] = (catalog, table)
    return replacements


def rewrite(query: str, replacements: dict[tuple[str, str], tuple[str, str]]) -> str:
    tokens = list(sql_tokens(query))
    changes = []
    for index, (db, dot, table) in enumerate(zip(tokens, tokens[1:], tokens[2:])):
        if dot.group() != ".":
            continue
        if index >= 2 and tokens[index - 1].group() == ".":
            if tokens[index - 2].group().strip('"\x60').lower() != "awsdatacatalog":
                continue
        old_db = db.group().strip('"\x60').lower()
        old_table = table.group().strip('"\x60').lower()
        key = (old_db, old_table)
        if key in replacements:
            changes.extend(
                (token.start(), token.end(), value)
                for token, value in zip((db, table), replacements[key])
            )
        elif any(
            old_db == catalog and old_table.startswith(prefix)
            for catalog, prefix in LEGACY_PREFIXES
        ):
            raise ValueError(f"Missing target for {'.'.join(key)}")
    for start, end, value in reversed(changes):
        query = query[:start] + value + query[end:]
    return query


async def prepare(path: Path, query_ids: list[int], skip_drafts: list[int]) -> None:
    mapping = await asyncio.to_thread(replacement_tables)
    athena = {
        source["id"]
        for source in await list_data_sources()
        if source["type"].startswith("athena")
    }
    queries = {}
    page = 1
    while True:
        result = await search_queries("", page=page, page_size=100)
        queries.update({entry["id"]: entry for entry in result["results"]})
        if not result["results"] or page * result["page_size"] >= result["count"]:
            break
        page += 1
    for query_id in query_ids:
        queries[query_id] = await get_query(query_id)
    for query_id in skip_drafts:
        draft = await get_query(query_id)
        if not draft["is_draft"]:
            raise ValueError(f"Redash #{query_id} is published")
        queries.pop(query_id, None)
    plan = []
    unresolved = []
    for query in queries.values():
        if query["is_archived"] or query["data_source_id"] not in athena:
            continue
        before = query["query"]
        try:
            after = rewrite(before, mapping)
        except ValueError as exc:
            unresolved.append({"id": query["id"], "reason": str(exc)})
            continue
        if before != after:
            plan.append(
                dict(
                    id=query["id"],
                    version=query["version"],
                    data_source_id=query["data_source_id"],
                    before=before,
                    after=after,
                )
            )
    with path.open("x", encoding="utf-8") as output:
        json.dump(
            {
                "queries": sorted(plan, key=lambda entry: entry["id"]),
                "unresolved": sorted(unresolved, key=lambda entry: entry["id"]),
            },
            output,
            ensure_ascii=False,
            indent=2,
        )
    print(f"{len(plan)} Redash queries prepared, {len(unresolved)} unresolved")
    if skip_drafts:
        print("Skipped Redash drafts " + ", ".join(map(str, skip_drafts)))


async def validate(entry: dict) -> None:
    sql = entry["after"]
    first = next(sql_tokens(sql), None)
    if first is None or first.group().lower() not in ("select", "with") or "{{" in sql:
        raise ValueError("Expected a rendered SELECT or WITH statement")
    result = await create_query_result(
        f"EXPLAIN (TYPE LOGICAL)\n{sql}", entry["data_source_id"]
    )
    if "query_result" in result:
        return
    job = result["job"]
    while job["status"] in (1, 2):
        await asyncio.sleep(1)
        job = (await get_job(job["id"]))["job"]
    if job["status"] != 3:
        raise RuntimeError(f"Athena validation failed in Redash job {job['id']}")


async def apply(path: Path) -> None:
    plan = json.loads(path.read_text(encoding="utf-8"))
    if plan["unresolved"]:
        ids = ", ".join(str(entry["id"]) for entry in plan["unresolved"])
        raise ValueError(f"Resolve Redash queries before applying: {ids}")
    pending = []
    for entry in plan["queries"]:
        current = await get_query(entry["id"])
        if current["query"] == entry["after"]:
            continue
        if (
            current["is_archived"]
            or not current["can_edit"]
            or current["version"] != entry["version"]
            or current["data_source_id"] != entry["data_source_id"]
            or current["query"] != entry["before"]
        ):
            raise ValueError(f"Redash #{entry['id']} changed or cannot be edited")
        pending.append(entry)

    async def check(entry: dict) -> None:
        async with slots:
            await asyncio.wait_for(validate(entry), timeout=90)

    slots = asyncio.Semaphore(4)
    checks = await asyncio.gather(
        *(check(entry) for entry in pending), return_exceptions=True
    )
    failed = [
        f"#{entry['id']} {result}"
        for entry, result in zip(pending, checks)
        if result is not None
    ]
    if failed:
        raise RuntimeError("Redash validation failed " + ", ".join(failed))
    for entry in pending:
        updated = await update_query_sql(entry["id"], entry["after"], entry["version"])
        if updated["query"] != entry["after"]:
            raise RuntimeError(f"Redash #{entry['id']} did not return the approved SQL")
        print(f"Updated Redash #{entry['id']}")


def main() -> None:
    load_dotenv()
    parser = argparse.ArgumentParser()
    action = parser.add_mutually_exclusive_group(required=True)
    action.add_argument("--plan", type=Path)
    action.add_argument("--apply", type=Path)
    parser.add_argument("--query-id", type=int, action="append", default=[])
    parser.add_argument("--skip-draft", type=int, action="append", default=[])
    args = parser.parse_args()
    if args.apply and (args.query_id or args.skip_draft):
        parser.error("--query-id and --skip-draft require --plan")
    if not os.getenv("REDASH_BASE_URL") or not os.getenv("REDASH_API_KEY"):
        parser.error("REDASH_BASE_URL and REDASH_API_KEY are required")
    asyncio.run(
        prepare(args.plan, args.query_id, args.skip_draft)
        if args.plan
        else apply(args.apply)
    )


if __name__ == "__main__":
    main()
