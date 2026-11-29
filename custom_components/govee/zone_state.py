"""Transport-independent zone state for multi-zone lamps (fork feature).

One lamp's zones are driven from two entity platforms (``switch.py`` and
``platforms/zone_light.py``) that cannot see each other, so zone state lives in
one registry per coordinator, keyed ``(device_id, zone_key)``, with entities
subscribing to the zones they show. :meth:`ZoneStateRegistry.apply` records a
command and enforces the profile's
:class:`~.api.protocol.profiles.MaxSimultaneousZones` — a fixed weakest-first
displacement ranking, applied below the choice of transport so a zone the lamp
drops is corrected whether the write went out over LAN or over the cloud.
:meth:`ZoneStateRegistry.reconcile` applies the lamp's own zone power report
where the profile declares one.
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Iterable, Mapping
from typing import TYPE_CHECKING, Any, Final

from .api.protocol import (
    Capability,
    DeviceProfile,
    GoveeProtocolError,
    MaxSimultaneousZones,
    get_profile,
)
from .api.zone_power_report import decode_payload as decode_zone_power_payload
from .const import (
    CONF_ENABLE_LAN_RAW_WRITE,
    CONF_ENABLE_MQTT_CONTROL,
    CONF_ENABLE_ZONE_LIGHTS,
    DEFAULT_ENABLE_MQTT_CONTROL,
    DEFAULT_ENABLE_ZONE_LIGHTS,
)

if TYPE_CHECKING:
    from homeassistant.config_entries import ConfigEntry

    from .coordinator import GoveeCoordinator
    from .models import GoveeDevice

_LOGGER = logging.getLogger(__name__)

# Cloud capability instance -> profile zone key. The cloud names the parts after
# what they look like; the profile table names them after what the firmware
# calls them, so the join has to be explicit.
ZONE_KEY_BY_TOGGLE: Final[dict[str, str]] = {
    "rippleLightToggle": "ripple",
    "sideLightToggle": "ring",
    "bottomLightToggle": "downlight",
}

_RIPPLE_TOGGLE: Final = "rippleLightToggle"

# Attribute the lazily-built registry is cached under on the coordinator. Kept
# out of the coordinator's __init__ on purpose: no upstream line to conflict.
_REGISTRY_ATTR: Final = "_govee_zone_state_registry"

ZoneSetter = Callable[[bool], None]


def profile_for(sku: str) -> DeviceProfile | None:
    """The raw-protocol profile for ``sku``, or None when the table has no entry."""
    try:
        return get_profile(sku)
    except GoveeProtocolError:
        return None


def modelled_zone_keys(sku: str) -> tuple[str, ...]:
    """Zone keys of ``sku`` that this integration can actually drive.

    A zone qualifies when the profile gives it a zone byte *and* declares
    ``ZONE_POWER`` for it. That filter is what keeps the H60B0's two
    colour-strip pseudo-zones (``top_side``, ``top_side_platform``, both
    declared with an empty capability set) out of the entity model without
    naming them here.
    """
    profile = profile_for(sku)
    if profile is None:
        return ()
    return tuple(
        zone.key for zone in profile.zones if zone.zone_byte is not None and Capability.ZONE_POWER in zone.capabilities
    )


def zone_lights_enabled(entry: ConfigEntry) -> bool:
    """Whether the zone-light entity model should be built for this entry.

    ``enable_zone_lights`` alone decides. Every zone capability past on/off
    exists only as a raw LAN frame — the cloud cannot address a single zone at
    all — so the zone entities simply *use* that transport unconditionally
    rather than asking a second option's permission for their only pipe.
    ``enable_lan_raw_write`` gates the optional fast paths that do have a cloud
    equivalent (segment paints); pairing it with this one meant switching a
    fast path off deleted the zone and DIY entities, history included.

    Strictly a boolean check, not a truthiness one. This option *removes*
    entities when it is on, and the options flow only ever stores real bools —
    so anything else (a half-migrated entry, a stub) is treated as off. Failing
    towards "keep the switches" is the recoverable direction.

    Args:
        entry: The integration's config entry.

    Returns:
        True when zone lights should replace the zone switches.
    """
    return entry.options.get(CONF_ENABLE_ZONE_LIGHTS, DEFAULT_ENABLE_ZONE_LIGHTS) is True


def raw_settings_enabled(entry: ConfigEntry) -> bool:
    """Whether the setting entities that only raw frames can carry are built.

    ``enable_lan_raw_write`` decides, because every raw tier requires it.
    Strictly a boolean check, as for :func:`zone_lights_enabled`.
    """
    return entry.options.get(CONF_ENABLE_LAN_RAW_WRITE) is True


def raw_queries_enabled(entry: ConfigEntry) -> bool:
    """Whether raw queries can read a device's settings.

    A raw query is answered only over MQTT ``ptReal``, so it needs
    ``enable_mqtt_control`` as well as :func:`raw_settings_enabled`.
    """
    return raw_settings_enabled(entry) and bool(
        entry.options.get(CONF_ENABLE_MQTT_CONTROL, DEFAULT_ENABLE_MQTT_CONTROL)
    )


def segment_blending_switch(entry: ConfigEntry, device: GoveeDevice) -> bool:
    """Whether the device gets the segment blending switch.

    The cloud ``gradientToggle`` capability always gives it one. A profile
    that encodes ``Capability.GRADIENT`` gives it one while
    :func:`raw_settings_enabled` holds.
    """
    if device.supports_segment_blending:
        return True
    return raw_only_segment_blending(device) and raw_settings_enabled(entry)


def raw_only_segment_blending(device: GoveeDevice) -> bool:
    """Whether only the raw ``GRADIENT`` frame can carry the device's segment blending."""
    if device.is_group or device.supports_segment_blending:
        return False
    profile = profile_for(device.sku)
    return profile is not None and profile.supports(Capability.GRADIENT)


