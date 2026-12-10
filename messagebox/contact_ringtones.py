"""Per-contact arrival ringtones.

Every contact gets its own tune. By default that is a piano chime generated
from the contact's chat ID: a random but always-the-same major-key melody of
short 3- or 4-note phrases, with the lamp flashing on each note. A caregiver
can replace it with an uploaded MP3 and reset it later.

Files live in DATA_DIR/ringtones and are named by a hash of the chat ID, so
no Signal identifier appears on disk outside the contact store.
"""

from __future__ import annotations

import hashlib
import math
import os
import random
import struct
import subprocess
import tempfile
import wave
from pathlib import Path

from messagebox.runtime_paths import DATA_DIR

RINGTONE_DIR = DATA_DIR / "ringtones"
SR = 48000
MAX_UPLOAD_BYTES = 10 * 1024 * 1024
MAX_UPLOAD_SECONDS = 30

# Note lengths for a 3- or 4-note phrase: quick notes that settle on a long one.
_PHRASE_RHYTHMS = {3: (0.5, 0.5, 1.0), 4: (0.42, 0.42, 0.5, 1.0)}
# Silence after the first and second phrase; the pair of phrases plays three times.
_PHRASE_RESTS = (0.3, 0.55)
_REPEATS = 3

# Chord tones as semitones above the key's root (the first is the chord root).
_CHORDS = {
    "I": (0, 4, 7),
    "IV": (5, 9, 0),
    "vi": (9, 0, 4),
    "V": (7, 11, 2),
}
_ROOTS = (60, 62, 64, 65, 67)  # C, D, E, F, G major
# Melody notes stay around the ding-dong tone's C5..G5 so they carry but never shrill.
_MELODY_LOW, _MELODY_HIGH = 67, 81
_MAJOR_SCALE = {0, 2, 4, 5, 7, 9, 11}
_PARTIALS = (1.0, 0.55, 0.3, 0.16, 0.08, 0.04)
_INHARMONICITY = 0.0004
_RING_S = 2.6


class RingtoneError(ValueError):
    """A safe ringtone error suitable for showing to a caregiver."""


def _stem(jid):
    return hashlib.sha256(jid.encode("utf-8")).hexdigest()[:24]


def generated_path(jid, directory=RINGTONE_DIR):
    return Path(directory) / f"{_stem(jid)}.wav"


def custom_path(jid, directory=RINGTONE_DIR):
    return Path(directory) / f"{_stem(jid)}.custom.wav"


def has_custom(jid, directory=RINGTONE_DIR):
    return custom_path(jid, directory).is_file()


def _melody_choices(root, chord):
    notes = set()
    for offset in chord:
        note = root + offset
        while note < _MELODY_LOW:
            note += 12
        while note > _MELODY_HIGH:
            note -= 12
        notes.add(note)
        if note + 12 <= _MELODY_HIGH:
            notes.add(note + 12)
    return sorted(notes)


def _scale_choices(root):
    return [
        note for note in range(_MELODY_LOW, _MELODY_HIGH + 1)
        if (note - root) % 12 in _MAJOR_SCALE
    ]


def _phrase(rng, root, chord, length):
    """A short melody that starts and ends on chord tones and moves by small steps."""
    chord_notes = _melody_choices(root, _CHORDS[chord])
    scale = _scale_choices(root)
    melody = [rng.choice(chord_notes)]
    for _ in range(length - 2):
        index = scale.index(melody[-1]) if melody[-1] in scale else len(scale) // 2
        steps = [step for step in (-2, -1, 1, 2) if 0 <= index + step < len(scale)]
        melody.append(scale[index + rng.choice(steps)])
    near = [note for note in chord_notes if 0 < abs(note - melody[-1]) <= 5]
    melody.append(rng.choice(near or chord_notes))
    return melody


def chime_notes(jid):
    """Return [(onset_s, midi_note, gain)] for a contact's default chime.

    Two phrases of 3 or 4 notes, over the home chord and then a neighbor
    chord, played three times. The last note resolves to the home chord.
    """
    rng = random.Random(hashlib.sha256(jid.encode("utf-8")).digest())
    root = rng.choice(_ROOTS)
    second_chord = rng.choice(("IV", "vi", "V", "I"))
    chords = ("I", second_chord)
    phrases = [_phrase(rng, root, chord, rng.choice((3, 4))) for chord in chords]
    final = rng.choice(_melody_choices(root, _CHORDS["I"]))

    notes, elapsed = [], 0.0
    for repeat in range(_REPEATS):
        for index, (chord, melody) in enumerate(zip(chords, phrases)):
            last_phrase = repeat == _REPEATS - 1 and index == 1
            for position, (note, duration) in enumerate(
                zip(melody, _PHRASE_RHYTHMS[len(melody)])
            ):
                if last_phrase and position == len(melody) - 1:
                    note = final
                    notes.append((elapsed, root - 12, 0.3))
                notes.append((elapsed, note, 1.0))
                if position == 0:
                    notes.append((elapsed, root - 12 + _CHORDS[chord][0], 0.35))
                elapsed += duration
            elapsed += _PHRASE_RESTS[index]
    return notes


