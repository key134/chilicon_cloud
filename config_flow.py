"""Import Chilicon installations from YAML."""

from homeassistant import config_entries

from .const import DOMAIN


class ChiliconConfigFlow(config_entries.ConfigFlow, domain=DOMAIN):
    """Register an installation without storing credentials."""

    async def async_step_import(self, user_input):
        """Use the same installation digest as the existing sensors."""
        await self.async_set_unique_id(user_input["digest"])
        self._abort_if_unique_id_configured()
        return self.async_create_entry(title="Chilicon Cloud", data={})

    async def async_step_user(self, user_input=None):
        """Configuration is managed in YAML."""
        return self.async_abort(reason="yaml_only")
