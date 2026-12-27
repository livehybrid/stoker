// What a trigger would send: totals, where the events land in time, the
// metadata they carry and the first few events. Nothing is sent to make this.

import type { TriggerPreview } from "../../lib/types";
import { Callout, Label, Mono, Muted, Pre, Stack, Stat, StatRow } from "../../components/text";
import { formatBytes, formatDuration } from "../format";
import { epochLabel } from "./format";

const KIND: Record<string, string> = {
  replay: "recorded capture",
  rendered: "rendered from samples",
  inline: "pasted events",
};

export function PreviewPanel({ preview }: { preview: TriggerPreview }) {
  const meta = ["index", "sourcetype", "source", "host"] as const;
  const shown = preview.events.length;
  return (
    <Stack $gap="medium">
      <StatRow>
        <Stat>
          <Label>Sends</Label>
          <span>
            {preview.events_total} event{preview.events_total === 1 ? "" : "s"} ·{" "}
            {formatBytes(preview.bytes_total)}
          </span>
        </Stat>
        <Stat>
          <Label>From</Label>
          <span>
            {preview.payload} <Muted>({KIND[preview.kind] ?? preview.kind})</Muted>
          </span>
        </Stat>
        <Stat>
          <Label>Event times, if fired now</Label>
          <span>
            {preview.earliest_s === preview.latest_s
              ? epochLabel(preview.latest_s)
              : `${epochLabel(preview.earliest_s)} to ${epochLabel(preview.latest_s)}`}
          </span>
        </Stat>
        {preview.recorded_span_s != null && preview.recorded_span_s > 0 && (
          <Stat>
            <Label>Recorded over</Label>
            <span>{formatDuration(preview.recorded_span_s)}</span>
          </Stat>
        )}
        {meta.map((key) => (
          <Stat key={key}>
            <Label>{key}</Label>
            {preview.meta[key] ? <Mono>{preview.meta[key]}</Mono> : <Muted>token default</Muted>}
          </Stat>
        ))}
      </StatRow>

      {preview.notes.map((note) => (
        <Callout key={note} $tone="warning">
          {note}
        </Callout>
      ))}

      <Stack>
        <Label>
          {shown < preview.events_total
            ? `First ${shown} of ${preview.events_total} events`
            : "Events"}
        </Label>
        <Pre>
          {preview.events
            .map((e) => `${new Date(e.time_s * 1000).toLocaleTimeString()}  ${e.event}`)
            .join("\n")}
        </Pre>
      </Stack>
    </Stack>
  );
}
