"""Client tests: auth, error mapping, retry policy, and the caches."""

from __future__ import annotations

import asyncio

import httpx
import pytest
import respx
from fastmcp.exceptions import ToolError

from mealie_mcp import client as client_module
from mealie_mcp.client import MealieClient, MealieError, check_segment, slugify

BASE = "https://mealie.test"


@pytest.fixture
async def client():
    c = MealieClient(BASE, "secret-token")
    yield c
    await c.aclose()


@respx.mock
async def test_sends_the_bearer_token(client):
    route = respx.get(f"{BASE}/api/recipes").mock(return_value=httpx.Response(200, json={}))

    await client.request("GET", "/api/recipes")

    assert route.calls.last.request.headers["Authorization"] == "Bearer secret-token"


@respx.mock
async def test_drops_none_params_so_they_are_not_sent_as_the_string_none(client):
    route = respx.get(f"{BASE}/api/recipes").mock(return_value=httpx.Response(200, json={}))

    await client.request("GET", "/api/recipes", params={"search": None, "page": 1})

    assert "search" not in route.calls.last.request.url.params
    assert route.calls.last.request.url.params["page"] == "1"


@respx.mock
async def test_401_names_the_token_variable(client):
    respx.get(f"{BASE}/api/recipes").mock(return_value=httpx.Response(401))

    with pytest.raises(ToolError, match="MEALIE_API_TOKEN"):
        await client.request("GET", "/api/recipes")


@respx.mock
async def test_403_blames_a_permission_not_the_token(client):
    # A working token whose user lacks e.g. can_organize; "check the token"
    # would send people after the wrong thing.
    respx.post(f"{BASE}/api/units").mock(
        return_value=httpx.Response(
            403,
            json={
                "detail": {
                    "message": "You do not have permission to perform this action",
                    "error": True,
                }
            },
        )
    )

    with pytest.raises(ToolError) as caught:
        await client.request("POST", "/api/units", json={"name": "pinch"})

    assert "You do not have permission" in str(caught.value)
    assert "lacks the permission" in str(caught.value)
    assert "authentication failed" not in str(caught.value)


@respx.mock
async def test_404_uses_the_caller_supplied_message(client):
    respx.get(f"{BASE}/api/recipes/nope").mock(return_value=httpx.Response(404))

    with pytest.raises(ToolError, match="recipe 'nope' not found"):
        await client.request("GET", "/api/recipes/nope", not_found="recipe 'nope' not found")


@respx.mock
async def test_422_is_trimmed_to_the_failing_fields(client):
    respx.post(f"{BASE}/api/recipes").mock(
        return_value=httpx.Response(
            422,
            json={
                "detail": [
                    {"loc": ["body", "name"], "msg": "field required", "type": "missing"},
                    {"loc": ["body", "slug"], "msg": "too short", "type": "value_error"},
                ]
            },
        )
    )

    with pytest.raises(ToolError) as caught:
        await client.request("POST", "/api/recipes", json={})

    message = str(caught.value)
    assert "name: field required" in message
    assert "slug: too short" in message
    assert "traceback" not in message.lower()


@respx.mock
async def test_transport_failure_names_the_instance(client):
    respx.get(f"{BASE}/api/recipes").mock(side_effect=httpx.ConnectError("refused"))

    with pytest.raises(ToolError, match=f"Mealie unreachable at {BASE}"):
        await client.request("GET", "/api/recipes")


@respx.mock
async def test_a_timeout_says_overloaded_rather_than_unreachable(client):
    # An instance serving more parallel work than its database pool allows is
    # reachable but silent, and "unreachable" sends people to check their URL.
    respx.get(f"{BASE}/api/recipes").mock(side_effect=httpx.ReadTimeout("slow"))

    with pytest.raises(ToolError, match="did not answer within") as caught:
        await client.request("GET", "/api/recipes")

    assert "MEALIE_MAX_CONCURRENCY" in str(caught.value)
    assert "unreachable" not in str(caught.value)


