"""Optional, meeting-keyed spectral landmarks and offline aligned audio rendering.

Landmarks are not an anonymization guarantee. Raw system audio never leaves
the source device. Raw own-mic audio is separately opt-in.
"""
from __future__ import annotations

import hashlib
import hmac
import math
import shutil
import tempfile
import wave
import zipfile
from pathlib import Path

RATE = 8000
MAX_ANCHORS = 180_000
MAX_AUDIO_BYTES = 2_000_000_000


def wav_info(path):
    with wave.open(str(path), "rb") as w:
        if w.getsampwidth() != 2 or w.getcomptype() != "NONE":
            raise ValueError("Audio contributions/landmarks require uncompressed PCM16 WAV.")
        channels, rate, frames = w.getnchannels(), w.getframerate(), w.getnframes()
        if not (1 <= channels <= 8 and 8000 <= rate <= 192000 and frames > 0):
            raise ValueError("Unsupported WAV channels, rate or length.")
        if frames * channels * 2 > MAX_AUDIO_BYTES or frames / rate > 4 * 3600:
            raise ValueError("Audio track exceeds the supported 4-hour / 2 GB limit.")
        return {"channels": channels, "rate": rate, "frames": frames}


def _mono(data, channels, np):
    raw = np.frombuffer(data, dtype="<i2")
    if len(raw) % channels:
        raise ValueError("Truncated PCM frame")
    return raw.reshape(-1, channels).astype(np.float32).mean(axis=1)


