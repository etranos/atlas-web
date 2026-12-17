# Atlas annotation exercise: operations guide

An invitation-only, two-stage annotation exercise for validating Atlas economic-activity
labels (Scientific Data revision). The page is served by the existing GitHub Pages site.
Supabase provides sign-in (Auth) and private storage (PostgreSQL). Python scripts run
offline, on a trusted machine, to prepare samples and assignments, upload them, and
export results.

> **Status:** implemented and tested locally with **fictional data only**. Nothing has
> been deployed, no Supabase project has been created or changed, and nothing has been
> committed or pushed. The research parameters in `examples/study_demo.toml` are
> placeholders, and the team must confirm them (see the last section).

Contents:

1. [Architecture](#1-architecture)
2. [Local fictional demo](#2-local-fictional-demo)
3. [Tests](#3-tests)
4. [Preparing a study](#4-preparing-a-study-offline-private)
5. [Supabase configuration](#5-supabase-configuration-production)
6. [Annotators, upload, monitoring, export](#6-annotators-upload-monitoring-export)
7. [Building and publishing the page](#7-building-and-publishing-the-page-github-pages)
8. [Emulator and PGlite caveats; verified and untested](#8-emulator-and-pglite-caveats-verified-and-untested)
9. [Data protection and retention](#9-data-protection-and-retention)
10. [Decisions for the research team](#10-decisions-for-the-research-team-before-launch)

---

## 1. Architecture

```
 GitHub Pages (static, public)                     Supabase (private)
 ───────────────────────────────                   ──────────────────────────────────────────
 docs/annotation.html  ◄── copied from web/        Auth: invited users only, sign-up disabled
 docs/annotation/annotation.js                     PostgREST exposes schema `public` only:
 docs/annotation/annotation-config.js  (URL +        public.annotation_get_task(study)
   publishable key + study id: public by design)     public.annotation_get_progress(study)
 vendored supabase-js 2.120.0, fonts, Cosmo CSS       public.annotation_submit_q1(assignment, yes/no)
        │  HTTPS, user JWT                            public.annotation_submit_q2(assignment, label | exception)
        └──────────────────────────────────────►    │ (SECURITY INVOKER wrappers, EXECUTE: authenticated only)
                                                    ▼
                                                  annotation_api.*  SECURITY DEFINER, search_path='',
                                                    every call bound to auth.uid()
                                                  annotation.*      private tables, RLS on, no policies,
                                                    no grants to anon/authenticated/service_role;
                                                    integrity triggers (frozen studies, write-once answers)

 Trusted machine (offline, never in web/ or docs/)
 ──────────────────────────────────────────────────
 prepare_samples.py → build_candidates.py → make_assignments.py → provision_annotators.py
 → upload_samples.py --freeze → (annotation) → export_results.py
 Uses a direct DB connection (ATLAS_ANNOTATION_DB_URL) + Auth admin API (secret key), from .env only.
```

**Why a standalone page?** Quarto injects Google Analytics and cookie consent into every
rendered page, and the brief requires analytics to be off on this page. So
`web/annotation.html` is a hand-written static page in the site's style. It reuses the
site's Cosmo CSS, the navbar and footer, and local fonts. It is listed under
`project.resources` in `web/_quarto.yml`, and Quarto copies it verbatim into `docs/` on
every render. As a result it is not in the navbar, the search index or a sitemap, and it
has `noindex`. That is **not** access control: the access control is Supabase Auth plus
the database rules.

**Security properties, enforced in the database (not only in JavaScript):**

- Anonymous users can do nothing. Annotators can only call the four functions. No API
  role, including `service_role`, can read or write the tables.
- A task response contains only fields permitted for the current stage:
  - Q1: the item (summary, year, URL, CC record) and the Atlas label.
  - Q2: the k candidates in the assignment's frozen order, plus the exception options.
    The Atlas label is not identified.
  - Never returned: item ids, strata, weights, ranks, similarities, or anyone else's
    answers.
- Q1 is required and write-once. Q2 is rejected before Q1 is saved, must be one of the
  assignment's candidates or one allowed exception code, and is write-once.
- Answers must follow queue order (`out_of_order`).
- An identical retry returns `already_saved`; a different answer returns
  `q1_conflict` / `q2_conflict`.
- Timestamps come from the server clock; the protocol version is copied from the study.
- A per-annotator row lock serialises submissions.
- Frozen studies cannot be changed: labels, observations, candidates, assignments and
  wording are all locked. Responses cannot be deleted or truncated.
- Annotator identity in `annotation.annotators` is pseudonym ↔ Auth UUID only. Emails
  stay in Supabase Auth.

**Page hardening:**

- A strict CSP meta tag: same-origin scripts only, `connect-src` limited to
  `*.supabase.co` plus two local test ports.
- No inline script.
- All text is rendered with `textContent`.
- Frame-busting.
- `no-referrer`, `noindex`.
- A 20 s request timeout.
- The page refuses misconfigurations: a secret/service-role key, a non-HTTPS URL, or a
  local/demo config on a public host. It never falls back to demo data.

### Files

| Path | Purpose |
|---|---|
| `web/annotation.html`, `web/annotation/` | The page (source of truth); `annotation-config.js` holds the public config (placeholders in git). |
| `web/_quarto.yml` | Only change to the existing site: `resources: [annotation.html, annotation/]`. |
| `docs/annotation.html`, `docs/annotation/` | Rendered copies (generated: never edit by hand). |
| `annotation_backend/supabase/migrations/20261208120000_annotation_schema.sql` | Schema, triggers, RPCs, grants (schema version 1). |
| `annotation_backend/supabase/config.toml` | For `supabase start` / `supabase db push` (not yet exercised: no CLI here). |
| `annotation_backend/atlas_annotation/` | Library: config, validation, sampling, candidates, assignments, upload, export. |
| `annotation_backend/*.py` | Operator CLIs (see sections 4–6). |
| `annotation_backend/examples/` | **Fictional** frame, taxonomy, roster, study config, synthetic embeddings generator. |
| `annotation_backend/devtools/` | **Local only:** PGlite server, Supabase emulator, demo orchestrator. Never deploy. |
| `annotation_backend/tests/` | Offline, database, HTTP, end-to-end workflow and browser tests. |
| `annotation_backend/.env.example` | Placeholder admin settings (copy to `.env`, which git ignores). |

---

## 2. Local fictional demo

Prerequisites: Python ≥ 3.11 (tested 3.13.13), Node.js ≥ 20 (tested 24.18), and Google
Chrome for browser tests. Neither Docker nor the Supabase CLI is needed for the demo.

The repository lives in Dropbox. Keep virtual environments and `node_modules` out of
sync, either by creating them elsewhere or by marking them as ignored **before**
installing:

```bash
cd ~/Dropbox/Bristol/atlas-web

# Python environment outside Dropbox
python3 -m venv ~/.venvs/atlas-annotation
source ~/.venvs/atlas-annotation/bin/activate
pip install -r annotation_backend/requirements-dev.txt

# PGlite (PostgreSQL 17.5 in WebAssembly) for the local database
mkdir -p annotation_backend/devtools/node_modules
xattr -w com.dropbox.ignored 1 annotation_backend/devtools/node_modules   # macOS Dropbox ignore
npm ci --prefix annotation_backend/devtools

# Run the demo (fictional data, in-memory database, local emulator of Supabase)
export ATLAS_ANNOTATION_DATA_DIR=~/atlas-annotation-private   # outside Dropbox
python annotation_backend/devtools/local_demo.py
```

It starts PGlite on 127.0.0.1:54342. It then applies the migration, starts the emulator
(API 127.0.0.1:54341, site 127.0.0.1:4321, serving `docs/`), and runs the real admin
pipeline on the fictional examples. Open <http://127.0.0.1:4321/annotation.html> and sign
in as `annotator.one@example.org`, `annotator.two@example.org` or
`annotator.three@example.org`, password `atlas-demo-password`. A striped banner marks the
demo. To export while it runs, in another shell:

```bash
ATLAS_ANNOTATION_DB_URL="postgresql://postgres@127.0.0.1:54342/postgres?sslmode=disable" \
  python annotation_backend/export_results.py --study-id atlas-demo
```

Ctrl-C discards everything. The emulator serves a fictional `annotation-config.js` in
place of the committed one, so the real config file is never touched.

### Against a real local Supabase (optional; needs Docker + Supabase CLI; not yet run here)

```bash
supabase start --workdir annotation_backend          # applies migrations/; prints keys
python annotation_backend/devtools/fake_supabase.py --site-only \
  --supabase-url http://127.0.0.1:54321 --publishable-key <publishable key from `supabase status`>
# serves docs/ on http://127.0.0.1:4321 with a local-supabase config (CSP allows :54321)
```

To set up data, export `ATLAS_ANNOTATION_DB_URL=postgresql://postgres:postgres@127.0.0.1:54322/postgres`,
`SUPABASE_URL=http://127.0.0.1:54321` and `SUPABASE_SECRET_KEY=<local secret key>`. Then
run the commands in sections 4 and 6, using `--mode local-password` for fictional
accounts. Local auth emails are caught by the CLI's email testing UI (port 54324 by
default).

---

## 3. Tests

```bash
cd annotation_backend
python -m pytest tests/test_offline.py -q                     # no database needed

# Database, HTTP, workflow and browser tests: a DISPOSABLE local database (it is reset)
node devtools/pglite_server.mjs --port 54342 &                # or any local PostgreSQL 17
ATLAS_TEST_DB_URL="postgresql://postgres@127.0.0.1:54342/postgres?sslmode=disable" \
  python -m pytest tests -q
```

- Browser tests need a local API port that the page's CSP allows: 54341 (default) or
  54321. While `local_demo.py` holds 54341, add `ATLAS_TEST_API_PORT=54321`. They also
  need Google Chrome (Playwright `channel="chrome"`). Alternatively, run
  `python -m playwright install chromium` and change the channel.
- Tests refuse non-local database hosts.
- Against `supabase start`, add `ATLAS_TEST_REAL_SUPABASE=1` to keep Supabase's own
  `auth` schema and roles; the URL is `postgresql://postgres:postgres@127.0.0.1:54322/postgres`.
  This path has not been run yet.

| File | What it covers |
|---|---|
| `test_offline.py` (43) | Exact question wording; config validation; data-contract validation (duplicates, years, label consistency, k, weights); Atlas node-sample import (node_0 as the Atlas label, gaps in the node numbering, placeholder weights, rejected rows, dry run); sampling probabilities, weights, seeds, census and errors; forced-inclusion candidates; balanced assignment, overlap, determinism and infeasibility; Fleiss' kappa; summary denominators; the CLI pipeline and its refusal to overwrite; invite redirect rules (localhost only with `--allow-local-redirect`); no study data in `web/` or `docs/`; `docs/` copies identical to `web/`, CNAME intact. |
| `test_db.py` (33) | Grants and RLS (anon, authenticated and service_role denied on every table); catalogue audit of function privileges and search_path; Q1 hides candidates and private fields; Q2 frozen order; Q1 required, write-once, idempotent and conflicting retries; Q2 validation (wrong item's label, unknown code, both or neither); out-of-order calls; immutability even for the table owner; annotator A vs B isolation; spoofed claims; not authenticated, not enrolled, inactive; complete queue; draft and closed studies; frozen-study changes rejected (9 cases); freeze validation; 8-way concurrent submissions; end-of-retention purge (refuses open studies, deletes only the target study, triggers active again afterwards). |
| `test_http.py` (11) | Sign-up disabled; identical errors for wrong password and unknown email; API key required; anon, malformed, expired and forged JWTs; service_role has no API access; tables not exposed over REST; refresh rotation and global logout; HTTP error mapping; commit-then-drop retry gives `already_saved`; dropped and 503 requests; invite link, redirect allow-list, single use; neutral password recovery; CORS. |
| `test_workflow.py` (1) | The whole pipeline through the operator CLIs; three annotators answer over HTTP (complete, partial, exceptions); the export is compared row by row with the answers given, weights and probabilities; summary counts; no emails, auth ids or item text in the export. |
| `test_browser.py` (16) | Anonymous visitor sees the sign-in form only, with no third-party requests (no Google Analytics); bad configs refused; wrong password; not enrolled; full flow with reload-resume and completion; logout and login again; network failure keeps the selection and retry saves once; load error with reload; double submit gives one response; expired session keeps the selection; answer saved in another window; keyboard-only flow; no horizontal scrolling on a 360 px screen; recovery link sets a password, then is single-use; instructions open above the item (page kept at the top on the first item), bold highlighted summary, no "do not visit" wording. |

---

## 4. Preparing a study (offline, private)

Work in `ATLAS_ANNOTATION_DATA_DIR`: a gitignored, access-controlled, institutionally
approved location, **not** Dropbox for real data. The scripts warn when a path looks like
a synced folder, and they refuse to overwrite outputs without `--force`. Every step has
`--dry-run`.

1. **Study file:** copy `examples/study_demo.toml` to the private directory and set every
   parameter:
   - study id;
   - `protocol_version`;
   - years;
   - `k`;
   - embedding model and taxonomy version (recorded, never guessed);
   - exception options;
   - sampling seed and `n_h` per year × stratum;
   - raters per item;
   - assignment seed;
   - annotator pseudonyms.

   The two questions default to the brief's exact wording. Changing them needs
   `--allow-wording-change` and a new protocol version.
2. **Frame** (one row per URL–year–Atlas-label observation, UTF-8 CSV) with columns
   `item_id, year, url, summary, cc_address, atlas_label_id, atlas_label, stratum`.
   Optionally add `candidates` (JSON list of `{label_id, label, rank?, similarity?}`) if
   candidates were precomputed.
3. **Sample:** writes `sample.csv` with `inclusion_probability = n_h/N_h` and
   `sampling_weight = N_h/n_h`, plus `sampling_report.json` (N_h, n_h, seed, warnings
   when a year or cell is missing):
   ```bash
   python annotation_backend/prepare_samples.py --config study.toml --frame frame.csv --out-dir "$ATLAS_ANNOTATION_DATA_DIR/study1"
   ```
4. **Candidates:** forced inclusion. For each summary, take the k−1 most cosine-similar
   distinct labels, excluding the Atlas label, then add the Atlas label once. Ties are
   broken by label id. Rank and similarity are kept for audit only. Inputs are a taxonomy
   snapshot CSV (`label_id,label`) and `.npz` files with `ids` and `vectors`, produced by
   the **existing Atlas embedding model**. No model is chosen here. Duplicate display
   names are rejected.
   ```bash
   python annotation_backend/build_candidates.py --config study.toml --input sample.csv --taxonomy taxonomy.csv \
     --label-embeddings labels.npz --summary-embeddings summaries.npz \
     --output sample_with_candidates.csv --provenance-out candidates_provenance.json
   ```
5. **Assignments:** each item goes to `raters_per_item` distinct annotators, dealt to the
   least-loaded first. Queue order and candidate order are shuffled independently per
   annotator from the seed. If the design is infeasible (more raters than annotators, or
   over capacity), the script stops with an error instead of reducing overlap.
   ```bash
   python annotation_backend/make_assignments.py --config study.toml --sample sample_with_candidates.csv --out-dir .
   ```

**Hand-drawn Atlas node samples (pilots).** This route replaces steps 2–4 when the study team supplies a
sample exported from the Atlas pipeline. The sample has columns `parent_url, summary, year, cc_url` and pairs
`node_N` / `combined_label_N`, where the numbering may have gaps. The study team confirmed the mapping on
2026-12-16:
- `node_0` / `combined_label_0` is the Atlas label shown in Q1;
- every non-empty pair, including `node_0`, is a Q2 candidate. The column order is kept only as a private rank,
  because step 5 reshuffles the display order;
- `parent_url` becomes the URL and `cc_url` the Common Crawl address;
- item IDs are `<prefix>-001`, `<prefix>-002`, … in row order;
- one constant stratum.

`--placeholder-weights` sets every inclusion probability and weight to 1. It is for pilots only: a hand-drawn
sample is not a probability sample, and the provenance file says so. Set `k` in the study file to the number
of pairs per row, then continue with step 5.
```bash
python annotation_backend/import_node_sample.py --input nodes.csv --output sample_with_candidates.csv \
  --provenance-out conversion_provenance.json --item-prefix p1 --placeholder-weights
```

---

## 5. Supabase configuration (production)

Do this **only after approval** (institutional data approval, region, retention). Order
matters.

1. **Project:** create it in the approved organisation and **region** (e.g. EU/UK as
   required). Record the region and plan in the data-management plan.
2. **Schema:** apply the migration with either
   - `supabase link --project-ref <ref> --workdir annotation_backend` then
     `supabase db push --workdir annotation_backend`, or
   - paste `supabase/migrations/20261208120000_annotation_schema.sql` into the SQL editor
     and run it once.

   Then check in the SQL editor:
   ```sql
   select has_table_privilege('authenticated','annotation.responses','select');      -- false
   select has_function_privilege('anon','public.annotation_get_task(text)','execute'); -- false
   select has_function_privilege('authenticated','public.annotation_get_task(text)','execute'); -- true
   ```
3. **Data API** (Project Settings → Data API): exposed schemas must stay `public` (and
   `graphql_public`). **Do not expose** `annotation` or `annotation_api`.
4. **Authentication settings:**
   - Sign In / Providers: disable *Allow new users to sign up*. Keep Email enabled with
     *Confirm email* on.
   - URL Configuration:
     - Site URL: `https://www.urbaneconomies.co.uk/annotation.html`.
     - Redirect URLs: `https://www.urbaneconomies.co.uk/annotation.html`.
     - For development only, add `http://127.0.0.1:4321/annotation.html` and remove it
       before launch.
   - Password security: minimum length **10** (the page asks for 10).
   - Emails → SMTP: configure an institutional SMTP sender before using `--mode invite`.
     The built-in mailer is heavily rate-limited and only for testing. Alternatively, use
     `--mode generate-link` and send links yourself.
   - Optionally adjust the Invite and Reset Password templates: wording, study contact.
     Keep `{{ .ConfirmationURL }}`, which works with the page's implicit flow.
5. **Keys** (Project Settings → API Keys):
   - The **publishable** key (`sb_publishable_…`) goes in the page config.
   - The **secret** key (`sb_secret_…`) goes only in `annotation_backend/.env` on the
     trusted machine. Never put it in `web/`, `docs/`, git, email or chat.
   - The DB connection string (session pooler, port 5432, from the *Connect* button) goes
     only in `.env`.
6. **Admin `.env`:** `cp annotation_backend/.env.example annotation_backend/.env` and
   fill it in (or export the variables). The scripts that change data
   (`provision_annotators`, `upload_samples`, `study_admin`) print the target host and ask
   for confirmation before touching a non-local database (`--yes` skips the prompt).
7. If you use a custom Supabase domain, add it to `connect-src` in the CSP of
   `web/annotation.html`.

---

## 6. Annotators, upload, monitoring, export

```bash
# Roster: private CSV `pseudonym,email` (pseudonyms must match the study file)
python annotation_backend/provision_annotators.py --roster roster.csv --mode generate-link --links-out links.csv
#   or --mode invite (Supabase sends the email; needs SMTP) | --mode link-existing
python annotation_backend/upload_samples.py --config study.toml --sample sample_with_candidates.csv \
  --assignments assignments.csv --sampling-report sampling_report.json \
  --candidates-provenance candidates_provenance.json --assignment-report assignment_report.json --dry-run
python annotation_backend/upload_samples.py ... --freeze      # same arguments; freezing is irreversible
python annotation_backend/study_admin.py status --study-id <id>
python annotation_backend/study_admin.py deactivate --pseudonym R03     # pause one annotator
python annotation_backend/study_admin.py close --study-id <id>          # stop accepting answers
python annotation_backend/study_admin.py purge --study-id <id> --confirm <id>   # end of retention only (section 9)
python annotation_backend/export_results.py --study-id <id>             # → <data dir>/exports/<id>-<UTC>/
```

- **Upload** writes the study as *draft*, validates it fully, and only then freezes it.
  `--replace-draft` replaces an unfrozen draft. A frozen study can never be changed: a
  new protocol needs a new `study_id`.
- **Pilot:** run a pilot as its own study id (e.g. `atlas-pilot-1`) with the production
  config and a few annotators, then review the export before the main study.
- **Page config:** the page shows one study at a time, set in `annotation-config.js`
  (`studyId`).
- **Links:** invite and recovery links send annotators to the page, which asks them to
  choose a password. After that they sign in with email and password. The "Forgot your
  password?" link sends a recovery email (needs SMTP).
- **Export** (`assignments.csv`) has one row per assignment, including incomplete ones:
  pseudonym, item id, year, stratum, π and weight, Atlas label id, candidate ids,
  displayed order, the Atlas label's display position, status, Q1, Q2 label or exception,
  server timestamps, protocol version and UI versions.
  - `candidates.csv` holds ranks and similarities for audit.
  - `summary.json` holds completion and missingness; descriptive rates by year with
    explicit denominators (Q2 exceptions excluded from the Atlas-chosen denominator and
    reported separately); item-aggregated weighted rates; and Fleiss' kappa for Q1 and
    Q2.
  - Item text (URL, CC record, summary) is exported only with `--with-item-text`, into a
    separate `items.csv`.
  - No emails or passwords are ever exported.
- **Analysis:** for publication, aggregate within items before weighting, report
  uncertainty and missingness, and treat Q2 as preference *conditional on the candidate
  set*, not as open-ended classification accuracy. Q1 may anchor Q2.

---

## 7. Building and publishing the page (GitHub Pages)

GitHub Pages serves `docs/` from `main` at `www.urbaneconomies.co.uk` (CNAME preserved).
Publishing requires your explicit go-ahead at every step.

1. Set the production values in `web/annotation/annotation-config.js`: `supabaseUrl`
   (`https://<ref>.supabase.co`), `supabasePublishableKey`, `studyId`, `contactEmail`.
   These are public by design. **Never** put a secret key there; the page refuses one.
2. Complete the placeholders in `web/annotation.html`: the privacy notice (controller,
   region, retention, rights, contact) and the instructions, if the team edits them.
3. Render. `quarto render` copies the page on any render. A full `cd web && quarto render`
   needs the R and data dependencies of the other pages. If those are not available,
   `cd web && quarto render talks.qmd` re-renders one page and still copies
   `annotation.html` and `annotation/` into `docs/`, which is what was done here.
4. Check:
   - `python -m pytest annotation_backend/tests/test_offline.py -q`, which confirms the
     `docs/` copies match `web/` and CNAME is intact;
   - `git status` and `git diff --stat docs/` show only the expected files;
   - optionally, preview with `python annotation_backend/devtools/fake_supabase.py --site-only ...`.
5. Commit and push (after approval):
   - `web/annotation.html`, `web/annotation/`, `web/_quarto.yml`;
   - `docs/annotation.html`, `docs/annotation/`;
   - `annotation_backend/`, `.gitignore`.

   Never commit `.env`, rosters, link CSVs, samples or exports; `.gitignore` covers the
   usual names.
6. After Pages updates:
   - open `https://www.urbaneconomies.co.uk/annotation.html` and check that it shows the
     sign-in form, no demo banner, and no requests to googletagmanager (browser devtools);
   - sign in with a test annotator in the pilot study.

To take the page offline, close the study (`study_admin.py close`), or set `studyId` to
`""` and redeploy, which makes the page show "not available".

---

## 8. Emulator and PGlite caveats; verified and untested

The local tests use **PGlite**, PostgreSQL 17.5 compiled to WebAssembly, served over the
wire protocol by `@electric-sql/pglite-socket` 0.1.6. On top of it runs
`devtools/fake_supabase.py`, a small **emulator** of the Supabase Auth and PostgREST
endpoints that the page and scripts use. Roles, `auth.uid()` and `auth.jwt()` are defined
exactly as in Supabase (`devtools/supabase_emulation.sql`).

**Caveats:**

- **PGlite runs one transaction at a time.** The concurrency test proves there are no
  duplicate or lost answers under simultaneous connections. It does **not** exercise true
  parallel row locking; run it on real PostgreSQL too.
- **All connections share one database session.** A session-level `SET` made through
  one connection applies to all the others, so test and admin code uses `SET LOCAL` and
  `set_config(..., true)`.
- **Its connection multiplexer is only safe for single-message statements.** All Python
  code therefore uses psycopg's `ClientCursor` (client-side binding, simple protocol),
  which is also pooler-friendly in production. Without it, parallel connections can
  receive each other's replies.
- **The emulator serialises its own database work.**
- **The emulator is not GoTrue or PostgREST.** Response bodies match closely enough for
  supabase-js 2.120.0, but rate limits, email delivery, MFA, the CAPTCHA option and
  session-revocation timing are not emulated. As in Supabase, access tokens stay valid
  until they expire.

| Verified locally (fictional data) | Not yet verified |
|---|---|
| Migration on PostgreSQL 17.5 (PGlite); grants and RLS; all RPC rules; triggers | `supabase start` and `supabase/config.toml` with the Supabase CLI (no Docker or Supabase CLI here) |
| Full admin pipeline; export compared with known answers | Invitation and recovery **emails** (SMTP, templates), Supabase rate limits |
| Page in Chrome 158: sign-in, Q1→Q2, resume, logout, failures and retries, expiry, keyboard, mobile, recovery link | True parallel locking on real PostgreSQL (`test_db.py::test_concurrent…`) |
| No third-party requests or GA; CSP enforced in tests; `docs/` render; CNAME intact | Other browsers (Firefox, Safari) and screen readers (only Chrome and keyboard tested) |
| | The live GitHub Pages deployment |

**Hosted smoke test (2026-12-16, fictional study `smoke-fictional-1`, Supabase London,
PostgreSQL 17.12).** Verified on the hosted project:
- migration applied through the SQL editor; read-only catalogue and API checks (46/46):
  privileges, RLS, triggers, exposed schemas, sign-ups off;
- all RPC and trigger rules, run as the annotator inside a rolled-back transaction (35/35);
- `provision_annotators.py --mode generate-link` with a real invite link, setting a
  password on the page, `upload_samples.py --dry-run` then `--freeze`, annotating four
  items in the browser (including exception answers), sign-out and sign-in;
- `export_results.py` output identical to the database rows; then `close`, `purge`
  and deleting the test account, leaving the project empty.

That test served a local copy of the page with a localhost redirect, using
`provision_annotators.py --allow-local-redirect`, which is for testing with your own
account only.

---

## 9. Data protection and retention

- Hosted Supabase stores summaries, URLs, CC addresses and labels. **Do not upload real
  data until institutional approval covers the provider, region, access and retention.**
  If hosted Supabase is not approved, a self-hosted Supabase in an approved environment
  is the closest alternative. The schema relies on Supabase's `auth` schema and roles,
  and the page relies on its Auth and PostgREST APIs.
- Who can see what:
  - Only project admins can read `annotation.*`, through the dashboard or a direct DB
    connection.
  - Annotators see only their own current item.
  - Emails stay in Supabase Auth.
- Keep `ATLAS_ANNOTATION_DATA_DIR`, rosters, link files and exports on approved storage.
  `private_data/`, `**/exports/`, `.env*` and `invite_links_*.csv` are gitignored.
- **Deletion at the end of retention.** The integrity triggers deliberately block
  deletes, so use the dedicated command after exporting and archiving as the plan requires:
  ```bash
  python annotation_backend/study_admin.py close --study-id <id>          # if still open
  python annotation_backend/study_admin.py purge --study-id <id> --confirm <id> --remove-unused-annotators
  ```
  It refuses open studies. It deletes the study's responses, assignments, candidates,
  observations, labels and the study row in one transaction. The integrity triggers are
  switched off only inside that transaction, so table-owner privileges are needed: the
  `postgres` role on Supabase, which owns tables created by the migration. Then delete
  the annotators' Auth accounts in the dashboard, or delete the whole project. This is
  tested locally; it has not been run on hosted Supabase.

---

## 10. Decisions for the research team (before launch)

The demo values in `examples/study_demo.toml` are placeholders only.

1. **Sample size, strata and weights:** `n_h` per year × stratum, the stratum definition,
   any rare-label oversampling, and the census rule when `n_h > N_h`.
2. **k** (demo: 5).
3. **Q2 exception options** (demo: "None of these labels fits the summary" and "The
   summary does not give enough information to choose", or none at all).
4. **Annotators and overlap:** how many annotators, raters per item (demo: 2), and a
   workload cap. Fleiss' kappa is reported because rater pairs vary. If two fixed raters
   are preferred, use Cohen's kappa with a design to match.
5. **Candidate order:** currently a uniformly random permutation per assignment. Decide
   whether to counterbalance the Atlas label's display position.
6. **Archived content (decided 2026-12-16):** annotators may open the URL. The
   instructions say that the website may look different today from how it looked in the
   collection year, and both questions still ask about the summary. Answers saved with
   page version `atlas-annotation-ui/1.1.0` or later were given under this
   instruction. Record it in the protocol.
7. **Embedding model and taxonomy snapshot** for candidate retrieval: these must be the
   Atlas production ones. They are recorded in the study file, never chosen here.
8. **Institutional approval** for hosted Supabase: provider, region, access, retention
   and deletion. Also the privacy notice text and the study contact address.
9. **Pilot** design and sign-off before production data collection.