@respx.mock
async def test_a_write_timeout_warns_that_the_write_may_have_landed(client):
    route = respx.post(f"{BASE}/api/recipes").mock(side_effect=httpx.ReadTimeout("slow"))

    with pytest.raises(ToolError, match="may already have gone through") as caught:
        await client.request("POST", "/api/recipes", json={"name": "Stew"})

    # Writes stay unretried; the warning is what prevents a caller's own retry.
    assert route.call_count == 1
    assert "check before retrying" in str(caught.value)


@respx.mock
async def test_get_retries_then_succeeds(client):
    route = respx.get(f"{BASE}/api/recipes").mock(
        side_effect=[httpx.ConnectError("boom"), httpx.Response(200, json={"items": []})]
    )

    assert await client.request("GET", "/api/recipes") == {"items": []}
    assert route.call_count == 2


@respx.mock
async def test_get_retries_a_500(client):
    route = respx.get(f"{BASE}/api/recipes").mock(
        side_effect=[httpx.Response(502), httpx.Response(200, json={"ok": True})]
    )

    assert await client.request("GET", "/api/recipes") == {"ok": True}
    assert route.call_count == 2


@respx.mock
async def test_a_refusal_reports_the_message_mealie_nests_in_detail(client):
    respx.post(f"{BASE}/api/recipes/create/ai").mock(
        return_value=httpx.Response(
            400, json={"detail": {"message": "AI services are not enabled", "error": True}}
        )
    )

    with pytest.raises(MealieError, match=r"^Mealie returned 400: AI services are not enabled$"):
        await client.request("POST", "/api/recipes/create/ai")


@respx.mock
async def test_a_500_reports_the_fastapi_detail_and_its_status(client):
    respx.post(f"{BASE}/api/recipes").mock(
        return_value=httpx.Response(
            500, json={"detail": "1 validation error for IngredientFood: createdAt"}
        )
    )

    with pytest.raises(MealieError, match="createdAt") as raised:
        await client.request("POST", "/api/recipes", json={"name": "x"})

    assert raised.value.status == 500


@respx.mock
async def test_a_500_with_no_body_still_says_the_server_is_unhealthy(client):
    respx.post(f"{BASE}/api/recipes").mock(return_value=httpx.Response(500))

    with pytest.raises(ToolError, match="unhealthy"):
        await client.request("POST", "/api/recipes", json={"name": "x"})


@respx.mock
async def test_writes_are_never_retried(client):
    # No idempotency key exists, so a retried create would duplicate the recipe.
    route = respx.post(f"{BASE}/api/recipes").mock(side_effect=httpx.ConnectError("boom"))

    with pytest.raises(ToolError):
        await client.request("POST", "/api/recipes", json={"name": "x"})

    assert route.call_count == 1


@respx.mock
async def test_bare_slug_response_is_returned_as_a_string(client):
    respx.post(f"{BASE}/api/recipes").mock(return_value=httpx.Response(201, text='"roast-chicken"'))

    assert await client.request("POST", "/api/recipes", json={"name": "x"}) == "roast-chicken"


@respx.mock
async def test_204_returns_none(client):
    respx.delete(f"{BASE}/api/recipes/x").mock(return_value=httpx.Response(204))

    assert await client.request("DELETE", "/api/recipes/x") is None


@respx.mock
async def test_recipe_id_is_fetched_once_then_cached(client):
    route = respx.get(f"{BASE}/api/recipes/roast").mock(
        return_value=httpx.Response(200, json={"id": "uuid-1", "slug": "roast"})
    )

    assert await client.recipe_id("roast") == "uuid-1"
    assert await client.recipe_id("roast") == "uuid-1"
    assert route.call_count == 1


@respx.mock
async def test_recipe_id_rejects_a_server_value_that_is_not_one_segment(client):
    respx.get(f"{BASE}/api/recipes/roast").mock(
        return_value=httpx.Response(200, json={"id": "timeline/events", "slug": "roast"})
    )

    with pytest.raises(ToolError, match=r"recipe id.*single path segment"):
        await client.recipe_id("roast")


@respx.mock
async def test_user_id_is_fetched_once_then_cached(client):
    route = respx.get(f"{BASE}/api/users/self").mock(
        return_value=httpx.Response(200, json={"id": "u1", "username": "mo"})
    )

    assert await client.user_id() == "u1"
    assert await client.user_id() == "u1"
    assert route.call_count == 1


