from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from datetime import datetime, timezone

import discord

from wisest_wizard.database import Database
from wisest_wizard.services.audit import AuditService

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class RoleResult:
    added: tuple[int, ...] = ()
    failed: tuple[int, ...] = ()


class RoleService:
    def __init__(self, database: Database, audit: AuditService) -> None:
        self.database = database
        self.audit = audit
        self._locks: dict[tuple[int, int], asyncio.Lock] = {}

    @staticmethod
    def assignable(role: discord.Role) -> bool:
        me = role.guild.me
        return (
            me is not None
            and me.guild_permissions.manage_roles
            and not role.is_default()
            and not role.managed
            and role.is_assignable()
        )

    async def default_role(self, guild_id: int) -> int | None:
        row = await self.database.fetch_one(
            "SELECT default_role_id FROM role_settings WHERE guild_id = ?", (str(guild_id),)
        )
        return int(row["default_role_id"]) if row and row["default_role_id"] else None

    async def restorable_roles(self, guild_id: int) -> set[int]:
        rows = await self.database.fetch_all(
            "SELECT role_id FROM restorable_roles WHERE guild_id = ?", (str(guild_id),)
        )
        return {int(row["role_id"]) for row in rows}

    async def initialized_at(self, guild_id: int) -> datetime | None:
        row = await self.database.fetch_one(
            "SELECT initialized_at FROM role_settings WHERE guild_id = ?", (str(guild_id),)
        )
        return datetime.fromisoformat(row["initialized_at"]) if row and row["initialized_at"] else None

    async def mark_initialized(self, guild_id: int, started: datetime) -> None:
        async with self.database.transaction() as connection:
            await connection.execute(
                """INSERT INTO role_settings (guild_id, initialized_at) VALUES (?, ?)
                   ON CONFLICT(guild_id) DO UPDATE SET initialized_at =
                   COALESCE(role_settings.initialized_at, excluded.initialized_at)""",
                (str(guild_id), started.astimezone(timezone.utc).isoformat()),
            )

    async def set_default(self, guild_id: int, role_id: int | None, actor_id: int) -> None:
        async with self.database.transaction() as connection:
            await connection.execute(
                """INSERT INTO role_settings (guild_id, default_role_id) VALUES (?, ?)
                   ON CONFLICT(guild_id) DO UPDATE SET default_role_id = excluded.default_role_id""",
                (str(guild_id), str(role_id) if role_id is not None else None),
            )
            await self.audit.record_in_transaction(
                connection, "roles.default.set", actor_id, guild_id=guild_id,
                target_type="role", target_id=role_id,
            )

    async def set_restorable(
        self, guild_id: int, role_id: int, enabled: bool, actor_id: int
    ) -> None:
        async with self.database.transaction() as connection:
            if enabled:
                await connection.execute(
                    "INSERT OR IGNORE INTO restorable_roles (guild_id, role_id) VALUES (?, ?)",
                    (str(guild_id), str(role_id)),
                )
            else:
                await connection.execute(
                    "DELETE FROM restorable_roles WHERE guild_id = ? AND role_id = ?",
                    (str(guild_id), str(role_id)),
                )
            await self.audit.record_in_transaction(
                connection, "roles.restore_policy.set", actor_id, guild_id=guild_id,
                target_type="role", target_id=role_id, details={"enabled": enabled},
            )

    async def special_roles(self, guild_id: int) -> dict[str, set[int]]:
        rows = await self.database.fetch_all(
            "SELECT purpose, role_id FROM special_roles WHERE guild_id = ?", (str(guild_id),)
        )
        result: dict[str, set[int]] = {"banished": set(), "statue": set(), "robe": set()}
        for row in rows:
            result[row["purpose"]].add(int(row["role_id"]))
        return result

    async def set_special(
        self, guild_id: int, purpose: str, role_id: int | None, actor_id: int,
        *, remove: bool = False,
    ) -> None:
        if purpose not in {"banished", "statue", "robe"}:
            raise ValueError("Invalid special role purpose")
        if purpose == "robe" and role_id is None:
            raise ValueError("A robe role is required")
        async with self.database.transaction() as connection:
            if purpose != "robe":
                await connection.execute(
                    "DELETE FROM special_roles WHERE guild_id = ? AND purpose = ?",
                    (str(guild_id), purpose),
                )
            elif remove:
                await connection.execute(
                    "DELETE FROM special_roles WHERE guild_id = ? AND purpose = ? AND role_id = ?",
                    (str(guild_id), purpose, str(role_id)),
                )
            if role_id is not None and not remove:
                await connection.execute(
                    "INSERT OR IGNORE INTO special_roles (guild_id, purpose, role_id) VALUES (?, ?, ?)",
                    (str(guild_id), purpose, str(role_id)),
                )
            await self.audit.record_in_transaction(
                connection, "roles.special.set", actor_id, guild_id=guild_id,
                target_type="role", target_id=role_id,
                details={"purpose": purpose, "removed": remove or role_id is None},
            )

    async def snapshot(self, guild_id: int, user_id: int) -> tuple[str, bool, set[int]] | None:
        async with self.database.read_transaction() as connection:
            row = await (await connection.execute(
                "SELECT joined_at, pending FROM member_role_snapshots WHERE guild_id = ? AND user_id = ?",
                (str(guild_id), str(user_id)),
            )).fetchone()
            if row is None:
                return None
            roles = await (await connection.execute(
                "SELECT role_id FROM member_snapshot_roles WHERE guild_id = ? AND user_id = ?",
                (str(guild_id), str(user_id)),
            )).fetchall()
            return row["joined_at"], bool(row["pending"]), {int(role["role_id"]) for role in roles}

    async def clear_snapshot(self, guild_id: int, user_id: int, actor_id: int) -> bool:
        async with self._lock(guild_id, user_id):
            async with self.database.transaction() as connection:
                cursor = await connection.execute(
                    "DELETE FROM member_role_snapshots WHERE guild_id = ? AND user_id = ?",
                    (str(guild_id), str(user_id)),
                )
                await self.audit.record_in_transaction(
                    connection, "roles.snapshot.clear", actor_id, guild_id=guild_id,
                    target_type="member", target_id=user_id,
                )
                return cursor.rowcount > 0

    def _lock(self, guild_id: int, user_id: int) -> asyncio.Lock:
        return self._locks.setdefault((guild_id, user_id), asyncio.Lock())

    @staticmethod
    def _joined_at(member: discord.Member) -> str:
        if member.joined_at is None:
            raise ValueError(f"Member {member.id} has no join timestamp")
        return member.joined_at.isoformat()

    async def _save(
        self, member: discord.Member, joined_at: str, pending: bool, role_ids: set[int]
    ) -> None:
        guild_id, user_id = str(member.guild.id), str(member.id)
        async with self.database.transaction() as connection:
            await connection.execute(
                """INSERT INTO member_role_snapshots (guild_id, user_id, joined_at, pending)
                   VALUES (?, ?, ?, ?) ON CONFLICT(guild_id, user_id)
                   DO UPDATE SET joined_at = excluded.joined_at, pending = excluded.pending""",
                (guild_id, user_id, joined_at, int(pending)),
            )
            await connection.execute(
                "DELETE FROM member_snapshot_roles WHERE guild_id = ? AND user_id = ?",
                (guild_id, user_id),
            )
            await connection.executemany(
                "INSERT INTO member_snapshot_roles (guild_id, user_id, role_id) VALUES (?, ?, ?)",
                [(guild_id, user_id, str(role_id)) for role_id in role_ids],
            )

    async def observe(self, member: discord.Member, *, joining: bool = False) -> RoleResult:
        if member.bot:
            return RoleResult()
        async with self._lock(member.guild.id, member.id):
            joined_at = self._joined_at(member)
            saved = await self.snapshot(member.guild.id, member.id)
            current = {role.id for role in member.roles if not role.is_default()}
            if saved is not None and (saved[1] or saved[0] != joined_at):
                desired = (saved[2] & await self.restorable_roles(member.guild.id)) | current
                default = await self.default_role(member.guild.id)
                if default is not None:
                    desired.add(default)
                await self._save(member, joined_at, True, saved[2] | current)
                result = await self._add_roles(member, desired - current)
                if result.failed:
                    await self._save(member, joined_at, True, saved[2] | current | set(result.added))
                else:
                    await self._save(member, joined_at, False, current | set(result.added))
                return result
            if saved is None and joining:
                default = await self.default_role(member.guild.id)
                if default is not None and default not in current:
                    await self._save(member, joined_at, True, current)
                    result = await self._add_roles(member, {default})
                    await self._save(
                        member, joined_at, bool(result.failed), current | set(result.added)
                    )
                    return result
            await self._save(member, joined_at, False, current)
            return RoleResult()

    async def departed(self, member: discord.Member) -> None:
        if member.bot:
            return
        async with self._lock(member.guild.id, member.id):
            saved = await self.snapshot(member.guild.id, member.id)
            if saved is not None and saved[1]:
                return
            await self._save(
                member, self._joined_at(member), False,
                {role.id for role in member.roles if not role.is_default()},
            )

    async def _add_roles(self, member: discord.Member, role_ids: set[int]) -> RoleResult:
        me = member.guild.me
        if me is None:
            logger.warning("Cannot assign roles in guild %s: bot member is unavailable", member.guild.id)
            return RoleResult(failed=tuple(sorted(role_ids)))
        added: list[int] = []
        failed: list[int] = []
        for role_id in sorted(role_ids):
            role = member.guild.get_role(role_id)
            if role is None or not self.assignable(role):
                logger.warning("Cannot restore role %s for member %s in guild %s",
                               role_id, member.id, member.guild.id)
                failed.append(role_id)
                continue
            try:
                await member.add_roles(role, reason="Wisest Wizard role restoration")
            except discord.HTTPException:
                logger.exception("Failed to add role %s to member %s in guild %s",
                                 role_id, member.id, member.guild.id)
                failed.append(role_id)
            else:
                added.append(role_id)
                await self.audit.record(
                    "roles.assigned", me.id, guild_id=member.guild.id,
                    target_type="member", target_id=member.id, details={"role_id": role_id},
                )
        return RoleResult(tuple(added), tuple(failed))

    async def apply_default(self, member: discord.Member) -> RoleResult:
        if member.bot:
            return RoleResult()
        async with self._lock(member.guild.id, member.id):
            role_id = await self.default_role(member.guild.id)
            if role_id is None or any(role.id == role_id for role in member.roles):
                return RoleResult()
            saved = await self.snapshot(member.guild.id, member.id)
            result = await self._add_roles(member, {role_id})
            if result.added:
                joined_at = self._joined_at(member)
                current = {role.id for role in member.roles if not role.is_default()}
                if saved is not None and (saved[1] or saved[0] != joined_at):
                    await self._save(member, saved[0], saved[1], saved[2] | current | set(result.added))
                else:
                    await self._save(member, joined_at, False, current | set(result.added))
            return result
