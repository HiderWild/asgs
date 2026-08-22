/**
 * Time and value formatting shared by every page.
 *
 * The committed read model carries no timestamps of its own, so only the local
 * read-completion time is real. Every helper treats a missing value as "当前快照
 * 未提供" instead of fabricating a timestamp.
 */

const NOT_PROVIDED = "当前快照未提供";

const pad = (value) => String(value).padStart(2, "0");

/** Local clock time, HH:MM:SS — the only timestamp the read model supplies. */
export function formatClock(date = new Date()) {
  return `${pad(date.getHours())}:${pad(date.getMinutes())}:${pad(date.getSeconds())}`;
}

/** Full local timestamp, YYYY-MM-DD HH:MM:SS. */
export function formatDateTime(date = new Date()) {
  const month = pad(date.getMonth() + 1);
  const day = pad(date.getDate());
  return `${date.getFullYear()}-${month}-${day} ${formatClock(date)}`;
}

/**
 * Render a raw timestamp (epoch seconds or an ISO string) with a clear label
 * when the backend does not supply one. Kept defensive so a future backend
 * timestamp lights up without code changes.
 */
export function formatProvidedTime(value, { date = new Date() } = {}) {
  if (value === null || value === undefined || value === "") return NOT_PROVIDED;
  let instant;
  if (typeof value === "number") instant = new Date(value * 1000);
  else if (typeof value === "string" && /^\d+$/.test(value)) instant = new Date(Number(value) * 1000);
  else instant = new Date(value);
  if (Number.isNaN(instant.getTime())) return NOT_PROVIDED;
  return formatDateTime(instant);
}

/** "当前快照未提供" for a field the committed read model does not carry. */
export function notProvided() {
  return NOT_PROVIDED;
}

/** Short human phrase for a quantity, e.g. 3 → "3 项". */
export function countLabel(value, unit = "项") {
  const n = Number(value) || 0;
  return `${n} ${unit}`;
}

/** "43%" — an honest rounded percentage; a non-finite ratio renders "—". */
export function percentLabel(ratio) {
  if (!Number.isFinite(ratio)) return "—";
  return `${Math.round(ratio * 100)}%`;
}
