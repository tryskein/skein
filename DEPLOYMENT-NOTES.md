# Deployment notes

The non-obvious parts of installing and releasing Skein, the ones an operator
would not guess: short entries with verified facts.

Entry format: **what is required** → **why** → **how to check/do it**.

---

## 1. PostgreSQL locale and encoding

**Required:** encoding `UTF8`; database locale — **anything except `C` and `POSIX`**.

**Recommendation (the same for everyone, whatever language your organisation uses):**

| PostgreSQL version | What to set |
|---|---|
| 17+ | **`pg_c_utf8`** — builtin provider |
| 16 and below | any UTF-8 locale, for example `en_US.utf8` |

**Why.** Locale is not encoding. Encoding decides which bytes represent a
character (`UTF8` is correct, and the data is intact under any locale). Locale
(`ctype`) answers the question "is this a letter?" — and `C` says "letter" only
for `a-z A-Z 0-9`. To the database, everything else is punctuation.

The line is drawn **by ASCII, not by language**. What breaks is not "Russian
text" but any non-ASCII letter — German `Müller`, French `café`, Spanish
`mañana`, Polish `Łódź`, Scandinavian `Malmö` included. An organisation without
a single Russian character hits this just the same.

**What `C` turns off, specifically** (measured on PostgreSQL 17.6, `C / C / UTF8`):

- **Duplicate issue detection** — the trigram layer (`pg_trgm`) drops non-ASCII
  characters before splitting a string into trigrams. `Привет Мир` → 0 of 10
  characters remain, 0 trigrams. The duplicate detector is blind to non-ASCII titles.
- **Five GIN indexes** (`issues.title`, `projects.name`, `project_aliases.alias`,
  `users.username`, `users.name`) — built on what is left, useless on non-ASCII
  data.
- **Case-insensitive search** (`ILIKE`) — degrades to case-sensitive.
  `'Ёлка' ILIKE 'ёлка'` → `false`. This affects issue-title search, full-name
  search in the user directory, and project names.
- **Case folding** — and it fails silently: only the ASCII part is folded.
  `lower('MÜLLER')` → `mÜller`, with no error.
- **Sort order** — by code points, not alphabetically:
  `Zebra, apple, Банан, Яблоко, арбуз`.

**What still works under `C`** (none of this needs changing):
data storage; full-text search `skein_search` (`to_tsvector` dictionaries
do not depend on `ctype`); the semantic layer of duplicate detection (the embedding
is computed outside the database); everything that works on ASCII — issue
identifiers, usernames, emails, statuses, labels.

**Why `C` is the default in the first place.** It is not an operator oversight.
glibc locales change their sort rules between OS versions: update the base
image, and indexes on text columns silently become incorrect and need a
`REINDEX`. `C` never changes. The default is a trade-off between version
stability and Unicode correctness, and stability wins by default. In particular,
CloudNativePG's `localeCollate` and `localeCType` fields have an **active default
of `C`** — so the cluster ends up on `C` not because the manifest author forgot,
but because the operator chose it for them; that applies to `template1` too, and
therefore to every database created in the cluster afterwards.

`pg_c_utf8` removes the trade-off: it knows Unicode properties (letters, case,
trigrams work for any alphabet) and is still version-stable, because it depends
on neither libc nor ICU.

**How to create:**

```sql
-- PostgreSQL 17+
CREATE DATABASE skein
  TEMPLATE template0
  ENCODING UTF8
  LOCALE_PROVIDER builtin
  BUILTIN_LOCALE 'C.UTF-8'
  LC_COLLATE 'C.UTF-8'   -- REQUIRED
  LC_CTYPE   'C.UTF-8';  -- REQUIRED: this is what includes non-ASCII in pg_trgm
```

**Two fields are not enough — all four are required.** `LOCALE_PROVIDER` + `BUILTIN_LOCALE`
fix `ILIKE`, `lower()`/`upper()` and sort order, but **not** `pg_trgm`: the flag
`database_ctype_is_c` is read from `pg_database.datctype` regardless of the
provider, and `pg_trgm` calls single-byte libc functions without passing them a
collation OID. Setting a collation on the argument does not help either —
`similarity(… COLLATE "pg_c_utf8", …)` gives the same wrong result.

Measured on PostgreSQL 17.6, three databases that differ only in locale fields:

| provider / BUILTIN_LOCALE | LC_CTYPE | `'Ёлка' ILIKE 'ёлка'` | `lower('MÜLLER')` | trigrams in `'Привет'` | similarity of different titles |
|---|---|---|---|---|---|
| libc | `C` | false | `mÜller` | 0 | **1.0** |
| builtin `C.UTF-8` | `C` | true | `müller` | **0** | **1.0** |
| builtin `C.UTF-8` | `C.UTF-8` | true | `müller` | 7 | 0.625 |

The middle row is a database configured only halfway. It passes a cursory
check and is still broken: `datlocale` shows `C.UTF-8`, case folding works, and
duplicate detection is blind. Without an explicit `LC_COLLATE`/`LC_CTYPE`, both
are inherited from `template0`, and on an affected cluster that means `C`.

The fix only arrives in PostgreSQL 19: PG18 moved `lower()` inside `pg_trgm` onto
a provider-aware path, but tokenisation still looks at
`database_ctype_is_c`. Until then, an explicit non-`C` `LC_CTYPE` is required on every
version.

CloudNativePG:

```yaml
bootstrap:
  initdb:
    database: skein
    owner: skein
    encoding: UTF8
    localeProvider: builtin
    builtinLocale: C.UTF-8
    localeCollate: C.UTF-8   # REQUIRED
    localeCType: C.UTF-8     # REQUIRED — includes non-ASCII in pg_trgm
```

On CloudNativePG, `localeCollate` → `--lc-collate` and `localeCType` → `--lc-ctype`
have a **default of `C`**. So `C` comes not from the manifest author forgetting
something but from the operator's active default — which is why a cluster
bootstrapped with `initdb` without these two fields ends up on `C` even with a
correct `builtinLocale`.

**How to check an existing installation:**

```sql
SELECT datname,
       pg_encoding_to_char(encoding) AS encoding,
       datlocprovider,
       datlocale,          -- populated when provider = b (builtin) or i (ICU)
       datcollate, datctype
  FROM pg_database
 WHERE datname = current_database();
```

It is wrong if `datctype = 'C'` — **whatever the provider**. When
`datlocprovider = 'b'`/`'i'`, `datlocale` holds the provider's locale, which
governs sort order, `lower()`/`upper()` and `ILIKE`; but `datctype` is **not
decorative** — `pg_trgm` and tsearch take their character classification from
it. A correct database has a non-`C` value in **both** places.

A quick functional check that works without knowing the provider — it
deliberately tests both mechanisms, because the first can work while the second
is broken:

```sql
SELECT 'Ёлка' ILIKE 'ёлка' AS ilike_ok,          -- should be true
       coalesce(array_length(show_trgm('Привет'),1),0) AS trgm;  -- should be > 0
```

**Caveat on sorting.** `pg_c_utf8` sorts by code points, not
alphabetically (`Банан, Яблоко, арбуз` — uppercase before lowercase). If a
particular list needs human alphabetical order, solve it in the query
(`ORDER BY name COLLATE "ru-RU-x-icu"`), not by changing the locale of the whole database.
Do not change the locale for the sake of sorting: ICU and glibc bring back the
version-drift problem for indexes.

