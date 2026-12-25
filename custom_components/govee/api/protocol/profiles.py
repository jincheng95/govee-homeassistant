"""Declarative per-SKU capability table.

Adding a SKU is adding one table entry: nothing in this package branches on
``sku ==``. Data lives here — zone bytes, segment counts, kelvin ranges, hardware
constraints, and the per-capability constant block (sub-mode byte, attribute
byte, and the segment-mask offset, which differs **by attribute**); frame layouts
live in :mod:`.encoders`. :data:`UNKNOWN` makes the codec raise rather than
guess. ``transports`` is a permission set, not a preference order, and a gate no
raw sender can detect a mismatch on — callers must check
:meth:`DeviceProfile.carries` before sending.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from enum import Enum, unique
from typing import Any, Final

from .encoders import ENCODERS
from .errors import GoveeProtocolError


class Unknown:
    """Sentinel for a byte constant we have not yet verified against hardware."""

    _instance: Unknown | None = None

    def __new__(cls) -> Unknown:
        if cls._instance is None:
            cls._instance = super().__new__(cls)
        return cls._instance

    def __repr__(self) -> str:  # pragma: no cover - debug aid
        return "UNKNOWN"

    def __bool__(self) -> bool:
        return False


UNKNOWN: Final = Unknown()

ConstantValue = int | Unknown
Constants = Mapping[str, ConstantValue]


@unique
class Transport(str, Enum):
    """A pipe that can carry raw frames to a device.

    The bytes are identical on all three; only the framing around them and the
    set of SKUs that listen differ.
    """

    LAN_RAW = "lan_raw"
    """``ptReal`` frames in a JSON envelope, UDP to the device's command port."""

    BLE_ENCRYPTED = "ble_encrypted"
    """GATT write after a session handshake, frames encrypted under the key.

    Recorded, not implemented: this integration has no encrypted-BLE raw tier,
    so ``carries(BLE_ENCRYPTED)`` is never consulted on the write path. It
    stays in the table because it is a measured fact about the SKU — the same
    kind of fact as ``ble_manufacturer_id`` — and the day a tier exists the
    table already says which lamps would take it.
    """

    BLE_PLAINTEXT = "ble_plaintext"
    """Same characteristic and the same 20-byte frames, no handshake, no crypto."""

    MQTT_PTREAL = "mqtt_ptreal"
    """The same ``ptReal`` envelope, published to the device's cloud MQTT topic.

    Govee's own app drives remote segment control this way, and the frames are
    byte-identical to the LAN ones (reference §1.3: the layout is
    transport-neutral). It is the slowest raw pipe (~300-500 ms, and it leaves
    the house) but the only one that works when nothing local does.
    """


BLE_MANUFACTURER_MODERN: Final = 0x8843
"""Advertisement manufacturer id of the modern stack (LAN raw + encrypted BLE)."""

BLE_MANUFACTURER_PLAINTEXT_H6076: Final = 0x8802
"""Advertisement manufacturer id of the H6076 generation that takes plaintext BLE."""

BLE_MANUFACTURER_LEGACY: Final = 0x8803
"""Advertisement manufacturer id of the legacy stack (plaintext BLE only)."""

SLEEP_TAIL_STRING: Final = 0x000003E8
"""Sleep-timer tail ``00 00 03 e8`` of the string lights."""

SLEEP_TAIL_LAMP: Final = 0x00FF3200
"""Sleep-timer tail ``00 ff 32 00`` of the uplighter and the floor lamp."""

SLEEP_TAIL_BAR: Final = 0x00000000
"""Sleep-timer tail ``00 00 00 00`` of the light bar."""


@unique
class Capability(str, Enum):
    """Everything the raw-LAN layer can express, whether or not a SKU has it."""

    POWER = "power"
    BRIGHTNESS = "brightness"
    ZONE_POWER = "zone_power"
    ZONE_COLOR = "zone_color"
    ZONE_BRIGHTNESS = "zone_brightness"
    ZONE_COLOR_TEMP = "zone_color_temp"
    ZONE_FLOW_RATE = "zone_flow_rate"
    SEGMENT_COLOR = "segment_color"
    SEGMENT_BRIGHTNESS = "segment_brightness"
    SEGMENT_COLOR_TEMP = "segment_color_temp"
    BAR_POWER_MASK = "bar_power_mask"
    MODE_SELECT = "mode_select"
    QUERY = "query"
    GRADIENT = "gradient"
    POWER_OFF_MEMORY = "power_off_memory"
    LIGHT_TIMER = "light_timer"
    SLEEP_TIMER = "sleep_timer"
    WAKE_UP = "wake_up"


