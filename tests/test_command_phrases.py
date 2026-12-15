import asyncio
import unittest
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import discord
from discord.ext import commands

from wisest_wizard.app import WizardBot
from wisest_wizard.cogs.items import _inventory_pages
from wisest_wizard.config import Settings
from wisest_wizard.database import Database, DatabaseError
from wisest_wizard.duration import format_duration
from wisest_wizard.i18n import translate
from wisest_wizard.services.items import InventoryEntry, ItemCategory
from wisest_wizard.services.roles import RoleResult

_DEFAULT_GUILD = object()


def member(
    user_id: int, name: str, display_name: str | None = None, *, bot: bool = False
) -> SimpleNamespace:
    return SimpleNamespace(
        id=user_id,
        mention=f"<@{user_id}>",
        name=name,
        display_name=display_name or name,
        bot=bot,
        colour=discord.Colour(0x123456),
        display_avatar=SimpleNamespace(url="https://example.com/avatar.png"),
        guild_permissions=SimpleNamespace(administrator=False),
    )


class CommandPhraseTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.database = Database(Path(":memory:"))
        self.bot = WizardBot(Settings("test-token", Path(":memory:"), None), self.database)
        await self.bot._async_setup_hook()
        await self.bot.setup_hook()
        self.bot._connection.user = SimpleNamespace(id=999, bot=True)
        self.author = member(1, "Giver")
        self.alex = member(2, "AlexBates", "The Wizard")
        self.sasha = member(3, "Sasha")
        self.bot_member = member(4, "HelperBot", bot=True)
        self.wizard = member(999, "WizardBot", "Wizard", bot=True)
        self.guild = SimpleNamespace(
            id=10,
            me=self.wizard,
            chunked=True,
            members=[self.author, self.alex, self.sasha, self.bot_member, self.wizard],
            chunk=AsyncMock(),
        )
        self.guild.get_member = lambda member_id: next(
            (entry for entry in self.guild.members if entry.id == member_id), None
        )
        self.send = AsyncMock()
        self.channel = SimpleNamespace(send=AsyncMock())
        self.send_patch = patch.object(commands.Context, "send", self.send)
        self.send_patch.start()

    async def asyncTearDown(self) -> None:
        self.send_patch.stop()
        await self.bot.close()

    async def invoke(self, content: str, *, guild: object = _DEFAULT_GUILD) -> None:
        message = SimpleNamespace(
            content=content,
            author=self.author,
            guild=self.guild if guild is _DEFAULT_GUILD else guild,
            channel=self.channel,
            created_at=datetime.now(timezone.utc),
            edited_at=None,
            attachments=[],
            _state=self.bot._connection,
        )
        context = await self.bot.get_context(message)
        await self.bot.invoke(context)
        await asyncio.sleep(0)

    async def test_check_wisdom_and_existing_commands_use_real_parser(self) -> None:
        await self.invoke("i cast check wisdom")
        self.send.assert_awaited_with(translate("wisdom.check.value", value=0))
        await self.invoke("I CAST CHECK WISDOM")
        self.send.assert_awaited_with(translate("wisdom.check.value", value=0))
        await self.invoke("i cast hello")
        self.send.assert_awaited_with(translate("core.hello", name="Giver"))
        await self.invoke("cast check wisdom")
        self.send.assert_awaited_with(translate("wisdom.check.value", value=0))

    async def test_wisdom_aliases_use_same_value_and_support_both_prefixes(self) -> None:
        with patch.object(self.bot.wisdom, "get_value", new_callable=AsyncMock) as get_value:
            get_value.return_value = 12.3456
            for content in (
                "i cast check wisdom",
                "i cast check wis",
                "cast check wis",
                "I CAST CHECK WIS",
            ):
                with self.subTest(content=content):
                    self.send.reset_mock()
                    await self.invoke(content)
                    self.send.assert_awaited_once_with(translate("wisdom.check.value", value=12.3456))
                    get_value.assert_awaited_with(10, 1)

    async def test_wisdom_aliases_reject_dms(self) -> None:
        for content in ("i cast check wisdom", "i cast check wis"):
            with self.subTest(content=content):
                self.send.reset_mock()
                await self.invoke(content, guild=None)
                self.send.assert_awaited_once_with(translate("wisdom.check.server_only"))

    async def test_wisdom_aliases_are_in_command_help(self) -> None:
        for content in ("i cast help check wisdom", "i cast help check wis"):
            with self.subTest(content=content):
                self.channel.send.reset_mock()
                await self.invoke(content)
                self.assertIn("check wis", self.channel.send.await_args.args[0])

    async def test_check_help_lists_checks_from_modules(self) -> None:
        await self.invoke("i cast help check")
        page = self.channel.send.await_args.args[0]
        self.assertIn(translate("help.commands_heading"), page)
        self.assertIn("`wisdom`", page)
        self.assertIn("`inventory`", page)
        self.assertIn("`crafting`", page)

    async def test_inventory_embed_shows_member_and_empty_inventory(self) -> None:
        self.author.display_name = "The Wizard"
        self.author.colour = discord.Colour.default()
        await self.invoke("i cast check inventory")
        self.send.assert_awaited_once()
        self.assertEqual(
            self.send.await_args.kwargs["allowed_mentions"].to_dict(),
            discord.AllowedMentions.none().to_dict(),
        )
        embed = self.send.await_args.kwargs["embed"]
        self.assertEqual(embed.author.name, translate("items.inventory.title", name="The Wizard"))
        self.assertEqual(embed.author.icon_url, "https://example.com/avatar.png")
        self.assertEqual(embed.colour, discord.Colour.default())
        self.assertEqual(embed.fields[0].name, translate("items.inventory.heading"))
        self.assertEqual(embed.fields[0].value, translate("items.inventory.empty"))
        self.assertEqual(embed.footer.text, translate("items.inventory.page", page=1, total=1))
        self.assertIsNotNone(embed.timestamp)

    async def test_inventory_embed_preserves_emoji_and_paginates(self) -> None:
        entries = [
            InventoryEntry("orb", "🔮 Orb", "", ItemCategory.OTHER, 2),
            InventoryEntry("unique", "Staff", "", ItemCategory.EQUIPMENT, 1, "✨ My Staff"),
        ]
        entries.extend(
            InventoryEntry(str(index), f"Item {index:03d} " + "a" * 50, "", ItemCategory.OTHER, 1)
            for index in range(40)
        )
        with patch.object(self.bot.items, "list_inventory", new_callable=AsyncMock, return_value=entries):
            await self.invoke("i cast check inventory")
        embeds = [call.kwargs["embed"] for call in self.send.await_args_list]
        self.assertGreater(len(embeds), 1)
        self.assertIn("\n".join((
            translate("items.inventory.stack_entry", name="🔮 Orb", quantity=2),
            translate("items.inventory.instance_entry", name="✨ My Staff"),
        )), embeds[0].fields[0].value)
        for index, embed in enumerate(embeds, start=1):
            self.assertEqual(embed.colour, discord.Colour(0x123456))
            self.assertEqual(embed.footer.text, translate("items.inventory.page", page=index, total=len(embeds)))
            self.assertLessEqual(len(embed.fields[0].value), 1024)
        self.assertEqual("\n".join(embed.fields[0].value for embed in embeds), "\n".join(
            [translate("items.inventory.stack_entry", name="🔮 Orb", quantity=2),
             translate("items.inventory.instance_entry", name="✨ My Staff")]
            + [translate("items.inventory.stack_entry", name=f"Item {index:03d} " + "a" * 50, quantity=1) for index in range(40)]
        ))

    def test_inventory_pages_preserve_names_longer_than_a_field(self) -> None:
        name = "🔮" * 1300
        entry = InventoryEntry("long", name, "", ItemCategory.OTHER, 3)
        pages = _inventory_pages([entry])
        self.assertTrue(all(0 < len(page.encode("utf-16-le")) // 2 <= 1024 for page in pages))
        self.assertEqual("".join(pages), translate("items.inventory.stack_entry", name=name, quantity=3))

    async def test_crafting_status_and_one_active_craft_limit(self) -> None:
        await self.invoke("i cast check crafting")
        self.send.assert_awaited_with(translate("items.crafting.jobs_empty"))
        await self.bot.items.spawn(10, 999, 1, "Clear Water", 2)
        await self.bot.items.spawn(10, 999, 1, "Moonpetal", 4)
        await self.invoke("i cast craft Wisdom Draught")
        job = (await self.bot.crafting.list_jobs(10, 1))[0]
        with patch("wisest_wizard.cogs.items.time.time", return_value=job.completes_at - 30):
            await self.invoke("i cast check crafting")
        self.assertEqual(self.send.await_args.args[0], translate(
            "items.crafting.job_entry_pending",
            recipe="Wisdom Draught", quantity=1,
            status=translate("items.crafting.status.pending"), duration=format_duration(30),
        ))
        await self.invoke("i cast craft Wisdom Draught")
        self.send.assert_awaited_with(
            translate("items.errors.crafting_capacity")
        )
        job = (await self.bot.crafting.list_jobs(10, 1))[0]
        await self.bot.crafting.complete_job(job.job_id, now=job.completes_at)
        await self.invoke("i cast check crafting")
        self.send.assert_awaited_with(translate("items.crafting.jobs_empty"))

    async def test_crafting_shows_all_missing_ingredient_quantities(self) -> None:
        await self.bot.items.spawn(10, 999, 1, "Clear Water", 4)
        await self.bot.items.spawn(10, 999, 1, "Moonpetal", 6)
        await self.invoke("i cast craft Fortune Draught 999")
        self.assertEqual(
            self.send.await_args.args[0],
            "\n".join((
                translate("items.crafting.missing_ingredients"),
                translate("items.crafting.missing_ingredient_entry", name="Clear Water", quantity=995),
                translate("items.crafting.missing_ingredient_entry", name="Moonpetal", quantity=993),
            )),
        )
        inventory = await self.bot.items.list_inventory(10, 1)
        self.assertEqual(
            [(entry.name, entry.quantity) for entry in inventory],
            [("Clear Water", 4), ("Moonpetal", 6)],
        )

    async def test_check_crafting_surfaces_failed_crafts(self) -> None:
        await self.bot.items.spawn(10, 999, 1, "Clear Water")
        await self.bot.items.spawn(10, 999, 1, "Moonpetal", 2)
        result = await self.bot.crafting.craft(10, 1, 1, "Wisdom Draught")
        await self.database.connection.execute(
            "UPDATE scheduled_effects SET status = 'failed' WHERE id = ?",
            (f"craft-{result.job_id}",),
        )
        await self.invoke("i cast check crafting")
        messages = [call.args[0] for call in self.send.await_args_list]
        self.assertIn(translate("items.crafting.jobs_empty"), messages)
        self.assertIn(translate(
            "items.crafting.job_entry_finished", recipe="Wisdom Draught", quantity=1,
            status=translate("items.crafting.status.failed"),
        ), messages)

    async def test_item_commands_use_real_parser_and_exact_case_sensitive_names(self) -> None:
        await self.bot.items.spawn(10, 999, 1, "Orb", 2)
        await self.invoke("i cast check inventory")
        embed = self.send.await_args.kwargs["embed"]
        self.assertEqual(embed.fields[0].value, translate("items.inventory.stack_entry", name="Orb", quantity=2))

        self.send.reset_mock()
        await self.invoke("i cast use orb")
        self.assertEqual(
            self.send.await_args.args[0],
            translate("items.errors.item_not_found"),
        )
        inventory = await self.bot.items.list_inventory(10, 1)
        self.assertEqual([(entry.name, entry.quantity) for entry in inventory], [("Orb", 2)])

        self.send.reset_mock()
        with patch("wisest_wizard.services.items._effect_message", return_value="effect"):
            await self.invoke("i cast use Orb")
        self.assertEqual(self.send.await_args.args[0], translate("items.use.success", item="Orb", message="effect"))

        self.send.reset_mock()
        await self.invoke("i cast give Orb to Sasha")
        self.assertEqual(self.send.await_args.args[0], translate("items.give.success", quantity=1, item="Orb", recipient="<@3>"))

    def assert_target_mention(self, target_id: int) -> None:
        call = self.send.await_args
        self.assertIn(f"<@{target_id}>", call.args[0])
        self.assertEqual(
            call.kwargs["allowed_mentions"].to_dict(),
            {"users": [target_id], "parse": []},
        )

    async def test_successful_targeted_commands_ping_only_resolved_member(self) -> None:
        self.author.guild_permissions.administrator = True
        await self.invoke("i cast spawn item sasha 2 orb")
        self.assert_target_mention(3)
        await self.invoke("i cast destroy item <@3> 1 orb")
        self.assert_target_mention(3)
        await self.bot.items.spawn(10, 999, 1, "Orb")
        await self.invoke("i cast give Orb to sas")
        self.assert_target_mention(3)
        await self.invoke("i cast +rep sasha")
        self.assert_target_mention(3)
        self.author = member(6, "Other")
        await self.invoke("i cast -rep 3")
        self.assert_target_mention(3)
        self.author = member(7, "Third")
        await self.invoke("i cast -rep <@3>")
        self.assert_target_mention(3)

    async def test_targeted_reply_does_not_allow_mentions_from_item_name(self) -> None:
        await self.database.connection.execute(
            "UPDATE item_definitions SET name = ? WHERE item_id = 'orb'",
            ("Orb <@2> @everyone",),
        )
        await self.bot.items.spawn(10, 999, 1, "orb")
        await self.invoke("i cast give Orb <@2> @everyone to Sasha")
        self.assertIn("Orb <@2> @everyone", self.send.await_args.args[0])
        self.assert_target_mention(3)

    async def test_self_gift_alternates_directions_without_changing_inventory(self) -> None:
        await self.bot.items.spawn(10, 999, 1, "Orb", 3)
        for command, expected in (
            ("i cast give Orb to Giver", translate("items.give.self_left_to_right", quantity=1, item="Orb")),
            ("i cast give Orb to <@1> 3", translate("items.give.self_right_to_left", quantity=3, item="Orbs")),
            ("i cast give Orb to Giver 2", translate("items.give.self_left_to_right", quantity=2, item="Orbs")),
        ):
            with self.subTest(command=command):
                self.send.reset_mock()
                await self.invoke(command)
                self.send.assert_awaited_once()
                self.assertEqual(self.send.await_args.args[0], expected)
                self.assertEqual(
                    self.send.await_args.kwargs["allowed_mentions"].to_dict(),
                    discord.AllowedMentions.none().to_dict(),
                )
        inventory = await self.bot.items.list_inventory(10, 1)
        self.assertEqual([(entry.name, entry.quantity) for entry in inventory], [("Orb", 3)])
        self.assertEqual(await self.database.fetch_all(
            "SELECT id FROM item_transactions WHERE operation = 'give'"
        ), [])

    async def test_self_gift_directions_are_independent_per_member_and_server(self) -> None:
        await self.invoke("i cast give Orb to Giver")
        self.author = member(6, "Other")
        self.guild.members.append(self.author)
        await self.invoke("i cast give Orb to Other")
        self.assertEqual(self.send.await_args.args[0], translate("items.give.self_left_to_right", quantity=1, item="Orb"))
        self.guild.id = 11
        await self.invoke("i cast give Orb to Other")
        self.assertEqual(self.send.await_args.args[0], translate("items.give.self_left_to_right", quantity=1, item="Orb"))
        self.guild.id = 10
        await self.invoke("i cast give Orb to Other")
        self.assertEqual(self.send.await_args.args[0], translate("items.give.self_right_to_left", quantity=1, item="Orb"))

    async def test_give_quantity_transfers_requested_amount(self) -> None:
        await self.bot.items.spawn(10, 999, 1, "Orb", 5)
        await self.invoke("i cast give Orb to Sasha 3")
        self.assertEqual(self.send.await_args.args[0], translate("items.give.success", quantity=3, item="Orb", recipient="<@3>"))
        self.assert_target_mention(3)
        source = await self.bot.items.list_inventory(10, 1)
        target = await self.bot.items.list_inventory(10, 3)
        self.assertEqual([(entry.name, entry.quantity) for entry in source], [("Orb", 2)])
        self.assertEqual([(entry.name, entry.quantity) for entry in target], [("Orb", 3)])
        await self.invoke("i cast give Orb to Sasha 3")
        self.assertEqual(self.send.await_args.args[0], translate("items.errors.insufficient_quantity"))
        self.assertEqual((await self.bot.items.list_inventory(10, 1))[0].quantity, 2)
        self.assertEqual((await self.bot.items.list_inventory(10, 3))[0].quantity, 3)

    async def test_self_gift_rejects_invalid_quantity(self) -> None:
        await self.invoke("i cast give Orb to Giver 0")
        self.assertEqual(self.send.await_args.args[0], translate("items.errors.invalid_quantity"))
        await self.invoke("i cast give Orb to Giver")
        self.assertEqual(self.send.await_args.args[0], translate("items.give.self_left_to_right", quantity=1, item="Orb"))

    async def test_plain_quantities_for_toss_and_batch_crafting(self) -> None:
        await self.bot.items.spawn(10, 999, 1, "Orb", 4)
        await self.invoke("i cast toss Orb 2")
        self.assertEqual((await self.bot.items.list_inventory(10, 1))[0].quantity, 2)
        await self.bot.items.spawn(10, 999, 1, "Clear Water", 3)
        await self.bot.items.spawn(10, 999, 1, "Moonpetal", 3)
        await self.invoke("i cast craft Fortune Draught 2")
        inventory = await self.bot.items.list_inventory(10, 1)
        self.assertEqual(
            {entry.name: entry.quantity for entry in inventory},
            {"Clear Water": 1, "Moonpetal": 1, "Fortune Draught": 2, "Orb": 2},
        )

    async def test_numeric_suffix_in_names_with_explicit_quantity(self) -> None:
        await self.database.connection.execute(
            "UPDATE item_definitions SET name = 'Orb 2' WHERE item_id = 'orb'"
        )
        self.guild.members.append(member(7, "Wizard 3"))
        await self.bot.items.spawn(10, 999, 1, "orb", 2)
        await self.invoke("i cast give Orb 2 to Wizard 3 1")
        self.assertEqual((await self.bot.items.list_inventory(10, 7))[0].quantity, 1)
        await self.invoke("i cast toss Orb 2 1")
        self.assertEqual(await self.bot.items.list_inventory(10, 1), [])

    async def test_plain_quantity_with_numeric_recipe_and_unique_output_names(self) -> None:
        await self.database.connection.execute(
            """INSERT INTO item_definitions
            (item_id, name, description, category, stackable, effect_json, value)
            VALUES ('stone', 'Stone', '', 'other', 0,
                    '{"kind":"unsupported","reason":"phase3"}', 1)"""
        )
        await self.database.connection.execute(
            "INSERT INTO item_recipes VALUES ('stone', 'Name a Stone 2', '', 0)"
        )
        await self.database.connection.execute(
            "INSERT INTO recipe_ingredients VALUES ('stone', 'clear_water', 1)"
        )
        await self.database.connection.execute(
            "INSERT INTO recipe_outputs VALUES ('stone', 'stone', 1, NULL)"
        )
        await self.bot.items.spawn(10, 999, 1, "Clear Water")
        await self.invoke("i cast craft Name a Stone 2 as Moon Stone 3 1")
        inventory = await self.bot.items.list_inventory(10, 1)
        self.assertEqual([entry.instance_name for entry in inventory], ["Moon Stone 3"])

    async def test_zero_and_negative_quantities_do_not_change_inventory(self) -> None:
        await self.bot.items.spawn(10, 999, 1, "Orb", 2)
        for command in ("i cast toss Orb 0", "i cast give Orb to Sasha -1", "i cast craft Fortune Draught 0"):
            with self.subTest(command=command):
                await self.invoke(command)
                self.assertEqual(self.send.await_args.args[0], translate("items.errors.invalid_quantity"))
        self.assertEqual((await self.bot.items.list_inventory(10, 1))[0].quantity, 2)
        self.assertEqual(await self.bot.items.list_inventory(10, 3), [])

    async def test_oversized_plain_quantity_is_rejected(self) -> None:
        await self.bot.items.spawn(10, 999, 1, "Orb", 2)
        await self.invoke("i cast toss Orb 9223372036854775808")
        self.assertEqual(self.send.await_args.args[0], translate("items.errors.quantity_too_large"))
        self.assertEqual((await self.bot.items.list_inventory(10, 1))[0].quantity, 2)

    async def test_failed_targeted_command_does_not_ping_member(self) -> None:
        await self.invoke("i cast give Orb to Sasha")
        self.assertNotIn("<@3>", self.send.await_args.args[0])
        self.assertNotIn("allowed_mentions", self.send.await_args.kwargs)

    async def test_using_unsupported_item_reports_it_was_not_consumed(self) -> None:
        await self.bot.items.spawn(10, 999, 1, "Clear Water")
        await self.invoke("i cast use Clear Water")
        self.assertEqual(
            self.send.await_args.args[0],
            translate("items.errors.unsupported"),
        )
        inventory = await self.bot.items.list_inventory(10, 1)
        self.assertEqual([(item.name, item.quantity) for item in inventory], [("Clear Water", 1)])

    async def test_item_use_gives_no_wisdom_bonus(self) -> None:
        await self.bot.items.spawn(10, 999, 1, "Orb", 2)
        first_wisdom = await self.bot.wisdom.get_value(10, 1)
        with patch("wisest_wizard.services.items._effect_message", return_value="effect"):
            await self.invoke("i cast use Orb")
        self.assertEqual(self.send.await_args.args[0], translate("items.use.success", item="Orb", message="effect"))
        self.assertEqual(await self.bot.wisdom.get_value(10, 1), first_wisdom)

        self.send.reset_mock()
        with patch("wisest_wizard.services.items._effect_message", return_value="effect"):
            await self.invoke("i cast use Orb")
        self.send.assert_awaited_once()
        response = self.send.await_args.args[0]
        self.assertEqual(response, translate("items.use.success", item="Orb", message="effect"))
        self.assertEqual(await self.bot.items.list_inventory(10, 1), [])
        self.assertEqual(await self.bot.wisdom.get_value(10, 1), first_wisdom)

    async def test_wisdom_draught_reports_effect_on_repeated_use(self) -> None:
        await self.bot.items.spawn(10, 999, 1, "Orb")
        await self.bot.items.spawn(10, 999, 1, "Wisdom Draught", 2)
        await self.invoke("i cast use Orb")
        for _ in range(2):
            self.send.reset_mock()
            with patch("wisest_wizard.services.items._effect_message", return_value="effect"):
                await self.invoke("i cast use Wisdom Draught")
            self.send.assert_awaited_once()
            self.assertEqual(
                self.send.await_args.args[0],
                "\n".join((translate("items.use.success", item="Wisdom Draught", message="effect"),
                           translate("items.wisdom.granted", amount=0.02))),
            )
        self.assertEqual(await self.bot.items.list_inventory(10, 1), [])

    async def test_wisdom_draught_reports_only_its_effect(self) -> None:
        await self.bot.items.spawn(10, 999, 1, "Wisdom Draught")
        with patch("wisest_wizard.services.items._effect_message", return_value="effect"):
            await self.invoke("i cast use Wisdom Draught")
        self.assertEqual(
            self.send.await_args.args[0],
            "\n".join((translate("items.use.success", item="Wisdom Draught", message="effect"),
                       translate("items.wisdom.granted", amount=0.02))),
        )

    async def test_member_matching_for_item_and_reputation_commands(self) -> None:
        self.guild.members.extend([
            member(7, "wrlnoa"),
            member(8, "wrlnoalong"),
            member(9, "wrlx"),
        ])
        self.author.guild_permissions.administrator = True
        await self.invoke("i cast spawn item WRL 2 orb")
        self.assertEqual((await self.bot.items.list_inventory(10, 9))[0].quantity, 2)
        await self.invoke("i cast destroy item wrl 1 orb")
        self.assertEqual((await self.bot.items.list_inventory(10, 9))[0].quantity, 1)
        await self.bot.items.spawn(10, 999, 1, "Orb", 2)
        await self.invoke("i cast give Orb to noa")
        self.assertEqual((await self.bot.items.list_inventory(10, 7))[0].quantity, 1)
        await self.invoke("i cast +rep wrl")
        self.assertEqual(await self.bot.wisdom.get_value(10, 9), 1)
        self.guild.members.append(member(11, "wrl"))
        await self.invoke("i cast give Orb to wrl")
        self.assertEqual((await self.bot.items.list_inventory(10, 11))[0].quantity, 1)

    async def test_tied_member_matches_choose_randomly(self) -> None:
        first, second = member(7, "wrlx"), member(8, "wrly")
        self.guild.members.extend([first, second])
        await self.bot.items.spawn(10, 999, 1, "Orb")
        with patch("wisest_wizard.members.random.choice", return_value=second) as choose:
            await self.invoke("i cast give Orb to wrl")
        self.assert_target_mention(8)
        choose.assert_called_once_with([first, second])
        self.assertEqual(await self.bot.items.list_inventory(10, 1), [])
        self.assertEqual(await self.bot.items.list_inventory(10, 7), [])
        self.assertEqual((await self.bot.items.list_inventory(10, 8))[0].quantity, 1)

    async def test_item_admin_commands_require_administrator_permission(self) -> None:
        self.author.guild_permissions = SimpleNamespace(administrator=False)
        await self.invoke("i cast spawn item 2 1 Moonpetal")
        self.send.assert_awaited_once_with(translate("errors.user_permissions"))
        self.assertEqual(await self.bot.items.list_inventory(10, 2), [])

    async def test_unloading_wisdom_removes_its_check_subcommand(self) -> None:
        await self.bot.unload_extension("wisest_wizard.cogs.wisdom")
        self.assertIsNone(self.bot.get_command("check wisdom"))
        await self.bot.load_extension("wisest_wizard.cogs.wisdom")
        self.assertIsNotNone(self.bot.get_command("check wisdom"))

    async def test_phrase_routing_prefers_longest_and_preserves_arguments(self) -> None:
        called = AsyncMock()

        @commands.command(name="route")
        async def route(ctx: commands.Context, *, text: str) -> None:
            await called("short", text)

        @commands.command(name="route target", aliases=["rt", "route to"])
        async def route_target(ctx: commands.Context, *, text: str) -> None:
            await called("long", text)

        self.bot.add_command(route)
        self.bot.add_command(route_target)
        for content, expected in (
            ("i cast route target The Wizard", ("long", "The Wizard")),
            ("i cast ROUTE\tTO  The Wizard", ("long", "The Wizard")),
            ("cast rt The Wizard", ("long", "The Wizard")),
            ("cast route targetable", ("short", "targetable")),
        ):
            with self.subTest(content=content):
                called.reset_mock()
                await self.invoke(content)
                called.assert_awaited_once_with(*expected)
        await self.invoke("cast route target")
        self.assertEqual(self.send.await_args.args[0], translate("errors.missing_argument", name="text"))
        self.assertIs(self.bot.get_command("route target"), route_target)
        self.assertIs(self.bot.get_command("ROUTE TO"), route_target)
        self.bot.remove_command("route target")
        self.assertIsNone(self.bot.get_command("rt"))

    async def test_phrase_command_checks_are_enforced_for_aliases(self) -> None:
        called = AsyncMock()

        @commands.command(name="restricted action", aliases=["shortcut"])
        @commands.check(lambda ctx: False)
        async def restricted(ctx: commands.Context) -> None:
            await called()

        self.bot.add_command(restricted)
        for content in ("cast restricted action", "cast shortcut"):
            with self.subTest(content=content):
                self.send.reset_mock()
                await self.invoke(content)
                self.send.assert_awaited_once_with(translate("errors.check_failed"))
        called.assert_not_awaited()

    async def test_phrase_aliases_share_discord_cooldown(self) -> None:
        called = AsyncMock()

        @commands.command(name="limited action", aliases=["la"])
        @commands.cooldown(1, 60, commands.BucketType.user)
        async def limited(ctx: commands.Context) -> None:
            await called()

        self.bot.add_command(limited)
        await self.invoke("cast limited action")
        with self.assertLogs("wisest_wizard.errors", level="ERROR"):
            await self.invoke("cast la")
        called.assert_awaited_once()
        self.send.assert_awaited_once_with(
            translate("errors.unexpected")
        )

    async def test_normal_discord_groups_still_work(self) -> None:
        called = AsyncMock()

        @commands.group(name="test group", invoke_without_command=True)
        async def group(ctx: commands.Context) -> None:
            await called("group")

        @group.command(name="child")
        async def child(ctx: commands.Context, *, text: str) -> None:
            await called(text)

        self.bot.add_command(group)
        await self.invoke("cast test group child hello")
        called.assert_awaited_once_with("hello")
        self.assertIs(self.bot.get_command("test group child"), child)
        self.assertIsNone(self.bot.get_command("test group missing"))

    async def test_phrase_registration_rejects_bad_spacing_and_conflicts(self) -> None:
        @commands.command(name="bad  spacing")
        async def bad(ctx: commands.Context) -> None:
            pass

        @commands.command(name="another", aliases=["CHECK WIS"])
        async def conflict(ctx: commands.Context) -> None:
            pass

        with self.assertRaisesRegex(ValueError, "single spaces"):
            self.bot.add_command(bad)
        with self.assertRaises(commands.CommandRegistrationError):
            self.bot.add_command(conflict)
        self.assertIsNone(self.bot.get_command("another"))

    async def test_group_registration_rejects_existing_top_level_phrase(self) -> None:
        @commands.command(name="new group child")
        async def existing(ctx: commands.Context) -> None:
            pass

        @commands.group(name="new group")
        async def group(ctx: commands.Context) -> None:
            pass

        @group.command(name="child")
        async def child(ctx: commands.Context) -> None:
            pass

        self.bot.add_command(existing)
        with self.assertRaises(commands.CommandRegistrationError):
            self.bot.add_command(group)
        self.assertIs(self.bot.get_command("new group child"), existing)
        self.assertIsNone(self.bot.get_command("new group"))

    async def test_wisdom_phrases_point_to_one_command(self) -> None:
        command = self.bot.get_command("check wisdom")
        self.assertIsNotNone(command)
        self.assertIs(self.bot.get_command("check wis"), command)
        self.assertIsNone(self.bot.get_command("chwi"))
        self.assertIsNone(self.bot.get_command("check wisdomish"))
        await self.invoke("cast check wisdomish")
        self.send.assert_awaited_with(
            translate("core.check.prompt", prefix="cast ")
        )

    async def test_cast_rep_resolves_partial_name_and_shares_cooldown(self) -> None:
        with patch("wisest_wizard.services.wisdom._current_time", return_value=1000):
            await self.invoke("i cast +rep alex")
            self.assertEqual(await self.bot.wisdom.get_value(10, 2), 1)
            await self.invoke("i cast -rep sasha")
            self.assertEqual(self.send.await_args.args[0], translate("wisdom.rep.cooldown", duration=format_duration(86400)))
        self.assertEqual(await self.bot.wisdom.get_value(10, 3), 0)

    async def test_bot_reputation_can_be_changed_and_checked_without_decay(self) -> None:
        with patch("wisest_wizard.services.wisdom._current_time", return_value=1000):
            await self.invoke("i cast +rep wizardbot")
            self.assertEqual(self.send.await_args.args[0], translate("wisdom.rep.gained", name="<@999>", amount=1))
            self.assert_target_mention(999)
        with patch("wisest_wizard.services.wisdom._current_time", return_value=1000 + 365 * 86400):
            await self.invoke("i cast check wisdom <@999>")
            self.assertEqual(self.send.await_args.args[0], translate("wisdom.check.bot_value", name="Wizard", value=1))
            self.author = member(6, "Other")
            await self.invoke("i cast -rep 999")
            self.assertEqual(self.send.await_args.args[0], translate("wisdom.rep.lost", name="<@999>", amount=1))
            self.assertEqual(await self.bot.wisdom.get_value(10, 999), 0)

    async def test_check_wisdom_target_is_limited_to_this_bot(self) -> None:
        await self.invoke("i cast check wisdom alex")
        self.assertEqual(self.send.await_args.args[0], translate("wisdom.check.bot_only"))
        await self.invoke("i cast check wisdom helperbot")
        self.assertEqual(self.send.await_args.args[0], translate("wisdom.check.bot_only"))
        await self.invoke("i cast check wis wizardbot")
        self.assertEqual(self.send.await_args.args[0], translate("wisdom.check.bot_value", name="Wizard", value=0))
        self.assertEqual(self.send.await_args.kwargs["allowed_mentions"].to_dict(), discord.AllowedMentions.none().to_dict())

    async def test_bot_reputation_shares_giver_cooldown_with_human_targets(self) -> None:
        await self.invoke("i cast +rep <@999>")
        self.assert_target_mention(999)
        await self.invoke("i cast +rep alex")
        self.assertEqual(self.send.await_args.args[0], translate("wisdom.rep.cooldown", duration=format_duration(86400)))
        self.assertEqual(await self.bot.wisdom.get_value(10, 2), 0)

    async def test_rep_cooldown_displays_remaining_units(self) -> None:
        with patch("wisest_wizard.services.wisdom._current_time") as current_time:
            current_time.return_value = 1000
            await self.invoke("i cast +rep alex")
            for remaining, expected in (
                (3661, translate("duration.separator").join((translate("duration.hour.one", count=1), translate("duration.minute.one", count=1), translate("duration.second.one", count=1)))),
                (61, translate("duration.separator").join((translate("duration.minute.one", count=1), translate("duration.second.one", count=1)))),
                (0.25, translate("duration.second.one", count=1)),
            ):
                with self.subTest(remaining=remaining):
                    current_time.return_value = 1000 + 86400 - remaining
                    await self.invoke("i cast -rep sasha")
                    self.send.assert_awaited_with(translate("wisdom.rep.cooldown", duration=expected))

    async def test_negative_rep(self) -> None:
        await self.bot.wisdom.change_reputation(10, 5, 2, 1)
        await self.invoke("i cast -rep the wiz")
        self.assertEqual(await self.bot.wisdom.get_value(10, 2), 0)

    async def test_translated_reputation_results(self) -> None:
        await self.invoke("i cast +rep alex")
        self.assertEqual(self.send.await_args.args[0], translate("wisdom.rep.gained", name="<@2>", amount=1))
        self.author = member(6, "Other")
        await self.invoke("i cast -rep alex")
        self.assertEqual(self.send.await_args.args[0], translate("wisdom.rep.lost", name="<@2>", amount=1))
        self.author = member(7, "Third")
        await self.invoke("i cast -rep alex")
        self.assertEqual(
            self.send.await_args.args[0],
            translate("wisdom.rep.empty", name="<@2>"),
        )

    async def test_translated_check_and_health_messages(self) -> None:
        await self.invoke("i cast check")
        self.send.assert_awaited_with(
            translate("core.check.prompt", prefix="i cast ")
        )
        await self.invoke("i cast health")
        self.send.assert_awaited_with(translate("core.health.ready"))
        with patch.object(self.database, "ping", side_effect=DatabaseError("test")):
            with self.assertLogs("wisest_wizard.cogs.core", level="ERROR"):
                await self.invoke("i cast health")
        self.send.assert_awaited_with(translate("core.health.unavailable"))

    async def test_old_command_forms_do_not_invoke_commands(self) -> None:
        for content in ("cast karma", "i cast karma", "+rep AlexBates", "-rep AlexBates"):
            with self.subTest(content=content):
                self.send.reset_mock()
                await self.invoke(content)
                self.send.assert_not_awaited()
        self.assertEqual(await self.bot.wisdom.get_value(10, 2), 0)

    async def test_exact_name_precedes_partial_and_matching_is_case_insensitive(self) -> None:
        self.guild.members.append(member(7, "Alex"))
        await self.invoke("I CAST +REP aLeX")
        self.assertEqual(await self.bot.wisdom.get_value(10, 7), 1)
        self.assertEqual(await self.bot.wisdom.get_value(10, 2), 0)

    async def test_missing_self_and_bot_targets_do_not_consume_cooldown(self) -> None:
        await self.invoke("i cast +rep notfound")
        self.assertEqual(self.send.await_args.args[0], translate("wisdom.member.name_not_found"))
        await self.invoke("i cast +rep giver")
        self.assertEqual(self.send.await_args.args[0], translate("wisdom.rep.self"))
        await self.invoke("i cast +rep helper")
        self.assertEqual(self.send.await_args.args[0], translate("wisdom.rep.bot"))
        await self.invoke("i cast +rep sasha")
        self.assertEqual(await self.bot.wisdom.get_value(10, 3), 1)

    async def test_user_id_and_member_chunking(self) -> None:
        self.guild.chunked = False
        await self.invoke("i cast +rep 2")
        self.guild.chunk.assert_awaited_once_with(cache=True)
        self.assertEqual(await self.bot.wisdom.get_value(10, 2), 1)

    async def test_display_name_with_spaces_and_mention(self) -> None:
        await self.invoke("i cast +rep The Wizard")
        self.assertEqual(await self.bot.wisdom.get_value(10, 2), 1)
        self.author = member(6, "Other")
        await self.invoke("i cast +rep <@2>")
        self.assertEqual(await self.bot.wisdom.get_value(10, 2), 2)

    async def test_dms_and_missing_arguments_are_rejected(self) -> None:
        await self.invoke("i cast check wisdom", guild=None)
        self.assertEqual(self.send.await_args.args[0], translate("wisdom.check.server_only"))
        await self.invoke("i cast +rep alex", guild=None)
        self.assertEqual(self.send.await_args.args[0], translate("wisdom.rep.server_only"))
        await self.invoke("i cast +rep")
        self.assertEqual(self.send.await_args.args[0], translate("errors.missing_argument", name="target"))
        self.assertEqual(await self.bot.wisdom.get_value(10, 2), 0)

    async def test_role_commands_use_parser_and_enforce_admin_permission(self) -> None:
        await self.invoke("i cast clear default role")
        self.send.assert_awaited_with(translate("errors.user_permissions"))
        self.author.guild_permissions.administrator = True
        await self.bot.roles.set_default(10, 123, self.author.id)
        await self.invoke("i cast clear default role")
        self.send.assert_awaited_with(translate("roles.default_cleared"))
        self.assertIsNone(await self.bot.roles.default_role(10))
        await self.bot.roles.set_restorable(10, 123, True, self.author.id)
        await self.invoke("i cast disallow role restoration 123")
        self.assertEqual(await self.bot.roles.restorable_roles(10), set())
        self.assertEqual(self.send.await_args.args[0],
                         translate("roles.restore_disallowed", role="123"))
        self.assertEqual(self.send.await_args.kwargs["allowed_mentions"].to_dict(),
                         discord.AllowedMentions.none().to_dict())

    async def test_role_configuration_and_sync_with_real_parser(self) -> None:
        self.author.guild_permissions.administrator = True
        self.guild.me.guild_permissions.manage_roles = True
        role = SimpleNamespace(
            id=123, name="Wizard", guild=self.guild, managed=False,
            is_default=lambda: False, is_assignable=lambda: True,
        )
        with patch.object(commands.RoleConverter, "convert", new_callable=AsyncMock, return_value=role):
            await self.invoke("i cast set default role Wizard")
            await self.invoke("i cast allow role restoration Wizard")
            await self.invoke("i cast set special role robe Wizard")
        self.assertEqual(await self.bot.roles.default_role(10), 123)
        self.assertEqual(await self.bot.roles.restorable_roles(10), {123})
        self.assertEqual((await self.bot.roles.special_roles(10))["robe"], {123})
        with patch.object(self.bot.roles, "apply_default", new_callable=AsyncMock) as apply:
            apply.side_effect = lambda member: RoleResult() if member.bot else RoleResult(added=(123,))
            await self.invoke("i cast sync default role")
        self.send.assert_awaited_with(translate("roles.sync_result", added=3, failed=0))
        await self.invoke("i cast check role settings")
        self.assertIn(translate("roles.settings_default", default="<@&123>"),
                      self.send.await_args.args[0])

    async def test_role_item_creation_use_and_failed_grant_retry(self) -> None:
        self.author.guild_permissions.administrator = True
        self.guild.me.guild_permissions.manage_roles = True
        role = SimpleNamespace(
            id=123, name="Wizard", guild=self.guild, managed=False,
            is_default=lambda: False, is_assignable=lambda: True,
        )
        self.guild.get_role = lambda role_id: role if role_id == role.id else None
        self.guild.fetch_member = AsyncMock(return_value=self.author)
        self.author.roles = []
        self.author.add_roles = AsyncMock()
        with patch.object(commands.RoleConverter, "convert", new_callable=AsyncMock, return_value=role):
            await self.invoke("i cast create role item Wizard consume wizard_token Wizard Token")
        await self.bot.items.spawn(10, 1, 1, "wizard_token", 1)
        self.guild.me.guild_permissions.manage_roles = False
        with self.assertLogs("wisest_wizard.cogs.items", "WARNING"):
            await self.invoke("i cast use Wizard Token")
        self.assertIn(translate("items.role_grant.failed", failed=1), self.send.await_args.args[0])
        self.assertEqual(await self.bot.items.list_inventory(10, 1), [])
        self.assertEqual(len(await self.bot.items.pending_role_grants(10, 1)), 1)
        self.guild.me.guild_permissions.manage_roles = True
        await self.invoke("i cast retry item roles")
        self.send.assert_awaited_with(translate("items.role_grant.retry", succeeded=1, failed=0))
        self.author.add_roles.assert_awaited_once()
        self.assertEqual(await self.bot.items.pending_role_grants(10, 1), [])
        await self.invoke("i cast retry item roles")
        self.send.assert_awaited_with(translate("items.role_grant.retry", succeeded=0, failed=0))
        self.author.add_roles.assert_awaited_once()

    async def test_set_item_role_replaces_effect_and_cannot_use_unowned_keep_item(self) -> None:
        self.author.guild_permissions.administrator = True
        self.guild.me.guild_permissions.manage_roles = True
        role = SimpleNamespace(
            id=123, name="Wizard", guild=self.guild, managed=False,
            is_default=lambda: False, is_assignable=lambda: True,
        )
        self.guild.get_role = lambda role_id: role if role_id == 123 else None
        self.guild.fetch_member = AsyncMock(return_value=self.author)
        self.author.roles = [role]
        self.author.add_roles = AsyncMock()
        with patch.object(commands.RoleConverter, "convert", new_callable=AsyncMock, return_value=role):
            await self.invoke("i cast set item role Wizard security_scroll")
            await self.invoke("i cast create role item Wizard keep staff Wizard Staff")
        await self.invoke("i cast check item role security_scroll")
        self.assertEqual(self.send.await_args.args[0], translate(
            "items.role_grant.configured", item="security_scroll", role="<@&123>"
        ))
        await self.invoke("i cast use Wizard Staff")
        self.send.assert_awaited_with(translate("items.errors.item_not_owned"))
        await self.bot.items.spawn(10, 1, 1, "security_scroll")
        await self.invoke("i cast use Security Scroll")
        self.assertIn(translate("items.role_grant.success"), self.send.await_args.args[0])
        self.assertNotIn("security scroll, it reads", self.send.await_args.args[0])
        self.author.add_roles.assert_not_awaited()
        self.assertEqual(await self.bot.items.pending_role_grants(10, 1), [])
        await self.invoke("i cast clear item role security_scroll")
        await self.invoke("i cast check item role security_scroll")
        self.assertEqual(self.send.await_args.args[0], translate(
            "items.role_grant.not_configured", item="security_scroll"
        ))
        self.assertEqual(await self.bot.items.pending_role_grants(10, 1), [])

    async def test_item_role_discord_error_remains_pending(self) -> None:
        self.guild.me.guild_permissions.manage_roles = True
        role = SimpleNamespace(
            id=123, name="Wizard", guild=self.guild, managed=False,
            is_default=lambda: False, is_assignable=lambda: True,
        )
        self.guild.get_role = lambda role_id: role if role_id == role.id else None
        self.guild.fetch_member = AsyncMock(return_value=self.author)
        self.author.roles = []
        self.author.add_roles = AsyncMock(side_effect=discord.Forbidden(
            SimpleNamespace(status=403, reason="Forbidden"), "denied"
        ))
        await self.bot.items.create_role_item(10, 1, "token", "Token", 123, True)
        await self.bot.items.spawn(10, 1, 1, "token")
        with self.assertLogs("wisest_wizard.cogs.items", "ERROR"):
            await self.invoke("i cast use Token")
        self.assertIn(translate("items.role_grant.failed", failed=1), self.send.await_args.args[0])
        self.assertEqual(len(await self.bot.items.pending_role_grants(10, 1)), 1)

    async def test_help_uses_catalog_for_descriptions_and_generated_text(self) -> None:
        await self.invoke("i cast help")
        page = self.channel.send.await_args.args[0]
        self.assertIn(translate("help.commands_heading"), page)
        core_heading = f"**{translate('help.category.core')}:**"
        wisdom_heading = f"**{translate('help.category.wisdom')}:**"
        other_heading = f"**\u200b{translate('help.no_category')}:**"
        self.assertIn(core_heading, page)
        self.assertIn(wisdom_heading, page)
        self.assertNotIn(f"{core_heading}\n\n", page)
        self.assertNotIn(f"{wisdom_heading}\n\n", page)
        core_commands = page.split(core_heading, maxsplit=1)[1].split(
            wisdom_heading, maxsplit=1
        )[0]
        self.assertIn("- `check`", core_commands)
        wisdom_commands = page.split(wisdom_heading, maxsplit=1)[1].split(
            other_heading, maxsplit=1
        )[0]
        self.assertNotIn("- `check`", wisdom_commands)
        self.assertNotIn("Cog", page)
        self.assertNotIn("```", page)
        self.assertIn("- `health` -", page)
        self.assertIn(translate("help.command"), page)
        self.assertIn(translate("help.health"), page)
        self.assertIn(translate("help.ending_note", prefix="i cast ", command="help"), page)
        self.channel.send.reset_mock()
        await self.invoke("i cast help +rep")
        page = self.channel.send.await_args.args[0]
        self.assertIn(translate("help.positive_rep"), page)
        self.assertIn(translate("help.command_heading"), page)
        self.assertIn("`i cast +rep`", page)
        self.assertIn(translate("help.arguments_heading"), page)
        self.assertIn(translate("help.argument_no_description"), page)
        self.assertNotIn("```", page)

    async def test_help_lookup_errors_use_catalog(self) -> None:
        for content, expected in (
            ("i cast help unknown", translate("help.command_not_found", name="unknown")),
            ("i cast help check unknown", translate("help.subcommand_not_found", command="check", name="unknown")),
            ("i cast help hello unknown", translate("help.no_subcommands", command="hello")),
        ):
            with self.subTest(content=content):
                self.channel.send.reset_mock()
                await self.invoke(content)
                self.assertIn(expected, self.channel.send.await_args.args[0])
