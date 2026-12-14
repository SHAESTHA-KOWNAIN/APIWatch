# Task 3.0 reconstructed prerequisites

The user authorized these specification-derived replacements on 14 December 2026. The five original reference files remain unavailable. [Sanitized execution record](results.md) includes UTC times, PIDs and task IDs. Use the existing isolated environment below. For first-time setup see the preflight at the end.

## Reproduce

Leave development writes idle. From PowerShell at the repository root with Docker Desktop, PostgreSQL 16 and Ubuntu WSL running, execute in order. Stop on a nonzero exit. OpenSSL is required in Ubuntu.

```powershell
docker compose ps
wsl.exe -d Ubuntu -- bash -lc 'cd /mnt/c/Users/minha/Projects/APIWatch/tools/spikes && source ~/.venvs/apiwatch-spike-30/bin/activate && python -m pip install -r requirements.txt && python -m pip check && ~/.venvs/apiwatch/bin/ruff check .'
wsl.exe -d Ubuntu -- bash -lc 'cd /mnt/c/Users/minha/Projects/APIWatch/tools/spikes && source ~/.venvs/apiwatch-spike-30/bin/activate && python -m pytest -q -s --tb=short test_db.py test_race.py test_ssrf.py'
& .\tools\spikes\celery_prefork\run.ps1
docker ps -a --filter name=apiwatch-spike
```

Expect 77 passes, unchanged fingerprints twice, delivery counts [1, 2, 1], PASS prefork matrix and no spike container. Timing and winner distributions vary. Record the failed assertion and sanitized events if a check fails. Never replay signals manually.

## Traceability and observed results

All rows passed. Pytest functions below use the `test_` prefix.

| Requirement | Test | Evidence |
|---|---|---|
| Schema §§2–3 run and attempt constraints, frozen configuration and duplicate slots | test_db.py lifecycle, attempt_constraints, snapshot, fencing | Required fields, valid outcomes, unique attempts, all six settings, version and unique slot |
| Claims, takeover and fencing | fencing, soft_abort, finalization_guards | Lost token blocked on insert, finish, abort and lock. Abandoned work, TIME_LIMIT, edit, pause and deletion branches |
| Slot expiry, sweeper and valid leases | overdue_slot_boundary, expired_queue, damping, lease_sweeping | NEVER_STARTED, WORKER_LOST, 15/75/120 s boundaries, once per expiry, third claim cap and no action during live leases |
| Schema §3.1–2 contention | test_race.py dispatch_claim_resume, siblings | Six independent dispatchers, eight claimants, exact token ownership. PostgreSQL blocking observed, unique violation, failed transaction, rollback, reuse and zero-row sibling |
| NFR-6, Appendix A address/DNS policy | test_ssrf.py public, blocked, numeric, dns_privacy | Both IP families, transition networks, ambiguous hosts, mixed/empty answers, DNS_ERROR, private query and credential suppression |
| Pinned IP, Host, TLS, redirects | real_tls_rebinding, wrong_certificate, redirect_recheck, redirect_limit | Fresh resolution, changed answer rejected, real hostname verification, ignored proxy, headers only, per-hop checks and shrinking budget |
| Single deadline | deadline, resolver_exhausts_budget, drip | Simulated DNS, TCP, TLS, write and read timeouts plus real slow TCP headers |
| Architecture §3.5 | celery_prefork/run_spike.py experiment, hard_kill, probe, main | Blocked socket receive, soft and hard events, queue wait, hard timeout, child loss and stopped child, live SQL lease, delivery counts and replacement tasks |

## Boundaries and interpretation

- The SQL harness reads the schema §2 DDL directly, strips full-line query comments and binds numbered markers through Psycopg. Only UUID databases receive DDL and fixture writes. It compares sorted public table contents before and after. Initial harness corrections handled comment placeholders, fixture IDs, the actual NOT NULL constraint on claim_count and the overdue boundary. No SQL changes.
- A monitor overdue by at least one interval produces a clamped slot already at expiry. Within the same transaction a second dispatch creates a distinct current slot. The former is unclaimable and swept as NEVER_STARTED. This deserves attention when reviewing coverage accounting.
- Appendix A code is preserved after a provenance header and import-order lint directive. Test adapters apply Phase 2 host parsing and IP policy, inject DNS answers and map synthetic dnspython failures. Only the physical dial is redirected to an ephemeral loopback listener after checking the public IP argument. TCP and TLS with a temporary self-signed trust anchor are real. No public DNS, production resolver, external endpoints or production integration were tested.
- The launcher uses digest-pinned ephemeral Redis, a random password, a loopback-only port and unique queue. Prefork has one child, late acknowledgements, reject on worker loss and prefetch 1. Signals use a pinned pidfd after parent, process group and per-run marker checks. The parent is the owned subprocess. Broker removal clears all disposable keys.
- Short per-call limits exercise the mechanism. Both observed reaps were less than 0.15 s beyond three seconds, inside the ten-second margin between W+20 and W+30. This is local evidence with a responsive parent. Frozen parent, container suspension, Redis visibility timeout, other pools, prolonged load and Beat remain unverified. Redelivery counts cover the observation window only.

## Reproduce the preflight

PowerShell at the repository root, with Docker Desktop running. The digest pins Redis 7.4.12. The container has an isolated network, no published ports and memory-backed data. It exits after the ping.

```powershell
docker compose ps
docker run --rm --network none --tmpfs /data --user redis redis@sha256:7f7d30b7fdd09467bac58198a1f166dd69789d348d4fe859cccb20e0cf287fbe sh -ec 'redis-server --version && redis-server --daemonize yes --pidfile /tmp/redis.pid --bind 127.0.0.1 && timeout 5 redis-cli ping && redis-cli shutdown nosave'
```

Ubuntu WSL with the existing development PostgreSQL service. The database check reads development counts and creates a unique empty database on the same local server. It closes both independent connections before dropping only the database it created. Run while development writes are idle.

```bash
cd /mnt/c/Users/minha/Projects/APIWatch/backend
source ~/.venvs/apiwatch/bin/activate
python -m pip check
python manage.py check
python manage.py migrate --check
python manage.py showmigrations monitors
python manage.py shell < ../tools/spikes/check_database.py
python -m venv ~/.venvs/apiwatch-spike-30
source ~/.venvs/apiwatch-spike-30/bin/activate
python -m pip install -r ../tools/spikes/requirements.txt
python -m pip check
python -m pip freeze
celery --version
```