@dataclass(frozen=True)
class CapabilitySpec:
    """How one capability is encoded for one SKU."""

    encoder: str
    """Key into :data:`~.encoders.ENCODERS`."""

    constants: Constants = field(default_factory=dict)
    """Byte constants handed to the encoder: sub_mode, attribute, mask_offset."""

    verified: bool = True
    """True when a frame of this exact shape has been seen to work on hardware."""

    note: str = ""

    @property
    def known(self) -> bool:
        """False when any constant is UNKNOWN, i.e. the codec must refuse."""
        return all(not isinstance(value, Unknown) for value in self.constants.values())


@dataclass(frozen=True)
class ZoneSpec:
    """One addressable zone. ``zone_byte`` is None for SKUs with no zone byte."""

    key: str
    name: str
    zone_byte: int | None
    segments: int = 0
    capabilities: frozenset[Capability] = frozenset()
    power_bit: int | None = None
    """Bit of the zone power report that is set while this zone is lit."""
    note: str = ""

    @property
    def segmented(self) -> bool:
        return self.segments > 0


@dataclass(frozen=True)
class KelvinRange:
    """Usable colour-temperature range, in kelvin."""

    minimum: int
    maximum: int
    verified: bool = True
    note: str = ""

    def clamp(self, kelvin: int) -> int:
        return max(self.minimum, min(self.maximum, int(kelvin)))


@dataclass(frozen=True)
class MaxSimultaneousZones:
    """Hardware limit: at most ``limit`` of these zones can be lit at once.

    ``displacement_order`` lists the zones **weakest first**. When enabling a
    zone would exceed ``limit``, the lamp drops the first zone in this order
    that is currently lit; the zone just enabled always survives. The ranking
    is fixed hardware behaviour, not a recency rule — which order the incumbent
    zones were switched on in makes no difference.

    Declarative only: this package emits frames and does not track state, so
    the constraint is recorded here for the consumer that owns zone state to
    read out of the table rather than rediscover by eye.
    """

    limit: int
    displacement_order: tuple[str, ...]
    note: str = ""


@dataclass(frozen=True)
class SegmentZoneSpec:
    """Which zone owns the device's flat per-segment entities.

    Two different wire forms address "a segment":

    * **Mask-only** (H6046, H6076) — a dedicated ``SEGMENT_COLOR`` /
      ``SEGMENT_BRIGHTNESS`` capability with no zone byte at all. Those SKUs
      model it as a zone whose ``zone_byte`` is None and leave this field unset.
    * **Zone + mask** (H60B0) — there *is* no segment capability. The 8
      addressable LEDs belong to the ring ZONE, and painting them is the
      ordinary ``ZONE_COLOR`` / ``ZONE_BRIGHTNESS`` frame with the zone's
      segment mask filled in.

    A consumer holding flat 0-based segment indices cannot tell those apart
    from the capability set alone, so the second case is declared here: "this
    SKU's segments live on zone X". The mask offsets stay where they already
    are — per-attribute constants on the zone capabilities — so nothing about
    the frame layout moves into this spec.
    """

    zone_key: str
    note: str = ""


@dataclass(frozen=True)
class DiyZoneSpec:
    """One zone's slot in the DIY effect payload, in wire order.

    ``modes`` is the bound name→int table for this zone's picker. The two
    zones do NOT share an enum (ripple twinkle = 11, ring twinkle = 3), and
    the ripple's table is known incomplete — it demonstrably accepts ring-enum
    ints on top of its own, because the app's "Simple" authoring mode writes
    the ring int into both records. Consumers should therefore offer these
    names but tolerate raw ints.
    """

    zone_key: str
    modes: Mapping[str, int]
    has_direction: bool = False
    has_flow_rate: bool = False
    mode_fields: Mapping[int, bytes] = field(default_factory=dict)
    """Fixed bytes a mode carries between its speed and its colour count.

    Keyed by mode int. A mode absent here has no such field.
    """
    note: str = ""


@dataclass(frozen=True)
class DiyEffectSpec:
    """How this SKU takes a DIY effect upload.

    ``marker`` is the per-effect-type multipacket marker byte, echoed by the
    commit frame (0x58 for a DIY; a music palette uses 0x41). ``zones`` is the
    payload's record order — every zone always gets a record, "off" zones an
    empty one, so the order is wire truth, not preference.
    """

    marker: int
    zones: tuple[DiyZoneSpec, ...]
    verified: bool = True
    note: str = ""

    def zone(self, key: str) -> DiyZoneSpec:
        for zone in self.zones:
            if zone.zone_key == key:
                return zone
        raise GoveeProtocolError(
            f"no DIY record for zone {key!r} (have: {[z.zone_key for z in self.zones]})"
        )


