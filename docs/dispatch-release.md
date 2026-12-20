# Dispatch and dashboard release checklist

This branch is for local testing. The production API, Railway settings, credentials, domain and Starshipit configuration have not been changed. Keep the carrier display name Warex Logistics and the service code `WAREX_STANDARD`. The optional Starshipit order importer is separate from the carrier integration.

## Repeat the local checks

Use a non-root account, a checkout containing commit `11a4497`, Python with both service requirements and pypdf installed, and PostgreSQL server tools on PATH. Run from the repository root. These checks use temporary local databases. Do not load production secrets or use customer records.

```sh
python3 tools/check_dispatch.py
python3 tools/carrier_validation/validate_postgres.py --pg-bin "$(dirname "$(command -v pg_ctl)")"
```

The first command checks selected carrier files against the production integration commit, runs the API and dashboard test suites, and exercises dashboard navigation with Streamlit AppTest. The live-mode test uses synthetic data locally. It checks booking retries, parcel labels, order assignment, driver updates and tracking. The second command checks the UAT flow including parallel requests and restart behaviour.

On the local PostgreSQL 18 run, 64 API and integration tests and 13 dashboard tests passed. The dashboard smoke test covered 15 pages with 10,000 synthetic orders. A single warm run gave the following measurements. These measure local application work and exclude browser rendering and the production network.

| View | SQL statements | Local time |
| --- | ---: | ---: |
| Dashboard | 5 | 35 ms |
| Orders, first page | 6 | 120 ms |
| General settings | 3 | 28 ms |
| Route planning | 9 | 112 ms |
| Analytics | 6 | 375 ms |

## Before a production release

1. Use an isolated staging database and separate test credentials. Keep real email delivery and external order sync off. Use the WebPlatform and DriverAPI service roots. The driver service runs DriverAPI/driver_api_server.py.
2. Set DATABASE_URL explicitly for the staging database in the migration process. Run `python3 WebPlatform/migrate.py` once from the repository root with schema privileges. Verify the indexes and rerun the migration to check compatibility. Stop on migration errors. Investigate invalid indexes before retrying.
3. Only after migration, test `WAREX_SCHEMA_MANAGED=1` to skip routine schema setup. The API still runs the existing carrier table initialization and needs its existing permissions. Test connection counts across processes before increasing workers. Check API readiness at `/ready`.
4. Compare the existing and candidate services using synthetic bookings. Check rates, authentication, errors, parcel identifiers, label contents, retries, dispatch, cancellations, failures and tracking. Verify UAT records stay out of production orders. Stop if any carrier behaviour changes. Keep all existing URLs, credentials and payloads.
5. Check admin, partner and driver access in a browser, including refresh, sign-out, recovery and revocation. Old URL login tokens are no longer accepted. A hard refresh can require another sign-in. Check mobile layouts, delivery evidence and map controls. Evidence remains in PostgreSQL and loads on demand.
6. Measure staging latency and errors under concurrent dashboard and API traffic. Compare the median and slowest 5% against the previous build. Check connection usage, query plans, duplicate assignments, stale reads, and failed notifications. Verify provider delivery separately with an approved test recipient.
7. Leave `WAREX_EMAIL_QUEUE` unset for synchronous mail during the initial rollout. To test the optional queue separately, migrate first, configure a mock mail transport in isolation, set `WAREX_EMAIL_QUEUE=1` in both services and a dedicated worker using the same database, and run `python3 DriverAPI/mail_worker.py`. Verify retries, duplicate suppression, and backlog recovery before enabling it with real delivery. Never enable producers without a working consumer.
8. Keep production deployment separate from local testing. Record existing revisions and configuration. Release one service at a time only after compatibility checks pass. Monitor request errors, tracking, label generation and latency. On regression, revert the affected service and its flags to the recorded revision and configuration. Keep additive schema changes in place. If using queued mail, pause producers and reconcile pending jobs before resuming synchronous sending. Never replay real bookings for verification.

## Version history and recovery

- `archive/main-5b66302` preserves the original GitHub main branch.
- `stable/production-11a4497` records the verified running source for both Railway services before this release. It corresponds to the remote `codex/restore-railway` revision. The local branch of the same name also contains unpublished documentation history. Recover from the tag.
- `candidate/dispatch-0421b8c` records the backend changes that passed the 77 local tests and dashboard smoke checks. It is a candidate pending hosted validation.

To inspect or test the original production source without altering the current checkout, create a separate working tree.

```sh
git fetch origin --tags
git rev-parse 'stable/production-11a4497^{commit}'
git worktree add -b codex/recover-11a4497 ../warex-recovery stable/production-11a4497
```

The expected full commit is `11a44978650b51bf1f601d41926b8da09f29c21c`. Creating a working tree does not deploy anything. To roll back a release, select the previous successful deployment for each affected service in Railway and verify its commit, service root, variables and start command before restoring it. Confirm health and existing tracking reads afterward. If previous deployments are unavailable, deploy the verified tag revision from a recovery branch. Avoid force pushes and branch resets.

For future releases, keep each change on a feature branch with a descriptive commit and associated tests. Record the previous running commit and configuration changes before deploying. Push annotated candidate tags after local checks and add a new stable tag only after verifying the running version. Never move an existing stable tag. Exclude secrets, customer data, database exports and local handoff material from commits. Git recovers source code. It does not recover database contents or Railway secrets.
