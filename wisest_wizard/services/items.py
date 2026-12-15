from __future__ import annotations

import json
import random
import time
import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum
from math import isfinite
from typing import Any

import aiosqlite

from wisest_wizard.database import Database
from wisest_wizard.services.audit import AuditService
from wisest_wizard.services.cooldowns import CooldownScope, PersistentCooldowns
from wisest_wizard.services.events import (
    InteractionEvent,
    InteractionEventType,
    InteractionSource,
)
from wisest_wizard.services.wisdom import WisdomRewardResult, WisdomRewardService

MAX_SQLITE_INTEGER = 2**63 - 1


class ItemCategory(StrEnum):
    CONSUMABLE = "consumable"
    INGREDIENT = "ingredient"
    EQUIPMENT = "equipment"
    DUNGEON_TILE = "dungeon_tile"
    TRAP = "trap"
    MONSTER = "monster"
    TREASURE = "treasure"
    SPELL = "spell"
    OTHER = "other"


class ItemTrigger(StrEnum):
    ON_USE = "on_use"
    ON_TURN = "on_turn"
    ON_ENEMY_ATTACK = "on_enemy_attack"
    BEFORE_STATUS = "before_status"
    ON_COMBAT_START = "on_combat_start"
    ON_EXPLORE = "on_explore"


class ItemOperationError(ValueError):
    def __init__(self, reason: str, *, retry_after: float = 0.0) -> None:
        super().__init__(reason)
        self.reason = reason
        self.retry_after = retry_after


@dataclass(frozen=True)
class InventoryEntry:
    item_id: str
    name: str
    description: str
    category: ItemCategory
    quantity: int
    instance_name: str | None = None


@dataclass(frozen=True)
class ItemUseResult:
    item_name: str
    message: str
    wisdom: WisdomRewardResult | None
    consumed: bool
    retry_after: float = 0.0
    role_grant_id: str | None = None


@dataclass(frozen=True)
class ItemOperationResult:
    item_name: str
    quantity: int
    operation_id: str


