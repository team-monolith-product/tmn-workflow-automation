from urllib.parse import urlsplit

import aiohttp


async def download_file(url: str, token: str) -> bytes:
    location = urlsplit(url)
    if location.scheme != "https" or location.netloc != "files.slack.com":
        raise ValueError("슬랙 파일이 아닙니다.")
    async with aiohttp.ClientSession() as session:
        async with session.get(
            url, headers={"Authorization": f"Bearer {token}"}
        ) as response:
            response.raise_for_status()
            return await response.read()
