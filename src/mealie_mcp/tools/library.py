"""Whole-library reports: usage rollups, duplicate names, dead source links.

Everything here sweeps the recipe list rather than answering from a single
endpoint, because Mealie has no "how many recipes use this food" API. The
point is that the sweep happens once, server-side, instead of the model
issuing one search per name.
"""

from __future__ import annotations

import asyncio
import ipaddress
import re
import socket
from collections import Counter, defaultdict
from collections.abc import Callable
from functools import partial
from typing import Any

import httpcore
import httpx
from fastmcp import FastMCP
from fastmcp.exceptions import ToolError

from ..client import MAX_LIBRARY_RECIPES, MealieClient, map_concurrent

GetClient = Callable[[], MealieClient]

#: Resources library_stats can count usage for.
STATS_RESOURCES = ("tags", "categories", "tools", "foods", "units")
#: Where each of those lives on a recipe summary; foods and units are absent
#: from summaries and have to come out of the ingredient list instead.
SUMMARY_KEYS = {"tags": "tags", "categories": "recipeCategory", "tools": "tools"}

#: Default ceiling for check_recipe_links — every source URL is one outbound
#: request to somebody else's server.
MAX_LINK_CHECKS = 200
#: How many used items library_stats lists before it stops; the rest are a
#: count. Every row carries a UUID, and a 300-tag table is thousands of tokens.
TOP_USED = 50
LINK_TIMEOUT_SECONDS = 10.0
#: Redirect hops _probe follows itself, so every hop is checked.
MAX_REDIRECTS = 5
#: Reported instead of a status for a URL the probe refused to request.
BLOCKED = "BlockedAddress"
#: Statuses that mean "this host will not answer a probe", not "dead link".
UNVERIFIABLE_STATUSES = {401, 403, 405, 429, 501}


def normalize_name(name: str | None) -> str:
    """Fold a recipe name to its comparison key: lowercase, alphanumeric only.

    "Grandma's Chili!" and "grandma s chili" both become "grandma s chili",
    which is the point — imports from two sites rarely agree on punctuation.

    Args:
        name: A recipe name; None tolerated.

    Returns:
        The normalized key, possibly empty.
    """
    return re.sub(r"[^a-z0-9]+", " ", (name or "").casefold()).strip()


