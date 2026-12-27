// Create or edit a trigger: what to send (a pack, or events pasted in), where
// to send it, the metadata to stamp and how to place the events in time. A
// Preview shows exactly what a fire would send before anything is saved.

import { useMemo, useState, type FormEvent } from "react";
import { useMutation, useQueryClient } from "@tanstack/react-query";
import Switch from "@splunk/react-ui/Switch";
import TextArea from "@splunk/react-ui/TextArea";

import { api, ApiError } from "../../lib/api";
import type {
  PackOut,
  TargetOut,
  TriggerBody,
  TriggerCreate,
  TriggerOut,
  TriggerReplacement,
} from "../../lib/types";
import { Button } from "../../components/Button";
import { Field, Select, TextInput } from "../../components/Field";
import { useToast } from "../../components/Toast";
import { Callout, Form, Grid, Inline, Label, Muted, Negative, Stack } from "../../components/text";
import { packIsMetrics } from "../metrics/config";
import { packIsRawReplay, packIsTriggerTagged } from "./format";
import { PreviewPanel } from "./PreviewPanel";

type Spread = "recorded" | "instant" | "window";

interface FormState {
  name: string;
  description: string;
  source: "pack" | "events";
  packId: number | null;
  events: string;
  targetId: number | null;
  index: string;
  sourcetype: string;
  sourceField: string;
  host: string;
  spread: Spread;
  windowS: string;
  backdateS: string;
  count: string;
  tagEvents: boolean;
  rewriteTimestamps: boolean;
  replacements: TriggerReplacement[];
}

function emptyForm(targets: TargetOut[]): FormState {
  return {
    name: "",
    description: "",
    source: "pack",
    packId: null,
    events: "",
    targetId: targets.length === 1 ? targets[0].id : null,
    index: "",
    sourcetype: "",
    sourceField: "",
    host: "",
    spread: "recorded",
    windowS: "60",
    backdateS: "",
    count: "1",
    tagEvents: true,
    rewriteTimestamps: true,
    replacements: [],
  };
}

function fromTrigger(t: TriggerOut): FormState {
  const o = t.options;
  return {
    name: t.name,
    description: t.description ?? "",
    source: t.pack_id != null ? "pack" : "events",
    packId: t.pack_id ?? null,
    events: t.events ?? "",
    targetId: t.target_id,
    index: t.overrides.index ?? "",
    sourcetype: t.overrides.sourcetype ?? "",
    sourceField: t.overrides.source ?? "",
    host: t.overrides.host ?? "",
    spread: o.window_s == null ? "recorded" : o.window_s === 0 ? "instant" : "window",
    windowS: o.window_s ? String(o.window_s) : "60",
    backdateS: o.backdate_s ? String(o.backdate_s) : "",
    count: String(o.count ?? 1),
    tagEvents: o.tag_events,
    rewriteTimestamps: o.rewrite_timestamps,
    replacements: o.replacements ?? [],
  };
}

/** The request body for this form, or the first thing wrong with it. */
function toBody(form: FormState, rendersPack: boolean): TriggerBody | string {
  if (form.source === "pack" && form.packId == null) return "Choose a pack to send.";
  if (form.source === "events" && !form.events.trim()) {
    return "Paste at least one event, one per line.";
  }
  if (form.targetId == null) return "Choose a target to send to.";

  let windowS: number | null = null;
  if (form.spread === "instant") windowS = 0;
  if (form.spread === "window") {
    windowS = Number(form.windowS);
    if (!Number.isFinite(windowS) || windowS <= 0) {
      return "The window must be a number of seconds greater than zero.";
    }
  }
  const backdate = form.backdateS.trim() === "" ? 0 : Number(form.backdateS);
  if (!Number.isFinite(backdate) || backdate < 0) {
    return "Seconds ago must be zero or more.";
  }
  let count = 1;
  if (rendersPack) {
    count = Number(form.count);
    if (!Number.isInteger(count) || count < 1) {
      return "Events to render must be a whole number of one or more.";
    }
  }
  const overrides: Record<string, string> = {};
  const meta: [string, string][] = [
    ["index", form.index],
    ["sourcetype", form.sourcetype],
    ["source", form.sourceField],
    ["host", form.host],
  ];
  for (const [key, value] of meta) {
    if (value.trim()) overrides[key] = value.trim();
  }
  return {
    pack_id: form.source === "pack" ? form.packId : null,
    events: form.source === "events" ? form.events : null,
    target_id: form.targetId,
    overrides,
    options: {
      count,
      window_s: windowS,
      backdate_s: backdate,
      tag_events: form.tagEvents,
      rewrite_timestamps: form.rewriteTimestamps,
      replacements: form.replacements.filter((r) => r.find !== ""),
    },
  };
}