@dataclass(frozen=True)
class MusicEffectSpec:
    """How this SKU takes a music effect.

    The commit is ``33 05 <music sub-mode> <effect> <sensitivity>``, followed by
    ``<soft> <manual> <R G B>`` when ``commit_options`` is set. A palette effect
    may first upload ``<effect> <count> <RGB>xN <tail>`` as an ``0xA3``
    multipacket under ``marker``, where ``<tail>`` is that effect's constant
    from ``palette_tails``. With ``palette_style`` set, a ``<style>`` byte
    follows the tail: 0 for dynamic, 1 for soft.
    """

    marker: int
    effects: Mapping[str, int]
    """Effect name to effect id."""

    palette_effects: frozenset[int]
    """Effect ids that take a palette upload."""

    max_sensitivity: int
    """Highest sensitivity the commit takes; the lowest is 0."""

    max_colors: int
    """Largest palette the upload takes."""

    palette_tails: Mapping[int, bytes] = field(default_factory=dict)
    """Bytes written after the colours, per effect id. Their meaning is not known."""

    default_palette: tuple[tuple[int, int, int], ...] = ()
    """The palette a caller uploads when it has none of its own."""

    commit_options: bool = False
    """Whether the commit carries the soft flag and a manual colour."""

    palette_style: bool = False
    """Whether the palette upload ends with the soft/dynamic style byte.

    When set, ``soft`` goes into that byte and not into the commit.
    """

    note: str = ""


@dataclass(frozen=True)
class DeviceProfile:
    """Everything the codec needs to talk to one SKU."""

    sku: str
    goods_type: int
    name: str
    kelvin: KelvinRange

    transports: tuple[Transport, ...]
    """Pipes this SKU accepts raw frames on. Never empty; order is not read."""

    ble_manufacturer_id: int
    """Advertisement manufacturer id, so a scanner can pick a profile early."""

    zones: tuple[ZoneSpec, ...] = ()
    capabilities: Mapping[Capability, CapabilitySpec] = field(default_factory=dict)
    modes: Mapping[str, ConstantValue] = field(default_factory=dict)
    constraints: tuple[MaxSimultaneousZones, ...] = ()
    diy: DiyEffectSpec | None = None
    music: MusicEffectSpec | None = None
    segment_zone: SegmentZoneSpec | None = None
    """Set when this SKU's segments are painted with the ZONE frame + a mask."""
    segment_readback: bool = False
    """Whether this SKU's cloud status pushes carry ``aa a5`` per-segment frames.

    Reference §6.2. Only the H6046 has been seen to push them unsolicited; on
    every other SKU the frame is a BLE query answer, so a push carrying that
    header would be something else with the same first two bytes. Default False
    means "not observed on this SKU", which keeps an unmarked profile
    dispatching nothing rather than applying a guess to live entities.
    """
    zone_power_report: bool = False
    """Whether this SKU reports zone power in an ``ee 30 01 <bits>`` frame.

    Each zone's :attr:`ZoneSpec.power_bit` locates it in ``<bits>``. Default
    False means not observed on this SKU, so nothing is decoded for it.
    """
    scene_upload: bool = False
    """Whether catalogue scenes upload as raw frames in the :mod:`.scenes` layout.

    True only for a SKU where an uploaded scene has been read back by its
    catalogue code.
    """
    schedule_report: bool = False
    """Whether status pushes carry the ``aa 11`` / ``aa 12`` / ``aa 23`` schedule frames.

    A SKU without it is asked for the schedule capabilities it encodes with
    raw queries (:data:`.status.SCHEDULE_QUERIES`).
    """
    paint_bulbs: int = 0
    """How many LEDs the :mod:`.paint` upload addresses one by one; 0 for none."""
    power_push: bool = False
    """Whether this SKU pushes ``ee 30 01 <on>`` when its power changes (:mod:`.status`)."""
    echoes_raw_writes: bool = False
    """Whether this SKU answers a raw write with a cloud ``ptReal`` message.

    The answer lists ``<byte 0> <byte 1 or marker> 00`` per frame written, and
    comes for a LAN write as well. True only where it has been captured.
    """
    echo_lag_seconds: float = 0.0
    """How long this SKU keeps reporting its PRE-command state after a write.

    A ``devStatus`` poll taken inside this window answers promptly and answers
    *wrong*: it repeats the state the lamp held before the command. §2.1 of the
    protocol reference states the rule — "do not read back sooner than ~1.5 s
    after a write" — with a measured write→visible latency of 0.3–1.1 s.

    A consumer that verifies a write by reading the device back must wait this
    long first, or its confirm can only ever fail. The default of ``0.0`` means
    **not measured on this SKU**, not "answers instantly": it leaves every such
    consumer behaving exactly as it did before the field existed, so a SKU opts
    in only once someone has timed it on hardware.
    """
    position_map_bulbs: int = 0
    """How many bulbs the stored 3D position map covers (:mod:`.positions`); 0 for no map."""
    note: str = ""

    @property
    def segment_zone_key(self) -> str | None:
        """The zone that owns this SKU's segments, or None for mask-only SKUs."""
        return None if self.segment_zone is None else self.segment_zone.zone_key

    @property
    def verified_segment_count(self) -> int | None:
        """How many segments this SKU physically has, or None when unknown.

        This is the **mask width** the table already declares — the number of
        LEDs a segment mask can address — not a second constant that could
        drift away from it. Whichever zone owns the segments (the one named by
        :attr:`segment_zone`, else the one carrying ``SEGMENT_COLOR``) states
        it, and the codec builds masks of exactly that width.

        It is also the entity-count cap; see :mod:`...segment_limit`.

        Returns:
            The physical segment count, or None for a SKU whose profile
            declares no segments at all (nothing to cap).
        """
        key = self.segment_zone_key
        if key is not None:
            return self.zone(key).segments or None
        for zone in self.zones:
            if zone.segmented and Capability.SEGMENT_COLOR in zone.capabilities:
                return zone.segments
        return None

    def zone(self, key: str) -> ZoneSpec:
        for zone in self.zones:
            if zone.key == key:
                return zone
        raise GoveeProtocolError(f"{self.sku} has no zone {key!r} (have: {[z.key for z in self.zones]})")

    def carries(self, transport: Transport) -> bool:
        """Whether raw frames reach this SKU over ``transport``.

        The gate every raw sender must pass before it puts bytes on the wire.
        A sender cannot discover the answer for itself: the raw path is
        fire-and-forget with no reply, so a frame sent down a pipe the SKU
        ignores looks exactly like a frame that worked.

        Args:
            transport: The pipe the caller is about to send on.

        Returns:
            True when this SKU is known to act on raw frames from that pipe.
        """
        return transport in self.transports

    def supports(self, capability: Capability, *, zone: str | None = None) -> bool:
        if capability not in self.capabilities:
            return False
        if zone is None:
            return True
        return capability in self.zone(zone).capabilities


