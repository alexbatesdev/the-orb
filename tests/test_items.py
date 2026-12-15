import asyncio
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import aiosqlite

from wisest_wizard.config import WisdomSettings
from wisest_wizard.cogs.items import ItemsCog
from wisest_wizard.database import Database
from wisest_wizard.services.audit import AuditService
from wisest_wizard.services.cooldowns import PersistentCooldowns
from wisest_wizard.services.crafting import CraftingService, MissingIngredientsError
from wisest_wizard.services.items import ItemOperationError, ItemService
from wisest_wizard.services.scheduler import ScheduledEffects
from wisest_wizard.services.wisdom import WisdomRewardService, WisdomService


class ItemServiceTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.database = Database(Path(self.temp_dir.name) / "items.sqlite3")
        await self.database.open()
        await self.database.migrate()
        self.cooldowns = PersistentCooldowns(self.database)
        self.audit = AuditService(self.database)
        self.wisdom = WisdomService(
            self.database,
            WisdomSettings(
                reward_cooldown_seconds=60,
                reward_gain=0.5,
            ),
            self.cooldowns,
        )
        self.rewards = WisdomRewardService(self.wisdom)
        self.scheduler = ScheduledEffects(self.database)
        self.items = ItemService(
            self.database, self.cooldowns, self.audit, self.rewards
        )
        self.crafting = CraftingService(
            self.database, self.scheduler, self.rewards
        )

    async def asyncTearDown(self) -> None:
        await self.scheduler.close()
        await self.database.close()
        self.temp_dir.cleanup()

    async def quantity(self, guild_id: int, owner_id: int, item_id: str) -> int:
        row = await self.database.fetch_one(
            """
            SELECT quantity FROM inventory_stacks
            WHERE guild_id = ? AND owner_id = ? AND item_id = ?
            """,
            (str(guild_id), str(owner_id), item_id),
        )
        return 0 if row is None else row["quantity"]

    async def test_names_are_exact_and_inventory_is_guild_scoped(self) -> None:
        await self.items.spawn(1, 900, 10, "Moonpetal", 2)
        with self.assertRaisesRegex(ItemOperationError, "item_not_found"):
            await self.items.toss(1, 10, 10, "moonpetal")
        self.assertEqual(await self.quantity(1, 10, "moonpetal"), 2)
        self.assertEqual(await self.quantity(2, 10, "moonpetal"), 0)
        inventory = await self.items.list_inventory(1, 10)
        self.assertEqual([(entry.name, entry.quantity) for entry in inventory], [("Moonpetal", 2)])

    async def test_role_effect_is_guild_scoped_and_pending_is_atomic(self) -> None:
        await self.items.create_role_item(1, 900, "role_token", "Role Token", 42, True)
        definition = await self.database.fetch_one(
            "SELECT effect_json FROM item_definitions WHERE item_id = 'role_token'"
        )
        self.assertEqual(
            json.loads(definition["effect_json"]),
            {"kind": "role_grant", "role_ids": {"1": "42"}},
        )
        await self.items.spawn(1, 900, 10, "role_token")
        await self.items.spawn(2, 900, 10, "role_token")
        with self.assertRaisesRegex(ItemOperationError, "unsupported"):
            await self.items.use(2, 10, 10, "Role Token")
        self.assertEqual(await self.quantity(2, 10, "role_token"), 1)
        result = await self.items.use(1, 10, 10, "Role Token")
        self.assertTrue(result.consumed)
        self.assertIsNotNone(result.role_grant_id)
        self.assertEqual(await self.quantity(1, 10, "role_token"), 0)
        pending = await self.items.pending_role_grants(1, 10)
        self.assertEqual([(row["operation_id"], row["role_id"]) for row in pending],
                         [(result.role_grant_id, "42")])
        self.assertEqual(await self.items.pending_role_grants(2, 10), [])
        self.assertEqual(await self.items.pending_role_grants(1, 11), [])
        with self.assertRaisesRegex(ItemOperationError, "item_not_owned"):
            await self.items.use(1, 10, 10, "Role Token")
        self.assertEqual(len(await self.items.pending_role_grants(1, 10)), 1)

    async def test_reusable_role_item_requires_ownership_and_retains_inventory(self) -> None:
        await self.items.create_role_item(1, 900, "staff", "Magic Staff", 42, False)
        with self.assertRaisesRegex(ItemOperationError, "item_not_owned"):
            await self.items.use(1, 10, 10, "Magic Staff")
        await self.items.spawn(1, 900, 10, "staff")
        result = await self.items.use(1, 10, 10, "Magic Staff")
        self.assertFalse(result.consumed)
        self.assertEqual(await self.quantity(1, 10, "staff"), 1)
        self.assertEqual(len(await self.items.pending_role_grants(1, 10)), 1)

    async def test_role_grant_record_failure_rolls_back_consumption(self) -> None:
        await self.items.create_role_item(1, 900, "token", "Token", 42, True)
        await self.items.spawn(1, 900, 10, "token")
        async with self.database.transaction() as connection:
            await connection.execute(
                """CREATE TRIGGER reject_role_grant BEFORE INSERT ON item_role_grants
                   BEGIN SELECT RAISE(ABORT, 'test failure'); END"""
            )
        with self.assertRaises(sqlite3.IntegrityError):
            await self.items.use(1, 10, 10, "Token")
        self.assertEqual(await self.quantity(1, 10, "token"), 1)
        self.assertEqual(await self.items.pending_role_grants(1, 10), [])

    async def test_give_and_toss_are_atomic_and_ledgered(self) -> None:
        await self.items.spawn(1, 900, 10, "Clear Water", 5)
        result = await self.items.give(1, 10, 10, 20, "Clear Water", 2, now=100)
        self.assertEqual(result.quantity, 2)
        self.assertEqual(await self.quantity(1, 10, "clear_water"), 3)
        self.assertEqual(await self.quantity(1, 20, "clear_water"), 2)
        with self.assertRaisesRegex(ItemOperationError, "insufficient_quantity"):
            await self.items.give(1, 10, 10, 20, "Clear Water", 4, now=101)
        await self.items.toss(1, 20, 20, "Clear Water", 1, now=102)
        self.assertEqual(await self.quantity(1, 10, "clear_water"), 3)
        self.assertEqual(await self.quantity(1, 20, "clear_water"), 1)
        rows = await self.database.fetch_all(
            """
            SELECT operation, quantity FROM item_transactions
            WHERE operation IN ('give', 'toss') ORDER BY id
            """
        )
        self.assertEqual(
            [(row["operation"], row["quantity"]) for row in rows],
            [("give", 2), ("toss", 1)],
        )

    async def test_concurrent_transfers_cannot_overdraw_a_stack(self) -> None:
        await self.items.spawn(1, 900, 10, "Moonpetal", 5)
        results = await asyncio.gather(
            self.items.give(1, 10, 10, 20, "Moonpetal", 4),
            self.items.give(1, 10, 10, 30, "Moonpetal", 4),
            return_exceptions=True,
        )
        self.assertEqual(sum(not isinstance(result, Exception) for result in results), 1)
        self.assertEqual(await self.quantity(1, 10, "moonpetal"), 1)
        recipient_quantities = [
            await self.quantity(1, user_id, "moonpetal") for user_id in (20, 30)
        ]
        self.assertEqual(sum(recipient_quantities), 4)

    async def test_item_use_does_not_grant_wisdom_and_rolls_back_on_error(self) -> None:
        await self.items.spawn(1, 900, 10, "Orb", 1)
        await self.database.connection.execute(
            """
            CREATE TRIGGER fail_item_transaction BEFORE INSERT ON item_transactions
            WHEN NEW.operation = 'use'
            BEGIN SELECT RAISE(ABORT, 'ledger failure'); END
            """
        )
        with self.assertRaises(aiosqlite.IntegrityError):
            await self.items.use(1, 10, 10, "Orb", now=100)
        await self.database.connection.execute("DROP TRIGGER fail_item_transaction")
        self.assertEqual(await self.quantity(1, 10, "orb"), 1)
        self.assertEqual(await self.wisdom.get_value(1, 10, now=100), 0)
        self.assertEqual(
            (
                await self.database.fetch_one(
                    "SELECT COUNT(*) AS count FROM cooldowns WHERE cooldown_key = 'wisdom.reward.item_used'"
                )
            )["count"],
            0,
        )
        result = await self.items.use(1, 10, 10, "Orb", now=100)
        self.assertTrue(result.message)
        self.assertIsNone(result.wisdom)
        self.assertEqual(await self.quantity(1, 10, "orb"), 0)
        self.assertEqual(await self.wisdom.get_value(1, 10, now=100), 0)
        self.assertEqual(await self.database.fetch_all("SELECT * FROM wisdom_ledger"), [])

    async def test_wisdom_draught_effect_applies_on_every_use(self) -> None:
        await self.items.spawn(1, 900, 10, "Orb")
        await self.items.spawn(1, 900, 10, "Wisdom Draught", 2)
        await self.items.use(1, 10, 10, "Orb", now=100)
        first = await self.items.use(1, 10, 10, "Wisdom Draught", now=101)
        second = await self.items.use(1, 10, 10, "Wisdom Draught", now=102)
        self.assertEqual(first.wisdom.amount, 0.5)
        self.assertEqual(second.wisdom.amount, 0.5)
        self.assertEqual(await self.quantity(1, 10, "wisdom_draught"), 0)
        self.assertEqual(await self.wisdom.get_value(1, 10, now=102), 1.0)
        ledger = await self.database.fetch_all(
            "SELECT event_type, amount FROM wisdom_ledger ORDER BY id"
        )
        self.assertEqual(
            [(row["event_type"], row["amount"]) for row in ledger],
            [("item_wisdom_effect", 0.5), ("item_wisdom_effect", 0.5)],
        )

    async def test_wisdom_draught_has_no_extra_item_reward(self) -> None:
        await self.items.spawn(1, 900, 10, "Wisdom Draught")
        result = await self.items.use(1, 10, 10, "Wisdom Draught", now=100)
        self.assertTrue(result.wisdom.granted)
        self.assertEqual(result.wisdom.amount, 0.5)
        self.assertEqual(await self.wisdom.get_value(1, 10, now=100), 0.5)

    async def test_message_cooldown_does_not_limit_draught_or_vice_versa(self) -> None:
        await self.items.spawn(1, 900, 10, "Wisdom Draught")
        with patch("wisest_wizard.services.wisdom.raw_score", return_value=100):
            message = await self.wisdom.process_message(1, 10, "text", now=100)
            draught = await self.items.use(1, 10, 10, "Wisdom Draught", now=100)
            limited = await self.wisdom.process_message(1, 10, "text", now=100)
            next_message = await self.wisdom.process_message(1, 10, "text", now=101)
        self.assertTrue(message.earned)
        self.assertTrue(draught.wisdom.granted)
        self.assertFalse(limited.earned)
        self.assertTrue(next_message.earned)

    async def test_wisdom_effect_failure_rolls_back_item_and_effect(self) -> None:
        await self.items.spawn(1, 900, 10, "Wisdom Draught")
        await self.database.connection.execute(
            """
            CREATE TRIGGER fail_effect_ledger BEFORE INSERT ON wisdom_ledger
            WHEN NEW.event_type = 'item_wisdom_effect'
            BEGIN SELECT RAISE(ABORT, 'effect ledger failure'); END
            """
        )
        with self.assertRaises(aiosqlite.IntegrityError):
            await self.items.use(1, 10, 10, "Wisdom Draught", now=100)
        self.assertEqual(await self.quantity(1, 10, "wisdom_draught"), 1)
        self.assertEqual(await self.wisdom.get_value(1, 10, now=100), 0)
        self.assertIsNone(await self.database.fetch_one(
            "SELECT 1 FROM cooldowns WHERE cooldown_key = 'wisdom.reward.item_used'"
        ))

    async def test_unsupported_items_are_not_consumed(self) -> None:
        await self.items.spawn(1, 900, 10, "Basic Spell Tome")
        with self.assertRaisesRegex(ItemOperationError, "unsupported"):
            await self.items.use(1, 10, 10, "Basic Spell Tome")
        self.assertEqual(await self.quantity(1, 10, "spell_tome"), 1)

    async def test_non_consuming_use_preserves_item_and_logs_action(self) -> None:
        await self.items.spawn(1, 900, 10, "Orb")
        await self.database.connection.execute(
            "UPDATE item_definitions SET consume_on_use = 0 WHERE item_id = 'orb'"
        )
        result = await self.items.use(1, 10, 10, "Orb", now=100)
        self.assertFalse(result.consumed)
        self.assertEqual(await self.quantity(1, 10, "orb"), 1)
        row = await self.database.fetch_one(
            """
            SELECT details_json FROM item_transactions
            WHERE operation = 'use' AND item_id = 'orb'
            """
        )
        self.assertEqual(json.loads(row["details_json"])["consumed"], False)

    async def test_item_cooldown_rejects_reuse_without_consuming_another_item(self) -> None:
        await self.items.spawn(1, 900, 10, "Orb", 2)
        await self.database.connection.execute(
            "UPDATE item_definitions SET cooldown_seconds = 30 WHERE item_id = 'orb'"
        )
        await self.items.use(1, 10, 10, "Orb", now=100)
        with self.assertRaisesRegex(ItemOperationError, "item_cooldown"):
            await self.items.use(1, 10, 10, "Orb", now=110)
        self.assertEqual(await self.quantity(1, 10, "orb"), 1)
        result = await self.items.use(1, 10, 10, "Orb", now=131)
        self.assertTrue(result.message)
        self.assertEqual(await self.quantity(1, 10, "orb"), 0)

    async def test_draught_use_cooldown_blocks_effect_and_is_user_guild_item_scoped(self) -> None:
        await self.items.spawn(1, 900, 10, "Wisdom Draught", 2)
        await self.items.spawn(1, 900, 10, "Orb")
        await self.items.spawn(1, 900, 11, "Wisdom Draught")
        await self.items.spawn(2, 900, 10, "Wisdom Draught")
        await self.database.connection.execute(
            "UPDATE item_definitions SET cooldown_seconds = 30 WHERE item_id = 'wisdom_draught'"
        )
        await self.items.use(1, 10, 10, "Wisdom Draught", now=100)
        with self.assertRaisesRegex(ItemOperationError, "item_cooldown"):
            await self.items.use(1, 10, 10, "Wisdom Draught", now=110)
        self.assertEqual(await self.quantity(1, 10, "wisdom_draught"), 1)
        self.assertEqual(await self.wisdom.get_value(1, 10, now=110), 0.5)
        await self.items.use(1, 10, 10, "Orb", now=110)
        await self.items.use(1, 11, 11, "Wisdom Draught", now=110)
        await self.items.use(2, 10, 10, "Wisdom Draught", now=110)
        await self.items.use(1, 10, 10, "Wisdom Draught", now=130)
        self.assertEqual(await self.wisdom.get_value(1, 10, now=130), 1.0)
        self.assertEqual(await self.quantity(1, 10, "wisdom_draught"), 0)

    async def test_discord_send_failure_does_not_restore_a_committed_use(self) -> None:
        await self.items.spawn(1, 900, 10, "Orb")
        context = SimpleNamespace(
            guild=SimpleNamespace(id=1),
            author=SimpleNamespace(id=10),
            send=AsyncMock(side_effect=RuntimeError("discord send failed")),
        )
        command = ItemsCog.__dict__["use"]
        with self.assertRaisesRegex(RuntimeError, "discord send failed"):
            await command.callback(
                SimpleNamespace(items=self.items), context, item_name="Orb"
            )
        self.assertEqual(await self.quantity(1, 10, "orb"), 0)
        self.assertEqual(await self.wisdom.get_value(1, 10, now=100), 0)

    async def test_admin_inventory_change_and_audit_roll_back_together(self) -> None:
        await self.database.connection.execute(
            """
            CREATE TRIGGER fail_item_audit BEFORE INSERT ON audit_log
            WHEN NEW.action = 'item.spawn'
            BEGIN SELECT RAISE(ABORT, 'audit failure'); END
            """
        )
        with self.assertRaises(sqlite3.IntegrityError):
            await self.items.spawn(1, 900, 10, "Moonpetal", 3)
        await self.database.connection.execute("DROP TRIGGER fail_item_audit")
        self.assertEqual(await self.quantity(1, 10, "moonpetal"), 0)
        self.assertEqual(
            (
                await self.database.fetch_one(
                    "SELECT COUNT(*) AS count FROM item_transactions WHERE operation = 'admin_spawn'"
                )
            )["count"],
            0,
        )
        self.assertEqual(
            (
                await self.database.fetch_one(
                    "SELECT COUNT(*) AS count FROM audit_log WHERE action = 'item.spawn'"
                )
            )["count"],
            0,
        )

    async def test_unique_instance_names_cannot_repeat_in_a_guild(self) -> None:
        await self.database.connection.execute(
            """
            INSERT INTO item_definitions (
                item_id, name, description, category, stackable, effect_json, value
            ) VALUES (
                'projection_stone', 'Projection Stone', 'A named stone.',
                'other', 0, '{"kind":"unsupported","reason":"phase3"}', 10
            )
            """
        )
        await self.items.spawn(
            1, 900, 10, "projection_stone", instance_name="Moonlit Garden"
        )
        with self.assertRaisesRegex(ItemOperationError, "unique_name_exists"):
            await self.items.spawn(
                1, 900, 20, "projection_stone", instance_name="Moonlit Garden"
            )
        entry = (await self.items.list_inventory(1, 10))[0]
        self.assertEqual(entry.instance_name, "Moonlit Garden")
        self.assertEqual(entry.quantity, 1)

    async def test_unique_instances_keep_independent_persistent_state(self) -> None:
        await self.database.connection.execute(
            """
            INSERT INTO item_definitions (
                item_id, name, description, category, stackable, effect_json, value
            ) VALUES (
                'projection_stone', 'Projection Stone', 'A named stone.',
                'other', 0, '{"kind":"unsupported","reason":"phase3"}', 10
            )
            """
        )
        await self.items.spawn(
            1, 900, 10, "projection_stone", instance_name="First Stone"
        )
        await self.items.spawn(
            1, 900, 20, "projection_stone", instance_name="Second Stone"
        )
        await self.items.set_instance_state(
            1, 10, 10, "First Stone", {"text": "first"}, now=100
        )
        await self.items.set_instance_state(
            1, 20, 20, "Second Stone", {"text": "second"}, now=101
        )
        self.assertEqual(
            await self.items.get_instance_state(1, 10, "First Stone"),
            {"text": "first"},
        )
        self.assertEqual(
            await self.items.get_instance_state(1, 20, "Second Stone"),
            {"text": "second"},
        )
        with self.assertRaisesRegex(ItemOperationError, "invalid_instance_state"):
            await self.items.set_instance_state(
                1, 10, 10, "First Stone", {"value": object()}
            )
        with self.assertRaisesRegex(ItemOperationError, "instance_state_too_large"):
            await self.items.set_instance_state(
                1, 10, 10, "First Stone", {"text": "x" * 16385}
            )
        self.assertEqual(
            await self.items.get_instance_state(1, 10, "First Stone"),
            {"text": "first"},
        )
        self.assertEqual(
            (
                await self.database.fetch_one(
                    """
                    SELECT COUNT(*) AS count FROM item_transactions
                    WHERE operation = 'instance_update'
                    """
                )
            )["count"],
            2,
        )

    async def test_malformed_effect_configuration_fails_without_consuming_item(self) -> None:
        await self.items.spawn(1, 900, 10, "Orb")
        await self.database.connection.execute(
            "UPDATE item_definitions SET effect_json = ? WHERE item_id = 'orb'",
            (json.dumps({"kind": "execute", "code": "arbitrary"}),),
        )
        with self.assertRaisesRegex(ItemOperationError, "invalid_effect_configuration"):
            await self.items.use(1, 10, 10, "Orb")
        self.assertEqual(await self.quantity(1, 10, "orb"), 1)


class CraftingServiceTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.database = Database(Path(self.temp_dir.name) / "crafting.sqlite3")
        await self.database.open()
        await self.database.migrate()
        self.cooldowns = PersistentCooldowns(self.database)
        self.audit = AuditService(self.database)
        self.wisdom = WisdomService(
            self.database,
            WisdomSettings(
                reward_cooldown_seconds=60,
                reward_gain=0.5,
            ),
            self.cooldowns,
        )
        self.rewards = WisdomRewardService(self.wisdom)
        self.scheduler = ScheduledEffects(self.database)
        self.items = ItemService(
            self.database, self.cooldowns, self.audit, self.rewards
        )
        self.crafting = CraftingService(
            self.database, self.scheduler, self.rewards
        )

    async def asyncTearDown(self) -> None:
        await self.scheduler.close()
        await self.database.close()
        self.temp_dir.cleanup()

    async def quantity(self, owner_id: int, item_id: str) -> int:
        row = await self.database.fetch_one(
            """
            SELECT quantity FROM inventory_stacks
            WHERE guild_id = '1' AND owner_id = ? AND item_id = ?
            """,
            (str(owner_id), item_id),
        )
        return 0 if row is None else row["quantity"]

    async def test_immediate_crafting_consumes_and_produces_atomically(self) -> None:
        await self.items.spawn(1, 900, 10, "Clear Water", 2)
        await self.items.spawn(1, 900, 10, "Moonpetal", 2)
        result = await self.crafting.craft(1, 10, 10, "Fortune Draught", now=100)
        self.assertIsNone(result.job_id)
        self.assertEqual(result.outputs, ("Fortune Draught",))
        self.assertEqual(await self.quantity(10, "clear_water"), 1)
        self.assertEqual(await self.quantity(10, "moonpetal"), 1)
        self.assertEqual(await self.quantity(10, "fortune_draught"), 1)
        self.assertTrue(result.wisdom.granted)
        ledger = await self.database.fetch_all(
            """
            SELECT operation, item_id, quantity FROM item_transactions
            WHERE operation = 'craft' ORDER BY id
            """
        )
        self.assertEqual(
            [(row["item_id"], row["quantity"]) for row in ledger],
            [("clear_water", 1), ("moonpetal", 1), ("fortune_draught", 1)],
        )

    async def test_missing_ingredients_leave_all_items_unchanged(self) -> None:
        await self.items.spawn(1, 900, 10, "Clear Water")
        with self.assertRaises(MissingIngredientsError) as raised:
            await self.crafting.craft(1, 10, 10, "Fortune Draught", now=100)
        self.assertEqual(
            [(item.name, item.missing) for item in raised.exception.ingredients],
            [("Moonpetal", 1)],
        )
        self.assertEqual(await self.quantity(10, "clear_water"), 1)
        self.assertEqual(await self.quantity(10, "fortune_draught"), 0)
        self.assertEqual(await self.wisdom.get_value(1, 10, now=100), 0)

    async def test_crafting_reports_all_deficits_for_batched_timed_recipe(self) -> None:
        await self.items.spawn(1, 900, 10, "Clear Water", 4)
        await self.items.spawn(1, 900, 10, "Moonpetal", 6)
        with self.assertRaises(MissingIngredientsError) as raised:
            await self.crafting.craft(1, 10, 10, "Wisdom Draught", 999, now=100)
        self.assertEqual(
            [(item.name, item.missing) for item in raised.exception.ingredients],
            [("Clear Water", 995), ("Moonpetal", 1992)],
        )
        self.assertEqual(await self.quantity(10, "clear_water"), 4)
        self.assertEqual(await self.quantity(10, "moonpetal"), 6)
        self.assertEqual(await self.crafting.list_jobs(1, 10), [])

    async def test_one_timed_craft_per_member_without_consuming_on_rejection(self) -> None:
        await self.items.spawn(1, 900, 10, "Clear Water", 4)
        await self.items.spawn(1, 900, 10, "Moonpetal", 8)
        first = await self.crafting.craft(1, 10, 10, "Wisdom Draught", 2, now=100)
        with self.assertRaisesRegex(ItemOperationError, "crafting_capacity"):
            await self.crafting.craft(1, 10, 10, "Wisdom Draught", now=101)
        self.assertEqual(await self.quantity(10, "clear_water"), 2)
        self.assertEqual(await self.quantity(10, "moonpetal"), 4)
        await self.crafting.craft(1, 10, 10, "Fortune Draught", now=102)
        self.assertTrue(await self.crafting.complete_job(first.job_id, now=160))
        await self.crafting.craft(1, 10, 10, "Wisdom Draught", now=161)

    async def test_concurrent_timed_crafts_have_one_winner(self) -> None:
        await self.items.spawn(1, 900, 10, "Clear Water", 2)
        await self.items.spawn(1, 900, 10, "Moonpetal", 4)
        results = await asyncio.gather(
            self.crafting.craft(1, 10, 10, "Wisdom Draught", now=100),
            self.crafting.craft(1, 10, 10, "Wisdom Draught", now=100),
            return_exceptions=True,
        )
        self.assertEqual(sum(isinstance(result, ItemOperationError) for result in results), 1)
        self.assertEqual(await self.quantity(10, "clear_water"), 1)
        self.assertEqual(await self.quantity(10, "moonpetal"), 2)
        self.assertEqual(len(await self.crafting.list_jobs(1, 10)), 1)

    async def test_crafting_slots_are_guild_and_owner_scoped(self) -> None:
        for guild, owner in ((1, 10), (1, 20), (2, 10)):
            await self.items.spawn(guild, 900, owner, "Clear Water")
            await self.items.spawn(guild, 900, owner, "Moonpetal", 2)
            await self.crafting.craft(guild, owner, owner, "Wisdom Draught", now=100)

    async def test_active_craft_still_occupies_slot_after_database_reopen(self) -> None:
        await self.items.spawn(1, 900, 10, "Clear Water", 2)
        await self.items.spawn(1, 900, 10, "Moonpetal", 4)
        await self.crafting.craft(1, 10, 10, "Wisdom Draught", now=100)
        await self.database.close()
        await self.database.open()
        with self.assertRaisesRegex(ItemOperationError, "crafting_capacity"):
            await self.crafting.craft(1, 10, 10, "Wisdom Draught", now=101)
        self.assertEqual(await self.quantity(10, "clear_water"), 1)

    async def test_craft_status_shows_adjusted_due_time_after_downtime(self) -> None:
        await self.items.spawn(1, 900, 10, "Clear Water")
        await self.items.spawn(1, 900, 10, "Moonpetal", 2)
        await self.crafting.craft(1, 10, 10, "Wisdom Draught", now=100)
        await self.database.connection.execute(
            "INSERT INTO scheduler_runtime VALUES (1, 110, 110)"
        )
        await self.scheduler.pause_for_downtime(now=210)
        job = (await self.crafting.list_jobs(1, 10))[0]
        self.assertEqual(job.completes_at, 260)

    async def test_capacity_extension_can_allow_multiple_crafts(self) -> None:
        await self.items.spawn(1, 900, 10, "Clear Water", 3)
        await self.items.spawn(1, 900, 10, "Moonpetal", 6)
        with patch.object(
            self.crafting, "_crafting_capacity_in_transaction",
            new_callable=AsyncMock, return_value=2,
        ) as capacity:
            await self.crafting.craft(1, 10, 10, "Wisdom Draught", now=100)
            await self.crafting.craft(1, 10, 10, "Wisdom Draught", now=101)
            with self.assertRaisesRegex(ItemOperationError, "crafting_capacity"):
                await self.crafting.craft(1, 10, 10, "Wisdom Draught", now=102)
            self.assertEqual(capacity.await_count, 3)
        self.assertEqual(await self.quantity(10, "clear_water"), 1)

    async def test_failed_or_cancelled_scheduled_crafts_do_not_occupy_slots(self) -> None:
        await self.items.spawn(1, 900, 10, "Clear Water", 3)
        await self.items.spawn(1, 900, 10, "Moonpetal", 6)
        first = await self.crafting.craft(1, 10, 10, "Wisdom Draught", now=100)
        await self.database.connection.execute(
            "UPDATE scheduled_effects SET status = 'failed' WHERE id = ?",
            (f"craft-{first.job_id}",),
        )
        second = await self.crafting.craft(1, 10, 10, "Wisdom Draught", now=101)
        await self.scheduler.cancel(f"craft-{second.job_id}", now=102)
        await self.crafting.craft(1, 10, 10, "Wisdom Draught", now=103)

    async def test_timed_crafting_survives_retry_and_completes_only_once(self) -> None:
        await self.items.spawn(1, 900, 10, "Clear Water", 2)
        await self.items.spawn(1, 900, 10, "Moonpetal", 4)
        result = await self.crafting.craft(
            1, 10, 10, "Wisdom Draught", 2, now=100
        )
        self.assertEqual(result.completes_at, 160)
        self.assertEqual(await self.quantity(10, "clear_water"), 0)
        self.assertEqual(await self.quantity(10, "moonpetal"), 0)
        jobs = await self.crafting.list_jobs(1, 10)
        self.assertEqual([(job.status, job.quantity) for job in jobs], [("pending", 2)])
        with self.assertRaisesRegex(ItemOperationError, "crafting_not_ready"):
            await self.crafting.complete_job(result.job_id, now=159)
        self.assertEqual(await self.quantity(10, "wisdom_draught"), 0)
        self.assertTrue(await self.crafting.complete_job(result.job_id, now=160))
        self.assertFalse(await self.crafting.complete_job(result.job_id, now=161))
        self.assertEqual(await self.quantity(10, "wisdom_draught"), 2)
        self.assertEqual(await self.wisdom.get_value(1, 10, now=160), 0.5)
        self.assertEqual(
            (
                await self.database.fetch_one(
                    "SELECT COUNT(*) AS count FROM wisdom_ledger WHERE event_type = 'item_crafted'"
                )
            )["count"],
            1,
        )

    async def test_schedule_creation_failure_rolls_back_ingredient_consumption(self) -> None:
        await self.items.spawn(1, 900, 10, "Clear Water")
        await self.items.spawn(1, 900, 10, "Moonpetal", 2)
        await self.database.connection.execute(
            """
            CREATE TRIGGER fail_scheduling BEFORE INSERT ON scheduled_effects
            WHEN NEW.effect_type = 'crafting.complete'
            BEGIN SELECT RAISE(ABORT, 'scheduler failure'); END
            """
        )
        with self.assertRaises(sqlite3.IntegrityError):
            await self.crafting.craft(1, 10, 10, "Wisdom Draught", now=100)
        await self.database.connection.execute("DROP TRIGGER fail_scheduling")
        self.assertEqual(await self.quantity(10, "clear_water"), 1)
        self.assertEqual(await self.quantity(10, "moonpetal"), 2)
        self.assertEqual(
            (
                await self.database.fetch_one(
                    "SELECT COUNT(*) AS count FROM crafting_jobs"
                )
            )["count"],
            0,
        )

    async def test_unique_recipe_output_requires_and_enforces_a_unique_name(self) -> None:
        await self.database.connection.execute(
            """
            INSERT INTO item_definitions (
                item_id, name, description, category, stackable, effect_json, value
            ) VALUES (
                'named_stone', 'Named Stone', 'A unique crafted item.',
                'other', 0, '{"kind":"unsupported","reason":"phase3"}', 10
            )
            """
        )
        await self.database.connection.execute(
            """
            INSERT INTO item_recipes (
                recipe_id, name, description, duration_seconds
            ) VALUES ('named_stone', 'Name a Stone', 'Craft one named stone.', 0)
            """
        )
        await self.database.connection.execute(
            "INSERT INTO recipe_ingredients VALUES ('named_stone', 'clear_water', 1)"
        )
        await self.database.connection.execute(
            "INSERT INTO recipe_outputs VALUES ('named_stone', 'named_stone', 1, NULL)"
        )
        await self.items.spawn(1, 900, 10, "Clear Water", 2)
        with self.assertRaisesRegex(ItemOperationError, "instance_name_required"):
            await self.crafting.craft(1, 10, 10, "Name a Stone", now=100)
        result = await self.crafting.craft(
            1,
            10,
            10,
            "Name a Stone",
            instance_name="Moonlit Garden",
            now=100,
        )
        self.assertEqual(result.outputs, ("Moonlit Garden",))
        with self.assertRaisesRegex(ItemOperationError, "unique_name_exists"):
            await self.crafting.craft(
                1,
                10,
                10,
                "Name a Stone",
                instance_name="Moonlit Garden",
                now=101,
            )
        self.assertEqual(await self.quantity(10, "clear_water"), 1)
        self.assertEqual(
            (
                await self.database.fetch_one(
                    """
                    SELECT COUNT(*) AS count FROM item_instances
                    WHERE guild_id = '1' AND instance_name = 'Moonlit Garden'
                    """
                )
            )["count"],
            1,
        )

    async def test_scheduler_pauses_remaining_time_during_downtime(self) -> None:
        async def handler(effect) -> None:
            return None

        self.scheduler.register("test.pause", handler)
        effect_id = await self.scheduler.schedule(
            "test.pause", {}, due_at=200, now=100
        )
        await self.database.connection.execute(
            """
            INSERT INTO scheduler_runtime (singleton_id, last_seen_at, stopped_at)
            VALUES (1, 110, 120)
            """
        )
        self.assertEqual(await self.scheduler.pause_for_downtime(now=150), 30)
        row = await self.database.fetch_one(
            "SELECT due_at FROM scheduled_effects WHERE id = ?", (effect_id,)
        )
        self.assertEqual(row["due_at"], 230)
        self.assertEqual(await self.scheduler.pause_for_downtime(now=150), 0)