**Changing the locale of an existing database.** It cannot be done in place — the
locale is fixed when the database is created. You need `dump` → create a new database
with the correct locale → `restore`. A separate `REINDEX` after a logical restore is
**not needed**: `pg_restore` runs `CREATE INDEX` again, and the indexes are built under
the new rules (verified on a real migration: all 126 indexes, including five GIN
`gin_trgm_ops` ones, came out valid). `REINDEX` is needed on other paths — editing
the catalog directly or making a physical clone — which are exactly the paths you
must not take.

**Check before the window:** unique functional indexes on `lower()`. Under the new
locale `lower()` starts folding non-ASCII characters, so strings that are distinct
today collapse into one, `CREATE UNIQUE INDEX` fails during the restore, and the
restore stops halfway. Count the conflicts in advance, on live data:

```sql
SELECT count(*) FROM (
  SELECT lower(name COLLATE "pg_c_utf8") FROM projects GROUP BY 1 HAVING count(*) > 1
) x;   -- expected 0
```

Tell users about the change in behaviour explicitly: after the migration `Проект` and
`ПРОЕКТ` are no longer different names.

**Plan the window.** Dump and restore time grows with the size of the database, so
measure both on a copy before choosing the window. Most of the downtime is usually
spent on stopping and starting the services and on the checks, not on the copy itself.

See issue sk-303.11.

**Check at service startup (sk-303.12).** Right after applying migrations,
skein-api runs the functional check described above against its own database —
`internal/dependencies.ClusterReadsUnicodeLetters` reuses the same
probe and the same SQL as the runtime duplicate check
(sk-228, `duplicateCtypeProbe` / `trigramLegibilitySQL` in
`internal/dependencies/duplicates.go` — not a second source of truth). On
`C`/`POSIX` (in any variant, including a database configured halfway as in
the table above) the service logs `slog.Warn` that spells out the consequence
("trigram-based duplicate-issue detection will not compare non-ASCII titles
at all", not merely the fact) and **carries on starting** — the degradation
deliberately does not become a refusal to start: purely ASCII content works
correctly under locale `C`, and crashing on anything but non-`C` would repeat
the sk-304 mistake (a required variable that took the whole API down). No
separate degradation flag is added to API responses either: the per-title
`degraded`/`degradedReason` from sk-228 is already more precise (it reacts to a specific
title, not to the cluster as a whole) — the decision and its rationale are recorded
next to the check code.

Since sk-303.12, the compose files of this repository (`docker-compose.local.yml`,
`docker-compose.test.yml`, `docker-compose.e2e.yml` and `docker-compose.production.yml`) set the locale explicitly —
`POSTGRES_INITDB_ARGS: "--locale-provider=builtin --builtin-locale=C.UTF-8
--lc-collate=C.UTF-8 --lc-ctype=C.UTF-8"` — instead of relying on the
`initdb` default of the base image. This only takes effect on a **new** volume, when
the cluster is first initialised — an existing developer database
is not reinitialised (see "Changing the locale of an existing database"
above).

**Related issues:** sk-303.11 (locale migration of an existing database),
sk-303.12 (locale check at service startup — so that a third-party installation learns about
the problem at once, not after months of duplicate detection silently failing; closed).

---

## 2. Releasing schema migrations

skein-api applies its own migrations at startup: `cmd/api/main.go` calls
`runMigrations` **before** it builds the router, and on a migration error the
process exits non-zero without ever opening the port. So "deploy the image" and
"migrate the database" are one event, and the shape of the release window is
decided by what sits in the pending migration chain — not by the size of the
code change.

### 2.1 Read the chain before you plan the window

**Required:** before every release, list the migrations that will apply on top
of the running schema, and read the header of each corresponding `.down.sql`.

**Why.** Reversibility is a property of the individual migration, not of the
release, and only the down-file states it. Three kinds, and the operator has to
know which of them is in the chain *before* the window opens:

| Kind | Rollback | Cost |
|---|---|---|
| additive — a new index, a new column with an inert default, a new table | unconditional | query performance only; not one row is lost |
| widening a closed set — a new value in a `CHECK` constraint, a new enum member | **conditional** — fails while a row carries the new value (2.5) | a human decision about those rows |
| destructive — `DELETE`, `DROP COLUMN`, `DROP TABLE` | **irreversible** | data, silently: the command exits 0 and nothing in its output says what left the database |

**How to check.** Diff the migration directory between the deployed tag and the
release tag, then read every `*.down.sql` header in the result:

```bash
git diff --name-only <deployed-tag>..<release-tag> -- src/migrations
```

Skein keeps the authoritative list of what a rollback drops in the down-file
header itself and **nowhere else**. A list retold in a second document drifts
from the original in silence, and the divergence is discovered *after* the
rollback, when there is nothing left to reconcile. Link to the header; do not
copy it.

### 2.2 One migrator, and never a mixed fleet

**Required:** exactly one API pod applies the migrations. When the chain deletes
rows or changes what existing rows mean, no other version of the service may be
running while it does.

**Why.** One direction is already guarded by the code: a new pod cannot serve on
an unmigrated schema, because migrations run before the router exists. The
reverse direction has no guard at all — old pods keep serving on the new schema,
and a rolling update makes exactly that state the normal case for the duration
of the rollout. For an additive chain that is tolerable. For a chain that
deletes history it is not: a statement like "the release must not reveal records
that were hidden under the rules in force when they were created" cannot be
shown to hold on a fleet running two rule sets at once. And rolling the image
back does not roll the data back, so the mixed window is not even cheap to
abandon.

**How to do it** — stop-all, in this order:

1. Scale every serving component (API, BFF, frontend) to zero replicas.
2. Confirm there is no pod in `Running` **and none in `Terminating`**. A
   terminating pod still holds its connections and still serves; the state to
   wait for is an empty listing across all three selectors, not a small one. If
   a pod hangs, deal with that pod — do not start the migrations around it.
3. If the chain contains an irreversible migration, execute the backup gate
   (2.3) now, with the database quiescent.
4. Change the image and bring the API up with **one** replica. That pod is the
   migrator; watch its log for the applied version and a clean (non-dirty)
   state. Never let two pods migrate concurrently.
5. Check the migrator's `/healthz` and `/ready`, and reconcile the migration's
   own counters with the preflight numbers (2.8).
6. Only then bring up the remaining API replicas and the other components.
7. Traffic last — once every new pod is ready, not just the first.

Infrastructure that neither reads nor writes the Skein schema (the message bus,
the cache) stays up throughout: nothing about stop-all requires breaking its
uptime, and queued outbox rows simply wait in the database until the service
returns.

### 2.3 The backup gate before an irreversible migration

**Required:** before a migration that deletes rows — preflight counts, a full
backup, a *proven* restore, and a recorded expiry date for the artifact. Until
all four exist, the new image does not start.

**Why.** After such a migration the only way back is a restore, and a restore is
only a way back if somebody has already proved that this particular artifact
restores. An untested backup is a belief, not a rollback plan.

**The four steps, and what each one actually proves:**

- **Preflight counts — taken while the database is quiescent and *before* the
  copy**, so the numbers describe exactly the state the copy freezes. The query
  must be strictly read-only: no DDL, no DML, no temporary tables, safe to run
  on live data. Naming the volume in advance is what the post-migration counters
  are later reconciled against; without it, "the migration completed normally"
  has nothing to be compared with. A zero in some class is not an error and not
  a reason to stop — a small installation legitimately has empty classes. Not
  taking the numbers is the error.
- **The whole database, not the affected table.** A single-table dump is not a
  backup here: recovery from an irreversible migration is the recovery of a
  database whose schema has since moved on, not of one table's rows.
- **Readable ≠ restorable.** Reading the artifact's listing and size back out of
  the object store proves the file exists and is legible; it does not prove the
  database unfolds. Restore it into a **separate** cluster — its own name, its
  own storage, never written into any service's `DATABASE_URL`, and never given
  the working cluster's archive identity (or it will start writing WAL into the
  same prefix as the working cluster). Then check that it holds data rather than an empty
  schema: the row counts must match the preflight report, and the recorded
  schema version must be the pre-release one. A mismatch means this is not the
  copy you think it is. Delete the check cluster the moment it has been
  confirmed — it costs storage and it misleads whoever finds it next.
