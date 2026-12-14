"""HTTP layer. Knows about Mealie; knows nothing about MCP tools."""

from __future__ import annotations

import asyncio
import logging
import re
import time
from collections.abc import Awaitable, Callable
from functools import partial
from typing import Any

import httpx
from fastmcp.exceptions import ToolError

log = logging.getLogger(__name__)

TIMEOUT_SECONDS = 15.0
GET_RETRIES = 2
RETRY_BACKOFF_SECONDS = 0.5

#: Page size and default ceiling for whole-library sweeps.
LIBRARY_PAGE_SIZE = 100
#: Page size for taxonomy sweeps. Bigger than the recipe page because the rows
#: are small; a typical library still comes back in one request.
TAXONOMY_PAGE_SIZE = 500
MAX_LIBRARY_RECIPES = 2000
#: How many per-recipe requests a sweep runs at once, and the task cap for
#: probing external source URLs in tools/library.py. Mealie itself is no
#: longer bounded here — that's the client's own semaphore below.
FANOUT = 8

#: Default cap on concurrent outbound Mealie requests, shared by one client
#: across every concurrent MCP tool call. Overridable via Config.max_concurrency.
DEFAULT_CONCURRENCY = 4

TAXONOMY_PATHS = {
    "foods": "/api/foods",
    "units": "/api/units",
    "labels": "/api/groups/labels",
    "tags": "/api/organizers/tags",
    "categories": "/api/organizers/categories",
    "tools": "/api/organizers/tools",
}

#: Resources with a server-side merge endpoint: its method and the body keys it
#: wants. Tools and labels gained theirs in Mealie 3.30.
MERGE_KEYS = {
    "foods": ("PUT", "fromFood", "toFood"),
    "units": ("PUT", "fromUnit", "toUnit"),
    "tools": ("POST", "fromId", "toId"),
    "labels": ("POST", "fromId", "toId"),
}

#: POSTs that change nothing, so they must not invalidate the recipe cache.
NON_MUTATING_POSTS = frozenset({"/api/parser/ingredients"})

#: How long cached recipe bodies and taxonomy snapshots stay usable. Writes
#: through this client invalidate what they touch, but an edit made in Mealie's
#: UI or by another client does not, so the caches also expire on their own.
CACHE_TTL_SECONDS = 300

#: Ceiling on cached recipe bodies. One sweep of a large library is ~20MB of
#: JSON; past this the cache is dropped rather than grown for the process
#: lifetime.
MAX_CACHED_DETAILS = MAX_LIBRARY_RECIPES


#: Slug and ID values are interpolated straight into request paths, so a value
#: carrying dot segments, an escape, or a query marker would send an
#: authenticated request to an endpoint the tool never meant to reach.
UNSAFE_PATH = re.compile(r"[?#\\]|(?:^|/)\.{1,2}(?:/|$)|%2e|%2f|%5c", re.IGNORECASE)

#: A single interpolated identifier. A literal slash is the important one
#: here: "/api/recipes/timeline/events" is a real route, so a slug of
#: "timeline/events" must be rejected before the path is assembled rather than
#: validated as a whole path afterwards.
UNSAFE_SEGMENT = re.compile(r"[/\\?#]|%2e|%2f|%5c|%3f|%23", re.IGNORECASE)


def check_segment(value: object, what: str = "identifier") -> str:
    """Reject an interpolated slug or id that is not exactly one path segment.

    Args:
        value: The slug, id, or other value about to be interpolated.
        what: How to describe it in the error, e.g. "recipe slug".

    Returns:
        The value as a string, unchanged.

    Raises:
        ToolError: If the value is empty, a dot segment, or carries a path or
            query separator.
    """
    text = str(value)
    if not text or text in (".", "..") or UNSAFE_SEGMENT.search(text):
        raise ToolError(f"refusing to use {text!r} as {what} — it must be a single path segment")
    return text


