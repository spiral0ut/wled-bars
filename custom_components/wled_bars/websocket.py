"""Websocket API used by the editor panel and the dashboard card."""
from __future__ import annotations

import voluptuous as vol

from homeassistant.components import websocket_api
from homeassistant.core import HomeAssistant, callback

from .const import DOMAIN
from .manager import ConfigConflict


def _manager(hass, connection, msg):
    mgr = hass.data.get(DOMAIN, {}).get(msg["entry_id"])
    if mgr is None:
        connection.send_error(msg["id"], "not_found", "Unknown WLED Strip Gauges device")
    return mgr


@websocket_api.websocket_command({vol.Required("type"): f"{DOMAIN}/version"})
@callback
def ws_version(hass, connection, msg) -> None:
    """The running version, so a page can tell when it was loaded from an older one."""
    connection.send_result(msg["id"], {"version": hass.data.get(f"{DOMAIN}_version")})


@websocket_api.websocket_command({vol.Required("type"): f"{DOMAIN}/devices"})
@callback
def ws_devices(hass, connection, msg) -> None:
    connection.send_result(
        msg["id"], [mgr.describe() for mgr in hass.data.get(DOMAIN, {}).values()]
    )


@websocket_api.websocket_command(
    {vol.Required("type"): f"{DOMAIN}/get", vol.Required("entry_id"): str}
)
@callback
def ws_get(hass, connection, msg) -> None:
    mgr = _manager(hass, connection, msg)
    if mgr:
        connection.send_result(msg["id"], mgr.configuration())


@websocket_api.require_admin
@websocket_api.websocket_command(
    {vol.Required("type"): f"{DOMAIN}/activate_layout", vol.Required("entry_id"): str, vol.Required("layout_id"): str}
)
@websocket_api.async_response
async def ws_activate_layout(hass, connection, msg) -> None:
    mgr = _manager(hass, connection, msg)
    if mgr:
        try:
            await mgr.async_activate_layout(msg["layout_id"])
        except ValueError as err:
            connection.send_error(msg["id"], "invalid_layout", str(err))
        else:
            connection.send_result(msg["id"], mgr.configuration())


@websocket_api.require_admin
@websocket_api.websocket_command(
    {
        vol.Required("type"): f"{DOMAIN}/save",
        vol.Required("entry_id"): str,
        vol.Required("expected_rev"): int,
        vol.Optional("bars"): [dict],
        vol.Optional("settings"): dict,
    }
)
@websocket_api.async_response
async def ws_save(hass, connection, msg) -> None:
    mgr = _manager(hass, connection, msg)
    if mgr:
        try:
            await mgr.async_save(msg.get("bars"), msg.get("settings"), msg["expected_rev"])
        except ConfigConflict as err:
            connection.send_error(msg["id"], "config_conflict", str(err))
        except ValueError as err:
            connection.send_error(msg["id"], "invalid_config", str(err))
        else:
            connection.send_result(msg["id"], mgr.configuration())


@websocket_api.require_admin
@websocket_api.websocket_command(
    {
        vol.Required("type"): f"{DOMAIN}/preview",
        vol.Required("entry_id"): str,
        vol.Optional("bar"): vol.Any(dict, None),
        vol.Optional("frac", default=0.5): vol.Coerce(float),
    }
)
@callback
def ws_preview(hass, connection, msg) -> None:
    """Show a draft bar on the real strip for a few seconds (bar=None stops)."""
    mgr = _manager(hass, connection, msg)
    if mgr:
        mgr.set_preview(msg.get("bar"), max(0.0, min(1.0, msg["frac"])))
        connection.send_result(msg["id"])


@websocket_api.require_admin
@websocket_api.websocket_command(
    {
        vol.Required("type"): f"{DOMAIN}/identify",
        vol.Required("entry_id"): str,
        vol.Required("leds"): [int],
    }
)
@callback
def ws_identify(hass, connection, msg) -> None:
    mgr = _manager(hass, connection, msg)
    if mgr:
        mgr.identify(msg["leds"])
        connection.send_result(msg["id"])


