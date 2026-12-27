// A saved trigger's details, in a dialog: what it would send right now, the
// call that fires it from a pipeline, and its fire history.

import { useQuery } from "@tanstack/react-query";

import { api } from "../../lib/api";
import type { TriggerFireOut, TriggerOut } from "../../lib/types";
import { Badge } from "../../components/Badge";
import { Button } from "../../components/Button";
import { ErrorState, LoadingState } from "../../components/States";
import { Table, type Column } from "../../components/Table";
import { Inline, Label, Muted, Pre, Stack } from "../../components/text";
import { CopyButton } from "../ui/CopyButton";
import { Modal } from "../ui/Modal";
import { absoluteTime, relativeTime } from "../format";
import { curlSnippet, epochLabel, fireTone } from "./format";
import { PreviewPanel } from "./PreviewPanel";

const COLUMNS: Column<TriggerFireOut>[] = [
  {
    key: "when",
    header: "Fired",
    cell: (f) => <span title={absoluteTime(f.fired_at)}>{relativeTime(f.fired_at)}</span>,
  },
  { key: "by", header: "By", cell: (f) => f.fired_by ?? <Muted>—</Muted> },
  {
    key: "status",
    header: "Result",
    cell: (f) => (
      <Stack>
        <Inline>
          <Badge tone={fireTone(f.status)}>{f.status}</Badge>
          <span>
            {f.events_sent}/{f.events_total}
          </span>
        </Inline>
        {f.error && <Muted $small>{f.error}</Muted>}
      </Stack>
    ),
  },
  { key: "target", header: "Target", cell: (f) => f.target ?? <Muted>—</Muted> },
  {
    key: "times",
    header: "Events end at",
    cell: (f) => (f.latest_s != null ? epochLabel(f.latest_s) : <Muted>—</Muted>),
  },
  {
    key: "search",
    header: "",
    align: "right",
    cell: (f) =>
      f.search && f.events_sent > 0 ? (
        <CopyButton value={f.search} label="Copy search" />
      ) : null,
  },
];

export function TriggerDetails({
  trigger,
  onClose,
}: {
  trigger: TriggerOut;
  onClose: () => void;
}) {
  const preview = useQuery({
    queryKey: ["trigger-preview", trigger.id],
    queryFn: () => api.triggers.previewSaved(trigger.id, 10),
    // The preview places events relative to now, so a stale one is misleading.
    staleTime: 0,
    gcTime: 0,
  });
  const fires = useQuery({
    queryKey: ["trigger-fires", trigger.id],
    queryFn: () => api.triggers.fires(trigger.id, 25),
  });
  const curl = curlSnippet(trigger.name);

  return (
    <Modal
      open
      onClose={onClose}
      title={`Trigger: ${trigger.name}`}
      width="960px"
      footer={
        <Button variant="secondary" onClick={onClose}>
          Close
        </Button>
      }
    >
      <Stack $gap="large">
        <Stack>
          <Label>What it sends</Label>
          {preview.isPending ? (
            <LoadingState label="Working out what it would send…" />
          ) : preview.isError ? (
            <ErrorState error={preview.error} onRetry={() => preview.refetch()} />
          ) : (
            <PreviewPanel preview={preview.data} />
          )}
        </Stack>

        <Stack>
          <Inline>
            <Label>Fire it from a pipeline</Label>
            <CopyButton value={curl} label="Copy" />
          </Inline>
          <Pre>{curl}</Pre>
          <Muted $small>
            STOKER_TOKEN is an API token with the operator role (an admin
            mints one with POST /api/tokens). The call answers 200 with the
            fire's result, or 502 when HEC did not accept every event, so the
            step fails with it.
          </Muted>
        </Stack>

        <Stack>
          <Label>History</Label>
          {fires.isPending ? (
            <LoadingState />
          ) : fires.isError ? (
            <ErrorState error={fires.error} onRetry={() => fires.refetch()} />
          ) : (
            <Table
              columns={COLUMNS}
              rows={fires.data}
              rowKey={(f) => f.fire_id}
              empty={<Muted>Not fired yet.</Muted>}
            />
          )}
        </Stack>
      </Stack>
    </Modal>
  );
}