def check_path(path: str) -> None:
    """Reject a request path whose interpolated values escape their segment.

    Args:
        path: The API path about to be requested.

    Raises:
        ToolError: If the path could resolve somewhere other than intended.
    """
    if UNSAFE_PATH.search(path):
        raise ToolError(
            f"refusing to request {path!r} — slugs and ids must be a single path segment"
        )


class MealieError(ToolError):
    """A ToolError that remembers the HTTP status it came from.

    Tools that have a second way to reach the same outcome — deleting a recipe
    whose row-level DELETE 500s, say — need to tell "Mealie is broken" apart
    from "you asked for something that does not exist", and the message text is
    not something to branch on.
    """

    def __init__(self, message: str, status: int | None = None) -> None:
        super().__init__(message)
        self.status = status


class MealieClient:
    """Thin async wrapper over Mealie's REST API.

    Also owns a set of caches that expire together on CACHE_TTL_SECONDS:
    recipe slug -> UUID, taxonomy name -> object, fetched recipe bodies, and
    the authenticated user's UUID. They exist because meal planning and the
    library reports re-resolve the same handful of rows over and over.
    """

    def __init__(
        self,
        url: str,
        token: str,
        verify_ssl: bool = True,
        max_concurrency: int = DEFAULT_CONCURRENCY,
    ) -> None:
        """Set up the HTTP client; no request is made until the first call.

        Args:
            url: Base URL of the Mealie instance, no trailing slash.
            token: Long-lived Mealie API token, sent as a bearer token.
            verify_ssl: Verify TLS certificates. Disable only for
                self-signed homelab setups.
            max_concurrency: How many Mealie requests this client runs at
                once. One semaphore for the client's lifetime, so it caps
                total pressure on Mealie regardless of how many MCP tool
                calls are in flight concurrently.
        """
        self.url = url
        self._http = httpx.AsyncClient(
            base_url=url,
            headers={"Authorization": f"Bearer {token}", "Accept": "application/json"},
            verify=verify_ssl,
            timeout=TIMEOUT_SECONDS,
            follow_redirects=True,
        )
        self._request_slots = asyncio.Semaphore(max_concurrency)
        # Held around resolve_taxonomy's check-and-create loop: two concurrent
        # callers adding the same new tag would otherwise both miss the cache
        # and POST it, creating a duplicate or failing the second call.
        self._taxonomy_lock = asyncio.Lock()
        self._slug_ids: dict[str, str] = {}
        self._taxonomy: dict[str, dict[str, dict]] = {}
        self._details: dict[str, dict] = {}
        self._user_id: str | None = None
        self._cached_at = time.monotonic()

    async def aclose(self) -> None:
        """Close the underlying HTTP connection pool."""
        await self._http.aclose()

    # ------------------------------------------------------------------ HTTP

    async def request(
        self,
        method: str,
        path: str,
        *,
        params: dict | None = None,
        json: Any = None,
        files: dict | list[tuple[str, tuple[str, bytes]]] | None = None,
        data: dict | None = None,
        not_found: str | None = None,
    ) -> Any:
        """Issue a request and return the decoded response body.

        GETs are retried on transport errors and 5xx responses (up to
        GET_RETRIES times with linear backoff); writes never are, because
        Mealie has no idempotency key and a retried create would duplicate
        the recipe.

        Args:
            method: HTTP method, case-insensitive.
            path: API path relative to the base URL, e.g. "/api/recipes".
            params: Query parameters; None values are dropped.
            json: JSON-serializable request body.
            files: Multipart file parts, e.g. {"image": (name, bytes)}, or a
                list of ("field", (name, bytes)) tuples to repeat a field.
            data: Multipart form fields, sent alongside files.
            not_found: Message to raise on a 404, e.g. "recipe 'x' not found".

        Returns:
            Decoded JSON on success. None for 204 or an empty body. A bare
            string for the create endpoints that return a quoted slug.

        Raises:
            ToolError: On any HTTP error status or if Mealie is unreachable
                after retries.
        """
        check_path(path)
        method = method.upper()
        attempts = GET_RETRIES + 1 if method == "GET" else 1
        params = {k: v for k, v in (params or {}).items() if v is not None}

        for attempt in range(attempts):
            try:
                async with self._request_slots:
                    response = await self._http.request(
                        method, path, params=params, json=json, files=files, data=data
                    )
            except (httpx.TimeoutException, httpx.TransportError) as exc:
                # Only GETs get here more than once; writes are never retried
                # because Mealie has no idempotency key and a retried create
                # would duplicate the recipe.
                if attempt + 1 < attempts:
                    await asyncio.sleep(RETRY_BACKOFF_SECONDS * (attempt + 1))
                    continue
                raise ToolError(self._unreachable(exc, method)) from exc

            if response.status_code >= 500 and attempt + 1 < attempts:
                await asyncio.sleep(RETRY_BACKOFF_SECONDS * (attempt + 1))
                continue

            log.debug("%s %s -> %s", method, path, response.status_code)
            if method != "GET" and path not in NON_MUTATING_POSTS:
                # Any write can change ingredients, so the cached recipe
                # bodies are no longer trustworthy. Clearing on every write
                # is cheaper than reasoning about which path touched what.
                self._details.clear()
            return self._handle(response, not_found)

        raise AssertionError("unreachable: the last attempt always returns or raises")

    def _unreachable(self, exc: Exception, method: str) -> str:
        """Word a transport failure for whichever of the two causes it was.

        A timeout is not unreachability: Mealie is answering the socket but not
        the request, which is what an instance under more parallel load than
        its database pool can serve looks like from here. Saying "unreachable"
        there sends people to check their URL and their network.

        A non-GET can have landed before the connection failed — Mealie has no
        idempotency key — so the message must warn against a blind retry.
        """
        if isinstance(exc, httpx.TimeoutException):
            message = (
                f"Mealie did not answer within {TIMEOUT_SECONDS:g}s at {self.url} — it is "
                "reachable but slow, which is what an overloaded instance does. Lower "
                "MEALIE_MAX_CONCURRENCY if several tools are running at once."
            )
        else:
            message = f"Mealie unreachable at {self.url}: {exc}"
        if method != "GET":
            message += " The write may already have gone through — check before retrying."
        return message

    def _handle(self, response: httpx.Response, not_found: str | None) -> Any:
        status = response.status_code

        if status == 401:
            raise MealieError("authentication failed — check MEALIE_API_TOKEN", status)
        if status == 403:
            # The token works; its user lacks a permission, e.g. Mealie 3.30's
            # can_organize for units, tools, and labels.
            raise MealieError(
                f"Mealie refused: {_error_detail(response)} — the user behind "
                "MEALIE_API_TOKEN lacks the permission; an admin can grant it in "
                "Mealie's user settings",
                status,
            )
        if status == 404:
            raise MealieError(not_found or "not found", status)
        if status == 422:
            raise MealieError(f"Mealie rejected the request: {_error_detail(response)}", status)
        if status >= 500:
            # Mealie logs the Pydantic error server-side and often puts nothing
            # in the body, but when it does — a FastAPI `detail` or bare text —
            # that is the only clue the caller gets.
            detail = _error_detail(response)
            suffix = f": {detail}" if detail else " — the server is unhealthy"
            raise MealieError(f"Mealie returned {status}{suffix}", status)
        if status >= 400:
            raise MealieError(f"Mealie returned {status}: {_error_detail(response)}", status)

        if status == 204 or not response.content:
            return None
        try:
            return response.json()
        except ValueError:
            # Several create endpoints return a bare slug as a quoted string,
            # but a plain-text body is possible too.
            return response.text.strip().strip('"')

    # --------------------------------------------------------------- caches

    def _expire_caches(self) -> None:
        """Drop every cache once the TTL is up.

        Nothing here notices an edit made outside this client, so without an
        expiry a long-lived server reports stale ingredients and taxonomy
        until it restarts.
        """
        now = time.monotonic()
        if now - self._cached_at > CACHE_TTL_SECONDS:
            self._slug_ids.clear()
            self._taxonomy.clear()
            self._details.clear()
            self._user_id = None
            self._cached_at = now

    async def recipe_id(self, slug: str) -> str:
        """Resolve a recipe slug to its UUID, caching the result.

        Args:
            slug: Recipe slug as shown by search_recipes.

        Returns:
            The recipe's UUID.

        Raises:
            ToolError: If no recipe has that slug.
        """
        slug = check_segment(slug, "recipe slug")
        self._expire_caches()
        if slug not in self._slug_ids:
            recipe = await self.request(
                "GET", f"/api/recipes/{slug}", not_found=f"recipe {slug!r} not found"
            )
            self._slug_ids[slug] = check_segment(recipe["id"], "recipe id")
        return self._slug_ids[slug]

    async def user_id(self) -> str:
        """Resolve the authenticated user's UUID, caching it like the rest.

        Returns:
            The current user's UUID.
        """
        self._expire_caches()
        if self._user_id is None:
            me = await self.request("GET", "/api/users/self")
            self._user_id = me["id"]
        return self._user_id

    async def resolve_taxonomy(
        self, resource: str, names: list[str], *, create_missing: bool = True
    ) -> tuple[list[dict], list[str]]:
        """Map plain names to Mealie taxonomy objects.

        Mealie's RecipeTag/RecipeCategory require both name and slug, so a
        bare ["Vegan"] cannot be written through. Matching is case-insensitive
        against a cached snapshot of the resource.

        Args:
            resource: Key into TAXONOMY_PATHS ("tags", "categories", ...).
            names: Plain names to resolve, e.g. ["Vegan", "Quick"].
            create_missing: Create names that don't exist yet instead of
                raising.

        Returns:
            A tuple of (resolved objects, names that had to be created), the
            latter so tools can report what was new. Objects carry only the
            keys a write accepts — the read payload's createdAt, updatedAt and
            householdsWithIngredientFood 500 the ORM when echoed back.

        Raises:
            ToolError: If a name does not exist and create_missing is False.
        """
        if not names:
            return [], []

        path = TAXONOMY_PATHS[resource]
        async with self._taxonomy_lock:
            await self._load_taxonomy(resource)
            known = self._taxonomy[resource]

            resolved: list[dict] = []
            created: list[str] = []
            for name in names:
                key = name.casefold()
                if key not in known:
                    if not create_missing:
                        raise ToolError(f"{resource[:-1]} {name!r} does not exist")
                    known[key] = await self.request("POST", path, json={"name": name})
                    created.append(name)
                resolved.append(writable(known[key]))
            return resolved, created

    async def taxonomy_lookup(
        self, resource: str, names: list[str]
    ) -> tuple[list[dict], list[str]]:
        """Resolve the names Mealie knows, returning unknown names separately.

        Search filters use this rather than ``resolve_taxonomy(create_missing=
        False)``: one unknown alternative in an any-of search must not discard
        the matches Mealie does know, and it must not turn an operational
        failure into an empty result.

        Args:
            resource: Key into TAXONOMY_PATHS ("tags", "categories", ...).
            names: Plain names, matched case-insensitively.

        Returns:
            A tuple of (resolved objects, names Mealie does not have). Objects
            are trimmed the way a write payload wants them.

        Raises:
            ToolError: If the taxonomy snapshot cannot be read.
        """
        if not names:
            return [], []
        known = await self._taxonomy_snapshot(resource)
        resolved: list[dict] = []
        missing: list[str] = []
        for name in names:
            item = known.get(name.casefold())
            if item is None:
                missing.append(name)
            else:
                resolved.append(writable(item))
        return resolved, missing

    async def taxonomy_names(self, resource: str, names: list[str]) -> list[str]:
        """Map names to their canonical casing as stored in Mealie.

        Cookbook filter strings match on name, and Mealie's parser is
        case-sensitive there, so "vegan" has to become "Vegan" before it goes
        into a filter. Unknown names pass through untouched — filtering on one
        is not an error, it just matches nothing.

        Args:
            resource: Key into TAXONOMY_PATHS ("tags", "categories", ...).
            names: Plain names, matched case-insensitively.

        Returns:
            One name per input name, in order.
        """
        if not names:
            return []
        known = await self._taxonomy_snapshot(resource)
        return [item["name"] if (item := known.get(n.casefold())) else n for n in names]

    async def taxonomy_slugs(self, resource: str, names: list[str]) -> list[str]:
        """Map names to slugs for filtering.

        Filtering by a tag that does not exist should return no recipes, not
        raise — so this never creates and never errors; unknown names are
        slugified optimistically instead.

        Args:
            resource: Key into TAXONOMY_PATHS ("tags", "categories", ...).
            names: Plain names, matched case-insensitively.

        Returns:
            One slug per input name, in order.
        """
        if not names:
            return []
        known = await self._taxonomy_snapshot(resource)
        return [
            item["slug"] if (item := known.get(name.casefold())) else slugify(name)
            for name in names
        ]

    async def taxonomy_items(self, resource: str) -> list[dict]:
        """Page through every item of a taxonomy resource.

        Asking for one huge page instead would truncate silently, and a name
        missing from the snapshot is not a lookup miss — resolve_taxonomy
        would create a second copy of a food that already exists.

        Args:
            resource: Key into TAXONOMY_PATHS ("tags", "categories", ...).

        Returns:
            Every item Mealie holds for that resource.
        """
        path = TAXONOMY_PATHS[resource]
        items: list[dict] = []
        page = 1
        while True:
            result = await self.request(
                "GET", path, params={"page": page, "perPage": TAXONOMY_PAGE_SIZE}
            )
            batch = (result or {}).get("items") or []
            items.extend(batch)
            total = (result or {}).get("total")
            if len(batch) < TAXONOMY_PAGE_SIZE or (isinstance(total, int) and len(items) >= total):
                break
            page += 1
        return items

    async def _load_taxonomy(self, resource: str) -> None:
        self._expire_caches()
        if resource not in self._taxonomy:
            self._taxonomy[resource] = {
                item["name"].casefold(): item
                for item in await self.taxonomy_items(resource)
                if item.get("name")
            }

    async def _taxonomy_snapshot(self, resource: str) -> dict[str, dict]:
        """Load one taxonomy once while creations use the same cache lock."""
        async with self._taxonomy_lock:
            await self._load_taxonomy(resource)
            return dict(self._taxonomy[resource])

    # ---------------------------------------------------------- library sweep

    async def all_recipes(
        self, *, max_recipes: int = MAX_LIBRARY_RECIPES
    ) -> tuple[list[dict], int]:
        """Page through the whole recipe list.

        These are summaries: name, slug, tags, categories, tools, rating,
        orgURL, image. Ingredients and instructions are not in this payload —
        anything that needs them has to fetch each recipe.

        Args:
            max_recipes: Stop after this many, so a huge library cannot hang
                a single tool call.

        Returns:
            A tuple of (summaries, the total Mealie reports). The two differ
            when the cap cut the sweep short.
        """
        items: list[dict] = []
        total = 0
        page = 1
        while len(items) < max_recipes:
            result = await self.request(
                "GET", "/api/recipes", params={"page": page, "perPage": LIBRARY_PAGE_SIZE}
            )
            batch = result.get("items") or []
            items.extend(batch)
            reported = result.get("total")
            total = reported if isinstance(reported, int) else len(items)
            if len(batch) < LIBRARY_PAGE_SIZE or len(items) >= total:
                break
            page += 1
        return items[:max_recipes], max(total, len(items))

    async def recipe_details(self, slugs: list[str]) -> list[dict | None]:
        """Fetch full recipe bodies for slugs, reusing ones already fetched.

        The sweep is the expensive part of any ingredient-level report: one
        request per recipe, and a library-wide run takes seconds. Foods and
        units are two such reports over the same bodies, so the second one
        should cost nothing. Any write clears the cache, as does growing it
        past MAX_CACHED_DETAILS.

        Args:
            slugs: Recipe slugs, in the order the caller wants results.

        Returns:
            One entry per slug: the recipe body, or None if it could not be
            read.
        """
        self._expire_caches()
        unique = list(dict.fromkeys(check_segment(slug, "recipe slug") for slug in slugs))
        # ponytail: drop the whole cache rather than evict one by one; the
        # caller is a sweep, and a half-populated cache re-fetches anyway.
        if len(self._details) + len(unique) > MAX_CACHED_DETAILS:
            self._details.clear()

        missing = [slug for slug in unique if slug not in self._details]
        if missing:
            fetched = await map_concurrent(
                [partial(self.request, "GET", f"/api/recipes/{slug}") for slug in missing]
            )
            for slug, result in zip(missing, fetched, strict=True):
                if isinstance(result, dict):
                    self._details[slug] = result
        return [self._details.get(slug) for slug in slugs]

    def forget_recipe(self, slug: str) -> None:
        """Drop a cached slug -> UUID entry after a rename or delete.

        Args:
            slug: The slug that no longer resolves.
        """
        self._slug_ids.pop(slug, None)
        self._details.pop(slug, None)

    def forget_taxonomy(self, resource: str) -> None:
        """Drop the cached snapshot for a resource after an external change.

        Args:
            resource: Key into TAXONOMY_PATHS ("tags", "categories", ...).
        """
        self._taxonomy.pop(resource, None)