- **Retention bounds the rollback window.** The artifact's lifetime *is* the
  period in which a data rollback is possible at all, and managed object stores
  commonly expire backups within days. Decide **before** the new image starts:
  either raise retention to cover the observation period, or take an independent
  copy outside that policy. Write down which of the two was chosen and **until
  what date the artifact is guaranteed to exist**. A release after which
  rollback is impossible, and nobody knows since when, is no better than a
  release with no backup at all.

**Two rules about people and code that are easy to skip and expensive to skip:**

- The person who confirms the restore should not be the person who starts the
  new image. One pair of eyes reading its own evidence is not a check.
- **The gate is deliberately external to the service.** No environment variable
  checked at startup, no permission row in the database, no lock inside the
  migration. A migration has no way to know whether a backup was taken, and a
  service that refuses to start turns a refused release into a riddle at the
  worst possible moment. Checkability comes from every step of the gate being a
  command with an observable result and a written-down outcome — not from the
  program declining to run.

**Practical note.** Keep the preflight query inside the image. Skein's Dockerfile
copies the whole of `src/migrations`, and `src/migrations/preflight/` rides along
with it, so in the release window the query is available from the running
container without cloning the repository onto the host. golang-migrate
ignores the subdirectory, so the file never enters the migration chain.

### 2.4 GitOps reconciliation will undo the procedure

**Required:** if the Deployments are reconciled by a GitOps controller, suspend
both the reconciliation and any automated image updates **before** the release
tags are published — and lift the suspension as an explicit last step of the release.

**Why.** `kubectl scale --replicas=0` is undone by the next reconciliation, so
the fleet quietly comes back up mid-window. Worse, a new semver tag that lands
in the registry while automated image updates are live is rolled out automatically, as a
**rolling update** — which violates the stop-all by itself, with nobody having
done anything wrong.

**Caveat in the other direction.** Suspending a shared reconciliation stops
*everyone else's* changes too, silently: already-running pods keep running, but
no other commits to that repository are applied while the window is open. That is the price
of stop-all — keep the window short, and treat a suspension left behind as an
incident of its own rather than as cleanup for later.

### 2.5 A rollback that fails on purpose, and the dirty state after it

**Required:** before launching a rollback, know whether it can succeed at all.
That is a query on live data, not a guess.

**Why.** A migration that widens a closed set rolls back by restoring the narrow
one, and `ADD CONSTRAINT` will not validate while a single row carries the new
value. The failure is deliberate: silently rewriting those rows into some other
value would write into the database a fact that did not happen. The tool must
stop and demand a human decision instead of choosing one.

```sql
-- Rows that block the rollback. Zero — the rollback will pass.
SELECT count(*) FROM notifications WHERE push_outcome = 'superseded';
```

**And if the rollback was launched anyway and failed, the migration tool is
completely stuck.** `schema_migrations` is left marked dirty, and in that state neither
`up` nor `down` works — both answer the same and do nothing:

```
error: Dirty database version 43. Fix and force version.
```

The fact you need to get out correctly: golang-migrate runs each
migration in a single transaction, so a failed statement rolled the *whole*
migration back — **the schema did not change**. The version the tool recorded
and the version the schema actually carries can therefore differ, and the one to
force is the one the **schema** carries. Forcing the other declares a rollback
that never happened, and the next `up` then tries to apply that migration on top
of objects that already exist.

Recovery, in this order:

1. **Ask the database what it actually holds** — the objects the migration
   creates, and the rows that blocked the rollback. Only the database answers
   "which version do I force"; a migration split across several transactions
   fails into an intermediate state and the answer is different again.
2. `migrate … force <the version the schema carries>`. `force` rewrites the
   bookkeeping row and touches nothing else.
3. **Decide about the blocking rows.** A human decision, not a step in a guide:
   those rows are a recorded fact, and deleting them loses it. The rollback
   becomes possible only when none remain.
4. Repeat the rollback — or `migrate … up` to return to the head. After step 2
   both directions work again.

### 2.6 State a rollback's consequences, not only its DROP list

**Required:** the release notes for a rollback say what the drop *implies at
runtime*, not merely which objects disappear.

**Why.** The list of dropped objects lives in the down-file and is derivable
from it. What is not derivable from it is the behaviour on the way back up. When
a rollback drops a rate-limiting table, it drops the frozen deadlines stored in
it, so a second `up` recreates the table empty and opens every window at once —
the worker's first tick is then entitled to notify everyone who has a reason.
For the operator that is a burst immediately after the second `up`, not a
gradual return, and no line in the DROP list says so.

Rollbacks are applied in the reverse order of their migrations.

### 2.7 Additive migrations still have a release-day question

**Required:** a new flag on historical rows takes the **inert** value by default,
and the migration asserts that it did before the next migration lands on top.

**Why.** Default such a flag to "on" and the entire archive enters the new
mechanic in a single tick on release day: counters, reminders and inboxes fill
with years of history at once. Skein's `issues.review_required` is
`NOT NULL DEFAULT false` for exactly this reason; the personal default that
applies to *newly created* issues is a separate setting, and that one is "on".
The two are easy to conflate and they are not the same knob.

**How to check.** Put the post-condition inside the migration — a
`RAISE EXCEPTION` if even one historical row came out on the wrong side. A
divergence then stops the release at the migration that caused it, instead of
being discovered several migrations later on top of a schema that has moved.

### 2.8 A data migration counts what it touched

**Required:** a migration that rewrites or deletes rows writes per-class counters
into a journal table, and the release reconciles them against the preflight
numbers.

**Why.** "The migration completed" and "the migration did what was expected" are
different statements, and only the second one is worth a release window. A count
taken by the migration itself, in the same transaction, against the live
database is the only number that the preflight figure can honestly be compared
with. Reading the counters is also how the migrator pod's log becomes evidence
rather than reassurance.

```sql
SELECT metric, value
  FROM migration_counters
 WHERE migration = '<migration name>'
 ORDER BY metric;
```

The rollback of such a migration removes its counter rows, so that a re-apply
does not double them — the up/down/up smoke test checks chain integrity, not the
return of data.

### 2.9 The first half-hour after the release

**Required:** read a newly enabled background mechanic's metrics as a **set**,
not one at a time.

**Why.** No single counter distinguishes "the worker is not running" from "there
is nobody to serve". Read them together, and each answers what its neighbour
cannot:

- a **tick** counter that grows says the worker is alive and walking its
  candidates; not growing means it is not working, whatever the others say;
- a **candidates selected** counter at zero *beside a growing tick counter*
  means the set is genuinely empty — normal, not broken;
- a **sweep failures** counter is what separates "broken" from "empty" when
  candidates are zero;
- a **work formed** counter at zero with non-zero candidates means the work is
  being selected but not produced;
- a **schedule lag** with a growing tail means the worker is falling behind its
  own schedule rather than failing outright;
- a **lost segment** counter is the visible side of duplicate protection between
  replicas. A steady low level is healthy; a level comparable to the work
  actually done means the replicas are walking the same candidates in lock-step
  and their tick phase should be spread.

The same reading applies to the transport side of a release: an outcome counter
broken down by outcome tells apart a delivery that was refused by configuration
from one that was superseded by a newer notification — the two look identical in
an undifferentiated failure count.

