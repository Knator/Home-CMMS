# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Project

Home CMMS — a self-hosted Flask application for home maintenance management. Tracks assets (appliances, HVAC, plumbing, etc.), work orders (planned and unplanned), job plans (reusable task checklists), and PM schedules that auto-generate work orders on a fixed day interval.

## Tech Stack

- **Backend:** Python 3.11+, Flask 3.x, SQLAlchemy (Flask-SQLAlchemy), Alembic (Flask-Migrate)
- **Database:** SQLite (single file at `instance/home_cmms.db`, no server to run)
- **Auth:** Flask-Login with Werkzeug password hashing; manual CSRF via session token
- **Scheduler:** APScheduler BackgroundScheduler (runs inside Flask process, checks PMs hourly)
- **Frontend:** Jinja2 server-rendered templates, plain CSS, minimal vanilla JS
- **Tests:** pytest

## Deployment
`Dockerfile`, `docker-compose.yml` and `docker/entrypoint.sh` package the app; `DOCKER.md`
is the user-facing guide. The entrypoint runs `flask db upgrade`, optionally seeds an admin
from `ADMIN_*`, then execs gunicorn with **one worker** — SQLite takes a single writer and
the PM scheduler lives in-process, so a second worker means duplicate work orders. The image
runs as uid 10001 and persists `/app/instance` and `/app/uploads`.

`TRUST_PROXY_HEADERS` (off by default) enables `ProxyFix`. It must stay off without a proxy
in front, or a client can forge `X-Forwarded-For` to dodge the sign-in rate limit; it must be
**on** behind one, or every request shares the proxy's address and one failing user locks
everybody out.

It trusts **`x_for` and `x_proto` only** (`x_host=0, x_prefix=0`), and the asymmetry is the
point: a proxy sets `X-Forwarded-For` itself, so the nearest value is one it controls and
anything a client prepends is ignored — verified against the live deployment, where a forged
header was correctly discarded in favour of the real address. Nothing sets `X-Forwarded-Host`
or `X-Forwarded-Prefix` on the way in, so a client's own header arrives untouched; trusting it
let a single request rewrite the host every `_external` URL is built from, which made the
public API specification advertise an attacker's server. Nothing is lost by dropping them —
a proxy passes the real `Host` through. `test_proxy_headers.py` pins both halves.

`create_admin.py` takes `--username/--email/--password` or `ADMIN_*`, plus `--if-missing` so
the entrypoint can run it on every start. It creates a **super admin**, and `--promote
USERNAME` makes an existing account one — the way back in when nobody who can sign in is.
Shell access to the instance already means holding the database, so neither is an escalation.

## Dependencies
`requirements.txt` is **runtime only** — it is what the Docker image installs, so anything
added there ships to every deployment. `requirements-dev.txt` adds `pytest`, `dukpy` and
`PyYAML` and pulls the runtime file in with `-r`, so contributors need one command.

None of the three is imported by the application. A JavaScript engine and a test runner in a
production container are code that can never run correctly but can still carry a
vulnerability. `test_deployment.py` fails if one reappears in the runtime file, if the dev
file stops including the runtime file, or if the Dockerfile starts installing the dev file.

`gunicorn` is installed by the Dockerfile rather than either file: it is needed only in the
container, never for `flask run`.

**Nothing is locked**, so a floor is the only thing keeping a rebuild off a release with a
known hole. Raise it when an advisory lands: `Pillow>=13.0` (JPEG 2000 heap overflow) and
`gunicorn>=27.0` (request smuggling; ASGI parser only, not the sync worker used here).
`test_floors_stay_above_known_vulnerable_releases` stops one being lowered. A raised floor
does nothing for a deployment until the image is rebuilt — v1.2.0 (built 2026-10-03)
carried Pillow 12.3.0 and the pre-eMudhra CA store, and it took the v1.3.0 rebuild to clear
them (Pillow 13.0.0, gunicorn 27.0.1, Python 3.13.18, CA certificates from 2026-11-24).

## Environment Setup

```bash
python -m venv .venv
source .venv/bin/activate
pip install -r requirements-dev.txt   # runtime deps + pytest, dukpy, PyYAML
cp .env.example .env          # optional — every setting has a working default
                              # (Docker uses .env.docker.example instead)
flask db upgrade              # creates instance/home_cmms.db
python create_admin.py        # create the first admin user
flask run
```

## Common Commands

```bash
flask run                     # start dev server (http://127.0.0.1:5000)
pytest                        # run the test suite
flask db migrate -m "msg"     # generate a new migration after model changes
flask db upgrade              # apply pending migrations
python create_admin.py        # create an admin user interactively
```

## Architecture

### App Factory
`app/__init__.py` uses `create_app(config_class=Config, config_overrides=None)`. Extensions (db, login_manager, migrate) live in `app/extensions.py`. `config_overrides` is how the tests inject a temp database.

The APScheduler is started here, guarded by `WERKZEUG_RUN_MAIN` to prevent double-start with Flask's reloader, and by `SCHEDULER_ENABLED` (set to `0` by `create_admin.py` and the test suite so CLI tools don't spawn scheduler threads).

`migrate.init_app` passes `render_as_batch=True` — SQLite can't `ALTER` most things in place, so Alembic rebuilds tables to apply a migration.

### Blueprints
Each module is a Blueprint under `app/<module>/`:
- `auth` — login/logout/change-password
- `main` — dashboard (route `/`)
- `locations` — flat location list
- `assets` — household assets with category, make/model, dates
- `work_orders` — planned & unplanned WOs; WO numbers are `WO-YYYY-NNNNN`
- `job_plans` — reusable task checklists (JobPlan → JobPlanTask one-to-many)
- `pms` — PM schedules; can manually trigger WO generation or wait for scheduler
- `admin` — user management (admin role only)
- `attachments` — shared download/delete routes for all entity file uploads

Each entity's list view is the `index` endpoint (`url_for('assets.index')`, etc.) — not `list`, which would shadow the builtin.

### Models (`app/models/`)
All models import from `app/extensions.py` (db). Key relationships:
- `Location` → `Location` (self-referencing parent/child). Locations carry a stable
  `location_number` (`LOC-00001`), allocated by `create_location()`; **never construct
  `Location()` directly**. Names are unique **per
  parent**, not globally, enforced by the `uq_locations_parent_name` functional index on
  `(coalesce(parent_id, -1), lower(name))`. The COALESCE matters: SQL treats NULLs as
  distinct, so a plain `UNIQUE(parent_id, name)` would allow two identically named
  top-level locations. `sibling_name_taken()` mirrors the rule so the form can explain a
  clash instead of surfacing an IntegrityError.
- `Asset` → `Asset` (self-referencing parent/child, for sub-assemblies). Assets carry a
  stable `asset_number` (`AST-00001`); names are deliberately **not** unique, so the number
  is what distinguishes two assets sharing a name. Pickers render
  `name (AST-00001) — location path` for that reason.
- `Asset` → `Location` (many-to-one)
- `WorkOrder` → `Asset`, `Location`, `JobPlan`, `PM`, `User` (assigned, creator)
- `PM` → `Asset`, `Location`, `JobPlan`
- `JobPlan` → `JobPlanTask` (cascade delete) and `JobPlanItem` (cascade delete).
  `JobPlanItem` carries required **materials and tools** in one table with a `kind`
  discriminator — they are structurally identical (ordered line, description, optional
  quantity), so one table beats two near-duplicate models. `JobPlan.materials` /
  `.tools` filter by kind; `JobPlan.total_minutes` sums the task estimates.
- `Attachment` — polymorphic via `entity_type` ('location'|'asset'|'work_order'|'job_plan'|'pm') + `entity_id`

### Time
Timestamps are **stored in UTC** (`utcnow()`) and converted to the **host's timezone only for
display**, via `format_datetime()` — registered as a Jinja global, so templates never call
`.strftime()` on a DateTime directly.

Storing host-local time instead would be simpler but lossy: a daylight-saving fallback makes
the same wall-clock hour occur twice, so ordering and ambiguity break, and every stored value
silently changes meaning if the machine's timezone changes. UTC storage also meant no data
migration — existing rows were already correct, only the display was wrong.

`to_local()` uses `astimezone()` with no argument, which reads the operating system's
timezone. No timezone database of its own, and no network — set `TZ` in a container and the
app follows.

**Date columns are not timestamps.** `due_date`, `completed_date`, `next_due_date`,
`install_date` and friends are local calendar dates set from `date.today()`; converting them
would shift a due date by a day. Only DateTime columns go through `format_datetime()`.

`app/models/mixins.py` holds the two behaviours Locations and Assets share:
- `LifecycleMixin` — `status` of `active` | `inactive` | `decommissioned`, with
  `status_label`, `status_class` and `is_operational` (named to avoid colliding with
  `User.is_active`). Only Active records appear in work order and PM pickers.
- `HierarchyMixin` — `ancestors`, `descendants`, `depth`, `path_label` and
  `would_create_cycle()`. Both walks are depth-capped and loop-guarded so corrupt data
  can't hang a request.

### Archiving work orders
Archiving is a **flag, not a status** — Maximo's history flag, not a sixth value in the
status list. `archived_at` is the flag and the timestamp at once, so there is one source of
truth rather than a boolean that can drift from a date, and `is_archived` reads it.

