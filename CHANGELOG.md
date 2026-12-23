# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Added

- **Python 3.14 and 3.15 are supported and tested in CI**, alongside 3.11-3.13.

### Removed

- **Mealie 2.x is no longer supported; the minimum is now 3.0.** The startup
  check refuses 2.x and older with a message to upgrade. Mealie 2.x receives no
  fixes, including the `orjson` security patch in 3.33.0, and two features
  (`import_recipe_from_images`, the `snack`/`drink`/`dessert` meal plan entry
  types) never worked on it. CI no longer runs the integration suite against
  2.8.0; it runs against 3.25.1 and 3.33.0.

### Changed

- The documentation site is now built with MkDocs (Material) instead of
  Jekyll, adds search, and publishes the developer docs (architecture,
  contributing, releasing, security) alongside the README, howto, and
  changelog. Existing `/howto` and `/changelog` addresses keep working.
- CI runs the integration suite against Mealie 3.33.0 instead of 3.30.0 as the
  newest stable release, and `scripts/integration.sh` defaults to 3.33.0.
  Mealie 3.31 no longer returns `cookTime`; `cook_time` already reads and
  writes `performTime`, so no tool changes. Mealie 3.33 replaces `orjson` to
  fix its security advisories; upgrading Mealie itself is recommended.

### Fixed

- `get_recipe` no longer exposes raw Mealie payloads through `full=true`; every
  recipe response now follows the curated, token-efficient shape.
- Taxonomy reads and creations now share one snapshot lock, preventing a stale
  concurrent lookup from overwriting a newly created tag or category in cache.
- Recipe IDs returned by Mealie are validated before they can enter a request
  path, matching the existing slug and user-ID path protections.
- `import_recipe_from_images` accepts at most ten files and 50 MiB total per
  call, preventing an accidental multipart import from exhausting memory.
- `MEALIE_URL` rejects embedded credentials, query strings, and fragments so
  secrets cannot be repeated in connection errors or logs.
- A plain date passed to `mark_recipe_made` is interpreted as local noon rather
  than UTC noon, preserving its calendar date in UTC+13 and UTC+14.
- `manage_taxonomy(items=[...])` is capped at 25 sequential writes per call,
  matching its documented batch size and bounding partial-write runs.
- `add_shopping_item` returns the existing row when Mealie merges an identical
  unchecked item into it (`updatedItems`), instead of raising `IndexError` for
  a write that succeeded. Batches now count merged rows too.
- `mark_recipe_made` treats a bare date as noon UTC, so "made on Jan 2" no
  longer records Jan 1 west of UTC, and treats a datetime with no zone as local
  time rather than UTC, matching the meal-plan tools.
- Image uploads and `import_recipe_from_images` refuse a symlinked path, so a
  file named `photo.png` cannot smuggle any other readable file into Mealie.
- `bulk_tag_recipes` accepts at most 2000 slugs per call, the same bound as a
  library sweep.
- Startup logs a warning when `MEALIE_URL` uses `http://` or
  `MEALIE_VERIFY_SSL=false`, since the API token then travels unprotected.
- A test now proves the link checker's DNS pinning is actually installed, so an
  httpx/httpcore internals change cannot silently disable it.
- A write that times out now says the write may already have gone through, so
  it cannot be mistaken for a safe failure and retried into a duplicate.
- `delete_recipe` resolves the recipe ID fresh before its bulk fallback,
  instead of using the five-minute slug cache, which could point at a
  different recipe after a rename and slug reuse.
- `manage_taxonomy` refuses a merge whose `item_id` and `merge_into` are the
  same, rather than passing it to Mealie.
- `suggest_recipes` keeps the foods Mealie knows when one name is unknown and
  adds a note, instead of failing the call; `limit` is capped at 100 like
  `search_recipes`.
- Concurrent tag or category resolution creates a missing name once instead of
  racing two POSTs.
