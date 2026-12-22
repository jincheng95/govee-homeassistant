"""With the zone lights on, upstream's H60B0 section lights and ripple flow number are not created.

The zone lights already drive the same parts, and the ripple zone has its own
flow rate. The device is synthetic.
"""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest

from custom_components.govee import light as light_mod
from custom_components.govee import number as number_mod
from custom_components.govee import switch as switch_mod
from custom_components.govee import zone_state
from custom_components.govee.const import CONF_ENABLE_ZONE_LIGHTS
from custom_components.govee.models import GoveeCapability, GoveeDevice
from custom_components.govee.models.device import CAPABILITY_ON_OFF, CAPABILITY_TOGGLE, DEVICE_TYPE_LIGHT, INSTANCE_POWER
from custom_components.govee.zone_state import ripple_flow_number_suppressed

ZONES_ON = {CONF_ENABLE_ZONE_LIGHTS: True}
H60B0_TOGGLES = ("bottomLightToggle", "rippleLightToggle", "sideLightToggle")
SECTION_LIGHTS = (light_mod.GoveeRippleLight, light_mod.GoveeSideLight, light_mod.GoveeBottomLight)


def _device(sku: str = "H60B0", toggles: tuple[str, ...] = H60B0_TOGGLES) -> GoveeDevice:
    return GoveeDevice(
        device_id="AA:BB:CC:DD:EE:FF:60:B0",
        sku=sku,
        name="Floor lamp",
        device_type=DEVICE_TYPE_LIGHT,
        capabilities=(
            GoveeCapability(type=CAPABILITY_ON_OFF, instance=INSTANCE_POWER, parameters={}),
            *(GoveeCapability(type=CAPABILITY_TOGGLE, instance=t, parameters={}) for t in toggles),
        ),
    )


def _entry(options: dict, *devices) -> MagicMock:
    coordinator = MagicMock()
    coordinator.devices = {device.device_id: device for device in devices}
    coordinator.async_get_scenes = AsyncMock(return_value=[])
    coordinator.async_get_diy_scenes = AsyncMock(return_value=[])
    entry = MagicMock()
    entry.runtime_data = coordinator
    entry.options = options
    return entry


class TestHelpers:
    @pytest.mark.parametrize(("options", "expected"), [(ZONES_ON, True), ({}, False), ({CONF_ENABLE_ZONE_LIGHTS: 1}, False)])
    def test_the_flow_number_follows_the_zone_lights_option(self, options: dict, expected: bool) -> None:
        assert ripple_flow_number_suppressed(_entry(options), _device()) is expected

    def test_a_sku_with_no_zone_profile_keeps_it(self) -> None:
        device = _device("H60B3", ("nebulaLightToggle", "sideLightToggle", "bottomLightToggle"))

        assert ripple_flow_number_suppressed(_entry(ZONES_ON), device) is False


class TestSetup:
    @pytest.mark.parametrize(("options", "created"), [(ZONES_ON, set()), ({}, set(SECTION_LIGHTS))])
    async def test_the_section_lights(self, options: dict, created: set) -> None:
        added: list = []

        await light_mod.async_setup_entry(MagicMock(), _entry(options, _device()), added.extend)

        assert {type(e) for e in added if isinstance(e, SECTION_LIGHTS)} == created

    async def test_a_section_light_stays_while_its_part_has_no_zone_light(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(zone_state, "modelled_zone_keys", lambda sku: ("ripple",))
        added: list = []

        await light_mod.async_setup_entry(MagicMock(), _entry(ZONES_ON, _device()), added.extend)

        assert {type(e) for e in added if isinstance(e, SECTION_LIGHTS)} == {
            light_mod.GoveeSideLight,
            light_mod.GoveeBottomLight,
        }

    @pytest.mark.parametrize("options", [ZONES_ON, {}])
    async def test_no_part_gets_an_on_off_switch(self, options: dict) -> None:
        added: list = []

        await switch_mod.async_setup_entry(MagicMock(), _entry(options, _device()), added.extend)

        assert not any(isinstance(e, switch_mod.GoveeNamedLightSwitchEntity) for e in added)

    @pytest.mark.parametrize(("options", "created"), [(ZONES_ON, False), ({}, True)])
    async def test_the_ripple_flow_number(self, options: dict, created: bool) -> None:
        added: list = []

        await number_mod.async_setup_entry(MagicMock(), _entry(options, _device()), added.extend)

        assert any(isinstance(e, number_mod.GoveeRippleFlowNumber) for e in added) is created


class TestZonePowerReport:
    def test_a_report_reaches_the_section_lights(self) -> None:
        coordinator = MagicMock()
        state = coordinator.get_state.return_value
        state.toggles = {"rippleLightToggle": True, "bottomLightToggle": False}
        states = {"ripple": False, "downlight": True}

        zone_state._mirror_toggles(coordinator, "lamp", states)
        zone_state._mirror_toggles(coordinator, "lamp", states)

        assert state.toggles == {"rippleLightToggle": False, "bottomLightToggle": True}
        coordinator.async_update_listeners.assert_called_once_with()

    def test_an_unknown_device_is_ignored(self) -> None:
        coordinator = MagicMock()
        coordinator.get_state.return_value = None

        zone_state._mirror_toggles(coordinator, "lamp", {"ripple": True})

        coordinator.async_update_listeners.assert_not_called()