# The table

H60B0: Final = DeviceProfile(
    sku="H60B0",
    echoes_raw_writes=True,
    goods_type=301,
    name="Uplighter",
    # Manufacturer claims 9000 K; above ~6500 K the firmware drops the zone
    # entirely, so 6500 K is a hard cap. 2700 K is the warmest value the
    # vendor's controls write to any zone.
    kelvin=KelvinRange(2700, 6500, verified=True, note="2700 K floor; above ~6500 K the zone drops out"),
    transports=(Transport.LAN_RAW, Transport.BLE_ENCRYPTED, Transport.MQTT_PTREAL),
    ble_manufacturer_id=BLE_MANUFACTURER_MODERN,
    zones=(
        ZoneSpec(
            key="ripple",
            name="TOP",
            zone_byte=1,
            segments=0,
            capabilities=frozenset(
                {
                    Capability.ZONE_POWER,
                    Capability.ZONE_COLOR,
                    Capability.ZONE_BRIGHTNESS,
                    Capability.ZONE_FLOW_RATE,
                }
            ),
            power_bit=0x40,
            note="ripple uplight; app name TOP",
        ),
        ZoneSpec(
            key="ring",
            name="SIDE",
            zone_byte=2,
            segments=8,
            capabilities=frozenset(
                {
                    Capability.ZONE_POWER,
                    Capability.ZONE_COLOR,
                    Capability.ZONE_BRIGHTNESS,
                }
            ),
            power_bit=0x20,
            note="ring uplight, 8 addressable segments; app name SIDE",
        ),
        ZoneSpec(
            key="downlight",
            name="BOTTOM",
            zone_byte=3,
            segments=0,
            capabilities=frozenset(
                {
                    Capability.ZONE_POWER,
                    Capability.ZONE_BRIGHTNESS,
                    Capability.ZONE_COLOR_TEMP,
                }
            ),
            power_bit=0x10,
            note="white-only downlight; app name BOTTOM",
        ),
        ZoneSpec(
            key="top_side_platform",
            name="TOP_SIDE_PLATFORM",
            zone_byte=4,
            capabilities=frozenset(),
            note="combo pseudo-zone, colour-strip form only — not modelled",
        ),
        ZoneSpec(
            key="top_side",
            name="TOP_SIDE",
            zone_byte=5,
            capabilities=frozenset(),
            note="combo pseudo-zone, colour-strip form only — not modelled",
        ),
    ),
    capabilities={
        Capability.POWER: CapabilitySpec("whole_power"),
        Capability.BRIGHTNESS: CapabilitySpec("whole_brightness"),
        Capability.ZONE_POWER: CapabilitySpec("zone_power"),
        Capability.ZONE_COLOR: CapabilitySpec(
            "zone_color",
            # mask sits AFTER the kelvin field for the colour attribute
            {"sub_mode": 0x2C, "attribute": 0x01, "mask_offset": 10},
        ),
        Capability.ZONE_BRIGHTNESS: CapabilitySpec(
            "zone_level",
            # ...but immediately after the level byte for brightness
            {"sub_mode": 0x2C, "attribute": 0x02, "mask_offset": 6},
        ),
        Capability.ZONE_COLOR_TEMP: CapabilitySpec(
            "zone_kelvin",
            {"sub_mode": 0x2C, "attribute": 0x03},
        ),
        Capability.ZONE_FLOW_RATE: CapabilitySpec(
            "zone_level",
            # same attribute byte as colour temp; the zone decides the meaning
            {"sub_mode": 0x2C, "attribute": 0x03},
        ),
        Capability.MODE_SELECT: CapabilitySpec("mode_select"),
        Capability.QUERY: CapabilitySpec("query"),
        Capability.GRADIENT: CapabilitySpec("gradient"),
        Capability.POWER_OFF_MEMORY: CapabilitySpec("power_off_memory", {"sub_type": 0x02}),
        Capability.LIGHT_TIMER: CapabilitySpec("light_timer", {"slots": 4}),
        Capability.SLEEP_TIMER: CapabilitySpec("sleep_timer", {"tail": SLEEP_TAIL_LAMP}),
        Capability.WAKE_UP: CapabilitySpec("wake_up"),
    },
    modes={"scene": 0x04, "diy": 0x0A, "solid": 0x0D, "music": 0x13, "game": 0x14},
    diy=DiyEffectSpec(
        marker=0x58,
        zones=(
            DiyZoneSpec(
                zone_key="ripple",
                # Not the app's display order, and NOT the ring enum:
                # twinkle is 11 here and 3 there. `3` is unbound on this zone.
                modes={
                    "none": 0,
                    "gradient": 1,
                    "breathe": 2,
                    "rainbow": 4,
                    "twinkle": 11,
                    "jumping": 12,
                },
                has_direction=True,
                has_flow_rate=True,
                note="only zone with direction + flow; accepts ring-enum ints too (Simple mode)",
            ),
            DiyZoneSpec(
                zone_key="ring",
                # Complete: 1-10, in the app's display order.
                modes={
                    "none": 0,
                    "gradient": 1,
                    "breathe": 2,
                    "twinkle": 3,
                    "rainbow": 4,
                    "graffiti": 5,
                    "flow": 6,
                    "alternate": 7,
                    "gleam": 8,
                    "cover": 9,
                    "colorful": 10,
                },
                # Gleam's four bytes are constant in every sample; their
                # meaning is not decoded.
                mode_fields={8: bytes([0x01, 0x01, 0x01, 0x01])},
                note="no direction/flow tail; mode 9 'cover' sets mode_param=0x01 in the one sample",
            ),
        ),
        note="0x50-form payload: 0d + ripple record + ring record; commit 33 05 0a <idx> 00 58",
    ),
    music=MusicEffectSpec(
        marker=0x41,
        effects={
            "custom": 0x82,
            "stippling": 0x83,
            "hopping": 0x33,
            "flowing_light": 0x53,
            "luminous": 0x51,
            "bloom": 0x30,
            "rhythm": 0x72,
            "shiny": 0x31,
        },
        # Hopping appends undecoded option bytes and Custom nests two
        # sub-effects, so neither takes the plain palette layout.
        palette_effects=frozenset({0x83, 0x53, 0x51, 0x30, 0x72, 0x31}),
        max_sensitivity=99,
        max_colors=8,
        palette_style=True,
        note="palette upload marker 0x41, then commit 33 05 13 <effect> <sensitivity>",
    ),
    # No SEGMENT_COLOR capability at all: the addressable LEDs are the ring
    # zone's, and a segment paint is the zone-colour frame with the mask filled
    # in. Both mask offsets are already table data on the two capabilities.
    segment_zone=SegmentZoneSpec(
        zone_key="ring",
        note="segments are the ring zone's; painted with ZONE_COLOR/ZONE_BRIGHTNESS + mask",
    ),
    constraints=(
        MaxSimultaneousZones(
            limit=2,
            # Weakest first: the newly enabled zone always survives, and of
            # the two incumbents the lower-ranked one goes dark.
            displacement_order=("downlight", "ripple", "ring"),
            note="at most 2 zones lit; yield order downlight -> ripple -> ring",
        ),
    ),
    zone_power_report=True,
    # This SKU repeats its PRE-command state for well over a second after a
    # write, so a confirm read taken sooner than this can only fail.
    echo_lag_seconds=1.5,
)

