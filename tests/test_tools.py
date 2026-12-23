"""Tool registration, the read-only guard, and the payload builders."""

from __future__ import annotations

import json
import os
import socket
import time
from datetime import date
from datetime import time as datetime_time

import httpcore
import httpx
import pytest
import respx
from conftest import data
from fastmcp import Client
from fastmcp.exceptions import ToolError

from mealie_mcp.config import Config
from mealie_mcp.server import build_server, probe
from mealie_mcp.tools import feedback, library, recipes
from mealie_mcp.tools.recipes import _instruction_payload, _normalize_ingredient

BASE = "https://mealie.test"

READ_TOOLS = {
    "search_recipes",
    "get_recipe",
    "suggest_recipes",
    "get_meal_plan",
    "get_todays_meals",
    "list_cookbooks",
    "get_cookbook_recipes",
    "list_shopping_lists",
    "get_shopping_list",
    "parse_ingredients",
    "manage_taxonomy",
    "library_stats",
    "find_duplicate_recipes",
    "check_recipe_links",
    "get_recipe_timeline",
    "get_recipe_rating",
    "get_recipe_comments",
}
WRITE_TOOLS = {
    "create_recipe",
    "update_recipe",
    "set_recipe_image",
    "upload_recipe_image",
    "bulk_tag_recipes",
    "delete_recipe",
    "import_recipe_from_url",
    "duplicate_recipe",
    "import_recipe_from_images",
    "add_meal_plan_entry",
    "update_meal_plan_entry",
    "delete_meal_plan_entry",
    "random_meal_plan",
    "create_cookbook",
    "update_cookbook",
    "delete_cookbook",
    "create_shopping_list",
    "add_shopping_item",
    "update_shopping_item",
    "delete_shopping_item",
    "add_recipe_to_shopping_list",
    "delete_shopping_list",
    "mark_recipe_made",
    "rate_recipe",
    "add_recipe_comment",
    "delete_recipe_comment",
}


def config(**extra) -> Config:
    return Config(url=BASE, token="tok", **extra)


async def tool_names(cfg: Config) -> set[str]:
    async with Client(build_server(cfg)) as client:
        return {tool.name for tool in await client.list_tools()}


async def test_every_tool_is_registered():
    assert await tool_names(config()) == READ_TOOLS | WRITE_TOOLS


async def test_read_only_mode_hides_writes():
    names = await tool_names(config(read_only=True))

    assert names == READ_TOOLS
    assert not names & WRITE_TOOLS


async def test_every_tool_has_a_description():
    async with Client(build_server(config())) as client:
        for tool in await client.list_tools():
            assert tool.description, f"{tool.name} has no description"


async def test_cookbook_filter_examples_reach_the_model():
    # Without worked examples models invent invalid filter syntax.
    async with Client(build_server(config())) as client:
        tool = next(t for t in await client.list_tools() if t.name == "create_cookbook")

    assert tool.description.count("\n") >= 4
    assert "tags.name IN" in tool.description


async def test_delete_recipe_requires_a_matching_confirmation():
    async with Client(build_server(config())) as client:
        with pytest.raises(ToolError, match="does not match"):
            await client.call_tool("delete_recipe", {"slug": "roast", "confirm_slug": "roats"})


async def test_taxonomy_writes_are_refused_in_read_only_mode():
    async with Client(build_server(config(read_only=True))) as client:
        with pytest.raises(ToolError, match="read-only mode"):
            await client.call_tool(
                "manage_taxonomy", {"resource": "tags", "action": "create", "name": "Nope"}
            )


async def test_meal_plan_rejects_a_non_iso_date():
    async with Client(build_server(config())) as client:
        with pytest.raises(ToolError, match="ISO date"):
            await client.call_tool(
                "get_meal_plan", {"start_date": "next tuesday", "end_date": "2026-08-10"}
            )


async def test_random_meal_plan_caps_the_range():
    async with Client(build_server(config())) as client:
        with pytest.raises(ToolError, match="cap is 14"):
            await client.call_tool(
                "random_meal_plan", {"start_date": "2026-01-01", "end_date": "2026-03-01"}
            )


@pytest.mark.parametrize("version", ["v1.12.0", "v2.8.0"])
@respx.mock
async def test_probe_refuses_mealie_before_3(version):
    from mealie_mcp.client import MealieClient
    from mealie_mcp.config import ConfigError

    respx.get(f"{BASE}/api/app/about").mock(
        return_value=httpx.Response(200, json={"version": version})
    )
    client = MealieClient(BASE, "tok")
    try:
        with pytest.raises(ConfigError, match="not supported"):
            await probe(client)
    finally:
        await client.aclose()


@respx.mock
async def test_probe_reports_version_and_user():
    from mealie_mcp.client import MealieClient

    respx.get(f"{BASE}/api/app/about").mock(
        return_value=httpx.Response(200, json={"version": "v3.0.0"})
    )
    respx.get(f"{BASE}/api/users/self").mock(
        return_value=httpx.Response(200, json={"username": "chef"})
    )
    client = MealieClient(BASE, "tok")
    try:
        assert await probe(client) == ("v3.0.0", "chef")
    finally:
        await client.aclose()


@pytest.mark.parametrize(
    ("url", "verify_ssl", "warning"),
    [
        ("http://mealie.test", True, "unencrypted"),
        (BASE, False, "without checking TLS"),
    ],
)
@respx.mock
async def test_startup_warns_when_the_token_travels_unprotected(caplog, url, verify_ssl, warning):
    from mealie_mcp.server import _verify

    respx.get(f"{url}/api/app/about").mock(
        return_value=httpx.Response(200, json={"version": "v3.33.0"})
    )
    respx.get(f"{url}/api/users/self").mock(
        return_value=httpx.Response(200, json={"username": "chef"})
    )

    with caplog.at_level("WARNING", logger="mealie_mcp"):
        await _verify(Config(url=url, token="s3cret-token-value", verify_ssl=verify_ssl))

    assert warning in caplog.text
    assert "s3cret-token-value" not in caplog.text


@respx.mock
async def test_startup_is_quiet_over_verified_https(caplog):
    from mealie_mcp.server import _verify

    respx.get(f"{BASE}/api/app/about").mock(
        return_value=httpx.Response(200, json={"version": "v3.33.0"})
    )
    respx.get(f"{BASE}/api/users/self").mock(
        return_value=httpx.Response(200, json={"username": "chef"})
    )

    with caplog.at_level("WARNING", logger="mealie_mcp"):
        await _verify(config())

    assert not caplog.records


def test_instructions_carry_the_fields_the_orm_requires():
    # A bare {"text": ...} makes Mealie 500 on RecipeInstruction.__init__.
    assert _instruction_payload(["Chop."]) == [
        {"title": "", "text": "Chop.", "ingredientReferences": []}
    ]


def test_ingredient_keeps_resolved_food_objects():
    payload = _normalize_ingredient(
        {"quantity": 2, "food": {"id": "f1", "name": "flour"}, "note": ""}, original="2 cups flour"
    )

    assert payload["food"] == {"id": "f1", "name": "flour"}
    assert payload["referenceId"]


def test_ingredient_folds_unresolved_names_into_the_note():
    # IngredientFood requires an id; an unmatched food would otherwise 500.
    # When nothing resolved, the source line reads better than "pinch saffron".
    payload = _normalize_ingredient(
        {"quantity": 1, "unit": {"name": "pinch"}, "food": {"name": "saffron"}},
        original="a pinch of saffron",
    )

    assert "food" not in payload
    assert "unit" not in payload
    assert payload["note"] == "a pinch of saffron"
    assert payload["originalText"] == "a pinch of saffron"


def test_ingredient_keeps_fragment_note_when_the_unit_resolved():
    # Partially resolved: only the leftover name folds into the note.
    payload = _normalize_ingredient(
        {"quantity": 1, "unit": {"id": "u1", "name": "pinch"}, "food": {"name": "saffron"}},
        original="a pinch of saffron",
    )

    assert payload["unit"] == {"id": "u1", "name": "pinch"}
    assert "food" not in payload
    assert payload["note"] == "saffron"


def test_unparsed_ingredient_drops_the_quantity_the_text_already_carries():
    # quantity 500 plus a note of "500 g Mehl" renders as "500 500 g Mehl".
    payload = _normalize_ingredient(
        {"quantity": 500, "unit": {"name": "g"}, "food": {"name": "Mehl"}},
        original="500 g Mehl",
    )

    assert payload["quantity"] == 0
    assert payload["note"] == "500 g Mehl"


def test_resolved_ingredient_keeps_its_quantity_and_drops_food_metadata():
    payload = _normalize_ingredient(
        {
            "quantity": 500,
            "unit": {"id": "u1", "name": "g"},
            "food": {"id": "f1", "name": "Mehl", "createdAt": "2024-01-01T00:00:00"},
        },
        original="500 g Mehl",
    )

    assert payload["quantity"] == 500
    assert payload["food"] == {"id": "f1", "name": "Mehl"}


@respx.mock
async def test_delete_recipe_falls_back_to_the_bulk_endpoint_on_a_500():
    # Mealie 500s deleting a recipe whose rows its ORM cannot cascade; the bulk
    # endpoint deletes by id and gets through.
    respx.get(f"{BASE}/api/recipes/roast").mock(
        return_value=httpx.Response(200, json={"id": "r1", "slug": "roast"})
    )
    respx.delete(f"{BASE}/api/recipes/roast").mock(return_value=httpx.Response(500))
    bulk = respx.post(f"{BASE}/api/recipes/bulk-actions/delete").mock(
        return_value=httpx.Response(200, json={})
    )

    async with Client(build_server(config())) as client:
        result = data(
            await client.call_tool("delete_recipe", {"slug": "roast", "confirm_slug": "roast"})
        )

    assert result["deleted"] == "roast"
    assert "bulk endpoint" in result["note"]
    assert json.loads(bulk.calls.last.request.content)["recipes"] == ["r1"]


@respx.mock
async def test_delete_recipe_looks_up_the_id_fresh_instead_of_from_the_slug_cache():
    # A rename plus slug reuse within the cache's TTL would otherwise point the
    # bulk fallback at a different recipe than the one named.
    respx.get(f"{BASE}/api/recipes/roast").mock(
        side_effect=[
            httpx.Response(200, json={"id": "stale", "slug": "roast"}),
            httpx.Response(200, json={"id": "current", "slug": "roast"}),
        ]
    )
    respx.get(f"{BASE}/api/recipes/timeline/events").mock(
        return_value=httpx.Response(200, json={"items": [], "total": 0})
    )
    respx.delete(f"{BASE}/api/recipes/roast").mock(return_value=httpx.Response(500))
    bulk = respx.post(f"{BASE}/api/recipes/bulk-actions/delete").mock(
        return_value=httpx.Response(200, json={})
    )

    async with Client(build_server(config())) as client:
        # Prime the slug cache with the stale id.
        await client.call_tool("get_recipe_timeline", {"slug": "roast"})
        await client.call_tool("delete_recipe", {"slug": "roast", "confirm_slug": "roast"})

    assert json.loads(bulk.calls.last.request.content)["recipes"] == ["current"]


@respx.mock
async def test_delete_recipe_does_not_fall_back_on_a_404():
    respx.get(f"{BASE}/api/recipes/ghost").mock(return_value=httpx.Response(404))
    bulk = respx.post(f"{BASE}/api/recipes/bulk-actions/delete")

    async with Client(build_server(config())) as client:
        with pytest.raises(ToolError, match="not found"):
            await client.call_tool("delete_recipe", {"slug": "ghost", "confirm_slug": "ghost"})

    assert bulk.call_count == 0


@respx.mock
async def test_search_by_unknown_food_returns_empty_not_error():
    # A food Mealie has never heard of provably matches no recipes.
    recipes = respx.get(f"{BASE}/api/recipes")
    respx.get(f"{BASE}/api/foods").mock(return_value=httpx.Response(200, json={"items": []}))

    async with Client(build_server(config())) as client:
        result = await client.call_tool("search_recipes", {"foods": ["Unicorn Meat"]})

    assert data(result)["count"] == 0
    assert "Unicorn Meat" in data(result)["note"]
    # No known food means no id to filter by; an unfiltered sweep would be a
    # false answer rather than an empty one.
    assert not recipes.called


