"""Recipe tools: search, read, create, update, delete, import, suggest."""

from __future__ import annotations

import uuid
from collections.abc import Callable
from pathlib import Path
from typing import Any

from fastmcp import FastMCP
from fastmcp.exceptions import ToolError

from .. import shape
from ..client import MAX_LIBRARY_RECIPES, MealieClient, MealieError, check_segment, writable

GetClient = Callable[[], MealieClient]

#: What Mealie's image pipeline can read.
IMAGE_EXTENSIONS = {".jpg", ".jpeg", ".png", ".webp", ".gif"}

#: Ceiling on an uploaded image. Reading the file blocks the event loop, and
#: no recipe photo is anywhere near this big.
MAX_IMAGE_BYTES = 20 * 1024 * 1024
#: Multipart AI imports retain every image in memory until the request ends.
MAX_IMPORT_IMAGES = 10
MAX_IMPORT_BYTES = 50 * 1024 * 1024

#: Hard ceiling on one page of search results. Mealie will happily return the
#: whole library in one reply; nothing reads 2000 recipes, and the reply is the
#: expensive part. Paginate instead.
MAX_SEARCH_LIMIT = 100

#: Ceiling on recipes in one bulk tag call; the same bound as a library sweep.
MAX_BULK_RECIPES = MAX_LIBRARY_RECIPES


def _normalize_ingredient(item: dict, original: str = "") -> dict:
    """Coerce one ingredient into something Mealie's DB layer accepts.

    IngredientFood/IngredientUnit require an id, and the parser happily returns
    foods it did not match to an existing row. Rather than silently creating
    taxonomy for every ingredient, unresolved names fold back into the note so
    no information is lost.
    """
    food, unit = item.get("food"), item.get("unit")
    payload: dict[str, Any] = {"quantity": item.get("quantity") or 0}

    unresolved: list[str] = []
    for value, key in ((unit, "unit"), (food, "food")):
        if isinstance(value, dict) and value.get("id"):
            payload[key] = writable(value)
        elif isinstance(value, dict) and value.get("name"):
            unresolved.append(value["name"])
        elif isinstance(value, str):
            unresolved.append(value)

    if unresolved and "food" not in payload and "unit" not in payload and original:
        # Nothing resolved at all: the source line reads better than a
        # reassembled fragment like "pinch saffron". It carries the amount too,
        # so keeping the parsed quantity would render as "500 500 g flour".
        note = " ".join(p for p in [original, item.get("note") or ""] if p).strip()
        payload["quantity"] = 0
    else:
        note = " ".join(p for p in [*unresolved, item.get("note") or ""] if p).strip()
    payload["note"] = note
    payload["originalText"] = item.get("originalText") or original or note
    # Mealie mints reference ids client-side; a null one fails validation.
    payload["referenceId"] = item.get("referenceId") or str(uuid.uuid4())
    if item.get("title"):
        payload["title"] = item["title"]
    return payload


def _instruction_payload(steps: list[str]) -> list[dict]:
    """A step needs more than text: the ORM requires ingredientReferences."""
    return [{"title": "", "text": str(step), "ingredientReferences": []} for step in steps]


def _notes_payload(notes: list[Any]) -> list[dict]:
    """Notes are {title, text} pairs; plain strings become untitled notes."""
    return [
        {"title": n.get("title") or "", "text": n.get("text") or ""}
        if isinstance(n, dict)
        else {"title": "", "text": str(n)}
        for n in notes
    ]