async def map_concurrent(
    factories: list[Callable[[], Awaitable[Any]]], limit: int = FANOUT
) -> list:
    """Run coroutine factories with a concurrency cap, keeping input order.

    Args:
        factories: Zero-argument callables returning a coroutine. Factories,
            not coroutines, so nothing starts before its slot is free.
        limit: How many run at once.

    Returns:
        One entry per factory: its result, or the exception it raised.
    """
    semaphore = asyncio.Semaphore(limit)

    async def run(factory: Callable[[], Awaitable[Any]]) -> Any:
        async with semaphore:
            return await factory()

    return await asyncio.gather(*(run(f) for f in factories), return_exceptions=True)


#: Keys a taxonomy object may carry into a write. Everything else Mealie
#: returns on a read — createdAt, updatedAt, householdsWithIngredientFood,
#: extras — is metadata its ORM refuses to be handed back, as a 500 rather
#: than a readable validation error.
WRITABLE_TAXONOMY_KEYS = ("id", "name", "slug", "groupId")


def writable(item: dict) -> dict:
    """Trim a taxonomy object down to what a write payload may carry.

    Args:
        item: A tag, category, tool, food, or unit as Mealie returned it.

    Returns:
        The same object with read-only metadata dropped.
    """
    return {key: item[key] for key in WRITABLE_TAXONOMY_KEYS if item.get(key) is not None}