@respx.mock
async def test_search_any_food_keeps_known_matches_when_some_are_unknown():
    respx.get(f"{BASE}/api/foods").mock(
        return_value=httpx.Response(200, json={"items": [{"id": "f1", "name": "Onion"}]})
    )
    recipes = respx.get(f"{BASE}/api/recipes").mock(
        return_value=httpx.Response(
            200, json={"items": [{"slug": "soup", "name": "Soup"}], "total": 1}
        )
    )

    async with Client(build_server(config())) as client:
        result = await client.call_tool(
            "search_recipes", {"foods": ["Onion", "UnknownFood"], "require_all": False}
        )

    assert data(result)["count"] == 1
    assert recipes.calls.last.request.url.params["foods"] == "f1"
    assert "UnknownFood" in data(result)["note"]


@respx.mock
async def test_search_all_foods_with_an_unknown_food_returns_empty_without_searching():
    # require_all means the unknown food is required; no recipe can have it.
    recipes = respx.get(f"{BASE}/api/recipes")
    respx.get(f"{BASE}/api/foods").mock(
        return_value=httpx.Response(200, json={"items": [{"id": "f1", "name": "Onion"}]})
    )

    async with Client(build_server(config())) as client:
        result = await client.call_tool(
            "search_recipes", {"foods": ["Onion", "UnknownFood"], "require_all": True}
        )

    assert data(result)["count"] == 0
    assert "UnknownFood" in data(result)["note"]
    assert not recipes.called


@respx.mock
async def test_search_propagates_an_authentication_failure_instead_of_returning_empty():
    recipes = respx.get(f"{BASE}/api/recipes")
    respx.get(f"{BASE}/api/foods").mock(return_value=httpx.Response(401))

    async with Client(build_server(config())) as client:
        with pytest.raises(ToolError, match="MEALIE_API_TOKEN"):
            await client.call_tool("search_recipes", {"foods": ["Onion"]})

    assert not recipes.called


@respx.mock
async def test_search_propagates_a_server_failure_instead_of_returning_empty():
    recipes = respx.get(f"{BASE}/api/recipes")
    respx.get(f"{BASE}/api/foods").mock(return_value=httpx.Response(500))

    async with Client(build_server(config())) as client:
        with pytest.raises(ToolError, match=r"returned 500|unhealthy"):
            await client.call_tool("search_recipes", {"foods": ["Onion"]})

    assert not recipes.called


@respx.mock
async def test_search_propagates_a_transport_failure_instead_of_returning_empty():
    recipes = respx.get(f"{BASE}/api/recipes")
    respx.get(f"{BASE}/api/foods").mock(side_effect=httpx.ConnectError("refused"))

    async with Client(build_server(config())) as client:
        with pytest.raises(ToolError, match="unreachable"):
            await client.call_tool("search_recipes", {"foods": ["Onion"]})

    assert not recipes.called


@respx.mock
async def test_search_by_food_filters_by_id():
    respx.get(f"{BASE}/api/foods").mock(
        return_value=httpx.Response(200, json={"items": [{"id": "f9", "name": "Chicken"}]})
    )
    recipes = respx.get(f"{BASE}/api/recipes").mock(
        return_value=httpx.Response(200, json={"items": [], "total": 0})
    )

    async with Client(build_server(config())) as client:
        await client.call_tool("search_recipes", {"foods": ["chicken"]})

    assert recipes.calls.last.request.url.params["foods"] == "f9"


@respx.mock
async def test_add_meal_plan_entry_items_plans_a_week_in_one_call():
    respx.get(f"{BASE}/api/recipes/pad-thai").mock(
        return_value=httpx.Response(200, json={"id": "r1", "slug": "pad-thai"})
    )
    post = respx.post(f"{BASE}/api/households/mealplans").mock(
        side_effect=[
            httpx.Response(201, json={"id": 1, "date": "2026-10-12", "entryType": "dinner"}),
            httpx.Response(201, json={"id": 2, "date": "2026-10-13", "entryType": "lunch"}),
        ]
    )

    async with Client(build_server(config())) as client:
        result = await client.call_tool(
            "add_meal_plan_entry",
            {
                "items": [
                    {"date": "2026-10-12", "recipe_slug": "pad-thai"},
                    {"date": "2026-10-13", "entry_type": "lunch", "title": "leftovers"},
                ]
            },
        )

    bodies = [json.loads(call.request.content) for call in post.calls]
    assert bodies == [
        {"date": "2026-10-12", "entryType": "dinner", "recipeId": "r1"},
        {"date": "2026-10-13", "entryType": "lunch", "title": "leftovers"},
    ]
    assert data(result)["count"] == 2
    assert data(result)["failed"] == 0


@respx.mock
async def test_add_meal_plan_entry_items_reports_bad_entries_and_keeps_going():
    respx.get(f"{BASE}/api/recipes/ghost").mock(return_value=httpx.Response(404))
    post = respx.post(f"{BASE}/api/households/mealplans").mock(
        return_value=httpx.Response(
            201, json={"id": 3, "date": "2026-10-14", "entryType": "dinner", "title": "Tacos"}
        )
    )

    async with Client(build_server(config())) as client:
        result = await client.call_tool(
            "add_meal_plan_entry",
            {
                "items": [
                    {"date": "not-a-date", "title": "Soup"},
                    {"date": "2026-10-13", "recipe_slug": "ghost"},
                    {"date": "2026-10-14", "title": "Tacos", "colour": "red"},
                    {"date": "2026-10-14", "title": "Tacos"},
                ]
            },
        )

    out = data(result)
    assert post.call_count == 1
    assert out["count"] == 1
    assert [e["index"] for e in out["errors"]] == [0, 1, 2]
    assert "ISO date" in out["errors"][0]["error"]
    assert "not found" in out["errors"][1]["error"]
    assert "unknown keys" in out["errors"][2]["error"]


@pytest.mark.parametrize(
    ("args", "match"),
    [
        ({"items": []}, "items is empty"),
        ({"items": [{"date": "2026-10-12", "title": "x"}] * 63}, "cap is 62"),
        ({"date": "2026-10-12", "items": [{"date": "2026-10-12", "title": "x"}]}, "inside each"),
        ({"title": "Soup"}, "pass date"),
    ],
)
async def test_add_meal_plan_entry_refuses_malformed_calls(args, match):
    async with Client(build_server(config())) as client:
        with pytest.raises(ToolError, match=match):
            await client.call_tool("add_meal_plan_entry", args)


@respx.mock
async def test_random_meal_plan_reports_partial_success():
    # Day two failing must not hide that day one was written.
    entry = {"id": "e1", "date": "2026-09-01", "entryType": "dinner", "title": "Stew"}
    respx.post(f"{BASE}/api/households/mealplans/random").mock(
        side_effect=[httpx.Response(200, json=entry), httpx.Response(500)]
    )

    async with Client(build_server(config())) as client:
        result = await client.call_tool(
            "random_meal_plan", {"start_date": "2026-09-01", "end_date": "2026-09-02"}
        )

    assert data(result)["count"] == 1
    assert "stopped at 2026-09-02" in data(result)["failed"]


@respx.mock
async def test_random_meal_plan_raises_when_nothing_landed():
    respx.post(f"{BASE}/api/households/mealplans/random").mock(return_value=httpx.Response(500))

    async with Client(build_server(config())) as client:
        with pytest.raises(ToolError, match="stopped at 2026-09-01"):
            await client.call_tool(
                "random_meal_plan", {"start_date": "2026-09-01", "end_date": "2026-09-01"}
            )


@respx.mock
async def test_update_meal_plan_entry_merges_onto_the_current_row():
    # UpdatePlanEntry is a full replace; a bare {"title": ...} would drop the
    # required identity fields Mealie needs on the PUT.
    respx.get(f"{BASE}/api/households/mealplans/e1").mock(
        return_value=httpx.Response(
            200,
            json={
                "id": "e1",
                "date": "2026-09-01",
                "entryType": "dinner",
                "groupId": "g1",
                "userId": "u1",
                "title": "Old",
            },
        )
    )
    put = respx.put(f"{BASE}/api/households/mealplans/e1").mock(
        return_value=httpx.Response(
            200,
            json={
                "id": "e1",
                "date": "2026-09-01",
                "entryType": "snack",
                "groupId": "g1",
                "userId": "u1",
                "title": "New",
            },
        )
    )

    async with Client(build_server(config())) as client:
        result = await client.call_tool(
            "update_meal_plan_entry", {"entry_id": "e1", "title": "New", "entry_type": "snack"}
        )

    # The untouched date and the identity fields Mealie's PUT insists on have
    # to survive; snack is one of the entry types 3.x added.
    assert json.loads(put.calls.last.request.content) == {
        "id": "e1",
        "date": "2026-09-01",
        "entryType": "snack",
        "groupId": "g1",
        "userId": "u1",
        "title": "New",
    }
    assert data(result)["name"] == "New"


@respx.mock
async def test_update_meal_plan_entry_resolves_a_recipe_slug():
    respx.get(f"{BASE}/api/households/mealplans/e1").mock(
        return_value=httpx.Response(
            200, json={"id": "e1", "date": "2026-09-01", "entryType": "dinner"}
        )
    )
    respx.get(f"{BASE}/api/recipes/roast").mock(
        return_value=httpx.Response(200, json={"id": "r1", "slug": "roast"})
    )
    put = respx.put(f"{BASE}/api/households/mealplans/e1").mock(
        return_value=httpx.Response(200, json={"id": "e1", "recipeId": "r1"})
    )

    async with Client(build_server(config())) as client:
        await client.call_tool("update_meal_plan_entry", {"entry_id": "e1", "recipe_slug": "roast"})

    assert json.loads(put.calls.last.request.content)["recipeId"] == "r1"


async def test_update_meal_plan_entry_refuses_a_call_that_changes_nothing():
    async with Client(build_server(config())) as client:
        with pytest.raises(ToolError, match="at least one field"):
            await client.call_tool("update_meal_plan_entry", {"entry_id": "e1"})


@respx.mock
async def test_update_meal_plan_entry_reports_an_unknown_id():
    respx.get(f"{BASE}/api/households/mealplans/ghost").mock(return_value=httpx.Response(404))

    async with Client(build_server(config())) as client:
        with pytest.raises(ToolError, match="'ghost' not found"):
            await client.call_tool("update_meal_plan_entry", {"entry_id": "ghost", "title": "New"})


@respx.mock
async def test_taxonomy_list_paginates_and_reports_the_total():
    # 400 foods behind a 200-row page must not read as "that is all of them".
    route = respx.get(f"{BASE}/api/foods").mock(
        return_value=httpx.Response(
            200, json={"items": [{"id": "f1", "name": "Flour"}], "total": 400}
        )
    )

    async with Client(build_server(config())) as client:
        result = await client.call_tool(
            "manage_taxonomy", {"resource": "foods", "action": "list", "page": 2}
        )

    assert route.calls.last.request.url.params["page"] == "2"
    assert data(result)["total"] == 400
    assert "page=3" in data(result)["note"]


@respx.mock
async def test_taxonomy_update_patches_onto_the_current_row():
    # Mealie's PUT replaces the row; a bare {description} would blank the name.
    respx.get(f"{BASE}/api/foods/f1").mock(
        return_value=httpx.Response(200, json={"id": "f1", "name": "Flour"})
    )
    put = respx.put(f"{BASE}/api/foods/f1").mock(
        return_value=httpx.Response(
            200, json={"id": "f1", "name": "Flour", "description": "Plain white."}
        )
    )

    async with Client(build_server(config())) as client:
        result = await client.call_tool(
            "manage_taxonomy",
            {
                "resource": "foods",
                "action": "update",
                "item_id": "f1",
                "data": {"description": "Plain white."},
            },
        )

    assert put.calls.last.request.read() == (
        b'{"id":"f1","name":"Flour","description":"Plain white."}'
    )
    assert data(result)["description"] == "Plain white."


@respx.mock
async def test_taxonomy_merge_sends_the_resource_specific_keys():
    merge = respx.put(f"{BASE}/api/units/merge").mock(
        return_value=httpx.Response(200, json={"id": "u2", "name": "gram"})
    )

    async with Client(build_server(config())) as client:
        result = await client.call_tool(
            "manage_taxonomy",
            {"resource": "units", "action": "merge", "item_id": "u1", "merge_into": "u2"},
        )

    assert merge.calls.last.request.read() == b'{"fromUnit":"u1","toUnit":"u2"}'
    assert data(result)["merged"] == "u1"


@respx.mock
async def test_taxonomy_merge_refuses_the_same_id_on_both_sides():
    merge = respx.put(f"{BASE}/api/units/merge")

    async with Client(build_server(config())) as client:
        with pytest.raises(ToolError, match="same"):
            await client.call_tool(
                "manage_taxonomy",
                {"resource": "units", "action": "merge", "item_id": "u1", "merge_into": "u1"},
            )

    assert not merge.called


