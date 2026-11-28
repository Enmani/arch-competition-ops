// Wrangler accepts at most 300 MiB per R2 upload. Split the compressed file
// and restore its pieces in pointer order, including older single-object generations.
import { createHash } from "node:crypto";
import { createReadStream, createWriteStream, readFileSync, statSync, writeFileSync } from "node:fs";
import path from "node:path";
import { buffer } from "node:stream/consumers";
import { pipeline } from "node:stream/promises";
import { createGunzip, createGzip } from "node:zlib";

export const MAX_PART_BYTES = 300 * 1024 * 1024;

export function archiveParts(slot) {
  return slot.parts ?? [slot];
}

function sha256(bytes) {
  return createHash("sha256").update(bytes).digest("hex");
}

export async function uploadArchive(context, source, key, partSize) {
  const archive = path.join(context.workDir, "archive.gz");
  await pipeline(createReadStream(source), createGzip({ level: 9 }), createWriteStream(archive));
  const size = statSync(archive).size;
  const parts = [];
  for (let start = 0; start < size; start += partSize) {
    const end = Math.min(size, start + partSize) - 1;
    const bytes = await buffer(createReadStream(archive, { start, end }));
    const single = size <= partSize;
    const objectKey = single ? key : key + ".part" + (parts.length + 1);
    const file = single ? archive : path.join(context.workDir, "part");
    if (!single) writeFileSync(file, bytes);
    context.put(objectKey, file, single ? "application/gzip" : "application/octet-stream");
    parts.push({ key: objectKey, sha256: sha256(bytes), size: bytes.length });
  }
  return parts.length === 1 ? parts[0] : { parts, size };
}

export async function restoreArchive(context, slot, destination) {
  async function* verifiedParts() {
    const file = path.join(context.workDir, "download");
    for (const part of archiveParts(slot)) {
      if (!context.get(part.key, file)) {
        throw new Error(part.key + " is listed in latest.json but is missing from the bucket");
      }
      const bytes = readFileSync(file);
      if (bytes.length !== part.size || sha256(bytes) !== part.sha256) {
        throw new Error(part.key + " does not match the size/sha256 recorded in latest.json");
      }
      yield bytes;
    }
  }
  await pipeline(verifiedParts(), createGunzip(), createWriteStream(destination));
}
