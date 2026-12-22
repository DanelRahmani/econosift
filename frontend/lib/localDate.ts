/** YYYY-MM-DD of a Date in the user's own timezone (toISOString() gives the UTC day). */
export function localDateStr(d: Date = new Date()): string {
  const p = (n: number) => String(n).padStart(2, "0");
  return `${d.getFullYear()}-${p(d.getMonth() + 1)}-${p(d.getDate())}`;
}

/** Minutes New York is behind UTC at instant `d`: 240 in summer time, else 300. */
export function etOffsetMinutes(d: Date): number {
  const hour = Number(
    new Intl.DateTimeFormat("en-US", { timeZone: "America/New_York", hour: "numeric", hourCycle: "h23" }).format(d),
  );
  return ((d.getUTCHours() - hour + 24) % 24) * 60;
}