def zone_switch_suppressed(entry: ConfigEntry, sku: str, toggle_instance: str) -> bool:
    """Whether ``toggle_instance``'s switch should give way to a zone light.

    Two entities for one zone — ``switch.lamp_ripple_light`` next to
    ``light.lamp_ripple`` — would show up twice in every entity picker, voice
    assistant and area card, and the two optimistic states would drift apart the
    moment one of them was used. So when the option is on, the light wins and
    the switch is not created for the zones the light covers. Switch unique ids
    are *not* reused by the lights, so turning the option back off restores the
    original switch entities, history and all.
    """
    if not zone_lights_enabled(entry):
        return False
    zone_key = ZONE_KEY_BY_TOGGLE.get(toggle_instance)
    return zone_key is not None and zone_key in modelled_zone_keys(sku)


def light_mode_select_suppressed(entry: ConfigEntry, device: GoveeDevice) -> bool:
    """Whether the device's light mode select gives way to the zone lights.

    The select picks which exclusive zones are lit, which the zone lights
    already do. It goes when every toggle it drives belongs to a zone light.
    """
    toggles = [toggle for mode in device.light_toggle_modes.values() for toggle in mode]
    return bool(toggles) and all(zone_switch_suppressed(entry, device.sku, toggle) for toggle in toggles)


def ripple_flow_number_suppressed(entry: ConfigEntry, device: GoveeDevice) -> bool:
    """Whether the device's ripple flow number gives way to the ripple zone's flow rate."""
    if not zone_switch_suppressed(entry, device.sku, _RIPPLE_TOGGLE):
        return False
    profile = profile_for(device.sku)
    zone_key = ZONE_KEY_BY_TOGGLE[_RIPPLE_TOGGLE]
    return profile is not None and any(
        zone.key == zone_key and Capability.ZONE_FLOW_RATE in zone.capabilities for zone in profile.zones
    )