@respx.mock
async def test_taxonomy_batch_is_capped_before_any_write():
    create = respx.post(f"{BASE}/api/foods").mock(
        return_value=httpx.Response(201, json={"id": "f1", "name": "Food"})
    )

    async with Client(build_server(config())) as client:
        with pytest.raises(ToolError, match="cap is 25"):
            await client.call_tool(
                "manage_taxonomy",
                {
                    "resource": "foods",
                    "action": "create",
                    "items": [{"name": f"Food {index}"} for index in range(26)],
                },
            )

    assert not create.called


async def test_taxonomy_merge_is_refused_where_mealie_has_no_endpoint():
    async with Client(build_server(config())) as client:
        with pytest.raises(ToolError, match="only supported for foods, units"):
            await client.call_tool(
                "manage_taxonomy",
                {"resource": "tags", "action": "merge", "item_id": "t1", "merge_into": "t2"},
            )


@respx.mock
async def test_update_recipe_writes_notes_and_rating():
    respx.get(f"{BASE}/api/recipes/roast").mock(
        return_value=httpx.Response(
            200, json={"id": "r1", "slug": "roast", "name": "Roast", "lastMade": None}
        )
    )
    patch = respx.patch(f"{BASE}/api/recipes/roast").mock(return_value=httpx.Response(200, json={}))

    async with Client(build_server(config())) as client:
        await client.call_tool(
            "update_recipe",
            {"slug": "roast", "notes": ["Rest 10 min."], "rating": 4},
        )

    assert patch.calls.last.request.read() == (
        b'{"notes":[{"title":"","text":"Rest 10 min."}],"rating":4.0}'
    )


@respx.mock
async def test_update_recipe_returns_the_new_slug_after_a_rename():
    # Mealie derives the slug from the name, so a re-read of "roast" 404s.
    respx.get(f"{BASE}/api/recipes/roast").mock(
        return_value=httpx.Response(200, json={"id": "r1", "slug": "roast", "name": "Roast"})
    )
    respx.patch(f"{BASE}/api/recipes/roast").mock(
        return_value=httpx.Response(
            200, json={"id": "r1", "slug": "sunday-roast", "name": "Sunday Roast"}
        )
    )

    async with Client(build_server(config())) as client:
        result = await client.call_tool("update_recipe", {"slug": "roast", "name": "Sunday Roast"})

    assert data(result)["slug"] == "sunday-roast"
    assert data(result)["renamed_from"] == "roast"


@respx.mock
async def test_update_recipe_says_nothing_about_a_rename_that_did_not_happen():
    respx.get(f"{BASE}/api/recipes/roast").mock(
        return_value=httpx.Response(200, json={"id": "r1", "slug": "roast", "name": "Roast"})
    )
    respx.patch(f"{BASE}/api/recipes/roast").mock(
        return_value=httpx.Response(200, json={"id": "r1", "slug": "roast", "name": "Roast"})
    )

    async with Client(build_server(config())) as client:
        result = await client.call_tool("update_recipe", {"slug": "roast", "rating": 5})

    assert "renamed_from" not in data(result)


@respx.mock
async def test_import_flags_a_scrape_that_found_nothing():
    respx.post(f"{BASE}/api/recipes/create/url").mock(
        return_value=httpx.Response(201, json="tomatoes")
    )
    respx.get(f"{BASE}/api/recipes/tomatoes").mock(
        return_value=httpx.Response(
            200,
            json={
                "slug": "tomatoes",
                "name": "Tomatoes",
                "recipeIngredient": [{"note": "Could not detect ingredients"}],
                "recipeInstructions": [{"text": "Could not detect instructions"}],
                "lastMade": None,
            },
        )
    )

    async with Client(build_server(config())) as client:
        result = await client.call_tool("import_recipe_from_url", {"url": "https://js.test/r"})

    assert "no ingredients or instructions" in data(result)["note"]


@respx.mock
async def test_duplicate_recipe_sends_the_given_name():
    duplicate = respx.post(f"{BASE}/api/recipes/roast/duplicate").mock(
        return_value=httpx.Response(201, json={"slug": "roast-2", "name": "Roast 2"})
    )

    async with Client(build_server(config())) as client:
        result = await client.call_tool("duplicate_recipe", {"slug": "roast", "name": "Roast 2"})

    assert json.loads(duplicate.calls.last.request.read()) == {"name": "Roast 2"}
    assert data(result)["slug"] == "roast-2"


@respx.mock
async def test_duplicate_recipe_without_a_name_sends_no_body():
    duplicate = respx.post(f"{BASE}/api/recipes/roast/duplicate").mock(
        return_value=httpx.Response(201, json={"slug": "roast-copy", "name": "Roast"})
    )

    async with Client(build_server(config())) as client:
        await client.call_tool("duplicate_recipe", {"slug": "roast"})

    assert json.loads(duplicate.calls.last.request.read()) == {}


@respx.mock
async def test_duplicate_recipe_reports_an_unknown_slug():
    respx.post(f"{BASE}/api/recipes/ghost/duplicate").mock(return_value=httpx.Response(404))

    async with Client(build_server(config())) as client:
        with pytest.raises(ToolError, match="not found"):
            await client.call_tool("duplicate_recipe", {"slug": "ghost"})


@respx.mock
async def test_import_recipe_from_images_sends_one_part_per_file(tmp_path):
    photo1 = tmp_path / "one.jpg"
    photo2 = tmp_path / "two.png"
    photo1.write_bytes(b"\xff\xd8\xff")
    photo2.write_bytes(b"\x89PNG")
    imported = respx.post(f"{BASE}/api/recipes/create/ai").mock(
        return_value=httpx.Response(201, json="a-recipe")
    )

    async with Client(build_server(config())) as client:
        result = await client.call_tool(
            "import_recipe_from_images",
            {"paths": [str(photo1), str(photo2)], "language": "de"},
        )

    body = imported.calls.last.request.read()
    assert body.count(b'name="images"') == 2
    assert b'name="one.jpg"' in body and b'name="two.png"' in body
    assert b'name="translateLanguage"\r\n\r\nde\r\n' in body
    assert data(result) == {"slug": "a-recipe", "images": 2}


async def test_import_recipe_from_images_rejects_a_non_image(tmp_path):
    doc = tmp_path / "notes.txt"
    doc.write_text("not a photo")

    async with Client(build_server(config())) as client:
        with pytest.raises(ToolError, match="not an image"):
            await client.call_tool("import_recipe_from_images", {"paths": [str(doc)]})


async def test_import_recipe_from_images_rejects_an_empty_list():
    async with Client(build_server(config())) as client:
        with pytest.raises(ToolError, match="nothing to import"):
            await client.call_tool("import_recipe_from_images", {"paths": []})


@respx.mock
async def test_import_recipe_from_images_caps_the_number_of_files(tmp_path, monkeypatch):
    photos = []
    for index in range(3):
        photo = tmp_path / f"{index}.jpg"
        photo.write_bytes(b"image")
        photos.append(str(photo))
    monkeypatch.setattr(recipes, "MAX_IMPORT_IMAGES", 2, raising=False)
    upload = respx.post(f"{BASE}/api/recipes/create/ai").mock(
        return_value=httpx.Response(201, json="a-recipe")
    )

    async with Client(build_server(config())) as client:
        with pytest.raises(ToolError, match="at most 2"):
            await client.call_tool("import_recipe_from_images", {"paths": photos})

    assert not upload.called


@respx.mock
async def test_import_recipe_from_images_caps_aggregate_bytes(tmp_path, monkeypatch):
    first = tmp_path / "one.jpg"
    second = tmp_path / "two.jpg"
    first.write_bytes(b"123")
    second.write_bytes(b"456")
    monkeypatch.setattr(recipes, "MAX_IMPORT_BYTES", 5, raising=False)
    upload = respx.post(f"{BASE}/api/recipes/create/ai").mock(
        return_value=httpx.Response(201, json="a-recipe")
    )

    async with Client(build_server(config())) as client:
        with pytest.raises(ToolError, match=r"total.*5 bytes"):
            await client.call_tool(
                "import_recipe_from_images", {"paths": [str(first), str(second)]}
            )

    assert not upload.called


@respx.mock
async def test_import_recipe_from_images_refuses_a_symlink(tmp_path):
    secret = tmp_path / "secret.txt"
    secret.write_text("not for Mealie")
    link = tmp_path / "photo.png"
    link.symlink_to(secret)
    upload = respx.post(f"{BASE}/api/recipes/create/ai").mock(
        return_value=httpx.Response(201, json="a-recipe")
    )

    async with Client(build_server(config())) as client:
        with pytest.raises(ToolError, match="symlink"):
            await client.call_tool("import_recipe_from_images", {"paths": [str(link)]})

    assert not upload.called


@respx.mock
async def test_bulk_tag_caps_the_number_of_recipes(monkeypatch):
    monkeypatch.setattr(recipes, "MAX_BULK_RECIPES", 1)
    tags = respx.get(f"{BASE}/api/organizers/tags").mock(
        return_value=httpx.Response(200, json={"items": []})
    )

    async with Client(build_server(config())) as client:
        with pytest.raises(ToolError, match="at most 1 slugs"):
            await client.call_tool(
                "bulk_tag_recipes", {"slugs": ["roast", "stew"], "tags": ["vegan"]}
            )

    assert not tags.called


@respx.mock
async def test_bulk_tag_sends_resolved_objects_and_creates_missing_names():
    respx.get(f"{BASE}/api/organizers/tags").mock(
        return_value=httpx.Response(
            200, json={"items": [{"id": "t1", "name": "Vegan", "slug": "vegan"}]}
        )
    )
    created = respx.post(f"{BASE}/api/organizers/tags").mock(
        return_value=httpx.Response(201, json={"id": "t2", "name": "Quick", "slug": "quick"})
    )
    bulk = respx.post(f"{BASE}/api/recipes/bulk-actions/tag").mock(
        return_value=httpx.Response(200, json=None)
    )

    async with Client(build_server(config())) as client:
        result = await client.call_tool(
            "bulk_tag_recipes", {"slugs": ["roast", "stew"], "tags": ["vegan", "Quick"]}
        )

    assert created.called
    body = json.loads(bulk.calls.last.request.read())
    assert body["recipes"] == ["roast", "stew"]
    # TagBase needs all three fields; a bare name is a 422.
    assert body["tags"][0] == {"id": "t1", "name": "Vegan", "slug": "vegan"}
    assert data(result)["recipes"] == 2
    assert data(result)["created"]["tags"] == ["Quick"]


async def test_bulk_tag_refuses_a_call_that_would_do_nothing():
    async with Client(build_server(config())) as client:
        with pytest.raises(ToolError, match="pass tags, categories, or both"):
            await client.call_tool("bulk_tag_recipes", {"slugs": ["roast"]})


@respx.mock
async def test_bulk_tag_reports_created_names_when_a_later_resolution_fails():
    # Resolving tags already created one in Mealie before categories failed.
    respx.get(f"{BASE}/api/organizers/tags").mock(
        return_value=httpx.Response(200, json={"items": []})
    )
    created = respx.post(f"{BASE}/api/organizers/tags").mock(
        return_value=httpx.Response(201, json={"id": "t2", "name": "Quick", "slug": "quick"})
    )
    respx.get(f"{BASE}/api/organizers/categories").mock(return_value=httpx.Response(500))
    assignment = respx.post(f"{BASE}/api/recipes/bulk-actions/tag")

    async with Client(build_server(config())) as client:
        with pytest.raises(ToolError) as caught:
            await client.call_tool(
                "bulk_tag_recipes",
                {"slugs": ["roast"], "tags": ["Quick"], "categories": ["Dessert"]},
            )

    message = str(caught.value)
    assert created.call_count == 1
    assert "Quick" in message
    assert "already in Mealie" in message
    assert not assignment.called