async def _ingredient_payload(client: MealieClient, items: list[Any]) -> list[dict]:
    """Accept plain strings or structured objects, per item.

    A model writing from "two cups flour" produces strings; one that already
    called parse_ingredients produces dicts. Strings go through Mealie's parser
    so we never guess at its ingredient schema ourselves.
    """
    if not items:
        return []

    bad = [i for i in items if not isinstance(i, (str, dict))]
    if bad:
        raise ToolError(
            f"ingredients {bad} are neither text lines nor objects from "
            "parse_ingredients — nothing was written"
        )

    texts = [i for i in items if isinstance(i, str)]
    parsed_by_text: dict[str, dict] = {}
    if texts:
        results = await client.request(
            "POST", "/api/parser/ingredients", json={"ingredients": texts}
        )
        if not isinstance(results, list) or len(results) != len(texts):
            raise ToolError(
                "Mealie's ingredient parser returned an unexpected response for "
                f"{len(texts)} ingredient lines — nothing was written"
            )
        for text, result in zip(texts, results, strict=True):
            parsed_by_text[text] = result.get("ingredient") or {"note": text}

    return [
        _normalize_ingredient(parsed_by_text[i], original=i)
        if isinstance(i, str)
        else _normalize_ingredient(i)
        for i in items
    ]


def _read_image(path: str) -> tuple[Path, str, bytes]:
    """Validate and read one local image file for upload.

    Args:
        path: Path to an image file on the machine running this server.

    Returns:
        A tuple of (resolved path, lowercase extension, file content).

    Raises:
        ToolError: If the extension is not one Mealie accepts, the path is
            not a regular file, it is too big, or it cannot be read.
    """
    image = Path(path).expanduser()
    extension = image.suffix.lower()
    if extension not in IMAGE_EXTENSIONS:
        raise ToolError(
            f"{path!r} is not an image Mealie accepts ({', '.join(sorted(IMAGE_EXTENSIONS))})"
        )
    try:
        # A symlink named photo.png can point at any file the server can read.
        if image.is_symlink():
            raise ToolError(f"{path!r} is a symlink — pass the image file itself")
        if not image.is_file():
            raise ToolError(f"{path!r} is not a regular file")
        size = image.stat().st_size
        if size > MAX_IMAGE_BYTES:
            raise ToolError(
                f"{path!r} is {size} bytes — images over {MAX_IMAGE_BYTES} are not uploaded"
            )
        content = image.read_bytes()
    except OSError as exc:
        raise ToolError(f"cannot read {path!r}: {exc}") from exc
    return image, extension, content


def _read_images(paths: list[str]) -> list[tuple[Path, str, bytes]]:
    """Read a bounded collection of images for one multipart AI import."""
    if len(paths) > MAX_IMPORT_IMAGES:
        raise ToolError(f"pass at most {MAX_IMPORT_IMAGES} images per import")
    images: list[tuple[Path, str, bytes]] = []
    total = 0
    for path in paths:
        image = _read_image(path)
        total += len(image[2])
        if total > MAX_IMPORT_BYTES:
            raise ToolError(
                f"images total {total} bytes; the per-import limit is {MAX_IMPORT_BYTES} bytes"
            )
        images.append(image)
    return images


def _created_slug(response: Any, what: str) -> str:
    """Read the slug out of a create response, which is a bare string or a body.

    The recipe exists on the server by the time this runs, so an unreadable
    response has to be named rather than turned into a request for
    /api/recipes/None a line later.

    Args:
        response: Whatever the create endpoint returned.
        what: How to describe the operation in the error, e.g. "created".

    Returns:
        The new recipe's slug.

    Raises:
        ToolError: If no slug can be read.
    """
    slug = response if isinstance(response, str) else (response or {}).get("slug")
    if not isinstance(slug, str) or not slug:
        raise ToolError(
            f"Mealie {what} the recipe but returned no slug, so it cannot be read "
            "back — look for it in Mealie directly"
        )
    try:
        return check_segment(slug, "created recipe slug")
    except ToolError as exc:
        raise ToolError(
            f"Mealie {what} the recipe but returned the unusable slug {slug!r}: {exc}"
        ) from exc