class ZoneStateRegistry:
    """Optimistic per-zone state for one coordinator's devices."""

    def __init__(self, coordinator: GoveeCoordinator) -> None:
        """Initialize an empty registry for ``coordinator``."""
        self._coordinator = coordinator
        self._state: dict[tuple[str, str], bool] = {}
        self._listeners: dict[tuple[str, str], list[ZoneSetter]] = {}

    def is_on(self, device_id: str, zone_key: str) -> bool:
        """Last state commanded for a zone (False when never commanded)."""
        return self._state.get((device_id, zone_key), False)

    def seed(self, device_id: str, zone_key: str, on: bool) -> None:
        """Set a zone's state without notifying or applying the constraint.

        For restore only: the value came *from* the entities, so echoing it back
        at them is noise, and a restored pair of lit zones is a picture the lamp
        already accepted once.
        """
        self._state[(device_id, zone_key)] = on

    def register(self, device_id: str, zone_key: str, setter: ZoneSetter) -> Callable[[], None]:
        """Subscribe ``setter`` to a zone. Returns an unsubscribe callable."""
        listeners = self._listeners.setdefault((device_id, zone_key), [])
        listeners.append(setter)

        def _unsub() -> None:
            try:
                listeners.remove(setter)
            except ValueError:  # pragma: no cover - double removal
                pass

        return _unsub

    def apply(self, device_id: str, sku: str, zone_key: str, on: bool) -> list[str]:
        """Record a zone command and enforce the profile's simultaneity limit.

        Args:
            device_id: The Govee device the zone belongs to.
            sku: Its model, used to look the profile (and constraints) up.
            zone_key: The profile zone key just commanded.
            on: The state commanded.

        Returns:
            The zone keys the hardware just switched off as a side effect, in
            the order the profile displaces them.
        """
        self._state[(device_id, zone_key)] = on
        self._notify(device_id, zone_key, on)
        if not on:
            return []

        profile = profile_for(sku)
        if profile is None:
            return []

        lit = {key for key in modelled_zone_keys(sku) if key != zone_key and self.is_on(device_id, key)}
        displaced = displaced_zone_keys(profile, zone_key, lit)
        for key in displaced:
            _LOGGER.debug(
                "Govee zone state: %s zone %s displaced %s (hardware limit)",
                device_id,
                zone_key,
                key,
            )
            self._state[(device_id, key)] = False
            self._notify(device_id, key, False)
        return displaced

    def reconcile(self, device_id: str, states: Mapping[str, bool]) -> list[str]:
        """Apply reported zone states, notifying only the zones that changed.

        A report is the lamp's whole picture, so no displacement rule runs.

        Args:
            device_id: The Govee device the zones belong to.
            states: Zone key to reported lit state.

        Returns:
            The zone keys whose state changed.
        """
        changed: list[str] = []
        for zone_key, on in states.items():
            if self.is_on(device_id, zone_key) == on:
                continue
            self._state[(device_id, zone_key)] = on
            self._notify(device_id, zone_key, on)
            changed.append(zone_key)
        return changed

    def _notify(self, device_id: str, zone_key: str, on: bool) -> None:
        for setter in list(self._listeners.get((device_id, zone_key), ())):
            setter(on)


def displaced_zone_keys(profile: DeviceProfile, zone_key: str, lit: Iterable[str]) -> list[str]:
    """Zones the hardware turns off because ``zone_key`` was turned on.

    The limit and the zone set come from the profile's
    :class:`MaxSimultaneousZones` entries. ``displacement_order`` is weakest
    first: the first listed zone that is currently lit is the one that goes
    dark. ``zone_key`` itself is never displaced.
    """
    lit_set = set(lit)
    displaced: list[str] = []
    for constraint in _constraints_for(profile, zone_key):
        on_now = [
            key
            for key in constraint.displacement_order
            if key == zone_key or (key in lit_set and key not in displaced)
        ]
        for key in constraint.displacement_order:
            if len(on_now) <= constraint.limit:
                break
            if key == zone_key or key not in on_now:
                continue
            on_now.remove(key)
            displaced.append(key)
    return displaced


def _constraints_for(profile: DeviceProfile, zone_key: str) -> tuple[MaxSimultaneousZones, ...]:
    """The profile's simultaneity constraints that cover ``zone_key``."""
    return tuple(constraint for constraint in profile.constraints if zone_key in constraint.displacement_order)


# Entry points used by the platforms


def registry(coordinator: GoveeCoordinator) -> ZoneStateRegistry:
    """The coordinator's zone-state registry, built on first use."""
    existing: ZoneStateRegistry | None = getattr(coordinator, _REGISTRY_ATTR, None)
    if existing is None:
        existing = ZoneStateRegistry(coordinator)
        setattr(coordinator, _REGISTRY_ATTR, existing)
    return existing