@respx.mock
async def test_bulk_tag_reports_an_applied_tag_when_the_category_write_fails():
    respx.get(f"{BASE}/api/organizers/tags").mock(
        return_value=httpx.Response(
            200, json={"items": [{"id": "t1", "name": "Vegan", "slug": "vegan"}]}
        )
    )
    respx.get(f"{BASE}/api/organizers/categories").mock(
        return_value=httpx.Response(
            200, json={"items": [{"id": "c1", "name": "Dessert", "slug": "dessert"}]}
        )
    )
    tagged = respx.post(f"{BASE}/api/recipes/bulk-actions/tag").mock(
        return_value=httpx.Response(200, json=None)
    )
    categorized = respx.post(f"{BASE}/api/recipes/bulk-actions/categorize").mock(
        return_value=httpx.Response(500)
    )

    async with Client(build_server(config())) as client:
        with pytest.raises(ToolError) as caught:
            await client.call_tool(
                "bulk_tag_recipes",
                {"slugs": ["roast", "stew"], "tags": ["Vegan"], "categories": ["Dessert"]},
            )

    message = str(caught.value)
    assert "Vegan" in message
    assert "applied to 2 recipes" in message
    assert "already in Mealie" in message
    assert tagged.call_count == 1
    assert categorized.call_count == 1


@respx.mock
async def test_upload_recipe_image_sends_the_extension_field(tmp_path):
    photo = tmp_path / "roast.JPG"
    photo.write_bytes(b"\xff\xd8\xff")
    upload = respx.put(f"{BASE}/api/recipes/roast/image").mock(
        return_value=httpx.Response(200, json={})
    )

    async with Client(build_server(config())) as client:
        result = await client.call_tool(
            "upload_recipe_image", {"slug": "roast", "path": str(photo)}
        )

    # Without the extension part Mealie answers 422 Field required.
    body = upload.calls.last.request.read()
    assert b'name="extension"' in body and b".jpg" in body
    assert b"\xff\xd8\xff" in body
    assert data(result)["bytes"] == 3


async def test_upload_recipe_image_rejects_a_non_image(tmp_path):
    doc = tmp_path / "notes.txt"
    doc.write_text("not a photo")

    async with Client(build_server(config())) as client:
        with pytest.raises(ToolError, match="not an image"):
            await client.call_tool("upload_recipe_image", {"slug": "roast", "path": str(doc)})


async def test_get_recipe_rejects_an_unknown_field():
    async with Client(build_server(config())) as client:
        with pytest.raises(ToolError, match="unknown fields"):
            await client.call_tool("get_recipe", {"slug": "roast", "fields": ["ingredents"]})


@respx.mock
async def test_library_stats_rolls_up_tag_usage_in_one_call():
    # The whole point: one call answers "which tags are unused".
    respx.get(f"{BASE}/api/recipes").mock(
        return_value=httpx.Response(
            200,
            json={
                "items": [
                    {"slug": "stew", "name": "Stew", "tags": [{"id": "t1", "name": "Dinner"}]},
                    {"slug": "soup", "name": "Soup", "tags": [{"id": "t1", "name": "Dinner"}]},
                ],
                "total": 2,
            },
        )
    )
    respx.get(f"{BASE}/api/organizers/tags").mock(
        return_value=httpx.Response(
            200,
            json={"items": [{"id": "t1", "name": "Dinner"}, {"id": "t2", "name": "Brunch"}]},
        )
    )

    async with Client(build_server(config())) as client:
        result = await client.call_tool("library_stats", {"resource": "tags"})

    assert data(result)["items"] == [
        {"id": "t1", "name": "Dinner", "recipe_count": 2},
        {"id": "t2", "name": "Brunch", "recipe_count": 0},
    ]
    assert data(result)["unused"] == 1


@respx.mock
async def test_library_stats_caps_both_lists_at_top():
    # Each row costs a UUID. Used and unused each get their own budget of
    # `top` rows, so neither list can run away with the reply.
    respx.get(f"{BASE}/api/recipes").mock(
        return_value=httpx.Response(
            200,
            json={
                "items": [
                    {"slug": f"r{i}", "name": f"R{i}", "tags": [{"id": f"t{i}", "name": f"T{i}"}]}
                    for i in range(10)
                ],
                "total": 10,
            },
        )
    )
    respx.get(f"{BASE}/api/organizers/tags").mock(
        return_value=httpx.Response(
            200,
            json={
                "items": [{"id": f"t{i}", "name": f"T{i}"} for i in range(10)]
                + [{"id": f"u{i}", "name": f"U{i}"} for i in range(5)]
            },
        )
    )

    async with Client(build_server(config())) as client:
        result = await client.call_tool("library_stats", {"resource": "tags", "top": 3})

    counts = [row["recipe_count"] for row in data(result)["items"]]
    assert counts == [1, 1, 1, 0, 0, 0]
    assert data(result)["used"] == 10
    assert data(result)["unused"] == 5
    assert "3 most-used of 10" in data(result)["note"]
    assert "3 of 5 unused" in data(result)["note"]


@respx.mock
async def test_tool_results_are_not_sent_twice():
    # MCP ships the return value as text and as structuredContent both; the
    # duplicate is pure token cost for a client that reads the text.
    respx.get(f"{BASE}/api/recipes").mock(
        return_value=httpx.Response(200, json={"items": [], "total": 0})
    )

    async with Client(build_server(config())) as client:
        result = await client.call_tool("search_recipes", {"query": "x"})
        schemas = [t.output_schema for t in await client.list_tools()]

    assert result.structured_content is None
    # A declared output schema is what obliges the server to send one.
    assert not any(schemas)


async def test_get_recipe_has_no_raw_response_escape_hatch():
    async with Client(build_server(config())) as client:
        tool = next(t for t in await client.list_tools() if t.name == "get_recipe")

    assert "full" not in tool.input_schema["properties"]


@respx.mock
async def test_library_stats_counts_a_repeated_food_once_per_recipe():
    respx.get(f"{BASE}/api/recipes").mock(
        return_value=httpx.Response(
            200, json={"items": [{"slug": "cake", "name": "Cake"}], "total": 1}
        )
    )
    respx.get(f"{BASE}/api/recipes/cake").mock(
        return_value=httpx.Response(
            200,
            json={
                "recipeIngredient": [
                    {"food": {"id": "f1", "name": "Flour"}},
                    {"food": {"id": "f1", "name": "Flour"}},
                ]
            },
        )
    )
    respx.get(f"{BASE}/api/foods").mock(
        return_value=httpx.Response(200, json={"items": [{"id": "f1", "name": "Flour"}]})
    )

    async with Client(build_server(config())) as client:
        result = await client.call_tool("library_stats", {"resource": "foods"})

    assert data(result)["items"] == [{"id": "f1", "name": "Flour", "recipe_count": 1}]


@respx.mock
async def test_find_duplicate_recipes_ignores_punctuation_and_case():
    respx.get(f"{BASE}/api/recipes").mock(
        return_value=httpx.Response(
            200,
            json={
                "items": [
                    {"slug": "chili", "name": "Grandma's Chili!"},
                    {"slug": "chili-2", "name": "grandma s chili"},
                    {"slug": "toast", "name": "Toast"},
                ],
                "total": 3,
            },
        )
    )

    async with Client(build_server(config())) as client:
        result = await client.call_tool("find_duplicate_recipes", {})

    assert data(result)["count"] == 1
    assert {r["slug"] for r in data(result)["groups"][0]["recipes"]} == {"chili", "chili-2"}


@respx.mock
async def test_check_recipe_links_reports_dead_sources_and_blank_images(monkeypatch):
    async def public_addresses(host):
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 0))]

    monkeypatch.setattr(library, "_lookup", public_addresses)
    respx.get(f"{BASE}/api/recipes").mock(
        return_value=httpx.Response(
            200,
            json={
                "items": [
                    {"slug": "gone", "name": "Gone", "orgURL": "https://dead.test/r", "image": "1"},
                    {"slug": "blank", "name": "Blank"},
                ],
                "total": 2,
            },
        )
    )
    respx.head("https://dead.test/r").mock(return_value=httpx.Response(404))

    async with Client(build_server(config())) as client:
        result = await client.call_tool("check_recipe_links", {})

    assert [b["slug"] for b in data(result)["broken_sources"]] == ["gone"]
    assert [m["slug"] for m in data(result)["missing_images"]] == ["blank"]


@respx.mock
async def test_search_fields_projects_without_a_get_recipe_per_hit():
    respx.get(f"{BASE}/api/recipes").mock(
        return_value=httpx.Response(
            200,
            json={
                "items": [
                    {
                        "slug": "stew",
                        "name": "Stew",
                        "description": "warm",
                        "tags": [{"name": "Dinner"}],
                    }
                ],
                "total": 1,
            },
        )
    )

    async with Client(build_server(config())) as client:
        result = await client.call_tool("search_recipes", {"fields": ["slug", "tags"]})

    assert data(result)["items"] == [{"slug": "stew", "tags": ["Dinner"]}]


async def test_search_rejects_fields_that_only_get_recipe_can_serve():
    async with Client(build_server(config())) as client:
        with pytest.raises(ToolError, match="ingredients"):
            await client.call_tool("search_recipes", {"fields": ["ingredients"]})


@respx.mock
async def test_batch_taxonomy_update_reports_per_item_failures():
    # One bad id must not strand the other writes.
    respx.get(f"{BASE}/api/foods/f1").mock(
        return_value=httpx.Response(200, json={"id": "f1", "name": "Scallions"})
    )
    respx.put(f"{BASE}/api/foods/f1").mock(
        return_value=httpx.Response(200, json={"id": "f1", "name": "Scallion"})
    )
    respx.get(f"{BASE}/api/foods/nope").mock(return_value=httpx.Response(404))

    async with Client(build_server(config())) as client:
        result = await client.call_tool(
            "manage_taxonomy",
            {
                "resource": "foods",
                "action": "update",
                "items": [
                    {"item_id": "f1", "name": "Scallion"},
                    {"item_id": "nope", "name": "Ghost"},
                ],
            },
        )

    assert data(result)["count"] == 1
    assert data(result)["results"][0]["name"] == "Scallion"
    assert data(result)["failed"] == 1
    assert data(result)["errors"][0]["index"] == 1


async def test_batch_taxonomy_survives_a_malformed_item():
    # A non-object `data` raises TypeError deep in the payload builder, not
    # ToolError; it must still be reported per item rather than killing the call.
    async with Client(build_server(config())) as client:
        result = await client.call_tool(
            "manage_taxonomy",
            {
                "resource": "foods",
                "action": "update",
                "items": [{"item_id": "f1", "data": "not an object"}],
            },
        )

    assert data(result)["failed"] == 1
    assert "object" in data(result)["errors"][0]["error"]


@respx.mock
async def test_search_caps_the_page_size():
    route = respx.get(f"{BASE}/api/recipes").mock(
        return_value=httpx.Response(200, json={"items": [], "total": 0})
    )

    async with Client(build_server(config())) as client:
        await client.call_tool("search_recipes", {"limit": 5000})

    assert route.calls.last.request.url.params["perPage"] == "100"


@respx.mock
async def test_create_recipe_names_a_response_it_cannot_read():
    # An unreadable create response used to become PATCH /api/recipes/None.
    respx.post(f"{BASE}/api/recipes").mock(return_value=httpx.Response(201, json={}))

    async with Client(build_server(config())) as client:
        with pytest.raises(ToolError, match="no slug"):
            await client.call_tool("create_recipe", {"name": "Stew"})


@respx.mock
async def test_create_recipe_rejects_a_short_parser_response():
    respx.post(f"{BASE}/api/recipes").mock(return_value=httpx.Response(201, json="stew"))
    respx.post(f"{BASE}/api/parser/ingredients").mock(
        return_value=httpx.Response(200, json=[{"ingredient": {"note": "flour"}}])
    )

    async with Client(build_server(config())) as client:
        with pytest.raises(ToolError, match="unexpected response"):
            await client.call_tool(
                "create_recipe",
                {"name": "Stew", "ingredients": ["2 cups flour", "1 tsp salt"]},
            )


@respx.mock
async def test_create_recipe_reports_the_slug_when_the_read_back_fails():
    # The POST succeeded. A generic error here invites a retry, which would
    # create the recipe a second time.
    created = respx.post(f"{BASE}/api/recipes").mock(return_value=httpx.Response(201, json="stew"))
    respx.get(f"{BASE}/api/recipes/stew").mock(return_value=httpx.Response(500))

    async with Client(build_server(config())) as client:
        with pytest.raises(ToolError) as caught:
            await client.call_tool("create_recipe", {"name": "Stew"})

    message = str(caught.value)
    assert "'stew'" in message
    assert "was created" in message
    assert "get_recipe" in message
    assert created.call_count == 1


@respx.mock
async def test_import_recipe_reports_the_slug_when_the_read_back_fails():
    created = respx.post(f"{BASE}/api/recipes/create/url").mock(
        return_value=httpx.Response(201, json="tomatoes")
    )
    respx.get(f"{BASE}/api/recipes/tomatoes").mock(return_value=httpx.Response(500))

    async with Client(build_server(config())) as client:
        with pytest.raises(ToolError) as caught:
            await client.call_tool("import_recipe_from_url", {"url": "https://js.test/r"})

    message = str(caught.value)
    assert "'tomatoes'" in message
    assert "was created" in message
    assert created.call_count == 1


