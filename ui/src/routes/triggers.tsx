import { useState } from "react";
import { createFileRoute } from "@tanstack/react-router";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";

import { api, ApiError } from "../lib/api";
import type { TriggerFireOut, TriggerOut } from "../lib/types";
import { PageHeader } from "../components/PageHeader";
import { Card } from "../components/Card";
import { Table, type Column } from "../components/Table";
import { Badge } from "../components/Badge";
import { Button } from "../components/Button";
import { EmptyState, ErrorState, LoadingState } from "../components/States";
import { useToast } from "../components/Toast";
import { Inline, Muted, Stack, Strong, TitleBlock } from "../components/text";
import { absoluteTime, relativeTime } from "../features/format";
import { describePayload, describeTiming, fireTone } from "../features/triggers/format";
import { FireResult } from "../features/triggers/FireResult";
import { TriggerDetails } from "../features/triggers/TriggerDetails";
import { TriggerForm } from "../features/triggers/TriggerForm";

// Triggers page: saved one-shots. Each row is a small, known set of events
// (a failed-login burst, one unauthorised logon, a recorded attack capture)
// and the target it goes to; Fire sends it now. The control plane sends these
// itself, so there is no fleet to wait for, and each is capped: volume is
// what a spec and a run are for.

function Triggers() {
  const toast = useToast();
  const qc = useQueryClient();

  const q = useQuery({ queryKey: ["triggers"], queryFn: () => api.triggers.list() });
  const packsQ = useQuery({ queryKey: ["packs"], queryFn: () => api.packs.list() });
  const targetsQ = useQuery({ queryKey: ["targets"], queryFn: () => api.targets.list() });

  // The most recent fire made from this page, shown in full at the top.
  const [lastFire, setLastFire] = useState<TriggerFireOut | null>(null);
  const [editing, setEditing] = useState<number | null>(null);
  const [details, setDetails] = useState<number | null>(null);
  const [confirmDelete, setConfirmDelete] = useState<number | null>(null);
  // A trigger aimed at a prod-tagged target takes a second click to fire.
  const [confirmFire, setConfirmFire] = useState<number | null>(null);

  // The list leaves pasted events out; the edit form needs them.
  const editQ = useQuery({
    queryKey: ["trigger", editing],
    queryFn: () => api.triggers.get(editing as number),
    enabled: editing != null,
  });
  const detailsTrigger = details != null ? q.data?.find((t) => t.id === details) : undefined;
  const targetEnv = (t: TriggerOut) =>
    targetsQ.data?.find((target) => target.id === t.target_id)?.env_tag;

  const fire = useMutation({
    mutationFn: (id: number) => api.triggers.fire(id),
    onSuccess: (result) => {
      setLastFire(result);
      setConfirmFire(null);
      if (result.ok) {
        toast.success(`${result.trigger}: ${result.events_sent} events sent.`);
      } else {
        toast.error(result.error || `${result.trigger}: the fire did not complete.`);
      }
      void qc.invalidateQueries({ queryKey: ["triggers"] });
      void qc.invalidateQueries({ queryKey: ["trigger-fires", result.trigger_id] });
    },
    onError: (err: unknown) => {
      setConfirmFire(null);
      toast.error(err instanceof ApiError ? err.message : "Could not fire the trigger.");
    },
  });

  const remove = useMutation({
    mutationFn: (id: number) => api.triggers.delete(id),
    onSuccess: (_data, id) => {
      toast.success("Trigger deleted.");
      setConfirmDelete(null);
      setLastFire((cur) => (cur?.trigger_id === id ? null : cur));
      if (editing === id) setEditing(null);
      void qc.invalidateQueries({ queryKey: ["triggers"] });
    },
    onError: (err: unknown) => {
      setConfirmDelete(null);
      toast.error(err instanceof ApiError ? err.message : "Could not delete the trigger.");
    },
  });

  const columns: Column<TriggerOut>[] = [
    {
      key: "name",
      header: "Trigger",
      sortValue: (t) => t.name,
      cell: (t) => (
        <TitleBlock>
          <Strong>{t.name}</Strong>
          {t.description && <Muted $small>{t.description}</Muted>}
        </TitleBlock>
      ),
    },
    {
      key: "sends",
      header: "Sends",
      cell: (t) => (
        <TitleBlock>
          <span>{describePayload(t)}</span>
          <Muted $small>{describeTiming(t.options)}</Muted>
        </TitleBlock>
      ),
    },
    {
      key: "target",
      header: "Target",
      sortValue: (t) => t.target_name,
      cell: (t) => (
        <Inline>
          <span>{t.target_name ?? "—"}</span>
          {targetEnv(t) === "prod" && <Badge tone="amber">prod</Badge>}
        </Inline>
      ),
    },
    {
      key: "last",
      header: "Last fired",
      sortValue: (t) => t.last_fire?.fired_at,
      cell: (t) =>
        t.last_fire ? (
          <Inline>
            <Badge tone={fireTone(t.last_fire.status)}>{t.last_fire.status}</Badge>
            <Muted $small title={absoluteTime(t.last_fire.fired_at)}>
              {relativeTime(t.last_fire.fired_at)} · {t.fire_count} in all
            </Muted>
          </Inline>
        ) : (
          <Muted>never</Muted>
        ),
    },
    {
      key: "actions",
      header: "",
      align: "right",
      cell: (t) => {
        const firing = fire.isPending && fire.variables === t.id;
        const deleting = remove.isPending && remove.variables === t.id;
        const needsConfirm = targetEnv(t) === "prod" && confirmFire !== t.id;
        return (
          <Inline>
            <Button
              variant="primary"
              disabled={fire.isPending}
              title={`Send these events to ${t.target_name ?? "the target"} now`}
              onClick={() => (needsConfirm ? setConfirmFire(t.id) : fire.mutate(t.id))}
            >
              {firing ? "Firing…" : confirmFire === t.id ? "Confirm: fire at prod" : "Fire"}
            </Button>
            <Button variant="secondary" onClick={() => setDetails(t.id)}>
              Details
            </Button>
            <Button variant="ghost" onClick={() => setEditing(t.id)}>
              Edit
            </Button>
            {confirmDelete === t.id ? (
              <>
                <Button variant="danger" disabled={deleting} onClick={() => remove.mutate(t.id)}>
                  {deleting ? "Deleting…" : "Confirm delete"}
                </Button>
                <Button variant="ghost" disabled={deleting} onClick={() => setConfirmDelete(null)}>
                  Cancel
                </Button>
              </>
            ) : (
              <Button variant="ghost" onClick={() => setConfirmDelete(t.id)}>
                Delete
              </Button>
            )}
          </Inline>
        );
      },
    },
  ];

  const formReady = packsQ.data != null && targetsQ.data != null;
  const noTargets = targetsQ.data != null && targetsQ.data.length === 0;

  return (
    <Stack $gap="large">
      <PageHeader
        title="Triggers"
        subtitle="Send the events a detection is written for, on demand: for testing a search, a demo or a pipeline."
      />

      {lastFire && (
        <Card title={`Fired: ${lastFire.trigger}`}>
          <Stack $gap="medium">
            <FireResult fire={lastFire} />
            <Inline>
              <Button variant="ghost" onClick={() => setLastFire(null)}>
                Dismiss
              </Button>
            </Inline>
          </Stack>
        </Card>
      )}

      {editing != null && (
        <Card title={`Edit trigger${editQ.data ? `: ${editQ.data.name}` : ""}`}>
          {editQ.isPending || !formReady ? (
            <LoadingState />
          ) : editQ.isError ? (
            <ErrorState error={editQ.error} onRetry={() => editQ.refetch()} />
          ) : (
            <TriggerForm
              key={`${editQ.data.id}-${editQ.dataUpdatedAt}`}
              packs={packsQ.data ?? []}
              targets={targetsQ.data ?? []}
              trigger={editQ.data}
              onDone={() => setEditing(null)}
            />
          )}
        </Card>
      )}

      <Card title="Saved triggers" flush>
        {q.isPending ? (
          <LoadingState />
        ) : q.isError ? (
          <ErrorState error={q.error} onRetry={() => q.refetch()} />
        ) : (
          <Table
            columns={columns}
            rows={q.data}
            rowKey={(t) => t.id}
            defaultSort={{ key: "name", dir: "asc" }}
            empty={
              <EmptyState
                title="No triggers yet"
                message="Create one below: pick a trigger pack such as ssh-brute-force, pick a target, and fire it."
              />
            }
          />
        )}
      </Card>

      <Card title="New trigger">
        {packsQ.isError ? (
          <ErrorState error={packsQ.error} onRetry={() => packsQ.refetch()} />
        ) : targetsQ.isError ? (
          <ErrorState error={targetsQ.error} onRetry={() => targetsQ.refetch()} />
        ) : !formReady ? (
          <LoadingState />
        ) : noTargets ? (
          <EmptyState
            title="Add a target first"
            message="A trigger sends to a HEC target. Register one on the Targets page, then come back."
          />
        ) : (
          <TriggerForm packs={packsQ.data ?? []} targets={targetsQ.data ?? []} />
        )}
      </Card>

      {detailsTrigger && (
        <TriggerDetails trigger={detailsTrigger} onClose={() => setDetails(null)} />
      )}
    </Stack>
  );
}

export const Route = createFileRoute("/triggers")({
  component: Triggers,
});
