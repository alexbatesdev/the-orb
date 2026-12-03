from __future__ import annotations

import logging
from datetime import datetime, timezone

import discord
from discord.ext import commands

from wisest_wizard.checks import has_guild_permissions
from wisest_wizard.i18n import translate
from wisest_wizard.services.roles import RoleService

logger = logging.getLogger(__name__)


def _guild(ctx: commands.Context) -> discord.Guild:
    if ctx.guild is None:
        raise commands.NoPrivateMessage(translate("errors.server_only"))
    return ctx.guild


class RolesCog(commands.Cog, name=translate("help.category.roles")):
    def __init__(self, bot: commands.Bot, roles: RoleService) -> None:
        self.bot = bot
        self.roles = roles

    async def _members(self, guild: discord.Guild) -> list[discord.Member]:
        if not guild.chunked:
            await guild.chunk(cache=True)
        return guild.members

    @commands.Cog.listener()
    async def on_ready(self) -> None:
        for guild in self.bot.guilds:
            await self._reconcile(guild)

    @commands.Cog.listener()
    async def on_guild_join(self, guild: discord.Guild) -> None:
        await self._reconcile(guild)

    async def _reconcile(self, guild: discord.Guild) -> None:
        started = datetime.now(timezone.utc)
        try:
            baseline = await self.roles.initialized_at(guild.id)
            for member in await self._members(guild):
                if member.bot:
                    continue
                try:
                    joining = (
                        baseline is not None
                        and member.joined_at is not None
                        and member.joined_at > baseline
                    )
                    await self.roles.observe(member, joining=joining)
                except (discord.HTTPException, ValueError):
                    logger.exception("Unable to reconcile roles for member %s in guild %s",
                                     member.id, guild.id)
            await self.roles.mark_initialized(guild.id, started)
        except (discord.HTTPException, discord.ClientException):
            logger.exception("Unable to reconcile roles in guild %s", guild.id)

    @commands.Cog.listener()
    async def on_member_join(self, member: discord.Member) -> None:
        await self.roles.observe(member, joining=True)

    @commands.Cog.listener()
    async def on_member_remove(self, member: discord.Member) -> None:
        await self.roles.departed(member)

    @commands.Cog.listener()
    async def on_member_update(self, before: discord.Member, after: discord.Member) -> None:
        if {role.id for role in before.roles} != {role.id for role in after.roles}:
            await self.roles.observe(after)

    @commands.command(name="set default role", help=translate("help.roles_set_default"))
    @commands.guild_only()
    @has_guild_permissions(administrator=True)
    async def set_default(self, ctx: commands.Context, *, role: discord.Role) -> None:
        if not self.roles.assignable(role):
            await ctx.send(translate("roles.invalid_role"))
            return
        await self.roles.set_default(_guild(ctx).id, role.id, ctx.author.id)
        await ctx.send(translate("roles.default_set", role=role.name),
                       allowed_mentions=discord.AllowedMentions.none())

    @commands.command(name="clear default role", help=translate("help.roles_clear_default"))
    @commands.guild_only()
    @has_guild_permissions(administrator=True)
    async def clear_default(self, ctx: commands.Context) -> None:
        await self.roles.set_default(_guild(ctx).id, None, ctx.author.id)
        await ctx.send(translate("roles.default_cleared"))

    @commands.command(name="allow role restoration", help=translate("help.roles_allow"))
    @commands.guild_only()
    @has_guild_permissions(administrator=True)
    async def allow_restore(self, ctx: commands.Context, *, role: discord.Role) -> None:
        if not self.roles.assignable(role):
            await ctx.send(translate("roles.invalid_role"))
            return
        await self.roles.set_restorable(_guild(ctx).id, role.id, True, ctx.author.id)
        await ctx.send(translate("roles.restore_allowed", role=role.name),
                       allowed_mentions=discord.AllowedMentions.none())

    @commands.command(name="disallow role restoration", help=translate("help.roles_disallow"))
    @commands.guild_only()
    @has_guild_permissions(administrator=True)
    async def disallow_restore(self, ctx: commands.Context, *, role: discord.Role | int) -> None:
        role_id = role if isinstance(role, int) else role.id
        await self.roles.set_restorable(_guild(ctx).id, role_id, False, ctx.author.id)
        await ctx.send(translate("roles.restore_disallowed", role=str(role_id)),
                       allowed_mentions=discord.AllowedMentions.none())

    @commands.command(name="set special role", help=translate("help.roles_special_set"))
    @commands.guild_only()
    @has_guild_permissions(administrator=True)
    async def set_special(self, ctx: commands.Context, purpose: str, *, role: discord.Role) -> None:
        purpose = purpose.casefold()
        if purpose not in {"banished", "statue", "robe"}:
            await ctx.send(translate("roles.invalid_purpose"))
            return
        if not self.roles.assignable(role):
            await ctx.send(translate("roles.invalid_role"))
            return
        await self.roles.set_special(_guild(ctx).id, purpose, role.id, ctx.author.id)
        await ctx.send(translate("roles.special_set", purpose=purpose, role=role.name),
                       allowed_mentions=discord.AllowedMentions.none())

    @commands.command(name="clear special role", help=translate("help.roles_special_clear"))
    @commands.guild_only()
    @has_guild_permissions(administrator=True)
    async def clear_special(
        self, ctx: commands.Context, purpose: str, role_id: int | None = None
    ) -> None:
        purpose = purpose.casefold()
        if purpose not in {"banished", "statue", "robe"} or (
            (purpose == "robe") != (role_id is not None)
        ):
            await ctx.send(translate("roles.invalid_purpose"))
            return
        await self.roles.set_special(_guild(ctx).id, purpose, role_id, ctx.author.id, remove=True)
        await ctx.send(translate("roles.special_cleared", purpose=purpose))

    @commands.command(name="check role settings", help=translate("help.roles_settings"))
    @commands.guild_only()
    @has_guild_permissions(administrator=True)
    async def settings(self, ctx: commands.Context) -> None:
        guild = _guild(ctx)
        default = await self.roles.default_role(guild.id)
        allowed = await self.roles.restorable_roles(guild.id)
        special = await self.roles.special_roles(guild.id)
        pages = commands.Paginator(prefix="", suffix="", max_size=1800)
        pages.add_line(translate(
            "roles.settings_default", default=f"<@&{default}>" if default else translate("roles.none"),
        ))
        pages.add_line(translate("roles.settings_restorable"))
        for role_id in sorted(allowed):
            pages.add_line(f"<@&{role_id}>")
        if not allowed:
            pages.add_line(translate("roles.none"))
        for purpose, role_ids in special.items():
            pages.add_line(translate("roles.settings_special", purpose=purpose))
            for role_id in sorted(role_ids):
                pages.add_line(f"<@&{role_id}>")
            if not role_ids:
                pages.add_line(translate("roles.none"))
        for page in pages.pages:
            await ctx.send(page, allowed_mentions=discord.AllowedMentions.none())

    @commands.command(name="sync default role", help=translate("help.roles_sync"))
    @commands.guild_only()
    @has_guild_permissions(administrator=True)
    async def sync_default(self, ctx: commands.Context) -> None:
        guild = _guild(ctx)
        if await self.roles.default_role(guild.id) is None:
            await ctx.send(translate("roles.no_default"))
            return
        added = failed = 0
        for member in await self._members(guild):
            result = await self.roles.apply_default(member)
            added += len(result.added)
            failed += len(result.failed)
        await ctx.send(translate("roles.sync_result", added=added, failed=failed))

    @commands.command(name="check saved roles", help=translate("help.roles_saved"))
    @commands.guild_only()
    @has_guild_permissions(administrator=True)
    async def saved_roles(self, ctx: commands.Context, user_id: int) -> None:
        snapshot = await self.roles.snapshot(_guild(ctx).id, user_id)
        if snapshot is None:
            await ctx.send(translate("roles.snapshot_missing"))
            return
        role_ids = sorted(snapshot[2])
        lines = [f"<@&{role_id}>" for role_id in role_ids]
        pages = commands.Paginator(prefix="", suffix="", max_size=1800)
        pages.add_line(translate("roles.snapshot_header", user_id=user_id, pending=snapshot[1]))
        for line in lines:
            pages.add_line(line)
        if not lines:
            pages.add_line(translate("roles.none"))
        for page in pages.pages:
            await ctx.send(page, allowed_mentions=discord.AllowedMentions.none())

    @commands.command(name="clear saved roles", help=translate("help.roles_clear_saved"))
    @commands.guild_only()
    @has_guild_permissions(administrator=True)
    async def clear_saved(self, ctx: commands.Context, user_id: int) -> None:
        cleared = await self.roles.clear_snapshot(_guild(ctx).id, user_id, ctx.author.id)
        await ctx.send(translate("roles.snapshot_cleared") if cleared
                       else translate("roles.snapshot_missing"))

    @commands.command(name="retry role restoration", help=translate("help.roles_retry"))
    @commands.guild_only()
    @has_guild_permissions(administrator=True)
    async def retry(self, ctx: commands.Context, user_id: int) -> None:
        member = _guild(ctx).get_member(user_id)
        if member is None or member.bot:
            await ctx.send(translate("roles.member_missing"))
            return
        result = await self.roles.observe(member)
        await ctx.send(translate("roles.retry_result", added=len(result.added),
                                 failed=len(result.failed)))


async def setup(bot: commands.Bot) -> None:
    roles = getattr(bot, "roles", None)
    if not isinstance(roles, RoleService):
        raise RuntimeError("The bot must expose its initialized RoleService.")
    await bot.add_cog(RolesCog(bot, roles))