@websocket_api.require_admin
@websocket_api.websocket_command(
    {
        vol.Required("type"): f"{DOMAIN}/flash",
        vol.Required("entry_id"): str,
        vol.Optional("color", default="#ff0000"): str,
        vol.Optional("effect", default="flash"): str,
        vol.Optional("duration", default=3): vol.Coerce(float),
    }
)
@callback
def ws_flash(hass, connection, msg) -> None:
    """Try a notification flash from the editor."""
    mgr = _manager(hass, connection, msg)
    if mgr:
        mgr.flash(None, msg["color"], msg["effect"], msg["duration"])
        connection.send_result(msg["id"])


@websocket_api.websocket_command(
    {
        vol.Required("type"): f"{DOMAIN}/control",
        vol.Required("entry_id"): str,
        vol.Optional("enabled"): bool,
        vol.Optional("brightness"): vol.All(vol.Coerce(int), vol.Range(min=1, max=100)),
        vol.Optional("bar"): str,
        vol.Optional("bar_enabled"): bool,
    }
)
@websocket_api.async_response
async def ws_control(hass, connection, msg) -> None:
    """The dashboard card's controls: the same things the switches and the brightness number do."""
    mgr = _manager(hass, connection, msg)
    if not mgr:
        return
    settings = {key: msg[key] for key in ("enabled", "brightness") if key in msg}
    if settings or ("bar" in msg and "bar_enabled" in msg):
        await mgr.async_control(settings, msg.get("bar"), msg.get("bar_enabled"))
    connection.send_result(msg["id"])


@websocket_api.websocket_command(
    {vol.Required("type"): f"{DOMAIN}/subscribe", vol.Required("entry_id"): str}
)
@callback
def ws_subscribe(hass, connection, msg) -> None:
    """Stream the composed strip frame and per-bar status."""
    mgr = _manager(hass, connection, msg)
    if not mgr:
        return

    @callback
    def forward(payload: dict) -> None:
        connection.send_message(websocket_api.event_message(msg["id"], payload))

    connection.send_result(msg["id"])
    connection.subscriptions[msg["id"]] = mgr.add_listener(forward)


_PRESETS = f"{DOMAIN}_presets"


async def _presets(hass: HomeAssistant) -> dict:
    """Preset defaults shared by every strip: {preset key: [add-on ids]}."""
    cache = hass.data.get(_PRESETS)
    if cache is None:
        from homeassistant.helpers.storage import Store

        store = Store(hass, 1, f"{DOMAIN}.presets")
        data = await store.async_load()
        cache = hass.data[_PRESETS] = {"store": store, "data": data if isinstance(data, dict) else {}}
    return cache


@websocket_api.websocket_command({vol.Required("type"): f"{DOMAIN}/presets_get"})
@websocket_api.async_response
async def ws_presets_get(hass, connection, msg) -> None:
    connection.send_result(msg["id"], (await _presets(hass))["data"])


@websocket_api.require_admin
@websocket_api.websocket_command(
    {vol.Required("type"): f"{DOMAIN}/presets_save", vol.Required("presets"): {str: [str]}}
)
@websocket_api.async_response
async def ws_presets_save(hass, connection, msg) -> None:
    cache = await _presets(hass)
    await cache["store"].async_save(msg["presets"])
    cache["data"] = msg["presets"]
    connection.send_result(msg["id"], cache["data"])


@callback
def async_register_websocket(hass: HomeAssistant) -> None:
    for command in (
        ws_version, ws_devices, ws_get, ws_save, ws_preview, ws_identify, ws_flash, ws_control, ws_subscribe,
        ws_presets_get, ws_presets_save, ws_activate_layout,
    ):
        websocket_api.async_register_command(hass, command)
