// Discovers commonly used extended parts from JLCPCB using inventory value
// (stock * price^alpha) as a proxy for working capital tied up / demand.
//
//   node src/discover-common.mjs                  preview top 200 as a table
//   node src/discover-common.mjs --alpha 1        raw stock * price (inventory value)
//   node src/discover-common.mjs --limit 100      cap total results
//   node src/discover-common.mjs --per-category 5 cap picks per category (0 = no cap)
//   node src/discover-common.mjs --min-stock 1000 minimum stockCount filter
//   node src/discover-common.mjs --tier low|high  use lowest or highest qty price break (default: high)
//   node src/discover-common.mjs --format codes   print only LCSC codes (table|codes|json)
//   node src/discover-common.mjs --write          append selected codes to extra-parts.txt
//
// Note: the JLCPCB search API does not expose sales volume; only STOCK_SORT and
// PRICE_SORT are supported. Filtering by category uses `secondSortName` (even
// though response items report the subcategory in `firstSortName`).

import { appendFileSync, existsSync, readFileSync } from 'node:fs';
import { dirname, join } from 'node:path';
import { fileURLToPath } from 'node:url';

import { DEFAULT_QUERY, fetchAllComponents, fetchPage } from './jlc.mjs';
import { tierPrices } from './part-doc.mjs';

const repoRoot = join(dirname(fileURLToPath(import.meta.url)), '..', '..');
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

const DEFAULT_CATEGORIES = [
  'Microcontrollers (MCU/MPU/SOC)',
  'Voltage Regulators - Linear, Low Drop Out (LDO) Regulators',
  'DC-DC Converters',
  'USB Connectors',
  'USB Converters',
  'MOSFETs',
  'Operational Amplifier',
  'Battery Management',
  'ESD and Surge Protection (TVS/ESD)',
  'Schottky Diodes',
  'Switching Diodes',
  'LED Indication - Discrete',
  'Crystals',
  'Inductors (SMD)',
  'Multilayer Ceramic Capacitors MLCC - SMD/SMT',
  'Chip Resistor - Surface Mount',
  'Aluminum Electrolytic Capacitors - SMD',
  'Tantalum Capacitors',
  'Bipolar (BJT)',
  'NOR FLASH',
  'EEPROM',
  'WiFi Modules',
  'Bluetooth Modules',
  'Pin Headers',
  'Tactile Switches',
  'Analog Switches, Multiplexers',
  'Translators, Level Shifters',
  'Current Sense Amplifiers',
  'Digital Isolators',
];

function parseArgs(argv) {
  const opts = {
    limit: 300,
    perCategory: 0,
    minStock: 1000,
    alpha: 1,
    tier: 'high',
    pageSize: 100,
    format: 'table',
    write: false,
    delayMs: 300,
    excludeBasic: true,
  };
  for (let i = 0; i < argv.length; i++) {
    const arg = argv[i];
    if (arg === '--limit') opts.limit = Number(argv[++i]);
    else if (arg === '--per-category') opts.perCategory = Number(argv[++i]);
    else if (arg === '--min-stock') opts.minStock = Number(argv[++i]);
    else if (arg === '--alpha') opts.alpha = Number(argv[++i]);
    else if (arg === '--tier') opts.tier = argv[++i];
    else if (arg === '--page-size') opts.pageSize = Number(argv[++i]);
    else if (arg === '--format') opts.format = argv[++i];
    else if (arg === '--delay-ms') opts.delayMs = Number(argv[++i]);
    else if (arg === '--write') opts.write = true;
    else if (arg === '--include-basic') opts.excludeBasic = false;
    else throw new Error(`unknown flag: ${arg}`);
  }
  return opts;
}

function readExistingExtraCodes(path) {
  if (!existsSync(path)) return new Set();
  return new Set(
    readFileSync(path, 'utf8')
      .split('\n')
      .map((line) => line.split('#')[0].trim().toUpperCase())
      .filter((code) => code && /^C\d+$/.test(code))
  );
}

function pickPrice(item, tier) {
  const tiers = tierPrices(item);
  if (tiers.length === 0) return 0;
  return tier === 'low' ? tiers[0].price : tiers[tiers.length - 1].price;
}

function trunc(str, max) {
  const s = String(str ?? '');
  return s.length > max ? `${s.slice(0, max - 2)}..` : s;
}

const opts = parseArgs(process.argv.slice(2));
const extraPath = join(repoRoot, 'extra-parts.txt');
const exclude = readExistingExtraCodes(extraPath);

