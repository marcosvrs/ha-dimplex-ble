"""Firmware update logic: file checks, frames and the step sequence."""

from __future__ import annotations

import hashlib
import io
import json
import re
import zipfile

import pytest

from custom_components.dimplex_ble import ota


@pytest.fixture(autouse=True)
def no_exit_wait(monkeypatch) -> None:
    monkeypatch.setattr(ota, "EXIT_SETTLE_S", 0)


def esp_image(size: int = 1000) -> bytes:
    body = bytearray(size)
    body[0], body[23] = ota.ESP_IMAGE_MAGIC, 1
    return bytes(body) + hashlib.sha256(bytes(body)).digest()


def release(
    image: bytes, *, compression: int = zipfile.ZIP_STORED, **item: object
) -> bytes:
    entry = {
        "module": "UI",
        "seqid": "1",
        "filename": "EP4213_IUI_5_0_PRD_240514.bin",
        "version": "5.0",
        "verification": "0xB8AB",
        **item,
    }
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", compression=compression) as archive:
        archive.writestr(
            "release_config.json", json.dumps({"ota_file_structure": [entry]})
        )
        archive.writestr(str(entry["filename"]), image)
    return buffer.getvalue()


def test_crc_is_aug_ccitt() -> None:
    assert ota.crc16_aug_ccitt(b"123456789") == 0xE5CC


def test_frames_match_the_live_handshake() -> None:
    """Bytes sent to AM2086 on 2026-11-25 12:31 UTC."""
    image = ota.Image("EP4213", "5.0", bytes(906848))
    assert ota.enter_frame(image).hex() == "01380d00343231330000ff000060d60d009717"
    assert ota.frame(ota.EXIT).hex() == "013b0000ad17"


def test_reply_status() -> None:
    assert ota.reply_status(bytes.fromhex("0100e817")) == 0
    for bad in ("0100e818", "0100e8", "0200e717"):
        with pytest.raises(ota.UpdateError):
            ota.reply_status(bytes.fromhex(bad))


def test_load_release_accepts_a_matching_image() -> None:
    image = ota.load_release(release(esp_image()), "EP4213")
    assert (image.ep, image.version) == ("EP4213", "5.0")


def test_load_release_rejects_an_image_with_a_bad_zip_member_crc() -> None:
    image = esp_image()
    damaged = bytes((image[0] ^ 1,)) + image[1:]
    with pytest.raises(ota.FirmwareFileError, match="failed ZIP validation"):
        ota.load_release(release(image).replace(image, damaged, 1), "EP4213")


@pytest.mark.parametrize("manifest", [True, False])
def test_load_release_rejects_an_invalid_deflate_block(manifest: bool) -> None:
    damaged = bytearray(release(esp_image(), compression=zipfile.ZIP_DEFLATED))
    with zipfile.ZipFile(io.BytesIO(damaged)) as archive:
        member = archive.infolist()[0 if manifest else 1]
    # The fixture has no local extra field. DEFLATE block type 3 is reserved.
    damaged[member.header_offset + 30 + len(member.filename)] = 0x07
    with pytest.raises(
        ota.FirmwareFileError,
        match=(
            "^Not a Dimplex firmware release$"
            if manifest
            else "^The firmware image failed ZIP validation$"
        ),
    ):
        ota.load_release(bytes(damaged), "EP4213")


@pytest.mark.parametrize(
    ("zip_bytes", "ep"),
    [
        (b"not a zip", "EP4213"),
        (release(esp_image()), "EP9999"),
        (release(esp_image(), module="ACC"), "EP4213"),
        (release(esp_image()[:-1] + b"\0"), "EP4213"),
        (release(b"\0" * 100), "EP4213"),
        (release(esp_image(), filename="other.bin"), "EP4213"),
    ],
    ids=["not-zip", "other-ep", "not-ui", "bad-hash", "not-esp", "bad-name"],
)
def test_load_release_refuses(zip_bytes: bytes, ep: str) -> None:
    with pytest.raises(ota.FirmwareFileError):
        ota.load_release(zip_bytes, ep)


