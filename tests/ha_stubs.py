"""Lightweight Home Assistant stubs for helper-level tests.

These stubs intentionally cover only the import surface needed by the tests.
They are not a replacement for Home Assistant runtime tests.
"""

from __future__ import annotations

import sys
import types
from enum import Enum, IntFlag


def install_homeassistant_stubs() -> None:
    """Install minimal Home Assistant modules into sys.modules."""
    if "homeassistant" in sys.modules:
        return

    aiohttp = types.ModuleType("aiohttp")
    voluptuous = types.ModuleType("voluptuous")
    ha = types.ModuleType("homeassistant")
    components = types.ModuleType("homeassistant.components")
    config_entries = types.ModuleType("homeassistant.config_entries")
    const = types.ModuleType("homeassistant.const")
    core = types.ModuleType("homeassistant.core")
    helpers = types.ModuleType("homeassistant.helpers")
    aiohttp_client = types.ModuleType("homeassistant.helpers.aiohttp_client")
    selector = types.ModuleType("homeassistant.helpers.selector")
    entity_registry = types.ModuleType("homeassistant.helpers.entity_registry")
    storage = types.ModuleType("homeassistant.helpers.storage")
    exceptions = types.ModuleType("homeassistant.exceptions")
    persistent_notification = types.ModuleType("homeassistant.components.persistent_notification")
    persistent_notification.async_create = lambda hass, message, title=None, notification_id=None: None
    components.persistent_notification = persistent_notification
    entity = types.ModuleType("homeassistant.helpers.entity")
    entity_platform = types.ModuleType("homeassistant.helpers.entity_platform")
    update_coordinator = types.ModuleType("homeassistant.helpers.update_coordinator")
    sensor = types.ModuleType("homeassistant.components.sensor")
    climate = types.ModuleType("homeassistant.components.climate")
    fan = types.ModuleType("homeassistant.components.fan")
    switch = types.ModuleType("homeassistant.components.switch")

    class ConfigFlow:
        def __init_subclass__(cls, **kwargs):
            super().__init_subclass__()

    class ConfigEntry:
        pass

    class OptionsFlowWithConfigEntry:
        pass

    class DataUpdateCoordinator:
        def __init__(self, *args, **kwargs):
            pass

    class UpdateFailed(Exception):
        pass

    class ClientSession:
        pass

    class ClientError(Exception):
        pass

    class Schema:
        def __init__(self, schema):
            self.schema = schema

    class _Marker:
        def __init__(self, key, default=None):
            self.key = key
            self.default = default

    def Optional(key, default=None):
        return _Marker(key, default)

    def Required(key, default=None):
        return _Marker(key, default)

    class HomeAssistant:
        pass

    class ServiceCall:
        pass

    class DeviceInfo(dict):
        pass

    class AddEntitiesCallback:
        pass

    class CoordinatorEntity:
        def __init__(self, coordinator):
            self.coordinator = coordinator

    class SensorEntity:
        pass

    class ClimateEntity:
        pass

    class ClimateEntityFeature(IntFlag):
        TARGET_TEMPERATURE = 1

    class HVACMode(str, Enum):
        OFF = "off"
        HEAT = "heat"

    class FanEntity:
        pass

    class SwitchEntity:
        pass

    class FanEntityFeature(IntFlag):
        TURN_ON = 1
        TURN_OFF = 2
        SET_SPEED = 4
        PRESET_MODE = 8

    class SensorDeviceClass:
        POWER = "power"
        GAS = "gas"
        WATER = "water"
        PM10 = "pm10"
        PM25 = "pm25"
        CO2 = "co2"
        TEMPERATURE = "temperature"
        HUMIDITY = "humidity"

    class SensorStateClass:
        MEASUREMENT = "measurement"
        TOTAL_INCREASING = "total_increasing"

    def callback(func):
        return func

    def async_get_clientsession(hass):
        return None

    config_entries.ConfigFlow = ConfigFlow
    config_entries.ConfigEntry = ConfigEntry
    config_entries.OptionsFlowWithConfigEntry = OptionsFlowWithConfigEntry

    const.ATTR_TEMPERATURE = "temperature"
    const.CONF_NAME = "name"
    const.CONCENTRATION_MICROGRAMS_PER_CUBIC_METER = "ug/m3"
    const.CONCENTRATION_PARTS_PER_MILLION = "ppm"
    const.PERCENTAGE = "%"

    class UnitOfPower:
        WATT = "W"

    class UnitOfTemperature:
        CELSIUS = "C"

    class Platform:
        LIGHT = "light"
        CLIMATE = "climate"
        SWITCH = "switch"
        FAN = "fan"
        SENSOR = "sensor"

    const.Platform = Platform
    const.UnitOfPower = UnitOfPower
    const.UnitOfTemperature = UnitOfTemperature

    core.HomeAssistant = HomeAssistant
    core.ServiceCall = ServiceCall
    core.callback = callback

    aiohttp_client.async_get_clientsession = async_get_clientsession

    class SelectSelectorConfig(dict):
        def __init__(self, **kwargs):
            super().__init__(**kwargs)

    class SelectSelector:
        def __init__(self, config):
            self.config = config

    class SelectSelectorMode:
        DROPDOWN = "dropdown"

    class SelectOptionDict(dict):
        def __init__(self, **kwargs):
            super().__init__(**kwargs)

    class ConfigEntryNotReady(Exception):
        pass

    class HomeAssistantError(Exception):
        pass

    class Store:
        def __init__(self, hass, version, key):
            self.key = key

    selector.SelectOptionDict = SelectOptionDict
    entity_registry.async_get = lambda hass: None
    storage.Store = Store
    exceptions.ConfigEntryNotReady = ConfigEntryNotReady
    exceptions.HomeAssistantError = HomeAssistantError
    helpers.entity_registry = entity_registry
    selector.SelectSelector = SelectSelector
    selector.SelectSelectorConfig = SelectSelectorConfig
    selector.SelectSelectorMode = SelectSelectorMode
    helpers.selector = selector
    entity.DeviceInfo = DeviceInfo
    entity_platform.AddEntitiesCallback = AddEntitiesCallback
    update_coordinator.CoordinatorEntity = CoordinatorEntity
    update_coordinator.DataUpdateCoordinator = DataUpdateCoordinator
    update_coordinator.UpdateFailed = UpdateFailed

    sensor.SensorDeviceClass = SensorDeviceClass
    sensor.SensorEntity = SensorEntity
    sensor.SensorStateClass = SensorStateClass

    climate.ClimateEntity = ClimateEntity
    climate.ClimateEntityFeature = ClimateEntityFeature
    climate.HVACMode = HVACMode
    fan.FanEntity = FanEntity
    fan.FanEntityFeature = FanEntityFeature
    switch.SwitchEntity = SwitchEntity
    aiohttp.ClientSession = ClientSession
    aiohttp.ClientError = ClientError
    voluptuous.Schema = Schema
    voluptuous.Optional = Optional
    voluptuous.Required = Required

    sys.modules.update(
        {
            "aiohttp": aiohttp,
            "voluptuous": voluptuous,
            "homeassistant": ha,
            "homeassistant.components": components,
            "homeassistant.config_entries": config_entries,
            "homeassistant.const": const,
            "homeassistant.core": core,
            "homeassistant.helpers": helpers,
            "homeassistant.helpers.aiohttp_client": aiohttp_client,
            "homeassistant.helpers.selector": selector,
            "homeassistant.helpers.entity_registry": entity_registry,
            "homeassistant.helpers.storage": storage,
            "homeassistant.exceptions": exceptions,
            "homeassistant.components.persistent_notification": persistent_notification,
            "homeassistant.helpers.entity": entity,
            "homeassistant.helpers.entity_platform": entity_platform,
            "homeassistant.helpers.update_coordinator": update_coordinator,
            "homeassistant.components.sensor": sensor,
            "homeassistant.components.climate": climate,
            "homeassistant.components.fan": fan,
            "homeassistant.components.switch": switch,
        }
    )
