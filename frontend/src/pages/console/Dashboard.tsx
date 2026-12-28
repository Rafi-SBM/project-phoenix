import { useState } from "react";
import { motion } from "framer-motion";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { toast } from "sonner";
import {
  Activity,
  AlertTriangle,
  Box,
  Bell,
  BellOff,
  CheckCircle2,
  Gauge,
  Globe,
  Loader2,
  Play,
  Plus,
  Server,
  Timer,
  Trash2,
  Webhook as WebhookIcon,
} from "lucide-react";
import {
  addTarget,
  addWebhook,
  deleteTarget,
  deleteWebhook,
  getIncidents,
  getStats,
  getTargets,
  getWebhooks,
  muteTarget,
  runCycle,
  unmuteTarget,
  type NewTarget,
  type TargetKind,
} from "@/lib/api";
import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/select";

const POLL_MS = 4000;

const statusTone = (status: string | null) => {
  const s = (status ?? "").toLowerCase();
  if (s.includes("healthy") || s === "ok" || s === "up") return "text-green-400 bg-green-500/10";
  if (s.includes("unhealthy") || s.includes("down") || s.includes("fail")) return "text-rose-400 bg-rose-500/10";
  if (s.includes("recover") || s.includes("heal")) return "text-amber-400 bg-amber-500/10";
  return "text-muted-foreground bg-muted/40";
};

const outcomeTone = (outcome: string) => {
  const o = outcome.toLowerCase();
  if (o.includes("success") || o.includes("recovered") || o.includes("healthy")) return "text-green-400";
  if (o.includes("fail") || o.includes("error")) return "text-rose-400";
  return "text-amber-400";
};

const emptyForm: NewTarget = {
  name: "",
  kind: "http",
  url: "",
  container: "",
  timeout_seconds: 5,
  unhealthy_after: 2,
  max_restarts: 3,
};

