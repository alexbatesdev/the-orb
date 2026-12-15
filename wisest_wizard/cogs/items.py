from __future__ import annotations

import asyncio
import logging
import re
import time

import discord
from discord.ext import commands

from wisest_wizard.checks import has_guild_permissions
from wisest_wizard.duration import format_duration
from wisest_wizard.i18n import translate
from wisest_wizard.members import MemberLookupError, find_member, target_mentions
from wisest_wizard.services.crafting import CraftingService, MissingIngredientsError
from wisest_wizard.services.items import (
    InventoryEntry,
    ItemOperationError,
    ItemService,
)
from wisest_wizard.services.roles import RoleService


_QUANTITY_SUFFIX = re.compile(r"^(?P<name>.+?)\s+(?P<quantity>-?[0-9]+)$")
logger = logging.getLogger(__name__)
_INVENTORY_PAGE_LIMIT = 1024
_ITEM_ERROR_MESSAGES = {
    "item_not_found": translate("items.errors.item_not_found"),
    "item_exists": translate("items.errors.item_exists"),
    "item_not_owned": translate("items.errors.item_not_owned"),
    "unique_quantity": translate("items.errors.unique_quantity"),
    "insufficient_quantity": translate("items.errors.insufficient_quantity"),
    "quantity_too_large": translate("items.errors.quantity_too_large"),
    "invalid_quantity": translate("items.errors.invalid_quantity"),
    "item_name_required": translate("items.errors.item_name_required"),
    "invalid_effect_configuration": translate(
        "items.errors.invalid_effect_configuration"
    ),
    "invalid_item_category": translate("items.errors.invalid_item_category"),
    "unsupported": translate("items.errors.unsupported"),
    "bot_recipient": translate("items.errors.bot_recipient"),
    "give_syntax": translate("items.errors.give_syntax"),
    "invalid_instance_name": translate("items.errors.invalid_instance_name"),
    "instance_name_required": translate("items.errors.instance_name_required"),
    "unexpected_instance_name": translate(
        "items.errors.unexpected_instance_name"
    ),
    "recipe_not_found": translate("items.errors.recipe_not_found"),
    "recipe_name_required": translate("items.errors.recipe_name_required"),
    "invalid_recipe": translate("items.errors.invalid_recipe"),
    "crafting_job_not_found": translate("items.errors.crafting_job_not_found"),
    "crafting_not_ready": translate("items.errors.crafting_not_ready"),
    "crafting_capacity": translate("items.errors.crafting_capacity"),
    "unique_name_exists": translate("items.errors.unique_name_exists"),
    "member_not_found": translate("items.errors.member_not_found"),
    "invalid_instance_state": translate("items.errors.invalid_instance_state"),
    "instance_state_too_large": translate("items.errors.instance_state_too_large"),
}
_CRAFTING_STATUS_MESSAGES = {
    "pending": translate("items.crafting.status.pending"),
    "failed": translate("items.crafting.status.failed"),
}


def _quantity_suffix(value: str) -> tuple[str, int]:
    match = _QUANTITY_SUFFIX.fullmatch(value.strip())
    if match is None:
        return value.strip(), 1
    return match.group("name").strip(), int(match.group("quantity"))


def _item_error_text(error: ItemOperationError) -> str:
    if error.reason == "item_cooldown":
        return translate(
            "items.errors.item_cooldown",
            duration=format_duration(error.retry_after),
        )
    return _ITEM_ERROR_MESSAGES[error.reason]


def _member_error_text(error: MemberLookupError) -> str:
    if error.reason in {"id_not_found", "name_not_found"}:
        return _ITEM_ERROR_MESSAGES["member_not_found"]
    raise error


def _guild(ctx: commands.Context) -> discord.Guild:
    if ctx.guild is None:
        raise commands.NoPrivateMessage(translate("errors.server_only"))
    return ctx.guild


async def _send_lines(ctx: commands.Context, lines: list[str]) -> None:
    current = ""
    for line in lines:
        if current and len(current) + len(line) + 1 > 1900:
            await ctx.send(
                current,
                allowed_mentions=discord.AllowedMentions.none(),
            )
            current = ""
        current = f"{current}\n{line}".strip()
    if current:
        await ctx.send(current, allowed_mentions=discord.AllowedMentions.none())