export function TriggerForm({
  packs,
  targets,
  trigger,
  onDone,
}: {
  packs: PackOut[];
  targets: TargetOut[];
  trigger?: TriggerOut;
  onDone?: () => void;
}) {
  const editing = trigger != null;
  const toast = useToast();
  const qc = useQueryClient();
  const [form, setForm] = useState<FormState>(() =>
    editing ? fromTrigger(trigger) : emptyForm(targets),
  );
  const [fieldError, setFieldError] = useState<string | null>(null);

  const set = <K extends keyof FormState>(key: K, value: FormState[K]) =>
    setForm((prev) => ({ ...prev, [key]: value }));

  // Packs a trigger can send, grouped: the ones written for it first, then
  // recorded captures, then eventgen packs (rendered). Metric packs are left
  // out: a detection has nothing to match in a metric data point.
  const groups = useMemo(() => {
    const usable = packs
      .filter((p) => !packIsMetrics(p) && p.lint_status === "ok")
      .sort((a, b) => a.name.localeCompare(b.name));
    const tagged = usable.filter(packIsTriggerTagged);
    const rest = usable.filter((p) => !packIsTriggerTagged(p));
    return [
      { title: "Trigger packs", packs: tagged },
      { title: "Recorded captures (replay)", packs: rest.filter(packIsRawReplay) },
      { title: "Eventgen packs (rendered)", packs: rest.filter((p) => !packIsRawReplay(p)) },
    ].filter((g) => g.packs.length > 0);
  }, [packs]);

  const pack = packs.find((p) => p.id === form.packId);
  const rendersPack = form.source === "pack" && pack != null && !packIsRawReplay(pack);
  const target = targets.find((t) => t.id === form.targetId);

  const preview = useMutation({
    mutationFn: (body: TriggerBody) => api.triggers.preview({ ...body, limit: 10 }),
  });

  const save = useMutation({
    mutationFn: (body: TriggerCreate) =>
      editing ? api.triggers.update(trigger.id, body) : api.triggers.create(body),
    onSuccess: (saved) => {
      toast.success(
        editing ? `Trigger “${saved.name}” saved.` : `Trigger “${saved.name}” created.`,
      );
      void qc.invalidateQueries({ queryKey: ["triggers"] });
      void qc.invalidateQueries({ queryKey: ["trigger", saved.id] });
      if (!editing) {
        setForm(emptyForm(targets));
        preview.reset();
      }
      onDone?.();
    },
    onError: (err: unknown) => {
      toast.error(err instanceof ApiError ? err.message : "Could not save the trigger.");
    },
  });

  function body(): TriggerBody | null {
    setFieldError(null);
    const built = toBody(form, rendersPack);
    if (typeof built === "string") {
      setFieldError(built);
      return null;
    }
    return built;
  }

  function onSubmit(e: FormEvent) {
    e.preventDefault();
    const name = form.name.trim();
    if (!/^[A-Za-z0-9][A-Za-z0-9._-]*$/.test(name) || /^\d+$/.test(name)) {
      setFieldError(
        "The name becomes part of a URL: letters, digits, dot, dash and " +
          "underscore, starting with a letter or digit and not a number alone.",
      );
      return;
    }
    const built = body();
    if (!built) return;
    save.mutate({ ...built, name, description: form.description.trim() || null });
  }

  const setReplacement = (i: number, patch: Partial<TriggerReplacement>) =>
    set(
      "replacements",
      form.replacements.map((r, j) => (j === i ? { ...r, ...patch } : r)),
    );

  return (
    <Form onSubmit={onSubmit}>
      <Grid>
        <Field label="Name" hint="Used in the fire URL, e.g. ssh-brute-force.">
          <TextInput
            value={form.name}
            onChange={(_e, { value }) => set("name", String(value))}
            placeholder="ssh-brute-force"
            autoComplete="off"
          />
        </Field>
        <Field label="Description" hint="Optional: which detection this is for.">
          <TextInput
            value={form.description}
            onChange={(_e, { value }) => set("description", String(value))}
            autoComplete="off"
          />
        </Field>
      </Grid>

      <Grid>
        <Field label="Send">
          <Select
            value={form.source}
            onChange={(_e, { value }) => set("source", value === "events" ? "events" : "pack")}
          >
            <Select.Option value="pack" label="A pack" />
            <Select.Option value="events" label="Events pasted here" />
          </Select>
        </Field>
        {form.source === "pack" && (
          <Field
            label="Pack"
            hint={
              pack?.description ??
              "A recorded capture is sent as it was recorded; an eventgen pack is rendered."
            }
          >
            <Select
              filter
              value={form.packId ?? undefined}
              placeholder="Choose a pack…"
              onChange={(_e, { value }) => set("packId", Number(value))}
            >
              {groups.flatMap((group) => [
                <Select.Heading key={`h-${group.title}`}>{group.title}</Select.Heading>,
                ...group.packs.map((p) => (
                  <Select.Option key={p.id} value={p.id} label={p.name} />
                )),
              ])}
            </Select>
          </Field>
        )}
        <Field label="Target" hint={target ? target.hec_url : "The HEC endpoint to send to."}>
          <Select
            value={form.targetId ?? undefined}
            placeholder="Choose a target…"
            onChange={(_e, { value }) => set("targetId", Number(value))}
          >
            {targets.map((t) => (
              <Select.Option key={t.id} value={t.id} label={`${t.name} (${t.env_tag})`} />
            ))}
          </Select>
        </Field>
      </Grid>

      {form.source === "events" && (
        <Field
          label="Events"
          hint="One event per line, exactly as it should be indexed. Set the sourcetype below."
        >
          <TextArea
            rowsMin={4}
            rowsMax={14}
            value={form.events}
            onChange={(_e, { value }) => set("events", String(value))}
          />
        </Field>
      )}

      <Stack>
        <Label>Metadata</Label>
        <Muted $small>
          Blank uses the pack&apos;s own value. For the index, the target&apos;s
          default index{target?.default_index ? ` (${target.default_index})` : ""} comes
          before the pack&apos;s.
        </Muted>
        <Grid $min="180px">
          <Field label="Index">
            <TextInput
              value={form.index}
              onChange={(_e, { value }) => set("index", String(value))}
              placeholder={target?.default_index ?? ""}
              autoComplete="off"
            />
          </Field>
          <Field label="Sourcetype">
            <TextInput
              value={form.sourcetype}
              onChange={(_e, { value }) => set("sourcetype", String(value))}
              autoComplete="off"
            />
          </Field>
          <Field label="Source">
            <TextInput
              value={form.sourceField}
              onChange={(_e, { value }) => set("sourceField", String(value))}
              autoComplete="off"
            />
          </Field>
          <Field label="Host">
            <TextInput
              value={form.host}
              onChange={(_e, { value }) => set("host", String(value))}
              autoComplete="off"
            />
          </Field>
        </Grid>
      </Stack>

      <Stack>
        <Label>Timing</Label>
        <Grid $min="180px">
          <Field
            label="Spread the events"
            hint="The last event lands at the moment of the fire; the rest are placed before it."
          >
            <Select
              value={form.spread}
              onChange={(_e, { value }) => set("spread", String(value) as Spread)}
            >
              <Select.Option value="recorded" label="As recorded (keep the gaps)" />
              <Select.Option value="instant" label="All at once" />
              <Select.Option value="window" label="Across a window" />
            </Select>
          </Field>
          {form.spread === "window" && (
            <Field label="Window (seconds)">
              <TextInput
                type="number"
                value={form.windowS}
                onChange={(_e, { value }) => set("windowS", String(value))}
              />
            </Field>
          )}
          <Field
            label="End the timeline (seconds ago)"
            hint="For a scheduled search whose window stops short of now, e.g. 600 for latest=-10m."
          >
            <TextInput
              type="number"
              value={form.backdateS}
              onChange={(_e, { value }) => set("backdateS", String(value))}
              placeholder="0"
            />
          </Field>
          {rendersPack && (
            <Field label="Events to render" hint="An eventgen pack is rendered this many times.">
              <TextInput
                type="number"
                value={form.count}
                onChange={(_e, { value }) => set("count", String(value))}
              />
            </Field>
          )}
        </Grid>
        <Inline $gap="medium">
          <Switch
            appearance="checkbox"
            selected={form.tagEvents}
            onClick={() => set("tagEvents", !form.tagEvents)}
          >
            Tag events with the fire id (indexed field stoker_fire_id)
          </Switch>
          {!rendersPack && (
            <Switch
              appearance="checkbox"
              selected={form.rewriteTimestamps}
              onClick={() => set("rewriteTimestamps", !form.rewriteTimestamps)}
            >
              Move the timestamps written inside each event too
            </Switch>
          )}
        </Inline>
      </Stack>

      <Stack>
        <Inline>
          <Label>Replace text</Label>
          <Button
            type="button"
            variant="ghost"
            onClick={() => set("replacements", [...form.replacements, { find: "", replace: "" }])}
          >
            + Add
          </Button>
        </Inline>
        {form.replacements.length === 0 ? (
          <Muted $small>
            Optional. Swap a user, host or address in every event for one from
            your own environment.
          </Muted>
        ) : (
          form.replacements.map((r, i) => (
            <Inline key={i}>
              <TextInput
                inline
                value={r.find}
                placeholder="find"
                onChange={(_e, { value }) => setReplacement(i, { find: String(value) })}
              />
              <Muted>with</Muted>
              <TextInput
                inline
                value={r.replace}
                placeholder="replace with"
                onChange={(_e, { value }) => setReplacement(i, { replace: String(value) })}
              />
              <Button
                type="button"
                variant="ghost"
                onClick={() =>
                  set("replacements", form.replacements.filter((_r, j) => j !== i))
                }
              >
                Remove
              </Button>
            </Inline>
          ))
        )}
      </Stack>

      {fieldError && <Negative>{fieldError}</Negative>}

      <Inline>
        <Button type="submit" variant="primary" disabled={save.isPending}>
          {save.isPending ? "Saving…" : editing ? "Save changes" : "Create trigger"}
        </Button>
        <Button
          type="button"
          variant="secondary"
          disabled={preview.isPending}
          onClick={() => {
            const built = body();
            if (built) preview.mutate(built);
          }}
        >
          {preview.isPending ? "Working it out…" : "Preview"}
        </Button>
        {editing && (
          <Button type="button" variant="ghost" disabled={save.isPending} onClick={onDone}>
            Cancel
          </Button>
        )}
      </Inline>

      {preview.isError && (
        <Callout $tone="error">
          {preview.error instanceof ApiError
            ? preview.error.message
            : "Could not preview the trigger."}
        </Callout>
      )}
      {preview.data && !preview.isPending && <PreviewPanel preview={preview.data} />}
    </Form>
  );
}
