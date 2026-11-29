"""With the zone lights on, upstream's H60B0 light mode select and ripple flow number are not created.

The zone lights already pick which zones are lit, and the ripple zone has its
own flow rate. The device is synthetic.
"""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest

from custom_components.govee import number as number_mod
from custom_components.govee import select as select_mod
from custom_components.govee import zone_state
from custom_components.govee.const import CONF_ENABLE_ZONE_LIGHTS
from custom_components.govee.models import GoveeCapability, GoveeDevice
from custom_components.govee.models.device import CAPABILITY_ON_OFF, CAPABILITY_TOGGLE, DEVICE_TYPE_LIGHT, INSTANCE_POWER
from custom_components.govee.zone_state import light_mode_select_suppressed, ripple_flow_number_suppressed

ZONES_ON = {CONF_ENABLE_ZONE_LIGHTS: True}
H60B0_TOGGLES = ("bottomLightToggle", "rippleLightToggle", "sideLightToggle")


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
    def test_both_follow_the_zone_lights_option(self, options: dict, expected: bool) -> None:
        entry = _entry(options)

        assert light_mode_select_suppressed(entry, _device()) is expected
        assert ripple_flow_number_suppressed(entry, _device()) is expected

    def test_a_sku_with_no_zone_profile_keeps_both(self) -> None:
        device = _device("H60B3", ("nebulaLightToggle", "sideLightToggle", "bottomLightToggle"))

        assert light_mode_select_suppressed(_entry(ZONES_ON), device) is False
        assert ripple_flow_number_suppressed(_entry(ZONES_ON), device) is False

    def test_the_select_stays_while_one_of_its_toggles_has_no_zone_light(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(zone_state, "modelled_zone_keys", lambda sku: ("ripple",))

        assert light_mode_select_suppressed(_entry(ZONES_ON), _device()) is False
        assert ripple_flow_number_suppressed(_entry(ZONES_ON), _device()) is True

    def test_a_lamp_with_no_modes_keeps_no_select(self) -> None:
        device = _device(toggles=("rippleLightToggle", "sideLightToggle"))

        assert light_mode_select_suppressed(_entry(ZONES_ON), device) is False


class TestSetup:
    @pytest.mark.parametrize(("options", "created"), [(ZONES_ON, False), ({}, True)])
    async def test_the_light_mode_select(self, options: dict, created: bool) -> None:
        added: list = []

        await select_mod.async_setup_entry(MagicMock(), _entry(options, _device()), added.extend)

        assert any(isinstance(e, select_mod.GoveeLightModeSelectEntity) for e in added) is created

    @pytest.mark.parametrize(("options", "created"), [(ZONES_ON, False), ({}, True)])
    async def test_the_ripple_flow_number(self, options: dict, created: bool) -> None:
        added: list = []

        await number_mod.async_setup_entry(MagicMock(), _entry(options, _device()), added.extend)

        assert any(isinstance(e, number_mod.GoveeRippleFlowNumber) for e in added) is created
