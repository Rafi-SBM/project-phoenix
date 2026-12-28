# Phoenix — self-healing platform roadmap

Where the live loop stands and what each expansion adds. Everything here is
wired into the real engine, driven against real Docker containers, and verified
end to end. No simulated paths.

## Already live
- Monitor → detect → recover → learn loop over real targets.
- Probes: HTTP status/latency, container running state + healthcheck.
- Recovery: restart the backing container, quarantine (stop) when it keeps flapping.
- Per-`failure|action` success rate learned from real outcomes.
- Targets and incidents persisted in Postgres, reloaded on startup.
- Auth enforced (JWT + roles), per-IP rate limiting, CI recovery check.

## Expansions

### 1. Metric-threshold detection
Read CPU and memory off `docker stats` and flag `high_cpu` / `high_memory`
against per-target thresholds, so the loop reacts to load, not just crashes.

### 2. Action registry + recovery drivers
Pull recovery out of hard-coded branches into a registry of named actions, each
a real operation: restart, quarantine, recreate, scale (run replicas), rollback
(redeploy the previous image). A driver layer keeps Docker as the real default
and leaves room for a Kubernetes driver where a cluster is reachable.

### 3. Policy learning
Pick the action for a failure from what has actually worked, with a little
exploration (epsilon-greedy), and keep the policy in Postgres so it survives a
restart.

### 4. Alerting
Fan incidents out to registered webhooks (Slack-shaped payload) over real HTTP,
without blocking the loop. Register and list webhooks through the API.

### 5. Prometheus metrics
Expose the loop's counters and gauges in Prometheus text format so a scraper can
read targets up/down, incidents by outcome, and recovery success rates.

### 6. Shared rate limiting
Back the limiter with Redis when `REDIS_URL` is set so the limit holds across
replicas, falling back to the in-process window otherwise.

### 7. Console wired to the backend
Replace the leftover chess client with a real client: log in for a JWT, then
drive and watch the healing loop — targets, incidents, stats — live.

## Round 2 — delivered
- Latency-baseline anomaly detection (`slow`) against each target's own history.
- Incident timing: recovery time per incident and mean-time-to-recovery per failure.
- Maintenance windows: mute a target to watch it without acting.
- Dependency-aware healing: heal a dependency first, defer the dependent.

## Round 3 — delivered
- External telemetry as a detection source: a target detects on a PromQL query.
- Shipped observability stack: Prometheus scrape + provisioned Grafana dashboard.
- Scrape-friendly metrics endpoint (`METRICS_PUBLIC`).
- Console panels for webhooks, policy and MTTR, with per-target mute.

## Round 4 — delivered
- Alert routing: per-webhook severity floor and failure filter, with a dedupe
  window so a flapping target doesn't spam.
- Image history per target and versioned rollback to any recorded image.

## Next
- Cloud-provider metric sources beyond a Prometheus scraper.
- Console controls for rollback and alert-routing filters.

## Verification
Each slice is checked against the running stack on Colima before it lands:
registered target, induced failure, observed recovery, inspected persistence.
CI runs the same shape in `docker-smoke`.