def slugify(name: str) -> str:
    """Approximate Mealie's slug format: lowercase, hyphen-separated ASCII.

    Args:
        name: Human-readable name, e.g. "Comfort Food".

    Returns:
        The slugified form, e.g. "comfort-food".
    """
    return re.sub(r"[^a-z0-9]+", "-", name.casefold()).strip("-")


def _error_detail(response: httpx.Response) -> str:
    """Trim FastAPI's error payload down to the failing fields.

    Used for 5xx as well as 422: Mealie serializes the Pydantic error into
    `detail` on some paths, and that text names the offending field, where the
    raw body is JSON noise.
    """
    try:
        body = response.json()
        detail = body.get("detail") if isinstance(body, dict) else None
    except ValueError:
        return response.text[:200].strip()

    if not detail:
        return response.text[:200].strip()
    if isinstance(detail, str):
        return detail[:200]
    if isinstance(detail, dict) and detail.get("message"):
        # Mealie's own refusals — "AI services are not enabled" and friends —
        # nest the human-readable line one level down.
        return str(detail["message"])[:200]
    if isinstance(detail, list):
        parts = []
        for item in detail[:5]:
            if isinstance(item, dict):
                field = ".".join(str(p) for p in item.get("loc", [])[1:])
                parts.append(f"{field}: {item.get('msg', '')}".strip(": "))
        if parts:
            return "; ".join(parts)
    return str(detail)[:200]