@respx.mock
async def test_create_cookbook_builds_the_filter_with_stored_casing():
    respx.get(f"{BASE}/api/organizers/tags").mock(
        return_value=httpx.Response(
            200, json={"items": [{"id": "t1", "name": "Vegan", "slug": "vegan"}]}
        )
    )
    created = respx.post(f"{BASE}/api/households/cookbooks").mock(
        return_value=httpx.Response(201, json={"id": "c1", "name": "Greens"})
    )

    async with Client(build_server(config())) as client:
        await client.call_tool(
            "create_cookbook", {"name": "Greens", "tags": ["vegan"], "require_all": True}
        )

    import json as _json

    body = _json.loads(created.calls.last.request.content)
    assert body["queryFilterString"] == 'tags.name CONTAINS ALL ["Vegan"]'


async def test_cookbook_refuses_a_hand_written_filter_plus_name_lists():
    async with Client(build_server(config())) as client:
        with pytest.raises(ToolError, match="not both"):
            await client.call_tool(
                "create_cookbook",
                {"name": "X", "tags": ["Vegan"], "query_filter": "rating > 3"},
            )


@respx.mock
async def test_update_cookbook_keeps_the_id_and_patches_onto_the_current_row():
    respx.get(f"{BASE}/api/households/cookbooks/c1").mock(
        return_value=httpx.Response(
            200,
            json={
                "id": "c1",
                "name": "Old",
                "description": "keep me",
                "queryFilterString": "rating > 1",
                "public": False,
            },
        )
    )
    put = respx.put(f"{BASE}/api/households/cookbooks/c1").mock(
        return_value=httpx.Response(200, json={"id": "c1", "name": "New"})
    )

    async with Client(build_server(config())) as client:
        result = await client.call_tool(
            "update_cookbook", {"cookbook_id": "c1", "name": "New", "query_filter": "rating > 4"}
        )

    import json as _json

    body = _json.loads(put.calls.last.request.content)
    assert body == {
        "id": "c1",
        "name": "New",
        "description": "keep me",
        "queryFilterString": "rating > 4",
        "public": False,
    }
    assert data(result)["cookbook_id"] == "c1"


@respx.mock
async def test_list_shopping_lists_shapes_the_page():
    respx.get(f"{BASE}/api/households/shopping/lists").mock(
        return_value=httpx.Response(
            200,
            json={
                "items": [
                    {"id": "l1", "name": "Groceries", "recipeReferences": [{"recipeId": "r1"}]}
                ],
                "page": 1,
                "total": 1,
                "total_pages": 1,
            },
        )
    )

    async with Client(build_server(config())) as client:
        result = await client.call_tool("list_shopping_lists")

    assert data(result)["items"] == [{"list_id": "l1", "name": "Groceries", "recipe_count": 1}]


@respx.mock
async def test_get_shopping_list_returns_items():
    respx.get(f"{BASE}/api/households/shopping/lists/l1").mock(
        return_value=httpx.Response(
            200,
            json={
                "id": "l1",
                "name": "Groceries",
                "listItems": [{"id": "i1", "display": "2 lemons", "checked": False}],
            },
        )
    )

    async with Client(build_server(config())) as client:
        result = await client.call_tool("get_shopping_list", {"list_id": "l1"})

    body = data(result)
    assert body["count"] == 1
    assert body["items"] == [{"item_id": "i1", "item": "2 lemons", "checked": False}]


@respx.mock
async def test_get_shopping_list_reports_an_unknown_id():
    respx.get(f"{BASE}/api/households/shopping/lists/ghost").mock(return_value=httpx.Response(404))

    async with Client(build_server(config())) as client:
        with pytest.raises(ToolError, match="'ghost' not found"):
            await client.call_tool("get_shopping_list", {"list_id": "ghost"})


@respx.mock
async def test_create_shopping_list_sends_the_name():
    created = respx.post(f"{BASE}/api/households/shopping/lists").mock(
        return_value=httpx.Response(201, json={"id": "l1", "name": "Groceries"})
    )

    async with Client(build_server(config())) as client:
        result = await client.call_tool("create_shopping_list", {"name": "Groceries"})

    assert json.loads(created.calls.last.request.content) == {"name": "Groceries"}
    assert data(result) == {"list_id": "l1", "name": "Groceries"}


@respx.mock
async def test_add_shopping_item_sends_quantity_zero_so_display_is_plain_text():
    created = respx.post(f"{BASE}/api/households/shopping/items").mock(
        return_value=httpx.Response(
            201,
            json={
                "createdItems": [{"id": "i1", "display": "2 lemons", "checked": False}],
                "updatedItems": [],
                "deletedItems": [],
            },
        )
    )

    async with Client(build_server(config())) as client:
        result = await client.call_tool("add_shopping_item", {"list_id": "l1", "item": "2 lemons"})

    assert json.loads(created.calls.last.request.content) == {
        "shoppingListId": "l1",
        "note": "2 lemons",
        "quantity": 0,
    }
    assert data(result) == {"item_id": "i1", "item": "2 lemons", "checked": False}


@respx.mock
async def test_add_shopping_item_returns_the_row_when_mealie_merges_it():
    # Adding an item identical to an unchecked one already on the list merges
    # the two. The row is in updatedItems and createdItems is empty; the write
    # still succeeded, so this must not read as an IndexError.
    respx.post(f"{BASE}/api/households/shopping/items").mock(
        return_value=httpx.Response(
            201,
            json={
                "createdItems": [],
                "updatedItems": [{"id": "i1", "display": "milk", "checked": False}],
                "deletedItems": [],
            },
        )
    )

    async with Client(build_server(config())) as client:
        result = await client.call_tool("add_shopping_item", {"list_id": "l1", "item": "milk"})

    assert data(result) == {"item_id": "i1", "item": "milk", "checked": False}


@respx.mock
async def test_update_shopping_item_merges_onto_the_current_row():
    respx.get(f"{BASE}/api/households/shopping/items/i1").mock(
        return_value=httpx.Response(
            200,
            json={"id": "i1", "shoppingListId": "l1", "note": "2 lemons", "checked": False},
        )
    )
    put = respx.put(f"{BASE}/api/households/shopping/items/i1").mock(
        return_value=httpx.Response(
            200,
            json={"updatedItems": [{"id": "i1", "display": "2 lemons", "checked": True}]},
        )
    )

    async with Client(build_server(config())) as client:
        result = await client.call_tool("update_shopping_item", {"item_id": "i1", "checked": True})

    body = json.loads(put.calls.last.request.content)
    assert body == {"id": "i1", "shoppingListId": "l1", "note": "2 lemons", "checked": True}
    assert data(result) == {"item_id": "i1", "item": "2 lemons", "checked": True}


@respx.mock
async def test_update_shopping_item_rewrites_text_with_quantity_zero():
    # Same reason as add_shopping_item: a quantity Mealie can render would turn
    # "3 limes" into "1 3 limes" in the display it computes.
    respx.get(f"{BASE}/api/households/shopping/items/i1").mock(
        return_value=httpx.Response(
            200,
            json={"id": "i1", "shoppingListId": "l1", "note": "2 lemons", "quantity": 1},
        )
    )
    put = respx.put(f"{BASE}/api/households/shopping/items/i1").mock(
        return_value=httpx.Response(
            200, json={"updatedItems": [{"id": "i1", "display": "3 limes"}]}
        )
    )

    async with Client(build_server(config())) as client:
        result = await client.call_tool(
            "update_shopping_item", {"item_id": "i1", "item": "3 limes"}
        )

    body = json.loads(put.calls.last.request.content)
    assert body["note"] == "3 limes"
    assert body["quantity"] == 0
    assert data(result)["item"] == "3 limes"


@respx.mock
async def test_update_shopping_item_replacing_recipe_text_clears_food_and_unit():
    # A recipe-derived item keeps structured food and unit fields. Leaving them
    # in place makes Mealie render "Onion 2 lemons" for the replacement text.
    respx.get(f"{BASE}/api/households/shopping/items/i1").mock(
        return_value=httpx.Response(
            200,
            json={
                "id": "i1",
                "shoppingListId": "l1",
                "note": "2 cup Onion",
                "quantity": 2,
                "food": {"id": "f1", "name": "Onion"},
                "foodId": "f1",
                "unit": {"id": "u1", "name": "cup"},
                "unitId": "u1",
                "recipeReferences": [{"recipeId": "r1"}],
                "checked": False,
            },
        )
    )
    put = respx.put(f"{BASE}/api/households/shopping/items/i1").mock(
        return_value=httpx.Response(
            200, json={"updatedItems": [{"id": "i1", "display": "2 lemons", "checked": False}]}
        )
    )

    async with Client(build_server(config())) as client:
        result = await client.call_tool(
            "update_shopping_item", {"item_id": "i1", "item": "2 lemons"}
        )

    body = json.loads(put.calls.last.request.content)
    assert body["note"] == "2 lemons"
    assert body["quantity"] == 0
    for key in ("food", "foodId", "unit", "unitId"):
        assert key not in body
    assert data(result)["item"] == "2 lemons"


@respx.mock
async def test_update_shopping_item_checking_keeps_the_recipe_food_and_unit():
    # checked is not a text replacement; the structured ingredient must stay.
    respx.get(f"{BASE}/api/households/shopping/items/i1").mock(
        return_value=httpx.Response(
            200,
            json={
                "id": "i1",
                "shoppingListId": "l1",
                "note": "2 cup Onion",
                "quantity": 2,
                "food": {"id": "f1", "name": "Onion"},
                "foodId": "f1",
                "unit": {"id": "u1", "name": "cup"},
                "unitId": "u1",
                "checked": False,
            },
        )
    )
    put = respx.put(f"{BASE}/api/households/shopping/items/i1").mock(
        return_value=httpx.Response(
            200, json={"updatedItems": [{"id": "i1", "display": "2 cup Onion", "checked": True}]}
        )
    )

    async with Client(build_server(config())) as client:
        await client.call_tool("update_shopping_item", {"item_id": "i1", "checked": True})

    body = json.loads(put.calls.last.request.content)
    assert body["foodId"] == "f1"
    assert body["unitId"] == "u1"
    assert body["note"] == "2 cup Onion"
    assert body["checked"] is True


async def test_update_shopping_item_refuses_a_call_that_changes_nothing():
    async with Client(build_server(config())) as client:
        with pytest.raises(ToolError, match="at least one field"):
            await client.call_tool("update_shopping_item", {"item_id": "i1"})


@respx.mock
async def test_delete_shopping_item():
    respx.delete(f"{BASE}/api/households/shopping/items/i1").mock(
        return_value=httpx.Response(200, json={"message": "ok", "error": False})
    )

    async with Client(build_server(config())) as client:
        result = await client.call_tool("delete_shopping_item", {"item_id": "i1"})

    assert data(result) == {"deleted": "i1"}


@respx.mock
async def test_add_recipe_to_shopping_list_resolves_the_slug():
    respx.get(f"{BASE}/api/recipes/roast").mock(
        return_value=httpx.Response(200, json={"id": "r1", "slug": "roast"})
    )
    post = respx.post(f"{BASE}/api/households/shopping/lists/l1/recipe").mock(
        return_value=httpx.Response(200, json={"id": "l1", "name": "Groceries"})
    )

    async with Client(build_server(config())) as client:
        await client.call_tool(
            "add_recipe_to_shopping_list", {"list_id": "l1", "recipe_slug": "roast", "quantity": 2}
        )

    # The list endpoint: /recipe/{id} is deprecated in Mealie.
    assert json.loads(post.calls.last.request.content) == [
        {"recipeId": "r1", "recipeIncrementQuantity": 2}
    ]


@respx.mock
async def test_add_recipe_to_shopping_list_sends_many_recipes_in_one_request():
    respx.get(f"{BASE}/api/recipes/roast").mock(
        return_value=httpx.Response(200, json={"id": "r1", "slug": "roast"})
    )
    respx.get(f"{BASE}/api/recipes/stew").mock(
        return_value=httpx.Response(200, json={"id": "r2", "slug": "stew"})
    )
    post = respx.post(f"{BASE}/api/households/shopping/lists/l1/recipe").mock(
        return_value=httpx.Response(
            200, json={"id": "l1", "name": "Groceries", "listItems": [{}, {}, {}]}
        )
    )

    async with Client(build_server(config())) as client:
        result = await client.call_tool(
            "add_recipe_to_shopping_list", {"list_id": "l1", "recipe_slug": ["roast", "stew"]}
        )

    assert post.call_count == 1
    assert json.loads(post.calls.last.request.content) == [
        {"recipeId": "r1", "recipeIncrementQuantity": 1},
        {"recipeId": "r2", "recipeIncrementQuantity": 1},
    ]
    assert data(result)["count"] == 3