if (opts.excludeBasic) {
  console.error('[discover] loading basic + preferred parts to exclude...');
  const { components } = await fetchAllComponents(DEFAULT_QUERY, { delayMs: opts.delayMs });
  for (const c of components) exclude.add(c.componentCode.toUpperCase());
  console.error(`[discover] excluding ${exclude.size} already-tracked codes`);
}

const candidates = new Map();
for (const cat of DEFAULT_CATEGORIES) {
  const query = {
    ...DEFAULT_QUERY,
    componentLibraryType: 'expand',
    preferredComponentFlag: false,
    stockFlag: true,
    stockSort: null,
    secondSortName: cat,
    sortMode: 'STOCK_SORT',
    sortAsc: false,
  };
  const resp = await fetchPage(query, 1, opts.pageSize);
  const list = resp.data.componentPageInfo.list ?? [];
  for (const item of list) {
    const code = item.componentCode?.toUpperCase();
    if (!code || exclude.has(code) || candidates.has(code)) continue;
    const stock = item.stockCount ?? 0;
    const price = pickPrice(item, opts.tier);
    if (stock < opts.minStock || !(price > 0)) continue;
    candidates.set(code, {
      code,
      model: item.componentModelEn ?? '',
      brand: item.componentBrandEn ?? '',
      category: item.firstSortName ?? cat,
      package: item.componentSpecificationEn ?? '',
      stock,
      price,
      inventoryValue: stock * price,
      score: stock * price ** opts.alpha,
    });
  }
  await sleep(opts.delayMs);
}

const ranked = [...candidates.values()].sort((a, b) => b.score - a.score);
const selected = [];
const perCatCount = new Map();
for (const part of ranked) {
  if (selected.length >= opts.limit) break;
  const count = perCatCount.get(part.category) ?? 0;
  if (opts.perCategory > 0 && count >= opts.perCategory) continue;
  perCatCount.set(part.category, count + 1);
  selected.push(part);
}

console.error(
  `[discover] ${candidates.size} candidates -> selected ${selected.length} ` +
    `(alpha=${opts.alpha}, minStock=${opts.minStock}, perCategory=${opts.perCategory || 'unlimited'}, tier=${opts.tier})`
);

if (opts.format === 'json') {
  console.log(JSON.stringify(selected, null, 2));
} else if (opts.format === 'codes') {
  for (const p of selected) console.log(p.code);
} else {
  console.log(
    `${'#'.padStart(3)}  ${'Code'.padEnd(10)} ${'Model'.padEnd(24)} ${'Brand'.padEnd(12)} ${'Category'.padEnd(28)} ${'Stock'.padStart(10)} ${'Price'.padStart(8)} ${'Value $'.padStart(10)}`
  );
  selected.forEach((p, i) => {
    console.log(
      `${String(i + 1).padStart(3)}  ${p.code.padEnd(10)} ${trunc(p.model, 24).padEnd(24)} ${trunc(p.brand, 12).padEnd(12)} ${trunc(p.category, 28).padEnd(28)} ${p.stock.toLocaleString('en-US').padStart(10)} ${p.price.toFixed(4).padStart(8)} ${Math.round(p.inventoryValue).toLocaleString('en-US').padStart(10)}`
    );
  });

  const counts = new Map();
  for (const p of selected) counts.set(p.category, (counts.get(p.category) ?? 0) + 1);
  const sortedCounts = [...counts.entries()].sort((a, b) => b[1] - a[1]);
  const maxCount = sortedCounts[0]?.[1] ?? 1;
  console.log('\nBy category:');
  for (const [cat, count] of sortedCounts) {
    const bar = '█'.repeat(Math.max(1, Math.round((count / maxCount) * 32)));
    const pct = ((count / selected.length) * 100).toFixed(1).padStart(4);
    console.log(`  ${String(count).padStart(3)} (${pct}%)  ${bar.padEnd(32)}  ${cat}`);
  }
}

if (opts.write) {
  const date = new Date().toISOString().slice(0, 10);
  const lines = [
    '',
    `# Added by discover-common.mjs on ${date} (alpha=${opts.alpha}, minStock=${opts.minStock}, perCategory=${opts.perCategory || 'none'}, tier=${opts.tier})`,
    ...selected.map((p) => `${p.code}  # ${p.model} (${p.category})`),
    '',
  ];
  appendFileSync(extraPath, lines.join('\n'), 'utf8');
  console.error(`[discover] appended ${selected.length} codes to ${extraPath}`);
}