class ItemService:
    def __init__(
        self,
        database: Database,
        cooldowns: PersistentCooldowns,
        audit: AuditService,
        wisdom_rewards: WisdomRewardService,
    ) -> None:
        self.database = database
        self.cooldowns = cooldowns
        self.audit = audit
        self.wisdom_rewards = wisdom_rewards

    async def list_inventory(self, guild_id: int, owner_id: int) -> list[InventoryEntry]:
        _validate_identity(guild_id, owner_id)
        async with self.database.read_transaction() as connection:
            stack_rows = await (
                await connection.execute(
                    """
                    SELECT d.item_id, d.name, d.description, d.category, s.quantity
                    FROM inventory_stacks AS s
                    JOIN item_definitions AS d ON d.item_id = s.item_id
                    WHERE s.guild_id = ? AND s.owner_id = ?
                    ORDER BY d.name COLLATE BINARY, d.item_id
                    """,
                    (str(guild_id), str(owner_id)),
                )
            ).fetchall()
            instance_rows = await (
                await connection.execute(
                    """
                    SELECT d.item_id, d.name, d.description, d.category,
                           i.instance_name
                    FROM item_instances AS i
                    JOIN item_definitions AS d ON d.item_id = i.item_id
                    WHERE i.guild_id = ? AND i.owner_id = ?
                    ORDER BY i.instance_name COLLATE BINARY, i.instance_id
                    """,
                    (str(guild_id), str(owner_id)),
                )
            ).fetchall()
        entries: list[InventoryEntry] = []
        entries.extend(
            InventoryEntry(
                item_id=row["item_id"],
                name=row["name"],
                description=row["description"],
                category=_category(row["category"]),
                quantity=row["quantity"],
            )
            for row in stack_rows
        )
        entries.extend(
            InventoryEntry(
                item_id=row["item_id"],
                name=row["name"],
                description=row["description"],
                category=_category(row["category"]),
                quantity=1,
                instance_name=row["instance_name"],
            )
            for row in instance_rows
        )
        return sorted(
            entries,
            key=lambda entry: (
                entry.instance_name or entry.name,
                entry.item_id,
            ),
        )

    async def give(
        self,
        guild_id: int,
        actor_id: int,
        source_owner_id: int,
        target_owner_id: int,
        item_name: str,
        quantity: int = 1,
        *,
        now: float | None = None,
    ) -> ItemOperationResult:
        _validate_identity(guild_id, actor_id, source_owner_id, target_owner_id)
        _validate_quantity(quantity)
        item_name = _required_name(item_name)
        if source_owner_id == target_owner_id:
            raise ItemOperationError("self_gift")
        timestamp = _timestamp(now)
        operation_id = str(uuid.uuid4())
        async with self.database.transaction() as connection:
            instance = await self._owned_instance(
                connection, guild_id, source_owner_id, item_name
            )
            if instance is not None:
                if quantity != 1:
                    raise ItemOperationError("unique_quantity")
                await connection.execute(
                    """
                    UPDATE item_instances
                    SET owner_id = ?
                    WHERE instance_id = ? AND guild_id = ? AND owner_id = ?
                    """,
                    (
                        str(target_owner_id),
                        instance["instance_id"],
                        str(guild_id),
                        str(source_owner_id),
                    ),
                )
                item_id = instance["item_id"]
                instance_id = instance["instance_id"]
                item_label = instance["instance_name"]
            else:
                definition = await self._definition_by_name(connection, item_name)
                if definition is None:
                    raise ItemOperationError("item_not_found")
                if not definition["stackable"]:
                    raise ItemOperationError("item_not_owned")
                await _change_stack(
                    connection,
                    guild_id,
                    source_owner_id,
                    definition["item_id"],
                    -quantity,
                )
                await _change_stack(
                    connection,
                    guild_id,
                    target_owner_id,
                    definition["item_id"],
                    quantity,
                )
                item_id = definition["item_id"]
                instance_id = None
                item_label = definition["name"]
            await _record_transaction(
                connection,
                operation_id,
                0,
                guild_id,
                actor_id,
                "give",
                item_id,
                source_owner_id,
                target_owner_id,
                quantity,
                instance_id,
                {"item_name": item_label},
                timestamp,
            )
        return ItemOperationResult(item_label, quantity, operation_id)

    async def toss(
        self,
        guild_id: int,
        actor_id: int,
        owner_id: int,
        item_name: str,
        quantity: int = 1,
        *,
        now: float | None = None,
    ) -> ItemOperationResult:
        _validate_identity(guild_id, actor_id, owner_id)
        _validate_quantity(quantity)
        item_name = _required_name(item_name)
        timestamp = _timestamp(now)
        operation_id = str(uuid.uuid4())
        async with self.database.transaction() as connection:
            instance = await self._owned_instance(
                connection, guild_id, owner_id, item_name
            )
            if instance is not None:
                if quantity != 1:
                    raise ItemOperationError("unique_quantity")
                await connection.execute(
                    "DELETE FROM item_instances WHERE instance_id = ?",
                    (instance["instance_id"],),
                )
                item_id = instance["item_id"]
                instance_id = instance["instance_id"]
                item_label = instance["instance_name"]
            else:
                definition = await self._definition_by_name(connection, item_name)
                if definition is None:
                    raise ItemOperationError("item_not_found")
                if not definition["stackable"]:
                    raise ItemOperationError("item_not_owned")
                await _change_stack(
                    connection, guild_id, owner_id, definition["item_id"], -quantity
                )
                item_id = definition["item_id"]
                instance_id = None
                item_label = definition["name"]
            await _record_transaction(
                connection,
                operation_id,
                0,
                guild_id,
                actor_id,
                "toss",
                item_id,
                owner_id,
                None,
                quantity,
                instance_id,
                {"item_name": item_label},
                timestamp,
            )
        return ItemOperationResult(item_label, quantity, operation_id)

    async def use(
        self,
        guild_id: int,
        actor_id: int,
        owner_id: int,
        item_name: str,
        *,
        now: float | None = None,
    ) -> ItemUseResult:
        _validate_identity(guild_id, actor_id, owner_id)
        item_name = _required_name(item_name)
        timestamp = _timestamp(now)
        operation_id = str(uuid.uuid4())
        async with self.database.transaction() as connection:
            instance = await self._owned_instance(
                connection, guild_id, owner_id, item_name
            )
            if instance is not None:
                definition = await self._definition_by_id(
                    connection, instance["item_id"]
                )
                if definition is None:
                    raise ItemOperationError("item_not_found")
                instance_id = instance["instance_id"]
                item_label = instance["instance_name"]
            else:
                definition = await self._definition_by_name(connection, item_name)
                if definition is None:
                    raise ItemOperationError("item_not_found")
                if not definition["stackable"]:
                    raise ItemOperationError("item_not_owned")
                instance_id = None
                item_label = definition["name"]

            effect = _parse_effect(definition["effect_json"])
            try:
                trigger = ItemTrigger(definition["effect_trigger"])
            except ValueError as error:
                raise ItemOperationError("invalid_effect_configuration") from error
            role_id = _role_id_for_guild(effect, guild_id)
            if trigger is not ItemTrigger.ON_USE or (
                effect["kind"] in {"unsupported", "role_grant"} and role_id is None
            ):
                raise ItemOperationError("unsupported")

            if instance_id is None:
                owned = await (await connection.execute(
                    "SELECT quantity FROM inventory_stacks WHERE guild_id = ? AND owner_id = ? AND item_id = ?",
                    (str(guild_id), str(owner_id), definition["item_id"]),
                )).fetchone()
                if owned is None or owned["quantity"] < 1:
                    raise ItemOperationError("item_not_owned")

            if definition["cooldown_seconds"]:
                cooldown = await self.cooldowns.acquire_in_transaction(
                    connection,
                    f"item.use.{definition['item_id']}",
                    definition["cooldown_seconds"],
                    scope=CooldownScope.USER,
                    guild_id=guild_id,
                    user_id=owner_id,
                    now=timestamp,
                )
                if not cooldown.acquired:
                    raise ItemOperationError(
                        "item_cooldown", retry_after=cooldown.retry_after
                    )

            message = (
                ""
                if effect["kind"] in {"unsupported", "role_grant"}
                else _effect_message(effect)
            )
            reward = None
            if effect["kind"] == "wisdom_reward":
                effect_event = InteractionEvent(
                    event_type=InteractionEventType.ITEM_WISDOM_EFFECT,
                    actor_id=actor_id,
                    guild_id=guild_id,
                    source=InteractionSource.INVENTORY,
                    context={"item_id": definition["item_id"], "quantity": 1},
                    event_id=f"item-effect-{operation_id}",
                )
                reward = await self.wisdom_rewards.grant_in_transaction(
                    connection, effect_event, now=timestamp
                )
                if not reward.granted:
                    raise RuntimeError("Item wisdom effect was not granted.")

            consumed = bool(definition["consume_on_use"])
            if consumed:
                if instance_id is None:
                    await _change_stack(
                        connection, guild_id, owner_id, definition["item_id"], -1
                    )
                else:
                    await connection.execute(
                        "DELETE FROM item_instances WHERE instance_id = ?",
                        (instance_id,),
                    )
            await _record_transaction(
                connection,
                operation_id,
                0,
                guild_id,
                actor_id,
                "use",
                definition["item_id"],
                owner_id,
                None,
                1,
                instance_id,
                {"item_name": item_label, "consumed": consumed},
                timestamp,
            )
            if role_id is not None:
                await connection.execute(
                    """INSERT INTO item_role_grants
                       (operation_id, guild_id, user_id, role_id, item_name, status, created_at)
                       VALUES (?, ?, ?, ?, ?, 'pending', ?)""",
                    (operation_id, str(guild_id), str(owner_id), role_id,
                     item_label, timestamp),
                )
        return ItemUseResult(
            item_label, message, reward, consumed,
            role_grant_id=operation_id if role_id is not None else None,
        )

    async def set_role_effect(
        self, guild_id: int, actor_id: int, item_selector: str, role_id: int | None
    ) -> None:
        _validate_identity(guild_id, actor_id)
        async with self.database.transaction() as connection:
            definition = await self._definition_by_selector(connection, _required_name(item_selector))
            if definition is None:
                raise ItemOperationError("item_not_found")
            effect = _parse_effect(definition["effect_json"])
            if role_id is None:
                if effect["kind"] != "role_grant":
                    return
                role_ids = dict(effect["role_ids"])
                role_ids.pop(str(guild_id), None)
            else:
                role_ids = (
                    dict(effect["role_ids"])
                    if effect["kind"] == "role_grant"
                    else {}
                )
                role_ids[str(guild_id)] = str(role_id)
            updated_effect = {"kind": "role_grant", "role_ids": role_ids}
            await connection.execute(
                "UPDATE item_definitions SET effect_json = ? WHERE item_id = ?",
                (
                    json.dumps(updated_effect, separators=(",", ":"), sort_keys=True),
                    definition["item_id"],
                ),
            )
            await self.audit.record_in_transaction(
                connection, "items.role_effect.set", actor_id, guild_id=guild_id,
                target_type="item", target_id=definition["item_id"],
                details={"role_id": role_id},
            )

    async def get_role_effect(self, guild_id: int, item_selector: str) -> int | None:
        async with self.database.read_transaction() as connection:
            definition = await self._definition_by_selector(connection, _required_name(item_selector))
            if definition is None:
                raise ItemOperationError("item_not_found")
            role_id = _role_id_for_guild(
                _parse_effect(definition["effect_json"]), guild_id
            )
            return int(role_id) if role_id is not None else None

    async def create_role_item(
        self, guild_id: int, actor_id: int, item_id: str, name: str,
        role_id: int, consume: bool,
    ) -> None:
        _validate_identity(guild_id, actor_id)
        item_id = _required_name(item_id)
        name = _required_name(name)
        async with self.database.transaction() as connection:
            existing = await (await connection.execute(
                "SELECT 1 FROM item_definitions WHERE item_id = ? OR name = ?",
                (item_id, name),
            )).fetchone()
            if existing is not None:
                raise ItemOperationError("item_exists")
            await connection.execute(
                """INSERT INTO item_definitions
                   (item_id, name, description, category, stackable, consume_on_use, effect_json, value)
                   VALUES (?, ?, '', 'other', 1, ?, ?, 0)""",
                (
                    item_id,
                    name,
                    int(consume),
                    json.dumps(
                        {"kind": "role_grant", "role_ids": {str(guild_id): str(role_id)}},
                        separators=(",", ":"),
                        sort_keys=True,
                    ),
                ),
            )
            await self.audit.record_in_transaction(
                connection, "items.role_item.create", actor_id, guild_id=guild_id,
                target_type="item", target_id=item_id,
                details={"role_id": role_id, "consume": consume},
            )

    async def pending_role_grants(self, guild_id: int, user_id: int) -> list[aiosqlite.Row]:
        return await self.database.fetch_all(
            """SELECT operation_id, role_id, item_name FROM item_role_grants
               WHERE guild_id = ? AND user_id = ? AND status = 'pending'
               ORDER BY created_at, operation_id""",
            (str(guild_id), str(user_id)),
        )

    async def complete_role_grant(self, guild_id: int, user_id: int, operation_id: str) -> None:
        async with self.database.transaction() as connection:
            cursor = await connection.execute(
                """UPDATE item_role_grants SET status = 'completed'
                   WHERE guild_id = ? AND user_id = ? AND operation_id = ? AND status = 'pending'""",
                (str(guild_id), str(user_id), operation_id),
            )
            if cursor.rowcount:
                await self.audit.record_in_transaction(
                    connection, "items.role_grant.completed", user_id, guild_id=guild_id,
                    target_type="member", target_id=user_id,
                    details={"operation_id": operation_id},
                )

    async def spawn(
        self,
        guild_id: int,
        actor_id: int,
        owner_id: int,
        item_selector: str,
        quantity: int = 1,
        *,
        instance_name: str | None = None,
        now: float | None = None,
    ) -> ItemOperationResult:
        _validate_identity(guild_id, actor_id, owner_id)
        _validate_quantity(quantity)
        selector = _required_name(item_selector)
        timestamp = _timestamp(now)
        operation_id = str(uuid.uuid4())
        async with self.database.transaction() as connection:
            definition = await self._definition_by_selector(connection, selector)
            if definition is None:
                raise ItemOperationError("item_not_found")
            instance_id: str | None = None
            if definition["stackable"]:
                await _change_stack(
                    connection, guild_id, owner_id, definition["item_id"], quantity
                )
                item_label = definition["name"]
            else:
                if quantity != 1:
                    raise ItemOperationError("unique_quantity")
                label = _required_name(instance_name or definition["name"])
                collision = await (
                    await connection.execute(
                        """
                        SELECT 1 FROM item_instances
                        WHERE guild_id = ? AND instance_name = ? COLLATE BINARY
                        UNION ALL
                        SELECT 1 FROM item_definitions
                        WHERE name = ? COLLATE BINARY AND item_id != ?
                        LIMIT 1
                        """,
                        (
                            str(guild_id),
                            label,
                            label,
                            definition["item_id"],
                        ),
                    )
                ).fetchone()
                if collision is not None:
                    raise ItemOperationError("unique_name_exists")
                instance_id = str(uuid.uuid4())
                await connection.execute(
                    """
                    INSERT INTO item_instances (
                        instance_id, guild_id, owner_id, item_id,
                        instance_name, state_json, created_at
                    ) VALUES (?, ?, ?, ?, ?, '{}', ?)
                    """,
                    (
                        instance_id,
                        str(guild_id),
                        str(owner_id),
                        definition["item_id"],
                        label,
                        timestamp,
                    ),
                )
                item_label = label
            await _record_transaction(
                connection,
                operation_id,
                0,
                guild_id,
                actor_id,
                "admin_spawn",
                definition["item_id"],
                None,
                owner_id,
                quantity,
                instance_id,
                {"item_name": item_label},
                timestamp,
            )
            await self.audit.record_in_transaction(
                connection,
                "item.spawn",
                actor_id,
                guild_id=guild_id,
                target_type="user",
                target_id=owner_id,
                details={
                    "item_id": definition["item_id"],
                    "quantity": quantity,
                    "instance_id": instance_id,
                    "operation_id": operation_id,
                },
                created_at=timestamp,
            )
        return ItemOperationResult(item_label, quantity, operation_id)

    async def destroy(
        self,
        guild_id: int,
        actor_id: int,
        owner_id: int,
        item_selector: str,
        quantity: int = 1,
        *,
        now: float | None = None,
    ) -> ItemOperationResult:
        _validate_identity(guild_id, actor_id, owner_id)
        _validate_quantity(quantity)
        selector = _required_name(item_selector)
        timestamp = _timestamp(now)
        operation_id = str(uuid.uuid4())
        async with self.database.transaction() as connection:
            instance = await self._instance_for_admin(
                connection, guild_id, owner_id, selector
            )
            if instance is not None:
                if quantity != 1:
                    raise ItemOperationError("unique_quantity")
                await connection.execute(
                    "DELETE FROM item_instances WHERE instance_id = ?",
                    (instance["instance_id"],),
                )
                item_id = instance["item_id"]
                instance_id = instance["instance_id"]
                item_label = instance["instance_name"]
            else:
                definition = await self._definition_by_selector(connection, selector)
                if definition is None:
                    raise ItemOperationError("item_not_found")
                if not definition["stackable"]:
                    raise ItemOperationError("item_not_owned")
                await _change_stack(
                    connection, guild_id, owner_id, definition["item_id"], -quantity
                )
                item_id = definition["item_id"]
                instance_id = None
                item_label = definition["name"]
            await _record_transaction(
                connection,
                operation_id,
                0,
                guild_id,
                actor_id,
                "admin_destroy",
                item_id,
                owner_id,
                None,
                quantity,
                instance_id,
                {"item_name": item_label},
                timestamp,
            )
            await self.audit.record_in_transaction(
                connection,
                "item.destroy",
                actor_id,
                guild_id=guild_id,
                target_type="user",
                target_id=owner_id,
                details={
                    "item_id": item_id,
                    "quantity": quantity,
                    "instance_id": instance_id,
                    "operation_id": operation_id,
                },
                created_at=timestamp,
            )
        return ItemOperationResult(item_label, quantity, operation_id)

    async def definition(self, item_selector: str) -> aiosqlite.Row | None:
        selector = _required_name(item_selector)
        return await self.database.fetch_one(
            """
            SELECT * FROM item_definitions
            WHERE item_id = ? OR name = ? COLLATE BINARY
            """,
            (selector, selector),
        )

    async def get_instance_state(
        self, guild_id: int, owner_id: int, instance_name: str
    ) -> dict[str, Any]:
        _validate_identity(guild_id, owner_id)
        instance_name = _required_name(instance_name)
        row = await self.database.fetch_one(
            """
            SELECT state_json FROM item_instances
            WHERE guild_id = ? AND owner_id = ? AND instance_name = ? COLLATE BINARY
            """,
            (str(guild_id), str(owner_id), instance_name),
        )
        if row is None:
            raise ItemOperationError("item_not_owned")
        try:
            state = json.loads(row["state_json"])
        except json.JSONDecodeError as error:
            raise ItemOperationError("invalid_instance_state") from error
        if not isinstance(state, dict):
            raise ItemOperationError("invalid_instance_state")
        return state

    async def set_instance_state(
        self,
        guild_id: int,
        actor_id: int,
        owner_id: int,
        instance_name: str,
        state: Mapping[str, Any],
        *,
        now: float | None = None,
    ) -> None:
        _validate_identity(guild_id, actor_id, owner_id)
        instance_name = _required_name(instance_name)
        if not isinstance(state, Mapping) or any(
            not isinstance(key, str) for key in state
        ):
            raise ItemOperationError("invalid_instance_state")
        try:
            state_json = json.dumps(
                dict(state),
                separators=(",", ":"),
                sort_keys=True,
                allow_nan=False,
            )
        except (TypeError, ValueError) as error:
            raise ItemOperationError("invalid_instance_state") from error
        if len(state_json) > 16384:
            raise ItemOperationError("instance_state_too_large")
        timestamp = _timestamp(now)
        operation_id = str(uuid.uuid4())
        async with self.database.transaction() as connection:
            instance = await self._owned_instance(
                connection, guild_id, owner_id, instance_name
            )
            if instance is None:
                raise ItemOperationError("item_not_owned")
            await connection.execute(
                "UPDATE item_instances SET state_json = ? WHERE instance_id = ?",
                (state_json, instance["instance_id"]),
            )
            await _record_transaction(
                connection,
                operation_id,
                0,
                guild_id,
                actor_id,
                "instance_update",
                instance["item_id"],
                owner_id,
                owner_id,
                1,
                instance["instance_id"],
                {"state_size": len(state_json)},
                timestamp,
            )

    async def _owned_instance(
        self,
        connection: aiosqlite.Connection,
        guild_id: int,
        owner_id: int,
        instance_name: str,
    ) -> aiosqlite.Row | None:
        return await (
            await connection.execute(
                """
                SELECT instance_id, item_id, instance_name
                FROM item_instances
                WHERE guild_id = ? AND owner_id = ? AND instance_name = ? COLLATE BINARY
                """,
                (str(guild_id), str(owner_id), instance_name),
            )
        ).fetchone()

    async def _instance_for_admin(
        self,
        connection: aiosqlite.Connection,
        guild_id: int,
        owner_id: int,
        selector: str,
    ) -> aiosqlite.Row | None:
        return await (
            await connection.execute(
                """
                SELECT instance_id, item_id, instance_name
                FROM item_instances
                WHERE guild_id = ? AND owner_id = ?
                  AND (instance_name = ? COLLATE BINARY OR instance_id = ?)
                """,
                (str(guild_id), str(owner_id), selector, selector),
            )
        ).fetchone()

    async def _definition_by_name(
        self, connection: aiosqlite.Connection, name: str
    ) -> aiosqlite.Row | None:
        return await (
            await connection.execute(
                "SELECT * FROM item_definitions WHERE name = ? COLLATE BINARY",
                (name,),
            )
        ).fetchone()

    async def _definition_by_id(
        self, connection: aiosqlite.Connection, item_id: str
    ) -> aiosqlite.Row | None:
        return await (
            await connection.execute(
                "SELECT * FROM item_definitions WHERE item_id = ?", (item_id,)
            )
        ).fetchone()

    async def _definition_by_selector(
        self, connection: aiosqlite.Connection, selector: str
    ) -> aiosqlite.Row | None:
        row = await (
            await connection.execute(
                "SELECT * FROM item_definitions WHERE item_id = ?", (selector,)
            )
        ).fetchone()
        if row is not None:
            return row
        return await self._definition_by_name(connection, selector)