## 3. Installation settings and the release that introduces spaces

Since the spaces release an installation is shaped by skein-api environment
variables — the choices are walked through in
[`INSTALL.md`](INSTALL.md), the meaning of each variable is in the
`docs/env-reference.md` of each service repository. This section is about what
those settings do to a release window.

### 3.1 The release that introduces spaces is stop-all for api and web (D-11)

**Required:** the release that moves an existing installation to spaces runs the
stop-all procedure of 2.2 — no old api **and no old web** pod is running when the
first new api pod starts — and the backup gate of 2.3 runs before it.

**Why.** The chain of this release moves every existing project into a space
(`000071_spaces_transition`) and replaces the access rule the database applies
(`000073`, `000075`). An old api pod serving on that schema would answer with the
rules of the previous release on data the new rules govern — the very "mixed
fleet" 2.2 forbids. The old web cannot run next to the new api either, and the new
web cannot run next to the old api: the new web asks the api for the installation
settings at startup (`GET /api/v1/internal/instance-config` — the internal API
was still under `/api/v1` then; it is `/ui/v1` since the release of section 4);
an old api answers 404, and the new web exits at once without becoming ready.

The rollback is not free, which is what makes the backup gate mandatory here even
though nothing is deleted on the way up: `projects/skein-api/src/migrations/000071_spaces_transition.down.sql`
deletes every space, membership, invitation (with its tokens and emails) and
storage counter, and takes projects out of their spaces — whatever users created
after the release is gone. `projects/skein-api/src/migrations/000072_spaces_constraints.down.sql` fails while two
spaces hold projects with the same name, or a deleted account has no way to log
in. The down-file headers are the
authoritative list (2.1).

**How to do it:**

1. Before the window, write down the settings of the new release
   (`INSTALL.md`) and check them against the startup refusals (3.2). A
   contradiction found in the window costs the window.
2. Suspend GitOps reconciliation and automated image updates (2.4), then steps 1–3 of
   2.2: scale api, web and frontend to zero, wait for an empty listing, run the
   backup gate (2.3).
3. Steps 4–7 of 2.2: one api pod migrates. The transition needs an owner for the
   common space — the earliest **active admin** (defined in 3.2); without one the
   pod refuses before migrating (3.2) and the database is untouched.
4. Start web once api is ready: it reads the authentication mode from the api and
   waits for it at most `SKEIN_API_STARTUP_TIMEOUT_SECONDS` (default 60).
5. Lift the GitOps suspension as the last step (2.4), with the settings of the new
   release committed to the GitOps repository — a reconciliation must not bring
   back the old values.

### 3.2 Startup refusals — every condition, and where it stops

**Required:** know where each refusal stops the process, because that decides
whether the schema has already moved.

**Why.** skein-api checks settings in three places, and only the first two leave
the database untouched. Every refusal exits with code 1 before the HTTP listener
opens; a refusal caused by a contradiction is logged as
`contradictory settings (VAR, VAR, …): <reason>`, naming the variables.

**An active admin**, wherever this section says so, is a user with role `admin`
that is not deactivated, not deleted and not external. One definition serves
three places: the owner choice of the transition migration (`000071`), account
creation (`projects/skein-api/src/internal/accounts/create.go#ensureCommonSpaceOnce`)
and the startup check
(`projects/skein-api/src/internal/config/startup_checks.go#activeAdminExists`).
The startup check reads "not deleted" only once the `deleted_at` column exists
(migration 000069); on an older schema nobody is deleted. External admins cannot
exist (`CHECK users_external_not_admin`, migration 000033), so "not external" only
keeps the definitions identical.

**skein-api, `config.Load()` — before the database is opened.**
Contradictions decided by the variables alone (`projects/skein-api/src/internal/config/config.go#checkSettingConflicts`):

- `SKEIN_INSTANCE_ADMIN_ENABLED=false` and any of `SKEIN_INITIAL_ADMIN_EMAIL`,
  `SKEIN_INITIAL_ADMIN_PASSWORD`, `SKEIN_INITIAL_ADMIN_USERNAME`,
  `SKEIN_INITIAL_ADMIN_NAME`, `SKEIN_BOOTSTRAP_ADMIN_EMAIL`,
  `SKEIN_BREAKGLASS_ADMIN` set;
- `SKEIN_INSTANCE_ADMIN_ENABLED=false` and `SKEIN_OIDC_DEFAULT_ROLE=admin`;
- `SKEIN_INSTANCE_ADMIN_ENABLED=false` and `SKEIN_SPACE_CREATION=admin`;
- `SKEIN_SIGNUP_ENABLED=true` and `SKEIN_EMAIL_ENABLED=false`;
- `SKEIN_EMAIL_ENABLED=false`, `SKEIN_INSTANCE_ADMIN_ENABLED=false` and
  `SKEIN_AUTH_MODE` `local` or `hybrid`;
- `SKEIN_SIGNUP_ENABLED=true` and `SKEIN_AUTH_MODE` other than `local`.

Values of the installation settings (`projects/skein-api/src/internal/config/config.go#validateInstanceSettings`):
`SKEIN_SPACE_CREATION` outside `all`/`admin`/`none`;
`SKEIN_PROJECT_DEFAULT_VISIBILITY` outside `space`/`members`;
`SKEIN_SPACE_INVITE_TTL` or `SKEIN_EMAIL_DELIVERY_TTL` not above zero;
`SKEIN_SPACE_MEMBER_LIMIT` below 1; a negative owned-spaces limit, invitations-per-day
limit or quota; `SKEIN_PROJECT_PREFIX_MIN_LENGTH` outside 1–50; only one of the two
Turnstile keys; `SKEIN_TERMS_URL` or `SKEIN_PRIVACY_URL` not an absolute http(s)
URL; a blank `SKEIN_INSTANCE_NAME`; with `SKEIN_EMAIL_ENABLED=true` — any missing
`SKEIN_SMTP_*` or `SKEIN_APP_BASE_URL` (all named in one message), a port outside
1–65535, a TLS mode other than `implicit`/`starttls`, a `SKEIN_SMTP_FROM` that is not one
email address (a display name is allowed: `Skein <skein@example.com>`) or contains a line
break, a `SKEIN_APP_BASE_URL` that is not an absolute http(s) address of the web UI or carries
credentials (`user@`), a query (a bare `?` included) or a fragment (a bare `#` included)
(`projects/skein-api/src/internal/config/config.go#validateAppBaseURL`); with `SKEIN_OPERATOR_API_ENABLED=true` — a key shorter
than 16 characters, a port outside 1–65535 or equal to `PORT`. The older checks of
`config.Load()` (internal secret, monitor and MCP timings, VAPID, …) are described
with their variables in the api reference.

**skein-api, before migrations** (`projects/skein-api/src/internal/config/startup_checks.go#PreMigration`) — some
project has no space (on the schema before spaces: any project at all), and either
`SKEIN_INSTANCE_ADMIN_ENABLED=false`, or no active admin exists. **The database is
left exactly as it was**; fix the settings or reactivate an admin and start again.

**skein-api, after migrations** (`projects/skein-api/src/internal/config/startup_checks.go#PostMigration`) — **the
schema has already moved**; fix the settings, do not roll back:

- `SKEIN_INSTANCE_ADMIN_ENABLED=false` and a user with role `admin` exists,
  deactivated included;
- `SKEIN_INSTANCE_ADMIN_ENABLED=false`, no user exists, and either
  `SKEIN_SIGNUP_ENABLED=false` with `SKEIN_AUTH_MODE=local`, or
  `SKEIN_AUTH_MODE=keycloak` with `SKEIN_AUTO_PROVISION=false` — nobody could
  enter the installation;