def register(mcp: FastMCP, get_client: GetClient, read_only: bool) -> None:
    @mcp.tool
    async def library_stats(
        resource: str,
        include_unused: bool = True,
        top: int = TOP_USED,
        max_recipes: int = MAX_LIBRARY_RECIPES,
    ) -> dict:
        """Count how many recipes use each tag, category, tool, food, or unit.

        One call instead of one search per name. This is what answers "which
        tags are unused", "what is my most-used food", and "is this safe to
        delete". Items come back sorted by recipe_count, highest first.

        A zero recipe_count only means unused when sweep_complete is true; a
        capped or partly failed sweep just did not see the item.

        At most top used and top unused items are listed — raise top for more,
        and read "used" and "unused" for how many there are in total. Pass
        include_unused=false to leave the unused ones out entirely.

        resource: tags, categories, tools, foods, or units.

        tags, categories, and tools are read straight off the recipe list — a
        handful of requests. foods and units are not in that payload, so they
        need one request per recipe; that sweep is slower and honors
        max_recipes. A recipe using the same food twice still counts once.
        On Mealie 3.30+ foods and tools use Mealie's own counts — no sweep.
        """
        if resource not in STATS_RESOURCES:
            raise ToolError(
                f"resource must be one of {', '.join(STATS_RESOURCES)} (got {resource!r})"
            )

        client = get_client()
        items = await client.taxonomy_items(resource)
        if not items:
            # all([]) is True, so without this the stats for an empty resource
            # look "already counted" and then fall through to a full sweep of
            # every recipe to count nothing.
            return {
                "resource": resource,
                "items": [],
                "count": 0,
                "used": 0,
                "unused": 0,
                "sweep_complete": True,
            }

        counts: Counter[str] = Counter()
        failed = 0
        recipes: list[dict] = []
        total = 0
        # Mealie 3.30 counts foods and tools itself, which beats a sweep.
        swept = not (items and all(isinstance(i.get("recipeCount"), int) for i in items))
        if not swept:
            counts.update({i["id"]: i["recipeCount"] for i in items if i.get("id")})
        elif resource in SUMMARY_KEYS:
            recipes, total = await client.all_recipes(max_recipes=max_recipes)
            key = SUMMARY_KEYS[resource]
            for recipe in recipes:
                counts.update({i["id"] for i in recipe.get(key) or [] if i.get("id")})
        else:
            recipes, total = await client.all_recipes(max_recipes=max_recipes)
            singular = resource[:-1]  # foods -> food, units -> unit
            slugs = [recipe["slug"] for recipe in recipes if recipe.get("slug")]
            for detail in await client.recipe_details(slugs):
                if detail is None:
                    failed += 1
                    continue
                counts.update(
                    {
                        entity["id"]
                        for item in detail.get("recipeIngredient") or []
                        if isinstance(entity := item.get(singular), dict) and entity.get("id")
                    }
                )

        known = {i["id"]: i.get("name") for i in items if i.get("id")}

        rows = [
            {"id": item_id, "name": name, "recipe_count": counts.get(item_id, 0)}
            for item_id, name in known.items()
        ]
        # A count against an id the taxonomy list didn't return means the two
        # views disagree; surfacing it beats dropping the usage silently.
        rows += [
            {"id": item_id, "name": None, "recipe_count": count}
            for item_id, count in counts.items()
            if item_id not in known
        ]
        rows.sort(key=lambda r: (-r["recipe_count"], (r["name"] or "").casefold()))
        used = [r for r in rows if r["recipe_count"]]
        unused = [r for r in rows if not r["recipe_count"]] if include_unused else []

        # The long tail of the used list is what nobody reads: "my most-used
        # food" is answered by the first few rows, and each row carries a UUID.
        # The unused list is the one people act on, so it gets its own budget
        # rather than sharing — but it is bounded too: 193 unused tags is
        # 15k characters, and nothing is deleted 193 at a time.
        shown = used[:top] + unused[:top]

        # A capped or partly failed sweep saw only some of the library, so a
        # zero count means "not seen here", not "safe to delete".
        complete = len(recipes) >= total and not failed
        result = {
            "resource": resource,
            "items": shown,
            "count": len(shown),
            "used": len(used),
            "unused": sum(1 for r in rows if not r["recipe_count"]),
            "sweep_complete": complete,
        }
        if swept:
            result["recipes_scanned"] = len(recipes)
        notes = []
        if len(used) > top:
            notes.append(f"showing the {top} most-used of {len(used)} — raise top for the rest")
        if len(unused) > top:
            notes.append(f"showing {top} of {len(unused)} unused — raise top for the rest")
        if len(recipes) < total:
            notes.append(
                f"scanned {len(recipes)} of {total} recipes — raise max_recipes for the rest"
            )
        if failed:
            notes.append(f"{failed} recipes could not be read; their ingredients are not counted")
        if not complete:
            notes.append(
                "the sweep was incomplete, so items with recipe_count 0 are unobserved "
                "rather than confirmed unused"
            )
        if notes:
            result["note"] = "; ".join(notes)
        return result

    @mcp.tool
    async def find_duplicate_recipes(max_recipes: int = MAX_LIBRARY_RECIPES) -> dict:
        """Group recipes whose names match once punctuation and case are ignored.

        Catches the same recipe imported twice from two sites. Names only —
        two genuinely different takes on "Pancakes" show up here too, so read
        the group before deleting anything.
        """
        recipes, total = await get_client().all_recipes(max_recipes=max_recipes)

        by_key: dict[str, list[dict]] = defaultdict(list)
        for recipe in recipes:
            key = normalize_name(recipe.get("name"))
            if key:
                by_key[key].append({"slug": recipe.get("slug"), "name": recipe.get("name")})

        groups: list[dict[str, Any]] = [
            {"name": key, "count": len(members), "recipes": members}
            for key, members in by_key.items()
            if len(members) > 1
        ]
        groups.sort(key=lambda g: (-g["count"], g["name"]))

        result = {
            "groups": groups,
            "count": len(groups),
            "duplicate_recipes": sum(g["count"] for g in groups),
            "recipes_scanned": len(recipes),
        }
        if len(recipes) < total:
            result["note"] = (
                f"scanned {len(recipes)} of {total} recipes — raise max_recipes for the rest"
            )
        return result

    @mcp.tool
    async def check_recipe_links(
        check_sources: bool = True,
        check_images: bool = True,
        max_recipes: int = MAX_LINK_CHECKS,
    ) -> dict:
        """Find recipes with a dead source URL or no image.

        Source URLs are probed with HEAD (a GET fallback for hosts that refuse
        HEAD), unauthenticated — your Mealie token is never sent to a third
        party. A host that answers 401/403/405/429/501 is reported as
        unverified, not broken, as is a URL that points at a private or
        loopback address, which is never requested at all.

        Images are not probed: Mealie downloads and stores them itself, so
        there is nothing to rot. What this reports instead is recipes that
        have no image at all — the ones a scrape left blank.
        """
        client = get_client()
        recipes, total = await client.all_recipes(max_recipes=max_recipes)

        missing_images = (
            [{"slug": r.get("slug"), "name": r.get("name")} for r in recipes if not r.get("image")]
            if check_images
            else []
        )

        broken: list[dict] = []
        unverified: list[dict] = []
        with_source = [r for r in recipes if r.get("orgURL")] if check_sources else []
        if with_source:
            # follow_redirects stays off: _probe walks the chain itself so a
            # redirect cannot land on an address the first hop was checked for.
            async with _link_client() as http:
                probes = await map_concurrent(
                    [partial(_probe, http, r["orgURL"]) for r in with_source]
                )
            for recipe, probe in zip(with_source, probes, strict=True):
                if isinstance(probe, BaseException):
                    probe = {"status": None, "error": type(probe).__name__}
                entry = {
                    "slug": recipe.get("slug"),
                    "name": recipe.get("name"),
                    "source_url": recipe["orgURL"],
                    **probe,
                }
                if probe["status"] in UNVERIFIABLE_STATUSES or probe.get("error") == BLOCKED:
                    unverified.append(entry)
                elif probe["status"] is None or probe["status"] >= 400:
                    broken.append(entry)

        result = {
            "sources_checked": len(with_source),
            "broken_sources": broken,
            "unverified_sources": unverified,
            "missing_images": missing_images,
            "recipes_scanned": len(recipes),
        }
        if len(recipes) < total:
            result["note"] = (
                f"scanned {len(recipes)} of {total} recipes — raise max_recipes for the rest"
            )
        return result


