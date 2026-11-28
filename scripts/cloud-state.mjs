// Keeps the worker's SQLite state in a PRIVATE Cloudflare R2 bucket between cloud runs.
//
//   node scripts/cloud-state.mjs pull [--force] [--generation <id>]
//   node scripts/cloud-state.mjs push [--init] [--force]
//   node scripts/cloud-state.mjs stats
//
// The state is data/competitions.sqlite (notice ledger + paid-assessment cache) plus
// data/geocoding-cache.json. Losing it, or starting from an empty database, means paying for
// every assessment again, so:
//   - `pull` fails loudly when the bucket holds no state; only `push --init` creates the first one.
//   - `pull` and `push` refuse to replace newer-looking state (more registered notices) with older
//     state unless --force.
// Objects: state/<UTC timestamp>/competitions.sqlite.gz, state/<UTC timestamp>/geocoding-cache.json.gz
// and the small pointer latest.json (written last, so a half-finished push never becomes "latest").
// The newest KEEP_GENERATIONS generations are kept while their archives fit STATE_BYTES_BUDGET.
// wrangler has no `r2 object list`, so latest.json also carries the generation index.
//
// Output is counts only: never file contents, never environment values (logs of a public repo are
// world-readable). Environment: ARCH_STATE_BUCKET (default arch-competition-state),
// ARCH_COMPETITION_OPS_DB, ARCH_WRANGLER_CMD (see lib/wrangler.mjs), CLOUDFLARE_API_TOKEN and
// CLOUDFLARE_ACCOUNT_ID.

import {
  copyFileSync,
  existsSync,
  mkdirSync,
  mkdtempSync,
  readFileSync,
  realpathSync,
  renameSync,
  rmSync,
  writeFileSync,
} from "node:fs";
import { tmpdir } from "node:os";
import path from "node:path";
import { fileURLToPath } from "node:url";

import Database from "better-sqlite3";

import { resolveDatabasePath } from "./export-d1-data.mjs";
import { utcTimestamp } from "./lib/d1-sync/batching.mjs";
import { archiveParts, MAX_PART_BYTES, restoreArchive, uploadArchive } from "./lib/state-archive.mjs";
import { assertCloudflareCredentials, describeFailure, resolveWrangler, runWrangler } from "./lib/wrangler.mjs";

export const DEFAULT_BUCKET = "arch-competition-state";
export const BUCKET_ENV_VAR = "ARCH_STATE_BUCKET";
export const KEEP_GENERATIONS = 14;
// R2's free tier stores 10 GB per account. A growing database drops the oldest generations once the
// kept archives would pass this budget, so the history shortens instead of the bill growing. The
// newest MIN_GENERATIONS stay regardless, so a damaged latest generation can still be rolled back.
export const STATE_BYTES_BUDGET = 5 * 1024 ** 3;
const MIN_GENERATIONS = 2;
export const POINTER_KEY = "latest.json";
const DB_FILE = "competitions.sqlite";
const GEOCODE_FILE = "geocoding-cache.json";
const COUNTED_TABLES = ["competitions", "items", "ai_screening_results", "ai_screening_runs"];
const KEY_PATTERN = /^state\/[0-9A-Za-z-]+\/[0-9A-Za-z._-]+$/;
const BUCKET_PATTERN = /^[a-z0-9][a-z0-9-]{1,61}[a-z0-9]$/;
const MISSING_OBJECT_PATTERN = /does not exist|not found|NoSuchKey|10007/i;

const REPO_ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..");

export const USAGE = `Usage: node scripts/cloud-state.mjs <pull|push|stats> [options]

  pull                 download the newest state generation and restore data/competitions.sqlite
                       (and geocoding-cache.json). Fails when the bucket has no state.
  push                 snapshot the local database, check it, upload it as a new generation and
                       prune generations beyond the newest ${KEEP_GENERATIONS} or the storage budget.
  stats                print row counts of the local database (key=value lines).

Options:
  --init               push only: create the very first generation (refused when state exists).
  --force              skip the "fewer registered notices" refusal (and --init on existing state).
  --generation <id>    pull only: restore an older generation listed in latest.json.
  --bucket <name>      R2 bucket (default ${DEFAULT_BUCKET}, or ${BUCKET_ENV_VAR}).
`;

export class StateError extends Error {}