H6046: Final = DeviceProfile(
    sku="H6046",
    goods_type=112,
    name="Light bar",
    # Unlike the H60B0, this SKU really does reach 9000 K. Kelvin ceilings are
    # per-firmware and never carry across SKUs.
    kelvin=KelvinRange(2000, 9000, verified=True, note="9000 K confirmed by colorwc sweep + devStatus readback"),
    # Legacy stack: raw frames reach this SKU ONLY over an unencrypted BLE
    # link. Raw LAN frames are accepted by the socket and ignored by the
    # firmware, which is indistinguishable from success. Do not add LAN_RAW here.
    transports=(Transport.BLE_PLAINTEXT, Transport.MQTT_PTREAL),
    ble_manufacturer_id=BLE_MANUFACTURER_LEGACY,
    zones=(
        ZoneSpec(
            key="segments",
            name="Bars",
            zone_byte=None,
            segments=10,
            capabilities=frozenset({Capability.SEGMENT_COLOR, Capability.SEGMENT_BRIGHTNESS}),
            # The cloud declares more segments than this SKU has. Trust this
            # number, not the cloud's.
            note="2 bars x 5 segments; no zone byte, segments are addressed by mask alone",
        ),
    ),
    capabilities={
        Capability.POWER: CapabilitySpec("whole_power"),
        Capability.BRIGHTNESS: CapabilitySpec("whole_brightness"),
        Capability.BAR_POWER_MASK: CapabilitySpec("bar_power_mask"),
        Capability.SEGMENT_COLOR: CapabilitySpec(
            "segment_color_v2",
            {"sub_mode": 0x15, "attribute": 0x01, "mask_offset": 12},
        ),
        Capability.SEGMENT_BRIGHTNESS: CapabilitySpec(
            "segment_level_v2",
            # mask_offset counts from proType as byte 0, so it differs BY
            # ATTRIBUTE: the colour body runs to index 11 and masks at 12, the
            # brightness body runs to index 4 and masks at 5. Reusing 12 here
            # would write the mask into dead padding — a silent no-op.
            {"sub_mode": 0x15, "attribute": 0x02, "mask_offset": 5},
        ),
        Capability.MODE_SELECT: CapabilitySpec("mode_select"),
        Capability.QUERY: CapabilitySpec("query"),
        Capability.GRADIENT: CapabilitySpec("gradient"),
        Capability.LIGHT_TIMER: CapabilitySpec("light_timer", {"slots": 4}),
        Capability.SLEEP_TIMER: CapabilitySpec("sleep_timer", {"tail": SLEEP_TAIL_BAR}),
        # The wake-up colour and Kelvin read back as zeros whatever is written.
        Capability.WAKE_UP: CapabilitySpec("wake_up", {"color": 0}),
    },
    modes={"scene": 0x04},
    # This SKU's AWS IoT status pushes carry the `aa a5` readback frames in
    # `op.command`, unsolicited.
    segment_readback=True,
)

