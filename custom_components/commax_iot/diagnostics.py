"""Commax IoT 진단 정보. 비밀번호 같은 인증 정보는 넣지 않는다."""
from __future__ import annotations

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant

from .const import DOMAIN


async def async_get_config_entry_diagnostics(hass: HomeAssistant, entry: ConfigEntry) -> dict:
    data = hass.data[DOMAIN][entry.entry_id]
    coordinator = data["coordinator"]
    client = data.get("local_client")
    return {
        "options": dict(entry.options),
        "cloud": {
            "last_update_success": coordinator.last_update_success,
            "devices": len(coordinator.data or {}),
        },
        "local": client.diagnostics() if client is not None else None,
    }