const AddTargetForm = () => {
  const qc = useQueryClient();
  const [form, setForm] = useState<NewTarget>(emptyForm);
  // optional tuning knobs kept as strings so an empty box just means "don't send it"
  const [memThreshold, setMemThreshold] = useState("");
  const [cpuThreshold, setCpuThreshold] = useState("");
  const [latencySigma, setLatencySigma] = useState("");
  const [dependsOn, setDependsOn] = useState("");

  const mutation = useMutation({
    mutationFn: (payload: NewTarget) => addTarget(payload),
    onSuccess: (res) => {
      toast.success(`Target "${res.target.name}" registered`);
      setForm(emptyForm);
      setMemThreshold("");
      setCpuThreshold("");
      setLatencySigma("");
      setDependsOn("");
      qc.invalidateQueries({ queryKey: ["targets"] });
    },
    onError: (err: Error) => toast.error(err.message || "Failed to add target"),
  });

  const submit = (e: React.FormEvent) => {
    e.preventDefault();
    const payload: NewTarget = {
      name: form.name.trim(),
      kind: form.kind,
      timeout_seconds: form.timeout_seconds,
      unhealthy_after: form.unhealthy_after,
      max_restarts: form.max_restarts,
    };
    if (form.kind === "http") payload.url = form.url?.trim();
    else payload.container = form.container?.trim();

    if (memThreshold.trim() !== "") payload.mem_threshold = Number(memThreshold);
    if (cpuThreshold.trim() !== "") payload.cpu_threshold = Number(cpuThreshold);
    if (latencySigma.trim() !== "") payload.latency_sigma = Number(latencySigma);
    const deps = dependsOn
      .split(",")
      .map((d) => d.trim())
      .filter(Boolean);
    if (deps.length) payload.depends_on = deps;

    mutation.mutate(payload);
  };

  return (
    <Card className="bg-card border-border">
      <CardHeader className="pb-3">
        <CardTitle className="text-lg flex items-center gap-2">
          <Plus className="h-5 w-5 text-primary" />
          Register target
        </CardTitle>
      </CardHeader>
      <CardContent>
        <form onSubmit={submit} className="grid grid-cols-1 md:grid-cols-6 gap-3 items-end">
          <div className="space-y-1.5 md:col-span-2">
            <Label htmlFor="t-name">Name</Label>
            <Input
              id="t-name"
              value={form.name}
              onChange={(e) => setForm({ ...form, name: e.target.value })}
              placeholder="api-gateway"
              required
            />
          </div>

          <div className="space-y-1.5">
            <Label>Kind</Label>
            <Select
              value={form.kind}
              onValueChange={(v) => setForm({ ...form, kind: v as TargetKind })}
            >
              <SelectTrigger>
                <SelectValue />
              </SelectTrigger>
              <SelectContent>
                <SelectItem value="http">HTTP</SelectItem>
                <SelectItem value="container">Container</SelectItem>
              </SelectContent>
            </Select>
          </div>

          <div className="space-y-1.5 md:col-span-3">
            {form.kind === "http" ? (
              <>
                <Label htmlFor="t-url">URL</Label>
                <Input
                  id="t-url"
                  value={form.url}
                  onChange={(e) => setForm({ ...form, url: e.target.value })}
                  placeholder="http://localhost:3000/health"
                  required
                />
              </>
            ) : (
              <>
                <Label htmlFor="t-container">Container</Label>
                <Input
                  id="t-container"
                  value={form.container}
                  onChange={(e) => setForm({ ...form, container: e.target.value })}
                  placeholder="my-service"
                  required
                />
              </>
            )}
          </div>

          <div className="space-y-1.5">
            <Label htmlFor="t-timeout">Timeout (s)</Label>
            <Input
              id="t-timeout"
              type="number"
              min={1}
              value={form.timeout_seconds}
              onChange={(e) => setForm({ ...form, timeout_seconds: Number(e.target.value) })}
            />
          </div>
          <div className="space-y-1.5">
            <Label htmlFor="t-unhealthy">Unhealthy after</Label>
            <Input
              id="t-unhealthy"
              type="number"
              min={1}
              value={form.unhealthy_after}
              onChange={(e) => setForm({ ...form, unhealthy_after: Number(e.target.value) })}
            />
          </div>
          <div className="space-y-1.5">
            <Label htmlFor="t-restarts">Max restarts</Label>
            <Input
              id="t-restarts"
              type="number"
              min={0}
              value={form.max_restarts}
              onChange={(e) => setForm({ ...form, max_restarts: Number(e.target.value) })}
            />
          </div>

          <div className="space-y-1.5 md:col-span-2">
            <Label htmlFor="t-mem">Mem threshold (%)</Label>
            <Input
              id="t-mem"
              type="number"
              min={0}
              placeholder="optional"
              value={memThreshold}
              onChange={(e) => setMemThreshold(e.target.value)}
            />
          </div>
          <div className="space-y-1.5 md:col-span-2">
            <Label htmlFor="t-cpu">CPU threshold (%)</Label>
            <Input
              id="t-cpu"
              type="number"
              min={0}
              placeholder="optional"
              value={cpuThreshold}
              onChange={(e) => setCpuThreshold(e.target.value)}
            />
          </div>
          <div className="space-y-1.5 md:col-span-2">
            <Label htmlFor="t-sigma">Latency sigma</Label>
            <Input
              id="t-sigma"
              type="number"
              min={0}
              step="0.1"
              placeholder="optional"
              value={latencySigma}
              onChange={(e) => setLatencySigma(e.target.value)}
            />
          </div>

          <div className="space-y-1.5 md:col-span-3">
            <Label htmlFor="t-deps">Depends on</Label>
            <Input
              id="t-deps"
              placeholder="comma-separated, e.g. db, cache"
              value={dependsOn}
              onChange={(e) => setDependsOn(e.target.value)}
            />
          </div>

          <div className="md:col-span-3 flex md:justify-end md:items-end">
            <Button type="submit" disabled={mutation.isPending} className="w-full md:w-auto">
              {mutation.isPending && <Loader2 className="h-4 w-4 mr-2 animate-spin" />}
              Add target
            </Button>
          </div>
        </form>
      </CardContent>
    </Card>
  );
};