H6076: Final = DeviceProfile(
    sku="H6076",
    goods_type=69,
    name="Floor lamp",
    kelvin=KelvinRange(2000, 9000, verified=False, note="generic base2light; ceiling UNVERIFIED"),
    transports=(Transport.LAN_RAW, Transport.BLE_ENCRYPTED, Transport.MQTT_PTREAL),
    ble_manufacturer_id=BLE_MANUFACTURER_MODERN,
    zones=(
        ZoneSpec(
            key="segments",
            name="Segments",
            zone_byte=None,
            segments=7,
            capabilities=frozenset({Capability.SEGMENT_COLOR, Capability.SEGMENT_BRIGHTNESS}),
            note="segment count comes from the runtime device IC value, not a hardcoded table",
        ),
    ),
    capabilities={
        Capability.POWER: CapabilitySpec("whole_power"),
        Capability.BRIGHTNESS: CapabilitySpec("whole_brightness"),
        # Shares the whole 0x15 SubModeColorV2 body with the H6046; the two
        # differ only in transport and segment count.
        Capability.SEGMENT_COLOR: CapabilitySpec(
            "segment_color_v2",
            {"sub_mode": 0x15, "attribute": 0x01, "mask_offset": 12},
        ),
        Capability.SEGMENT_BRIGHTNESS: CapabilitySpec(
            "segment_level_v2",
            # Same body as the H6046.
            {"sub_mode": 0x15, "attribute": 0x02, "mask_offset": 5},
        ),
        Capability.MODE_SELECT: CapabilitySpec("mode_select"),
        Capability.QUERY: CapabilitySpec("query"),
        Capability.GRADIENT: CapabilitySpec("gradient"),
        # No POWER_OFF_MEMORY. The setting reads back, but the lamp refuses
        # every write of it.
        Capability.LIGHT_TIMER: CapabilitySpec("light_timer", {"slots": 4}),
        Capability.SLEEP_TIMER: CapabilitySpec("sleep_timer", {"tail": SLEEP_TAIL_LAMP}),
        Capability.WAKE_UP: CapabilitySpec("wake_up"),
    },
    modes={"scene": 0x04},
)