@respx.mock
async def test_add_recipe_to_shopping_list_writes_nothing_when_a_slug_is_unknown():
    # A typo must fail the call, not leave a list with half the week on it.
    respx.get(f"{BASE}/api/recipes/roast").mock(
        return_value=httpx.Response(200, json={"id": "r1", "slug": "roast"})
    )
    respx.get(f"{BASE}/api/recipes/ghost").mock(return_value=httpx.Response(404))
    post = respx.post(f"{BASE}/api/households/shopping/lists/l1/recipe")

    async with Client(build_server(config())) as client:
        with pytest.raises(ToolError, match="'ghost' not found"):
            await client.call_tool(
                "add_recipe_to_shopping_list",
                {"list_id": "l1", "recipe_slug": ["roast", "ghost"]},
            )

    assert not post.called


@respx.mock
async def test_add_shopping_item_sends_a_list_in_one_bulk_request():
    created = respx.post(f"{BASE}/api/households/shopping/items/create-bulk").mock(
        return_value=httpx.Response(
            201,
            json={
                "createdItems": [
                    {"id": "i1", "display": "2 lemons", "checked": False},
                    {"id": "i2", "display": "1 bunch cilantro", "checked": False},
                ],
                "updatedItems": [],
                "deletedItems": [],
            },
        )
    )

    async with Client(build_server(config())) as client:
        result = await client.call_tool(
            "add_shopping_item", {"list_id": "l1", "item": ["2 lemons", "1 bunch cilantro"]}
        )

    assert json.loads(created.calls.last.request.content) == [
        {"shoppingListId": "l1", "note": "2 lemons", "quantity": 0},
        {"shoppingListId": "l1", "note": "1 bunch cilantro", "quantity": 0},
    ]
    assert data(result) == {
        "items": [
            {"item_id": "i1", "item": "2 lemons", "checked": False},
            {"item_id": "i2", "item": "1 bunch cilantro", "checked": False},
        ],
        "count": 2,
    }


@respx.mock
async def test_add_shopping_item_counts_merged_items_in_a_batch():
    # A batch can contain both new rows and merges into rows already there.
    respx.post(f"{BASE}/api/households/shopping/items/create-bulk").mock(
        return_value=httpx.Response(
            201,
            json={
                "createdItems": [{"id": "i2", "display": "1 bunch cilantro"}],
                "updatedItems": [{"id": "i1", "display": "milk", "checked": False}],
                "deletedItems": [],
            },
        )
    )

    async with Client(build_server(config())) as client:
        result = await client.call_tool(
            "add_shopping_item", {"list_id": "l1", "item": ["milk", "1 bunch cilantro"]}
        )

    assert data(result)["count"] == 2
    assert {item["item_id"] for item in data(result)["items"]} == {"i1", "i2"}


@pytest.mark.parametrize(
    ("tool", "args", "match"),
    [
        ("add_shopping_item", {"list_id": "l1", "item": []}, "item is empty"),
        ("delete_shopping_item", {"item_id": []}, "item_id is empty"),
        ("add_recipe_to_shopping_list", {"list_id": "l1", "recipe_slug": []}, "is empty"),
        ("add_shopping_item", {"list_id": "l1", "item": ["x"] * 101}, "cap is 100"),
    ],
)
async def test_shopping_batches_refuse_empty_and_oversized_lists(tool, args, match):
    async with Client(build_server(config())) as client:
        with pytest.raises(ToolError, match=match):
            await client.call_tool(tool, args)


@respx.mock
async def test_delete_shopping_item_deletes_a_list_in_one_request():
    delete = respx.delete(f"{BASE}/api/households/shopping/items").mock(
        return_value=httpx.Response(200, json={"message": "ok", "error": False})
    )

    async with Client(build_server(config())) as client:
        result = await client.call_tool("delete_shopping_item", {"item_id": ["i1", "i2"]})

    assert delete.calls.last.request.url.params.get_list("ids") == ["i1", "i2"]
    assert data(result) == {"deleted": ["i1", "i2"], "count": 2}


@respx.mock
async def test_delete_shopping_list_refuses_a_mismatched_confirmation():
    delete = respx.delete(f"{BASE}/api/households/shopping/lists/l1")

    async with Client(build_server(config())) as client:
        with pytest.raises(ToolError, match="does not match"):
            await client.call_tool(
                "delete_shopping_list", {"list_id": "l1", "confirm_list_id": "l2"}
            )

    assert not delete.called


@respx.mock
async def test_delete_shopping_list():
    delete = respx.delete(f"{BASE}/api/households/shopping/lists/l1").mock(
        return_value=httpx.Response(200, json={"id": "l1"})
    )

    async with Client(build_server(config())) as client:
        result = await client.call_tool(
            "delete_shopping_list", {"list_id": "l1", "confirm_list_id": "l1"}
        )

    assert delete.called
    assert data(result) == {"deleted": "l1"}


@respx.mock
async def test_suggest_recipes_resolves_names_to_ids_and_lists_what_is_missing():
    respx.get(f"{BASE}/api/foods").mock(
        return_value=httpx.Response(200, json={"items": [{"id": "f1", "name": "Rice"}]})
    )
    respx.get(f"{BASE}/api/organizers/tools").mock(
        return_value=httpx.Response(200, json={"items": [{"id": "t1", "name": "Wok"}]})
    )
    suggestions = respx.get(f"{BASE}/api/recipes/suggestions").mock(
        return_value=httpx.Response(
            200,
            json={
                "items": [
                    {
                        "recipe": {"slug": "fried-rice", "name": "Fried Rice"},
                        "missingFoods": [{"name": "Egg"}],
                        "missingTools": [],
                    }
                ]
            },
        )
    )

    async with Client(build_server(config())) as client:
        result = await client.call_tool("suggest_recipes", {"foods": ["rice"], "tools": ["wok"]})

    params = suggestions.calls.last.request.url.params
    assert params["foods"] == "f1"
    assert params["tools"] == "t1"
    item = data(result)["items"][0]
    assert item["slug"] == "fried-rice"
    assert item["missing_foods"] == ["Egg"]
    assert "missing_tools" not in item or item["missing_tools"] == []


@respx.mock
async def test_suggest_recipes_keeps_known_foods_when_one_is_unknown():
    respx.get(f"{BASE}/api/foods").mock(
        return_value=httpx.Response(200, json={"items": [{"id": "f1", "name": "Rice"}]})
    )
    suggestions = respx.get(f"{BASE}/api/recipes/suggestions").mock(
        return_value=httpx.Response(200, json={"items": []})
    )

    async with Client(build_server(config())) as client:
        result = await client.call_tool(
            "suggest_recipes", {"foods": ["rice", "sumac"], "limit": 500}
        )

    params = suggestions.calls.last.request.url.params
    assert params["foods"] == "f1"
    assert params["limit"] == "100"
    assert "sumac" in data(result)["note"]


@respx.mock
async def test_set_recipe_image_sends_the_url_without_importing_tags():
    route = respx.post(f"{BASE}/api/recipes/stew/image").mock(
        return_value=httpx.Response(200, json={})
    )

    async with Client(build_server(config())) as client:
        result = await client.call_tool(
            "set_recipe_image", {"slug": "stew", "url": "https://example.com/stew.jpg"}
        )

    body = json.loads(route.calls.last.request.content)
    assert body == {"url": "https://example.com/stew.jpg", "includeTags": False}
    assert data(result) == {"slug": "stew", "image_url": "https://example.com/stew.jpg"}


@respx.mock
async def test_set_recipe_image_reports_an_unknown_slug():
    respx.post(f"{BASE}/api/recipes/ghost/image").mock(return_value=httpx.Response(404))

    async with Client(build_server(config())) as client:
        with pytest.raises(ToolError, match="'ghost' not found"):
            await client.call_tool(
                "set_recipe_image", {"slug": "ghost", "url": "https://example.com/x.jpg"}
            )


@respx.mock
async def test_parse_ingredients_defaults_to_nlp():
    route = respx.post(f"{BASE}/api/parser/ingredients").mock(
        return_value=httpx.Response(200, json=[])
    )

    async with Client(build_server(config())) as client:
        await client.call_tool("parse_ingredients", {"lines": ["2 cups flour"]})

    body = json.loads(route.calls.last.request.read())
    assert body == {"ingredients": ["2 cups flour"], "parser": "nlp"}


@respx.mock
async def test_parse_ingredients_sends_the_given_parser():
    route = respx.post(f"{BASE}/api/parser/ingredients").mock(
        return_value=httpx.Response(200, json=[])
    )

    async with Client(build_server(config())) as client:
        await client.call_tool("parse_ingredients", {"lines": ["2 cups flour"], "parser": "brute"})

    body = json.loads(route.calls.last.request.read())
    assert body["parser"] == "brute"


async def test_parse_ingredients_rejects_an_unknown_parser():
    async with Client(build_server(config())) as client:
        with pytest.raises(ToolError, match="parser must be one of"):
            await client.call_tool(
                "parse_ingredients", {"lines": ["2 cups flour"], "parser": "gpt5"}
            )


async def test_read_only_taxonomy_description_does_not_advertise_writes():
    async with Client(build_server(config(read_only=True))) as client:
        tool = next(t for t in await client.list_tools() if t.name == "manage_taxonomy")

    assert "read-only" in tool.description
    # The write actions may be named as refused, but never as callable.
    for how_to_write in ("needs name", "needs item_id", "data may carry", "items batches"):
        assert how_to_write not in tool.description


async def test_taxonomy_description_documents_writes_when_writable():
    async with Client(build_server(config())) as client:
        tool = next(t for t in await client.list_tools() if t.name == "manage_taxonomy")

    assert "merge" in tool.description and "read-only" not in tool.description


@respx.mock
async def test_taxonomy_delete_points_a_409_at_merge():
    # A food on a shopping list cannot be deleted at all; the raw
    # ForeignKeyViolation says nothing about the way out.
    respx.delete(f"{BASE}/api/foods/f1").mock(
        return_value=httpx.Response(409, json={"detail": "ForeignKeyViolation"})
    )

    async with Client(build_server(config())) as client:
        with pytest.raises(ToolError) as exc:
            await client.call_tool(
                "manage_taxonomy",
                {"resource": "foods", "action": "delete", "item_id": "f1"},
            )

    assert "still referenced" in str(exc.value)
    assert "merge" in str(exc.value)


@respx.mock
async def test_get_recipe_cannot_escape_the_recipe_endpoint():
    users = respx.get(f"{BASE}/api/users/self").mock(
        return_value=httpx.Response(200, json={"id": "1", "email": "me@test"})
    )

    async with Client(build_server(config(read_only=True))) as client:
        with pytest.raises(ToolError, match="single path segment"):
            await client.call_tool("get_recipe", {"slug": "../users/self"})

    assert users.call_count == 0


@respx.mock
@pytest.mark.parametrize("read_only", [False, True])
async def test_a_literal_slash_in_a_slug_cannot_reach_another_route(read_only):
    timeline = respx.get(f"{BASE}/api/recipes/timeline/events").mock(
        return_value=httpx.Response(200, json={"items": [], "total": 0})
    )

    async with Client(build_server(config(read_only=read_only))) as client:
        with pytest.raises(ToolError, match="single path segment"):
            await client.call_tool("get_recipe", {"slug": "timeline/events"})

    assert not timeline.called


