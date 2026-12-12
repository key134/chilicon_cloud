"""Load Chilicon Cloud from YAML, keeping credentials out of config entries."""

from __future__ import annotations

from hashlib import sha256

import voluptuous as vol

from homeassistant.config_entries import SOURCE_IMPORT, ConfigEntry
from homeassistant.const import CONF_PASSWORD, CONF_USERNAME, Platform
from homeassistant.core import HomeAssistant
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.typing import ConfigType

from .const import CONF_INSTALLATION_HASH, DOMAIN

CONFIG_SCHEMA = vol.Schema(
    {
        DOMAIN: {
            vol.Required(CONF_USERNAME): cv.string,
            vol.Required(CONF_PASSWORD): cv.string,
            vol.Required(CONF_INSTALLATION_HASH): cv.string,
        }
    },
    extra=vol.ALLOW_EXTRA,
)


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    """Import the installation identity once so devices can be registered."""
    hass.data[DOMAIN] = {}
    if DOMAIN in config:
        settings = config[DOMAIN]
        digest = sha256(settings[CONF_INSTALLATION_HASH].encode()).hexdigest()
        hass.data[DOMAIN][digest] = settings
        if not hass.config_entries.async_entry_for_domain_unique_id(DOMAIN, digest):
            hass.async_create_task(
                hass.config_entries.flow.async_init(
                    DOMAIN, context={"source": SOURCE_IMPORT}, data={"digest": digest}
                )
            )
    return True


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Only load the installation currently configured in YAML."""
    if entry.unique_id in hass.data[DOMAIN]:
        await hass.config_entries.async_forward_entry_setups(entry, [Platform.SENSOR])
    return True


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Unload the installation's sensors."""
    return await hass.config_entries.async_unload_platforms(entry, [Platform.SENSOR])
