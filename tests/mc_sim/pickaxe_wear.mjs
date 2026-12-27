// Tier-1 used to omit durabilityUsed on new items. Only complete that
// simulated inventory model. Leave real snapshots and native wear untouched.
import { pathToFileURL } from 'node:url';
import { dirname, join } from 'node:path';

const dir = dirname(process.argv[1]);
const { SimWorldHarness } = await import(pathToFileURL(join(dir, 'sim_bot.mjs')));
const create = SimWorldHarness.prototype.createBot;
const modeled = new WeakSet();

function initialize(item, used = 0) {
  if (item && !('durabilityUsed' in item) && !item.nbt) {
    item.durabilityUsed = used;
    modeled.add(item);
  }
}

// Tier-1 creates items synchronously, hotbar first, then backpack. Its
// items() returns them in the opposite order. Observe only new allocations
// during setup/crafting and restore the factory before yielding to the loop.
function capturePickaxes(inventory, items, operation) {
  const make = inventory.makeItem;
  inventory.makeItem = function (...args) {
    const item = make.apply(this, args);
    if (item.name.endsWith('_pickaxe')) items.push(item);
    return item;
  };
  try {
    return operation();
  } finally {
    inventory.makeItem = make;
  }
}

SimWorldHarness.prototype.createBot = function (...args) {
  const initial = [];
  const bot = capturePickaxes(this.inventory, initial, () => create.apply(this, args));
  // Only initial equipment and crafting have known wear. A legacy chest
  // withdrawal or death drop supplies just a name and count. Keep that
  // durability unknown instead of inadvertently repairing the tool.
  for (const spec of this._initialSpec.items || []) {
    if (!spec.name.endsWith('_pickaxe')) continue;
    for (let n = 0; n < (spec.count ?? 1); n++) {
      const index = initial.findIndex(item => item.name === spec.name);
      if (index < 0) break;
      initialize(initial.splice(index, 1)[0], spec.durabilityUsed);
    }
  }
  const craft = bot.craft;
  bot.craft = async (recipe, batches = 1, ...rest) => {
    const outputs = [];
    const result = await capturePickaxes(this.inventory, outputs,
      () => craft.call(bot, recipe, batches, ...rest));
    // craft() also steps the world once. A dropped tool picked up on that
    // tick is not a recipe output, even when it has the same item type.
    const count = Math.max(1, Math.floor(batches)) * recipe.result.count;
    for (const item of outputs.slice(0, count)) {
      if (item.type === recipe.result.id) initialize(item);
    }
    return result;
  };
  const dig = bot.dig;
  bot.dig = async (block, ...rest) => {
    const tool = bot.heldItem;
    const result = await dig.call(bot, block, ...rest);
    if (modeled.has(tool) && block.hardness !== 0 && this.inventory.slots[tool.slot] === tool) {
      const max = this.registry.items[tool.type].maxDurability;
      if (++tool.durabilityUsed >= max) {
        this.inventory.consumeFromSlot(tool.slot, 1);
        bot._syncHeldAndEquipment();
      }
    }
    return result;
  };
  return bot;
};
