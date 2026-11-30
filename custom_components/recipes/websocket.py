"""Websocket commands for the Recipes panel."""

from __future__ import annotations

from typing import Any

import voluptuous as vol
from homeassistant.components import websocket_api
from homeassistant.core import HomeAssistant, callback

from .const import MAX_SERVINGS
from .panel import async_register_panel, default_title
from .scaling import format_ingredient, scale_ingredients
from .services import fire_cooked
from .shopping import async_add_to_list
from .store import RecipeError

_SERVINGS = vol.All(vol.Coerce(int), vol.Range(min=1, max=MAX_SERVINGS))


def _data(hass: HomeAssistant):
    from . import get_data

    return get_data(hass)


def _handle_errors(func):
    async def wrapper(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]) -> None:
        try:
            await func(hass, connection, msg)
        except RecipeError as err:
            connection.send_error(msg["id"], "invalid", str(err))

    return wrapper


@websocket_api.websocket_command({vol.Required("type"): "recipes/list"})
@websocket_api.async_response
@_handle_errors
async def ws_list(hass, connection, msg) -> None:
    data = _data(hass)
    connection.send_result(
        msg["id"],
        {
            "recipes": [r.as_dict() for r in data.store.sorted()],
            "shopping_list": _user_list(hass, connection),
            "own_shopping_list": data.store.user_lists.get(connection.user.id),
            "default_shopping_list": data.shopping_list,
            "planned": data.store.planned_info(),
            "panel_title": data.store.panel_title,
            "users": await _user_names(hass),
            "user_id": connection.user.id,
            "default_panel_title": default_title(hass),
        },
    )


def _user_list(hass: HomeAssistant, connection: websocket_api.ActiveConnection) -> str:
    data = _data(hass)
    own = data.store.user_lists.get(connection.user.id)
    if own and hass.states.get(own) is not None:
        return own
    return data.shopping_list


@websocket_api.websocket_command(
    {vol.Required("type"): "recipes/set_shopping_list", vol.Required("entity_id"): vol.Any(None, str)}
)
@websocket_api.async_response
@_handle_errors
async def ws_set_list(hass, connection, msg) -> None:
    entity_id = msg["entity_id"]
    if entity_id and (not entity_id.startswith("todo.") or hass.states.get(entity_id) is None):
        raise RecipeError(f"{entity_id} is not a to-do list")
    await _data(hass).store.async_set_user_list(connection.user.id, entity_id)
    connection.send_result(msg["id"], {"shopping_list": _user_list(hass, connection)})


@websocket_api.websocket_command(
    {
        vol.Required("type"): "recipes/save",
        vol.Optional("recipe_id"): str,
        vol.Optional("title"): str,
        vol.Optional("servings"): _SERVINGS,
        vol.Optional("ingredients"): [
            vol.Schema({vol.Optional("amount"): str, vol.Optional("unit"): str, vol.Required("name"): str})
        ],
        vol.Optional("steps"): [str],
        vol.Optional("photo"): vol.Any(str, None),
        vol.Optional("cooked_count"): vol.All(int, vol.Range(min=0)),
        vol.Optional("time_minutes"): vol.Any(None, vol.All(int, vol.Range(min=0, max=1440))),
        vol.Optional("source_url"): vol.Any(None, str),
        vol.Optional("last_cooked"): vol.Any(None, str),
    }
)
@websocket_api.async_response
@_handle_errors
async def ws_save(hass, connection, msg) -> None:
    store = _data(hass).store
    data = {
        k: msg[k]
        for k in ("title", "servings", "ingredients", "steps", "cooked_count", "last_cooked", "time_minutes", "source_url")
        if k in msg
    }
    if "recipe_id" in msg:
        data["id"] = msg["recipe_id"]
    current = store.recipes.get(msg.get("recipe_id", ""))
    photo = None
    if "photo" in msg:
        if msg["photo"] is None:
            data["remove_photo"] = True
        elif current is None or msg["photo"] != current.photo:
            if not store.photo_exists(msg["photo"]):
                raise RecipeError("Unknown photo; upload it again")
            photo = msg["photo"]
    recipe = await store.async_save_recipe(data, photo)
    connection.send_result(msg["id"], {"recipe": recipe.as_dict()})