async def _fetch_recipe(
    client: MealieClient,
    slug: str,
    fields: list[str] | None = None,
) -> dict:
    slug = check_segment(slug, "recipe slug")
    recipe = await client.request(
        "GET", f"/api/recipes/{slug}", not_found=f"recipe {slug!r} not found"
    )
    if "lastMade" not in recipe and (not fields or "last_made" in fields):
        # Mealie 3.30 dropped lastMade from the recipe; the household's view of
        # the recipe still carries it (and has since 2.0). Best effort: a
        # recipe without its cooking date beats no recipe.
        try:
            summary = await client.request("GET", f"/api/households/self/recipes/{slug}")
            recipe = {**recipe, "lastMade": (summary or {}).get("lastMade")}
        except MealieError:
            pass
    return shape.pick(shape.recipe_detail(recipe), fields)


async def _read_created_recipe(client: MealieClient, slug: str) -> dict:
    """Read a recipe a write just created, naming it if the read fails.

    The POST already succeeded, so a failed GET must not look like a failed
    create: a caller that retries would make a duplicate. The slug is the
    handle for get_recipe, update_recipe, or delete_recipe.
    """
    try:
        return await _fetch_recipe(client, slug)
    except ToolError as exc:
        raise ToolError(
            f"recipe {slug!r} was created but could not be read back: {exc}. "
            f"It exists in Mealie; use get_recipe({slug!r}) or delete it."
        ) from exc