def landmarks(path, secret, offset_ms=0, cap=MAX_ANCHORS):
    """Bounded spectral-peak pairing. Match fingerprints across gain/codec changes.

    Chunked STFT, frequency-local maxima, sparse salient peak pairs. No
    waveform, amplitude trace, or readable text is emitted.
    """
    import numpy as np

    info = wav_info(path)
    sr, channels, frames = info["rate"], info["channels"], info["frames"]
    win, hop = 512, 128
    # Preserve coverage for long recordings instead of cutting off the tail.
    stride = max(1, math.ceil((frames / sr) * 100 / cap))
    emitted = []
    seen = 0
    freq_min, freq_max = 12, 220
    per_chunk = sr * 30
    overlap = sr
    with wave.open(str(path), "rb") as w:
        for start in range(0, frames, per_chunk):
            w.setpos(start)
            raw = w.readframes(min(per_chunk + overlap, frames - start))
            mono = _mono(raw, channels, np)
            if sr != RATE:
                # Bounded linear resampling; spectral landmarks only, not ASR.
                target = np.arange(int(len(mono) * RATE / sr)) * sr / RATE
                mono = np.interp(target, np.arange(len(mono)), mono).astype(np.float32)
            if len(mono) < win:
                continue
            matrix = np.lib.stride_tricks.sliding_window_view(mono, win)[::hop]
            mag = np.abs(np.fft.rfft(matrix * np.hanning(win), axis=1))
            band = mag[:, freq_min:freq_max]
            floor = np.median(band, axis=1)
            peaks = []
            # Peak candidates selected per ~128ms block, with local spectral
            # maxima and relative prominence; gain normalization is implicit.
            for fi in range(0, len(band), 8):
                chunk = band[fi:fi + 8]
                if not len(chunk):
                    continue
                flat = np.argsort(chunk.ravel())[::-1]
                accepted = []
                for item in flat[:48]:
                    t, f = divmod(int(item), chunk.shape[1])
                    frame = fi + t
                    if f < 2 or f >= chunk.shape[1] - 2:
                        continue
                    strength = chunk[t, f]
                    if strength < max(1000.0, floor[frame] * 4) or strength < max(chunk[t, f-2:f+3]):
                        continue
                    if any(abs(t - ot) <= 3 and abs(f - of) <= 4 for ot, of in accepted):
                        continue
                    accepted.append((t, f))
                    peaks.append((frame, (f + freq_min) // 2))
                    if len(accepted) >= 2:
                        break
            peaks.sort()
            for i, (frame, freq) in enumerate(peaks):
                sec = frame * hop / RATE
                if start + sec * sr >= min(start + per_chunk, frames):
                    continue
                count = 0
                for frame2, freq2 in peaks[i + 1:i + 18]:
                    diff = frame2 - frame
                    if diff < 4:
                        continue
                    if diff > 48:
                        break
                    # Keep both adjacent time quantization bins to tolerate
                    # sample-frame phase and modest recording rate variation.
                    for delta in {diff // 2, (diff + 1) // 2}:
                        token = hmac.new(secret, f"a:{freq}:{freq2}:{delta}".encode(), hashlib.sha256).hexdigest()[:24]
                        seen += 1
                        if seen % stride == 0 and len(emitted) < cap:
                            emitted.append([token, round(start / sr * 1000 + sec * 1000) + offset_ms])
                    count += 1
                    if count >= 3:
                        break
    return emitted


def render_lane(bundles, alignment, lane, output, target_rate=16000):
    """Render explicitly shared mic WAVs on the aligned lane; retain one stem
    per capture and create a mono playback mix. Nothing is sent anywhere.
    """
    import numpy as np

    eligible = [b for b in bundles if b.manifest.get("mic_audio") and
                alignment[b.key]["lane"] == lane]
    if not eligible:
        return None
    output = Path(output)
    output.mkdir(parents=True, exist_ok=True)
    meta = []
    for b in eligible:
        transform = alignment[b.key]
        t = next(t for t in b.payload["tracks"] if t["role"] == "mic")
        desc = b.manifest["mic_audio"]
        start = transform["offset_ms"] + transform["rate"] * t["offset_ms"]
        end = start + transform["rate"] * desc["frames"] / desc["rate"] * 1000
        meta.append((b, transform, t, start, end, desc))
    length_ms = max(v[4] for v in meta)
    if length_ms <= 0 or length_ms > 5 * 3600 * 1000:
        raise ValueError("Aligned WAV lane exceeds 5 hours; use timeline JSON instead.")
    n = int(math.ceil(length_ms / 1000 * target_rate))
    if n * 2 * (len(meta) + 1) > 8_000_000_000:
        raise ValueError("Rendering would exceed the 8 GB safety limit; use timeline JSON instead.")
    if shutil.disk_usage(output).free < n * 2 * (len(meta) + 1) + sum(x[5]["size"] for x in meta):
        raise ValueError("Not enough free disk space for aligned WAVs.")
    records = []
    with tempfile.TemporaryDirectory(prefix="mt-audio-", dir=output) as temp:
        stems = []
        for b, transform, track, start, end, desc in meta:
            src = Path(temp) / (b.key.replace(":", "-") + ".wav")
            # Never extract arbitrary archive paths.
            h = hashlib.sha256()
            size = 0
            with zipfile.ZipFile(b.path) as archive, archive.open("mic.wav") as f, src.open("wb") as dst:
                for chunk in iter(lambda: f.read(1024*1024), b""):
                    size += len(chunk)
                    if size > desc["size"]:
                        raise ValueError("Audio contribution changed during render.")
                    h.update(chunk)
                    dst.write(chunk)
            if h.hexdigest() != desc["sha256"] or size != desc["size"]:
                raise ValueError("Audio contribution changed during render.")
            stem = output / (b.key.replace(":", "-") + ".wav")
            with wave.open(str(src), "rb") as inp, wave.open(str(stem), "wb") as out:
                out.setnchannels(1); out.setsampwidth(2); out.setframerate(target_rate)
                for pos in range(0, n, target_rate * 5):
                    ix = np.arange(pos, min(pos + target_rate * 5, n))
                    ts = ix / target_rate * 1000
                    src_ix = (ts - start) / transform["rate"] * desc["rate"] / 1000
                    valid = (src_ix >= 0) & (src_ix < desc["frames"])
                    result = np.zeros(len(ix), dtype=np.float32)
                    if np.any(valid):
                        low = max(0, int(np.floor(src_ix[valid].min())))
                        high = min(desc["frames"], int(np.ceil(src_ix[valid].max())) + 1)
                        inp.setpos(low)
                        signal = _mono(inp.readframes(high - low), desc["channels"], np)
                        if len(signal):
                            result[valid] = np.interp(src_ix[valid] - low, np.arange(len(signal)), signal)
                    out.writeframesraw(np.clip(result, -32768, 32767).astype("<i2").tobytes())
            stems.append(stem)
            records.append({"epoch": b.key, "speaker": b.member["name"], "file": stem.name,
                            "start_ms": round(start), "end_ms": round(end)})
        handles = [wave.open(str(path), "rb") for path in stems]
        mix = output / "mix.wav"
        try:
            with wave.open(str(mix), "wb") as out:
                out.setnchannels(1); out.setsampwidth(2); out.setframerate(target_rate)
                for pos in range(0, n, target_rate * 5):
                    count = min(target_rate * 5, n - pos)
                    acc = sum(np.frombuffer(w.readframes(count), dtype="<i2").astype(np.float32) for w in handles)
                    out.writeframesraw(np.clip(acc, -32768, 32767).astype("<i2").tobytes())
        finally:
            for w in handles: w.close()
    return {"lane": lane, "duration_ms": round(length_ms), "sample_rate": target_rate,
            "mix": mix.name, "stems": records}