@pytest.mark.parametrize(
    ("tool", "args"),
    [
        ("get_shopping_list", {"list_id": "a/b"}),
        ("update_shopping_item", {"item_id": "a/b", "checked": True}),
        ("delete_shopping_item", {"item_id": "a/b"}),
        ("add_recipe_to_shopping_list", {"list_id": "a/b", "recipe_slug": "roast"}),
        ("delete_shopping_list", {"list_id": "a/b", "confirm_list_id": "a/b"}),
        ("get_recipe_comments", {"slug": "a/b"}),
        ("mark_recipe_made", {"slug": "a/b"}),
        ("rate_recipe", {"slug": "a/b", "rating": 3}),
        ("delete_recipe_comment", {"comment_id": "a/b"}),
        ("update_meal_plan_entry", {"entry_id": "a/b", "title": "x"}),
        ("delete_meal_plan_entry", {"entry_id": "a/b"}),
        ("update_cookbook", {"cookbook_id": "a/b", "name": "X"}),
        ("delete_cookbook", {"cookbook_id": "a/b"}),
        ("delete_recipe", {"slug": "a/b", "confirm_slug": "a/b"}),
        ("duplicate_recipe", {"slug": "a/b"}),
        ("set_recipe_image", {"slug": "a/b", "url": "https://example.com/x.jpg"}),
        ("get_recipe_timeline", {"slug": "a/b"}),
        ("manage_taxonomy", {"resource": "foods", "action": "delete", "item_id": "a/b"}),
    ],
)
async def test_interpolated_identifiers_are_one_path_segment(tool, args):
    async with Client(build_server(config())) as client:
        with pytest.raises(ToolError, match="single path segment"):
            await client.call_tool(tool, args)


@respx.mock
async def test_check_recipe_links_never_probes_a_loopback_source():
    respx.get(f"{BASE}/api/recipes").mock(
        return_value=httpx.Response(
            200,
            json={
                "items": [
                    {
                        "slug": "internal",
                        "name": "Internal",
                        "orgURL": "http://127.0.0.1:12345/internal",
                        "image": "1",
                    }
                ],
                "total": 1,
            },
        )
    )
    internal = respx.head("http://127.0.0.1:12345/internal").mock(return_value=httpx.Response(200))

    async with Client(build_server(config())) as client:
        result = await client.call_tool("check_recipe_links", {})

    assert internal.call_count == 0
    assert data(result)["broken_sources"] == []
    assert [u["slug"] for u in data(result)["unverified_sources"]] == ["internal"]


