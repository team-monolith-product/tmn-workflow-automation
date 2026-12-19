"""
AWS Athena API 래퍼 함수들
"""

import asyncio
import os
import time

import boto3


async def execute_and_wait(
    query: str, database: str, max_wait_seconds: int = 300
) -> dict:
    """
    쿼리를 실행하고 완료될 때까지 대기한 후 결과를 반환합니다.

    Args:
        query: 실행할 SQL 쿼리
        database: 쿼리를 실행할 데이터베이스 (필수)
        max_wait_seconds: 최대 대기 시간 (초)

    Returns:
        dict: 쿼리 결과 (원본 Athena 응답)
    """
    client = await asyncio.to_thread(
        boto3.client,
        "athena",
        region_name=os.environ.get("AWS_REGION", "ap-northeast-2"),
    )
    try:
        response = await asyncio.to_thread(
            client.start_query_execution,
            QueryString=query,
            QueryExecutionContext={"Database": database},
            ResultConfiguration={
                "OutputLocation": os.environ.get("ATHENA_OUTPUT_LOCATION")
            },
        )
        execution_id = response["QueryExecutionId"]
        deadline = time.monotonic() + max_wait_seconds
        while True:
            response = await asyncio.to_thread(
                client.get_query_execution, QueryExecutionId=execution_id
            )
            status = response["QueryExecution"]["Status"]
            state = status["State"]
            if state == "SUCCEEDED":
                return await asyncio.to_thread(
                    client.get_query_results,
                    QueryExecutionId=execution_id,
                    MaxResults=1000,
                )
            if state in {"FAILED", "CANCELLED"}:
                reason = status.get("StateChangeReason", "Unknown reason")
                raise RuntimeError(f"Query {state}: {reason}")
            if time.monotonic() >= deadline:
                raise TimeoutError(
                    f"Query execution timed out after {max_wait_seconds}s"
                )
            await asyncio.sleep(1)
    finally:
        await asyncio.to_thread(client.close)