@respx.mock
async def test_taxonomy_resolves_existing_names_case_insensitively(client):
    respx.get(f"{BASE}/api/organizers/tags").mock(
        return_value=httpx.Response(
            200, json={"items": [{"id": "t1", "name": "Vegan", "slug": "vegan"}]}
        )
    )

    resolved, created = await client.resolve_taxonomy("tags", ["vegan"])

    assert resolved == [{"id": "t1", "name": "Vegan", "slug": "vegan"}]
    assert created == []


@respx.mock
async def test_taxonomy_creates_missing_names_and_reports_them(client):
    respx.get(f"{BASE}/api/organizers/tags").mock(
        return_value=httpx.Response(200, json={"items": []})
    )
    create = respx.post(f"{BASE}/api/organizers/tags").mock(
        return_value=httpx.Response(201, json={"id": "t2", "name": "Quick", "slug": "quick"})
    )

    resolved, created = await client.resolve_taxonomy("tags", ["Quick"])

    assert created == ["Quick"]
    assert resolved[0]["slug"] == "quick"
    assert create.call_count == 1

    # Second call is served from cache, not created again.
    _, created_again = await client.resolve_taxonomy("tags", ["Quick"])
    assert created_again == []
    assert create.call_count == 1


@respx.mock
async def test_concurrent_taxonomy_resolution_creates_a_missing_name_once(client):
    respx.get(f"{BASE}/api/organizers/tags").mock(
        return_value=httpx.Response(200, json={"items": []})
    )
    create = respx.post(f"{BASE}/api/organizers/tags").mock(
        return_value=httpx.Response(
            201, json={"id": "t2", "name": "Weeknight", "slug": "weeknight"}
        )
    )

    first, second = await asyncio.gather(
        client.resolve_taxonomy("tags", ["Weeknight"]),
        client.resolve_taxonomy("tags", ["Weeknight"]),
    )

    assert create.call_count == 1
    assert sum(len(created) for _, created in (first, second)) == 1
    assert first[0][0]["slug"] == second[0][0]["slug"] == "weeknight"


@respx.mock
async def test_taxonomy_lookup_shares_the_snapshot_lock_with_creation(client, monkeypatch):
    loads = 0
    first_load_started = asyncio.Event()
    release_loads = asyncio.Event()

    async def blocked_items(resource):
        nonlocal loads
        loads += 1
        first_load_started.set()
        await release_loads.wait()
        return []

    monkeypatch.setattr(client, "taxonomy_items", blocked_items)
    create = respx.post(f"{BASE}/api/organizers/tags").mock(
        return_value=httpx.Response(
            201, json={"id": "t2", "name": "Weeknight", "slug": "weeknight"}
        )
    )

    resolve = asyncio.create_task(client.resolve_taxonomy("tags", ["Weeknight"]))
    await first_load_started.wait()
    lookup = asyncio.create_task(client.taxonomy_lookup("tags", ["Weeknight"]))
    await asyncio.sleep(0)
    release_loads.set()
    await asyncio.gather(resolve, lookup)

    assert loads == 1
    assert create.call_count == 1


@respx.mock
async def test_taxonomy_drops_read_only_metadata_from_resolved_objects(client):
    # Echoing createdAt/householdsWithIngredientFood back into a write is a 500
    # from Mealie's ORM, not a validation error anyone can read.
    respx.get(f"{BASE}/api/foods").mock(
        return_value=httpx.Response(
            200,
            json={
                "items": [
                    {
                        "id": "f1",
                        "name": "Flour",
                        "createdAt": "2024-01-01T00:00:00",
                        "updatedAt": "2024-01-02T00:00:00",
                        "householdsWithIngredientFood": [],
                    }
                ]
            },
        )
    )

    resolved, _ = await client.resolve_taxonomy("foods", ["flour"], create_missing=False)

    assert resolved == [{"id": "f1", "name": "Flour"}]


@respx.mock
async def test_taxonomy_refuses_to_create_when_told_not_to(client):
    respx.get(f"{BASE}/api/foods").mock(return_value=httpx.Response(200, json={"items": []}))

    with pytest.raises(ToolError, match="food 'Truffle' does not exist"):
        await client.resolve_taxonomy("foods", ["Truffle"], create_missing=False)