async def _lookup(host: str) -> list[tuple]:
    """Resolve a host once; kept separate so tests can supply addresses."""
    return await asyncio.get_running_loop().getaddrinfo(host, None, type=socket.SOCK_STREAM)


async def _resolve_global_addresses(host: str) -> list[str]:
    """Resolve a host to globally routable addresses, or fail closed.

    The list returned here is the only resolution used: the network backend
    connects to one of these strings, never to the hostname again. A DNS rebind
    between validation and connection therefore cannot redirect the request.

    Args:
        host: Hostname or address literal from the URL.

    Returns:
        The validated address strings, in resolution order.

    Raises:
        httpcore.ConnectError: If the host does not resolve, resolves to
            nothing, or resolves to any non-global address.
    """
    try:
        infos = await _lookup(host)
    except OSError as exc:
        raise httpcore.ConnectError(f"could not resolve {host!r}") from exc

    addresses: list[str] = []
    for info in infos:
        try:
            address = ipaddress.ip_address(info[4][0])
        except (IndexError, ValueError) as exc:
            raise httpcore.ConnectError(f"could not validate {host!r}") from exc
        if not address.is_global:
            raise httpcore.ConnectError(f"refusing {host!r}: {address} is not globally routable")
        addresses.append(str(address))
    if not addresses:
        raise httpcore.ConnectError(f"could not resolve {host!r}")
    return addresses


