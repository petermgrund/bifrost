"""Link attributes"""

from __future__ import annotations

from typing import Iterable, Mapping
from urllib.parse import quote

import httpx

from ..core.config import LINK_ID, LinkAttribute

TIMEOUT = 10.0


def wanted(link_attributes: Iterable[LinkAttribute], gramps_id: str | None,
           listed: Mapping[str, set[str]] | None = None) -> dict[str, str]:
    if not gramps_id:
        return {}
    out: dict[str, str] = {}
    for link in link_attributes:
        if link.ids_url and gramps_id not in (listed or {}).get(link.name, ()):
            continue
        out[link.name] = link.url.replace(LINK_ID, quote(gramps_id, safe=""))
    return out


async def read_lists(link_attributes: Iterable[LinkAttribute]) -> tuple[dict[str, set[str]], list[str]]:
    listed: dict[str, set[str]] = {}
    problems: list[str] = []
    todo = [link for link in link_attributes if link.ids_url]
    if not todo:
        return listed, problems
    read: dict[str, set[str] | str] = {}
    async with httpx.AsyncClient(timeout=TIMEOUT) as client:
        for link in todo:
            if link.ids_url not in read:
                try:
                    resp = await client.get(link.ids_url)
                    if resp.status_code == 200:
                        read[link.ids_url] = {line.strip() for line in resp.text.splitlines() if line.strip()}
                    else:
                        read[link.ids_url] = f"it answered {resp.status_code}"
                except httpx.HTTPError as exc:
                    read[link.ids_url] = f"it could not be reached ({type(exc).__name__})"
            got = read[link.ids_url]
            if isinstance(got, str):
                problems.append(f"{link.name}: the list of IDs at {link.ids_url} was not read, {got}. "
                                f"{link.name} attributes are left as they are.")
            else:
                listed[link.name] = got
    return listed, problems