export function parseArgs(argv) {
  const options = { command: null, init: false, force: false, generation: null, bucket: null, help: false };
  for (let index = 0; index < argv.length; index += 1) {
    const arg = argv[index];
    if (arg === "--init") {
      options.init = true;
    } else if (arg === "--force") {
      options.force = true;
    } else if (arg === "--help" || arg === "-h") {
      options.help = true;
    } else if (arg === "--generation" || arg === "--bucket") {
      const value = argv[index + 1];
      if (!value || value.startsWith("--")) {
        throw new StateError(`${arg} requires a value`);
      }
      options[arg.slice(2)] = value;
      index += 1;
    } else if (!arg.startsWith("--") && options.command === null) {
      options.command = arg;
    } else {
      throw new StateError(`Unknown argument: ${arg}`);
    }
  }
  if (!options.help) {
    if (!["pull", "push", "stats"].includes(options.command)) {
      throw new StateError("The first argument must be pull, push or stats");
    }
    if (options.init && options.command !== "push") {
      throw new StateError("--init applies to push only");
    }
    if (options.generation && options.command !== "pull") {
      throw new StateError("--generation applies to pull only");
    }
  }
  return options;
}

// -- SQLite helpers ----------------------------------------------------------------------------

function tableExists(database, table) {
  return database.prepare("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?").get(table) !== undefined;
}

/** Row counts per table (0 for a table that does not exist yet). */
export function readCounts(dbPath) {
  const database = new Database(dbPath, { fileMustExist: true });
  try {
    const counts = {};
    for (const table of COUNTED_TABLES) {
      counts[table] = tableExists(database, table)
        ? Number(database.prepare(`SELECT COUNT(*) AS n FROM "${table}"`).get().n)
        : 0;
    }
    if (!tableExists(database, "items")) {
      const old = ["notice_backlog", "ai_notice_ledger"].filter(name => tableExists(database, name));
      counts.items = Math.max(0, ...old.map(name => database.prepare('SELECT count(*) AS n FROM ' + name).get().n));
    }
    counts.backlog_removed = tableExists(database, "backlog_retention")
      ? Number(database.prepare("SELECT removed FROM backlog_retention WHERE id=1").get()?.removed ?? 0) : 0;
    return counts;
  } finally {
    database.close();
  }
}

function assertIntegrity(dbPath, label) {
  const database = new Database(dbPath, { fileMustExist: true });
  try {
    const result = database.pragma("integrity_check", { simple: true });
    if (result !== "ok") {
      throw new StateError(`${label}: PRAGMA integrity_check failed`);
    }
  } finally {
    database.close();
  }
}

/**
 * Consistent, compacted copy (VACUUM INTO); a live database file is never copied. Text blanked by
 * retention leaves free pages that still hold it, and a page-by-page copy would upload them again.
 */
function snapshotDatabase(dbPath, snapshotPath) {
  const database = new Database(dbPath, { fileMustExist: true });
  try {
    database.prepare("VACUUM INTO ?").run(snapshotPath);
  } finally {
    database.close();
  }
}

// -- R2 access through wrangler ----------------------------------------------------------------

function createContext({ env, repoRoot, bucket, log, workDir }) {
  const wrangler = resolveWrangler(env, repoRoot);
  assertCloudflareCredentials(wrangler, env);
  if (!BUCKET_PATTERN.test(bucket)) {
    throw new StateError("Invalid bucket name");
  }
  const run = (args) => runWrangler(wrangler, args, { env, repoRoot });
  return {
    bucket,
    log,
    workDir,
    put(key, filePath, contentType) {
      const result = run(["r2", "object", "put", `${bucket}/${key}`, "--remote", "--file", filePath, "--content-type", contentType]);
      if (!result.ok) {
        throw new StateError(`upload of ${key} failed: ${describeFailure(result, env)}`);
      }
    },
    /** Returns false when the object does not exist; throws on any other failure. */
    get(key, filePath) {
      const result = run(["r2", "object", "get", `${bucket}/${key}`, "--remote", "--file", filePath]);
      if (result.ok) {
        return existsSync(filePath);
      }
      if (MISSING_OBJECT_PATTERN.test(`${result.stderr}\n${result.stdout}`)) {
        return false;
      }
      throw new StateError(`download of ${key} failed: ${describeFailure(result, env)}`);
    },
    remove(key) {
      const result = run(["r2", "object", "delete", `${bucket}/${key}`, "--remote"]);
      return result.ok ? null : describeFailure(result, env);
    },
  };
}

function assertKey(key) {
  if (typeof key !== "string" || !KEY_PATTERN.test(key)) {
    throw new StateError("latest.json holds an invalid object key");
  }
}

function itemCount(counts) {
  return (counts.items ?? Math.max(counts.ai_notice_ledger ?? 0, counts.notice_backlog ?? 0)) + (counts.backlog_removed ?? 0);
}