def apply_power_report(coordinator: GoveeCoordinator, device_id: str, sku: str, payload: Mapping[str, Any]) -> list[str]:
    """Reconcile a device's zones from the zone power report in ``payload``.

    The zone bits are applied only while the report's lamp bit is set: the
    lamp clears them when it powers off, so an off report says nothing about
    which zones come back.

    Args:
        coordinator: The coordinator owning the device.
        device_id: The device the payload was attributed to.
        sku: Its model, used to look the profile up.
        payload: The parsed inbound MQTT message, ``op`` object included.

    Returns:
        The zone keys whose state changed.
    """
    profile = profile_for(sku)
    if profile is None:
        return []
    report = decode_zone_power_payload(payload, profile)
    if report is None or not report.lamp_on:
        return []
    modelled = modelled_zone_keys(sku)
    states = {key: on for key, on in report.zones.items() if key in modelled}
    changed = registry(coordinator).reconcile(device_id, states)
    if changed:
        _LOGGER.debug("Govee zone state: %s zone power report changed %s", device_id, changed)
    return changed


def note_zone_power(entity: Any, on: bool) -> list[str]:
    """Record a zone power change made by a zone *switch* over any transport.

    Called from ``switch.py`` after the cloud command succeeds, so a cloud
    toggle applies the displacement constraint exactly like the LAN path does.
    A no-op for named-light toggles that are not profile zones (the ceiling-fan
    main/background lights, for instance).

    Returns:
        The zone keys displaced, for logging/tests. Empty when not a zone.
    """
    zone_key = ZONE_KEY_BY_TOGGLE.get(_toggle_instance(entity))
    if zone_key is None:
        return []
    device_id = _device_id(entity)
    if device_id is None:
        return []
    return registry(_coordinator(entity)).apply(device_id, _sku(entity), zone_key, on)


def register_zone_switch(entity: Any) -> Callable[[], None]:
    """Subscribe a zone *switch* entity to its zone. Returns an unsubscribe.

    Called from ``switch.py``'s ``async_added_to_hass``. Without it a switch
    displaced by a command issued from a zone light (or by another switch under
    the option's off/on transition) would keep showing "on".
    """
    zone_key = ZONE_KEY_BY_TOGGLE.get(_toggle_instance(entity))
    device_id = _device_id(entity)
    if zone_key is None or device_id is None:
        return lambda: None

    store = registry(_coordinator(entity))
    store.seed(device_id, zone_key, _switch_is_on(entity))

    def _set(on: bool) -> None:
        set_switch_state(entity, on)

    return store.register(device_id, zone_key, _set)


# Coordinator / entity internals, read in exactly one place each. An upstream
# rename of any of these is a one-line fix in this block.


def _coordinator(entity: Any) -> GoveeCoordinator:
    """The coordinator owning ``entity``."""
    return entity.coordinator  # type: ignore[no-any-return]


def _device_id(entity: Any) -> str | None:
    """The Govee device id behind ``entity``."""
    return getattr(entity, "_device_id", None)


def _sku(entity: Any) -> str:
    """The device SKU (``H60B0``), used to look the profile up."""
    return str(getattr(getattr(entity, "_device", None), "sku", "") or "")


def _toggle_instance(entity: Any) -> str:
    """The cloud capability instance a switch drives (``rippleLightToggle``)."""
    return str(getattr(entity, "_toggle_instance", "") or "")


def _switch_is_on(entity: Any) -> bool:
    """Current optimistic state of a zone switch."""
    return bool(getattr(entity, "_is_on", False))


def set_switch_state(entity: Any, on: bool) -> None:
    """Write a zone switch's optimistic state, mirror it, and notify HA.

    The mirror goes into ``state.toggles[<instance>]``, which the named-light
    switch reads in preference to its own flag, so a raw write is not undone
    by the last cloud ToggleCommand recorded there.
    """
    entity._is_on = on
    instance = _toggle_instance(entity)
    device_id = _device_id(entity)
    if instance and device_id:
        state = _coordinator(entity).get_state(device_id)
        if state is not None:
            state.toggles[instance] = on
    entity.async_write_ha_state()
