# Helm charts

`horizon` is the one chart every environment deploys: one release, so `helm upgrade --atomic` changes every role together or rolls all of them back ([infrastructure §5](../../docs/01-architecture/11-infrastructure.md#5-infrastructure-as-code-and-delivery)).

| Part | What |
|---|---|
| `charts/api` | The `api` runtime role: Deployment and Service, the workload caps (`limits`, required when deployed). |
| `charts/worker` | The `worker` runtime role. A shared pod with one container per queue (`queues`): ingest, forecast, compute and export. And `dedicated`: for each other queue a Deployment, a ServiceAccount and a Secret of its own ([runbook](../../docs/04-operations/workers.md)). A worker is ready once it has used the grant key, reached Temporal and run a query as its database role. |
| `charts/web` | The web app: the built assets on unprivileged nginx, Deployment and Service, and the ConfigMap served as `/config.json`: `signIn.issuer`, the Keycloak realm users sign in at. The same ConfigMap gives nginx the origins that the Content-Security-Policy allows besides the app's own: the issuer's, and `objectStore.origin`, where export downloads come from. |
| `charts/console` | The internal admin console, off until an environment sets `console.enabled` ([runbook](../../docs/04-operations/admin-console.md)): one pod with nginx and the service, a NetworkPolicy, and no Service. `values.schema.json` refuses every value that it does not know. Turned on in a deployed environment, it needs two digests, `signIn.issuer` and the addresses of PostgreSQL and the identity provider, or it does not render. |
| `templates/_origins.tpl` | The check of the identity provider's address for the Content-Security-Policy, which `web` and `console` share. |
| `templates/scheduler.yaml` | The scheduler of tenants' scheduled starts: two replicas of the api image, with a Secret of their own (`scheduler.envFrom`, [runbook](../../docs/04-operations/scheduler.md)). It reads `api.image` and `api.tenantKeyPattern`, so it is always the api's build. |
| `templates/provisioner.yaml` | The provisioner of tenants, off until an environment sets `provisioner.enabled` ([runbook](../../docs/04-operations/provisioner.md)): one replica of the api image, with an identity, a NetworkPolicy and a Secret of its own, whose keys it names one by one. The chart's `values.schema.json` refuses every value of it that it does not know. Turned on in a deployed environment, it needs its `issuer`, the addresses of what it reaches and, on AWS, both roles (`provisioner.roleArn`, `migrations.roleArn`), or it does not render. |
| `templates/migrations.yaml` | The migration Job, a `pre-install,pre-upgrade` hook: a wait for the inserts of stopped workers, `alembic upgrade head`, then the ClickHouse migrations, with the api image and the migration role's Secret (`migrations.envFrom`), which no runtime pod mounts. Its ServiceAccount, `horizon-migrations`, is a hook too, made just before it. |

Values: `infra/environments/<env>/horizon.values.yaml` (`global.environment`, pull secrets, `migrations`, `scheduler`, `provisioner`), then `api.values.yaml`, `worker.values.yaml`, `web.values.yaml` and `console.values.yaml`, each under its role's key. A deployed environment needs a digest for every image and the migration, scheduler and workers' Secrets, or the chart refuses to render. The `sandbox` requests must fit the Horizon row of the [capacity budget](../../docs/01-architecture/13-hosting-substrates-and-sandbox.md#51-capacity-budget). Render it the way `_deploy.yml` deploys it:

```bash
helm template horizon infra/helm/horizon \
  -f infra/environments/preview/horizon.values.yaml -f infra/environments/preview/api.values.yaml \
  -f infra/environments/preview/worker.values.yaml -f infra/environments/preview/web.values.yaml \
  -f infra/environments/preview/console.values.yaml
```

The release was `horizon-api` (the api chart alone) before this chart. An environment that still has that release removes it once (`helm uninstall horizon-api -n horizon`) before its first `horizon` deploy, since the new release owns resources of the same names; no environment had one when the chart changed.

`tools/tests/test_helm_values.py` renders every environment, `tools/tests/test_console_deployment.py` and `tools/tests/test_provisioner_deployment.py` do so with the admin console and the provisioner on and off, and `tools/tests/test_web_headers.py` asks the nginx of the web and the console images for its headers with what the chart mounts (CI `infra` job); the CI `preview` job deploys it to kind.