def _inventory_pages(entries: list[InventoryEntry]) -> list[str]:
    if not entries:
        return [translate("items.inventory.empty")]
    pages: list[str] = []
    current = ""
    current_size = 0
    for entry in entries:
        label = entry.instance_name or entry.name
        line = (
            translate(
                "items.inventory.stack_entry",
                name=label,
                quantity=entry.quantity,
            )
            if entry.instance_name is None
            else translate("items.inventory.instance_entry", name=label)
        )
        line_size = len(line.encode("utf-16-le")) // 2
        if current and current_size + line_size + 1 > _INVENTORY_PAGE_LIMIT:
            pages.append(current)
            current = ""
            current_size = 0
        if line_size > _INVENTORY_PAGE_LIMIT:
            start = 0
            size = 0
            for index, character in enumerate(line):
                width = 2 if ord(character) > 0xFFFF else 1
                if size + width > _INVENTORY_PAGE_LIMIT:
                    pages.append(line[start:index])
                    start = index
                    size = 0
                size += width
            line = line[start:]
            line_size = size
        current = f"{current}\n{line}" if current else line
        current_size += line_size + (1 if current_size else 0)
    if current:
        pages.append(current)
    return pages


class ItemsCog(commands.Cog, name=translate("help.category.items")):
    def __init__(
        self,
        items: ItemService,
        crafting: CraftingService,
        check_command: commands.Group,
    ) -> None:
        self.items = items
        self.crafting = crafting
        self.check_command = check_command
        self._role_grant_locks: dict[tuple[int, int], asyncio.Lock] = {}
        self._self_gift_right_to_left: set[tuple[int, int]] = set()
        self.check_inventory_command = commands.Command(
            ItemsCog.check_inventory,
            name="inventory",
            help=translate("help.check_inventory"),
        )
        self.check_crafting_command = commands.Command(
            ItemsCog.check_crafting,
            name="crafting",
            help=translate("help.check_crafting"),
        )
        self.check_inventory_command.cog = self
        self.check_crafting_command.cog = self

    async def cog_load(self) -> None:
        self.check_command.add_command(self.check_inventory_command)
        self.check_command.add_command(self.check_crafting_command)

    def cog_unload(self) -> None:
        self.check_command.remove_command(self.check_inventory_command.name)
        self.check_command.remove_command(self.check_crafting_command.name)

    async def check_inventory(self, ctx: commands.Context) -> None:
        guild = _guild(ctx)
        entries = await self.items.list_inventory(guild.id, ctx.author.id)
        pages = _inventory_pages(entries)
        for index, page in enumerate(pages, start=1):
            embed = discord.Embed(colour=ctx.author.colour, timestamp=ctx.message.created_at)
            embed.set_author(
                name=translate("items.inventory.title", name=ctx.author.display_name),
                icon_url=ctx.author.display_avatar.url,
            )
            embed.add_field(name=translate("items.inventory.heading"), value=page, inline=False)
            embed.set_footer(
                text=translate("items.inventory.page", page=index, total=len(pages))
            )
            await ctx.send(embed=embed, allowed_mentions=discord.AllowedMentions.none())

    async def check_crafting(self, ctx: commands.Context) -> None:
        guild = _guild(ctx)
        jobs = await self.crafting.list_jobs(guild.id, ctx.author.id)
        active = [job for job in jobs if job.status == "pending"]
        failed = [job for job in jobs if job.status == "failed"]
        if not active:
            await ctx.send(translate("items.crafting.jobs_empty"))
        if not active and not failed:
            return
        now = time.time()
        lines = []
        for job in active + failed:
            values = {
                "recipe": job.recipe_name,
                "quantity": job.quantity,
                "status": _CRAFTING_STATUS_MESSAGES[job.status],
                "duration": format_duration(max(0.0, job.completes_at - now)),
            }
            if job.status == "pending":
                lines.append(
                    translate("items.crafting.job_entry_pending", **values)
                )
            else:
                lines.append(
                    translate("items.crafting.job_entry_finished", **values)
                )
        await _send_lines(ctx, lines)

    @commands.command(
        name="give",
        help=translate("help.give_item"),
    )
    async def give(self, ctx: commands.Context, *, arguments: str) -> None:
        guild = _guild(ctx)
        try:
            item_name, recipient_and_quantity = _split_give_arguments(arguments)
            recipient_query, quantity = _quantity_suffix(recipient_and_quantity)
            recipient = await find_member(guild, recipient_query)
            if recipient.bot:
                await ctx.send(_ITEM_ERROR_MESSAGES["bot_recipient"])
                return
            result = await self.items.give(
                guild.id,
                ctx.author.id,
                ctx.author.id,
                recipient.id,
                item_name,
                quantity,
            )
        except (ItemOperationError, MemberLookupError) as error:
            if isinstance(error, ItemOperationError) and error.reason == "self_gift":
                key = (guild.id, ctx.author.id)
                item_label = item_name if quantity == 1 else f"{item_name}s"
                if key in self._self_gift_right_to_left:
                    self._self_gift_right_to_left.remove(key)
                    response = translate(
                        "items.give.self_right_to_left", quantity=quantity, item=item_label
                    )
                else:
                    self._self_gift_right_to_left.add(key)
                    response = translate(
                        "items.give.self_left_to_right", quantity=quantity, item=item_label
                    )
                await ctx.send(response, allowed_mentions=discord.AllowedMentions.none())
                return
            await ctx.send(
                _item_error_text(error)
                if isinstance(error, ItemOperationError)
                else _member_error_text(error)
            )
            return
        await ctx.send(
            translate(
                "items.give.success",
                quantity=result.quantity,
                item=result.item_name,
                recipient=recipient.mention,
            ),
            allowed_mentions=target_mentions(recipient),
        )

    @commands.command(name="toss", help=translate("help.toss_item"))
    async def toss(self, ctx: commands.Context, *, arguments: str) -> None:
        guild = _guild(ctx)
        item_name, quantity = _quantity_suffix(arguments)
        try:
            result = await self.items.toss(
                guild.id,
                ctx.author.id,
                ctx.author.id,
                item_name,
                quantity,
            )
        except ItemOperationError as error:
            await ctx.send(_item_error_text(error))
            return
        await ctx.send(
            translate(
                "items.toss.success",
                quantity=result.quantity,
                item=result.item_name,
            )
        )

    @commands.command(name="use", help=translate("help.use_item"))
    async def use(self, ctx: commands.Context, *, item_name: str) -> None:
        guild = _guild(ctx)
        try:
            result = await self.items.use(
                guild.id, ctx.author.id, ctx.author.id, item_name
            )
        except ItemOperationError as error:
            await ctx.send(_item_error_text(error))
            return
        response = translate(
            "items.use.success",
            item=result.item_name,
            message=result.message,
        )
        if result.role_grant_id is not None:
            succeeded, failed = await self._grant_pending_roles(
                guild, ctx.author.id, operation_id=result.role_grant_id
            )
            response += "\n" + (
                translate("items.role_grant.success") if succeeded
                else translate("items.role_grant.failed", failed=failed)
            )
        if result.wisdom is not None and result.wisdom.granted:
            response = "\n".join(
                (
                    response,
                    translate(
                        "items.wisdom.granted",
                        amount=result.wisdom.amount,
                    ),
                )
            )
        await ctx.send(response, allowed_mentions=discord.AllowedMentions.none())

    async def _grant_pending_roles(
        self, guild: discord.Guild, user_id: int, *, operation_id: str | None = None
    ) -> tuple[int, int]:
        lock = self._role_grant_locks.setdefault((guild.id, user_id), asyncio.Lock())
        async with lock:
            pending = await self.items.pending_role_grants(guild.id, user_id)
            pending = [row for row in pending if operation_id is None or row["operation_id"] == operation_id]
            if not pending:
                return 0, 0
            try:
                member = await guild.fetch_member(user_id)
            except discord.HTTPException:
                logger.exception("Could not fetch member %s to grant item roles in guild %s",
                                 user_id, guild.id)
                return 0, len(pending)
            succeeded = failed = 0
            for grant in pending:
                role = guild.get_role(int(grant["role_id"]))
                if role is None or not RoleService.assignable(role):
                    logger.warning("Cannot grant item role %s in guild %s", grant["role_id"], guild.id)
                    failed += 1
                    continue
                if not any(existing.id == role.id for existing in member.roles):
                    try:
                        await member.add_roles(role, reason="Wisest Wizard item effect")
                    except discord.HTTPException:
                        logger.exception("Could not grant item role %s in guild %s", role.id, guild.id)
                        failed += 1
                        continue
                await self.items.complete_role_grant(guild.id, user_id, grant["operation_id"])
                succeeded += 1
            return succeeded, failed

    @commands.command(name="retry item roles", help=translate("help.retry_item_roles"))
    @commands.guild_only()
    async def retry_item_roles(self, ctx: commands.Context) -> None:
        succeeded, failed = await self._grant_pending_roles(_guild(ctx), ctx.author.id)
        await ctx.send(translate("items.role_grant.retry", succeeded=succeeded, failed=failed))

    @commands.command(name="set item role", help=translate("help.set_item_role"))
    @commands.guild_only()
    @has_guild_permissions(administrator=True)
    async def set_item_role(self, ctx: commands.Context, role: discord.Role, *, item: str) -> None:
        if not RoleService.assignable(role):
            await ctx.send(translate("roles.invalid_role"))
            return
        try:
            await self.items.set_role_effect(_guild(ctx).id, ctx.author.id, item, role.id)
        except ItemOperationError as error:
            await ctx.send(_item_error_text(error))
            return
        await ctx.send(translate("items.role_grant.configured", item=item, role=role.name),
                       allowed_mentions=discord.AllowedMentions.none())

    @commands.command(name="clear item role", help=translate("help.clear_item_role"))
    @commands.guild_only()
    @has_guild_permissions(administrator=True)
    async def clear_item_role(self, ctx: commands.Context, *, item: str) -> None:
        try:
            await self.items.set_role_effect(_guild(ctx).id, ctx.author.id, item, None)
        except ItemOperationError as error:
            await ctx.send(_item_error_text(error))
            return
        await ctx.send(translate("items.role_grant.cleared", item=item),
                       allowed_mentions=discord.AllowedMentions.none())

    @commands.command(name="check item role", help=translate("help.check_item_role"))
    @commands.guild_only()
    @has_guild_permissions(administrator=True)
    async def check_item_role(self, ctx: commands.Context, *, item: str) -> None:
        try:
            role_id = await self.items.get_role_effect(_guild(ctx).id, item)
        except ItemOperationError as error:
            await ctx.send(_item_error_text(error))
            return
        if role_id is None:
            response = translate("items.role_grant.not_configured", item=item)
        else:
            response = translate("items.role_grant.configured", item=item, role=f"<@&{role_id}>")
        await ctx.send(response, allowed_mentions=discord.AllowedMentions.none())

    @commands.command(name="create role item", help=translate("help.create_role_item"))
    @commands.guild_only()
    @has_guild_permissions(administrator=True)
    async def create_role_item(
        self, ctx: commands.Context, role: discord.Role, mode: str, item_id: str, *, name: str
    ) -> None:
        if mode not in {"consume", "keep"}:
            await ctx.send(translate("items.role_grant.invalid_mode"))
            return
        if not RoleService.assignable(role):
            await ctx.send(translate("roles.invalid_role"))
            return
        try:
            await self.items.create_role_item(
                _guild(ctx).id, ctx.author.id, item_id, name, role.id, mode == "consume"
            )
        except ItemOperationError as error:
            await ctx.send(_item_error_text(error))
            return
        await ctx.send(translate("items.role_grant.created", item=name),
                       allowed_mentions=discord.AllowedMentions.none())

    @commands.command(name="craft", help=translate("help.craft"))
    async def craft(self, ctx: commands.Context, *, arguments: str) -> None:
        guild = _guild(ctx)
        recipe_spec, quantity = _quantity_suffix(arguments)
        recipe_name, instance_name = _split_instance_name(recipe_spec)
        try:
            result = await self.crafting.craft(
                guild.id,
                ctx.author.id,
                ctx.author.id,
                recipe_name,
                quantity,
                instance_name=instance_name,
            )
        except MissingIngredientsError as error:
            lines = [translate("items.crafting.missing_ingredients")]
            lines.extend(
                translate(
                    "items.crafting.missing_ingredient_entry",
                    name=ingredient.name,
                    quantity=ingredient.missing,
                )
                for ingredient in error.ingredients
            )
            await _send_lines(ctx, lines)
            return
        except ItemOperationError as error:
            await ctx.send(_item_error_text(error))
            return
        if result.job_id is not None and result.completes_at is not None:
            await ctx.send(
                translate(
                    "items.crafting.started",
                    quantity=result.quantity,
                    recipe=result.recipe_name,
                    duration=format_duration(max(0, result.completes_at - time.time())),
                )
            )
            return
        await ctx.send(
            translate(
                "items.crafting.completed",
                quantity=result.quantity,
                recipe=result.recipe_name,
                outputs=", ".join(result.outputs),
            )
        )

    @commands.command(name="recipes", help=translate("help.recipes"))
    async def recipes(self, ctx: commands.Context) -> None:
        recipes = await self.crafting.list_recipes()
        if not recipes:
            await ctx.send(translate("items.crafting.recipes_empty"))
            return
        lines = []
        for recipe in recipes:
            ingredients = ", ".join(
                f"{ingredient.quantity} {ingredient.name}"
                for ingredient in recipe.ingredients
            )
            outputs = ", ".join(
                f"{output.quantity} "
                f"{output.name if output.stackable else output.instance_name or translate('items.crafting.custom_instance_name')}"
                for output in recipe.outputs
            )
            duration = (
                translate("items.crafting.immediate")
                if recipe.duration_seconds == 0
                else format_duration(recipe.duration_seconds)
            )
            lines.append(
                translate(
                    "items.crafting.recipe_entry",
                    name=recipe.name,
                    ingredients=ingredients,
                    outputs=outputs,
                    duration=duration,
                )
            )
        await _send_lines(ctx, lines)

    @commands.command(name="spawn item", help=translate("help.spawn_item"))
    @has_guild_permissions(administrator=True)
    async def spawn_item(
        self,
        ctx: commands.Context,
        target: str,
        quantity: int,
        *,
        item_selector: str,
    ) -> None:
        guild = _guild(ctx)
        try:
            member = await find_member(guild, target, allow_id=True)
            item_selector, instance_name = _split_instance_name(item_selector)
            result = await self.items.spawn(
                guild.id,
                ctx.author.id,
                member.id,
                item_selector,
                quantity,
                instance_name=instance_name,
            )
        except (ItemOperationError, MemberLookupError) as error:
            await ctx.send(
                _item_error_text(error)
                if isinstance(error, ItemOperationError)
                else _member_error_text(error)
            )
            return
        await ctx.send(
            translate(
                "items.admin.spawned",
                quantity=result.quantity,
                item=result.item_name,
                target=member.mention,
            ),
            allowed_mentions=target_mentions(member),
        )

    @commands.command(name="destroy item", help=translate("help.destroy_item"))
    @has_guild_permissions(administrator=True)
    async def destroy_item(
        self,
        ctx: commands.Context,
        target: str,
        quantity: int,
        *,
        item_selector: str,
    ) -> None:
        guild = _guild(ctx)
        try:
            member = await find_member(guild, target, allow_id=True)
            result = await self.items.destroy(
                guild.id,
                ctx.author.id,
                member.id,
                item_selector,
                quantity,
            )
        except (ItemOperationError, MemberLookupError) as error:
            await ctx.send(
                _item_error_text(error)
                if isinstance(error, ItemOperationError)
                else _member_error_text(error)
            )
            return
        await ctx.send(
            translate(
                "items.admin.destroyed",
                quantity=result.quantity,
                item=result.item_name,
                target=member.mention,
            ),
            allowed_mentions=target_mentions(member),
        )


def _split_give_arguments(arguments: str) -> tuple[str, str]:
    parts = arguments.strip().rsplit(" to ", maxsplit=1)
    if len(parts) != 2 or not parts[0].strip() or not parts[1].strip():
        raise ItemOperationError("give_syntax")
    return parts[0].strip(), parts[1].strip()


def _split_instance_name(item_selector: str) -> tuple[str, str | None]:
    parts = item_selector.strip().rsplit(" as ", maxsplit=1)
    if len(parts) == 1:
        return parts[0].strip(), None
    if not parts[0].strip() or not parts[1].strip():
        raise ItemOperationError("invalid_instance_name")
    return parts[0].strip(), parts[1].strip()


async def setup(bot: commands.Bot) -> None:
    items = getattr(bot, "items", None)
    crafting = getattr(bot, "crafting", None)
    if not isinstance(items, ItemService) or not isinstance(crafting, CraftingService):
        raise RuntimeError("The bot must expose its initialized item services before loading cogs.")
    check_command = bot.get_command("check")
    if not isinstance(check_command, commands.Group):
        raise RuntimeError("The Core check command must be loaded before the Items cog.")
    await bot.add_cog(ItemsCog(items, crafting, check_command))