class _PinnedBackend(httpcore.AsyncNetworkBackend):
    """Connect only to addresses this process has already validated.

    httpcore asks its network backend to connect by hostname, and its default
    backend resolves that name again. That second resolution is the DNS
    rebinding window: a name can answer publicly during a pre-flight check and
    privately when the socket is opened. This backend closes the window by
    resolving once, validating every answer, and handing the inner backend an
    address rather than the name.
    """

    def __init__(self, inner: httpcore.AsyncNetworkBackend) -> None:
        self._inner = inner

    async def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: float | None = None,
        local_address: str | None = None,
        socket_options: Any = None,
    ) -> httpcore.AsyncNetworkStream:
        addresses = await _resolve_global_addresses(host)
        last_error: Exception | None = None
        for address in addresses:
            try:
                return await self._inner.connect_tcp(
                    address,
                    port,
                    timeout=timeout,
                    local_address=local_address,
                    socket_options=socket_options,
                )
            except (httpcore.ConnectError, httpcore.ConnectTimeout) as exc:
                last_error = exc
        raise last_error or httpcore.ConnectError(f"could not connect to {host!r}")

    async def connect_unix_socket(
        self,
        path: str,
        timeout: float | None = None,
        socket_options: Any = None,
    ) -> httpcore.AsyncNetworkStream:
        raise httpcore.ConnectError("unix sockets are not permitted for source links")

    async def sleep(self, seconds: float) -> None:
        await self._inner.sleep(seconds)


class _PinnedTransport(httpx.AsyncHTTPTransport):
    """httpx's normal transport with DNS pinned at the socket layer.

    Only the network backend changes, so TLS verification, SNI, the Host
    header, redirect handling, and every other httpx behavior stay the same.
    Environment proxies are ignored: a proxy would make the checked address
    describe the proxy rather than the destination.
    """

    def __init__(self) -> None:
        super().__init__(verify=True, trust_env=False)
        self._pool._network_backend = _PinnedBackend(self._pool._network_backend)


def _link_client() -> httpx.AsyncClient:
    """Build the credential-free, proxy-free, address-pinning probe client."""
    return httpx.AsyncClient(
        timeout=LINK_TIMEOUT_SECONDS,
        follow_redirects=False,
        trust_env=False,
        transport=_PinnedTransport(),
    )


async def _probe(http: httpx.AsyncClient, url: str) -> dict:
    """HEAD one URL, falling back to a streamed GET for hosts that refuse it.

    Redirects are followed here rather than by the client, because the URL
    comes from a recipe someone else may have written and every hop has to be
    checked before it is requested. The client itself pins each connection to
    the address that check resolved.
    """
    try:
        for _ in range(MAX_REDIRECTS + 1):
            if not await _routable(url):
                return {"status": None, "error": BLOCKED}
            response = await http.head(url)
            if response.status_code in UNVERIFIABLE_STATUSES:
                # Plenty of sites 403 a HEAD and serve the GET fine. Stream it
                # so the body is never downloaded.
                async with http.stream("GET", url) as streamed:
                    response = streamed
            location = response.headers.get("location") if response.is_redirect else None
            if not location:
                return {"status": response.status_code}
            url = str(httpx.URL(url).join(location))
        return {"status": None, "error": "TooManyRedirects"}
    except httpx.HTTPError as exc:
        return {"status": None, "error": type(exc).__name__}


async def _routable(url: str) -> bool:
    """Whether this URL may be requested: public http(s) address, nothing else.

    Without this, a recipe's source URL — or a redirect from it — points the
    MCP host at whatever loopback, private or link-local service it likes.

    Args:
        url: The URL about to be probed.

    Returns:
        True if every address the host resolves to is globally routable.
        False when the host does not resolve: an unresolvable destination is
        reported as unverified rather than probed speculatively.
    """
    parsed = httpx.URL(url)
    if parsed.scheme not in ("http", "https") or not parsed.host:
        return False
    try:
        await _resolve_global_addresses(parsed.host)
    except httpcore.ConnectError:
        return False
    return True