def test_load_release_refuses_a_missing_or_second_image() -> None:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr(
            "release_config.json",
            json.dumps(
                {
                    "ota_file_structure": [
                        {"module": "UI", "filename": "EP4213_a.bin", "version": "1"}
                    ]
                }
            ),
        )
    with pytest.raises(ota.FirmwareFileError):
        ota.load_release(buffer.getvalue(), "EP4213")
    two = json.dumps({"ota_file_structure": [{}, {}]})
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("release_config.json", two)
    with pytest.raises(ota.FirmwareFileError):
        ota.load_release(buffer.getvalue(), "EP4213")


OK = bytes.fromhex("0100e817")
BAD = bytes((0x01, 0x05, (-(0x17 + 1 + 5)) & 0xFF, 0x17))


class FakeHeater:
    def __init__(self, replies: list[bytes | None]) -> None:
        self.replies = replies
        self.sent: list[bytes] = []
        self.modes: list[bool] = []

    async def set_mode(self, on: bool) -> None:
        self.modes.append(on)

    async def send(self, data: bytes) -> None:
        self.sent.append(data)

    async def reply(self, wait_s: float) -> bytes:
        if not self.replies:
            raise TimeoutError
        reply = self.replies.pop(0)
        if reply is None:
            raise TimeoutError
        return reply

    def transport(self) -> ota.Transport:
        return ota.Transport(self.set_mode, self.send, self.reply)


async def test_a_full_update_sends_every_row_then_verifies() -> None:
    image = ota.Image("EP4213", "5.0", bytes(range(256)) * 2)  # 512 bytes
    heater = FakeHeater([OK] * (1 + 3 + 1) + [OK])
    seen: list[float] = []

    await ota.async_flash(heater.transport(), image, 236, seen.append)

    cmds = [frame[1] for frame in heater.sent]
    assert cmds == [ota.ENTER, ota.ROW, ota.ROW, ota.ROW, ota.VERIFY, ota.EXIT]
    assert heater.sent[3][2:4] == (512 - 472).to_bytes(2, "little")  # remainder
    assert heater.sent[4][4:6] == image.crc.to_bytes(2, "little")
    assert heater.modes == [True, False] and seen[-1] == 1.0


async def test_a_reboot_on_exit_is_not_a_failure() -> None:
    image = ota.Image("EP4213", "5.0", bytes(10))
    heater = FakeHeater([OK, OK, OK])  # no exit reply

    async def gone(on: bool) -> None:
        if not on:
            raise OSError("link lost")
        heater.modes.append(on)

    await ota.async_flash(ota.Transport(gone, heater.send, heater.reply), image, 236)
    assert heater.sent[-1] == ota.frame(ota.EXIT)


@pytest.mark.parametrize("failing", [0, 1, 2])  # enter, row, verify
@pytest.mark.parametrize("reply", [None, BAD], ids=["timeout", "refused"])
async def test_any_failure_exits_and_leaves_update_mode(failing, reply) -> None:
    image = ota.Image("EP4213", "5.0", bytes(10))
    heater = FakeHeater([OK] * failing + [reply])

    with pytest.raises(ota.UpdateError):
        await ota.async_flash(heater.transport(), image, 236)

    assert heater.sent[-1] == ota.frame(ota.EXIT)
    assert heater.modes == [True, False]


async def test_a_row_size_over_configrs_is_refused() -> None:
    heater = FakeHeater([])
    with pytest.raises(ota.UpdateError):
        await ota.async_flash(heater.transport(), ota.Image("EP4213", "5", b"x"), 237)
    assert heater.sent == [] and heater.modes == []


async def test_the_real_release_is_accepted_when_present() -> None:
    from pathlib import Path

    path = (
        Path.home() / ".local/share/dimplex-ota/firmware/EP4213_IUI_5_0_PRD_240514.zip"
    )
    if not path.exists():
        pytest.skip("release not downloaded")
    image = ota.load_release(path.read_bytes(), "EP4213")
    assert (image.version, len(image.data), image.crc) == ("5.0", 906848, 0x37E5)


