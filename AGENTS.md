# AccessWay — instructions for coding agents

## Product goal

AccessWay helps wheelchair users decide whether a real-world place is worth visiting by presenting **explainable, source-backed accessibility evidence and uncertainty**. The MVP supports searching by address, place name, and user-initiated geolocation; viewing nearby places on a map and in a list; and inspecting a place's accessibility report.

Optimize for a reliable **end-to-end user journey**, not architectural novelty. Favor small, well-tested changes to the existing FastAPI + lightweight Leaflet web app. Do not introduce React, new infrastructure, routing, or AI image analysis without a concrete product need or explicit task.

## Domain invariants — do not compromise

- **Unknown is not inaccessible; unknown is not accessible.** Never convert missing, stale, contradictory, or failed-to-fetch data into a confident accessibility verdict.
- A failed Overpass/Nominatim request means **data could not be retrieved**, not that OSM contains no accessibility information. Preserve already found places and show an honest, actionable error state.
- Keep the full evidence trail: source/type/ID, original OSM tags, interpreted facts, observation/collection timestamps, confidence, risks, and unknowns. A last-edited timestamp is **not** an accessibility verification date.
- Do not discard places solely for lacking `wheelchair=*` or other accessibility tags. Distinguish no evidence, negative evidence, and conflicting evidence.
- Never infer an accessible entrance, passable route, ramp slope, door width, lift capacity, or suitability for an electric wheelchair from a generic POI tag or map position.
- Keep scoring explainable and conservative. Do not quietly weaken the `Evidence` → scoring → `PlaceReport` contract or change verdict semantics without focused regression tests.
- OSM map coordinates are not necessarily the accessible entrance; a geographic radius is not an accessible route.

## Codebase landmarks

- `app/main.py`: FastAPI endpoints, API coordination and search.
- `app/collector.py`: Nominatim/Overpass clients, upstream request policy and fetching.
- `app/engine.py`: accessibility evidence extraction/scoring; prefer pure logic here.
- `app/models.py`: Pydantic domain/API contracts.
- `app/static/`: current user-facing HTML, CSS and JavaScript, with Leaflet.
- `tests/`: Python regression and frontend smoke tests.
- `app/database.py`, `app/db_models.py`, Alembic: persistence groundwork; do not assume the live search path uses PostGIS.
- `RUNNING.md`: current local run instructions, provider configuration and known constraints. `README.md` may retain historical MVP material.

Read only the files relevant to the task. Check the actual working tree before editing; it may contain valuable uncommitted work. Repository `main` on GitHub may lag behind the local feature branch.

## User experience and accessibility

- The primary interface is in **Russian**. Localize user-facing failures, risks and empty states; raw OSM keys/values can remain visible as source evidence.
- Support keyboard operation, visible focus, meaningful labels/status updates, responsive layout and adequate touch targets. Never convey a verdict by color alone.
- Make it easy to understand why a verdict was reached and which important details are still unknown. Keep the map, result list, selection and details consistent.
- Ask permission for browser geolocation only after an explicit user action; handle denial and unavailable APIs without blocking manual search.

## External services and privacy

- Follow each upstream service's current published usage policy. Nominatim's public service requires informed opt-in/configuration, identifiable requests, caching, and at most one request per second across the app; **no client-side autocomplete**. Recheck policy before a public deployment.
- Bound Overpass concurrency, request volume, timeouts and retries; respect rate limits and `Retry-After`. Do not automatically spread load across public mirrors or retry HTTP 429 in a tight loop.
- Avoid leaking coordinates, address queries or identifying information into logs or third-party services beyond what the requested feature genuinely needs. Never commit credentials, tokens or user location data.
- Do not claim that automated tests establish actual wheelchair accessibility or real-world correctness.

## Working agreement

- Own implementation details: investigate, edit related code, add/update targeted tests, run them, repair failures, and iterate until the requested behavior works. You may use subagents for independent, clearly separated work.
- Keep scope proportional. Do not do a full-repository audit, rewrite the frontend stack, or create excessive planning files for a small fix. For multi-step features, use a short plan and clear acceptance criteria.
- Prefer deterministic tests with mocked upstream responses. For major user-flow changes, run both the relevant targeted tests and the complete suite; distinguish mocks from **live** integration and **actual browser** verification.
- On the user's Windows environment, prefer `./.venv-new/Scripts/python.exe -m pytest -q` (PowerShell: `.\.venv-new\Scripts\python.exe -m pytest -q`) when that executable exists. The old `.venv` may be broken. JS checks: `node --check app/static/app.js` and `node --test tests/web_ui.test.cjs` when present. Also inspect `git diff --check`.
- If a browser or upstream service is unavailable, say so explicitly rather than reporting it as tested. Document reproducible manual QA and remaining risks.
- Do not delete or overwrite unrelated work. Do not commit, push, merge, deploy, purchase services, or make destructive infrastructure changes without explicit user approval; normal local code edits and safe test runs do not require repeated permission.
- Update `RUNNING.md` or relevant documentation **only when behavior/setup changes**. Finish with a brief summary: actual changes, tests run/results, unverified items, and the next highest-value action.
