# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## What this is

A personal job-search tool: pulls vacancies from hh.ru and SuperJob, scores them against
a user's career base via YandexGPT, and generates ATS-friendly tailored resumes/cover
letters. Flask web UI + CLI, driven by cron for daily automation. See README.md for the
full user-facing feature list and deployment guide.

## Commands

```bash
python3 -m venv .venv && source .venv/bin/activate   # Windows: .venv\Scripts\activate
pip install -r requirements.txt

cp config.example.yaml config.yaml
cp .env.example .env
cp career_base.example.md career_base.md
# then fill in .env (HH_CLIENT_ID/SECRET, SUPERJOB_SECRET_KEY, YANDEX_API_KEY, WEBAPP_*)
# and career_base.md with real data before anything will run
```

CLI entry point is `src/main.py`, invoked as `python -m src.main <command>`:

- `fetch` — pull new vacancies from enabled sources into SQLite (dedup by id)
- `score` — score unscored vacancies via YandexGPT
- `digest` — build/save the daily markdown digest + AI comment-of-the-day
- `tailor <vacancy_id>` — generate resume_notes.md/resume_full.md/resume.docx/cover_letter.txt
- `mark <vacancy_id> <status>` — manually set status (interested/skip/applied/new)
- `check-liked` — re-check archived/removed status for vacancies decided "fit"
- `backup` — SQLite `.backup()` snapshot, retention count read from the `settings` table
- `dictionaries` — dump HH areas/professional_roles/dictionaries to `out/` for config lookup
- `serve` — run the Flask web app (`src/webapp.py`)

There is no test suite and no lint/format tooling configured in this repo — don't invent
`pytest`/`ruff`/etc. commands.

## Architecture

### Multi-source normalization (the key abstraction)

`src/hh_client.py` and `src/superjob_client.py` are independent API clients, but
`superjob_client.normalize()` reshapes every SuperJob API response into the *same* dict
shape HH's raw API returns (`name`, `employer.name`, `area.name`, `salary.{from,to,currency}`,
`address.metro.station_name`, `key_skills`, `description`, etc.). Because of this, every
downstream consumer — `scorer.vacancy_to_text()`/`get_metro()`, `tailor.py`, `docx_export.py`,
`storage.upsert_vacancy()` — operates on one shape and has zero source-specific branching.

`src/sources.py` is the dispatch layer built on top of that: `get_full_vacancy()` and
`get_vacancy_status()` pick the right client based on a vacancy row's `source` column
(`"hh"` or `"superjob"`), and `parse_vacancy_url()` extracts `(source, native_id)` from a
pasted hh.ru/superjob.ru URL for the "vacancy by link" tool. SuperJob's own numeric IDs are
stored with an `sj` prefix (`superjob_client.prefixed_id`/`native_id`) so they can never
collide with HH's numeric IDs in the same SQLite `id TEXT PRIMARY KEY` column.

When adding a third source, follow this same pattern: a client + `normalize()` function
that produces the HH-shaped dict, then wire it into `sources.py`'s dispatch functions.

### Config vs. secrets split

`config.yaml` never holds secret values directly — it holds the *name* of an env var
(e.g. `hh: {client_id_env: "HH_CLIENT_ID"}`), and `src/main.py` has one resolver per
service (`get_hh_config`, `get_superjob_config`, `get_yandex_config`) that reads the actual
value from `os.environ` and raises a clear `SystemExit` if it's missing. `get_superjob_config`
returns `None` if the `superjob` section is absent from config — that source is fully
optional. Follow this resolver pattern for any new external credential; don't read
`os.environ` ad hoc at call sites.

### Runtime settings vs. config.yaml

Anything the web UI lets the user change at runtime (backup retention count, collection
pause, per-source enable/disable, auto-reject score threshold, career base text) is stored
in the SQLite `settings` key-value table (`storage.get_setting`/`set_setting`), *not*
written back into `config.yaml`. This is deliberate — rewriting YAML programmatically would
destroy the user's comments/formatting. `config.yaml` is edited by hand only.

### Decision state machine

A vacancy's `decision` column (`NULL` / `"fit"` / `"not_fit"`) is the single source of
truth for where it appears in the UI: `NULL` → "Разбор" (triage queue, the goal is to empty
it), `"fit"` → "Подходит", `"not_fit"` → "Архив" (`storage.list_scored`/`count_scored`,
gated through the shared `_scored_where()` helper so list/count/pagination never disagree).
The legacy `status` and `liked` columns are kept in sync as derived fields for
backward-compat with `check-liked`/digest logic — don't treat them as independent state.

Vacancies added via the "score by URL" tool get `origin='manual_url'` instead of the
default `'search'`, but as of 2026-08-19 this is purely an informational label — it no
longer filters anything. `score_url_submit` runs the same stop-word-check → score →
auto-reject-threshold path as `cmd_score`, so a URL-scored vacancy lands in the same
Разбор/Подходит/Архив queues as any fetched one. Resume/cover-letter generation is no
longer automatic on scoring-by-URL either — it only happens via the normal `vacancy_tailor`
button on the card, same as everywhere else.

As of 2026-09-01, `score_url_submit` **always** re-scores on every submission, even if the
vacancy already exists and already has a score (previously it only scored `if row["score"]
is None`, which silently redisplayed a stale score/decision on resubmission — confusing when
e.g. a stop-word had since been removed from settings but an old rejection under it stuck
around). Same protective decision-transition rule as `vacancy_reassess`: a fresh (never
decided) vacancy gets full auto-triage same as `cmd_score`; an already-decided one only ever
gets auto-*promoted* out of `not_fit` on an improved score, never auto-demoted into `not_fit`
out from under a human's own `fit`/unsorted call.

### Web app auth

`src/webapp.py` uses a signed Flask session (cookie), not HTTP Basic Auth — login state is
`session["logged_in"]`, checked in a global `before_request` that exempts only the `login`
endpoint. `app.secret_key` comes from `WEBAPP_SECRET_KEY` in `.env` and is required at
startup (no default — `serve` refuses to start without it).

### Scoring → tailoring pipeline

`scorer.score_vacancy()` asks YandexGPT for one JSON blob (fit_score, track, red_flags,
recommend, ats_keywords) — `_extract_json()` strips accidental markdown fences.
`tailor.tailor_for_vacancy()` asks for three sections (`resume_notes`/`resume_full`/
`cover_letter`) separated by `---`, but the model frequently ignores that and uses markdown
or bold headings instead — `_split_sections()` has regex fallbacks for both, so if you see
"не удалось выделить" in generated output, that's the parser falling through all fallbacks,
not a scoring bug. `docx_export.build_resume_docx()` converts the resulting markdown into a
single-column, table-free Word doc specifically so ATS parsers don't choke on it.

### Correction feedback loop

`storage.disagreements()` finds vacancies where the user's `decision` disagreed with the
model's `recommend`; `scorer.build_corrections_note()` formats those as a few-shot block
prepended to future scoring prompts. This is why re-scoring behavior can change over time
without any prompt edits — check `disagreements()` before assuming the prompt itself needs
tuning.
