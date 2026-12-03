UPDATE item_definitions
SET description = 'A potion that grants a small amount of wisdom when used.'
WHERE item_id = 'wisdom_draught'
  AND description = 'A potion that grants a small amount of wisdom when its reward cooldown allows.';

UPDATE item_recipes
SET description = 'Brew a draught that grants wisdom when used.'
WHERE recipe_id = 'wisdom_draught'
  AND description = 'Brew a draught that grants wisdom when its reward cooldown allows.';