Keeping it separate is what preserves the outcome: an archived work order still says whether
it was **completed or cancelled**, which a status of `archived` overwrote. It also makes
filtering orthogonal — asking for completed work no longer forces a decision about archived
work at the same time. Migration `10046c5492a5` recovers the outcome for rows archived under
the old scheme, using `completed_date`, which is set on completion and never on cancellation.

`ARCHIVABLE_FROM` is `('completed', 'cancelled')`: work that is finished with, one way or the
other. Open or on-hold work still has changes coming, so freezing it would capture a record
mid-job. It is reached only through `archive_work_order()` and never undone.

`archive_snapshot(wo)` freezes everything the record displays about other records — asset
and location name/number/path, job plan and PM name, assignee and creator labels — into the
`archived_snapshot` JSON column. One blob rather than a column per field: it is only read
back for display, never queried or joined, so a dozen mostly-NULL columns on every live work
order would be cost without benefit. Same reasoning as `WorkOrderItem` being a copy of the
job plan rather than a view of it.

**The foreign keys are kept.** Freezing what is *displayed* is what stops a later rename
rewriting history; severing the links as well would additionally make an asset deletable
once its only work was archived, and would lose the click-through. So an archived work order
shows `snapshot_value('asset_name')` but still links to the asset, and still counts in
`asset_delete_blockers`.

Immutability is enforced on the routes, not by hiding buttons: `_refuse_if_archived()` guards
edit and attachment upload, and `_owner_is_archived()` guards the **polymorphic** attachment
rename/delete routes, which would otherwise let a file on a frozen record be changed by id.
The UI must hide those controls too — the routes refusing them is not enough on its own,
because a page that still offers a button it will not honour reads as broken. Hence
`attachment_list(attachments, readonly=...)`, which keeps the view and download links and
drops rename and delete.

**Deleting an archived work order is allowed.** Archiving freezes what a record *says*; it
is not a retention lock, and an archive with no way to remove anything is a filing cabinet
with no bin beside it.

The archived banner on the detail page uses `.record-notice`, **not** `.alert`. Alerts are
flash messages and `initAlerts()` fades them after four seconds; this states a standing
property of the record, so it must not be one. It is also styled differently on purpose —
archiving redirects with a flash saying much the same thing, and two identical boxes where
only one disappears reads as a bug.

Archived work is hidden by default in the list, the dashboard, the location page and the
API. The work order list has its **own filter box** (`ARCHIVE_FILTERS`: `hide` / `show` /
`only`) beside Status, Type and Priority, independent of all three; the API uses
`show_archived`. `status=archived` is no longer valid anywhere, because it is not a status. The API's single-record endpoint answers 404 for an archived work order
unless `show_archived` is set, so a client that knows nothing about archiving never sees
frozen records.

### Materials and tools
`JobPlanItem` and `WorkOrderItem` share `ItemFieldsMixin` (kind, sequence, description,
quantity, part_number) but are **separate tables on purpose**: a work order's list is a
*snapshot* taken when it was raised, so editing a job plan later must not rewrite the record
of work already done against the old one.

- `copy_job_plan_items(wo)` seeds a work order from its job plan, but **only when the work
  order has no lines of its own** — re-copying would discard edits made for that specific job.
  A work order can carry materials and tools with no job plan at all.
- `record_materials_on_asset(wo)` rolls a completed work order's **materials** (not tools)
  onto `AssetMaterial`, so months later the asset itself answers "what part did I use?".
  Called only on the transition *into* completed, so re-saving cannot double-count.
- `_match_existing_material()` decides what counts as the same part: a part number matches its
  twin exactly, and may adopt a numberless row with the same description (so a number learned
  later fills in rather than forking). A row with a *different* number is never merged. Items
  with no number match on description alone.
- `AssetMaterial.last_work_order_id` is `ON DELETE SET NULL` — deleting the work order must
  leave the part on record, which is the entire point of the feature.

### Services (`app/services.py`)
Write paths shared by the routes and the scheduler. **Never insert a `WorkOrder` directly** — go through these, or you skip the WO-number collision retry:
- `create_work_order(**fields)` — allocates the number, commits, retries on `IntegrityError`.
- `create_asset(**fields)` — same for `asset_number`. **Never construct `Asset()` directly**;
  `asset_number` is NOT NULL and only this allocates it.
- `generate_work_order_for_pm(pm, ...)` — creates the WO *and* advances the PM in one transaction, so a crash between the two can't produce a duplicate on the next tick.
- `location_delete_blockers(loc)` / `asset_delete_blockers(asset)` — the Maximo rule: a
  record that work has been logged against is never deleted, because that orphans the
  history. Returns human-readable reasons; empty means safe to delete. **Both delete
  routes must consult these**, and the detail templates swap the delete button for a
  "change status instead" panel when non-empty.
- `user_delete_blockers(user)` / `delete_user(user)` — the same rule for accounts; see
  Deleting users. `delete_user()` raises `UserInUse` rather than trusting its caller.
- `selectable_locations(include_id)` / `selectable_assets(include_id)` — Active-only
  pickers. `include_id` keeps whatever a record already points at in the list, so
  editing an old work order whose asset was since decommissioned doesn't silently blank
  the field on save.
