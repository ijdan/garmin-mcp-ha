"""Relaie un webhook Home Assistant vers l'application Garmin MCP."""

from __future__ import annotations

import logging

from aiohttp import ClientError, ClientTimeout, web

from homeassistant.components import webhook
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_WEBHOOK_ID
from homeassistant.core import HomeAssistant
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.network import NoURLAvailableError, get_url

from .const import CONF_TARGET, DOMAIN

_LOGGER = logging.getLogger(__name__)
_TIMEOUT = ClientTimeout(total=90)


def public_url(hass: HomeAssistant, webhook_id: str) -> str:
    """Adresse HTTPS publique du relais, Nabu Casa de préférence."""
    path = webhook.async_generate_path(webhook_id)
    try:
        base = get_url(hass, allow_internal=False, allow_ip=False, require_ssl=True, prefer_cloud=True)
    except NoURLAvailableError:
        base = "https://TON-ADRESSE-PUBLIQUE"
    return f"{base}{path}"


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Enregistre le webhook."""
    target = entry.data[CONF_TARGET]

    async def relay(hass: HomeAssistant, webhook_id: str, request: web.Request) -> web.Response:
        # Seuls les en-têtes utiles au protocole MCP sont transmis.
        headers = {
            k: v
            for k, v in request.headers.items()
            if k.lower() in ("accept", "content-type") or k.lower().startswith("mcp-")
        }
        try:
            async with async_get_clientsession(hass).post(
                target, data=await request.read(), headers=headers,
                timeout=_TIMEOUT, allow_redirects=False,
            ) as resp:
                body = await resp.read()
                out = {
                    k: v
                    for k, v in resp.headers.items()
                    if k.lower() == "content-type" or k.lower().startswith("mcp-")
                }
                return web.Response(status=resp.status, body=body, headers=out)
        except (ClientError, TimeoutError) as err:
            # Le message d'erreur peut contenir le chemin secret : ne journaliser que le type.
            _LOGGER.warning("Application Garmin MCP injoignable (%s)", type(err).__name__)
            return web.Response(status=502, text="Application Garmin MCP injoignable")

    webhook.async_register(
        hass, DOMAIN, "Garmin MCP Relay", entry.data[CONF_WEBHOOK_ID], relay,
        local_only=False, allowed_methods=["POST"],
    )
    entry.async_on_unload(entry.add_update_listener(_reload))
    return True


async def _reload(hass: HomeAssistant, entry: ConfigEntry) -> None:
    await hass.config_entries.async_reload(entry.entry_id)


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Retire le webhook."""
    webhook.async_unregister(hass, entry.data[CONF_WEBHOOK_ID])
    return True
