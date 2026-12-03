from __future__ import annotations

import time
import uuid
from dataclasses import dataclass
from math import isfinite

import aiosqlite

from wisest_wizard.database import Database
from wisest_wizard.services.events import (
    InteractionEvent,
    InteractionEventType,
    InteractionSource,
)
from wisest_wizard.services.items import (
    ItemOperationError,
    MAX_SQLITE_INTEGER,
    _change_stack,
    _record_transaction,
    _validate_identity,
    _validate_quantity,
)
from wisest_wizard.services.scheduler import ScheduledEffect, ScheduledEffects
from wisest_wizard.services.wisdom import WisdomRewardResult, WisdomRewardService

BASE_CRAFTING_CAPACITY = 1


@dataclass(frozen=True)
class RecipeIngredient:
    item_id: str
    name: str
    quantity: int


@dataclass(frozen=True)
class MissingIngredient:
    item_id: str
    name: str
    missing: int


class MissingIngredientsError(ItemOperationError):
    def __init__(self, ingredients: tuple[MissingIngredient, ...]) -> None:
        super().__init__("insufficient_quantity")
        self.ingredients = ingredients


@dataclass(frozen=True)
class RecipeOutput:
    item_id: str
    name: str
    quantity: int
    instance_name: str | None
    stackable: bool


@dataclass(frozen=True)
class Recipe:
    recipe_id: str
    name: str
    description: str
    duration_seconds: int
    ingredients: tuple[RecipeIngredient, ...]
    outputs: tuple[RecipeOutput, ...]


@dataclass(frozen=True)
class CraftingJob:
    job_id: str
    recipe_name: str
    status: str
    quantity: int
    completes_at: float
    scheduled_status: str


@dataclass(frozen=True)
class CraftResult:
    recipe_name: str
    quantity: int
    job_id: str | None
    completes_at: float | None
    outputs: tuple[str, ...]
    wisdom: WisdomRewardResult | None


