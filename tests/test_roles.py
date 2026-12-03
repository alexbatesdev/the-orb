import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import discord
from discord.ext import commands

from wisest_wizard.cogs.roles import RolesCog
from wisest_wizard.database import Database
from wisest_wizard.services.audit import AuditService
from wisest_wizard.services.roles import RoleService


class FakeRole:
    def __init__(self, guild, role_id, *, managed=False, assignable=True, default=False):
        self.guild = guild
        self.id = role_id
        self.name = f"Role {role_id}"
        self.managed = managed
        self._assignable = assignable
        self._default = default

    def is_default(self):
        return self._default

    def is_assignable(self):
        return self._assignable


class RoleTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.database = Database(Path(":memory:"))
        await self.database.open()
        await self.database.migrate()
        self.roles = RoleService(self.database, AuditService(self.database))
        self.guild = SimpleNamespace(
            id=10, me=SimpleNamespace(id=999, guild_permissions=SimpleNamespace(manage_roles=True)),
            chunked=True, members=[],
        )
        self.everyone = FakeRole(self.guild, 10, default=True)
        self.default = FakeRole(self.guild, 20)
        self.allowed = FakeRole(self.guild, 30)
        self.unapproved = FakeRole(self.guild, 40)
        self.role_map = {r.id: r for r in (self.everyone, self.default, self.allowed, self.unapproved)}
        self.guild.get_role = self.role_map.get
        self.old_join = datetime(2025, 1, 1, tzinfo=timezone.utc)

    async def asyncTearDown(self):
        await self.database.close()

    def member(self, *, role_ids=(), joined_at=None, bot=False):
        member = SimpleNamespace(
            id=1, guild=self.guild, bot=bot, joined_at=joined_at or self.old_join,
            roles=[self.everyone] + [self.role_map[role_id] for role_id in role_ids],
        )

        async def add(role, *, reason):
            member.roles.append(role)

        member.add_roles = AsyncMock(side_effect=add)
        return member

    async def test_join_default_and_exclude_bots_without_bulk_sync(self):
        await self.roles.set_default(10, 20, 7)
        existing = self.member()
        await self.roles.observe(existing)
        existing.add_roles.assert_not_awaited()
        new = self.member(joined_at=self.old_join + timedelta(days=1))
        await self.roles.observe(new, joining=True)
        new.add_roles.assert_awaited_once()
        self.assertEqual((await self.roles.snapshot(10, 1))[2], {20})
        bot = self.member(bot=True)
        await self.roles.observe(bot, joining=True)
        bot.add_roles.assert_not_awaited()
        await self.roles.apply_default(bot)
        bot.add_roles.assert_not_awaited()

    async def test_restoration_only_opted_in_and_preserves_current(self):
        await self.roles.set_default(10, 20, 7)
        await self.roles.set_restorable(10, 30, True, 7)
        await self.roles.observe(self.member(role_ids=(30, 40)))
        returned = self.member(joined_at=self.old_join + timedelta(days=1), role_ids=(40,))
        result = await self.roles.observe(returned, joining=True)
        self.assertEqual(set(result.added), {20, 30})
        self.assertEqual((await self.roles.snapshot(10, 1))[2], {20, 30, 40})
        await self.roles.observe(self.member(role_ids=(30, 40)))
        returned = self.member(joined_at=self.old_join + timedelta(days=2))
        await self.roles.observe(returned, joining=True)
        self.assertNotIn(40, {role.id for role in returned.roles})

    async def test_failure_retains_snapshot_until_retry_and_policy_change(self):
        await self.roles.set_restorable(10, 30, True, 7)
        await self.roles.observe(self.member(role_ids=(30, 40)))
        self.allowed._assignable = False
        returned = self.member(joined_at=self.old_join + timedelta(days=1))
        with self.assertLogs("wisest_wizard.services.roles", "WARNING"):
            result = await self.roles.observe(returned, joining=True)
        self.assertEqual(result.failed, (30,))
        self.assertEqual((await self.roles.snapshot(10, 1))[1:], (True, {30, 40}))
        await self.roles.departed(returned)
        self.assertEqual((await self.roles.snapshot(10, 1))[1:], (True, {30, 40}))
        self.allowed._assignable = True
        result = await self.roles.observe(returned)
        self.assertEqual(result.added, (30,))
        self.assertEqual((await self.roles.snapshot(10, 1))[1:], (False, {30}))

    async def test_disabling_deleted_role_unblocks_retry(self):
        await self.roles.set_restorable(10, 30, True, 7)
        await self.roles.observe(self.member(role_ids=(30,)))
        del self.role_map[30]
        returned = self.member(joined_at=self.old_join + timedelta(days=1))
        with self.assertLogs("wisest_wizard.services.roles", "WARNING"):
            self.assertEqual((await self.roles.observe(returned)).failed, (30,))
        await self.roles.set_restorable(10, 30, False, 7)
        self.assertFalse((await self.roles.observe(returned)).failed)
        self.assertEqual((await self.roles.snapshot(10, 1))[1:], (False, set()))

    async def test_default_failure_is_retryable(self):
        await self.roles.set_default(10, 20, 7)
        self.default._assignable = False
        member = self.member()
        with self.assertLogs("wisest_wizard.services.roles", "WARNING"):
            self.assertEqual((await self.roles.observe(member, joining=True)).failed, (20,))
        self.assertTrue((await self.roles.snapshot(10, 1))[1])
        self.default._assignable = True
        self.assertEqual((await self.roles.observe(member)).added, (20,))
        self.assertFalse((await self.roles.snapshot(10, 1))[1])

    async def test_discord_http_failure_does_not_destroy_saved_roles(self):
        await self.roles.set_restorable(10, 30, True, 7)
        await self.roles.observe(self.member(role_ids=(30,)))
        returned = self.member(joined_at=self.old_join + timedelta(days=1))
        returned.add_roles.side_effect = discord.Forbidden(
            SimpleNamespace(status=403, reason="Forbidden"), "denied"
        )
        with self.assertLogs("wisest_wizard.services.roles", "ERROR"):
            result = await self.roles.observe(returned, joining=True)
        self.assertEqual(result.failed, (30,))
        self.assertEqual((await self.roles.snapshot(10, 1))[1:], (True, {30}))

    async def test_sync_preserves_prior_snapshot_for_unreconciled_rejoin(self):
        await self.roles.set_default(10, 20, 7)
        await self.roles.observe(self.member(role_ids=(30,)))
        returned = self.member(joined_at=self.old_join + timedelta(days=1))
        await self.roles.apply_default(returned)
        self.assertEqual((await self.roles.snapshot(10, 1))[0], self.old_join.isoformat())
        self.assertEqual((await self.roles.snapshot(10, 1))[2], {20, 30})
        await self.roles.set_restorable(10, 30, True, 7)
        await self.roles.observe(returned)
        self.assertIn(30, {role.id for role in returned.roles})

    async def test_departure_saves_snapshot_and_clear_is_scoped(self):
        member = self.member(role_ids=(30,))
        await self.roles.departed(member)
        self.assertEqual((await self.roles.snapshot(10, 1))[2], {30})
        self.assertFalse(await self.roles.clear_snapshot(11, 1, 7))
        self.assertTrue(await self.roles.clear_snapshot(10, 1, 7))
        self.assertIsNone(await self.roles.snapshot(10, 1))

    async def test_role_settings_and_audit_are_transactional_and_scoped(self):
        await self.roles.set_default(10, 20, 7)
        await self.roles.set_special(10, "banished", 20, 7)
        await self.roles.set_special(10, "banished", 30, 7)
        await self.roles.set_special(10, "robe", 20, 7)
        await self.roles.set_special(10, "robe", 30, 7)
        await self.roles.set_special(10, "robe", 20, 7, remove=True)
        self.assertEqual(await self.roles.special_roles(10), {
            "banished": {30}, "statue": set(), "robe": {30},
        })
        self.assertEqual(await self.roles.special_roles(11), {
            "banished": set(), "statue": set(), "robe": set(),
        })
        self.assertIsNone(await self.roles.default_role(11))
        audit = await self.database.fetch_all("SELECT action FROM audit_log")
        self.assertEqual(len(audit), 6)

    async def test_reconcile_detects_offline_rejoin_and_new_join(self):
        await self.roles.set_default(10, 20, 7)
        await self.roles.set_restorable(10, 30, True, 7)
        await self.roles.observe(self.member(role_ids=(30,)))
        await self.roles.mark_initialized(10, self.old_join + timedelta(hours=1))
        returned = self.member(joined_at=self.old_join + timedelta(days=1))
        new = self.member(joined_at=self.old_join + timedelta(days=1))
        new.id = 2
        self.guild.members = [returned, new]
        cog = RolesCog(SimpleNamespace(guilds=[self.guild]), self.roles)
        await cog._reconcile(self.guild)
        self.assertEqual({role.id for role in returned.roles}, {10, 20, 30})
        self.assertEqual({role.id for role in new.roles}, {10, 20})

    async def test_first_scan_does_not_apply_default_to_existing_members(self):
        await self.roles.set_default(10, 20, 7)
        existing = self.member()
        self.guild.members = [existing]
        cog = RolesCog(SimpleNamespace(guilds=[self.guild]), self.roles)
        await cog._reconcile(self.guild)
        existing.add_roles.assert_not_awaited()
        self.assertIsNotNone(await self.roles.initialized_at(10))
        self.assertEqual((await self.roles.snapshot(10, 1))[2], set())

    async def test_restoration_state_is_persisted_across_service_recreation(self):
        await self.roles.set_restorable(10, 30, True, 7)
        await self.roles.observe(self.member(role_ids=(30,)))
        self.roles = RoleService(self.database, AuditService(self.database))
        returned = self.member(joined_at=self.old_join + timedelta(days=1))
        await self.roles.observe(returned, joining=True)
        self.assertIn(30, {role.id for role in returned.roles})

    async def test_administrator_checks_protect_every_role_command(self):
        cog = RolesCog(SimpleNamespace(), self.roles)
        context = SimpleNamespace(
            guild=self.guild,
            author=SimpleNamespace(guild_permissions=discord.Permissions.none()),
        )
        for command in cog.get_commands():
            with self.subTest(command=command.name):
                with self.assertRaises(commands.MissingPermissions):
                    for check in command.checks:
                        await check(context)
