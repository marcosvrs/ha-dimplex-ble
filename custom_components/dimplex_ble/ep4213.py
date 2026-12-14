"""EP4213 UI 5.0 GATT metadata. Never grants permission to access a value.

Wire contracts and evidence: docs/technical/research/ep4213-communications.md.
"""

from typing import Final

from .protocol import OTA_COMMAND_UUID, gatt_uuid_candidates

# Groups are explicit: the same short UUID can occur in multiple services.
_GROUPS: Final = (
    {
        0x0006: "rtc",
        0x1001: "heating_mode",
        0x1002: "schedule_day",
        0x1003: "legacy_setpoint",
        0x1005: "display_temperature_unit",
        0x1006: "setpoint_range",
        0x1007: "open_window_detection",
        0x1008: "adaptive_start",
        0x100D: "advance_and_boost_status",
        0x1011: "error_status",
        0x1012: "schedule_slot_1",
        0x1013: "schedule_slot_2",
        0x1014: "schedule_slot_3",
        0x1015: "schedule_slot_4",
        0x1016: "setback",
        0x1017: "max_boost_duration",
        0x1023: "target_temperature",
        0x1027: "boost_minutes",
        0x1028: "boost_temperature",
        0x102A: "away",
    },
    {
        0x0001: "lcd_working_record",
        0x0002: "triac",
        0x0007: "last_keypress",
        0x0008: "temperature_selector",
        0x1010: "end_of_line_test",
        0x1020: "test_mode",
        0x300E: "ota_enable",
    },
    {
        0x0005: "key_sound",
        0x100A: "backlight_timeout",
        0x100B: "lcd_timeout",
        0x100C: "rf_communications",
        0x100F: "language",
        0x1018: "occupancy_configuration",
        0x1019: "room_temperature_offset",
        0x700F: "disconnect_request",
    },
    {
        0x000A: "power_loading",
        0x000B: "offset_table_7_to_19",
        0x000C: "offset_table_20_to_32",
        0x1022: "backlight_configuration",
        0x1029: "backlight_level",
        0x1050: "function_control",
        0x2001: "software_version_selector",
        0x2002: "appliance_id",
        0x2003: "hardware_version",
        0x2004: "brand",
        0x2005: "heater_type",
        0x2006: "ble_passkey_material",
        0x2007: "encryption_key_material",
        0x2008: "authentication_key_material",
        0x2009: "master_ems",
        0x200A: "product_code",
        0x200B: "software_checksum",
        0x200C: "build_date",
        0x200D: "software_modification",
        0x200F: "master_pin_material",
    },
)
_SIG_BASE: Final = "-0000-1000-8000-00805f9b34fb"
_GAP: Final = "00001800" + _SIG_BASE
_GATT: Final = "00001801" + _SIG_BASE
_OTA: Final = "00060000-f8ce-11e4-abf4-0002a5d5c51d"

GATT_NAMES: Final = {
    pair: name
    for group, chars in enumerate(_GROUPS)
    for char, name in chars.items()
    for pair in gatt_uuid_candidates(group, char)
} | {
    (_GAP, "00002a00" + _SIG_BASE): "device_name",
    (_GAP, "00002a01" + _SIG_BASE): "appearance",
    (_GAP, "00002aa6" + _SIG_BASE): "central_address_resolution",
    (_GATT, "00002a05" + _SIG_BASE): "service_changed",
    (_OTA, OTA_COMMAND_UUID): "ota_command",
}
DESCRIPTOR_NAMES: Final = {
    (_OTA, OTA_COMMAND_UUID, "00002902" + _SIG_BASE): "ota_reply_configuration",
    (
        _GATT,
        "00002a05" + _SIG_BASE,
        "00002902" + _SIG_BASE,
    ): "service_changed_configuration",
}