function validatePointer(pointer) {
  if (!pointer || ![1, 2].includes(pointer.version) || typeof pointer.generation !== "string") {
    throw new StateError("latest.json has an unexpected format");
  }
  pointer.history ??= [];
  if (!Number.isInteger(pointer.counts?.items ?? pointer.counts?.ai_notice_ledger)) {
    throw new StateError("latest.json has no notice count");
  }
  for (const entry of [pointer, ...(pointer.history ?? [])]) {
    for (const slot of [entry.db, ...(entry.geocode ? [entry.geocode] : [])]) {
      if (!slot || (slot.parts && (!Array.isArray(slot.parts) || !slot.parts.length))) {
        throw new StateError("latest.json holds an invalid archive");
      }
      for (const part of archiveParts(slot)) assertKey(part.key);
    }
  }
  return pointer;
}

/** latest.json, or null when the bucket has none. */
function fetchPointer(context) {
  const target = path.join(context.workDir, "latest.json");
  if (!context.get(POINTER_KEY, target)) {
    return null;
  }
  try {
    return validatePointer(JSON.parse(readFileSync(target, "utf8")));
  } catch (error) {
    throw error instanceof StateError ? error : new StateError("latest.json is not valid JSON");
  }
}

function formatCounts(counts) {
  return COUNTED_TABLES.map((table) => `${table}=${counts[table]}`).join(" ");
}

// -- commands ----------------------------------------------------------------------------------

function generationBytes(generation) {
  return [generation.db, generation.geocode].filter(Boolean).reduce((total, slot) => total + (slot.size ?? 0), 0);
}

/** How many of the newest generations to keep (see STATE_BYTES_BUDGET). */
export function keptGenerations(generations, budget) {
  let total = 0;
  let count = 0;
  for (const generation of generations.slice(0, KEEP_GENERATIONS)) {
    total += generationBytes(generation);
    if (count >= MIN_GENERATIONS && total > budget) {
      break;
    }
    count += 1;
  }
  return count;
}

async function push({ context, dbPath, options, now, partSize, budget }) {
  if (!existsSync(dbPath)) {
    throw new StateError("No local database to push");
  }
  const pointer = fetchPointer(context);
  if (pointer === null && !options.init) {
    throw new StateError("The bucket holds no state; refusing to create one. Seed it once with: push --init");
  }
  if (pointer !== null && options.init && !options.force) {
    throw new StateError(`State already exists (generation ${pointer.generation}); --init is only for the first generation`);
  }

  const snapshotPath = path.join(context.workDir, DB_FILE);
  snapshotDatabase(dbPath, snapshotPath);
  assertIntegrity(snapshotPath, "snapshot");
  const counts = readCounts(snapshotPath);
  if (pointer && !options.force && itemCount(counts) < itemCount(pointer.counts)) {
    throw new StateError("Refusing to push: items have been lost outside recorded retention.");
  }

  // A generation id never repeats: bump by a second until it is unused.
  const used = new Set([pointer?.generation, ...(pointer?.history ?? []).map((entry) => entry.generation)]);
  let stamp = new Date(now);
  while (used.has(utcTimestamp(stamp))) {
    stamp = new Date(stamp.getTime() + 1000);
  }
  const generation = utcTimestamp(stamp);

  const files = [{ name: DB_FILE, source: snapshotPath, slot: "db" }];
  const geocodePath = path.join(path.dirname(dbPath), GEOCODE_FILE);
  if (existsSync(geocodePath)) {
    files.push({ name: GEOCODE_FILE, source: geocodePath, slot: "geocode" });
  }
  const entry = { generation, createdAt: stamp.toISOString(), counts };
  for (const file of files) {
    const key = "state/" + generation + "/" + file.name + ".gz";
    entry[file.slot] = await uploadArchive(context, file.source, key, partSize);
  }

  const generations = [entry, ...(pointer ? [stripHistory(pointer), ...pointer.history] : [])];
  const keep = keptGenerations(generations, budget);
  const kept = generations.slice(0, keep);
  const dropped = generations.slice(keep);
  const version = kept.some(g => g.db.parts || g.geocode?.parts) ? 2 : 1;
  const nextPointer = { version, ...kept[0], history: kept.slice(1) };
  const pointerPath = path.join(context.workDir, "latest.next.json");
  writeFileSync(pointerPath, `${JSON.stringify(nextPointer, null, 2)}\n`, "utf8");
  context.put(POINTER_KEY, pointerPath, "application/json");

  // Pruning comes after the new pointer is live; a failed delete only leaves an unreferenced object.
  let deleted = 0;
  for (const old of dropped) {
    for (const slot of [old.db, old.geocode].filter(Boolean).flatMap(archiveParts)) {
      const failure = context.remove(slot.key);
      if (failure === null) {
        deleted += 1;
      } else {
        context.log(`[WARN] could not delete ${slot.key}: ${failure}`);
      }
    }
  }
  context.log(
    `Pushed generation ${generation} to ${context.bucket} (${files.reduce((n, f) => n + archiveParts(entry[f.slot]).length, 0)} object(s), ` +
      `${entry.db.size} bytes gz; ${formatCounts(counts)}); kept ${kept.length} generation(s) ` +
      `(${kept.reduce((total, g) => total + generationBytes(g), 0)} bytes), deleted ${deleted} object(s).`,
  );
}