@respx.mock
async def test_unknown_filter_names_slugify_instead_of_raising(client):
    # Filtering by a tag that does not exist should return nothing, not error.
    respx.get(f"{BASE}/api/organizers/tags").mock(
        return_value=httpx.Response(200, json={"items": []})
    )

    assert await client.taxonomy_slugs("tags", ["Slow Cooker"]) == ["slow-cooker"]


@respx.mock
async def test_recipe_details_fetches_each_slug_once(client):
    route = respx.get(f"{BASE}/api/recipes/stew").mock(
        return_value=httpx.Response(200, json={"slug": "stew"})
    )
    respx.get(f"{BASE}/api/recipes/soup").mock(return_value=httpx.Response(404))

    first = await client.recipe_details(["stew", "soup", "stew"])
    second = await client.recipe_details(["stew"])

    assert first == [{"slug": "stew"}, None, {"slug": "stew"}]
    assert second == [{"slug": "stew"}]
    assert route.call_count == 1


@respx.mock
async def test_a_write_invalidates_cached_recipe_details(client):
    route = respx.get(f"{BASE}/api/recipes/stew").mock(
        return_value=httpx.Response(200, json={"slug": "stew"})
    )
    respx.patch(f"{BASE}/api/recipes/stew").mock(return_value=httpx.Response(200, json={}))

    await client.recipe_details(["stew"])
    await client.request("PATCH", "/api/recipes/stew", json={"name": "Stew"})
    await client.recipe_details(["stew"])

    assert route.call_count == 2


@respx.mock
async def test_parsing_ingredients_does_not_invalidate_cached_recipe_details(client):
    # The parser is a POST that changes nothing; dropping the sweep cache for
    # it would make every create_recipe re-fetch the whole library.
    route = respx.get(f"{BASE}/api/recipes/stew").mock(
        return_value=httpx.Response(200, json={"slug": "stew"})
    )
    respx.post(f"{BASE}/api/parser/ingredients").mock(return_value=httpx.Response(200, json=[]))

    await client.recipe_details(["stew"])
    await client.request("POST", "/api/parser/ingredients", json={"ingredients": []})
    await client.recipe_details(["stew"])

    assert route.call_count == 1


@respx.mock
async def test_recipe_details_cache_is_bounded(client, monkeypatch):
    monkeypatch.setattr(client_module, "MAX_CACHED_DETAILS", 2)
    routes = {
        slug: respx.get(f"{BASE}/api/recipes/{slug}").mock(
            return_value=httpx.Response(200, json={"slug": slug})
        )
        for slug in ("a", "b", "c")
    }

    await client.recipe_details(["a", "b"])
    await client.recipe_details(["c"])  # would be the third entry — cache drops
    await client.recipe_details(["a"])

    assert routes["a"].call_count == 2


@respx.mock
async def test_max_concurrency_caps_in_flight_mealie_requests():
    # A sweep (recipe_details) and a handful of plain requests running at the
    # same time must still share one cap — a per-call semaphore would let
    # each fan-out multiply pressure on Mealie instead of bounding it.
    in_flight = 0
    peak = 0

    async def handler(request: httpx.Request) -> httpx.Response:
        nonlocal in_flight, peak
        in_flight += 1
        peak = max(peak, in_flight)
        await asyncio.sleep(0.01)
        in_flight -= 1
        return httpx.Response(200, json={"slug": request.url.path.rsplit("/", 1)[-1]})

    respx.get(url__regex=rf"{BASE}/api/recipes/.*").mock(side_effect=handler)

    limited = MealieClient(BASE, "secret-token", max_concurrency=2)
    try:
        await asyncio.gather(
            limited.request("GET", "/api/recipes/r1"),
            limited.request("GET", "/api/recipes/r2"),
            limited.request("GET", "/api/recipes/r3"),
            limited.recipe_details(["s1", "s2", "s3", "s4"]),
        )
    finally:
        await limited.aclose()

    assert peak <= 2


