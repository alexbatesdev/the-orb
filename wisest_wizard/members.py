from __future__ import annotations

import random
import re

import discord


_MENTION = re.compile(r"<@!?(\d+)>")


class MemberLookupError(ValueError):
    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


def target_mentions(member: discord.Member) -> discord.AllowedMentions:
    return discord.AllowedMentions(
        everyone=False, users=[member], roles=False, replied_user=False
    )


async def find_member(
    guild: discord.Guild, query: str, *, allow_id: bool = False
) -> discord.Member:
    if not guild.chunked:
        await guild.chunk(cache=True)
    query = query.strip()
    match = _MENTION.fullmatch(query)
    if match is not None or (allow_id and query.isdecimal()):
        member_id = int(match.group(1)) if match is not None else int(query)
        member = guild.get_member(member_id)
        if member is None:
            raise MemberLookupError("id_not_found")
        return member

    needle = query.casefold()
    if not needle:
        raise MemberLookupError("name_not_found")
    best: list[discord.Member] = []
    best_distance: int | None = None
    for member in guild.members:
        names = {member.name.casefold(), member.display_name.casefold()}
        distances = [len(name) - len(needle) for name in names if needle in name]
        if not distances:
            continue
        distance = min(distances)
        if best_distance is None or distance < best_distance:
            best = [member]
            best_distance = distance
        elif distance == best_distance:
            best.append(member)
    if not best:
        raise MemberLookupError("name_not_found")
    return random.choice(best)