- `library_stats` returns an empty result for a resource with no items instead
  of sweeping every recipe to count nothing.

## [0.5.0] - 2026-11-09

### Added

- Batch writes for planning a week in a few calls instead of dozens.
  `add_shopping_item` and `delete_shopping_item` take a list as well as a
  single value and send it as one request (Mealie's `create-bulk` and
  delete-many endpoints). `add_recipe_to_shopping_list` takes a list of slugs,
  resolves them all before writing, and adds every recipe in one request so
  Mealie merges matching ingredients. `add_meal_plan_entry` takes `items`, the
  same shape `manage_taxonomy` uses: per-entry dicts, results and errors
  reported separately, one bad entry does not stop the rest. Lists are capped
  at 100 items and 62 plan entries per call. Passing a single value behaves
  exactly as before. Contributed by @jw-dickson in #38 — thank you!
- Mealie 3.29 and 3.30 features. `search_recipes(max_total_minutes=…)` finds
  recipes done within that time, quickest first (3.29+).
  `add_meal_plan_entry` takes `end_date` for a "sometime this week" entry
  (3.30+) and `scale` for servings (3.29+); `update_meal_plan_entry` takes
  `scale`. `manage_taxonomy` merges tools and labels on 3.30+.
  `library_stats` for foods and tools uses Mealie 3.30's own recipe counts
  instead of reading every recipe.

### Fixed

- `get_cookbook_recipes` caps `limit` at 100 per page, like `search_recipes`;
  a large `limit` used to return a whole cookbook in one reply.
- `manage_taxonomy`'s description said merge works for foods and units only;
  it now says tools and labels merge too on Mealie 3.30+.
- Recipe slugs and IDs containing a literal `/` are now rejected as single
  path segments. `get_recipe(slug="timeline/events")` used to reach Mealie's
  unfiltered timeline endpoint; every interpolated identifier is now checked
  before the route is built, while static multi-segment API paths still work.
- `search_recipes(foods=[...])` keeps the foods Mealie knows when an any-of
  search also names an unknown food, and returns an empty result for an
  unknown required food without issuing an unfiltered recipe search. Food
  lookup failures such as a 401, timeout, or 5xx now surface as tool errors
  instead of successful empty results.
- `update_shopping_item(item=...)` clears the structured food and unit left by
  a recipe, so replacing "2 cup Onion" with "2 lemons" no longer renders
  "Onion 2 lemons". Checking an item still keeps its structured ingredient.
- `create_recipe` and `import_recipe_from_url` report the created slug when the
  follow-up read fails, so a caller can find the existing recipe instead of
  retrying the create and duplicating it.
- `bulk_tag_recipes` reports mutations that already completed — created
  taxonomy names and applied tag/category assignments — when a later
  resolution or write fails, instead of returning only a generic error.
- On Mealie 3.30, `get_recipe` lost `last_made`: Mealie moved it off the
  recipe. It is now read from the household's view of the recipe when the
  recipe no longer carries it.
- On Mealie 3.29+, `get_recipe` and `search_recipes` showed no prep, cook, or
  total time for recipes whose times Mealie had converted to durations. They
  now fall back to those durations.
- `get_meal_plan` and `get_todays_meals` showed no week-long entries on Mealie
  3.30, which hides them unless asked. `get_todays_meals` now asks for the
  host's date, the one it already echoed back, rather than Mealie's.
- A 403 read "authentication failed — check MEALIE_API_TOKEN", though the
  token worked and its user lacked a permission (on Mealie 3.30, *can
  organize* for units, tools, and labels). It now says that, with Mealie's
  own reason.
- `create_recipe` and `update_recipe` wrote `cook_time` to Mealie's legacy
  `cookTime` field, which Mealie's UI never showed and its next release drops.
  It now goes to `performTime`, the field Mealie labels "Cook Time", and
  `update_recipe` clears a stale stored duration when it writes a new time.

### Changed