const TargetsCard = () => {
  const qc = useQueryClient();
  const { data, isLoading, isError } = useQuery({
    queryKey: ["targets"],
    queryFn: getTargets,
    refetchInterval: POLL_MS,
  });

  const del = useMutation({
    mutationFn: (name: string) => deleteTarget(name),
    onSuccess: (res) => {
      toast.success(`Removed "${res.name}"`);
      qc.invalidateQueries({ queryKey: ["targets"] });
    },
    onError: (err: Error) => toast.error(err.message || "Failed to remove target"),
  });

  const toggleMute = useMutation({
    mutationFn: ({ name, muted }: { name: string; muted: boolean }) =>
      muted ? unmuteTarget(name) : muteTarget(name),
    onSuccess: (_res, vars) => {
      toast.success(vars.muted ? `Unmuted "${vars.name}"` : `Muted "${vars.name}"`);
      qc.invalidateQueries({ queryKey: ["targets"] });
    },
    onError: (err: Error) => toast.error(err.message || "Failed to toggle mute"),
  });

  const targets = data?.targets ?? [];

  return (
    <Card className="bg-card border-border">
      <CardHeader className="flex flex-row items-center justify-between pb-2">
        <CardTitle className="text-lg flex items-center gap-2">
          <Server className="h-5 w-5 text-primary" />
          Targets
        </CardTitle>
        <Badge variant="outline" className="text-xs">{targets.length} monitored</Badge>
      </CardHeader>
      <CardContent className="p-0">
        {isLoading ? (
          <div className="flex items-center justify-center py-10 text-muted-foreground text-sm gap-2">
            <Loader2 className="h-4 w-4 animate-spin" /> Loading targets…
          </div>
        ) : isError ? (
          <div className="py-10 text-center text-sm text-rose-400">Could not reach the backend.</div>
        ) : targets.length === 0 ? (
          <div className="flex flex-col items-center justify-center py-10 text-muted-foreground text-sm gap-2 px-4 text-center">
            <Server className="h-8 w-8 opacity-20" />
            <p>No targets yet. Register an HTTP endpoint or a container above to start monitoring.</p>
          </div>
        ) : (
          <div className="divide-y divide-border">
            {targets.map((t) => (
              <div key={t.name} className="flex items-center gap-3 px-4 py-3 hover:bg-muted/20 transition-colors">
                <div className="h-9 w-9 rounded-lg bg-primary/10 flex items-center justify-center shrink-0">
                  {t.kind === "http" ? (
                    <Globe className="h-4 w-4 text-primary" />
                  ) : (
                    <Box className="h-4 w-4 text-primary" />
                  )}
                </div>
                <div className="flex-1 min-w-0">
                  <div className="flex items-center gap-2">
                    <span className="font-medium truncate">{t.name}</span>
                    <span className={`text-[10px] px-1.5 py-0.5 rounded font-medium ${statusTone(t.last_status)}`}>
                      {t.last_status ?? "unchecked"}
                    </span>
                    {t.muted && (
                      <span className="text-[10px] px-1.5 py-0.5 rounded font-medium text-amber-400 bg-amber-500/10 flex items-center gap-1">
                        <BellOff className="h-3 w-3" /> muted
                      </span>
                    )}
                  </div>
                  <p className="text-xs text-muted-foreground truncate font-mono">
                    {t.kind === "http" ? t.url : t.container}
                    {t.last_detail ? ` — ${t.last_detail}` : ""}
                  </p>
                </div>
                <div className="text-right shrink-0 hidden sm:block">
                  <p className="text-xs text-muted-foreground">restarts</p>
                  <p className="text-sm font-semibold">{t.restarts}/{t.max_restarts}</p>
                </div>
                <Button
                  variant="ghost"
                  size="icon"
                  className="h-8 w-8 text-muted-foreground hover:text-amber-400"
                  onClick={() => toggleMute.mutate({ name: t.name, muted: !!t.muted })}
                  disabled={toggleMute.isPending}
                  aria-label={t.muted ? `Unmute ${t.name}` : `Mute ${t.name}`}
                  title={t.muted ? "Unmute" : "Mute"}
                >
                  {t.muted ? <Bell className="h-4 w-4" /> : <BellOff className="h-4 w-4" />}
                </Button>
                <Button
                  variant="ghost"
                  size="icon"
                  className="h-8 w-8 text-muted-foreground hover:text-rose-400"
                  onClick={() => del.mutate(t.name)}
                  disabled={del.isPending}
                  aria-label={`Delete ${t.name}`}
                >
                  <Trash2 className="h-4 w-4" />
                </Button>
              </div>
            ))}
          </div>
        )}
      </CardContent>
    </Card>
  );
};