@websocket_api.websocket_command({vol.Required("type"): "recipes/delete", vol.Required("recipe_id"): str})
@websocket_api.async_response
@_handle_errors
async def ws_delete(hass, connection, msg) -> None:
    await _data(hass).store.async_delete(msg["recipe_id"])
    connection.send_result(msg["id"], {})


@websocket_api.websocket_command(
    {vol.Required("type"): "recipes/scale", vol.Required("recipe_id"): str, vol.Required("servings"): _SERVINGS}
)
@websocket_api.async_response
@_handle_errors
async def ws_scale(hass, connection, msg) -> None:
    recipe = _data(hass).store.find(msg["recipe_id"])
    scaled = scale_ingredients(recipe.ingredients, recipe.servings, msg["servings"])
    connection.send_result(msg["id"], {"ingredients": scaled, "items": [format_ingredient(i) for i in scaled]})


@websocket_api.websocket_command(
    {
        vol.Required("type"): "recipes/add_to_shopping_list",
        vol.Required("items"): [str],
        # When given, this recipe becomes the planned recipe.
        vol.Optional("recipe_id"): str,
        vol.Optional("servings"): _SERVINGS,
    }
)
@websocket_api.async_response
@_handle_errors
async def ws_add(hass, connection, msg) -> None:
    target = _user_list(hass, connection)
    result = await async_add_to_list(hass, target, msg["items"])
    if "recipe_id" in msg:
        await _data(hass).store.async_plan(msg["recipe_id"], msg.get("servings"))
    connection.send_result(msg["id"], {**result, "shopping_list": target})


@websocket_api.websocket_command(
    {
        vol.Required("type"): "recipes/plan",
        vol.Required("recipe_id"): vol.Any(None, str),
        vol.Optional("servings"): _SERVINGS,
        # With recipe_id None: also count the planned recipe as made ("Done cooking").
        vol.Optional("cooked", default=False): bool,
    }
)
@websocket_api.async_response
@_handle_errors
async def ws_plan(hass, connection, msg) -> None:
    store = _data(hass).store
    cooked = None
    if msg["recipe_id"] is None:
        cooked = await store.async_clear_plan(msg["cooked"])
        if cooked:
            fire_cooked(hass, cooked)
    else:
        await store.async_plan(msg["recipe_id"], msg.get("servings"))
    connection.send_result(
        msg["id"], {"planned": store.planned_info(), "cooked": cooked.as_dict() if cooked else None}
    )


@websocket_api.websocket_command(
    {vol.Required("type"): "recipes/set_panel_title", vol.Required("title"): vol.Any(None, str)}
)
@websocket_api.require_admin
@websocket_api.async_response
@_handle_errors
async def ws_set_panel_title(hass, connection, msg) -> None:
    store = _data(hass).store
    await store.async_set_panel_title(msg["title"])
    await async_register_panel(hass, store.panel_title, replace=True)
    connection.send_result(msg["id"], {"panel_title": store.panel_title or default_title(hass)})


async def _user_names(hass: HomeAssistant) -> dict[str, str]:
    """Names of real (non-system) users, to show who marked a favorite."""
    return {u.id: u.name or "?" for u in await hass.auth.async_get_users() if not u.system_generated}


@websocket_api.websocket_command(
    {vol.Required("type"): "recipes/favorite", vol.Required("recipe_id"): str, vol.Required("favorite"): bool}
)
@websocket_api.async_response
@_handle_errors
async def ws_favorite(hass, connection, msg) -> None:
    recipe = await _data(hass).store.async_set_favorite(msg["recipe_id"], connection.user.id, msg["favorite"])
    connection.send_result(msg["id"], {"recipe": recipe.as_dict()})


@callback
def async_register_websocket(hass: HomeAssistant) -> None:
    for command in (ws_list, ws_save, ws_delete, ws_scale, ws_add, ws_set_list, ws_plan, ws_set_panel_title, ws_favorite):
        websocket_api.async_register_command(hass, command)
