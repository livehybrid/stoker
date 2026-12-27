// The outcome of one fire: what was sent, where it landed in the index and in
// time, and the search that finds exactly those events.

import type { TriggerFireOut } from "../../lib/types";
import { Badge } from "../../components/Badge";
import { Callout, Inline, Label, Mono, Muted, Pre, Stack, Stat, StatRow, Strong } from "../../components/text";
import { CopyButton } from "../ui/CopyButton";
import { absoluteTime, formatBytes, relativeTime } from "../format";
import { epochLabel, fireTone } from "./format";

export function FireResult({ fire }: { fire: TriggerFireOut }) {
  const landed = [
    ["index", fire.index],
    ["sourcetype", fire.sourcetype],
    ["source", fire.source],
    ["host", fire.host],
  ] as const;
  return (
    <Stack $gap="medium">
      <Inline>
        <Badge tone={fireTone(fire.status)}>{fire.status}</Badge>
        <Strong>
          {fire.events_sent} of {fire.events_total} events accepted
        </Strong>
        <Muted>
          by {fire.target ?? "the target"}
          {fire.duration_ms != null ? ` in ${Math.round(fire.duration_ms)} ms` : ""}
          {" · "}
          <span title={absoluteTime(fire.fired_at)}>{relativeTime(fire.fired_at)}</span>
          {fire.fired_by ? ` by ${fire.fired_by}` : ""}
        </Muted>
      </Inline>

      {fire.error && (
        <Callout $tone="error">
          {fire.error}
          {fire.status === "partial" &&
            " The events before the refusal were indexed; firing again sends all of them again."}
        </Callout>
      )}

      <StatRow>
        {landed.map(([key, value]) => (
          <Stat key={key}>
            <Label>{key}</Label>
            {value ? <Mono>{value}</Mono> : <Muted>token default</Muted>}
          </Stat>
        ))}
        <Stat>
          <Label>Event times</Label>
          <span>
            {fire.earliest_s == null
              ? "—"
              : fire.earliest_s === fire.latest_s
                ? epochLabel(fire.latest_s)
                : `${epochLabel(fire.earliest_s)} to ${epochLabel(fire.latest_s)}`}
          </span>
        </Stat>
        <Stat>
          <Label>Size</Label>
          <span>{formatBytes(fire.bytes_sent)}</span>
        </Stat>
      </StatRow>

      {fire.search && fire.events_sent > 0 && (
        <Stack>
          <Inline>
            <Label>Find these events</Label>
            <CopyButton value={fire.search} label="Copy search" />
          </Inline>
          <Pre>{fire.search}</Pre>
          {!fire.tagged && (
            <Muted $small>
              This fire was not tagged, so the search narrows by metadata and
              time and may match other events in the same window.
            </Muted>
          )}
        </Stack>
      )}
    </Stack>
  );
}