const IncidentsCard = () => {
  const { data, isLoading } = useQuery({
    queryKey: ["incidents"],
    queryFn: () => getIncidents(100),
    refetchInterval: POLL_MS,
  });
  const incidents = data?.incidents ?? [];

  return (
    <Card className="bg-card border-border h-full flex flex-col">
      <CardHeader className="flex flex-row items-center justify-between pb-2">
        <CardTitle className="text-lg flex items-center gap-2">
          <AlertTriangle className="h-5 w-5 text-primary" />
          Incident stream
        </CardTitle>
        <Badge variant="outline" className="text-xs">{incidents.length}</Badge>
      </CardHeader>
      <CardContent className="p-0 flex-1 overflow-hidden">
        {isLoading ? (
          <div className="flex items-center justify-center py-10 text-muted-foreground text-sm gap-2">
            <Loader2 className="h-4 w-4 animate-spin" /> Loading…
          </div>
        ) : incidents.length === 0 ? (
          <div className="flex flex-col items-center justify-center py-10 text-muted-foreground text-sm gap-2 px-4 text-center">
            <CheckCircle2 className="h-8 w-8 opacity-20" />
            <p>No incidents recorded. Run a cycle to monitor and recover your targets.</p>
          </div>
        ) : (
          <div className="overflow-y-auto max-h-[22rem] divide-y divide-border">
            {incidents.map((inc) => (
              <div key={inc.id} className="px-4 py-2.5 hover:bg-muted/20 transition-colors">
                <div className="flex items-center justify-between gap-2">
                  <span className="text-sm font-medium truncate">{inc.target}</span>
                  <span className="text-[10px] text-muted-foreground font-mono shrink-0">
                    {new Date(inc.timestamp).toLocaleTimeString()}
                  </span>
                </div>
                <p className="text-xs text-muted-foreground leading-snug">
                  <span className="text-rose-400">{inc.failure}</span>
                  {" → "}
                  <span className="text-foreground">{inc.action}</span>
                  {" → "}
                  <span className={outcomeTone(inc.outcome)}>{inc.outcome}</span>
                  {inc.recovery_time_ms != null && (
                    <span className="text-green-400"> · recovered in {(inc.recovery_time_ms / 1000).toFixed(1)}s</span>
                  )}
                </p>
                {inc.result_detail && (
                  <p className="text-[11px] text-muted-foreground/70 font-mono mt-0.5 truncate">{inc.result_detail}</p>
                )}
              </div>
            ))}
          </div>
        )}
      </CardContent>
    </Card>
  );
};

const StatsCard = () => {
  const { data, isLoading } = useQuery({
    queryKey: ["stats"],
    queryFn: getStats,
    refetchInterval: POLL_MS,
  });
  const entries = Object.entries(data?.stats ?? {});
  const mttr = Object.entries(data?.mttr_ms ?? {});

  return (
    <Card className="bg-card border-border h-full flex flex-col">
      <CardHeader className="flex flex-row items-center justify-between pb-2">
        <CardTitle className="text-lg flex items-center gap-2">
          <Gauge className="h-5 w-5 text-primary" />
          Policy &amp; MTTR
        </CardTitle>
      </CardHeader>
      <CardContent className="p-0 flex-1 overflow-hidden">
        {isLoading ? (
          <div className="flex items-center justify-center py-10 text-muted-foreground text-sm gap-2">
            <Loader2 className="h-4 w-4 animate-spin" /> Loading…
          </div>
        ) : entries.length === 0 && mttr.length === 0 ? (
          <div className="flex flex-col items-center justify-center py-10 text-muted-foreground text-sm gap-2 px-4 text-center">
            <Activity className="h-8 w-8 opacity-20" />
            <p>No recovery stats yet. They build up as the loop learns which actions work.</p>
          </div>
        ) : (
          <div className="overflow-y-auto max-h-[22rem]">
            {entries.length > 0 && (
              <div className="divide-y divide-border">
                {entries.map(([key, stat]) => {
                  const rate = stat.attempts > 0 ? (stat.successes / stat.attempts) * 100 : 0;
                  return (
                    <div key={key} className="px-4 py-2.5">
                      <div className="flex items-center justify-between gap-2 mb-1">
                        <span className="text-xs font-mono truncate">{key}</span>
                        <span className="text-xs font-semibold shrink-0">{rate.toFixed(0)}%</span>
                      </div>
                      <div className="h-1.5 rounded-full bg-muted overflow-hidden">
                        <div className="h-full bg-primary" style={{ width: `${rate}%` }} />
                      </div>
                      <p className="text-[10px] text-muted-foreground mt-1">
                        {stat.successes}/{stat.attempts} successful
                      </p>
                    </div>
                  );
                })}
              </div>
            )}

            {mttr.length > 0 && (
              <div className="px-4 py-3 border-t border-border">
                <div className="flex items-center gap-1.5 mb-2 text-xs font-medium text-muted-foreground">
                  <Timer className="h-3.5 w-3.5" />
                  Mean time to recovery
                </div>
                <div className="flex flex-wrap gap-2">
                  {mttr.map(([failure, ms]) => (
                    <span
                      key={failure}
                      className="text-[11px] font-mono px-2 py-1 rounded bg-muted/50"
                    >
                      <span className="text-muted-foreground">{failure}:</span>{" "}
                      <span className="font-semibold">{(ms / 1000).toFixed(1)}s</span>
                    </span>
                  ))}
                </div>
              </div>
            )}
          </div>
        )}
      </CardContent>
    </Card>
  );
};

