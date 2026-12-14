"""Diagnostic sensors for panel-heater-provided values; raw payloads are in diagnostics."""

from datetime import datetime, timedelta
from decimal import Decimal
from time import monotonic

from homeassistant.components.sensor import (
    RestoreSensor,
    SensorDeviceClass,
    SensorEntity,
    SensorStateClass,
)
from homeassistant.const import (
    PERCENTAGE,
    EntityCategory,
    UnitOfEnergy,
    UnitOfPower,
    UnitOfTemperature,
    UnitOfTime,
)
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.helpers.event import async_track_time_interval

from .const import UPDATE_INTERVAL
from .coordinator import DimplexConfigEntry, DimplexCoordinator
from .entity import DimplexEntity
from .protocol import (
    HEATING_MODE_KEYS,
    PRESET_AWAY,
    HeaterSnapshot,
    error_code_state,
    heating_mode_of,
)

PARALLEL_UPDATES = 1
# The energy total grows in steps of this while the heater's output is unchanged.
ENERGY_STEP = timedelta(minutes=1)
MAX_SAMPLE_AGE = UPDATE_INTERVAL.total_seconds()


async def async_setup_entry(
    hass: HomeAssistant,
    entry: DimplexConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    del hass

    async_add_entities(
        [
            DimplexBoostTimeRemainingSensor(entry.runtime_data),
            DimplexErrorCodeSensor(entry.runtime_data),
            DimplexOperatingModeSensor(entry.runtime_data),
            DimplexRatedPowerSensor(entry.runtime_data),
            DimplexLcdTemperatureSensor(entry.runtime_data),
            DimplexOutputPowerSensor(entry.runtime_data),
            DimplexCalculatedPowerSensor(entry.runtime_data),
            DimplexEstimatedEnergySensor(entry.runtime_data),
        ]
    )


class DimplexBoostTimeRemainingSensor(DimplexEntity, SensorEntity):
    """Expose the countdown already read by the coordinator, in minutes."""

    _attr_translation_key = "boost_time_remaining"
    _unique_suffix = "boost_time_remaining"
    _attr_device_class = SensorDeviceClass.DURATION
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_native_unit_of_measurement = UnitOfTime.MINUTES

    @property
    def native_value(self) -> int | None:
        """Return the last successful poll's countdown, not a pending request."""
        data = self.coordinator.data
        if data is None or not self.coordinator.fresh:
            return None
        return data.reported_boost_minutes_left


class DimplexErrorCodeSensor(DimplexEntity, SensorEntity):
    """Expose the error status: documented codes by name, others as ``Code N``."""

    _attr_translation_key = "error_code"
    _unique_suffix = "error_code"
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    @property
    def native_value(self) -> str | None:
        """Return the translatable state of the panel heater's error code."""
        data = self.coordinator.data
        return error_code_state(data.error_code if data is not None else None)


class DimplexOperatingModeSensor(DimplexEntity, SensorEntity):
    """Expose the documented operating mode; unknown payloads are unknown."""

    _attr_translation_key = "operating_mode"
    _unique_suffix = "operating_mode_raw"
    _attr_device_class = SensorDeviceClass.ENUM
    _attr_options = list(HEATING_MODE_KEYS)
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_entity_registry_enabled_default = False

    @property
    def native_value(self) -> str | None:
        """Return the mode the panel heater reports (Away when active)."""
        data = self.coordinator.data
        if data is None:
            return None
        if data.away_active:
            return PRESET_AWAY
        return heating_mode_of(data.operating_mode_hex)


class DimplexRatedPowerSensor(DimplexEntity, SensorEntity):
    """Expose the first PowerLoading word as the panel heater's rated power."""

    _attr_translation_key = "rated_power"
    _unique_suffix = "rated_power"
    _attr_device_class = SensorDeviceClass.POWER
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_entity_registry_enabled_default = False
    _attr_native_unit_of_measurement = UnitOfPower.WATT

    @property
    def native_value(self) -> int | None:
        """Return the documented rated power in watts."""
        data = self.coordinator.data
        return data.rated_power_w if data is not None else None


class DimplexLcdTemperatureSensor(DimplexEntity, SensorEntity):
    """Expose the controller LCD thermistor reading for diagnostics."""

    _attr_translation_key = "lcd_temperature"
    _unique_suffix = "lcd_temperature"
    _attr_device_class = SensorDeviceClass.TEMPERATURE
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_entity_registry_enabled_default = False
    _attr_native_unit_of_measurement = UnitOfTemperature.CELSIUS
    _attr_state_class = SensorStateClass.MEASUREMENT

    @property
    def native_value(self) -> float | None:
        """Return the selected LCD thermistor temperature."""
        data = self.coordinator.data
        return data.lcd_temperature_c if data is not None else None


class DimplexOutputPowerSensor(DimplexEntity, SensorEntity):
    """Expose the PLX report-screen output-power percentage."""

    _attr_translation_key = "output_power"
    _unique_suffix = "output_power"
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_entity_registry_enabled_default = False
    _attr_native_unit_of_measurement = PERCENTAGE
    _attr_state_class = SensorStateClass.MEASUREMENT

    @property
    def native_value(self) -> int | None:
        """Return the Trac output-power percentage."""
        data = self.coordinator.data
        return data.trac_output_power_percent if data is not None else None


class DimplexCalculatedPowerSensor(DimplexEntity, SensorEntity):
    """Expose the calculated electrical power consumption."""

    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_translation_key = "calculated_power_consumption"
    _unique_suffix = "calculated_power_consumption"
    _attr_device_class = SensorDeviceClass.POWER
    _attr_native_unit_of_measurement = UnitOfPower.WATT
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_suggested_display_precision = 0

    @property
    def native_value(self) -> float | None:
        """Calculate power from output percentage and rated power."""
        return estimated_power_w(self.coordinator.data)


def estimated_power_w(data: HeaterSnapshot | None) -> float | None:
    """Rated power x output percentage; the heater has no power meter."""
    if (
        data is None
        or data.rated_power_w is None
        or data.trac_output_power_percent is None
    ):
        return None
    return data.rated_power_w * data.trac_output_power_percent / 100


class DimplexEstimatedEnergySensor(DimplexEntity, RestoreSensor):
    """Energy from the estimated power over time, for the Energy dashboard.

    The heater has no energy counter. Apply each accepted power reading
    until the next sample, a missed poll, or one poll interval has elapsed,
    whichever comes first.
    """

    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_translation_key = "estimated_energy"
    _unique_suffix = "estimated_energy"
    _attr_device_class = SensorDeviceClass.ENERGY
    _attr_native_unit_of_measurement = UnitOfEnergy.KILO_WATT_HOUR
    _attr_state_class = SensorStateClass.TOTAL_INCREASING
    _attr_suggested_display_precision = 3

    def __init__(self, coordinator: DimplexCoordinator) -> None:
        """Start from zero until the stored total is restored."""
        super().__init__(coordinator)
        self._total_kwh = 0.0
        self._sampled_at: float | None = None
        self._watts: float | None = None
        self._counted_at = monotonic()

    async def async_added_to_hass(self) -> None:
        """Restore the total, then count on every poll and every minute."""
        await super().async_added_to_hass()
        last = await self.async_get_last_sensor_data()
        if last is not None and isinstance(last.native_value, (int, float, Decimal)):
            self._total_kwh = float(last.native_value)
        self._counted_at = monotonic()
        self._count(self._counted_at)
        self.async_on_remove(
            async_track_time_interval(self.hass, self._async_tick, ENERGY_STEP)
        )

    @property
    def native_value(self) -> float:
        """Return the total in kWh."""
        return round(self._total_kwh, 6)

    @callback
    def _handle_coordinator_update(self) -> None:
        self._count(monotonic())
        super()._handle_coordinator_update()

    @callback
    def _async_tick(self, now: datetime) -> None:
        del now
        previous_total = self._total_kwh
        self._count(monotonic())
        if self._total_kwh != previous_total:
            self.async_write_ha_state()

    def _count(self, now: float) -> None:
        """Use the accepted poll's time, not the time of a tick or a write."""
        sampled_at = self.coordinator.last_successful_sample_at
        if sampled_at is not None and sampled_at != self._sampled_at:
            self._advance(sampled_at)
            self._sampled_at = sampled_at
            self._watts = estimated_power_w(self.coordinator.data)
        self._advance(now)
        if not self.coordinator.fresh:
            self._watts = None

    def _advance(self, through: float) -> None:
        if self._sampled_at is not None and self._watts is not None:
            elapsed = min(through, self._sampled_at + MAX_SAMPLE_AGE) - self._counted_at
            if elapsed > 0:
                self._total_kwh += self._watts * elapsed / 3_600_000
        self._counted_at = max(self._counted_at, through)