class _RecordingNetworkBackend:
    """Stands in for httpcore's network backend and records what it dials."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, int]] = []

    async def connect_tcp(self, host, port, timeout=None, local_address=None, socket_options=None):
        self.calls.append((host, port))
        return object()

    async def connect_unix_socket(self, path, timeout=None, socket_options=None):
        raise AssertionError("the source-link checker never uses unix sockets")

    async def sleep(self, seconds):
        return None


async def test_link_backend_dials_the_validated_address_not_the_hostname(monkeypatch):
    # The regression: validation resolved once and httpx resolved the name a
    # second time. The backend must resolve once and connect to that answer.
    lookups: list[str] = []

    async def lookup(host):
        lookups.append(host)
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 0))]

    monkeypatch.setattr(library, "_lookup", lookup)
    inner = _RecordingNetworkBackend()
    backend = library._PinnedBackend(inner)

    await backend.connect_tcp("rebind.test", 443)

    assert lookups == ["rebind.test"]
    assert inner.calls == [("93.184.216.34", 443)]


async def test_link_backend_refuses_a_non_global_address_without_dialing(monkeypatch):
    async def lookup(host):
        return [
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 0)),
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", 0)),
        ]

    monkeypatch.setattr(library, "_lookup", lookup)
    inner = _RecordingNetworkBackend()

    with pytest.raises(httpcore.ConnectError, match="not globally routable"):
        await library._PinnedBackend(inner).connect_tcp("rebind.test", 443)

    assert inner.calls == []


async def test_link_client_actually_routes_through_the_pinned_backend(monkeypatch):
    # _PinnedTransport swaps a private httpcore attribute; if httpcore renames
    # it the swap silently does nothing. Go through the real client to prove it.
    async def lookup(host):
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", 0))]

    monkeypatch.setattr(library, "_lookup", lookup)

    async with library._link_client() as http:
        with pytest.raises(httpx.ConnectError, match="not globally routable"):
            await http.head("http://rebind.test/")


async def test_link_backend_fails_closed_when_resolution_fails(monkeypatch):
    async def lookup(host):
        raise OSError("no such host")

    monkeypatch.setattr(library, "_lookup", lookup)
    inner = _RecordingNetworkBackend()

    with pytest.raises(httpcore.ConnectError, match="could not resolve"):
        await library._PinnedBackend(inner).connect_tcp("gone.test", 443)

    assert inner.calls == []


async def test_routable_fails_closed_when_resolution_fails(monkeypatch):
    async def lookup(host):
        raise OSError("no such host")

    monkeypatch.setattr(library, "_lookup", lookup)

    assert await library._routable("https://gone.test/r") is False


@respx.mock
async def test_probe_falls_back_to_get_when_the_host_refuses_head(monkeypatch):
    async def public_addresses(host):
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 0))]

    monkeypatch.setattr(library, "_lookup", public_addresses)
    head = respx.head("https://site.test/r").mock(return_value=httpx.Response(405))
    get = respx.get("https://site.test/r").mock(return_value=httpx.Response(200))

    async with library._link_client() as http:
        result = await library._probe(http, "https://site.test/r")

    assert result == {"status": 200}
    assert head.called
    assert get.called


@respx.mock
async def test_probe_blocks_a_redirect_to_loopback_without_requesting_it(monkeypatch):
    async def mixed_addresses(host):
        address = "93.184.216.34" if host == "site.test" else "127.0.0.1"
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (address, 0))]

    monkeypatch.setattr(library, "_lookup", mixed_addresses)
    respx.head("https://site.test/r").mock(
        return_value=httpx.Response(302, headers={"location": "http://127.0.0.1:12345/internal"})
    )
    internal = respx.head("http://127.0.0.1:12345/internal").mock(return_value=httpx.Response(200))

    async with library._link_client() as http:
        result = await library._probe(http, "https://site.test/r")

    assert result == {"status": None, "error": library.BLOCKED}
    assert not internal.called


@respx.mock
async def test_create_recipe_rejects_a_malformed_ingredient_before_writing():
    created = respx.post(f"{BASE}/api/recipes").mock(return_value=httpx.Response(201, json="stub"))

    async with Client(build_server(config())) as client:
        with pytest.raises(ToolError, match="neither text lines nor objects"):
            await client.call_tool("create_recipe", {"name": "Stub", "ingredients": [42]})

    assert created.call_count == 0


# --------------------------------------------------------------- feedback


@respx.mock
async def test_get_recipe_timeline_resolves_the_slug_and_shapes_events():
    respx.get(f"{BASE}/api/recipes/roast").mock(
        return_value=httpx.Response(200, json={"id": "r1", "slug": "roast"})
    )
    events = respx.get(f"{BASE}/api/recipes/timeline/events").mock(
        return_value=httpx.Response(
            200,
            json={
                "items": [
                    {
                        "id": "e1",
                        "timestamp": "2026-09-11T12:00:00Z",
                        "subject": "roast",
                        "eventMessage": "cooked",
                        "eventType": "system",
                    }
                ],
                "total": 1,
            },
        )
    )

    async with Client(build_server(config())) as client:
        result = await client.call_tool("get_recipe_timeline", {"slug": "roast"})

    assert events.calls.last.request.url.params["queryFilter"] == "recipeId=r1"
    assert data(result)["items"] == [
        {
            "event_id": "e1",
            "timestamp": "2026-09-11T12:00:00Z",
            "subject": "roast",
            "message": "cooked",
            "type": "system",
        }
    ]


@respx.mock
async def test_get_recipe_rating_returns_the_callers_own_rating():
    respx.get(f"{BASE}/api/recipes/roast").mock(
        return_value=httpx.Response(200, json={"id": "r1", "slug": "roast"})
    )
    respx.get(f"{BASE}/api/users/self/ratings/r1").mock(
        return_value=httpx.Response(200, json={"recipeId": "r1", "rating": 4, "isFavorite": True})
    )

    async with Client(build_server(config())) as client:
        result = await client.call_tool("get_recipe_rating", {"slug": "roast"})

    assert data(result) == {"slug": "roast", "rating": 4, "favorite": True}


@respx.mock
async def test_get_recipe_rating_reports_an_unrated_recipe_as_unrated():
    # Mealie 404s the rating row a user has never written.
    respx.get(f"{BASE}/api/recipes/roast").mock(
        return_value=httpx.Response(200, json={"id": "r1", "slug": "roast"})
    )
    respx.get(f"{BASE}/api/users/self/ratings/r1").mock(
        return_value=httpx.Response(404, json={"detail": {"message": "User has not rated"}})
    )

    async with Client(build_server(config())) as client:
        result = await client.call_tool("get_recipe_rating", {"slug": "roast"})

    assert data(result) == {"slug": "roast", "rating": None, "favorite": None}


@respx.mock
async def test_get_recipe_comments_shapes_the_bare_list():
    respx.get(f"{BASE}/api/recipes/roast/comments").mock(
        return_value=httpx.Response(
            200,
            json=[
                {
                    "id": "c1",
                    "text": "great",
                    "createdAt": "2026-09-11T12:00:00Z",
                    "user": {"id": "u1", "username": "mo", "fullName": "Mo"},
                }
            ],
        )
    )

    async with Client(build_server(config())) as client:
        result = await client.call_tool("get_recipe_comments", {"slug": "roast"})

    assert data(result) == {
        "items": [
            {
                "comment_id": "c1",
                "text": "great",
                "author": "Mo",
                "created_at": "2026-09-11T12:00:00Z",
            }
        ],
        "count": 1,
    }


@respx.mock
async def test_get_recipe_comments_reports_an_unknown_slug():
    respx.get(f"{BASE}/api/recipes/ghost/comments").mock(return_value=httpx.Response(404))

    async with Client(build_server(config())) as client:
        with pytest.raises(ToolError, match="ghost"):
            await client.call_tool("get_recipe_comments", {"slug": "ghost"})


@respx.mock
async def test_mark_recipe_made_defaults_to_now():
    patch = respx.patch(f"{BASE}/api/recipes/roast/last-made").mock(
        return_value=httpx.Response(200, json={})
    )

    from datetime import UTC, datetime

    before = datetime.now(UTC)
    async with Client(build_server(config())) as client:
        result = await client.call_tool("mark_recipe_made", {"slug": "roast"})
    after = datetime.now(UTC)

    sent = json.loads(patch.calls.last.request.content)["timestamp"]
    sent_dt = datetime.strptime(sent, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=UTC)
    # The timestamp is truncated to whole seconds, so it can read a hair
    # before `before` once microseconds are dropped.
    from datetime import timedelta

    assert before - timedelta(seconds=1) <= sent_dt <= after
    assert data(result) == {"slug": "roast", "last_made": sent}


@respx.mock
async def test_mark_recipe_made_accepts_a_plain_date():
    patch = respx.patch(f"{BASE}/api/recipes/roast/last-made").mock(
        return_value=httpx.Response(200, json={})
    )

    from datetime import UTC, datetime

    expected = datetime.combine(date(2026, 1, 2), datetime_time(12)).astimezone(UTC)
    timestamp = expected.strftime("%Y-%m-%dT%H:%M:%SZ")

    async with Client(build_server(config())) as client:
        result = await client.call_tool("mark_recipe_made", {"slug": "roast", "when": "2026-01-02"})

    assert json.loads(patch.calls.last.request.content) == {"timestamp": timestamp}
    assert data(result) == {"slug": "roast", "last_made": timestamp}


@respx.mock
async def test_mark_recipe_made_treats_a_naive_datetime_as_local_time():
    patch = respx.patch(f"{BASE}/api/recipes/roast/last-made").mock(
        return_value=httpx.Response(200, json={})
    )

    from datetime import UTC, datetime

    when = "2026-01-02T09:30:00"
    expected = datetime.fromisoformat(when).astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")

    async with Client(build_server(config())) as client:
        result = await client.call_tool("mark_recipe_made", {"slug": "roast", "when": when})

    assert json.loads(patch.calls.last.request.content) == {"timestamp": expected}
    assert data(result) == {"slug": "roast", "last_made": expected}


@pytest.mark.skipif(not hasattr(time, "tzset"), reason="requires POSIX timezone control")
def test_mark_recipe_made_keeps_a_plain_date_in_utc_plus_14():
    original = os.environ.get("TZ")
    try:
        os.environ["TZ"] = "Pacific/Kiritimati"
        time.tzset()
        assert feedback._timestamp("2026-01-02") == "2026-01-01T22:00:00Z"
    finally:
        if original is None:
            os.environ.pop("TZ", None)
        else:
            os.environ["TZ"] = original
        time.tzset()


async def test_mark_recipe_made_rejects_an_unparseable_when():
    async with Client(build_server(config())) as client:
        with pytest.raises(ToolError, match="ISO date or datetime"):
            await client.call_tool("mark_recipe_made", {"slug": "roast", "when": "not-a-date"})


@respx.mock
async def test_rate_recipe_sends_only_the_given_fields():
    respx.get(f"{BASE}/api/users/self").mock(return_value=httpx.Response(200, json={"id": "u1"}))
    post = respx.post(f"{BASE}/api/users/u1/ratings/roast").mock(
        return_value=httpx.Response(200, json={})
    )

    async with Client(build_server(config())) as client:
        result = await client.call_tool("rate_recipe", {"slug": "roast", "favorite": True})

    assert json.loads(post.calls.last.request.content) == {"isFavorite": True}
    assert data(result) == {"slug": "roast", "favorite": True}


async def test_rate_recipe_refuses_a_call_that_changes_nothing():
    async with Client(build_server(config())) as client:
        with pytest.raises(ToolError, match="at least one field"):
            await client.call_tool("rate_recipe", {"slug": "roast"})


async def test_rate_recipe_rejects_an_out_of_range_rating():
    async with Client(build_server(config())) as client:
        with pytest.raises(ToolError, match="between 0 and 5"):
            await client.call_tool("rate_recipe", {"slug": "roast", "rating": 6})


@respx.mock
async def test_add_recipe_comment_resolves_the_slug():
    respx.get(f"{BASE}/api/recipes/roast").mock(
        return_value=httpx.Response(200, json={"id": "r1", "slug": "roast"})
    )
    post = respx.post(f"{BASE}/api/comments").mock(
        return_value=httpx.Response(
            200,
            json={
                "id": "c1",
                "text": "yum",
                "createdAt": "2026-09-11T12:00:00Z",
                "user": {"id": "u1", "username": "mo"},
            },
        )
    )

    async with Client(build_server(config())) as client:
        result = await client.call_tool("add_recipe_comment", {"slug": "roast", "text": "yum"})

    assert json.loads(post.calls.last.request.content) == {"recipeId": "r1", "text": "yum"}
    assert data(result) == {
        "comment_id": "c1",
        "text": "yum",
        "author": "mo",
        "created_at": "2026-09-11T12:00:00Z",
    }


@respx.mock
async def test_delete_recipe_comment():
    respx.delete(f"{BASE}/api/comments/c1").mock(
        return_value=httpx.Response(200, json={"message": "Comment deleted", "error": False})
    )

    async with Client(build_server(config())) as client:
        result = await client.call_tool("delete_recipe_comment", {"comment_id": "c1"})

    assert data(result) == {"deleted": "c1"}


# ------------------------------------------------------- Mealie 3.29 and 3.30


@respx.mock
async def test_get_recipe_reads_last_made_from_the_household_on_3_30():
    # 3.30 dropped lastMade from the recipe body; the household view kept it.
    respx.get(f"{BASE}/api/recipes/roast").mock(
        return_value=httpx.Response(200, json={"slug": "roast", "name": "Roast"})
    )
    respx.get(f"{BASE}/api/households/self/recipes/roast").mock(
        return_value=httpx.Response(
            200, json={"recipeId": "r1", "lastMade": "2026-01-02T00:00:00Z"}
        )
    )

    async with Client(build_server(config())) as client:
        result = await client.call_tool("get_recipe", {"slug": "roast"})

    assert data(result)["last_made"] == "2026-01-02T00:00:00Z"


@respx.mock
async def test_get_recipe_still_answers_when_the_household_view_fails():
    respx.get(f"{BASE}/api/recipes/roast").mock(
        return_value=httpx.Response(200, json={"slug": "roast", "name": "Roast"})
    )
    respx.get(f"{BASE}/api/households/self/recipes/roast").mock(return_value=httpx.Response(404))

    async with Client(build_server(config())) as client:
        result = await client.call_tool("get_recipe", {"slug": "roast"})

    assert data(result) == {"name": "Roast", "slug": "roast"}


@respx.mock
async def test_get_recipe_skips_the_household_view_when_last_made_is_not_wanted():
    respx.get(f"{BASE}/api/recipes/roast").mock(
        return_value=httpx.Response(200, json={"slug": "roast", "name": "Roast"})
    )
    household = respx.get(f"{BASE}/api/households/self/recipes/roast")

    async with Client(build_server(config())) as client:
        await client.call_tool("get_recipe", {"slug": "roast", "fields": ["name"]})

    assert not household.called


@respx.mock
async def test_update_recipe_writes_cook_time_where_mealie_shows_it_and_clears_old_seconds():
    # Mealie's "Cook Time" is performTime, and 3.29+ prefers a stored duration
    # over text, so new text next to the old seconds would never show.
    respx.get(f"{BASE}/api/recipes/roast").mock(
        return_value=httpx.Response(
            200,
            json={"slug": "roast", "prepTimeSeconds": 600, "performTimeSeconds": 1800},
        )
    )
    patch = respx.patch(f"{BASE}/api/recipes/roast").mock(
        return_value=httpx.Response(200, json={"slug": "roast"})
    )

    async with Client(build_server(config())) as client:
        await client.call_tool(
            "update_recipe", {"slug": "roast", "prep_time": "15 minutes", "cook_time": "1 hour"}
        )

    assert json.loads(patch.calls.last.request.content) == {
        "prepTime": "15 minutes",
        "prepTimeSeconds": None,
        "performTime": "1 hour",
        "performTimeSeconds": None,
    }


@respx.mock
async def test_search_max_total_minutes_filters_on_seconds_quickest_first():
    search = respx.get(f"{BASE}/api/recipes").mock(
        return_value=httpx.Response(200, json={"items": [], "total": 0})
    )

    async with Client(build_server(config())) as client:
        await client.call_tool("search_recipes", {"max_total_minutes": 30})

    params = search.calls.last.request.url.params
    assert params["queryFilter"] == "totalTimeSeconds <= 1800"
    assert params["orderBy"] == "totalTimeSeconds"
    assert params["orderDirection"] == "asc"


@respx.mock
async def test_search_max_total_minutes_names_the_version_it_needs():
    respx.get(f"{BASE}/api/recipes").mock(
        return_value=httpx.Response(
            400, json={"detail": "invalid attribute string: 'total_time_seconds' does not exist"}
        )
    )

    async with Client(build_server(config())) as client:
        with pytest.raises(ToolError, match=r"needs Mealie 3\.29"):
            await client.call_tool("search_recipes", {"max_total_minutes": 30})


@respx.mock
async def test_get_meal_plan_asks_for_week_long_entries():
    plan = respx.get(f"{BASE}/api/households/mealplans").mock(
        return_value=httpx.Response(
            200,
            json={
                "items": [
                    {
                        "id": 1,
                        "date": "2026-11-09",
                        "endDate": "2026-11-15",
                        "entryType": "dinner",
                        "title": "Lasagna",
                    }
                ],
                "total": 1,
            },
        )
    )

    async with Client(build_server(config())) as client:
        result = await client.call_tool(
            "get_meal_plan", {"start_date": "2026-11-09", "end_date": "2026-11-15"}
        )

    assert plan.calls.last.request.url.params["include_week_entries"] == "true"
    assert data(result)["items"][0]["end_date"] == "2026-11-15"


@respx.mock
async def test_add_meal_plan_entry_sends_end_date_and_scale():
    post = respx.post(f"{BASE}/api/households/mealplans").mock(
        return_value=httpx.Response(
            201,
            json={
                "id": 1,
                "date": "2026-11-09",
                "endDate": "2026-11-15",
                "entryType": "dinner",
                "title": "Lasagna",
                "recipeScale": 2.0,
            },
        )
    )

    async with Client(build_server(config())) as client:
        result = await client.call_tool(
            "add_meal_plan_entry",
            {"date": "2026-11-09", "end_date": "2026-11-15", "title": "Lasagna", "scale": 2},
        )

    assert json.loads(post.calls.last.request.content) == {
        "date": "2026-11-09",
        "entryType": "dinner",
        "endDate": "2026-11-15",
        "recipeScale": 2,
        "title": "Lasagna",
    }
    assert data(result)["scale"] == 2.0


async def test_add_meal_plan_entry_refuses_a_non_positive_scale():
    async with Client(build_server(config())) as client:
        with pytest.raises(ToolError, match="scale must be above 0"):
            await client.call_tool(
                "add_meal_plan_entry", {"date": "2026-11-09", "title": "x", "scale": 0}
            )


@respx.mock
async def test_update_meal_plan_entry_sets_the_scale():
    respx.get(f"{BASE}/api/households/mealplans/e1").mock(
        return_value=httpx.Response(
            200, json={"id": "e1", "date": "2026-11-09", "entryType": "dinner", "title": "x"}
        )
    )
    put = respx.put(f"{BASE}/api/households/mealplans/e1").mock(
        return_value=httpx.Response(200, json={"id": "e1", "date": "2026-11-09"})
    )

    async with Client(build_server(config())) as client:
        await client.call_tool("update_meal_plan_entry", {"entry_id": "e1", "scale": 1.5})

    assert json.loads(put.calls.last.request.content)["recipeScale"] == 1.5


@respx.mock
async def test_taxonomy_merge_posts_tools_with_their_id_keys():
    merge = respx.post(f"{BASE}/api/organizers/tools/merge").mock(
        return_value=httpx.Response(200, json={"id": "k2", "name": "Skillet", "slug": "skillet"})
    )

    async with Client(build_server(config())) as client:
        result = await client.call_tool(
            "manage_taxonomy",
            {"resource": "tools", "action": "merge", "item_id": "k1", "merge_into": "k2"},
        )

    assert merge.calls.last.request.read() == b'{"fromId":"k1","toId":"k2"}'
    assert data(result)["into"] == "k2"


@respx.mock
async def test_taxonomy_merge_of_labels_names_the_version_it_needs():
    # Before 3.30 the path only matches /labels/{item_id}, which has no POST.
    respx.post(f"{BASE}/api/groups/labels/merge").mock(
        return_value=httpx.Response(405, json={"detail": "Method Not Allowed"})
    )

    async with Client(build_server(config())) as client:
        with pytest.raises(ToolError, match=r"needs Mealie 3\.30"):
            await client.call_tool(
                "manage_taxonomy",
                {"resource": "labels", "action": "merge", "item_id": "l1", "merge_into": "l2"},
            )


@respx.mock
async def test_library_stats_uses_mealies_own_counts_instead_of_sweeping():
    recipes = respx.get(f"{BASE}/api/recipes")
    respx.get(f"{BASE}/api/foods").mock(
        return_value=httpx.Response(
            200,
            json={
                "items": [
                    {"id": "f1", "name": "onion", "recipeCount": 3},
                    {"id": "f2", "name": "saffron", "recipeCount": 0},
                ],
                "total": 2,
            },
        )
    )

    async with Client(build_server(config())) as client:
        result = await client.call_tool("library_stats", {"resource": "foods"})

    assert not recipes.called
    assert data(result)["items"] == [
        {"id": "f1", "name": "onion", "recipe_count": 3},
        {"id": "f2", "name": "saffron", "recipe_count": 0},
    ]
    assert data(result)["sweep_complete"] is True
    assert "recipes_scanned" not in data(result)


@respx.mock
async def test_library_stats_does_not_sweep_when_the_resource_is_empty():
    respx.get(f"{BASE}/api/foods").mock(
        return_value=httpx.Response(200, json={"items": [], "total": 0})
    )
    recipes = respx.get(f"{BASE}/api/recipes")

    async with Client(build_server(config())) as client:
        result = await client.call_tool("library_stats", {"resource": "foods"})

    assert not recipes.called
    assert data(result) == {
        "resource": "foods",
        "items": [],
        "count": 0,
        "used": 0,
        "unused": 0,
        "sweep_complete": True,
    }


@respx.mock
async def test_get_todays_meals_includes_week_long_entries():
    # /today leaves 3.30's week entries out; a one-day range with the flag
    # keeps them, and pins the date to the one the tool echoes.
    plan = respx.get(f"{BASE}/api/households/mealplans").mock(
        return_value=httpx.Response(
            200,
            json={
                "items": [
                    {
                        "id": 1,
                        "date": "2026-11-09",
                        "endDate": "2026-11-15",
                        "entryType": "dinner",
                        "title": "Lasagna",
                    }
                ],
                "total": 1,
            },
        )
    )

    async with Client(build_server(config())) as client:
        result = await client.call_tool("get_todays_meals", {})

    params = plan.calls.last.request.url.params
    assert params["start_date"] == params["end_date"] == data(result)["date"]
    assert params["include_week_entries"] == "true"
    assert data(result)["items"][0]["end_date"] == "2026-11-15"