async def _change_stack(
    connection: aiosqlite.Connection,
    guild_id: int,
    owner_id: int,
    item_id: str,
    delta: int,
) -> None:
    row = await (
        await connection.execute(
            """
            SELECT quantity FROM inventory_stacks
            WHERE guild_id = ? AND owner_id = ? AND item_id = ?
            """,
            (str(guild_id), str(owner_id), item_id),
        )
    ).fetchone()
    current = 0 if row is None else row["quantity"]
    updated = current + delta
    if updated < 0:
        raise ItemOperationError("insufficient_quantity")
    if updated > MAX_SQLITE_INTEGER:
        raise ItemOperationError("quantity_too_large")
    if updated == 0:
        await connection.execute(
            """
            DELETE FROM inventory_stacks
            WHERE guild_id = ? AND owner_id = ? AND item_id = ?
            """,
            (str(guild_id), str(owner_id), item_id),
        )
        return
    await connection.execute(
        """
        INSERT INTO inventory_stacks (guild_id, owner_id, item_id, quantity)
        VALUES (?, ?, ?, ?)
        ON CONFLICT (guild_id, owner_id, item_id)
        DO UPDATE SET quantity = excluded.quantity
        """,
        (str(guild_id), str(owner_id), item_id, updated),
    )


async def _record_transaction(
    connection: aiosqlite.Connection,
    operation_id: str,
    sequence: int,
    guild_id: int,
    actor_id: int,
    operation: str,
    item_id: str,
    source_owner_id: int | None,
    target_owner_id: int | None,
    quantity: int,
    instance_id: str | None,
    details: dict[str, Any],
    created_at: float,
) -> None:
    await connection.execute(
        """
        INSERT INTO item_transactions (
            operation_id, sequence, guild_id, actor_id, operation, item_id,
            source_owner_id, target_owner_id, quantity, instance_id,
            details_json, created_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            operation_id,
            sequence,
            str(guild_id),
            str(actor_id),
            operation,
            item_id,
            None if source_owner_id is None else str(source_owner_id),
            None if target_owner_id is None else str(target_owner_id),
            quantity,
            instance_id,
            json.dumps(details, separators=(",", ":"), sort_keys=True),
            created_at,
        ),
    )


def _parse_effect(effect_json: str) -> dict[str, Any]:
    try:
        effect = json.loads(effect_json)
    except json.JSONDecodeError as error:
        raise ItemOperationError("invalid_effect_configuration") from error
    if not isinstance(effect, dict) or not isinstance(effect.get("kind"), str):
        raise ItemOperationError("invalid_effect_configuration")
    kind = effect["kind"]
    if kind == "fixed_message":
        if set(effect) != {"kind", "message"} or not _valid_message(effect.get("message")):
            raise ItemOperationError("invalid_effect_configuration")
    elif kind == "random_message":
        messages = effect.get("messages")
        if (
            set(effect) != {"kind", "messages"}
            or not isinstance(messages, list)
            or not messages
            or len(messages) > 20
            or any(not _valid_message(message) for message in messages)
        ):
            raise ItemOperationError("invalid_effect_configuration")
    elif kind == "wisdom_reward":
        if set(effect) != {"kind"}:
            raise ItemOperationError("invalid_effect_configuration")
    elif kind == "role_grant":
        role_ids = effect.get("role_ids")
        if (
            set(effect) != {"kind", "role_ids"}
            or not isinstance(role_ids, dict)
            or any(
                not isinstance(guild_id, str)
                or not guild_id.isdigit()
                or int(guild_id) < 1
                or not isinstance(role_id, str)
                or not role_id.isdigit()
                or int(role_id) < 1
                for guild_id, role_id in role_ids.items()
            )
        ):
            raise ItemOperationError("invalid_effect_configuration")
    elif kind == "unsupported":
        if set(effect) != {"kind", "reason"} or effect.get("reason") not in {
            "phase3",
            "ingredient",
        }:
            raise ItemOperationError("invalid_effect_configuration")
    else:
        raise ItemOperationError("invalid_effect_configuration")
    return effect


def _effect_message(effect: dict[str, Any]) -> str:
    if effect["kind"] == "fixed_message":
        return effect["message"]
    if effect["kind"] == "random_message":
        return random.choice(effect["messages"])
    if effect["kind"] == "wisdom_reward":
        return "The draught grants a measure of wisdom."
    raise ItemOperationError("unsupported")


def _role_id_for_guild(effect: dict[str, Any], guild_id: int) -> str | None:
    if effect["kind"] != "role_grant":
        return None
    return effect["role_ids"].get(str(guild_id))


def _valid_message(value: object) -> bool:
    return isinstance(value, str) and 0 < len(value) <= 1800


def _category(value: str) -> ItemCategory:
    try:
        return ItemCategory(value)
    except ValueError as error:
        raise ItemOperationError("invalid_item_category") from error


def _required_name(value: str) -> str:
    if not isinstance(value, str) or not value.strip() or len(value.strip()) > 100:
        raise ItemOperationError("item_name_required")
    return value.strip()


def _validate_identity(*identities: int) -> None:
    if any(
        isinstance(identity, bool)
        or not isinstance(identity, int)
        or identity <= 0
        for identity in identities
    ):
        raise ValueError("Guild and user IDs must be positive integers.")


def _validate_quantity(quantity: int) -> None:
    if (
        isinstance(quantity, bool)
        or not isinstance(quantity, int)
        or quantity <= 0
    ):
        raise ItemOperationError("invalid_quantity")
    if quantity > MAX_SQLITE_INTEGER:
        raise ItemOperationError("quantity_too_large")


def _timestamp(now: float | None) -> float:
    timestamp = time.time() if now is None else now
    if not isfinite(timestamp):
        raise ValueError("Item operation timestamp must be finite.")
    return timestamp