- `related_attachments(wo)` — documents reachable from a work order's associations: its
  PM, job plan, asset (plus ancestor assets), and location chain (the WO's own location,
  or the asset's when it has none). Returns links to the originals, never copies, so
  updating the asset's manual updates every work order showing it. Labelled with the most
  specific source.
- `hierarchy_ordered(nodes)` — depth-first `[(node, depth)]` for indented tree lists.
  Nodes whose parent was filtered out are promoted to roots so nothing disappears.

### Text search (`app/search.py`)
Shared by every list page: work orders, job plans, locations, assets and PMs. Extracted rather than copied, because the regex
half carries a timeout guard that would be easy to get subtly wrong a second time.

`like_clause()` is the plain case-insensitive match, escaping LIKE wildcards so `50%` looks
for that text. `compile_pattern()` + `regex_filter()` are the `.*` toggle. `regex_filter()`
takes a `texts(row)` callable, so a caller can include text from related records — the job
plan list yields its **task descriptions** that way.

In SQL the related table is reached with `JobPlan.tasks.any(...)`, an EXISTS rather than a
join: a plan with three matching tasks must appear once, not three times.

Which columns each list searches differs and is stated at the call site: work orders look at
title/description/notes, job plans add their task descriptions, locations use
name/description/notes, and assets and PMs use name/notes (neither has a description column).
`_search.html` holds the markup, so the five boxes cannot drift apart.

On the **hierarchies** — locations and assets — the filter runs *before* `hierarchy_ordered()`,
which promotes a match whose parent was filtered away. Searching for a sub-assembly therefore
finds it rather than hiding it under a branch that did not match.

A **timeout is flashed separately from a syntax error** — reporting "that is not a valid
regular expression" for a pattern that was merely slow sends someone hunting for a typo that
is not there.

### Work order filtering
Status, type and priority each take **several values**: `request.args.getlist()` filtered
against the model's vocabulary, then `.in_()`. **OR inside a filter, AND between them** — open
*or* in progress, at low *or* high priority, is one query. An empty list means "no opinion"
and narrows nothing, so a filter with nothing ticked is not a filter that matches nothing.
Values outside the vocabulary are dropped, so a hand-edited query string cannot introduce a
status that does not exist.

`_search_clause()` matches the needle against title, description and notes, case-insensitively.
**LIKE wildcards in the needle are escaped** — searching for `50%` looks for that text rather
than matching everything after `50` — and `lower()` is applied to both sides rather than
relying on LIKE's own casing, which SQLite only applies to ASCII.

The `.*` toggle beside the search box switches to a regular expression, matched in Python
because SQLite ships no REGEXP implementation.

It uses the **`regex` package, not the standard library's `re`, for one reason: `re` cannot be
interrupted.** A pattern with nested quantifiers blocks the worker until gunicorn kills the
request, and this app runs a single worker — so that is the whole instance, for everyone, for
two minutes. Measured on the real path: `(a+)+$` against 29 characters takes **28s under `re`
and 1ms under `regex`**.

`REGEX_TIME_BUDGET` bounds the **whole pass, not each call**: every `search()` is handed only
the time remaining. A per-call timeout would still permit rows × fields × timeout in total,
which on a long list is worse than no limit. Exceeding it returns an empty list with an
explanation rather than a hung page. An invalid pattern is reported the same way rather than
raised, and matching nothing is deliberate — silently listing everything would look as though
the filter had applied.

The filter menus are `<details>` plus checkboxes, both native, so the whole thing works with
JavaScript off; only the appearance is CSS. The summary reports the current choice, because a
collapsed filter that does not say what it is doing is worse than no filter. Archived stays a
single tri-state select: it is orthogonal to the rest.

### Sorting lists (`app/sorting.py`)
Every list — work orders, job plans, PMs, assets, locations, users and the sign-in log —
sorts by clicking a heading. It is done in **SQL before the page is cut**: the browser holds
fifty rows, so sorting there would only rearrange page one. A heading is a plain link adding
`sort` and `dir`, which therefore ride in `list_args` like any filter: onto row links, the
pager and Back, and a record's previous/next arrows follow the same order because each list
builds its sequence from the same query.

Each route declares `SORTS = {key: SortKey(expression, first, join)}`; nothing from the
request reaches SQL except by naming a key, and an unknown key falls back to the list's
normal order. `first` is the direction of a first click — soonest due, highest priority, most
recent completion, largest count. `expression` is a callable so counts can be correlated
subqueries (job plan tasks/materials/tools/duration, a location's assets) built at request
time; `join` is always an **outer** join, or rows with nothing there would vanish.

Status and priority sort by **rank in the vocabulary** (`rank()`), not alphabetically —
alphabetical priority is "critical, high, low, medium". Text sorts on `lower()`. Blanks count
as the **lowest value** — first ascending, last descending — so either end is one click
away, including "every work order with no asset"; stated with `nulls_first()`/`nulls_last()`
rather than left to the dialect. `apply_sort()` ends every sort with the list's `DEFAULT_ORDER`,
which must end in an id: without a unique last key, rows that tie have no fixed order between
page loads, so one can appear on two pages and another on neither.

**The hierarchies are a tree only in their own order.** Sorted by a column, assets and
locations become a flat list in that order — a sub-assembly sorted by install date cannot also
sit under its parent — and `tree_link()` ("Show as tree") drops `sort`/`dir` while keeping the
filters.

`_sort.html` holds `sort_th()` (link, `aria-sort`, arrows), `sort_fields()` — hidden inputs
the filter form needs, since a GET form submits only its own fields and would otherwise drop
the order — `clear_link()` and `tree_link()`. Changing the sort returns to page one (`page` is
never carried). Clear drops the filters but keeps the order. The sign-in log's pager says
Newer/Older only while unsorted.

### PM Scheduler (`app/scheduler.py`)
`run_pm_check(app)` runs hourly. It finds active PMs where `next_due_date <= today` and `last_generated_date` is either NULL or not today (the explicit `IS NULL` matters — SQL treats `NULL != today` as NULL, which would skip brand-new PMs). Each PM commits independently and failures are logged and skipped, so one bad PM can't discard the rest of the pass.

A PM schedules one of two ways, chosen by `schedule_from_completion` ("Schedule Based on
Last Completed"):
- **Fixed** (default): the calendar rhythm is kept — see `advance_schedule()` below.
- **Floating**: `reschedule_from_completion()` re-anchors `next_due_date` to the *latest*
  completion across all the PM's work orders, plus the interval. Using the latest rather
  than whichever work order was just saved makes it idempotent and stops out-of-order
  completions dragging the schedule backwards. It is driven by completion events, not by
  the scheduler: `sync_pm_schedule()` is called from the work order create and edit paths,
  and by the PM edit route so switching the flag on takes effect immediately.

`wo_priority` is the priority stamped on the work orders a PM generates (default `medium`).

`generate_lead_days` opens the generation window early: a PM becomes eligible on
`next_due_date - lead`, while the work order still carries the real due date. The form
enforces `lead < interval_days`, because a lead at or above the interval would put the
next occurrence inside its own window the moment it was scheduled and generate again the
following day. `run_pm_check` prefilters in SQL with a `MAX_LEAD_DAYS` window and applies
each PM's exact lead in Python, since the lead is a column.

`overdue_grace_days` (on both PM and WorkOrder) delays the overdue flag: `overdue_from` is
`due_date + grace + 1`. A work order generated from a PM inherits the PM's grace. The
dashboard's overdue count is settled in Python from the same `is_overdue` the pages use —
`due_date < today` remains a cheap SQL prefilter, since grace can only ever make fewer
records overdue.

**Cancelling a generated work order does not touch the PM.** The schedule advances at
generation, not completion, so cancelling skips that occurrence and the next arrives
normally — nothing is re-raised. `sync_pm_schedule()` still runs on the edit path but is a
no-op both ways: fixed mode returns immediately, and floating mode re-anchors from
`last_completion_date()`, which filters `completed_date IS NOT NULL` and so cannot see a
cancelled work order.

Two consequences fall out of that. A **floating PM whose work orders are always cancelled
behaves like a fixed one**, since nothing ever records a completion to anchor to. And
**completing then cancelling leaves the completion counted**: `_resolve_completed_date()`
preserves `completed_date` across a status change — deliberately, so a POST that omits the
field cannot wipe history — so a floating PM stays anchored to work that was later retracted.
Documented in `GettingStarted.txt` §9 as behaviour, not fixed as a bug, because which way it
should go is a product decision.

**Two global settings.** `pm_stall_on_open` defaults **on** — a PM raising a second work
order while the first is still open produces duplicates for one job, which is rarely wanted,
so the safer behaviour is the default and switching it off restores the old one.
`pm_cancel_restarts_clock` defaults **off**, because it changes when work comes round and
should be a deliberate choice.

`pm_stall_on_open` — an unfinished work order (open, in progress or **on hold**; on hold
counts, the job is not done) stops its PM generating another. Without it a PM raises its next
work order on schedule whether or not the last was ever touched, so several pile up against
one job. A stalled PM's due date is deliberately **not** advanced: advancing it would quietly
consume the occurrence, so instead the PM stays due, reads as overdue, and generates the
moment the blocker is closed. The PM page says which work order it is waiting on — an overdue
PM that is waiting on purpose otherwise looks like the scheduler has died. "Generate WO Now"
still generates: it is an explicit instruction from an admin looking at that open work order,
and refusing would make the button a lie — it flashes what it noticed instead.

`pm_cancel_restarts_clock` — treats cancelling as "finished with this one", so a **floating**
PM counts its interval from the cancellation rather than from the date already set at
generation. `last_closure_date()` takes the latest closure across all the PM's work orders
(completion date where there is one, otherwise the local date from `status_changed_at`), so
out-of-order edits cannot drag the schedule backwards and repeating it changes nothing.
**Floating only**: re-anchoring a fixed PM would walk its calendar anniversary forward every
time a work order was cancelled, which is the one thing a fixed schedule exists to prevent.

Note for tests: `run_pm_check` skips any PM whose `last_generated_date` is today, a guard that
predates both settings. A test observing a second run has to clear that stamp.

Generation still advances the due date in both modes — otherwise a floating PM would
regenerate every day until someone completed the work.

`PM.advance_schedule()` anchors the next due date to the **previous due date**, not to the day it ran, so a late tick or a manual "Generate WO Now" doesn't shift every future occurrence. If a PM is several intervals overdue, whole intervals are skipped — one catch-up WO, not a backlog.

### First-run setup (`app/setup/`)
While `User.query.count() == 0`, `/setup` offers to create the first administrator — a super
admin — and a
`before_request` gate redirects everything else there (the API answers 503 JSON; the public
API docs stay reachable). One account closes it permanently — the POST re-checks inside the
request so two simultaneous visitors cannot both become admin.

This is the pattern Immich, Home Assistant, Nextcloud and Gitea use, and it carries the same
residual risk: until the account exists, whoever reaches the page first gets it. Mitigations,
in increasing order of strictness: a loud warning logged on every start while it is open;
`SETUP_WINDOW_MINUTES` to bound the window Portainer-style; or `ADMIN_*` env vars, which
create the account before anything listens and close the window entirely.

### Roles
Three, each including the one below: `user` works with records, `admin` also has users and
Preferences (`@admin_required`), `super_admin` also has **Settings** and **Maintenance** —
backups, restore, the database, the sign-in log (`@super_admin_required`). `ROLES` in `app/models/user.py` is
ordered most privileged first, which is also how they sort and are offered. `is_admin` is
true for both admin roles; `is_super_admin` for the top one only.

The gate is on the routes; the sidebar link is hidden as well. `test_super_admin.py` finds
every rule under `/admin/maintenance` and `/admin/sign-in-attempts` from the URL map and
requests each as an admin, so **a new Maintenance route left on `@admin_required` fails the
build**.

The escalation rules are what make the gate mean anything. `assignable_roles` never includes
a role above the user's own, so an admin can neither grant super admin nor take it for
themselves; the form only offers what is assignable and the routes refuse the rest.
`_refuse_if_outranked()` stops an admin editing, deactivating, or issuing or revoking tokens
for a super admin — each is a way into that account (set its password; hold a token that acts
as it), and so into Maintenance. The users list drops those controls on super admin rows for
an admin, per the rule that a button the route will not honour reads as broken.

The **last active super admin cannot be demoted**, or Maintenance becomes reachable from a
shell only; a deactivated super admin does not count, since they cannot sign in to use it.
First-run setup and `create_admin.py` create super admins — a fresh instance whose only
account could not reach Maintenance could not restore the backup it was set up for.

Migration `b3c1d7e9f2a4` promotes **every existing admin**, so upgrading changes nobody's
access: everyone who had Maintenance still does, and the super admin demotes whoever should
only be an admin. Promoting nobody would have left upgraded instances without Maintenance.

### Deleting users
The asset/location rule: an account that has left a mark on a record is **deactivated, not
deleted**. `user_delete_blockers()` counts work orders created or assigned (archived ones
included — they keep their links), PMs and job plans created, and files uploaded; what is left
to delete is typos, test accounts and people who never got started. The edit page shows a
Delete panel when the list is empty, and otherwise says why and offers Deactivate.

**`delete_user()` refuses on its own, not just the page**, because the database would not: on
deleting a user the ORM's default is to blank `created_by`/`assigned_to` on every work order
pointing at them and carry on, quietly rewriting history. API tokens go with the account
(`ON DELETE CASCADE`; credentials, not history). A setting's `updated_by` is **cleared rather
than counted**, so a test admin who once flipped a setting can still be removed. The sign-in
log holds the username as text and is left alone.

No last-admin check: you cannot delete yourself, and an admin cannot delete a super admin
(`_refuse_if_outranked`), so whoever deletes is an active admin of at least the target's rank.

**User ids are never reused** — the `users` table is `AUTOINCREMENT` (`sqlite_autoincrement`
on the model; migration `c7a2e4f19b38`). Without it SQLite gives a new row `max(id) + 1`, so
deleting the newest account and creating another reused its id, and since session and
remember-me cookies carry only the id, a browser still signed in as the deleted account was
signed in as the new one. `test_a_deleted_accounts_browser_is_not_signed_in_as_the_next_account`
reproduces exactly that. The migration rebuilds the table from an explicit definition with ids
copied unchanged, so sessions and every reference survive.

### User display names
`User.display_name` is what people are called on screen; `username` remains the identity —
unique, what authenticates, and what the API addresses users by. `User.label` renders one or
the other, mirroring `Attachment.label`, and every display site goes through it.

The column is **nullable rather than seeded with the username**, so NULL means "not set" and
the label keeps following a renamed username; a copy taken at creation would silently go
stale. It is deliberately **not unique** — two people called Alex is a real situation, and
this never addresses anybody. Clearing the field stores NULL, not `''`, which puts the
username back.

Lists of users are sorted by `label`, since ordering by username looks arbitrary once the
two differ — in SQL as `lower(coalesce(nullif(display_name, ''), username))`, the NULLIF
matching the property's `or`. The **API keeps reporting `username`** in `assigned_to`: clients POST
that value back to assign work, and a non-unique display name cannot address a user.

### Password policy (`app/passwords.py`)
One rule, called by everything that sets a password: first-run setup, the admin create and
edit forms, a user changing their own, and `create_admin.py`. Each of those used to carry its
own length check, which is how they drifted. **12 characters, one capital, one number, one
symbol.** `password_problems()` returns *every* failing rule rather than the first — learning
a four-part rule one round trip at a time is what makes people pick the first thing that
scrapes through.

"Symbol" is anything non-alphanumeric, space included: insisting on a specific punctuation
set narrows the search space and penalises passphrases and non-US keyboards.

**Existing passwords are not revalidated at sign-in**, only when one is set — enforcing it on
login would lock people out of an instance that predates the policy.

`REQUIREMENTS` is exported as a Jinja global, so the `?` hint on every password field renders
the same list the server enforces and the two cannot drift. It reveals on `:hover` *and*
`:focus-within` rather than using a `title` attribute, which never appears for keyboard or
touch users. `password_min_length()` drives the field's own `minlength`, so the browser and
the server agree.

### Auth & Security
- Passwords: `werkzeug.security.generate_password_hash` (pbkdf2:sha256)
- CSRF: `generate_csrf_token()` / `validate_csrf()` in `app/utils.py` (constant-time compare); every POST form includes `<input type="hidden" name="csrf_token" value="{{ csrf_token() }}">`
- Session cookies: `HTTPONLY=True`, `SAMESITE=Lax`, `SECURE=True` when `FLASK_ENV=production`; `session_protection = 'strong'`
- **"Remember me" is a second cookie Flask-Login manages, and it does not inherit any
  `SESSION_COOKIE_*` setting.** Left at its defaults it was a *year*-long login token with no
  `Secure` and no `SameSite` — the more valuable of the two cookies, protected less well than
  the session. `REMEMBER_COOKIE_*` now mirrors the session's settings at 30 days. `SECURE` is
  conditional on `FLASK_ENV=production` for both: a Secure cookie is never sent over plain
  http, so forcing it on would silently break login-persistence for a LAN install with no TLS.
- `PERMANENT_SESSION_LIFETIME` only applies to a *permanent* session, which `login_user()`
  does not set — so the configured 8 hours was inert and sessions simply lasted until the
  browser closed. The login route now sets `session.permanent = True`; Flask refreshes it per
  request, making it an 8-hour **idle** timeout rather than an absolute one.
- **"Remember me" needs the session identity stamped back on.** Flask-Login restores a user
  from the remember cookie into a *new* session holding only `_user_id` and `_fresh=False` —
  no `_id` (the identifier `session_protection` compares against) and not `permanent`. On the
  following request the identifier cannot match, and strong protection takes its harshest
  branch: it empties the session **and sets `_remember='clear'`, deleting the remember cookie
  too**. So the checkbox gave one working request after the 8-hour session lapsed and then
  logged you out for good. A `user_loaded_from_cookie` handler in `create_app()` stamps both,
  restoring the state a sign-in would have left. `test_remember_me.py` pins the shape that
  proves it — six requests after a lapse must all be 200, where the bug read
  `[200, 302, 302, ...]`.
- **`session_protection = 'strong'` is effectively `'basic'` here, and always has been.**
  Flask-Login exempts a *permanent* session from the strict branch (`if mode == "basic" or
  sess.permanent`), and the login route sets `session.permanent = True` to make the 8-hour
  idle timeout real. A replayed session cookie from another browser is therefore accepted —
  verified. The strict branch was only ever reachable for the non-permanent session a
  remember-restore created, which means it never rejected an attacker and only ever fired on
  legitimate users. The two features are mutually exclusive in Flask-Login 0.6.3: a real
  strict check would require giving up the idle timeout.
- **Cookie names carry a per-instance suffix** (`home_cmms_session_<8 hex>`), because
  **cookies are not scoped by port** — RFC 6265 leaves the port out of a cookie's identity.

- **`SECRET_KEY` has no shipped default.** A constant in the source would be identical on
  every self-hosted install, and anyone holding it can forge a session cookie for any
  account. Resolution order: `SECRET_KEY` env var, then `instance/secret_key`, then generate
  one and persist it at mode 0600. Keep `instance/` on a volume in a container or sessions
  reset on every restart.
- The **sign-in attempt log** (`/admin/sign-in-attempts`) filters on outcome (failed /
  successful / all), an IP substring — so `192.168.` finds a subnet rather than needing an
  exact address — and a **local** date range. `local_day_start_utc()` converts at the
  boundary: `created_at` is stored UTC and the admin picks local dates, so comparing the two
  directly is wrong by the UTC offset, which is most of a day in some timezones and an hour
  either side of a daylight saving change in the rest. The `to` date is inclusive of the whole
  of that day (`created_at < start of the next day`). Paging links carry every filter, or
  page two silently widens the search.
- **Brute-force protection** (`app/security.py`): failures are recorded in `auth_attempts`,
  not process memory, so a lockout is not cleared by restarting and the log doubles as the
  audit trail. Two independent limits — 5 failures per identifier and 20 per source address
  in 15 minutes — because the second is what catches spraying across many accounts, where no
  single account trips the first. A success clears that identifier's failures. Admins can
  release everything from the maintenance page, which is the escape hatch for locking
  yourself out. Behind a reverse proxy every request appears to come from the proxy unless
  the app is configured to trust forwarded headers, which would neuter the per-address limit.
- **`run.py` refuses to start with `FLASK_DEBUG` on and a non-loopback `HOST`.** The Werkzeug
  debugger executes arbitrary Python from the browser; on a network interface that is remote
  code execution for anyone who can reach the port.
- The `user_loader` re-checks `is_active` on every request, so deactivating an account ends sessions already signed in
- Login `?next=` goes through `safe_redirect()`, which accepts same-origin relative paths only
- Admin-only routes use `@admin_required` from `app/utils.py`, Maintenance uses `@super_admin_required` (see Roles); the last active admin can't be demoted or deactivated, nor the last active super admin demoted
- Posted `status`/`priority`/`wo_type` values are validated against the model's vocabulary; all untrusted ints and dates go through `parse_int`/`parse_date`, which return `None` rather than raising

### Dates
`WorkOrder.completed_date` is a `Date` (not a timestamp) and user-editable. `_resolve_completed_date()`
distinguishes a **missing** form field (leave the existing value alone, so a POST that doesn't
carry the input can't wipe history) from a **present-but-empty** one (clear it). Completing a
work order with no date falls back to today.

**Entering a completion date on the edit form sets the status to completed**, since recording
when a job finished while insisting it is still open is a contradiction nobody means. It fires
on the **transition** — a date appearing where there was none — not on the date being present:
`_resolve_completed_date()` deliberately keeps the date when a completed work order is
cancelled, so reacting to mere presence would snap the status back on every save and make
cancelling impossible. It is applied before the materials roll-up and `sync_pm_schedule()`, so
completing by date does everything completing by status does. The create form and the API are
deliberately **not** covered: they take the status they were given.

**SQLite gotcha for future migrations:** never change a column to `Date`/`DateTime` with
`batch_op.alter_column(type_=...)`. Alembic emits `CAST(col AS DATE)`, and SQLite's DATE has
NUMERIC affinity, so `CAST('2026-08-30' AS DATE)` silently becomes the integer `2026`. Rebuild
the table with `batch_alter_table(copy_from=<explicit table>, recreate='always')` instead —
an uncast copy preserves text that isn't a well-formed number. See migration `713382d2c88b`.

### File Uploads
Files stored at `UPLOAD_FOLDER/<entity_type>/<entity_id>/<uuid>_<original_name>`.

**What may be attached.** `ALLOWED_EXTENSIONS` is assembled in `config.py` from named
groups — documents, images, video, audio, CAD/3D, archives, data — so adding a format means
adding it to the group it belongs to. It is generous (~100 extensions, including `mp4`,
`mov`, `dwg`, `dxf`, `step`, `stl`, `heic`, raw camera formats) because a phone clip of the
noise a pump is making is often the whole point of the attachment.

It stays an **allowlist** and deliberately excludes executables and scripts (`exe`, `msi`,
`bat`, `cmd`, `ps1`, `sh`, `jar`, `js`, `vbs`) and renderable markup (`html`, `htm`,
`xhtml`, `svg`). Nothing in the app executes an upload and downloads are always
`as_attachment=True`, so this is depth rather than the only defence — it stops the instance
being a convenient host for someone else's malware.

`IMAGE_EXTENSIONS` is **narrower than** the images in the allowlist: it is what the inline
route will serve and what thumbnails are attempted for, so it holds only formats a browser
can render. HEIC, TIFF and raw are downloadable but never previewable, and `svg` is in
neither. The rejection message names the refused extension rather than listing the hundred
that are accepted.

`MAX_UPLOAD_MB` defaults to **100**, raised from 50 for video.

`Attachment.display_name` is an optional friendly label; `att.label` renders it (falling
back to the filename) and `att.download_name` appends the original extension so a label
like "Furnace manual" still saves as a `.pdf`. Rename via `attachments.rename`.

Every file input accepts a **selection**, not just one file. `named_uploads(files, name)`
pairs them up and drops the friendly name when more than one file was chosen, since one
label cannot describe a whole selection — those keep their filenames. Repeatable form rows
take a selection per row too.

All upload paths go through `store_uploads(entity_type, entity_id, rows, user_id)` in
`app/utils.py`, which validates extensions and returns `(saved, errors)` — a rejected file
is reported without discarding the rest of the batch or the form submission carrying it.
Work order create/edit accept files inline via repeatable `attachment_<i>_file` /
`attachment_<i>_name` rows read by `upload_rows_from_form()` (count is untrusted, so it is
parsed defensively and capped at 10). On create the files are stored *after* the work order
commits, since they are filed under its id.

Image attachments show a **thumbnail** in every list, generated by
`build_thumbnail()` and cached to `UPLOAD_FOLDER/.thumbnails/<id>.jpg` — resizing a phone
photo on every page view would be wasteful, and the source never changes because a
replacement is a new attachment id. Generation applies `ImageOps.exif_transpose` (phone
photos carry rotation in EXIF and come out sideways without it) and flattens transparency,
since RGBA cannot be saved as JPEG. Two details that were found the hard way against real photos:
- `img.draft()` is called before any pixel access, so a JPEG is decoded at reduced scale —
  a 200 MP panorama thumbnails in 29 MB of RAM instead of ~600 MB.
- `THUMBNAIL_MAX_PIXELS` raises Pillow's ~179 MP decompression-bomb guard, which was
  rejecting legitimate phone panorama/super-resolution shots outright. Raised, not removed.

**Thumbnailing is the one place untrusted bytes meet native code**, so it is fenced twice:
- `Image.open(formats=thumbnail_formats())` — only the decoders `IMAGE_EXTENSIONS` names.
  Pillow picks a decoder from a file's **contents**, not its name, so without this a JPEG
  2000 or XBM file uploaded as `photo.jpg` reached decoders nothing here offers; in October
  2026 those carried a heap overflow write (GHSA-78g4-xqwv-q3g8) and a six-minute stall
  (CVE-2026-112901). It is the *union* of previewable formats, not the one the name claims,
  so a PNG saved as `.jpg` still works. Derived from Pillow's own extension map so the two
  cannot drift — and **`MPO` cannot be named**: it is opened by the JPEG decoder, so
  allowing JPEG is what keeps multi-picture phone photos working.
- `<id>.failed` beside the thumbnail is written **before** decoding and removed only on
  success. An exception would be easy to remember, but the dangerous files do not raise:
  a stall past gunicorn's timeout or a memory blow-up gets the worker killed, and with one
  worker, re-decoding that file on every page view keeps the whole instance down. The
  marker is checked before the thumbnail, so one cut off mid-save is never served.
  `scan_storage()` treats a live attachment's marker as wanted, `discard_thumbnail()` drops
  both files, and **Clear thumbnail cache is the retry** — e.g. after a Pillow upgrade.

Pillow is optional, and the degradation must stay graceful: `thumbnails_available` is
computed once at startup and exposed as a Jinja global, so **without Pillow the templates
skip previews entirely** rather than requesting images they cannot shrink. The route also
refuses to stand in with an original larger than `THUMBNAIL_FALLBACK_MAX_BYTES` — serving a
13 MB photo into a 48px box stalled desktop scrolling for seconds, which is worse than no
preview. A thumbnail that still fails degrades to the extension chip via `onerror`. The cache lives outside the per-entity upload directory, so
`purge_entity_attachments()` and the delete routes clear it explicitly.

**Viewing versus downloading.** Clicking an attachment's **name** shows the file; a separate
Download button beside Rename saves it. `attachments.inline` serves
`VIEWABLE_EXTENSIONS` — images, PDF, the video and audio formats browsers play, and text —
which is deliberately **wider than `IMAGE_EXTENSIONS`** (what gets thumbnails) and
**narrower than `ALLOWED_EXTENSIONS`** (what can be uploaded). A CAD file or an archive has
nothing to show, so its name downloads instead and `inline` 404s.

Inline is the disposition where content type matters, so: `nosniff` on every response, no
markup format in the set (`html`/`svg` cannot even be uploaded), and `TEXT_VIEW_EXTENSIONS`
are forced to `text/plain` — served as its own type, XML can carry a stylesheet that runs
script in this origin.

`name_link()` and `download_button()` in `_attachments.html` are shared by the owned and
related lists, so both behave identically. Note `Attachment.is_viewable`, like `is_image`,
imports `current_app` **inside** the property — the module does not import it at top level.

Clicking a thumbnail opens the full image in a lightbox via `attachments.inline`
(`as_attachment=False`), so it is viewed rather than downloaded. The anchor's `href` points
at the same URL, so without JavaScript the click just opens the image in a new tab.

An asset may have one optional photo: `Asset.image_attachment_id` points at an ordinary
Attachment row, so upload, storage and deletion reuse the same plumbing. The FK is
`ON DELETE SET NULL`, so deleting the underlying file — directly or by purging the asset —
cannot leave a dangling reference. Photos are served by `attachments.inline`, which sends
the file with `as_attachment=False` and `X-Content-Type-Options: nosniff`, and refuses
anything outside `IMAGE_EXTENSIONS` (raster only; SVG is excluded because it can carry
script). The photo renders on the asset detail page only.

The shared `templates/_attachments.html` macros (`attachment_list`, `upload_form`,
`related_list`) render attachments on every detail page, so naming and renaming behave
identically everywhere. The `attachments.download` route requires login and resolves paths against `UPLOAD_FOLDER`, refusing anything outside it. Max upload size is 50 MB; exceeding it is caught by a 413 handler that flashes a message instead of showing a raw error page.

Attachments have no foreign key (they're polymorphic), so nothing in the database cleans them up. **Every entity delete route must call `purge_entity_attachments(entity_type, id)`** or the rows and files are orphaned.

### SQLite specifics (`app/extensions.py`)
Three pragmas are set on every connection:
- `foreign_keys=ON` — off by default in SQLite, so `ON DELETE CASCADE` is silently ignored without it
- `journal_mode=WAL` — lets the hourly scheduler write while requests read
- `busy_timeout=30000` — wait for a competing writer instead of raising "database is locked"

Foreign key enforcement is **switchable** via `set_sqlite_foreign_keys()`. `migrations/env.py`
turns it off for the migration connection and disposes the pool so a fresh connection picks
the setting up: Alembic's batch mode rebuilds each table (create temp → copy → drop → rename),
which SQLite cannot do with FKs enforced. Leaving it on makes migrations fail partway and
strand an `_alembic_tmp_<table>` table that blocks every retry. The app's own connections keep
FKs ON.

Run with a **single** worker in production: SQLite allows one writer, and each extra worker would start its own scheduler and generate duplicate work orders.

**Backups:** copy the database with `VACUUM INTO`, not `cp`. In WAL mode a plain file copy
misses everything still in `home_cmms.db-wal` and silently yields a stale snapshot.

### Templates & CSS
- Base layout: `templates/base.html` — fixed sidebar + topbar + scrollable content area
- **Responsive**: three breakpoints in `main.css` (860px, 700px, 480px). Below 860px the
  sidebar becomes an off-canvas drawer behind `#nav-toggle`, driven by a `body.nav-open`
  class so CSS owns the animation and `initMobileNav()` only manages state; two-column
  grids collapse; inputs go to 16px because iOS zooms the page for anything smaller.
  Below 700px, table columns marked `col-hide-sm` drop out — nothing is lost, the detail
  page still shows every field, and the primary identifying columns are never hidden.
  Heights use `100dvh` with a `100vh` fallback, since `100vh` includes mobile browser
  chrome and makes the bottom of the page unreachable.
- Layout must not be inlined in templates (`style="grid-template-columns:..."`), or it
  cannot respond to the breakpoints — use `.split-grid` / `.form-shell` instead
- CSS custom properties in `static/css/main.css` (`--sidebar-bg`, `--accent`, etc.)
- Badge classes for WO status and priority are defined on the model (`status_class`, `priority_class`) and applied in templates
- JS in `static/js/main.js` drives **repeatable form rows** — tasks, materials, tools and
  attachments — from one `ROW_TYPES` config rather than four near-copies. Inputs are named
  `<kind>_<index>_<field>` with a hidden `<kind>_count`; the server re-reads them in DOM
  order, so **reordering rows is what reorders the saved sequence**. Rows are drag-reorderable
  and also carry ▲▼ buttons, since drag alone is unreachable from a keyboard. Every
  `<kind>_count` is untrusted input, parsed defensively and capped server-side
- `enhanceSearchableSelect()` upgrades any `<select data-searchable>` into a type-to-filter
  combobox (substring match, not prefix). It is **progressive enhancement**: the native
  select stays in the DOM, enabled and named, so it still submits and remains the single
  source of truth — the widget writes `select.value` and dispatches a `change` event, so
  existing listeners keep working. Without JS you get a plain select.
- `initUnsavedWarning()` warns before a part-filled form is abandoned. A form opts in with
  `data-warn-unsaved`; all five entity forms carry it, create and edit alike. It hangs on
  **`beforeunload`**, which covers every way of leaving — sidebar link, back button, reload,
  closing the tab — in one place. The cost is a browser-controlled dialog whose wording
  cannot be set; intercepting link clicks instead would read better but cover in-app links
  only and silently miss the back button.
  Dirtiness is a **snapshot comparison**, not a "something was typed" flag, so typing a
  value and undoing it leaves the form clean instead of nagging on the way out. Named
  controls only, in DOM order, so adding or removing a repeatable row counts as a change and
  the combobox's unnamed filter input does not. Any submit anywhere on the page disarms it —
  saving is not abandoning, and neither is deleting from an edit screen.
  Removing an iframe does **not** run its `beforeunload`, so the picker modal has to ask the
  framed page directly via `window.homeCmmsFormDirty` before tearing it down. Note the close
  button binds `() => close()`, not `close`: passing the listener straight in hands the event
  object over as the `force` argument, which is truthy, and the check would never run.
- **Creating a record from the picker that needs it** (`_pickers.html`, `initCreateModal()`).
  Every asset / location / job-plan `<select>` on a form carries a `+`. It is a real link to
  the real create page (`target="_blank"`, `rel="noopener"`), so with JS off it opens in a
  tab and nothing is lost; JS upgrades it into a dialog framing that same page with
  `?embedded=1`. The form underneath usually holds a half-finished work order, so navigating
  away is exactly what must not happen.
  The dialog uses an **iframe of the real page**, not a second copy of the form: same fields,
  same validation, same CSRF, nothing to keep in step. `?embedded=1` is read by a context
  processor that swaps `layout` from `base.html` to `embedded.html`, which is why every form
  template says `{% extends layout %}` and no `render_template` call had to change.
  On success the create route returns `embedded_created()` instead of redirecting — a page
  that `postMessage`s the new record to the opener, which inserts the option, selects it and
  dispatches `change` (so the searchable combobox updates *and* a new asset's location is
  inherited). `targetOrigin` is the instance's own origin, never `'*'`, and the listener
  checks both origin and a `source: 'home-cmms'` marker. Validation errors re-render inside
  the dialog because the query string rides along with the POST.
- **Never interpolate user-supplied text into an inline handler.**
  `onclick="return confirm('Revoke {{ name }}')"` puts two parsers in sequence: Jinja
  escapes for HTML, the HTML parser decodes those entities and hands the result to the
  JavaScript parser — so an apostrophe in the name arrives as a real quote, closes the
  string early, and what follows executes. Autoescaping is on and does not help, because
  HTML escaping is the wrong escaping for a JavaScript context.
  The message goes in `data-confirm` instead, which `initConfirmForms()` reads and passes
  to `confirm()`; nothing parses it as code, so Jinja's escaping is exactly right there.
  `form[data-confirm]:not([data-async])` — async forms run their own confirm in
  `initAsyncActions`, and would otherwise ask twice. A static message or a server-generated
  identifier (`wo_number`) in an inline handler is fine; anything a user can type is not, and
  `test_confirm_escaping.py` fails the build if one appears.
- **Record pickers label by context, from one place.** `asset_option`, `location_option` and
  `job_plan_option` in `_pickers.html` build every asset, location and job plan `<option>` —
  eight pickers used to format their own, so a location showed its path in one form and only
  its name in another, and a large house can hold nineteen Kitchens. Each option carries
  `data-primary` (name), `data-code` (number) and `data-context`: a location's **ancestors**
  (not itself), an asset's **parent first, then location** — the parent is what the old
  location-only label could never say — and a job plan's description, which is a column and
  so costs no query where a task count would. The option *text* still holds all three on one
  line: it is what a native select shows without JavaScript, and what the combobox filters.
  `enhanceSearchableSelect()` draws the data as two lines, puts only `name (number)` in the
  field, and writes the context into a `.picker-context` line beneath any picker inside a
  `.picker-row`, so what was chosen stays visible after the list closes. The list is
  `width: max-content` up to 640px rather than pinned to the field — pinned, the ellipsis
  cut off the path, which was the distinguishing part — and `place()` flips it to grow
  leftwards if it would run off the screen. `comboMatches()` requires **every typed word**,
  in any order, so "kitchen annexe first" narrows nineteen Kitchens to one. The ancestor
  walks cost almost nothing because the pickers have already loaded those rows and `.parent`
  resolves from the identity map; `test_the_context_does_not_cost_a_query_per_option` pins
  that, and `test_no_template_hand_writes_a_record_label` stops a new picker bypassing the
  macros.
- `initFieldTooltips()` mirrors each text field's value into its `title`, so hovering shows
  content too long for the box. It skips password fields and leaves an author-supplied
  `title` alone, and is re-run for dynamically added rows.
- `initAssetLocationLink()` copies a location across from another record by fetching
  `/assets/<id>/summary`, the way Maximo derives location from asset. It drives **three**
  forms from one implementation: work orders and PMs (from the asset) and the asset form
  itself (from the **parent asset**). A form opts in with `data-summary-url` on any select
  plus `id="location_id"` and a `#location-hint` span; `data-summary-label` names the source
  in the hint. It **must dispatch a `change` event** after setting `location.value`: the
  searchable combobox only re-reads the select on `change`, so a bare assignment updates the
  submitted value but not what the user sees. If the location is not in the Active-only
  picker, the option is injected rather than silently failing.
  `data-only-when-empty` splits the two behaviours. Work orders and PMs re-derive on every
  asset change, because the asset *determines* the location. The asset form sets it only
  when blank: a child asset may legitimately sit somewhere other than its parent, so
  relocating it on a parent change would destroy a real choice. The code tracks the value it
  wrote itself and will replace that — otherwise the first auto-fill would freeze the field
  and picking a different parent would appear to do nothing. `test_location_inheritance.py`
  pins the attribute contract from both ends, since a rename silently disables the feature

### REST API (`app/api/`, `/api/v1`)
Records are addressed by their **numbers** (`AST-00001`, `LOC-00003`), never names: asset
names are deliberately not unique and location names are only unique per parent, so a name
is not something a client can reliably address.

- **Auth**: named bearer tokens in `api_tokens` (`Authorization: Bearer <token>` or
  `X-API-Key`). A user may hold several — one per integration — so one can be revoked without
  disturbing the rest, and the name records where it is used. Only a SHA-256 digest is stored;
  tokens are high-entropy random strings, so a fast digest is enough and a leak yields nothing
  usable. `last_used_at` records activity. Issued and revoked per token from the admin user
  page, and the plaintext is rendered alone in a readonly input with a copy button — never
  embedded in prose, so it can be copied without dragging surrounding text along.
- **Clipboard**: `initCopyButtons()` falls back to `document.execCommand('copy')`, because
  `navigator.clipboard` only exists in a secure context and this app is normally reached over
  plain http on a LAN address — the fallback is the usual path, not a legacy one.
- **Errors**: one envelope everywhere — `{"error": "...", "errors": {"field": "why"}}`. All
  field problems are reported in a single response rather than one at a time. 400 for
  validation (including a number that resolves to nothing, or to a non-Active record), 401
  for auth, 404/405 as JSON via app-level handlers that check the path — Flask raises
  routing errors before a blueprint is known, so a blueprint handler would not fire.
- **Consistency with the UI**: retired assets and locations are refused, an asset's location
  is inherited when none is given, and creation goes through `create_work_order()` so number
  allocation and its retry are shared.

**Documentation** lives in one place, `app/api/docs.py`, and is rendered two ways:
`/api/v1/openapi.json` (an OpenAPI 3.1 document for Swagger UI, Postman, Insomnia) and
`/api/v1/docs` (a human page, server-rendered with the app's own CSS). **Both are public** —
they describe the shape of the API, not its contents, and every endpoint they document is
still behind a token. That lets tooling which cannot hold a session (Swagger UI, an OpenAPI
linter) fetch the spec directly.

Because they are public, **examples in `docs.py` must stay generic** — never copied from a
real deployment, or the reference broadcasts someone's room and equipment names.
`test_examples_are_generic_not_copied_from_the_instance` enforces that. `base.html` also
renders for a visitor with no session: app navigation and the user menu appear only once
signed in.

The page is deliberately **not** a CDN-hosted Swagger UI — this app often runs on an offline
LAN box, where that renders blank. **When adding an endpoint, add an entry to `ENDPOINTS`**:
`test_api_docs.py` fails if a route is undocumented *or* documented but missing, which is
what stops the reference drifting from the code.

### Preferences and Settings (`app/settings.py`, `app/models/setting.py`)
In-app configuration on **two pages, split by who may change it**, both separate from
Maintenance (which is about keeping the instance running — backups, storage, database,
scheduler):

- **Preferences** (`/admin/preferences`, admins) — how work orders and PMs behave: default
  overdue grace, archived deletion, auto-archiving, PM stalling and cancellation, and
  reminders (the switch, default plan, send hour, who hears about unassigned work; the plans
  themselves on `/admin/reminder-plans`).
- **Settings** (`/admin/settings`, **super admins only**) — server performance and security:
  the attachment size limit, the update check, the SMTP server email goes through, and the
  instance address emailed links are built on.

**Where a new option goes:** anything bearing on what the server accepts, what it reaches
out to, how hard it can be made to work, or who can get in belongs in **Settings**; how the
application behaves for the people using it belongs in **Preferences**. When unsure, Settings —
moving something down to admins later is easy, taking it away is not.

Both pages share the one `settings` table, and **each handler saves only its own keys**. An
unticked checkbox is simply absent from a form, so a handler that wrote every key would
switch off whatever the other page owns; `test_saving_settings_leaves_preferences_alone` and
its twin pin that.

Preferences live in a key/value `settings` table, **not in `.env`**. The environment
describes the deployment — where the database is, what port to listen on — and is needed
before the app starts; a preference is chosen by an admin while it runs and should not need
a file edit and a restart. Rewriting `.env` from the app was considered and rejected: it is
an artifact the operator owns, is often mounted read-only in a container, and writing to it
races with their edits and loses their comments. Immich, Nextcloud and Home Assistant all
bootstrap from the environment and keep runtime preferences in their own storage.

Precedence is **env → stored → config default**. A variable that is actually set wins and
the field renders disabled with "Set by the environment", because setting one is a deliberate
act by whoever runs the server. `ENV_SETTING_OVERRIDES` in `config.py` records which were
genuinely set (empty means unset). Adding a preference means one entry in `DEFAULTS`, a
field on the right page and a line in that page's handler — no migration.

**The compose files must pass such a variable as `${VAR:-}`, never with a fallback.** Compose
substitutes a `:-` fallback when `.env` is unset *or* blank, so `${MAX_UPLOAD_MB:-100}`
made the limit "set" on every Docker install and locked the Settings field whatever `.env`
said — shipped that way through 1.3.0. The app's own default already covers blank.
`test_compose_never_supplies_a_value_the_settings_page_owns` pins both compose files against
every `DEFAULTS` entry that names a variable. Existing installs keep their own copy of the
compose file, so DOCKER.md tells them to fix the line once.

`upload_limit_bytes()` is the subtle one: a *chosen* value is whole MB, but with nothing
chosen it returns `MAX_CONTENT_LENGTH` **in bytes** rather than converting to MB and back —
the setting's granularity must not coarsen a limit that was configured precisely. It is
applied in a `before_request` because `MAX_CONTENT_LENGTH` is fixed at start-up and this can
change while running; the restore routes raise it again for themselves afterwards, which
still wins because a view runs after `before_request`.

`begin_request()` clears the per-request cache explicitly. The cache lives on `g`, which is
per *app context* — normally one per request, but not when an outer context is held, which is
how the test suite runs. The same trap `IsolatedClient` documents for Flask-Login.

**Auto-archiving** (`auto_archive_enabled`, default **off**; `auto_archive_days`, default 90)
archives work that has been closed longer than the window. Off by default because archiving
cannot be undone, and doing it unasked should be a decision. While it is off
`auto_archive_closed_work_orders()` returns before touching the work order table at all.

The reference date is `WorkOrder.closed_on`: `completed_date` when there is one — the date
the work was actually done, and user-editable — otherwise the local date from
`status_changed_at`. **Not `updated_at`**, which moves whenever anything is edited, so adding
a note would restart the clock.

`status_changed_at` exists because a cancelled work order otherwise carries no date at all.
It is maintained by a `@validates('status')` hook rather than a line in each route, since
status is set from the create and edit forms, the API, the PM generator and the tests, and
one of those would eventually be missed. Migration `84b7eef551cb` backfills it from
`completed_date`, then `updated_at` — without that, every existing closed record would look
freshly closed and wait the full window.

The hourly job is registered whether or not the feature is on, because the setting can change
while the app runs and switching it on should not need a restart. `/admin/preferences/auto-archive/run`
applies the rule immediately, so the effect can be seen rather than waited for.

`allow_archived_deletion` (default on) gates both the Delete button and the route, since a
hidden button is a convenience and not a rule.

### Version and update checking
`app/version.py` holds `__version__` as a **constant**, because `.dockerignore` excludes
`.git/` — inside the image there is no tag to read.

**Releasing is manual and stays manual**: bump the constant, commit, tag `vX.Y.Z`, publish the
release from whatever branch it belongs on. Nothing tags, releases or bumps on its own.

Two checks catch a forgotten bump, at different moments. `test_version.py` compares the
constant to the newest tag in the local checkout (skipped where there is no checkout, such as
inside the image). The **`verify` job in `docker-image.yml`** compares it to the *release tag*
and fails the run before the image is built.

That job gates the build rather than merely reporting, because the release cannot be
prevented: GitHub has no before-publish hook, so by the time any workflow runs, the tag and
the release already exist. Refusing the **image** is the last point where the mistake is free
— delete the release, fix the constant, tag again. Shipping it instead would put a container
on GHCR that misreports its own version, which, being only a number on a page, would go
unnoticed for a long time.

It runs on `release` events only; a `workflow_dispatch` rebuild has no release tag to compare.
That is why `publish` carries `if: always() && needs.verify.result != 'failure'` — a *skipped*
dependency would otherwise skip the build too, and break the manual rebuild path.

`app/updates.py` is the **only outbound call the application makes on its own** — the other,
email (`app/mail.py`), goes only to an SMTP server a super admin typed in. That shapes it
entirely: it is a setting that can be switched off, the answer is cached six hours in the
settings table (GitHub allows 60 unauthenticated requests an hour), the request has a
three-second timeout, and every failure is swallowed — an offline instance renders "could not
check" rather than hanging the page for whoever opened it. The URL is a constant and nothing
user-supplied reaches it, so it adds no SSRF surface, and no request body is sent.

`compare()` is numeric, not lexicographic (1.10.0 is ahead of 1.9.0), treats a leading `v` as
insignificant, and sorts `1.0.1-dev` *below* `1.0.1`. An unknown or unparseable latest reads
as "current" rather than crying wolf.

### Email (`app/mail.py`)
Outgoing mail over SMTP, configured by a super admin in Settings > Email the way Uptime Kuma,
Immich and LubeLogger do it: server, port, security (`starttls` / `ssl` / `none`), optional
username and password, From address and name, and whether to verify the certificate. Sent
with the standard library's `smtplib` — nothing to install. **Everything that sends goes
through `send_mail()`**, so notifications share one connection path, one timeout and one set
of error messages.

- **`SEND_TIMEOUT` is short (10 s per network wait)** because the app runs one gunicorn worker:
  a send hanging on an unreachable server would hold the whole instance. Same reasoning as the
  regex budget. Notifications should send from the scheduler thread, not inside a request.
- **Failures become sentences** (`explain()`), naming what to change — the raw
  `[SSL: WRONG_VERSION_NUMBER]` never says that 587 wants STARTTLS. `_port_hint()` adds the
  port/security mismatch, the commonest mistake. Note smtplib reports a server that never
  sends its greeting as *"connection unexpectedly closed"*; the timeout is the exception's
  `__context__`, which is what `explain()` checks.
- **Login only when a username is set**: a relay that trusts its network needs none, and many
  refuse AUTH when offered. Saving with no username also clears the stored password.
- **The password is stored as entered** in the settings table, as Uptime Kuma and Immich do.
  Encrypting it with a key kept beside the database protects nothing from whoever holds both,
  and `rotate_secret_key()` runs on every restore, which would make it unreadable. It is never
  rendered (the field is blank, "leave blank to keep"), never logged, and kept out of
  `MailConfig.__repr__`. It *is* in every backup; the form says so.
- `autocomplete="new-password"` on the password and `off` on the username stop browsers
  filling the admin's own sign-in into the SMTP fields.
- `formataddr()` quotes the From name and `EmailMessage` refuses a header containing a line
  break, so neither field can inject headers; the form also refuses a multi-line From name.
- **"Save & send test email"** is a second submit button on the Settings form: it saves, then
  sends with what was saved, so a working test proves exactly what notifications will use, and
  nothing typed is lost to a separate form. It defaults to the signed-in user's address.

`tests/smtp_server.py` is a small real SMTP server — plain, STARTTLS, or TLS from the first
byte, with AUTH — so the handshake failures are tested against a real conversation rather
than a mock that agrees with the code. TLS tests make a self-signed certificate with the
`openssl` CLI and skip without it.

### Reminders (`app/reminders.py`, `app/models/reminder.py`, `app/channels.py`)
Two questions answered in two places. **When** a work order reminds is its **reminder plan**;
**who** is told is the assignee, or for unassigned work whoever Preferences names
(`reminder_unassigned`: nobody / admins / everyone). A deactivated assignee counts as
unassigned rather than reminding nobody.

**Plans are presets**, not fields on every record: a heads-up N days before (`before_days`,
0 = on the day, NULL = none) and an overdue rule (`never` / `once` / `repeat` every
`repeat_days`, `max_overdue` in all, NULL = until closed). Admins keep a handful under
Preferences; each form gets one dropdown and `ReminderPlan.summary`, a sentence saying what
the chosen plan does, kept current by `initDescribedSelects()`. Inheritance follows the grace
and priority pattern: a PM's `reminder_plan_id` is **copied** onto each work order it generates;
NULL means "use the default", resolved at send time, so changing the default reaches everything
that never chose. Deleting a plan sets its records back to NULL (`ON DELETE SET NULL`).
**Off is a fixed built-in** (`is_off`): it cannot be edited (or it could gain reminders) or
deleted (or everything set to Off would fall back to the default and start reminding). The
default cannot be deleted either; exactly one plan is default (`_make_default()`).

The rules `send_due_reminders()` keeps, all pinned in `test_reminders.py`:
- Only **open and in-progress** work with a due date reminds. **On hold pauses** — the natural
  snooze — and closed or archived work stops.
- Overdue is `overdue_from` (grace included), so the email agrees with the red row.
- **One reminder per job per run, the latest due** (`current_slot()`): a week offline yields
  one reminder, not seven, and a heads-up that has given way to overdue is never sent late.
- **Switching on counts everything earlier as notified**: the Preferences handler stamps
  `reminders_enabled_on` on the off→on transition only, and nothing dated before it is sent.
  Repeats that fall after it still come.
- **Sent once**: every reminder to each person over each channel is a `ReminderDelivery`,
  identified by (work order, kind, **due date**, sequence). Keying on the due date gives a
  rescheduled job a fresh heads-up; keying per person gives a new assignee the current one.
  A failure is retried on every run for **`RETRY_FOR` (a week) from its first attempt** — it
  was three attempts, which with hourly runs gave up on a "remind once" job for good after a
  three-hour outage. **Only the current reminder is retried**: when the server returns, each
  job sends its latest, and what the outage superseded (a heads-up since gone overdue, a
  repeat a later one replaced) stays unsent — that falls out of `current_slot()`, not a
  special case. **One row per reminder, not per attempt** (`attempts`, `attempted_at`;
  `created_at` is the first try and anchors the week), or a week of hourly retries is 168
  rows each. `gave_up()` also settles the slot in `overview()`, so the page stops promising
  a reminder the scheduler has stopped sending. Migration `b02e2157f30d`.
- **One message per person per run**, listing all their reminders — nine overdue jobs make one
  email. Sent from the scheduler from `reminder_send_hour` (local) on, never inside a request.
- Emailed links need `instance_url` (Settings): the scheduler has no request to learn the
  address from. Without it emails carry no links rather than wrong ones.
- **"Send due reminders now"** (Preferences, `send_reminders_now`) passes `any_hour=True`:
  it skips the send hour and nothing else, so a plan can be tried rather than waited for.
  Its test pins the clock — run after the send hour, an unpinned one proves nothing.

**Channels** (`app/channels.py`) are how a message reaches a person: `is_configured()`,
`address_for(user)`, `send()`. Email is the only one; ntfy, Pushover, Discord or a Home
Assistant webhook would be another class there, Uptime Kuma style, with no change to the code
that decides what is due. Deliveries record their channel, so "once" holds per channel.

Not built yet, deliberately: daily/weekly summaries, a per-person Notifications page (opting
out, choosing a channel), assignment emails, and a delivery log page.

### Maintenance (`app/maintenance.py`, `/admin/maintenance`)
**Super-admin-only** housekeeping, modelled on what self-hosted apps generally need (Home Assistant's
backups and system health, Immich's orphaned-file repair, LubeLogger's single-archive export):

- **Backups** — one `.tar.gz` of the database plus `uploads/`. The database is captured with
  `VACUUM INTO`, never a file copy, because in WAL mode a copy silently misses everything
  still in the `-wal` sidecar. Thumbnails are excluded; they rebuild. Optional retention
  prunes to the newest N.
- **Restore** (`restore_backup()`) replaces the database and uploads from an archive, from
  the maintenance page or the first-run setup screen. Order matters and is the whole design:
  `inspect_backup()` validates first so a wrong file costs nothing; a `pre-restore-<stamp>`
  safety copy is taken; the database is swapped with the engine disposed and the `-wal`/`-shm`
  sidecars deleted (they belong to the replaced file); then `flask db upgrade` runs so an
  older backup opens. `_safe_members()` rejects absolute paths, `..`, links and anything
  outside `home_cmms.db`/`uploads/` — a tar member is an arbitrary write primitive otherwise.
  `check_expansion()` refuses a **decompression bomb** before anything is extracted. Sizes
  come from the tar headers: cheap, because reading headers writes nothing, and trustworthy,
  because tar uses the declared size to find the next header — so extraction writes exactly
  that many bytes and understating it only truncates the attacker's own payload.
  Thresholds were **calibrated against real archives**, not guessed: a photo-heavy backup
  expands 1.0x, a text-heavy database 8.7x, an empty one 25x, and a database with many freed
  pages **650x** — legitimate, and the reason a ratio check alone is unusable. The app's own
  backups avoid that case because `VACUUM INTO` compacts free pages away, but a hand-made tar
  of a stopped instance (which DOCKER.md documents) keeps them. So the ratio is consulted
  only above `RATIO_FLOOR_BYTES`; below it, size alone decides. The ceiling is free disk
  space less headroom and is deliberately **not** configurable — it follows the machine on
  its own, and if a backup genuinely does not fit, the answer is disk space rather than a
  larger number.
  `restore_blockers()` runs the same checks read-only, and **creating a backup checks it
  immediately**: a guard that silently rejects the instance's own backups is worse than no
  guard, and the day it is needed is the wrong time to find out.
  A **failed safety copy does not block the restore**: it usually fails because the current
  database is unreadable, which is exactly when someone is restoring.
  `rotate_secret_key()` then invalidates every session, because the restored database can
  map a session cookie's user id to a different account; it returns False when `SECRET_KEY`
  comes from the environment, which the app cannot change.
  Safety copies are ordinary backups (`is_backup_name()` accepts both prefixes, so they
  list, download and delete) but `prune_backups()` skips them — pruning away the undo copy
  is exactly the moment someone needs it.
  **A backup containing no user accounts is refused on every path**, before anything is
  touched. `needs_setup()` is `User.query.count() == 0`, so emptying the user table reopens
  the unauthenticated first-run page and hands an administrator account to whoever reaches it
  first — a silent total takeover on an internet-facing instance, arriving as what looks like
  a successful restore. Enforced in `restore_backup()` rather than the routes so it holds for
  both, and there is no legitimate case to allow: the only way to make such a backup is to
  take one during the setup window, when there is nothing worth restoring anyway.
  The setup-screen path takes no safety copy and no confirmation (an instance with no users
  has nothing to lose) and refuses a backup containing no accounts, which would otherwise
  leave an instance nobody can sign into.
  Both restore routes call `allow_large_upload()` **before touching `request.form`**, which
  lifts `MAX_CONTENT_LENGTH` for that request: a backup is the whole instance in one file,
  and the cap exists to bound a single attachment. Exceeding it does not yield a tidy 413
  either — the body is cut off mid-upload and the browser reports a connection reset.
- `_replace_directory_contents()` swaps what is *inside* `UPLOAD_FOLDER`, never the
  directory itself. It is a **volume mount point** in Docker, and a mount point cannot be
  renamed: `os.rename(uploads, uploads + '.replaced')` fails with EBUSY. Uploads are also
  replaced *before* the database now, so the least reliable step cannot fail after the
  point of no return and leave records pointing at files that were never restored.
- **Storage integrity** — attachments are polymorphic with no foreign key, so the table and
  the filesystem can drift. `scan_storage()` is read-only and reports records whose file is
  missing, records whose owning entity is gone, files nothing references, and stale
  thumbnails; `clean_storage()` is a separate explicit step.
- **Database** — `PRAGMA integrity_check` + `foreign_key_check`, `VACUUM` (on an AUTOCOMMIT
  connection, since it cannot run in a transaction), and a WAL checkpoint.
- **Scheduler visibility** — shows whether the PM job is running and its next fire time, with
  a "run now" button. The scheduler is registered at `app.extensions['pm_scheduler']`.

Backup filenames coming from a URL go through `is_backup_name()` before any path join.

The actions run **in place**. Each is an ordinary POST form that works with JS disabled;
`initAsyncActions()` intercepts submits, sends them with `X-Requested-With: fetch`, and swaps
the `#maintenance` region with the server's re-rendered markup — so the server stays the only
thing that renders the page and no view logic is duplicated in JS. `_maintenance_result()`
returns the re-render for a fetch and a redirect otherwise. If the response is not the
expected page (an expired session returning the login screen, say) the browser reloads rather
than swapping in something wrong. Downloads deliberately carry no `data-async`, since they
must stay real navigations.

### Tests (`tests/`)
`pytest`. `tests/test_js_logic.py` runs the real `main.js` under dukpy against the tiny DOM
shim in `tests/js_shim.js`, so the browser logic is covered rather than eyeballed — three
defects reached the repo before it existed. It skips cleanly if dukpy is absent. Fixtures in `tests/conftest.py` build a throwaway SQLite database and upload directory per test via `create_app(config_overrides=...)`, so tests never touch `instance/home_cmms.db`. `prime_csrf()` seeds the session token so tests can POST without scraping forms.