- `SKEIN_COMMON_SPACE_ENABLED=true`, no common space exists, and
  `SKEIN_INSTANCE_ADMIN_ENABLED=false`;
- `SKEIN_COMMON_SPACE_ENABLED=true`, no common space exists, no active admin, and
  none is certain to appear: `SKEIN_INITIAL_ADMIN_EMAIL` into an empty user base,
  or SSO auto-provisioning (`keycloak`/`hybrid` with `SKEIN_AUTO_PROVISION=true`)
  that creates `SKEIN_BOOTSTRAP_ADMIN_EMAIL` (no account with that email yet) or
  gives every new user `SKEIN_OIDC_DEFAULT_ROLE=admin`.

**skein-api, writing the flags** (`projects/skein-api/src/internal/config/startup_checks.go#SyncInstanceSettings`)
— `SKEIN_INSTANCE_ADMIN_ENABLED` and `SKEIN_COMMON_SPACE_ENABLED` are written into
the single `instance_settings` row and read back; a read-back that differs means
another api process is writing a different value at the same moment, and the pod
refuses.

**skein-web, at startup** — no valid answer from
`GET /ui/v1/internal/instance-config` (`/api/v1/…` before the release of
section 4) within `SKEIN_API_STARTUP_TIMEOUT_SECONDS`
(retried with backoff); and, without waiting for the timeout: 401 (the two
`SKEIN_INTERNAL_SECRET` values differ), 404 (wrong `SKEIN_API_URL`, or an api
without the route — an old release), or a 200 body that is not the contract, an
unknown `authMode` included. The pod never becomes ready; there is no web-side
default mode.

### 3.3 Changing a setting: what has to restart

**Required:**

- **The authentication mode** (`SKEIN_AUTH_MODE`) is set on skein-api only, and
  changing it restarts **both** services: stop web, restart api, start web. web
  reads the mode once, at startup, and builds its authentication scheme from it;
  a web started before the change keeps the old scheme. skein-web has no mode
  setting of its own — `Authentication__Mode` and `Authentication__Hybrid` are not
  read any more.
- **A behaviour flag handed to the browser** (registration, mail, the Turnstile
  site key, the minimum prefix length, the terms and privacy URLs) needs a restart
  of skein-api only: web answers `GET /api/auth/config` with the values the api
  holds at the moment of the request.
- **`SKEIN_INSTANCE_ADMIN_ENABLED` and `SKEIN_COMMON_SPACE_ENABLED`** are changed on
  every api replica at once (scale to zero, then up), never by a rolling update.
  They live in one database row that each starting replica overwrites with its own
  value, and the code reads that row, not its own environment: the database access
  function reads the admin flag on every request, account creation reads the
  common-space flag. During a rolling update the value of the last replica to
  start applies to all of them.

**Not supported:** switching an installation that has admins to
`SKEIN_INSTANCE_ADMIN_ENABLED=false`. Startup refuses while any user holds role
`admin`, and the last admin cannot be demoted. A SaaS installation is a new
installation.

### 3.4 The operator port never goes through the ingress

**Required:** with `SKEIN_OPERATOR_API_ENABLED=true` the operator API listens on
its own port (`SKEIN_OPERATOR_API_PORT`, default 5101, never equal to `PORT`). That
port is not published through the Ingress / Gateway, and a NetworkPolicy admits it
only from the operator's own workload. In docker-compose the port is not published
to the host.

**Why.** The operator API blocks, unblocks and deletes accounts (US-11). Its only
guard in the application is one key (`SKEIN_OPERATOR_API_KEY`, at least 16
characters, from your secret store); the network boundary is the second one, and it is the
deployment's job. The public port does not serve the operator API, and the
operator port does not serve the public one — so routing the operator port
through the public gateway gains nothing and exposes a privileged surface.

**How to do it (Kubernetes):**

- Declare the operator port on the api container, but keep it out of the Service
  the gateway routes to — a separate ClusterIP Service (or none, if the operator
  reaches pods directly) that no Ingress / HTTPRoute references.
- A NetworkPolicy on the api pods: ingress on the operator port only from the
  operator's namespace/pod selector; the existing rules for `PORT` stay as they are.
- Check from outside: a request to the public host on the operator paths does not
  reach the operator API, and the operator port is not reachable from a pod outside
  the allowed selector.

**What listens there** (`projects/skein-api/src/internal/operator/contract.go`, T042):
`POST /operator/v1/accounts/block`, `/unblock` and `/delete`, the account named by
`{"email": …}` in the body. Every request, to any path, must carry the header
`X-Skein-Operator-Key` equal to `SKEIN_OPERATOR_API_KEY`; otherwise 401
`operator_unauthorized` before routing. Requests are counted in
`skein_operator_requests_total{operation,result}`. The operator server starts and stops with
the main one, in the same shutdown window; if its port cannot be bound, the api process
exits with an error, just as it does for the main port.

### 3.5 Outgoing mail: the queue and the delivery worker

**Required:** with `SKEIN_EMAIL_ENABLED=true` the api pods may reach the SMTP relay
(`SKEIN_SMTP_HOST`:`SKEIN_SMTP_PORT`) — an egress NetworkPolicy, if one is in
force, must allow it; the SMTP credentials come from your secret store; the relay's
certificate must be trusted by the system roots of the api image (there is no
plaintext mode: `implicit` is TLS from the first byte, `starttls` refuses a relay
that does not offer STARTTLS); `SKEIN_APP_BASE_URL` is the address users open the
UI at — every link in an email is built on it.

**Why and what to expect.** An email is not sent by the request that caused it.
The action writes a row into `outgoing_emails` in its own transaction
(`projects/skein-api/src/internal/mail/enqueue.go#Enqueue`), so a committed action always has its email queued and a
rolled-back one never does. The row holds no token and no rendered text. Two
background workers inside every api process take it from there
(`projects/skein-api/src/cmd/api/email_workers.go#startEmailWorkers`):

- **the mail worker** (`projects/skein-api/src/internal/mail/runner.go#Runner`) runs
  only with `SKEIN_EMAIL_ENABLED=true`. Every 5 s it leases up to 20 ready emails
  with `FOR UPDATE SKIP LOCKED` for 2 minutes, so several replicas share the queue;
  a lease that runs out (a pod killed mid-attempt) returns the email to the queue.
  The link token is issued at the start of each attempt, not when the email is
  queued, so an email queued before a restart goes out after it with a valid link;
  an action no longer open (invitation revoked, newer request) ends the email as
  `cancelled`. One SMTP session is bounded by 15 s to connect and 60 s overall.
