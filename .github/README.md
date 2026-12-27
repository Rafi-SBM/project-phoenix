# GitHub configuration

## Workflows

- **`workflows/ci.yml`** — the project's CI, runnable as written:
  - `backend-tests` — install deps, import-smoke the app, run the unit tests.
  - `frontend-build` — `npm ci && npm run build`.
  - `docker-smoke` — `docker compose up --build` and verify the backend's
    `/health` endpoint.

Earlier AWS/Terraform/Helm/Kubernetes deploy workflows referenced
infrastructure that does not exist in this repository; they were moved to
`.archive/old_workflows/`. Reintroduce real deploy workflows once the target
infrastructure is defined.
