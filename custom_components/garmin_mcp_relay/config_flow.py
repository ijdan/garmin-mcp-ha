"""Configuration du relais, à partir de la découverte envoyée par l'application."""

from __future__ import annotations

from typing import Any

import voluptuous as vol

from homeassistant.components import webhook
from homeassistant.config_entries import ConfigEntry, ConfigFlow, ConfigFlowResult, OptionsFlow
from homeassistant.const import CONF_WEBHOOK_ID
from homeassistant.core import callback
from homeassistant.helpers.service_info.hassio import HassioServiceInfo

from . import public_url
from .const import CONF_TARGET, DOMAIN


class RelayConfigFlow(ConfigFlow, domain=DOMAIN):
    """Assistant d'installation."""

    VERSION = 1
    _target: str
    _webhook_id: str

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry) -> OptionsFlow:
        return RelayOptionsFlow()

    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Pas de saisie manuelle : l'application s'annonce elle-même."""
        return self.async_abort(reason="use_discovery")

    async def async_step_hassio(self, discovery_info: HassioServiceInfo) -> ConfigFlowResult:
        """Découverte par le Supervisor."""
        c = discovery_info.config
        self._target = f"http://{c['host']}:{c['port']}{c['path']}"
        await self.async_set_unique_id(DOMAIN)
        self._abort_if_unique_id_configured(updates={CONF_TARGET: self._target})
        self._webhook_id = webhook.async_generate_id()
        return await self.async_step_confirm()

    async def async_step_confirm(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Affiche l'adresse à donner à Claude, puis crée l'entrée."""
        if user_input is not None:
            return self.async_create_entry(
                title="Garmin MCP Relay",
                data={CONF_TARGET: self._target, CONF_WEBHOOK_ID: self._webhook_id},
            )
        return self.async_show_form(
            step_id="confirm",
            data_schema=vol.Schema({}),
            description_placeholders={"url": public_url(self.hass, self._webhook_id)},
        )


class RelayOptionsFlow(OptionsFlow):
    """Réaffiche l'adresse publique."""

    async def async_step_init(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        if user_input is not None:
            return self.async_create_entry(data={})
        return self.async_show_form(
            step_id="init",
            data_schema=vol.Schema({}),
            description_placeholders={
                "url": public_url(self.hass, self.config_entry.data[CONF_WEBHOOK_ID])
            },
        )