function stripHistory(pointer) {
  const { version: _version, history: _history, ...entry } = pointer;
  return entry;
}

async function pull({ context, dbPath, options }) {
  const pointer = fetchPointer(context);
  if (pointer === null) {
    throw new StateError(
      `The bucket ${context.bucket} holds no state. Refusing to continue with an empty database ` +
        "(every paid assessment would be bought again). Seed it from a local database with: push --init",
    );
  }
  const entry = options.generation
    ? [stripHistory(pointer), ...pointer.history].find((candidate) => candidate.generation === options.generation)
    : stripHistory(pointer);
  if (!entry) {
    throw new StateError(`Generation ${options.generation} is not in latest.json`);
  }

  const stagedDb = path.join(context.workDir, `restore-${DB_FILE}`);
  await restoreArchive(context, entry.db, stagedDb);
  assertIntegrity(stagedDb, "downloaded database");
  const counts = readCounts(stagedDb);

  if (existsSync(dbPath) && !options.force) {
    let localLedger;
    try {
      localLedger = itemCount(readCounts(dbPath));
    } catch {
      throw new StateError("The local database is unreadable; use --force to replace it");
    }
    if (localLedger > itemCount(counts)) {
      throw new StateError(
        `Refusing to overwrite: the local registry has ${localLedger} rows, ` +
          `the pulled generation ${entry.generation} has ${itemCount(counts)}. Use --force to replace it.`,
      );
    }
  }
  const geocode = path.join(context.workDir, GEOCODE_FILE);
  if (entry.geocode) {
    await restoreArchive(context, entry.geocode, geocode);
  }

  mkdirSync(path.dirname(dbPath), { recursive: true });
  const pendingPath = `${dbPath}.restore`;
  copyFileSync(stagedDb, pendingPath);
  // Sidecars of the replaced database must not be applied to the restored one.
  for (const suffix of ["-wal", "-shm", "-journal"]) {
    rmSync(`${dbPath}${suffix}`, { force: true });
  }
  renameSync(pendingPath, dbPath);
  if (entry.geocode) {
    copyFileSync(geocode, path.join(path.dirname(dbPath), GEOCODE_FILE));
  }
  context.log(`Restored generation ${entry.generation} from ${context.bucket} (${formatCounts(counts)}).`);
}

function stats({ dbPath, log, now }) {
  if (!existsSync(dbPath)) {
    throw new StateError("No local database");
  }
  const counts = readCounts(dbPath);
  for (const table of COUNTED_TABLES) {
    log(`${table}=${counts[table]}`);
  }
  const database = new Database(dbPath, { fileMustExist: true });
  try {
    if (tableExists(database, "ai_screening_runs")) {
      const today = now.toISOString().slice(0, 10);
      const cost = database
        .prepare("SELECT COALESCE(SUM(cost_usd), 0) AS usd FROM ai_screening_runs WHERE substr(started_at, 1, 10) = ?")
        .get(today).usd;
      log(`ai_cost_usd_today=${Number(cost).toFixed(4)}`);
    }
  } finally {
    database.close();
  }
}

export async function main(
  argv = process.argv.slice(2),
  env = process.env,
  { log = console.log, repoRoot = REPO_ROOT, now = new Date(), partSize = MAX_PART_BYTES, budget = STATE_BYTES_BUDGET } = {},
) {
  let workDir = null;
  try {
    const options = parseArgs(argv);
    if (options.help) {
      log(USAGE);
      return 0;
    }
    const dbPath = resolveDatabasePath(env, repoRoot);
    if (options.command === "stats") {
      stats({ dbPath, log, now });
      return 0;
    }
    workDir = mkdtempSync(path.join(tmpdir(), "arch-cloud-state-"));
    const bucket = options.bucket ?? (env[BUCKET_ENV_VAR]?.trim() || DEFAULT_BUCKET);
    const context = createContext({ env, repoRoot, bucket, log, workDir });
    if (options.command === "push") {
      await push({ context, dbPath, options, now, partSize, budget });
    } else {
      await pull({ context, dbPath, options });
    }
    return 0;
  } catch (error) {
    console.error(error instanceof StateError ? `cloud-state: ${error.message}` : `cloud-state failed: ${error.message}`);
    return 1;
  } finally {
    if (workDir) {
      rmSync(workDir, { recursive: true, force: true });
    }
  }
}

function isEntrypoint() {
  if (!process.argv[1]) {
    return false;
  }
  try {
    return realpathSync(process.argv[1]) === realpathSync(fileURLToPath(import.meta.url));
  } catch {
    return false;
  }
}

if (isEntrypoint()) {
  process.exitCode = await main();
}