@pytest.mark.parametrize(
    ("name", "expected"),
    [("Slow Cooker", "slow-cooker"), ("30-Minute!", "30-minute"), ("Café", "caf")],
)
def test_slugify(name, expected):
    assert slugify(name) == expected


@respx.mock
async def test_taxonomy_pages_past_the_first_response(client, monkeypatch):
    # A resource bigger than one page must not resolve as "missing", or
    # resolve_taxonomy would create a second copy of a food that exists.
    monkeypatch.setattr(client_module, "TAXONOMY_PAGE_SIZE", 2)
    pages = {
        1: {"items": [{"id": "f1", "name": "Apple"}, {"id": "f2", "name": "Butter"}], "total": 3},
        2: {"items": [{"id": "f3", "name": "Chicken"}], "total": 3},
    }
    route = respx.get(f"{BASE}/api/foods").mock(
        side_effect=lambda request: httpx.Response(200, json=pages[int(request.url.params["page"])])
    )

    resolved, created = await client.resolve_taxonomy("foods", ["chicken"], create_missing=False)

    assert route.call_count == 2
    assert resolved == [{"id": "f3", "name": "Chicken"}]
    assert created == []


@respx.mock
async def test_cached_recipe_details_expire_so_outside_edits_show_up(client, monkeypatch):
    monkeypatch.setattr(client_module, "CACHE_TTL_SECONDS", 0)
    route = respx.get(f"{BASE}/api/recipes/stew").mock(
        return_value=httpx.Response(200, json={"slug": "stew"})
    )

    await client.recipe_details(["stew"])
    await client.recipe_details(["stew"])

    assert route.call_count == 2


@respx.mock
async def test_refuses_a_path_that_escapes_its_segment(client):
    route = respx.get(f"{BASE}/api/users/self").mock(return_value=httpx.Response(200, json={}))

    for path in ("/api/recipes/../users/self", "/api/recipes/x?full=1", "/api/recipes/a%2fb"):
        with pytest.raises(ToolError, match="single path segment"):
            await client.request("GET", path)

    assert route.call_count == 0


@pytest.mark.parametrize(
    "value",
    ["timeline/events", "a\\b", "a?b", "a#b", "a%2fb", "a%2eb", "a%3fb", "a%23b", ".", "..", ""],
)
def test_check_segment_rejects_anything_but_one_path_segment(value):
    with pytest.raises(ToolError, match="single path segment"):
        check_segment(value, "recipe slug")


def test_check_segment_accepts_a_normal_slug():
    assert check_segment("roast-chicken", "recipe slug") == "roast-chicken"


@respx.mock
async def test_recipe_id_refuses_a_literal_slash_before_requesting(client):
    route = respx.get(f"{BASE}/api/recipes/timeline/events")

    with pytest.raises(ToolError, match="single path segment"):
        await client.recipe_id("timeline/events")

    assert not route.called


@respx.mock
async def test_recipe_details_refuses_a_literal_slash_before_requesting(client):
    route = respx.get(f"{BASE}/api/recipes/timeline/events")

    with pytest.raises(ToolError, match="single path segment"):
        await client.recipe_details(["timeline/events"])

    assert not route.called


@respx.mock
async def test_a_static_multi_segment_route_is_still_allowed(client):
    route = respx.get(f"{BASE}/api/recipes/roast/comments").mock(
        return_value=httpx.Response(200, json=[])
    )

    assert await client.request("GET", "/api/recipes/roast/comments") == []
    assert route.called


@respx.mock
async def test_taxonomy_lookup_partitions_known_and_missing_names(client):
    respx.get(f"{BASE}/api/foods").mock(
        return_value=httpx.Response(200, json={"items": [{"id": "f1", "name": "Onion"}]})
    )

    resolved, missing = await client.taxonomy_lookup("foods", ["onion", "Truffle"])

    assert resolved == [{"id": "f1", "name": "Onion"}]
    assert missing == ["Truffle"]


@respx.mock
async def test_taxonomy_lookup_does_not_swallow_operational_failures(client):
    respx.get(f"{BASE}/api/foods").mock(return_value=httpx.Response(401))

    with pytest.raises(MealieError, match="MEALIE_API_TOKEN"):
        await client.taxonomy_lookup("foods", ["Onion"])
