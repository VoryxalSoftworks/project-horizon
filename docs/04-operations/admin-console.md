# The internal admin console

| | |
|---|---|
| **Status** | Accepted |
| **Last reviewed** | 2026-12-31 |
| **Related** | [ADR-0031](../02-adr/0031-platform-admins-and-the-admin-console.md) · [Security §2](../01-architecture/08-multi-tenancy-and-security.md#2-identity) · [The app](../01-architecture/10-frontend.md#22-the-internal-admin-console) · [The realm](../../infra/keycloak/README.md#the-platform-admins-realm) · [The workers](workers.md) |

---

The console is where the Horizon team sees tenants and changes their plans and limits. It is off in every environment until somebody turns it on (§2), and nobody reaches it from the internet (§1). While it is off or down, the operator commands do the same work.

## 1. What runs, and what does not reach it

One Deployment, `horizon-console`, of the `horizon` release (`infra/helm/horizon/charts/console`), with one pod of two containers:

| Container | Image | What it does |
|---|---|---|
| `web` | `horizon-console-web` | nginx on port 8080: the app, and `/console/` sent on to the service |
| `service` | `horizon-console` | `horizon_console`, on `127.0.0.1:8000` of the pod, so nginx is the only way to it from the network |

- **It has no address.** There is no `Service`, so no Ingress or gateway route has anything to point to. The chart has no value for one and refuses to render a value that it does not know. `tools/tests/test_console_deployment.py` fails when anything in `infra/` gives it a way in.
- **Nothing in the cluster connects to it, and it connects to three things** besides DNS: PostgreSQL, the identity provider and the collector (its NetworkPolicy). With step 6 of §2 it connects to a fourth, ClickHouse. `sandbox` enforces no NetworkPolicy ([13 §8.2](../01-architecture/13-hosting-substrates-and-sandbox.md#82-network)): there, another pod can open nginx, and still needs the token of a platform admin.
- **It holds one credential,** the password of the database role `console_rt`. The chart names each setting, so anything else in its Secret never reaches the process. The service does not start with a credential of another process or as another database role, and its last log line names the variable.
- **The sign-in page is not private.** The realm `horizon-platform` is on the environment's Keycloak, whose address customers use too. That page alone opens nothing: it asks for the password and the security key, and sends people back to their own computer only.

## 2. Turn it on in an environment

A person does each of these, in this order:

1. **The registry.** The deploy's pull token (`GHCR_PULL_TOKEN`) can read the packages `horizon-console` and `horizon-console-web`.
2. **The database role** `console_rt` exists and can sign in ([08 §4.3](../01-architecture/08-multi-tenancy-and-security.md#43-database-roles-and-runtime-credentials)). The migrations give it its rights.
3. **The Secret** `horizon-console`, in the environment's secret store with its ExternalSecret:

   | Key | Value |
   |---|---|
   | `HORIZON_PG_HOST`, `HORIZON_PG_PASSWORD` | The database, and the password of `console_rt` |
   | `HORIZON_PG_PORT`, `HORIZON_PG_DATABASE` | Only where they are not `5432` and `horizon` |

4. **The realm** `horizon-platform` is imported, and the first platform admin has an account ([how](../../infra/keycloak/README.md#the-platform-admins-realm)).
5. **A pull request** that changes `infra/environments/<env>/console.values.yaml`: `enabled: true`, `signIn.issuer`, the single addresses of `identityProvider`, and `telemetry.endpoint`. `ci` fails when one that is required is missing. In `sandbox` it also fails until the [capacity budget](../01-architecture/13-hosting-substrates-and-sandbox.md#51-capacity-budget) has room for 25m of CPU and 224 MiB.

6. **The numbers that a customer lets support see** ([support access](support-access.md)), in the same pull request or a later one: `numbers.url`, ClickHouse's address over https, `numbers.database` where `HORIZON_CH_DATABASE` of the other roles is not `horizon`, and the addresses of `network.destinations.clickhouse`. No credential: PostgreSQL gives one with each read. Without this step the console works and says that it does not reach the numbers. The chart does not render with half of it.

The next deploy starts it, and `smoke.sh` checks it. **A console that does not get ready rolls the whole deploy back,** the customers' roles included, since they are one release: a missing key of the Secret, an identity provider that is not at the addresses given, a realm that is not imported. The version before goes on running.

Tenants asked for in it are created by [the provisioner](provisioner.md#3-turn-it-on-in-an-environment), which is turned on apart. Without it everything else here works, and a request says after 5 minutes that nothing carries it out.

To turn it off, set `enabled: false`: the next deploy removes the pod. Changes made in it stay.

## 3. Reach it

It takes three things: access to the cluster that allows a port-forward to a pod in `horizon`, an account of `horizon-platform`, and its security key.

1. Open the way in, and leave it running:

   ```bash
   kubectl -n horizon port-forward deploy/horizon-console 5174:8080
   ```

2. Open <http://localhost:5174>. The port has to be 5174: the realm sends people back to no other.
3. Sign in. The first sign-in registers the key.
4. Stop the command when done. After a deploy it has to be started again.

Whoever may port-forward sees the sign-in page and no more. Each change is in the tenant's audit log with the person's id.

## 4. When it does not work

| What you see | Look at |
|---|---|
| "The console is not answering" in the app | `kubectl -n horizon logs deploy/horizon-console -c service`. Then `curl http://localhost:5174/readyz`, which says whether the database and the identity provider answer |
| The pod restarts, and the last line names a variable | A setting of another process, or another database role. Correct the values or the Secret |
| `identity` is not ready, and a deploy rolled back | The addresses of `identityProvider` in the values, and that the realm is imported |
| Keycloak refuses the address it should send you back to | The local port was not 5174 |
| Every change is refused as made by somebody else | Something between the browser and the service changes the `ETag`. nginx must not compress (`infra/docker/console-web/nginx.conf`) |

It has no alert of its own: nobody outside the team depends on it.