const WebhooksCard = () => {
  const qc = useQueryClient();
  const { data, isLoading, isError } = useQuery({
    queryKey: ["webhooks"],
    queryFn: getWebhooks,
    refetchInterval: POLL_MS,
  });
  const [name, setName] = useState("");
  const [url, setUrl] = useState("");

  const add = useMutation({
    mutationFn: () => addWebhook({ name: name.trim(), url: url.trim() }),
    onSuccess: (res) => {
      toast.success(`Webhook "${res.name}" added`);
      setName("");
      setUrl("");
      qc.invalidateQueries({ queryKey: ["webhooks"] });
    },
    onError: (err: Error) => toast.error(err.message || "Failed to add webhook"),
  });

  const del = useMutation({
    mutationFn: (hookName: string) => deleteWebhook(hookName),
    onSuccess: (res) => {
      toast.success(`Removed "${res.name}"`);
      qc.invalidateQueries({ queryKey: ["webhooks"] });
    },
    onError: (err: Error) => toast.error(err.message || "Failed to remove webhook"),
  });

  const submit = (e: React.FormEvent) => {
    e.preventDefault();
    if (!url.trim().startsWith("http")) {
      toast.error("URL must start with http");
      return;
    }
    add.mutate();
  };

  const webhooks = data?.webhooks ?? [];

  return (
    <Card className="bg-card border-border h-full flex flex-col">
      <CardHeader className="flex flex-row items-center justify-between pb-2">
        <CardTitle className="text-lg flex items-center gap-2">
          <WebhookIcon className="h-5 w-5 text-primary" />
          Webhooks
        </CardTitle>
        <Badge variant="outline" className="text-xs">{webhooks.length}</Badge>
      </CardHeader>
      <CardContent className="space-y-3">
        <form onSubmit={submit} className="grid grid-cols-1 sm:grid-cols-5 gap-2 items-end">
          <div className="space-y-1.5 sm:col-span-2">
            <Label htmlFor="w-name">Name</Label>
            <Input
              id="w-name"
              value={name}
              onChange={(e) => setName(e.target.value)}
              placeholder="slack-alerts"
              required
            />
          </div>
          <div className="space-y-1.5 sm:col-span-2">
            <Label htmlFor="w-url">URL</Label>
            <Input
              id="w-url"
              value={url}
              onChange={(e) => setUrl(e.target.value)}
              placeholder="https://hooks.example.com/..."
              required
            />
          </div>
          <Button type="submit" disabled={add.isPending} className="w-full sm:w-auto">
            {add.isPending && <Loader2 className="h-4 w-4 mr-2 animate-spin" />}
            Add
          </Button>
        </form>

        {isLoading ? (
          <div className="flex items-center justify-center py-6 text-muted-foreground text-sm gap-2">
            <Loader2 className="h-4 w-4 animate-spin" /> Loading…
          </div>
        ) : isError ? (
          <div className="py-6 text-center text-sm text-rose-400">Could not load webhooks.</div>
        ) : webhooks.length === 0 ? (
          <div className="flex flex-col items-center justify-center py-6 text-muted-foreground text-sm gap-2 text-center">
            <Bell className="h-7 w-7 opacity-20" />
            <p>No webhooks registered. Add one to get notified on incidents.</p>
          </div>
        ) : (
          <div className="divide-y divide-border rounded-md border border-border">
            {webhooks.map((h) => (
              <div key={h.name} className="flex items-center gap-3 px-3 py-2 hover:bg-muted/20 transition-colors">
                <div className="flex-1 min-w-0">
                  <p className="text-sm font-medium truncate">{h.name}</p>
                  <p className="text-xs text-muted-foreground truncate font-mono">{h.url}</p>
                </div>
                <Button
                  variant="ghost"
                  size="icon"
                  className="h-8 w-8 text-muted-foreground hover:text-rose-400"
                  onClick={() => del.mutate(h.name)}
                  disabled={del.isPending}
                  aria-label={`Delete ${h.name}`}
                >
                  <Trash2 className="h-4 w-4" />
                </Button>
              </div>
            ))}
          </div>
        )}
      </CardContent>
    </Card>
  );
};