- CI runs the integration suite against Mealie 3.30.0 as well as 2.8.0 and
  3.25.1, and `scripts/integration.sh` defaults to 3.30.0.
- Runs on fastmcp 4 and MCP Python SDK 2 (locked at fastmcp 4.1.6, mcp 2.3.0).
  Tool names, arguments, and responses are unchanged. The declared minimum is
  now `fastmcp>=4`, the only line that is tested.
- `add_recipe_to_shopping_list` uses `POST /shopping/lists/{id}/recipe`
  instead of `/recipe/{recipe_id}`, which Mealie marks deprecated. Both exist
  from 2.8.0 on.
- The release workflow wraps the changelog section in a generated install
  block and a changelog/diff/skill footer, so every release reads the same way
  without anyone writing the frame by hand. `docs/RELEASING.md` describes the
  shape and the one editorial step that cannot be generated.

### Security

- `check_recipe_links` pins each outbound connection to the globally routable
  address it validated, closing the DNS-rebinding window between the check and
  httpx's own resolution. Redirect hops and HEAD-to-GET fallbacks use the same
  pinned client, resolution failures fail closed, and environment proxies are
  ignored so a proxy cannot bypass the address restriction.
- Locked dependencies bumped past published advisories: authlib 1.9.1,
  certifi 2026.10.19, dnspython 2.9.2, filelock 4.2.1, joserfc 1.7.6,
  opentelemetry-api 1.45.1, pyjwt 2.15.0, virtualenv 21.14.13. fastmcp and
  mcp have since moved up a major version (see Changed).

## [0.4.0] - 2026-09-12

### Added

- Shopping lists: `list_shopping_lists`, `get_shopping_list`,
  `create_shopping_list`, `delete_shopping_list`, `add_shopping_item`,
  `update_shopping_item`, `delete_shopping_item`, and
  `add_recipe_to_shopping_list`, which pours a recipe's ingredients into a
  list through Mealie's own endpoint and takes a batch count.
- Cooking history: `mark_recipe_made` (defaults to now), `get_recipe_timeline`,
  `get_recipe_rating`, `rate_recipe` (rating 0-5, 0 removes it; the same call
  sets the favorite flag, which is how Mealie stores favorites),
  `get_recipe_comments`, `add_recipe_comment`, and `delete_recipe_comment`.
  `get_recipe` and `search_recipes` now report `last_made`.
- `update_meal_plan_entry`, so changing a planned meal no longer means deleting
  and recreating it. Entry types now include Mealie 3.x's `snack`, `drink`, and
  `dessert`.
- `duplicate_recipe`, through Mealie's own duplicate endpoint, optionally
  naming the copy.
- `import_recipe_from_images`, which hands local photos to Mealie's AI import.
  Needs an AI provider configured on the instance, and is Mealie 3.x only.
- `parse_ingredients(lines, parser=...)` selects Mealie's parser: `nlp`
  (default), `brute`, or `openai`.
- `MEALIE_MAX_CONCURRENCY` (default 4) caps how many requests reach Mealie at
  once. The cap is one semaphore per client, so concurrent tool calls share it
  instead of each getting their own fan-out budget.
- `AGENTS.md`, `CONTRIBUTING.md`, `docs/ARCHITECTURE.md`, and
  `docs/REPO_AUDIT.md`: AI operational context, one developer path, technical
  truth with a source-of-truth map, and the audit that produced them.
- `tests/test_docs.py` checks the facts the docs copy from the code — version
  pins, the README tool table and its counts, config variable names and
  defaults, the compatibility claim against the CI matrix, and internal links.
  `tests/test_version.py` merged into it.

### Changed

- Historical specs and the 2026-09-11 audit moved to `docs/archive/`, marked
  non-authoritative. `.env.example` gained the `MEALIE_MAX_CONCURRENCY` the
  README's config table already documented.