async def test_a_failing_cleanup_never_hides_why_the_update_stopped() -> None:
    """Rehearsal 2026-11-25 attempt 3: the link was gone, cleanup failed too."""
    image = ota.Image("EP4213", "5.0", bytes(10))
    heater = FakeHeater([OK, BAD])
    modes: list[bool] = []

    async def set_mode(on: bool) -> None:
        if not on:
            raise OSError("Characteristic was not found")
        modes.append(on)

    async def send(data: bytes) -> None:
        if data == ota.frame(ota.EXIT):
            raise OSError("not connected")
        heater.sent.append(data)

    with pytest.raises(ota.UpdateError, match="refused row"):
        await ota.async_flash(ota.Transport(set_mode, send, heater.reply), image, 236)


async def test_update_mode_is_left_even_without_an_exit_reply() -> None:
    """Codex review: ConfigR exits, waits a second, then leaves update mode."""
    image = ota.Image("EP4213", "5.0", bytes(10))
    heater = FakeHeater([OK, OK, OK])  # enter, row, verify; nothing after exit

    await ota.async_flash(heater.transport(), image, 236)

    assert heater.sent[-1] == ota.frame(ota.EXIT)
    assert heater.modes == [True, False]


async def test_a_failed_mode_write_still_cleans_up() -> None:
    """Codex review: the heater may apply the write and lose the ack."""
    image = ota.Image("EP4213", "5.0", bytes(10))
    heater = FakeHeater([])
    writes: list[bool] = []

    async def set_mode(on: bool) -> None:
        writes.append(on)
        if on:
            raise OSError("acknowledgement lost")

    with pytest.raises(OSError):
        await ota.async_flash(
            ota.Transport(set_mode, heater.send, heater.reply), image, 236
        )

    assert writes == [True, False]
    assert heater.sent == [ota.frame(ota.EXIT)]


def test_a_malformed_reply_names_its_bytes() -> None:
    with pytest.raises(ota.UpdateError, match="^Malformed reply 0100e818$"):
        ota.reply_status(bytes.fromhex("0100e818"))


def test_the_enter_frame_carries_only_the_four_ep_digits() -> None:
    longer = ota.Image("EP42139", "5.0", bytes(10))
    assert ota.enter_frame(longer) == ota.enter_frame(
        ota.Image("EP4213", "5.0", bytes(10))
    )


def zip_with(config: object, files: dict[str, bytes] | None = None) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("release_config.json", json.dumps(config))
        for name, data in (files or {}).items():
            archive.writestr(name, data)
    return buffer.getvalue()


def single(**item: object) -> dict[str, object]:
    return {"ota_file_structure": [{"module": "UI", **item}]}


IMAGE_NAME = "EP4213_IUI_5_0_PRD_240514.bin"


@pytest.mark.parametrize(
    ("zip_bytes", "message"),
    [
        (b"not a zip", "Not a Dimplex firmware release"),
        (
            zip_with({"ota_file_structure": []}),
            "Only single-image releases are supported",
        ),
        (release(esp_image(), module="ACC"), "Not a heater display-firmware image"),
        (zip_with(single(version="1")), "Not a heater display-firmware image"),
        (release(esp_image()), "Image is for EP4213, the heater is EP9999"),
        (
            zip_with(single(filename="EP9999_a.bin", version="1")),
            "The image named in the release is missing",
        ),
        (
            release(b"\0" * 100, filename="EP9999_a.bin"),
            "Not an ESP32 app image with a hash",
        ),
        (
            release(esp_image()[:-1] + b"\0", filename="EP9999_a.bin"),
            "The image is corrupt (SHA-256 mismatch)",
        ),
    ],
    ids=[
        "not-zip",
        "no-image",
        "not-ui",
        "no-name",
        "other-ep",
        "missing",
        "not-esp",
        "bad-hash",
    ],
)
def test_a_refused_release_says_why(zip_bytes: bytes, message: str) -> None:
    """The reason reaches the user in the failed-update error."""
    with pytest.raises(ota.FirmwareFileError, match=f"^{re.escape(message)}$"):
        ota.load_release(zip_bytes, "EP9999")


