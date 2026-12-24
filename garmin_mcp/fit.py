"""Reads laps from the original activity recording.

The Personal API has no lap endpoint, but the downloadable FIT file (Garmin's
binary recording format) holds one message per lap.
"""
import io
import zipfile

from garmin_fit_sdk import Decoder, Stream


class LapsUnavailable(Exception):
    """The activity has no recording that laps can be read from."""


def read_laps(archive: bytes) -> list[dict]:
    """Return the FIT lap messages from a downloaded activity zip."""
    try:
        with zipfile.ZipFile(io.BytesIO(archive)) as zf:
            name = next(
                (n for n in zf.namelist() if n.lower().endswith(".fit")), None
            )
            data = zf.read(name) if name else None
    except zipfile.BadZipFile:
        data = None
    if not data:
        raise LapsUnavailable("This activity has no FIT recording.")

    stream = Stream.from_byte_array(bytearray(data))
    messages, _errors = Decoder(stream).read()
    laps = messages.get("lap_mesgs")
    if not laps:
        raise LapsUnavailable("The FIT recording contains no laps.")
    return laps