def chime_length(notes):
    return notes[-1][0] + _RING_S


def lamp_windows(jid):
    """Lamp-on windows that follow the melody notes of a contact's chime."""
    return [
        (onset, onset + 0.3)
        for onset, _note, gain in chime_notes(jid)
        if gain == 1.0
    ]


def _piano_note(midi_note):
    """One soft piano-like note: inharmonic partials that die away faster up high."""
    f = 440.0 * 2 ** ((midi_note - 69) / 12)
    n = int(_RING_S * SR)
    attack = int(0.006 * SR)
    partials = []
    for number, weight in enumerate(_PARTIALS, 1):
        freq = number * f * math.sqrt(1 + _INHARMONICITY * number * number)
        if freq >= SR / 2:
            break
        partials.append((2 * math.pi * freq / SR, weight, (1.6 + 0.9 * number) / SR))
    samples = [0.0] * n
    for step, weight, decay in partials:
        for i in range(n):
            samples[i] += weight * math.exp(-decay * i) * math.sin(step * i)
    for i in range(attack):
        samples[i] *= i / attack
    return samples


def chime_samples(jid):
    notes = chime_notes(jid)
    total = int(chime_length(notes) * SR)
    mix = [0.0] * total
    cache = {}
    for onset, midi_note, gain in notes:
        voice = cache.get(midi_note)
        if voice is None:
            voice = cache[midi_note] = _piano_note(midi_note)
        start = int(onset * SR)
        for i, value in enumerate(voice[: total - start]):
            mix[start + i] += gain * value
    peak = max(abs(value) for value in mix) or 1.0
    fade = int(1.0 * SR)
    out = []
    for i, value in enumerate(mix):
        # Swell from 25% like the ding-dong tone so the first note never startles.
        gain = 0.25 + 0.75 * i / total
        if i > total - fade:
            gain *= (total - i) / fade
        out.append(value / peak * 0.85 * gain)
    return out


def _write_wav_atomic(path, samples):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    frames = b"".join(
        struct.pack("<h", int(max(-1.0, min(1.0, value)) * 32767)) for value in samples
    )
    descriptor, temporary = tempfile.mkstemp(dir=path.parent, prefix=".ring.", suffix=".wav")
    try:
        with os.fdopen(descriptor, "wb") as handle:
            with wave.open(handle, "wb") as out:
                out.setnchannels(1)
                out.setsampwidth(2)
                out.setframerate(SR)
                out.writeframes(frames)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(temporary, 0o640)
        os.replace(temporary, path)
        temporary = None
    finally:
        if temporary is not None:
            os.unlink(temporary)


def ensure_generated(jid, directory=RINGTONE_DIR):
    path = generated_path(jid, directory)
    if not path.is_file():
        _write_wav_atomic(path, chime_samples(jid))
    return path


def contact_ringtone(jid, directory=RINGTONE_DIR):
    """Return (path, lamp_windows) for a contact, generating the chime on first use.

    lamp_windows is None for an uploaded tone, whose rhythm is unknown.
    """
    custom = custom_path(jid, directory)
    if custom.is_file():
        return custom, None
    return ensure_generated(jid, directory), lamp_windows(jid)


def install_mp3(jid, data, directory=RINGTONE_DIR, *, run=subprocess.run):
    """Convert an uploaded MP3 into the contact's custom ringtone."""
    if not data:
        raise RingtoneError("the MP3 file is empty")
    if len(data) > MAX_UPLOAD_BYTES:
        raise RingtoneError("the MP3 file is larger than 10 MB")
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    target = custom_path(jid, directory)
    with tempfile.TemporaryDirectory(dir=directory, prefix=".upload.") as work:
        source = Path(work) / "upload.mp3"
        converted = Path(work) / "converted.wav"
        source.write_bytes(data)
        try:
            run(
                [
                    "ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error",
                    "-f", "mp3", "-i", os.fspath(source),
                    "-t", str(MAX_UPLOAD_SECONDS),
                    "-af", "afade=t=in:d=1",
                    "-ac", "1", "-ar", str(SR), "-c:a", "pcm_s16le",
                    os.fspath(converted),
                ],
                check=True,
                timeout=60,
                capture_output=True,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            raise RingtoneError("that file could not be read as an MP3") from exc
        if not converted.is_file() or converted.stat().st_size <= 44:
            raise RingtoneError("that file could not be read as an MP3")
        os.chmod(converted, 0o640)
        os.replace(converted, target)
    return target


def reset(jid, directory=RINGTONE_DIR):
    """Go back to the generated chime. Returns True if a custom tone was removed."""
    try:
        custom_path(jid, directory).unlink()
    except FileNotFoundError:
        return False
    return True


def remove(jid, directory=RINGTONE_DIR):
    for path in (custom_path(jid, directory), generated_path(jid, directory)):
        path.unlink(missing_ok=True)