- **failures** are classified in one place
  (`projects/skein-api/src/internal/mail/smtp.go#Classify`). A 5xx reply to
  `MAIL FROM`, `RCPT TO` or `DATA`, or an address that is not an address, ends the
  email as `rejected` at once. Everything else — 4xx, network, TLS, timeout, a relay
  without STARTTLS, a 5xx to the greeting, `EHLO`, `STARTTLS` or `AUTH` (a wrong
  password is a relay problem, not the email's) — is retried after 30 s, doubling
  up to 10 min, with no attempt limit, until the email's deadline:
  `SKEIN_EMAIL_DELIVERY_TTL` after it was queued (default `24h`). Then it ends as
  `expired`.
- **the mail cleanup** (`projects/skein-api/src/internal/mail/cleanup.go#CleanupRunner`)
  runs always, once at start and then hourly. It ends as `expired` every queued
  email past its deadline — so turning mail off does not leave emails pending
  forever — and deletes final emails 30 days after their outcome, and at once
  those addressed to a deleted account.
- **the invitation expiry** (`projects/skein-api/src/internal/invitations/expiry.go#Expirer`,
  T040) runs always, once a minute, wired with the two above
  (`projects/skein-api/src/cmd/api/email_workers.go#startEmailWorkers`). A pending
  invitation past its `SKEIN_SPACE_INVITE_TTL` gets the status `expired`, and its tokens
  and unsent emails are retired, whether or not mail is on. The same tick deletes the
  journal of invitation sends older than 24 hours.
- **delivery is at least once:** a pod that dies after the relay accepted an email
  but before recording it sends it again on the next lease, with a new link; the
  first link then stops working.
- **what to watch:** `skein_email_deliveries_total` (by kind and outcome),
  `skein_email_retries_total` (a sustained rate means the relay is unreachable or
  misconfigured), `skein_email_runner_errors_total` (failed passes — the database).

At shutdown the api waits for the workers it started — the mail cleanup and the invitation
expiry always, the delivery worker only with `SKEIN_EMAIL_ENABLED=true`: an attempt in flight
records its outcome before the process exits.

For a release window this means: queued emails wait in the database through a
stop-all, like the outbox rows (2.2) — but their deadline keeps running. A window
longer than `SKEIN_EMAIL_DELIVERY_TTL` expires everything queued before it: the
first api pod to start runs the cleanup and ends them as `expired`, even with mail
turned off.

## 4. The release that introduces the public REST API

This release gives skein-api a public REST API on a port of its own and moves
the internal API of the web UI from `/api/v1` to `/ui/v1`. Every variable named
below is described in `projects/skein-api/docs/env-reference.md`.

### 4.1 No new setting is required; the public API is on by default

**Required:** nothing, to keep an existing installation working. Decide only
whether the public API is reachable from outside (4.3).

**Why.** `SKEIN_PUBLIC_API_ENABLED` defaults to `true` and
`SKEIN_PUBLIC_API_PORT` to `5103`; every other `SKEIN_PUBLIC_API_*` variable has
a default or is optional. `SKEIN_PUBLIC_API_URL` (the address clients use) is
optional: without it `/api/v1/openapi.json` has no `servers`, the API keys page
of the web UI says the address is not set, and skein-api logs a warning at
startup. A malformed value of any of these variables stops the start
(section 3.2, first group), so check what you set before the window.

**How to do it:** to switch the public API off, set
`SKEIN_PUBLIC_API_ENABLED=false`: the port then does not listen, `/api/v1` and
`openapi.json` are not served, the API keys page says the public API is off,
and the web UI and `/mcp` work as before. To publish it, give it a host name of
its own and set `SKEIN_PUBLIC_API_URL` to that address (`INSTALL.md`).

### 4.2 The transitional release: both prefixes on the main port

**Required:** roll out skein-api of this release before or together with
skein-web of this release, as an ordinary rolling update. Before the **next**
skein-api release, every skein-web must run this release or a newer one.

**Why.** skein-web keeps the browser's paths (`/api/v1/*`) and forwards them to
skein-api's `/ui/v1/*`; its own startup call moves to
`/ui/v1/internal/instance-config` too. skein-api of this release accepts the
internal API on its main port under **both** `/api/v1` and `/ui/v1`, so an old
web and a new web both work against it, and open browser tabs keep working
through the rollout. The order matters only if a new web pod starts while an
old api still serves: the old api answers 404 on `/ui/v1`, and the new pod
never becomes ready (section 3.2) — the old web pods keep serving, so there is
no outage, but the web rollout waits until the api is upgraded. The next
skein-api release removes `/api/v1` from the main port; a web older than this
release does not work against it.

For release R, which also introduces the service-call marker, this order does
not apply: follow 4.7.

**How to check:** after the rollout every skein-web pod is ready (its startup
call to `/ui/v1/internal/instance-config` succeeded), and the UI still works in
a browser tab that was open before the release.

### 4.3 Who may reach the public port is decided by the ingress

**Required:** the public port is reached only through the TLS proxy, Ingress or
Gateway that you choose to route to it, on a host name of its own. If the
installation must not be reachable by API key from outside, do not route the
port (or restrict the route there).

**Why.** On the public port skein-api accepts any valid API key of any active
user of the installation, internal and external users alike, as `/mcp` does
(section 6). The network boundary is the deployment's job, as for the operator port
(3.4) — only here the port is meant to be routed. The port serves nothing but
`/api/v1`: no `/ui/v1`, `/mcp`, `/agent/v1`, `/metrics` or health routes. The
public API sends no CORS headers; browsers on other origins cannot call it.

**How to do it:** the examples publish it on `127.0.0.1` in Compose
(`docker-compose.production.yml`, for a TLS proxy on the same host) and route
it with a separate Ingress (`deploy/kubernetes/ingress.yaml`, `skein-public-api`)
or a separate Gateway listener and HTTPRoute (`deploy/kubernetes-cilium/`). A
NetworkPolicy should let only the ingress controller reach port 5103.

### 4.4 Behind a proxy, declare it: `SKEIN_PUBLIC_API_TRUSTED_PROXIES`

**Required:** behind a TLS proxy, Ingress or Gateway, set
`SKEIN_PUBLIC_API_TRUSTED_PROXIES` to the addresses that proxy connects from,
and make the proxy overwrite (not pass on) the `X-Forwarded-For` a client sends.

**Why.** Failed authentications on the public port are limited per client IP
(`SKEIN_PUBLIC_API_AUTH_FAILURES_PER_MINUTE`, default 20) before the key is
checked. The client IP is the direct peer; `X-Forwarded-For` / `X-Real-IP` are
believed only from a trusted proxy. Left empty behind a proxy, every client
shares the proxy's IP: twenty bad keys a minute from anyone put that IP over
the limit, and then only keys that authenticated in the last 15 minutes still
pass — every other client, a valid key included, gets 429 until the window
ends. Trusting a range wider than the proxies lets anything in it forge the
header.

**How to do it:** `docker-compose.production.yml` defaults it to the compose
network (`SKEIN_NETWORK_SUBNET`), which is where a proxy on the host arrives
from. A proxy on another host connects from its own address, outside that
network: set the variable to that address (`203.0.113.10/32`). Set it empty if
the port is published to clients with no proxy in front.
The Kubernetes example sets the pod network of the ingress controller in
`configmap.yaml`; read the real range from your cluster (with Cilium Gateway,
the address Cilium's Envoy connects from).

### 4.5 Limits are per replica; routine 4xx are not alerts

- **The request limit per key** (`SKEIN_PUBLIC_API_RATE_LIMIT_PER_MINUTE`,
  default 100) and the limit of failed authentications are counted in the
  memory of each skein-api replica, so the effective limit is the value times
  the number of replicas (two in the Kubernetes example: up to 200 requests a
  minute per key). A replica that restarts starts its counters at zero.
- **Alerting.** The public API answers routine outcomes with 4xx: 401, 403,
  404, 409, 412, 422, 428 and 429 are client errors or business outcomes of a
  correct service, not failures. Do not alert on them; alert on 5xx of the
  public port as for the main one. The request metrics tell the public and the
  internal surface apart.

### 4.6 There is no rollback below this release

**Required:** treat this release as forward-only. If it goes wrong, the fix is
the next release, not a downgrade of skein-api.

**Why.** The migrations of this release give every API key permissions, a scope
and an expiry and move existing keys to that model (existing keys keep working:
no expiry, the widest permissions). An older skein-api does not know these
columns and their meaning, so running it on the migrated schema is not
supported. Run the backup gate of 2.3 before the window all the same: it
protects the data if the migration itself fails; it is not a way back to the
older release once this one has served.

### 4.7 The release that introduces the service-call marker: release R

Release R is the first release in which skein-web marks its own calls to
skein-api with the header `X-Skein-Service-Call: 1`, and skein-api refuses the
service routes of its internal API without it (`403 service_call_required`).
The same release R carries the move of the internal API to `/ui/v1` and the
migrations of the public REST API described in this section. This subsection is
the only place where the rollout of release R is written down; other documents
link here.

**Required — the release rule for R.**

1. **A rollout with downtime.** Before the release tags are published, suspend
   GitOps reconciliation and automated image updates (2.4). Stop every replica
   of skein-web and skein-api. Start the new images only when no pod of either
   service is `Running` or `Terminating` (2.2); then start both. Lift the
   suspension only once the desired state in the GitOps repository already
   names the release R images for both skein-web and skein-api, so that a
   reconciliation cannot bring a pod back on skein-web 1.0.1 or skein-api
   1.1.0. While the desired state still names the previous pair, the
   suspension stays.
2. **No mixed pair, in either direction.** skein-web without the marker against
   skein-api with the check does not work (first symptom below). skein-web of
   release R against skein-api 1.1.0 does not find `/ui/v1` (second symptom
   below). The order of 4.2 (skein-api first) and the order the marker needs
   (skein-web first) are opposite, so there is no rolling order that works: for
   release R this subsection replaces the order of 4.2.
3. **The gates of 3.1 do not apply.** The backup for the spaces migration and
   the active-administrator check of 3.1 belong to the spaces release, not to
   release R. The backup gate of 2.3 for the migrations of this section applies
   as 4.6 says.
4. **No rollback below R.** Release R is forward-only, as 4.6 says: a fix is the
   next release, never a return of the images to skein-web 1.0.1 or skein-api
   1.1.0.
5. **The two symptoms of a broken rule differ** — each is described below on
   its own.
6. **A line for the person who prepares the release.** The commit bodies in
   skein-web and skein-api that introduce the marker carry the line
   `Changelog (upgrade notes): stop-all skein-web and skein-api; forward-only, see DEPLOYMENT-NOTES`,
   so that the upgrade note reaches the changelog of both services.

**Settings.** skein-web of release R ignores
`ASPNETCORE_FORWARDEDHEADERS_ENABLED`; which proxies it trusts is decided only
by `SKEIN_TRUSTED_PROXIES`, as before, and behind a chain of trusted proxies
the client address is now read one hop deep instead of two. Any setting you
change for release R goes into the configuration the release R pods start
with, while GitOps is suspended (rule 1, 2.4) — there is no separate restart
of skein-web.

**Why.** Each service of release R needs the other one of release R: skein-api
of R refuses a skein-web that does not mark its calls, and skein-web of R asks
for a prefix that skein-api 1.1.0 does not serve. Any moment with both versions
running is an outage of sign-in, and a GitOps reconciliation or an automated
image update produces exactly such a moment by itself.

**Symptom 1 — skein-web without the marker against skein-api of R.** This is
what a skein-web of an earlier release shows (for example 1.0.1 left running,
or brought back by a reconciliation). The running process does not exit, but
sign-in, account provisioning, the hub access check and `GET /api/auth/config`
fail; from outside, `GET /api/auth/config` answers 503 with the error
`upstream_unavailable`. After a restart skein-web does not become ready: its
startup ends when the startup window runs out, and the last failure it reports
is HTTP 403 — nothing points at a wrong address. skein-api logs a warning with
the code `service_call_required` for every such call. Cause: the release rule
for R was broken — skein-web was not moved to release R together with
skein-api. Fix: run rule 1 — stop both services, wait until no pod of
either is `Running` or `Terminating` (2.2), then start both on the release R
images.

**Symptom 2 — skein-web of R against skein-api 1.1.0.** skein-web exits at
startup at once, without waiting for the startup window: reading the
installation settings answers HTTP 404, and the message tells you to check the
address in `SKEIN_API_URL`. The address is right; skein-api 1.1.0 does not serve
`/ui/v1`. Cause: the release rule for R was broken — skein-web of R started
while skein-api 1.1.0 was still serving. Fix: run rule 1 — stop both
services, wait until no pod of either is `Running` or `Terminating` (2.2), then
start both on the release R images.

**How to check:** after the window every skein-web and skein-api pod runs the
release R image and is ready, sign-in works, skein-api logs no warning with the
code `service_call_required`, and the GitOps desired state names the release R
images of both services.

---

## 5. Bundled Garage v2.4.1 → v2.5.0: no way back to the older image

**Required:** treat the Garage upgrade as forward-only. Before you start the
`garage` service on v2.5.0 or any later image for the first time, take a
backup of the `garage-data` volume and test-restore it. This applies as well
to a direct upgrade from v2.4.1 to the currently bundled v2.6.0: it crosses
the same boundary without ever running v2.5.0. Never set `GARAGE_IMAGE` (or
an older compose file) back to v2.4.1 on a volume that v2.5.0 or later has
opened. The release notes of v2.6.0 add no new boundary of their own.

**Why.** The release notes of
[Garage v2.5.0](https://git.deuxfleurs.fr/Deuxfleurs/garage/releases/tag/v2.5.0)
say: "This release of Garage is not backwards-compatible: once a node is
upgraded, you must not downgrade it back to older Garage versions." The
bundled Garage is a single node with no replica, so the volume is the only
copy of the attachments; the only way back to v2.4.1 is to restore the volume
saved before the upgrade, which loses every attachment uploaded since.

The same release restricts `(Put/Get/Delete)BucketLifecycle` to keys with
owner permission. Skein does not call them, and the key created by
`--default-bucket` has owner anyway, so nothing changes for Skein there.

**How.** Stop Garage, copy the volume from a container, start it again, and
check the copy by restoring it into a scratch installation — the commands are
in [INSTALL.md](INSTALL.md), section 8, point 6 (Backups and Restore). Then
pull and start the new image. If the upgrade goes wrong, restore that copy
with the store stopped and start the v2.4.1 image on the restored volume;
do not start v2.4.1 on the volume v2.5.0 or later has used.

---

## 6. The release that gives skein-api its MCP listener

From this release skein-api serves `/mcp`, `/agent/v1` (the task monitors) and
the OAuth protected-resource documents on a listener of its own,
`SKEIN_MCP_PORT` (5104 by default; the variable is described in
`projects/skein-api/docs/env-reference.md`). skein-web no longer forwards these
paths: the nginx of skein-frontend sends them to `skein-api:5104`, and the
Kubernetes examples route them there directly. The public addresses do not
change; agents' MCP configurations and monitor commands keep working.

### 6.1 One set, in one order, with a short window

**Required:** update the whole set together — the skein-api image with its
configuration and port 5104, the skein-frontend and skein-web images, a
NetworkPolicy if one restricts traffic into the skein-api pods, and wherever
your routing names these paths (Ingress, Gateway or your own reverse proxy).
Apply it in this order:

1. **skein-api.** Its image of this release, `SKEIN_MCP_PORT`, the `mcp`
   containerPort of the Deployment and the `mcp` port of the Service
   `skein-api`, all in one change; the named Service port is published here,
   before any route points at it. If a NetworkPolicy restricts traffic into
   the skein-api pods, let the ingress controller or Gateway proxy reach port
   5104 in the same change (and the skein-frontend pods, if their nginx
   forwards these paths). Wait until every replica is ready: ready means the
   MCP listener holds its port.
2. **The routes** that send `/mcp`, `/agent/v1` and
   `/.well-known/oauth-protected-resource` to port 5104 of skein-api. With
   ingress-nginx, first remove these paths from the `skein` Ingress, then
   create `skein-mcp`: the controller's admission webhook refuses an Ingress
   whose host and path another Ingress already holds.
3. **skein-frontend and skein-web** of this release.

With the Kubernetes examples, change the three `newTag` values in your copy
and run from its `kubernetes/` directory:

```bash
# 1. skein-api: its ConfigMap, Service (with the mcp port), Deployment and PDB
kubectl kustomize . | kubectl -n <namespace> apply -f - -l app.kubernetes.io/name=skein-api
kubectl -n <namespace> rollout status deployment/skein-api
# 2. ingress-nginx: `skein` without the paths first, then `skein-mcp`
kubectl kustomize . | kubectl -n <namespace> apply -f - -l app.kubernetes.io/name=skein
kubectl kustomize . | kubectl -n <namespace> apply -f - -l app.kubernetes.io/name=skein-mcp
#    Cilium instead: the Gateway and the HTTPRoutes
#    kubectl kustomize ../kubernetes-cilium | kubectl -n <namespace> apply -f - -l app.kubernetes.io/name=skein
# 3. everything else (use -k ../kubernetes-cilium with Cilium)
kubectl -n <namespace> apply -k .
kubectl -n <namespace> rollout status deployment/skein-web
kubectl -n <namespace> rollout status deployment/skein-frontend
```

Between steps 1 and 2, check the Service port with the EndpointSlice command
of `INSTALL.md` B7. A GitOps controller applies a commit at once and in its
own order, so give it one commit per step and let each reconcile before the
next; suspend image automation for the window (2.4).

In Compose the whole set is one `docker compose … pull` and `up -d`:
skein-frontend waits for skein-api and skein-web (`depends_on`), and the
window is the time the containers take to be recreated.

**Why.** The old skein-web forwarded these paths to the main port of
skein-api, which this release no longer serves them on; the new skein-web
does not forward them at all. Between the first change of the set and the
last one, new MCP requests and monitor polls can land on a proxy without the
route, on an old pod without port 5104, or on a new pod without the old
route, and fail. This release cannot avoid that window; the order keeps it
short. The nginx of skein-frontend resolves `skein-api` at start and does not
start while the name does not resolve, so the Service `skein-api` must exist
before new frontend pods start. MCP streams that are open when a pod restarts
are cut, as in any rollout; clients reconnect.

**Rollback:** roll back the whole set, never a part of it. Only "all old"
and "all new" work: any mix keeps MCP and the monitors broken until the set
is aligned again. With ingress-nginx, delete `skein-mcp` first
(`kubectl -n <namespace> delete ingress skein-mcp`), then apply your copy of
the previous release, which gives the paths back to `skein` and restores the
images, the configuration and the Service. A GitOps controller that does not
prune leaves `skein-mcp` in the cluster when a commit removes it: delete it
by hand before the commit that gives the paths back to `skein`. With Cilium,
applying the previous release rewrites the HTTPRoute. In Compose, set the
previous `SKEIN_VERSION`, use the compose file of that release and run
`up -d`.

**How to check, after the rollout and after a rollback:** checks 6 and 7 of
`INSTALL.md` section 7 at the public address agents use. Check 7 includes a
monitor minted before the change, with its own token: the `401` without a
token proves the route, not a working monitor.

### 6.2 Task monitors during the window

- **A running monitor survives the window.** The runner deletes its token only
  on 401 and 403; a 404, a 5xx or a network error is retried with the same
  cursor. This holds while the token is still valid under both of its
  lifetimes: the sliding renewal window (`SKEIN_MONITOR_TOKEN_IDLE_TTL`, 6
  hours by default) and the absolute limit of 12 hours after the mint. If
  either ran out during the window, the first poll afterwards gets the usual
  401 and the runner deletes the token, as on any expiry; mint a new monitor.
- **A monitor started inside the window** does not get its loader or runner
  and ends the start with `server_unreachable` in state `paused`. Run the same
  command again after the window. No new mint is needed while the token is
  valid under both lifetimes; otherwise the start ends with the usual 401 and
  a new mint is needed.

### 6.3 No host check on the MCP listener; the SDK's loopback guard

**Required:** decide which host names reach `/mcp` and `/agent/v1` at the
edge (TLS proxy, Ingress, Gateway). If your own reverse proxy talks to
skein-api over a loopback address, do not pass it a public `Host`.

**Why.** skein-web checked the host name of every request, these paths
included, against `SKEIN_ALLOWED_HOSTS`. skein-api checks no host name on the
MCP listener. It authenticates `/mcp` with an API key and the monitor script
and poll with a monitor token; the monitor loader and the OAuth
protected-resource documents are public. Keys of internal and external owners
are admitted on `/mcp` alike, subject to the usual checks of the key.
`SKEIN_ALLOWED_HOSTS` now covers only the paths skein-web serves; a
programmatic client that sends another host name through a route that reaches
the listener is no longer refused for that. The MCP library keeps one guard
of its own against DNS rebinding: when the connection arrives on a loopback
address and the `Host` is neither `localhost` nor a loopback address, it
answers 403. The bundled routes never hit it (nginx and the Kubernetes
examples reach skein-api over the container network); a reverse proxy of your
own on the same host that connects to `127.0.0.1:5104` and passes the public
host name does.

**How to do it:** point such a proxy at an address that is not loopback (the
container's address on the compose network), or let it send `Host: localhost`
to skein-api.

### 6.4 A read-only root file system for skein-frontend

**Required:** if skein-frontend runs with a read-only root file system, `/tmp`
must stay writable.

**Why.** At start the image writes the nginx upstream of the MCP listener to
`/tmp/skein-nginx/mcp-upstream.conf`; without it nginx does not start. The
Kubernetes example already mounts `/tmp` as a writable volume.

---

## 7. Bundled Valkey 9.1 → 9.2: no way back to the older image

**Required:** treat the Valkey upgrade as forward-only. Once `redis` runs on
`valkey/valkey:9.2.1-alpine`, do not start a 9.1 image on its data: the
`redis-data` volume in Compose; in Kubernetes, the PVC `data-skein-redis-0` of
the `skein-redis` StatefulSet (claim template `data`) of
`deploy/kubernetes/optional-dependencies/redis.yaml`.

**Why.** Valkey 9.2 writes RDB format version 81; Valkey 9.1.3 reads at most
version 80 (`RDB_VERSION` in `src/rdb.h` of both releases) and refuses a newer
file at load ("Can't handle RDB format version 81"). The bundled `redis`
service and the Kubernetes example run with `--appendonly yes`, so at start
Valkey loads the AOF, not `dump.rdb`. The AOF base file carries an RDB
preamble; once 9.2 creates or rewrites that base (an AOF rewrite, automatic or
`BGREWRITEAOF`), 9.1 cannot load it and does not start. When that happens is
not under your control, so plan for it from the first start of 9.2.

The volume holds the session store, the cookie-encryption key ring, the login
throttle and the SignalR backplane of skein-web (skein-web
`docs/env-reference.md`, `REDIS_URL`). Nothing in it is the only copy of
project data, but losing the key ring signs every user out and invalidates
every cookie the old keys protected.

**How.** Upgrade as usual. To go back to 9.1 anyway, start the 9.1 image on
empty storage and expect every user to sign in again:

- Compose: stop `redis`, remove the `redis-data` volume, set the 9.1 image and
  start `redis`.
- Kubernetes: scale the `skein-redis` StatefulSet to 0, delete the PVC
  `data-skein-redis-0`, set the 9.1 image in the StatefulSet and scale it back
  to 1; the claim template creates a new, empty PVC.
