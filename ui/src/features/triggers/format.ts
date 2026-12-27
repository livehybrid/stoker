// Presentational helpers for the Triggers page.

import type { PackOut, TriggerOptions, TriggerOut } from "../../lib/types";
import { formatDuration } from "../format";

type Tone = "green" | "amber" | "red" | "slate";

/** A fire's status as a badge tone: ok / partial / failed. */
export function fireTone(status: string | null | undefined): Tone {
  if (status === "ok") return "green";
  if (status === "partial") return "amber";
  if (status === "failed") return "red";
  return "slate";
}

/** Epoch seconds as a local date and time, to the second. */
export function epochLabel(seconds: number | null | undefined): string {
  if (seconds == null || !Number.isFinite(seconds)) return "—";
  return new Date(seconds * 1000).toLocaleString();
}

/** "all at once", "as recorded", "over 30 s", with where the timeline ends. */
export function describeTiming(options: TriggerOptions): string {
  let spread = "as recorded";
  if (options.window_s === 0) spread = "all at once";
  else if (options.window_s != null) spread = `over ${formatDuration(options.window_s)}`;
  if (options.backdate_s > 0) {
    return `${spread}, ending ${formatDuration(options.backdate_s)} ago`;
  }
  return spread;
}

/** What a trigger sends, in a few words. */
export function describePayload(trigger: TriggerOut): string {
  if (trigger.pack_name) return trigger.pack_name;
  const n = trigger.events_count;
  return `${n} pasted event${n === 1 ? "" : "s"}`;
}

export function packIsRawReplay(pack: PackOut | null | undefined): boolean {
  return (pack?.engines_json ?? []).map(String).includes("rawreplay");
}

export function packIsTriggerTagged(pack: PackOut): boolean {
  return (pack.tags_json ?? []).some((t) => String(t).trim().toLowerCase() === "trigger");
}

/**
 * The call a pipeline makes to fire a trigger. `--fail` matters: a fire HEC
 * refused answers 502, so the step fails instead of passing on a fire that
 * never landed. The token is an API token with the operator role.
 */
export function curlSnippet(name: string): string {
  const origin = typeof window !== "undefined" ? window.location.origin : "";
  return [
    "curl --fail -sS -X POST \\",
    '  -H "Authorization: Bearer $STOKER_TOKEN" \\',
    `  ${origin}/api/triggers/${encodeURIComponent(name)}/fire`,
  ].join("\n");
}