class CraftingService:
    def __init__(
        self,
        database: Database,
        scheduler: ScheduledEffects,
        wisdom_rewards: WisdomRewardService,
    ) -> None:
        self.database = database
        self.scheduler = scheduler
        self.wisdom_rewards = wisdom_rewards
        self.scheduler.register("crafting.complete", self._complete_scheduled_job)

    async def list_recipes(self) -> list[Recipe]:
        async with self.database.read_transaction() as connection:
            rows = await (
                await connection.execute(
                    "SELECT recipe_id FROM item_recipes ORDER BY name COLLATE BINARY"
                )
            ).fetchall()
            return [
                await self._load_recipe(connection, row["recipe_id"])
                for row in rows
            ]

    async def craft(
        self,
        guild_id: int,
        actor_id: int,
        owner_id: int,
        recipe_name: str,
        quantity: int = 1,
        *,
        instance_name: str | None = None,
        now: float | None = None,
    ) -> CraftResult:
        _validate_identity(guild_id, actor_id, owner_id)
        _validate_quantity(quantity)
        recipe_name = _required_recipe_name(recipe_name)
        timestamp = _timestamp(now)
        operation_id = str(uuid.uuid4())
        async with self.database.transaction() as connection:
            recipe_row = await (
                await connection.execute(
                    """
                    SELECT recipe_id FROM item_recipes
                    WHERE name = ? COLLATE BINARY
                    """,
                    (recipe_name,),
                )
            ).fetchone()
            if recipe_row is None:
                raise ItemOperationError("recipe_not_found")
            recipe = await self._load_recipe(connection, recipe_row["recipe_id"])
            instance_name = (
                None
                if instance_name is None
                else _required_instance_name(instance_name)
            )
            self._validate_output_quantity(recipe, quantity, instance_name)
            if recipe.duration_seconds:
                capacity = await self._crafting_capacity_in_transaction(
                    connection, guild_id, owner_id
                )
                active = await (
                    await connection.execute(
                        """
                        SELECT COUNT(*) AS count
                        FROM crafting_jobs AS j
                        JOIN scheduled_effects AS e ON e.id = j.scheduled_effect_id
                        WHERE j.guild_id = ? AND j.owner_id = ?
                          AND j.status = 'pending'
                          AND e.status IN ('pending', 'retry', 'running')
                        """,
                        (str(guild_id), str(owner_id)),
                    )
                ).fetchone()
                if active["count"] >= capacity:
                    raise ItemOperationError("crafting_capacity")
            missing_ingredients = []
            for ingredient in recipe.ingredients:
                required = ingredient.quantity * quantity
                if required > MAX_SQLITE_INTEGER:
                    raise ItemOperationError("quantity_too_large")
                row = await (
                    await connection.execute(
                        """
                        SELECT quantity FROM inventory_stacks
                        WHERE guild_id = ? AND owner_id = ? AND item_id = ?
                        """,
                        (str(guild_id), str(owner_id), ingredient.item_id),
                    )
                ).fetchone()
                available = 0 if row is None else row["quantity"]
                if available < required:
                    missing_ingredients.append(
                        MissingIngredient(
                            ingredient.item_id,
                            ingredient.name,
                            required - available,
                        )
                    )
            if missing_ingredients:
                raise MissingIngredientsError(tuple(missing_ingredients))
            for ingredient in recipe.ingredients:
                await _change_stack(
                    connection,
                    guild_id,
                    owner_id,
                    ingredient.item_id,
                    -(ingredient.quantity * quantity),
                )

            if recipe.duration_seconds:
                job_id = str(uuid.uuid4())
                effect_id = f"craft-{job_id}"
                completes_at = timestamp + recipe.duration_seconds
                if not isfinite(completes_at):
                    raise ItemOperationError("invalid_recipe")
                for sequence, ingredient in enumerate(recipe.ingredients):
                    await _record_transaction(
                        connection,
                        job_id,
                        sequence,
                        guild_id,
                        actor_id,
                        "craft_start",
                        ingredient.item_id,
                        owner_id,
                        None,
                        ingredient.quantity * quantity,
                        None,
                        {
                            "recipe_id": recipe.recipe_id,
                            "phase": "ingredient",
                        },
                        timestamp,
                    )
                await connection.execute(
                    """
                    INSERT INTO crafting_jobs (
                        job_id, guild_id, owner_id, actor_id, recipe_id,
                        scheduled_effect_id, status, quantity, created_at,
                        completes_at, output_instance_name
                    ) VALUES (?, ?, ?, ?, ?, ?, 'pending', ?, ?, ?, ?)
                    """,
                    (
                        job_id,
                        str(guild_id),
                        str(owner_id),
                        str(actor_id),
                        recipe.recipe_id,
                        effect_id,
                        quantity,
                        timestamp,
                        completes_at,
                        instance_name,
                    ),
                )
                await self.scheduler.schedule_in_transaction(
                    connection,
                    "crafting.complete",
                    {"job_id": job_id},
                    completes_at,
                    effect_id=effect_id,
                    guild_id=guild_id,
                    now=timestamp,
                )
                return CraftResult(
                    recipe.name,
                    quantity,
                    job_id,
                    completes_at,
                    tuple(
                        instance_name
                        or output.instance_name
                        or output.name
                        for output in recipe.outputs
                    ),
                    None,
                )

            sequence = 0
            for ingredient in recipe.ingredients:
                await _record_transaction(
                    connection,
                    operation_id,
                    sequence,
                    guild_id,
                    actor_id,
                    "craft",
                    ingredient.item_id,
                    owner_id,
                    None,
                    ingredient.quantity * quantity,
                    None,
                    {"recipe_id": recipe.recipe_id, "phase": "ingredient"},
                    timestamp,
                )
                sequence += 1
            output_names = await self._create_outputs(
                connection,
                recipe,
                quantity,
                guild_id,
                owner_id,
                timestamp,
                operation_id,
                sequence,
                "craft",
                actor_id,
                instance_name=instance_name,
            )
            reward = await self._grant_crafting_wisdom(
                connection,
                guild_id,
                actor_id,
                recipe,
                quantity,
                operation_id,
                timestamp,
            )
        return CraftResult(
            recipe.name, quantity, None, None, output_names, reward
        )

    async def _crafting_capacity_in_transaction(
        self, connection: aiosqlite.Connection, guild_id: int, owner_id: int
    ) -> int:
        return BASE_CRAFTING_CAPACITY

    async def list_jobs(self, guild_id: int, owner_id: int) -> list[CraftingJob]:
        _validate_identity(guild_id, owner_id)
        rows = await self.database.fetch_all(
            """
            SELECT j.job_id, r.name AS recipe_name, j.status, j.quantity,
                   CASE WHEN j.status = 'pending' THEN e.due_at
                        ELSE j.completes_at END AS completes_at,
                   e.status AS scheduled_status
            FROM crafting_jobs AS j
            JOIN item_recipes AS r ON r.recipe_id = j.recipe_id
            JOIN scheduled_effects AS e ON e.id = j.scheduled_effect_id
            WHERE j.guild_id = ? AND j.owner_id = ?
            ORDER BY j.created_at, j.job_id
            """,
            (str(guild_id), str(owner_id)),
        )
        return [
            CraftingJob(
                job_id=row["job_id"],
                recipe_name=row["recipe_name"],
                status=(
                    row["scheduled_status"]
                    if row["scheduled_status"] in ("failed", "cancelled")
                    and row["status"] == "pending"
                    else row["status"]
                ),
                quantity=row["quantity"],
                completes_at=row["completes_at"],
                scheduled_status=row["scheduled_status"],
            )
            for row in rows
        ]

    async def complete_job(self, job_id: str, *, now: float | None = None) -> bool:
        job_id = _required_recipe_name(job_id)
        timestamp = _timestamp(now)
        async with self.database.transaction() as connection:
            job = await (
                await connection.execute(
                    """
                    SELECT guild_id, owner_id, actor_id, recipe_id, quantity,
                           status, completes_at, output_instance_name
                    FROM crafting_jobs
                    WHERE job_id = ?
                    """,
                    (job_id,),
                )
            ).fetchone()
            if job is None:
                raise ItemOperationError("crafting_job_not_found")
            if job["status"] != "pending":
                return False
            if timestamp < job["completes_at"]:
                raise ItemOperationError("crafting_not_ready")
            recipe = await self._load_recipe(connection, job["recipe_id"])
            guild_id = int(job["guild_id"])
            owner_id = int(job["owner_id"])
            actor_id = int(job["actor_id"])
            output_names = await self._create_outputs(
                connection,
                recipe,
                job["quantity"],
                guild_id,
                owner_id,
                timestamp,
                job_id,
                len(recipe.ingredients),
                "craft_complete",
                actor_id,
                instance_name=job["output_instance_name"],
            )
            await self._grant_crafting_wisdom(
                connection,
                guild_id,
                actor_id,
                recipe,
                job["quantity"],
                job_id,
                timestamp,
            )
            await connection.execute(
                """
                UPDATE crafting_jobs
                SET status = 'completed', completed_at = ?
                WHERE job_id = ? AND status = 'pending'
                """,
                (timestamp, job_id),
            )
        return bool(output_names)

    async def _complete_scheduled_job(self, effect: ScheduledEffect) -> None:
        job_id = effect.payload.get("job_id")
        if not isinstance(job_id, str) or not job_id:
            raise ValueError("Scheduled crafting effect has no valid job ID.")
        await self.complete_job(job_id)

    async def _load_recipe(
        self, connection: aiosqlite.Connection, recipe_id: str
    ) -> Recipe:
        row = await (
            await connection.execute(
                """
                SELECT recipe_id, name, description, duration_seconds
                FROM item_recipes WHERE recipe_id = ?
                """,
                (recipe_id,),
            )
        ).fetchone()
        if row is None:
            raise ItemOperationError("recipe_not_found")
        ingredient_rows = await (
            await connection.execute(
                """
                SELECT i.item_id, d.name, i.quantity
                FROM recipe_ingredients AS i
                JOIN item_definitions AS d ON d.item_id = i.item_id
                WHERE i.recipe_id = ?
                ORDER BY i.item_id
                """,
                (recipe_id,),
            )
        ).fetchall()
        output_rows = await (
            await connection.execute(
                """
                SELECT o.item_id, d.name, o.quantity, o.instance_name, d.stackable
                FROM recipe_outputs AS o
                JOIN item_definitions AS d ON d.item_id = o.item_id
                WHERE o.recipe_id = ?
                ORDER BY o.item_id
                """,
                (recipe_id,),
            )
        ).fetchall()
        if not ingredient_rows or not output_rows:
            raise ItemOperationError("invalid_recipe")
        ingredients = tuple(
            RecipeIngredient(
                item_id=item["item_id"], name=item["name"], quantity=item["quantity"]
            )
            for item in ingredient_rows
        )
        outputs = tuple(
            RecipeOutput(
                item_id=item["item_id"],
                name=item["name"],
                quantity=item["quantity"],
                instance_name=item["instance_name"],
                stackable=bool(item["stackable"]),
            )
            for item in output_rows
        )
        for output in outputs:
            if not output.stackable and output.quantity != 1:
                raise ItemOperationError("invalid_recipe")
        return Recipe(
            recipe_id=row["recipe_id"],
            name=row["name"],
            description=row["description"],
            duration_seconds=row["duration_seconds"],
            ingredients=ingredients,
            outputs=outputs,
        )

    @staticmethod
    def _validate_output_quantity(
        recipe: Recipe, quantity: int, instance_name: str | None
    ) -> None:
        unique_outputs = [output for output in recipe.outputs if not output.stackable]
        if unique_outputs and (quantity != 1 or len(unique_outputs) > 1):
            raise ItemOperationError("unique_quantity")
        if unique_outputs:
            output = unique_outputs[0]
            if instance_name is None and output.instance_name is None:
                raise ItemOperationError("instance_name_required")
        elif instance_name is not None:
            raise ItemOperationError("unexpected_instance_name")
        if any(
            output.quantity * quantity > MAX_SQLITE_INTEGER
            for output in recipe.outputs
        ):
            raise ItemOperationError("quantity_too_large")

    async def _create_outputs(
        self,
        connection: aiosqlite.Connection,
        recipe: Recipe,
        quantity: int,
        guild_id: int,
        owner_id: int,
        timestamp: float,
        operation_id: str,
        sequence: int,
        operation: str,
        actor_id: int,
        *,
        instance_name: str | None = None,
    ) -> tuple[str, ...]:
        names: list[str] = []
        for output in recipe.outputs:
            output_quantity = output.quantity * quantity
            instance_id: str | None = None
            if output.stackable:
                await _change_stack(
                    connection,
                    guild_id,
                    owner_id,
                    output.item_id,
                    output_quantity,
                )
            else:
                instance_id = str(uuid.uuid4())
                resolved_instance_name = instance_name or output.instance_name
                if resolved_instance_name is None:
                    raise ItemOperationError("instance_name_required")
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
                            resolved_instance_name,
                            resolved_instance_name,
                            output.item_id,
                        ),
                    )
                ).fetchone()
                if collision is not None:
                    raise ItemOperationError("unique_name_exists")
                try:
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
                            output.item_id,
                            resolved_instance_name,
                            timestamp,
                        ),
                    )
                except aiosqlite.IntegrityError as error:
                    raise ItemOperationError("unique_name_exists") from error
            await _record_transaction(
                connection,
                operation_id,
                sequence,
                guild_id,
                actor_id,
                operation,
                output.item_id,
                None,
                owner_id,
                output_quantity,
                instance_id,
                {
                    "recipe_id": recipe.recipe_id,
                    "phase": "output",
                    "instance_name": (
                        instance_name or output.instance_name
                        if not output.stackable
                        else None
                    ),
                },
                timestamp,
            )
            sequence += 1
            names.append(
                (instance_name or output.instance_name)
                if not output.stackable
                else output.name
            )
        return tuple(names)

    async def _grant_crafting_wisdom(
        self,
        connection: aiosqlite.Connection,
        guild_id: int,
        actor_id: int,
        recipe: Recipe,
        quantity: int,
        operation_id: str,
        timestamp: float,
    ) -> WisdomRewardResult:
        return await self.wisdom_rewards.grant_in_transaction(
            connection,
            InteractionEvent(
                event_type=InteractionEventType.ITEM_CRAFTED,
                actor_id=actor_id,
                guild_id=guild_id,
                source=InteractionSource.CRAFTING,
                context={
                    "recipe_id": recipe.recipe_id,
                    "quantity": quantity,
                    "outcome": "completed",
                },
                event_id=f"craft-{operation_id}",
            ),
            now=timestamp,
        )


def _required_recipe_name(value: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ItemOperationError("recipe_name_required")
    return value.strip()


def _required_instance_name(value: str) -> str:
    if not isinstance(value, str) or not value.strip() or len(value.strip()) > 100:
        raise ItemOperationError("invalid_instance_name")
    return value.strip()


def _timestamp(now: float | None) -> float:
    timestamp = time.time() if now is None else now
    if not isfinite(timestamp):
        raise ValueError("Crafting timestamp must be finite.")
    return timestamp