export const Dashboard = () => {
  const qc = useQueryClient();

  const cycle = useMutation({
    mutationFn: runCycle,
    onSuccess: (res) => {
      toast.success(
        res.count > 0
          ? `Cycle complete — ${res.count} incident${res.count === 1 ? "" : "s"} handled`
          : "Cycle complete — all targets healthy"
      );
      qc.invalidateQueries({ queryKey: ["targets"] });
      qc.invalidateQueries({ queryKey: ["incidents"] });
      qc.invalidateQueries({ queryKey: ["stats"] });
    },
    onError: (err: Error) => toast.error(err.message || "Cycle failed"),
  });

  const { data: targetsData } = useQuery({
    queryKey: ["targets"],
    queryFn: getTargets,
    refetchInterval: POLL_MS,
  });
  const live = (targetsData?.count ?? 0) > 0;

  return (
    <div className="space-y-6">
      <div className="flex items-center justify-between gap-4 flex-wrap">
        <div>
          <h1 className="text-2xl font-bold">Self-healing console</h1>
          <p className="text-muted-foreground">
            Monitor targets, trigger recovery cycles, and watch the loop learn.
          </p>
        </div>
        <div className="flex items-center gap-3">
          <Badge variant="outline" className="text-xs">
            <span className={`h-1.5 w-1.5 rounded-full mr-1.5 ${live ? "bg-green-500 animate-pulse" : "bg-muted-foreground"}`} />
            {live ? "Monitoring" : "Idle"}
          </Badge>
          <Button onClick={() => cycle.mutate()} disabled={cycle.isPending}>
            {cycle.isPending ? <Loader2 className="h-4 w-4 mr-2 animate-spin" /> : <Play className="h-4 w-4 mr-2" />}
            Run cycle now
          </Button>
        </div>
      </div>

      <motion.div initial={{ opacity: 0, y: 12 }} animate={{ opacity: 1, y: 0 }} transition={{ duration: 0.4 }}>
        <AddTargetForm />
      </motion.div>

      <motion.div initial={{ opacity: 0, y: 12 }} animate={{ opacity: 1, y: 0 }} transition={{ duration: 0.4, delay: 0.1 }}>
        <TargetsCard />
      </motion.div>

      <div className="grid grid-cols-1 lg:grid-cols-2 gap-6">
        <motion.div initial={{ opacity: 0, y: 12 }} animate={{ opacity: 1, y: 0 }} transition={{ duration: 0.4, delay: 0.15 }}>
          <IncidentsCard />
        </motion.div>
        <motion.div initial={{ opacity: 0, y: 12 }} animate={{ opacity: 1, y: 0 }} transition={{ duration: 0.4, delay: 0.2 }}>
          <StatsCard />
        </motion.div>
      </div>

      <motion.div initial={{ opacity: 0, y: 12 }} animate={{ opacity: 1, y: 0 }} transition={{ duration: 0.4, delay: 0.25 }}>
        <WebhooksCard />
      </motion.div>
    </div>
  );
};

export default Dashboard;
