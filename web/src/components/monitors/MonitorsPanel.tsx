import { useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import {
  HistoryIcon,
  PauseIcon,
  PlayIcon,
  PlusIcon,
  TriangleAlertIcon,
  ZapIcon,
} from "lucide-react";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { showToast } from "@/components/ui/toast";
import { useServerInfo } from "@/lib/CapabilitiesContext";
import { localTimezone } from "@/lib/timezones";
import {
  createMonitor,
  getMonitorHistory,
  listMonitors,
  pauseMonitor,
  resumeMonitor,
  testMonitor,
  type CreateMonitorInput,
  type Monitor,
  type MonitorComparison,
  type MonitorSourceType,
  type MonitorTestResult,
} from "@/lib/monitorsApi";

const MONITORS_KEY = ["monitors"] as const;
const SOURCE_TYPES: MonitorSourceType[] = ["price", "website", "github", "email", "generic"];
const COMPARISONS: MonitorComparison[] = [
  "below",
  "above",
  "at_or_below",
  "at_or_above",
  "equals",
  "changed",
  "exists",
];

function formatValue(monitor: Monitor, value: number | null, text: string | null): string {
  if (value != null) {
    return monitor.source_type === "price" ? `$${value.toFixed(2)}` : String(value);
  }
  return text ?? "—";
}

function formatTime(epoch: number | null): string {
  return epoch == null ? "—" : new Date(epoch * 1000).toLocaleString();
}

export function MonitorsPanel() {
  const queryClient = useQueryClient();
  const info = useServerInfo();
  const enabled = info !== "loading" && info.monitors_available === true;
  const [creating, setCreating] = useState(false);
  const monitors = useQuery({
    queryKey: MONITORS_KEY,
    queryFn: ({ signal }) => listMonitors(signal),
    enabled,
    staleTime: 15_000,
    refetchInterval: 60_000,
  });
  const invalidate = () => queryClient.invalidateQueries({ queryKey: MONITORS_KEY });

  if (info !== "loading" && info.monitors_available !== true) {
    return (
      <p className="py-8 text-ui text-muted-foreground">
        Proactive monitors are not available on this server.
      </p>
    );
  }

  return (
    <section className="flex flex-col gap-4" aria-label="Monitors" data-testid="monitors-panel">
      <div className="flex items-center justify-between gap-2">
        <p className="text-ui text-muted-foreground">
          Watch a price, page, GitHub metric, email, or event for meaningful changes.
        </p>
        <Button size="sm" data-testid="new-monitor-button" onClick={() => setCreating((v) => !v)}>
          <PlusIcon />
          New monitor
        </Button>
      </div>
      {creating && (
        <CreateMonitorForm
          onCancel={() => setCreating(false)}
          onCreated={() => {
            setCreating(false);
            void invalidate();
            showToast("Monitor created");
          }}
        />
      )}
      {monitors.isError ? (
        <div
          role="alert"
          className="flex items-center gap-2 rounded-lg border border-destructive/30 bg-destructive/5 px-3 py-2 text-ui"
        >
          <TriangleAlertIcon className="size-4 text-destructive" />
          Couldn&apos;t load monitors.
          <Button size="sm" variant="outline" onClick={() => void monitors.refetch()}>
            Retry
          </Button>
        </div>
      ) : monitors.isLoading ? (
        <p className="py-8 text-ui text-muted-foreground">Loading monitors…</p>
      ) : (monitors.data ?? []).length === 0 ? (
        <p className="py-8 text-ui text-muted-foreground" data-testid="monitors-empty-state">
          No monitors yet. Create one to start watching for changes.
        </p>
      ) : (
        <div className="flex flex-col gap-2" data-testid="monitors-list">
          {(monitors.data ?? []).map((monitor) => (
            <MonitorRow key={monitor.id} monitor={monitor} onChanged={() => void invalidate()} />
          ))}
        </div>
      )}
    </section>
  );
}

function CreateMonitorForm({
  onCancel,
  onCreated,
}: {
  onCancel: () => void;
  onCreated: () => void;
}) {
  const [name, setName] = useState("");
  const [sourceType, setSourceType] = useState<MonitorSourceType>("price");
  const [url, setUrl] = useState("");
  const [comparison, setComparison] = useState<MonitorComparison>("below");
  const [threshold, setThreshold] = useState("45");
  const [schedule, setSchedule] = useState("FREQ=HOURLY");
  const [timezone, setTimezone] = useState(localTimezone());
  const [delivery, setDelivery] = useState<"inbox" | "dry_run">("inbox");
  const [webhookSecret, setWebhookSecret] = useState("");
  const [quietStart, setQuietStart] = useState("");
  const [quietEnd, setQuietEnd] = useState("");
  const mutation = useMutation({
    mutationFn: (input: CreateMonitorInput) => createMonitor(input),
    onSuccess: onCreated,
    onError: (error) =>
      showToast(error instanceof Error ? error.message : "Could not create monitor"),
  });

  function submit() {
    const numericComparisons = new Set(["below", "above", "at_or_below", "at_or_above", "equals"]);
    const quietHours =
      quietStart.trim() && quietEnd.trim()
        ? { start: quietStart.trim(), end: quietEnd.trim() }
        : null;
    mutation.mutate({
      name: name.trim(),
      source_type: sourceType,
      source_config: { url: url.trim() },
      extraction:
        sourceType === "price"
          ? { regex: "(?:[$€£]|USD\\s*)\\s*([0-9][0-9,]*(?:\\.[0-9]{1,2})?)", group: 1 }
          : {},
      comparison,
      threshold: numericComparisons.has(comparison) ? Number(threshold) : null,
      quiet_hours: quietHours,
      timezone,
      cooldown_seconds: 0,
      delivery: { destination: delivery },
      schedule_rrule: schedule.trim() || null,
      webhook_secret: webhookSecret.trim() || null,
    });
  }

  return (
    <form
      className="flex flex-col gap-3 rounded-xl border border-border bg-card p-4"
      data-testid="create-monitor-form"
      onSubmit={(event) => {
        event.preventDefault();
        submit();
      }}
    >
      <div className="grid gap-3 md:grid-cols-2">
        <label className="flex flex-col gap-1 text-sm">
          Name
          <Input
            value={name}
            onChange={(event) => setName(event.target.value)}
            placeholder="Price drop"
            required
          />
        </label>
        <label className="flex flex-col gap-1 text-sm">
          Source
          <select
            className="h-9 rounded-md border border-input bg-background px-3 text-sm"
            value={sourceType}
            onChange={(event) => setSourceType(event.target.value as MonitorSourceType)}
          >
            {SOURCE_TYPES.map((value) => (
              <option key={value} value={value}>
                {value}
              </option>
            ))}
          </select>
        </label>
        <label className="flex flex-col gap-1 text-sm md:col-span-2">
          Source URL or fixture URL
          <Input
            value={url}
            onChange={(event) => setUrl(event.target.value)}
            placeholder="https://example.com/item"
          />
        </label>
        <label className="flex flex-col gap-1 text-sm">
          Comparison
          <select
            className="h-9 rounded-md border border-input bg-background px-3 text-sm"
            value={comparison}
            onChange={(event) => setComparison(event.target.value as MonitorComparison)}
          >
            {COMPARISONS.map((value) => (
              <option key={value} value={value}>
                {value}
              </option>
            ))}
          </select>
        </label>
        <label className="flex flex-col gap-1 text-sm">
          Threshold
          <Input
            value={threshold}
            onChange={(event) => setThreshold(event.target.value)}
            inputMode="decimal"
          />
        </label>
        <label className="flex flex-col gap-1 text-sm">
          Schedule (RRULE)
          <Input
            value={schedule}
            onChange={(event) => setSchedule(event.target.value)}
            placeholder="FREQ=HOURLY"
          />
        </label>
        <label className="flex flex-col gap-1 text-sm">
          Timezone
          <Input value={timezone} onChange={(event) => setTimezone(event.target.value)} />
        </label>
        <label className="flex flex-col gap-1 text-sm">
          Delivery
          <select
            className="h-9 rounded-md border border-input bg-background px-3 text-sm"
            value={delivery}
            onChange={(event) => setDelivery(event.target.value as "inbox" | "dry_run")}
          >
            <option value="inbox">Inbox notification</option>
            <option value="dry_run">Dry run</option>
          </select>
        </label>
        <label className="flex flex-col gap-1 text-sm">
          Webhook secret (optional)
          <Input
            value={webhookSecret}
            onChange={(event) => setWebhookSecret(event.target.value)}
            type="password"
            placeholder="min 8 characters"
          />
        </label>
        <label className="flex flex-col gap-1 text-sm">
          Quiet hours start
          <Input
            value={quietStart}
            onChange={(event) => setQuietStart(event.target.value)}
            placeholder="22:00"
          />
        </label>
        <label className="flex flex-col gap-1 text-sm">
          Quiet hours end
          <Input
            value={quietEnd}
            onChange={(event) => setQuietEnd(event.target.value)}
            placeholder="07:00"
          />
        </label>
      </div>
      <div className="flex justify-end gap-2">
        <Button type="button" variant="outline" size="sm" onClick={onCancel}>
          Cancel
        </Button>
        <Button type="submit" size="sm" disabled={mutation.isPending || !name.trim()}>
          Create monitor
        </Button>
      </div>
    </form>
  );
}

function MonitorRow({ monitor, onChanged }: { monitor: Monitor; onChanged: () => void }) {
  const [showHistory, setShowHistory] = useState(false);
  const [testValue, setTestValue] = useState("");
  const [testResult, setTestResult] = useState<MonitorTestResult | null>(null);
  const pause = useMutation({
    mutationFn: () =>
      monitor.state === "active" ? pauseMonitor(monitor.id) : resumeMonitor(monitor.id),
    onSuccess: onChanged,
    onError: (error) => showToast(error instanceof Error ? error.message : "Monitor update failed"),
  });
  const test = useMutation({
    mutationFn: () =>
      testMonitor(monitor.id, {
        status: "ok",
        value: testValue.trim() === "" ? null : Number(testValue),
      }),
    onSuccess: (result) => setTestResult(result),
    onError: (error) => showToast(error instanceof Error ? error.message : "Test failed"),
  });
  const history = useQuery({
    queryKey: ["monitor-history", monitor.id],
    queryFn: () => getMonitorHistory(monitor.id),
    enabled: showHistory,
  });
  const failed = monitor.last_status != null && monitor.last_status !== "ok";

  return (
    <article
      className="flex flex-col gap-3 rounded-xl border border-border bg-card p-4 text-ui"
      data-testid={`monitor-row-${monitor.id}`}
    >
      <div className="flex flex-wrap items-start justify-between gap-2">
        <div className="flex min-w-0 flex-col gap-1">
          <div className="flex items-center gap-2">
            <span className="truncate font-semibold">{monitor.name}</span>
            <span className="rounded-full bg-muted px-1.5 py-0.5 text-[10px] text-muted-foreground">
              {monitor.source_type} · {monitor.comparison} {monitor.threshold ?? ""}
            </span>
            {monitor.state === "paused" && (
              <span className="rounded-full bg-muted px-1.5 py-0.5 text-[10px] text-muted-foreground">
                Paused
              </span>
            )}
          </div>
          <span className="text-muted-foreground">
            Last value: {formatValue(monitor, monitor.last_value, monitor.last_value_text)} ·
            checked {formatTime(monitor.last_check_at)}
            {monitor.next_check_at != null && monitor.state === "active"
              ? ` · next ${formatTime(monitor.next_check_at)}`
              : ""}
          </span>
          {failed && (
            <span
              role="alert"
              className="flex items-center gap-1 text-destructive"
              data-testid="monitor-failed-check"
            >
              <TriangleAlertIcon className="size-3.5" />
              Last check {monitor.last_status}: {monitor.last_error ?? "no value"}
            </span>
          )}
        </div>
        <div className="flex flex-wrap items-center gap-1.5">
          <Button
            size="sm"
            variant="outline"
            data-testid={`monitor-pause-${monitor.id}`}
            disabled={pause.isPending}
            onClick={() => pause.mutate()}
          >
            {monitor.state === "active" ? (
              <PauseIcon className="size-3.5" />
            ) : (
              <PlayIcon className="size-3.5" />
            )}
            {monitor.state === "active" ? "Pause" : "Resume"}
          </Button>
          <Button
            size="sm"
            variant="outline"
            data-testid={`monitor-history-${monitor.id}`}
            onClick={() => setShowHistory((value) => !value)}
          >
            <HistoryIcon className="size-3.5" />
            History
          </Button>
        </div>
      </div>
      <div className="flex flex-wrap items-center gap-2">
        <Input
          className="h-8 w-32"
          aria-label={`Test value for ${monitor.name}`}
          data-testid={`monitor-test-value-${monitor.id}`}
          value={testValue}
          onChange={(event) => setTestValue(event.target.value)}
          placeholder="Test value"
          inputMode="decimal"
        />
        <Button
          size="sm"
          variant="outline"
          data-testid={`monitor-test-${monitor.id}`}
          disabled={test.isPending}
          onClick={() => test.mutate()}
        >
          <ZapIcon className="size-3.5" />
          Test
        </Button>
        {testResult && (
          <span className="text-muted-foreground" data-testid="monitor-test-result">
            {testResult.would_alert ? "Would alert" : "No alert"}
            {testResult.summary ? `: ${testResult.summary}` : ""}
          </span>
        )}
      </div>
      {showHistory && (
        <div
          className="flex flex-col gap-2 border-t border-border/60 pt-3"
          data-testid="monitor-history-list"
        >
          {history.isLoading ? (
            <span className="text-muted-foreground">Loading history…</span>
          ) : history.isError ? (
            <span className="text-destructive">Could not load history.</span>
          ) : (
            <>
              <div>
                <h3 className="mb-1 text-xs font-semibold uppercase text-muted-foreground">
                  Observations
                </h3>
                {(history.data?.observations ?? []).length === 0 ? (
                  <span className="text-muted-foreground">No checks yet.</span>
                ) : (
                  <ul className="flex flex-col gap-1">
                    {history.data!.observations.map((obs) => (
                      <li key={obs.id} className="flex flex-wrap gap-2">
                        <span>{formatTime(obs.observed_at)}</span>
                        <span className={obs.status === "ok" ? "" : "text-destructive"}>
                          {obs.status}
                        </span>
                        <span>{formatValue(monitor, obs.value, obs.value_text)}</span>
                        {obs.error && <span className="text-muted-foreground">{obs.error}</span>}
                        {obs.source_url && (
                          <a
                            className="underline"
                            href={obs.source_url}
                            target="_blank"
                            rel="noreferrer"
                          >
                            source
                          </a>
                        )}
                      </li>
                    ))}
                  </ul>
                )}
              </div>
              <div>
                <h3 className="mb-1 text-xs font-semibold uppercase text-muted-foreground">
                  Events
                </h3>
                {(history.data?.events ?? []).length === 0 ? (
                  <span className="text-muted-foreground">No events yet.</span>
                ) : (
                  <ul className="flex flex-col gap-1">
                    {history.data!.events.map((event) => (
                      <li key={event.id} className="flex flex-wrap gap-2">
                        <span>{formatTime(event.observed_at)}</span>
                        <span>{event.kind}</span>
                        <span className="text-muted-foreground">{event.delivery_status}</span>
                        <span>{event.summary}</span>
                      </li>
                    ))}
                  </ul>
                )}
              </div>
            </>
          )}
        </div>
      )}
    </article>
  );
}