H80C5: Final = DeviceProfile(
    sku="H80C5",
    echoes_raw_writes=True,
    goods_type=260,
    name="Christmas string lights",
    kelvin=KelvinRange(2700, 9000, verified=True, note="range of the raw colour-temperature frame"),
    # Both pipes are hardware-verified with `aa a5` readback after the write.
    transports=(Transport.LAN_RAW, Transport.MQTT_PTREAL),
    # Not read off an advertisement. The device declares encryption support,
    # which is the modern stack's marker.
    ble_manufacturer_id=BLE_MANUFACTURER_MODERN,
    zones=(
        ZoneSpec(
            key="segments",
            name="Segments",
            zone_byte=None,
            segments=10,
            capabilities=frozenset(
                {Capability.SEGMENT_COLOR, Capability.SEGMENT_BRIGHTNESS, Capability.SEGMENT_COLOR_TEMP}
            ),
            note="300 LEDs in 10 segments; `aa a5 03` returns segments 9 and 10 only",
        ),
    ),
    capabilities={
        Capability.POWER: CapabilitySpec("whole_power"),
        Capability.BRIGHTNESS: CapabilitySpec("whole_brightness"),
        # Same 0x15 SubModeColorV2 body as the H6046 and H6076.
        Capability.SEGMENT_COLOR: CapabilitySpec(
            "segment_color_v2",
            {"sub_mode": 0x15, "attribute": 0x01, "mask_offset": 12},
        ),
        Capability.SEGMENT_BRIGHTNESS: CapabilitySpec(
            "segment_level_v2",
            {"sub_mode": 0x15, "attribute": 0x02, "mask_offset": 5},
        ),
        # The colour frame again: full-white RGB, then the Kelvin and its RGB
        # white point.
        Capability.SEGMENT_COLOR_TEMP: CapabilitySpec(
            "segment_color_v2",
            {"sub_mode": 0x15, "attribute": 0x01, "mask_offset": 12},
        ),
        Capability.MODE_SELECT: CapabilitySpec("mode_select"),
        Capability.QUERY: CapabilitySpec("query"),
        Capability.GRADIENT: CapabilitySpec("gradient"),
        Capability.POWER_OFF_MEMORY: CapabilitySpec("power_off_memory", {"sub_type": 0x02}),
        Capability.LIGHT_TIMER: CapabilitySpec("light_timer", {"slots": 4}),
        Capability.SLEEP_TIMER: CapabilitySpec("sleep_timer", {"tail": SLEEP_TAIL_STRING}),
        Capability.WAKE_UP: CapabilitySpec("wake_up"),
    },
    modes={"scene": 0x04, "music": 0x13},
    music=MusicEffectSpec(
        marker=0x41,
        effects={
            "energic": 0x05,
            "rhythm": 0x03,
            "separation": 0x32,
            "hopping": 0x33,
            "piano_keys": 0x34,
            "fountain": 0x35,
            "day_and_night": 0x37,
        },
        palette_effects=frozenset({0x05, 0x32, 0x33, 0x34, 0x35, 0x37}),
        max_sensitivity=99,
        max_colors=8,
        palette_tails={
            0x32: bytes([0x03, 0x00, 0x55]),
            0x33: bytes([0x01, 0x01, 0x01, 0x19, 0x62, 0x01, 0x02, 0x3C, 0x64]),
            0x34: bytes([0x00, 0x0A, 0x23, 0x01, 0x05]),
            0x35: bytes([0x01, 0x02, 0x1A, 0x55]),
            0x37: bytes([0x08, 0x14]),
        },
        default_palette=(
            (0xFF, 0x00, 0x00),
            (0xFF, 0x7F, 0x00),
            (0xFF, 0xFF, 0x00),
            (0x00, 0xFF, 0x00),
            (0x00, 0x00, 0xFF),
            (0x00, 0xFF, 0xFF),
            (0x8B, 0x00, 0xFF),
        ),
        commit_options=True,
        note="tails verified with the seven-colour default palette only",
    ),
    position_map_bulbs=300,
    # `aa a5` answers a query on this SKU; it is not pushed unsolicited.
    segment_readback=False,
    # One scene of each uploaded blob kind read back by its catalogue code.
    scene_upload=True,
    paint_bulbs=300,
    schedule_report=True,
    power_push=True,
)

PROFILES: Final[Mapping[str, DeviceProfile]] = {profile.sku: profile for profile in (H60B0, H6046, H6076, H80C5)}


def get_profile(sku: str) -> DeviceProfile:
    """Look a profile up by SKU (case-insensitive)."""
    try:
        return PROFILES[sku.upper()]
    except KeyError as err:
        raise GoveeProtocolError(f"no raw-LAN profile for SKU {sku!r}") from err


