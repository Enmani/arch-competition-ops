import { fileURLToPath } from "node:url";

// Use elapsed setup time and leave the configured tail steps their full timeouts.
export function ingestMinutes(start, now, job, tail) {
  const seconds = (job - tail - 2) * 60 - (now - start);
  return Math.max(0, Math.min(290, Math.floor(seconds / 60)));
}

if (process.argv[1] === fileURLToPath(import.meta.url)) {
  const env = process.env;
  const tail = Number(env.PUSH_MINUTES) + (env.COLLECT_ONLY === "true" ? 0 :
    Number(env.POLISH_MINUTES) + Number(env.SYNC_MINUTES));
  const minutes = ingestMinutes(Number(env.JOB_START_SECONDS), Date.now() / 1000, Number(env.JOB_MINUTES), tail);
  if (!(minutes >= 1)) throw new Error("No ingest time remains before the backup deadline");
  console.log("minutes=" + minutes);
}