- The integration suite runs against the newest stable Mealie (3.25.1) by
  default, and CI runs it against 2.8.0 as well — the oldest release this
  server supports. `MEALIE_TEST_VERSION` picks the release for a local run.
- A Mealie refusal that nests its message one level inside `detail` — "AI
  services are not enabled", for one — now surfaces as that sentence rather
  than the serialized object.
- A request that times out now says Mealie is reachable but slow and points at
  `MEALIE_MAX_CONCURRENCY`, instead of reporting it as unreachable and sending
  people to check their URL ([#29](https://github.com/mgummich/mcp-mealie/issues/29)).

## [0.3.1] - 2026-08-12

### Fixed

- Deleting a food or unit that is still on a recipe or shopping list now
  answers with an error naming the way out. Mealie deletes the row directly,
  so a reference from anywhere still pointing at it comes back as a foreign
  key violation, and nothing in this server can repoint those rows. The raw
  "Mealie returned 409: ForeignKeyViolation" said nothing about that; the
  error now points at `merge` for the resources that support it. `docs/HOWTO.md`
  also now notes that `library_stats` counts recipe usage only, so a food it
  reports as unused may still be sitting on somebody's shopping list.
- The `update_recipe` docstring named the wrong field for the slug to use
  after a rename. "The result carries the new slug plus `renamed_from` — use
  that slug" pointed at `renamed_from`, its nearest antecedent, which is the
  old slug and a 404 from then on. It now says to use `slug`, the live one.

## [0.3.0] - 2026-08-10

### Added

- `delete_recipe` falls back to `POST /api/recipes/bulk-actions/delete` when
  the row-level delete answers 5xx, which is what a recipe whose rows Mealie's
  ORM cannot cascade does. The result says when the fallback ran. A 404 still
  fails as before, so a typo is never answered by a second attempt.
- `MealieError`, a `ToolError` subclass carrying the HTTP status, so a tool can
  branch on the status rather than on message text.
- A spec describing the server as built —
  `docs/superpowers/specs/2026-08-10-mealie-mcp-current-state.md`. Every tool
  with its endpoint, the caches, the write semantics, and which parts of
  Mealie's API this deliberately does not expose. The 2026-08-09 design
  document is marked superseded; it was a plan, and the code had moved.

### Fixed

- Taxonomy objects are trimmed to the keys a write accepts before they go into
  a recipe payload. Foods, units, tags, categories, and tools come off a read
  carrying `createdAt`, `updatedAt`, and `householdsWithIngredientFood`, which
  a write has no business echoing back — Mealie 3.22 tolerates them, but they
  have been reported as 500s elsewhere and Mealie hydrates the row from its own
  id regardless. The same trim applies to the existing tags a merge in
  `update_recipe` reads back.
- An ingredient line Mealie's parser could not resolve no longer keeps the
  parsed quantity. The whole source line becomes the note, so the amount was
  stored twice and rendered as "500 500 g flour".
- A 5xx now reports FastAPI's `detail` when the body carries one, instead of
  the raw first 200 characters of JSON.
- The howto said `manage_taxonomy(action="list")` pages at 200. It pages at 50,
  so anyone sizing a sweep off that number was out by a factor of four.
- The install note told readers to keep the `@v0.2.0` pin while every command
  around it used `v0.2.1`.

## [0.2.1] - 2026-08-10

### Changed

- Releases are cut as GitHub Releases with the wheel and sdist attached,
  instead of being published to PyPI. Installs read the tag directly, so the
  tag is the distribution; the publish step needed a PyPI account that does
  not exist and failed on 0.2.0 without uploading anything. `docs/RELEASING.md`
  records what putting it on an index would take.
- The release workflow reads its notes from the matching `CHANGELOG.md`
  section and fails when there is none, rather than publishing an empty
  release. Its three jobs collapse into one — they existed to hand artifacts
  between runners for the upload that is now gone.

### Fixed

- The install tag in `README.md` and `docs/HOWTO.md` is pinned to
  `__version__` by a test. Both files carry it since installs come from git,
  and a release that bumped the version without touching them left a command
  that looks current but installs the previous server.

## [0.2.0] - 2026-08-09

### Added

- `bulk_tag_recipes(slugs, tags, categories)` — adds tags and categories to
  many recipes through Mealie's bulk-action endpoints, creating names that do
  not exist yet. Adds only; removal stays with `update_recipe`.
- `upload_recipe_image(slug, path)` — sends a local image file as a recipe's
  image, including the `extension` form field Mealie's multipart handler
  requires. `set_recipe_image` still covers images already on the web.
- `library_stats(resource)` — usage rollup for tags, categories, tools, foods,
  or units in one call: every item with its recipe count, unused ones included.
  Mealie has no endpoint for this, so it sweeps the recipe list server-side
  instead of costing one search per name.
- `find_duplicate_recipes()` — groups recipes whose names match once case and
  punctuation are ignored.
- `check_recipe_links()` — probes source URLs from outside Mealie (never
  sending the API token to a third party) and lists recipes with no image.
- `update_cookbook(cookbook_id, ...)` — rename or re-filter a cookbook in
  place, instead of delete-and-recreate losing the id.
- `create_cookbook` and `update_cookbook` accept `tags`, `categories`, `tools`,
  and `require_all`, building the `queryFilterString` server-side with Mealie's
  stored name casing. `query_filter` remains for filters names can't express.
- `manage_taxonomy` accepts `items=[...]` to batch create, update, merge, or
  delete in a single call, reporting per-item failures rather than stopping at
  the first bad id.
- `search_recipes` accepts `fields` — the same projection `get_recipe` has,
  minus ingredients, instructions, and notes, which Mealie's search payload
  does not carry.
- `set_recipe_image(slug, url)` — set or repair a recipe's image from an
  image URL.
- `manage_taxonomy` gains `update` and `merge` actions. `update` patches onto
  the current row, so food descriptions, plural names, aliases, label
  assignments, unit abbreviations, and organizer renames are all reachable.
  `merge` uses Mealie's own `/api/foods/merge` and `/api/units/merge`, which
  repoint every recipe that used the duplicate.
- `manage_taxonomy` supports the `labels` resource (`/api/groups/labels`), so
  food labels can be created, renamed, and assigned.
- `update_recipe` accepts `notes`, `tools`, `rating`, and `replace_tools`.
- `get_recipe` returns `tools` in the default view.

### Removed

- The bundled skill (`skills/`). Its workflows moved to
  [mealie-skill](https://github.com/mgummich/mealie-skill), which already
  covers the same instance and now drives this server directly. Two skills for
  one server meant two descriptions in every prompt and two copies of the same
  guidance to keep in sync.

### Changed

- Tool results are sent once, as JSON text. MCP returns a tool's value both as
  a text block and as `structuredContent`, and both cross the wire; the
  duplicate is pure token cost for a client that reads the text. Output
  schemas — which said no more than "an object", and are what oblige the
  server to send the structured copy — go with it. A 300-tag
  `library_stats` went from roughly 12k tokens on the wire to 5k.
- `library_stats` takes `top` (default 50): used and unused items each get
  that many rows, and the reply reports how many there are in total. Every row
  carries a UUID, and neither the tail of the used list nor a 193-item unused
  list is what anybody reads — on a real instance the tags rollup went from
  20k to 8k characters.
- `manage_taxonomy` `list` returns 50 rows a page rather than 200. A food
  carries description, plural name, label, and aliases, so a full page was a
  12k-token reply; it is now 3k, and the pagination note already says how to
  ask for the rest.
- The foods and units rollups fetch each recipe body once per process instead
  of once per call. Mealie has no ingredient-usage endpoint, so those two
  reports sweep the whole library; asking for foods and then units paid for
  the same 262 requests twice. Any write drops the cache. Measured on a
  262-recipe instance: 12.3s cold, 2.5s warm.
- `search_recipes` caps `limit` at 100 rows a page. Mealie will return the
  whole library in one reply if asked, and the reply is the expensive part;
  the pagination note already says how to ask for the rest.
- Requests are logged at DEBUG as method, path, and status — set
  `MEALIE_LOG_LEVEL=DEBUG` to see them. The token is never logged.

### Fixed

- `manage_taxonomy` `list` silently truncated at 200 rows. It now takes a
  `page` argument and reports the total plus the next page to request.
- `update_recipe` reported `recipe 'x' not found` after successfully renaming
  one. Mealie derives the slug from the name, so the read-back used a slug
  that no longer existed. The update response is now read from the PATCH
  itself and carries the new slug, plus `renamed_from` so the caller can see
  the slug moved rather than infer it.
- `import_recipe_from_url` returned a recipe reading "Could not detect
  ingredients" as though the import had worked. Pages that render their recipe
  in the browser now come back with a note saying the scrape found nothing.
- A 500 from Mealie was always reported as "the server is unhealthy",
  discarding the response body. Whatever Mealie sent back is now included.
- A malformed item in a `manage_taxonomy` batch failed the whole call. Only
  `ToolError` was caught, so a `data` value that was not an object raised
  `TypeError` past the per-item handler and stranded the other writes. Such an
  item is now reported in `errors` like any other bad one.
- `create_recipe` and `import_recipe_from_url` sent a follow-up request to
  `/api/recipes/None` when Mealie's create response carried no slug, surfacing
  as a confusing 404. They now say the recipe exists but cannot be read back.
- `create_recipe` and `update_recipe` raised an internal error when Mealie's
  ingredient parser returned fewer results than lines sent. That mismatch is
  now a plain tool error, and nothing is written.
- The recipe-body cache is bounded. A whole-library sweep pinned every fetched
  recipe for the life of the process; past `MAX_CACHED_DETAILS` entries the
  cache is dropped instead of grown.
- Parsing ingredients no longer drops that cache. `POST /api/parser/ingredients`
  writes nothing, but counted as a write, so every `create_recipe` made the
  next foods or units rollup sweep the library again.
- Taxonomy snapshots are paged instead of read as one 1000-row request. Past
  that many foods, a name that already existed looked missing, and
  `resolve_taxonomy` created a duplicate of it; `library_stats` reported the
  same items as unnamed. Both now walk every page.
- `manage_taxonomy` no longer documents `create`, `update`, `merge`, and
  `delete` when the server is read-only, where all four are refused.
- `scripts/smoke.py` printed `null` for every tool and crashed on `--write`.
  It read `result.data`, which is empty since results stopped being sent
  twice; it now decodes the JSON text block like the tests do.

## [0.1.0] - 2026-08-09

### Added

- Initial release: 18 curated MCP tools over Mealie recipes, meal plans,
  cookbooks, and taxonomy.
- Read-only mode (`MEALIE_READ_ONLY`) that hides all write tools.
- Ingredient parsing, tag resolution by name, tag-preserving updates, and
  multi-day random meal planning built into the tools.
- Bundled agent skill at `skills/mealie/SKILL.md`.

[0.5.0]: https://github.com/mgummich/mcp-mealie/releases/tag/v0.5.0
[0.4.0]: https://github.com/mgummich/mcp-mealie/releases/tag/v0.4.0
[0.3.1]: https://github.com/mgummich/mcp-mealie/releases/tag/v0.3.1
[0.3.0]: https://github.com/mgummich/mcp-mealie/releases/tag/v0.3.0
[0.2.1]: https://github.com/mgummich/mcp-mealie/releases/tag/v0.2.1
[0.2.0]: https://github.com/mgummich/mcp-mealie/releases/tag/v0.2.0
[0.1.0]: https://github.com/mgummich/mcp-mealie/releases/tag/v0.1.0