def test_a_release_may_list_the_other_heater_models_it_fits() -> None:
    image = ota.load_release(
        release(esp_image(), productcodes=["EP4214", "EP4215"]), "EP4215"
    )
    assert image.ep == "EP4213"


def test_a_release_without_a_version_gives_an_empty_one() -> None:
    zip_bytes = zip_with(single(filename=IMAGE_NAME), {IMAGE_NAME: esp_image()})
    assert ota.load_release(zip_bytes, "EP4213").version == ""


def hashed(body: list[int]) -> bytes:
    return bytes(body) + hashlib.sha256(bytes(body)).digest()


def test_the_smallest_esp_image_is_accepted() -> None:
    image = ota.load_release(release(esp_image(32)), "EP4213")
    assert len(image.data) == 64


@pytest.mark.parametrize(
    "image",
    [
        esp_image(31),  # 63 bytes, even with a valid header and hash
        hashed([ota.ESP_IMAGE_MAGIC] + [0] * 999),  # no hash flag
        hashed([0] * 23 + [1] + [0] * 976),  # no magic byte
    ],
    ids=["too-short", "no-hash-flag", "no-magic"],
)
def test_an_image_without_a_valid_esp_header_is_refused(image: bytes) -> None:
    with pytest.raises(
        ota.FirmwareFileError, match="^Not an ESP32 app image with a hash$"
    ):
        ota.load_release(release(image), "EP4213")


async def test_a_row_size_of_one_byte_is_allowed() -> None:
    image = ota.Image("EP4213", "5.0", bytes(3))
    heater = FakeHeater([OK] * 5)

    await ota.async_flash(heater.transport(), image, 1)

    assert [frame[1] for frame in heater.sent].count(ota.ROW) == 3


@pytest.mark.parametrize("row_size", [0, 237])
async def test_an_out_of_range_row_size_is_named(row_size: int) -> None:
    heater = FakeHeater([])
    with pytest.raises(ota.UpdateError, match=f"^Row size {row_size} out of range$"):
        await ota.async_flash(
            heater.transport(), ota.Image("EP4213", "5", b"x"), row_size
        )


@pytest.mark.parametrize(
    ("replies", "message"),
    [
        ([None], "No reply to enter"),
        ([BAD], "Heater refused enter (status 5)"),
        ([OK, OK, None], "No reply to verify"),
        ([OK, OK, BAD], "Heater refused verify (status 5)"),
    ],
)
async def test_a_failed_step_is_named(
    replies: list[bytes | None], message: str
) -> None:
    """The reason reaches the user in the failed-update error."""
    heater = FakeHeater(replies)
    with pytest.raises(ota.UpdateError, match=f"^{re.escape(message)}$"):
        await ota.async_flash(
            heater.transport(), ota.Image("EP4213", "5.0", bytes(10)), 236
        )


async def test_the_verify_frame_carries_the_two_byte_checksum() -> None:
    image = ota.Image("EP4213", "5.0", bytes(10))
    heater = FakeHeater([OK, OK, OK])

    await ota.async_flash(heater.transport(), image, 236)

    assert heater.sent[2] == ota.frame(ota.VERIFY, image.crc.to_bytes(2, "little"))


async def test_a_lost_link_after_verifying_is_not_a_failure() -> None:
    """The heater may reboot into the new image before the exit frame."""
    image = ota.Image("EP4213", "5.0", bytes(10))
    heater = FakeHeater([OK, OK, OK])

    async def set_mode(on: bool) -> None:
        if not on:
            raise OSError("not connected")

    async def send(data: bytes) -> None:
        if data == ota.frame(ota.EXIT):
            raise OSError("not connected")
        heater.sent.append(data)

    await ota.async_flash(ota.Transport(set_mode, send, heater.reply), image, 236)

    assert [frame[1] for frame in heater.sent] == [ota.ENTER, ota.ROW, ota.VERIFY]