def register(mcp: FastMCP, get_client: GetClient, read_only: bool) -> None:
    @mcp.tool
    async def search_recipes(
        query: str | None = None,
        tags: list[str] | None = None,
        categories: list[str] | None = None,
        tools: list[str] | None = None,
        foods: list[str] | None = None,
        require_all: bool = False,
        max_total_minutes: int | None = None,
        fields: list[str] | None = None,
        page: int = 1,
        limit: int = 20,
    ) -> dict:
        """Search recipes by text and/or filter by tags, categories, tools, or foods.

        max_total_minutes keeps recipes done within that time, quickest first
        (Mealie 3.29+; a recipe whose time is unparseable text never matches).

        Returns slim results (slug, name, description). Use get_recipe with a
        slug for full detail. Filtering happens server-side, so prefer filters
        over fetching many recipes and sorting them yourself.

        Pass fields to change what each result carries — fields=["slug"] for a
        bare list, or fields=["slug", "tags", "rating"] to sweep the library
        without a get_recipe per hit. Valid: name, slug, description, yield,
        prep_time, cook_time, total_time, tags, categories, tools, source_url,
        rating. Ingredients, instructions, and notes are not in Mealie's
        search payload; get_recipe is the only way to those.

        limit is capped at 100 per page; ask for the next page instead.
        """
        client = get_client()
        page = max(page, 1)
        limit = min(max(limit, 1), MAX_SEARCH_LIMIT)
        if fields:
            unknown = [f for f in fields if f not in shape.SUMMARY_FIELDS]
            if unknown:
                raise ToolError(
                    f"unknown fields {unknown} — search results can carry "
                    f"{', '.join(shape.SUMMARY_FIELDS)}; use get_recipe for "
                    "ingredients, instructions, or notes"
                )
        params: dict[str, Any] = {"search": query, "page": page, "perPage": limit}
        unknown_foods: list[str] = []
        if tags:
            params["tags"] = await client.taxonomy_slugs("tags", tags)
            params["requireAllTags"] = require_all
        if categories:
            params["categories"] = await client.taxonomy_slugs("categories", categories)
            params["requireAllCategories"] = require_all
        if tools:
            params["tools"] = await client.taxonomy_slugs("tools", tools)
            params["requireAllTools"] = require_all
        if foods:
            # Foods have no slug, so this filter needs ids. Resolve the names
            # Mealie knows without discarding them when an alternative is
            # unknown; an operational failure (auth, timeout, 5xx) propagates.
            resolved, unknown = await client.taxonomy_lookup("foods", foods)
            unknown_foods = unknown
            if require_all and unknown:
                # One required food Mealie has never heard of means no recipe
                # can match. Say so instead of searching with the other ids.
                return {
                    "items": [],
                    "count": 0,
                    "note": "no recipe can match unknown required food(s): " + ", ".join(unknown),
                }
            if not resolved:
                return {
                    "items": [],
                    "count": 0,
                    "note": "none of the requested foods exist in Mealie: " + ", ".join(unknown),
                }
            params["foods"] = [f["id"] for f in resolved]
            params["requireAllFoods"] = require_all
        if max_total_minutes is not None:
            params["queryFilter"] = f"totalTimeSeconds <= {max(max_total_minutes, 0) * 60}"
            params["orderBy"] = "totalTimeSeconds"
            params["orderDirection"] = "asc"

        try:
            result = await client.request("GET", "/api/recipes", params=params)
        except MealieError as exc:
            # Before 3.29 the field does not exist and Mealie answers 400.
            if max_total_minutes is None or exc.status != 400:
                raise
            raise ToolError(f"max_total_minutes needs Mealie 3.29 or newer: {exc}") from exc
        shaper = (
            (lambda r: shape.pick(shape.recipe_detail(r), fields))
            if fields
            else shape.recipe_summary
        )
        shaped = shape.paginated(result, shaper, page_number=page)
        if unknown_foods:
            note = (
                "foods not found in Mealie: "
                + ", ".join(unknown_foods)
                + "; searched the known foods only"
            )
            prior = shaped.get("note")
            shaped["note"] = f"{prior}; {note}" if prior else note
        return shaped

    @mcp.tool
    async def get_recipe(slug: str, fields: list[str] | None = None) -> dict:
        """Get one recipe by slug.

        Returns a trimmed view: ingredients, instructions, times, tags, source,
        rating, and notes.

        Pass fields to narrow it further, e.g. fields=["ingredients"] when you
        only need a shopping list. Valid with the default view: name, slug,
        description, yield, prep_time, cook_time, total_time, ingredients,
        instructions, tags, categories, tools, source_url, rating, notes.
        """
        if fields:
            unknown = [f for f in fields if f not in shape.DETAIL_FIELDS]
            if unknown:
                raise ToolError(
                    f"unknown fields {unknown} — valid fields are {', '.join(shape.DETAIL_FIELDS)}"
                )
        return await _fetch_recipe(get_client(), slug, fields)

    @mcp.tool
    async def suggest_recipes(
        foods: list[str] | None = None,
        tools: list[str] | None = None,
        max_missing_foods: int = 2,
        limit: int = 10,
    ) -> dict:
        """Suggest recipes cookable from ingredients on hand.

        Give the foods you have by name. Recipes needing up to
        max_missing_foods extra ingredients are still included, with the
        missing ones listed.
        """
        client = get_client()
        limit = min(max(limit, 1), MAX_SEARCH_LIMIT)
        params: dict[str, Any] = {"limit": limit, "maxMissingFoods": max_missing_foods}
        unknown_foods: list[str] = []
        if foods:
            # Like search_recipes: one unknown ingredient must not discard the
            # foods Mealie does know, and must not fail the whole call.
            resolved, unknown_foods = await client.taxonomy_lookup("foods", foods)
            if not resolved:
                return {
                    "items": [],
                    "count": 0,
                    "note": "none of the requested foods exist in Mealie: "
                    + ", ".join(unknown_foods),
                }
            params["foods"] = [f["id"] for f in resolved]
        if tools:
            resolved, _ = await client.resolve_taxonomy("tools", tools, create_missing=False)
            params["tools"] = [t["id"] for t in resolved]

        result = await client.request("GET", "/api/recipes/suggestions", params=params)
        items = [
            {
                **shape.recipe_summary(entry.get("recipe") or {}),
                "missing_foods": shape.names(entry.get("missingFoods")),
                "missing_tools": shape.names(entry.get("missingTools")),
            }
            for entry in result.get("items") or []
        ]
        shaped = {"items": items, "count": len(items)}
        if unknown_foods:
            shaped["note"] = (
                "foods not found in Mealie: "
                + ", ".join(unknown_foods)
                + "; suggested from the known foods only"
            )
        return shaped

    if read_only:
        return

    @mcp.tool
    async def create_recipe(
        name: str,
        description: str | None = None,
        ingredients: list[Any] | None = None,
        instructions: list[str] | None = None,
        recipe_yield: str | None = None,
        prep_time: str | None = None,
        cook_time: str | None = None,
        tags: list[str] | None = None,
        categories: list[str] | None = None,
        source_url: str | None = None,
    ) -> dict:
        """Create a recipe.

        Ingredients may be plain text ("2 cups flour") or structured objects
        from parse_ingredients — mix freely. Tags and categories are given as
        plain names and created in Mealie if they do not exist yet.
        """
        client = get_client()

        # Parsed first: it validates the ingredients and writes nothing, so a
        # malformed list fails before there is a stub recipe to clean up.
        recipe_ingredient = await _ingredient_payload(client, ingredients or [])

        # Mealie's POST accepts {name} only and returns a slug; everything else
        # has to land in a follow-up PATCH.
        created = await client.request("POST", "/api/recipes", json={"name": name})
        slug = _created_slug(created, "created")

        try:
            payload: dict[str, Any] = {}
            if description is not None:
                payload["description"] = description
            if recipe_yield is not None:
                payload["recipeYield"] = recipe_yield
            if prep_time is not None:
                payload["prepTime"] = prep_time
            if cook_time is not None:
                payload["performTime"] = cook_time
            if source_url is not None:
                payload["orgURL"] = source_url
            if recipe_ingredient:
                payload["recipeIngredient"] = recipe_ingredient
            if instructions:
                payload["recipeInstructions"] = _instruction_payload(instructions)

            created_tags: list[str] = []
            created_categories: list[str] = []
            if tags is not None:
                payload["tags"], created_tags = await client.resolve_taxonomy("tags", tags)
            if categories is not None:
                payload["recipeCategory"], created_categories = await client.resolve_taxonomy(
                    "categories", categories
                )

            if payload:
                await client.request(
                    "PATCH",
                    f"/api/recipes/{slug}",
                    json=payload,
                    not_found=f"recipe {slug!r} not found",
                )
        except ToolError as exc:
            # The stub exists on the server now. Name it, so it is never
            # silently orphaned.
            raise ToolError(
                f"recipe {slug!r} was created but could not be filled in: {exc}. "
                f"Fix with update_recipe({slug!r}, ...) or delete it."
            ) from exc

        result = await _read_created_recipe(client, slug)
        return _with_created(result, created_tags, created_categories)

    @mcp.tool
    async def update_recipe(
        slug: str,
        name: str | None = None,
        description: str | None = None,
        ingredients: list[Any] | None = None,
        instructions: list[str] | None = None,
        recipe_yield: str | None = None,
        prep_time: str | None = None,
        cook_time: str | None = None,
        tags: list[str] | None = None,
        categories: list[str] | None = None,
        tools: list[str] | None = None,
        notes: list[Any] | None = None,
        rating: float | None = None,
        source_url: str | None = None,
        replace_tags: bool = False,
        replace_categories: bool = False,
        replace_tools: bool = False,
    ) -> dict:
        """Update a recipe. Only the fields you pass are touched.

        Tags, categories, and tools MERGE with what is already there; pass the
        matching replace_* flag to overwrite instead. Ingredients,
        instructions, and notes always replace the existing list — read the
        recipe first and pass the whole list back.

        Notes are {"title": ..., "text": ...} objects; a plain string becomes
        an untitled note. Rating is 0-5.

        Renaming changes the slug: Mealie derives it from the name, and the
        old one is a 404 from then on. The result carries the new slug in
        `slug`, plus `renamed_from` holding the old, now dead one. Use `slug`
        for anything you do next, above all set_recipe_image.
        """
        client = get_client()
        slug = check_segment(slug, "recipe slug")
        current = await client.request(
            "GET", f"/api/recipes/{slug}", not_found=f"recipe {slug!r} not found"
        )

        payload: dict[str, Any] = {}
        if name is not None:
            payload["name"] = name
        if description is not None:
            payload["description"] = description
        if recipe_yield is not None:
            payload["recipeYield"] = recipe_yield
        if prep_time is not None:
            payload["prepTime"] = prep_time
        if cook_time is not None:
            payload["performTime"] = cook_time
        # Mealie 3.29+ keeps parsed times as seconds and prefers them, so new
        # text next to an old duration would never show. Clear the duration.
        for text_key, seconds_key in (
            ("prepTime", "prepTimeSeconds"),
            ("performTime", "performTimeSeconds"),
        ):
            if text_key in payload and current.get(seconds_key) is not None:
                payload[seconds_key] = None
        if source_url is not None:
            payload["orgURL"] = source_url
        if ingredients is not None:
            payload["recipeIngredient"] = await _ingredient_payload(client, ingredients)
        if instructions is not None:
            payload["recipeInstructions"] = _instruction_payload(instructions)
        if notes is not None:
            payload["notes"] = _notes_payload(notes)
        if rating is not None:
            payload["rating"] = rating

        created_tags: list[str] = []
        created_categories: list[str] = []
        if tags is not None:
            objects, created_tags = await client.resolve_taxonomy("tags", tags)
            payload["tags"] = _merge(current.get("tags"), objects, replace_tags)
        if categories is not None:
            objects, created_categories = await client.resolve_taxonomy("categories", categories)
            payload["recipeCategory"] = _merge(
                current.get("recipeCategory"), objects, replace_categories
            )
        created_tools: list[str] = []
        if tools is not None:
            objects, created_tools = await client.resolve_taxonomy("tools", tools)
            payload["tools"] = _merge(current.get("tools"), objects, replace_tools)

        if not payload:
            return {"slug": slug, "note": "nothing to update — no fields were provided"}

        updated = await client.request(
            "PATCH", f"/api/recipes/{slug}", json=payload, not_found=f"recipe {slug!r} not found"
        )
        # Mealie re-derives the slug from the name, so after a rename the slug
        # we were given is already a 404. The PATCH body is the updated recipe,
        # which both avoids that read and carries the new slug back to caller.
        renamed_from = None
        if isinstance(updated, dict) and updated.get("slug"):
            if updated["slug"] != slug:
                # A model reading only "slug" would not notice it moved, and
                # the next call on the old one is the failure it notices
                # instead. Name the rename.
                renamed_from = slug
                client.forget_recipe(slug)
            result = shape.recipe_detail(updated)
        else:
            result = await _fetch_recipe(client, slug)
        result = _with_created(result, created_tags, created_categories, created_tools)
        return {**result, "renamed_from": renamed_from} if renamed_from else result

    @mcp.tool
    async def set_recipe_image(slug: str, url: str) -> dict:
        """Set a recipe's image by scraping it from an image URL.

        Replaces whatever is there, so this is also the repair for a recipe
        that imported with a broken or missing image.
        """
        await get_client().request(
            "POST",
            f"/api/recipes/{check_segment(slug, 'recipe slug')}/image",
            json={"url": url, "includeTags": False},
            not_found=f"recipe {slug!r} not found",
        )
        return {"slug": slug, "image_url": url}

    @mcp.tool
    async def upload_recipe_image(slug: str, path: str) -> dict:
        """Set a recipe's image from an image file on this machine.

        For an image already on the web use set_recipe_image, which lets
        Mealie fetch it. This one reads the file where the server runs, so it
        only works when that is the same machine as the file.
        """
        image, extension, content = _read_image(path)

        # Mealie's multipart handler requires the extension as its own field;
        # it names the stored file and is not derived from the upload.
        await get_client().request(
            "PUT",
            f"/api/recipes/{check_segment(slug, 'recipe slug')}/image",
            files={"image": (image.name, content)},
            data={"extension": extension},
            not_found=f"recipe {slug!r} not found",
        )
        return {"slug": slug, "uploaded": str(image), "bytes": len(content)}

    @mcp.tool
    async def bulk_tag_recipes(
        slugs: list[str],
        tags: list[str] | None = None,
        categories: list[str] | None = None,
    ) -> dict:
        """Add tags and/or categories to many recipes in one call.

        Names are plain text and created in Mealie if they do not exist yet.
        This only adds: whatever each recipe already carries stays. To remove
        something, or to set one recipe's list exactly, use update_recipe with
        replace_tags / replace_categories.
        """
        if not slugs:
            raise ToolError("slugs is empty — nothing to tag")
        if len(slugs) > MAX_BULK_RECIPES:
            raise ToolError(f"pass at most {MAX_BULK_RECIPES} slugs per call")
        if not tags and not categories:
            raise ToolError("pass tags, categories, or both")

        client = get_client()
        created: dict[str, list[str]] = {}
        resolved: dict[str, list[dict]] = {}
        # Resolve both inputs before the first assignment. Tag resolution can
        # itself create names, so a later failure still has something to report.
        for resource, names in (("tags", tags), ("categories", categories)):
            if not names:
                continue
            try:
                objects, created_names = await client.resolve_taxonomy(resource, names)
            except ToolError as exc:
                raise _bulk_tag_error(exc, applied={}, created=created, recipes=len(slugs)) from exc
            resolved[resource] = objects
            if created_names:
                created[resource] = created_names

        applied: dict[str, list[str]] = {}
        for resource, path, key in (
            ("tags", "tag", "tags"),
            ("categories", "categorize", "categories"),
        ):
            chosen = resolved.get(resource)
            if chosen is None:
                continue
            try:
                await client.request(
                    "POST",
                    f"/api/recipes/bulk-actions/{path}",
                    json={"recipes": slugs, key: chosen},
                )
            except ToolError as exc:
                raise _bulk_tag_error(
                    exc, applied=applied, created=created, recipes=len(slugs)
                ) from exc
            applied[resource] = [o["name"] for o in chosen]

        return {"recipes": len(slugs), "applied": applied, "created": created}

    @mcp.tool
    async def delete_recipe(slug: str, confirm_slug: str) -> dict:
        """Permanently delete a recipe. Pass the same slug twice to confirm.

        A recipe whose rows Mealie's ORM cannot cascade 500s on the normal
        delete; that case falls back to the bulk endpoint, which deletes by id
        and gets through. The result says so when it happened.
        """
        if slug != confirm_slug:
            raise ToolError(
                f"confirm_slug {confirm_slug!r} does not match slug {slug!r} — nothing deleted"
            )
        slug = check_segment(slug, "recipe slug")
        client = get_client()
        # Resolve before deleting: the fallback needs the UUID, and after a
        # half-failed delete the slug may no longer read back. Read it fresh
        # rather than from the slug cache: if a rename and a slug reuse happened
        # within the cache's TTL, the cached id belongs to a different recipe.
        recipe = await client.request(
            "GET", f"/api/recipes/{slug}", not_found=f"recipe {slug!r} not found"
        )
        recipe_id = recipe["id"]
        try:
            await client.request(
                "DELETE", f"/api/recipes/{slug}", not_found=f"recipe {slug!r} not found"
            )
        except MealieError as exc:
            if exc.status is None or exc.status < 500:
                raise
            await client.request(
                "POST", "/api/recipes/bulk-actions/delete", json={"recipes": [recipe_id]}
            )
            client.forget_recipe(slug)
            return {
                "deleted": slug,
                "note": f"the normal delete failed ({exc}); deleted via the bulk endpoint",
            }
        client.forget_recipe(slug)
        return {"deleted": slug}

    @mcp.tool
    async def import_recipe_from_url(
        url: str, include_tags: bool = True, include_categories: bool = True
    ) -> dict:
        """Scrape a recipe from a URL into Mealie and return what was imported.

        Sites that render their recipe in the browser (Next.js and friends)
        leave the scraper with nothing; the import still succeeds but the
        recipe comes back empty, which the result flags.
        """
        client = get_client()
        imported = await client.request(
            "POST",
            "/api/recipes/create/url",
            json={
                "url": url,
                "includeTags": include_tags,
                "includeCategories": include_categories,
            },
        )
        slug = _created_slug(imported, "imported")
        return _flag_failed_scrape(await _read_created_recipe(client, slug))

    @mcp.tool
    async def duplicate_recipe(slug: str, name: str | None = None) -> dict:
        """Duplicate a recipe. Pass name to name the copy; default copies the name too.

        Returns the copy's slug and name — Mealie derives a fresh slug, so it
        is never the one passed in. Read the copy with get_recipe.
        """
        client = get_client()
        slug = check_segment(slug, "recipe slug")
        payload = {"name": name} if name else {}
        duplicated = await client.request(
            "POST",
            f"/api/recipes/{slug}/duplicate",
            json=payload,
            not_found=f"recipe {slug!r} not found",
        )
        return shape.recipe_summary(duplicated or {})

    @mcp.tool
    async def import_recipe_from_images(paths: list[str], language: str | None = None) -> dict:
        """Import a recipe by reading it off one or more photos.

        Needs an AI provider configured on the Mealie instance; without one
        this fails with "AI services are not enabled".

        paths are image files on the machine running this server, same rules
        as upload_recipe_image. Pass language to translate as it imports.
        """
        if not paths:
            raise ToolError("paths is empty — nothing to import")
        images = _read_images(paths)
        files = [("images", (image.name, content)) for image, _, content in images]
        data = {"translateLanguage": language} if language else None
        client = get_client()
        result = await client.request("POST", "/api/recipes/create/ai", files=files, data=data)
        slug = _created_slug(result, "imported")
        return {"slug": slug, "images": len(paths)}