def validate_table() -> None:
    """Assert every capability names an encoder that actually exists.

    Cheap insurance against a typo in a new table entry; the test suite calls
    it, and so may a diagnostics dump.
    """
    for profile in PROFILES.values():
        # A SKU with no raw pipe cannot be driven by this package at all and
        # has no business carrying a profile; a duplicated entry would make the
        # preference order meaningless.
        if not profile.transports:
            raise GoveeProtocolError(f"{profile.sku} declares no transport")
        if len(set(profile.transports)) != len(profile.transports):
            raise GoveeProtocolError(f"{profile.sku} repeats a transport: {profile.transports}")
        for capability, spec in profile.capabilities.items():
            if spec.encoder not in ENCODERS:
                raise GoveeProtocolError(f"{profile.sku}/{capability.value} names unknown encoder {spec.encoder!r}")
        for zone in profile.zones:
            for capability in zone.capabilities:
                if capability not in profile.capabilities:
                    raise GoveeProtocolError(
                        f"{profile.sku} zone {zone.key!r} claims {capability.value} "
                        "which the profile does not encode"
                    )
        for constraint in profile.constraints:
            for key in constraint.displacement_order:
                profile.zone(key)
        power_bits = [zone.power_bit for zone in profile.zones if zone.power_bit is not None]
        for bit in power_bits:
            # Bit 7 is the whole lamp's.
            if bit not in (0x01, 0x02, 0x04, 0x08, 0x10, 0x20, 0x40):
                raise GoveeProtocolError(f"{profile.sku} zone power bit {bit:#04x} is not one of bits 0-6")
        if len(set(power_bits)) != len(power_bits):
            raise GoveeProtocolError(f"{profile.sku} gives two zones the same power bit")
        if profile.power_push and profile.zone_power_report:
            # Both reports start ee 30 01, and only this flag tells them apart.
            raise GoveeProtocolError(f"{profile.sku} declares both power_push and zone_power_report")
        if profile.segment_zone is not None:
            # "Segments live on zone X" is only meaningful if X exists, has
            # segments to mask, and can be painted by the zone-colour frame.
            segment_zone = profile.zone(profile.segment_zone.zone_key)
            if not segment_zone.segmented:
                raise GoveeProtocolError(
                    f"{profile.sku} points its segments at zone {segment_zone.key!r}, which has none"
                )
            if Capability.ZONE_COLOR not in segment_zone.capabilities:
                raise GoveeProtocolError(
                    f"{profile.sku} points its segments at zone {segment_zone.key!r}, "
                    "which does not encode zone_color"
                )
        if profile.music is not None:
            music = profile.music
            if not isinstance(profile.modes.get("music"), int):
                raise GoveeProtocolError(f"{profile.sku} declares music effects but no 'music' sub-mode")
            ids = set(music.effects.values())
            if not all(0 <= effect <= 0xFF for effect in ids):
                raise GoveeProtocolError(f"{profile.sku} music effect id out of byte range")
            if not music.palette_effects <= ids or not set(music.palette_tails) <= music.palette_effects:
                raise GoveeProtocolError(f"{profile.sku} names a palette music effect it does not list")
            if len(music.default_palette) > music.max_colors:
                raise GoveeProtocolError(f"{profile.sku} default music palette exceeds {music.max_colors} colours")
        if profile.diy is not None:
            if not profile.diy.zones:
                raise GoveeProtocolError(
                    f"{profile.sku} declares a DIY spec with no zone records"
                )
            if not isinstance(profile.modes.get("diy"), int):
                raise GoveeProtocolError(
                    f"{profile.sku} declares DIY effects but no 'diy' commit sub-mode"
                )
            for diy_zone in profile.diy.zones:
                profile.zone(diy_zone.zone_key)
                for name, mode in diy_zone.modes.items():
                    if not 0 <= mode <= 0xFF:
                        raise GoveeProtocolError(
                            f"{profile.sku} DIY zone {diy_zone.zone_key!r} mode {name!r} = {mode} not a byte"
                        )


def describe(profile: DeviceProfile) -> dict[str, Any]:
    """A JSON-safe dump of a profile, for diagnostics and docs."""
    return {
        "sku": profile.sku,
        "goods_type": profile.goods_type,
        "transports": [transport.value for transport in profile.transports],
        "ble_manufacturer_id": profile.ble_manufacturer_id,
        "kelvin": {
            "min": profile.kelvin.minimum,
            "max": profile.kelvin.maximum,
            "verified": profile.kelvin.verified,
        },
        "zones": [
            {
                "key": zone.key,
                "name": zone.name,
                "zone_byte": zone.zone_byte,
                "segments": zone.segments,
                "capabilities": sorted(capability.value for capability in zone.capabilities),
            }
            for zone in profile.zones
        ],
        "capabilities": {
            capability.value: {
                "encoder": spec.encoder,
                "verified": spec.verified,
                "known": spec.known,
            }
            for capability, spec in profile.capabilities.items()
        },
        "constraints": [
            {"max_simultaneous_zones": constraint.limit, "zones": list(constraint.displacement_order)}
            for constraint in profile.constraints
        ],
        "segment_zone": profile.segment_zone_key,
        "diy": (
            None
            if profile.diy is None
            else {
                "marker": profile.diy.marker,
                "verified": profile.diy.verified,
                "zones": [
                    {
                        "zone_key": zone.zone_key,
                        "modes": dict(zone.modes),
                        "has_direction": zone.has_direction,
                        "has_flow_rate": zone.has_flow_rate,
                    }
                    for zone in profile.diy.zones
                ],
            }
        ),
    }
