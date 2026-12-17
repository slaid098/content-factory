/** Date, countdown and archive-expiry formatting for the mockup layout. */

function pad(value: number): string {
  return String(value).padStart(2, "0");
}

function validDate(iso: string | number): Date | null {
  const date = new Date(iso);
  return Number.isNaN(date.getTime()) ? null : date;
}

/** Format an API moment as ``DD.MM.YYYY, HH:MM`` in local time. */
export function formatDateTime(iso: string | number): string {
  const date = validDate(iso);
  if (date === null) {
    return "—";
  }
  const day = pad(date.getDate());
  const month = pad(date.getMonth() + 1);
  const hours = pad(date.getHours());
  const minutes = pad(date.getMinutes());
  return `${day}.${month}.${date.getFullYear()}, ${hours}:${minutes}`;
}

/** Format an API moment as the compact ``DD.MM, HH:MM`` of the mockup. */
export function formatShortDateTime(iso: string | number): string {
  const date = validDate(iso);
  if (date === null) {
    return "—";
  }
  const day = pad(date.getDate());
  const month = pad(date.getMonth() + 1);
  const hours = pad(date.getHours());
  const minutes = pad(date.getMinutes());
  return `${day}.${month}, ${hours}:${minutes}`;
}

/** Format milliseconds left until expiry the way the approved mockup does. */
export function formatLeft(ms: number): string {
  if (!Number.isFinite(ms) || ms <= 0) {
    return "истёк";
  }
  const totalMinutes = Math.floor(ms / 60000);
  const hours = Math.floor(totalMinutes / 60);
  const minutes = totalMinutes % 60;
  return `через ${hours} ч ${pad(minutes)} мин`;
}

/** Recompute the time left from an API expiry moment, never from a stored label. */
export function formatRemaining(expiresAt: string | number, now = Date.now()): string {
  const target = typeof expiresAt === "number" ? expiresAt : Date.parse(expiresAt);
  if (!Number.isFinite(target)) {
    return "истёк";
  }
  return formatLeft(target - now);
}

/** Parse an expiry moment into epoch milliseconds, or 0 for an invalid value. */
export function expiryTarget(expiresAt: string | number): number {
  const target = typeof expiresAt === "number" ? expiresAt : Date.parse(expiresAt);
  return Number.isFinite(target) ? target : 0;
}