def _bulk_tag_error(
    exc: ToolError,
    *,
    applied: dict[str, list[str]],
    created: dict[str, list[str]],
    recipes: int,
) -> ToolError:
    """Word a bulk-tag failure so completed mutations are not hidden.

    The tool issues up to two independent bulk writes, and resolving a name
    can create it. If a later step fails, the caller must know what already
    landed or it will repeat it.
    """
    done: list[str] = []
    for resource, names in applied.items():
        done.append(f"{resource} {', '.join(names)} applied to {recipes} recipes")
    for resource, names in created.items():
        done.append(f"new {resource} created: {', '.join(names)}")
    if not done:
        return ToolError(str(exc))
    return ToolError(
        "partially completed: " + "; ".join(done) + f" — then the call failed: {exc}. "
        "Those changes are already in Mealie; do not repeat them."
    )


def _flag_failed_scrape(result: dict) -> dict:
    """Say so when Mealie's scraper came back empty-handed.

    A failed scrape is still a 201, and the placeholder text it writes reads
    like content unless someone looks. Cheaper to name it than to have the
    recipe discovered broken later.
    """
    empty = [
        field
        for field in ("ingredients", "instructions")
        if not result.get(field)
        or all("could not detect" in str(item).casefold() for item in result[field])
    ]
    if not empty:
        return result
    return {
        **result,
        "note": f"the scraper found no {' or '.join(empty)} — the page probably "
        "renders them in the browser. Fill them in with update_recipe.",
    }


def _merge(existing: list[dict] | None, incoming: list[dict], replace: bool) -> list[dict]:
    """Mealie replaces list fields wholesale, so merging is our job.

    The existing side came off a GET, so it carries read-only metadata the
    write path rejects; it is trimmed on the way back in.
    """
    if replace:
        return incoming
    merged = {item["id"]: writable(item) for item in (existing or []) if item.get("id")}
    merged.update({item["id"]: item for item in incoming if item.get("id")})
    return list(merged.values())


def _with_created(
    result: dict, tags: list[str], categories: list[str], tools: list[str] | None = None
) -> dict:
    """Surface auto-created taxonomy so a typo is visible immediately."""
    notes = []
    if tags:
        notes.append("created new tags: " + ", ".join(tags))
    if categories:
        notes.append("created new categories: " + ", ".join(categories))
    if tools:
        notes.append("created new tools: " + ", ".join(tools))
    if notes:
        result = {**result, "note": "; ".join(notes)}
    return result
