#!/usr/bin/env python3
"""Запись созвона в два отдельных трека: мой микрофон и звук собеседника.

Зачем раздельно
---------------
Диаризация — это угадывание, кто говорил, по голосу, и на телефонном качестве
она ошибается. Здесь угадывать нечего: мой голос физически приходит с
микрофона, голос собеседника — из системного вывода. Два трека дают точную
атрибуцию бесплатно и переживают любые перебивания и наложения речи.

Зачем вообще писать звук
------------------------
OpenWhispr расшифровку встречи сохраняет, а звук — нет (проверено: у обеих
записанных встреч `source_file` пустой, файлов нет). Значит расшифровка
одноразовая: модель стала лучше — перепрогнать нечего. Здесь звук остаётся на
диске, и любую встречу можно разобрать заново.

Системный звук снимается через CoreAudio process tap (macOS 14.4+) — виртуальные
устройства вроде BlackHole не нужны.
"""
import argparse
import datetime
import json
import os
import re
import signal
import selectors
import struct
import subprocess
import sys
import threading
import time
import wave
import uuid
from pathlib import Path

TAP = os.path.join(os.path.expanduser(os.getenv("MT_BIN_DIR", "/Applications/OpenWhispr.app/Contents/Resources/bin")), "macos-audio-tap")
DEFAULT_ROOT = os.path.expanduser(os.getenv("MT_RECORDINGS_DIR", "~/Recordings/meetings"))

# Classic RIFF WAV stores both the RIFF chunk size (36 + data) and the data
# chunk size as uint32. Python's wave module does struct.pack('<L', ...) on
# close and after every writeframes(); past 4 GiB that raises struct.error
# and used to kill the tap thread (meeting-watch Thread-8, 2026-09-09).
WAV_MAX_DATA = 0xFFFFFFFF - 36  # 4294967259


def wav_write_chunk(wf, chunk, written, max_data=WAV_MAX_DATA, sample_bytes=2):
    """Write as many bytes as still fit in a RIFF WAV. Returns (n, full)."""
    room = max_data - written
    if room <= 0 or not chunk:
        return 0, True
    if len(chunk) > room:
        room -= room % sample_bytes
        if room <= 0:
            return 0, True
        chunk = chunk[:room]
        wf.writeframes(chunk)
        return len(chunk), True
    wf.writeframes(chunk)
    return len(chunk), written + len(chunk) >= max_data


def close_wav(wf):
    """wave.close() itself raises struct.error if data already exceeded 4 GiB."""
    try:
        wf.close()
    except (struct.error, OSError, ValueError):
        pass


def ffmpeg_bin():
    import shutil
    return shutil.which("ffmpeg") or "/opt/homebrew/bin/ffmpeg"


def find_mic(preferred=None):
    """Индекс устройства в avfoundation ищем по имени, а не хардкодим.

    Индексы переставляются при подключении гарнитуры или запуске Zoom, и
    записанный однажды номер потом молча указывает на чужое устройство.
    """
    out = subprocess.run(
        [ffmpeg_bin(), "-f", "avfoundation", "-list_devices", "true", "-i", ""],
        capture_output=True, text=True, timeout=15,
    )
    block = out.stderr.split("AVFoundation audio devices:")
    if len(block) < 2:
        return None, None
    devices = []
    for line in block[1].splitlines():
        m = re.search(r"\[(\d+)\]\s+(.+?)\s*$", line)
        if m:
            devices.append((m.group(1), m.group(2)))
    if not devices:
        return None, None
    if preferred:
        for idx, name in devices:
            if preferred.lower() in name.lower():
                return idx, name
    # Виртуальные устройства сами ничего не слышат — это выходы других программ.
    skip = ("steam", "zoomaudiodevice", "blackhole", "loopback", "soundflower",
            "aggregate", "multi-output")
    for idx, name in devices:
        if not any(s in name.lower() for s in skip):
            return idx, name
    return devices[0]


class SystemTap:
    """macos-audio-tap: строка JSON с параметрами, дальше сырой PCM в stdout.

    Tap строит aggregate-устройство поверх ТЕКУЩЕГО выхода. Стоит человеку
    надеть наушники или подключить AirPods — выход меняется, а tap продолжает
    висеть на исчезнувшем устройстве и гнать цифровые нули. Внешне всё живо:
    процесс работает, файл растёт, ошибок нет. 27.08 так пропали 92% часовой
    записи — звук был только в первые 6 минут и урывками потом, ровно там, где
    выход возвращался на динамики. Поэтому здесь сторож: пачка ровных нулей
    дольше SILENCE_RESTART секунд считается отвалившимся tap'ом, и процесс
    поднимается заново. Ложное срабатывание на настоящей тишине стоит десятых
    долей секунды разрыва, пропущенный созвон — всей записи.
    """

    SILENCE_RESTART = 30      # секунд ровных нулей до перезапуска
    RESTART_COOLDOWN = 20     # не чаще, чем раз в столько секунд
    MAX_RESTARTS = 60

    def __init__(self, path):
        self.path = path
        self.proc = None
        self.thread = None
        self.frames = 0
        self.error = None
        self.restarts = 0
        self.rate, self.channels = 24000, 1
        self._stopping = False
        self._last_restart = 0.0

    def _spawn(self):
        proc = subprocess.Popen([TAP], stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        try:
            with selectors.DefaultSelector() as readiness:
                readiness.register(proc.stderr, selectors.EVENT_READ)
                if not readiness.select(timeout=8):
                    raise TimeoutError("System audio initialization timed out; check macOS permissions.")
            header = proc.stderr.readline().decode(errors="replace").strip()
            meta = json.loads(header)
            if not isinstance(meta, dict):
                raise ValueError("Missing system audio metadata.")
            rate, channels = int(meta.get("sampleRate", 24000)), int(meta.get("channels", 1))
            if rate <= 0 or not 1 <= channels <= 8:
                raise ValueError("Unsupported system audio format.")
            return proc, rate, channels
        except (OSError, ValueError, TypeError, TimeoutError):
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    proc.kill()
            raise

    def start(self):
        if not os.path.exists(TAP):
            self.error = "нет macos-audio-tap (нужен установленный OpenWhispr)"
            return False
        try:
            self.proc, self.rate, self.channels = self._spawn()
        except (OSError, ValueError, TypeError, TimeoutError) as exc:
            self.error = str(exc)
            return False
        self.thread = threading.Thread(target=self._pump, daemon=True)
        self.thread.start()
        return True

    def _restart(self, why):
        """Поднимает tap заново и добивает файл нулями за время перезапуска,
        иначе дорожка станет короче реального времени и уедет по тайм-кодам."""
        now = time.time()
        if (self._stopping or self.restarts >= self.MAX_RESTARTS
                or now - self._last_restart < self.RESTART_COOLDOWN):
            return None
        old = self.proc
        t0 = now
        try:
            old.terminate()
            old.wait(timeout=3)
        except Exception:
            try:
                old.kill()
            except Exception:
                pass
        try:
            self.proc, rate, channels = self._spawn()
        except Exception as e:
            self.error = f"tap не поднялся заново: {e}"
            return None
        self.restarts += 1
        self._last_restart = time.time()
        if rate != self.rate or channels != self.channels:
            # формат сменился вместе с устройством — писать в тот же файл нельзя
            self.error = (f"после перезапуска tap отдаёт {rate} Гц/{channels} к"
                          f" вместо {self.rate}/{self.channels}")
        gap = max(0.0, self._last_restart - t0)
        return b"\x00" * (int(gap * self.rate) * self.channels * 2)

    def _pump(self):
        wf = wave.open(self.path, "wb")
        wf.setnchannels(self.channels)
        wf.setsampwidth(2)
        wf.setframerate(self.rate)
        zero_bytes = 0
        written = 0
        sample_bytes = max(1, self.channels * 2)
        limit = self.SILENCE_RESTART * self.rate * self.channels * 2
        quiet = b"\x00" * 4096
        try:
            while True:
                chunk = self.proc.stdout.read(4096)
                if not chunk:
                    if self._stopping:
                        break
                    pad = self._restart("процесс tap'а закончился")
                    if pad is None:
                        break
                    n, full = wav_write_chunk(wf, pad, written, sample_bytes=sample_bytes)
                    written += n
                    self.frames += n // 2
                    zero_bytes = 0
                    if full:
                        self.error = "дорожка собеседника упёрлась в лимит WAV (4 ГиБ)"
                        break
                    continue
                n, full = wav_write_chunk(wf, chunk, written, sample_bytes=sample_bytes)
                written += n
                self.frames += n // 2
                if full:
                    self.error = "дорожка собеседника упёрлась в лимит WAV (4 ГиБ)"
                    break
                if len(chunk) == 4096 and chunk == quiet:
                    zero_bytes += len(chunk)
                    if zero_bytes >= limit:
                        zero_bytes = 0
                        pad = self._restart("ровные нули")
                        if pad:
                            n, full = wav_write_chunk(
                                wf, pad, written, sample_bytes=sample_bytes)
                            written += n
                            self.frames += n // 2
                            if full:
                                self.error = "дорожка собеседника упёрлась в лимит WAV (4 ГиБ)"
                                break
                else:
                    zero_bytes = 0
        except Exception as e:
            self.error = str(e)
        finally:
            close_wav(wf)

    def stop(self):
        self._stopping = True
        if self.proc and self.proc.poll() is None:
            self.proc.send_signal(signal.SIGTERM)
            try:
                self.proc.wait(timeout=5)
            except Exception:
                self.proc.kill()
        if self.thread:
            self.thread.join(timeout=5)


class MicRecorder:
    def __init__(self, path, device):
        self.path = path
        self.device = device
        self.proc = None

    def start(self):
        self.proc = subprocess.Popen(
            [ffmpeg_bin(), "-y", "-loglevel", "error",
             "-f", "avfoundation",
             "-thread_queue_size", "4096",
             # Без этих двух ключей ffmpeg пишет ровно столько сэмплов, сколько
             # успел забрать у устройства, и под нагрузкой молча теряет часть:
             # замерено 28.08 — за 45 секунд реального времени в файл попало
             # 35,3 с (-21,8%), а на вчерашнем часовом созвоне -11%. Файл выходит
             # короче встречи, речь равномерно «сжимается», и тайм-коды
             # расходятся с системной дорожкой на минуты. use_wallclock ставит
             # метки по реальным часам, aresample=async добивает пропуски
             # тишиной: 45,1 с реального времени -> 44,7 с файла (-1,0%).
             "-use_wallclock_as_timestamps", "1",
             "-i", f":{self.device}",
             "-ar", "16000", "-ac", "1",
             "-af", "aresample=async=1:first_pts=0",
             "-c:a", "pcm_s16le", self.path],
            stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
        )
        return True

    def stop(self):
        if self.proc and self.proc.poll() is None:
            # ffmpeg корректно закрывает контейнер только по 'q' в stdin;
            # SIGKILL оставит файл без заголовка длины.
            try:
                self.proc.stdin.write(b"q")
                self.proc.stdin.flush()
            except Exception:
                pass
            try:
                self.proc.wait(timeout=8)
            except Exception:
                self.proc.terminate()
                try:
                    self.proc.wait(timeout=4)
                except Exception:
                    self.proc.kill()

    def stderr_tail(self):
        try:
            if self.proc and self.proc.stderr:
                return self.proc.stderr.read().decode(errors="replace").strip()[-400:]
        except Exception:
            pass
        return ""


def measure_offsets(paths, timeout=30, should_continue=lambda: True, first_samples=None):
    """На сколько дорожки разъехались на старте, в секундах от самой ранней.

    ffmpeg открывает устройство через avfoundation с задержкой в несколько
    секунд, а системный tap отдаёт первый чанк сразу. На проверке разбежка
    вышла 9 секунд: реплики собеседника вставали в транскрипт раньше своих,
    подавление эха не срабатывало, а в разговоре двоих поехала бы и атрибуция.

    Момент старта берётся по появлению первых реальных данных в файле, а не по
    времени запуска процесса — только это совпадает с t=0 дорожки.
    """
    WAV_HEADER = 44
    base_mono, base_wall = time.monotonic(), time.time()
    deadline = base_mono + timeout
    firsts = {}
    pending = {k: v for k, v in paths.items() if v}
    while time.monotonic() < deadline and len(firsts) < len(pending) and should_continue():
        for key, path in pending.items():
            if key in firsts:
                continue
            try:
                if os.path.getsize(path) > WAV_HEADER:
                    firsts[key] = time.monotonic()
            except OSError:
                pass
        time.sleep(0.05)
    if first_samples is not None:
        first_samples.update({k: base_wall + v - base_mono for k, v in firsts.items()})
    if len(firsts) < 2:
        return {k: 0.0 for k in firsts}
    base = min(firsts.values())
    return {k: round(v - base, 2) for k, v in firsts.items()}


def level(path):
    """Пиковая амплитуда — единственный дешёвый способ отличить записанную
    тишину от реального звука. Файл ненулевого размера ещё ничего не значит."""
    try:
        with wave.open(path) as w:
            n = w.getnframes()
            if not n:
                return 0, 0.0
            data = w.readframes(min(n, 16000 * 600))
            import array
            a = array.array("h")
            a.frombytes(data[: len(data) // 2 * 2])
            return (max(abs(x) for x in a) if a else 0), n / w.getframerate()
    except Exception:
        return 0, 0.0


def meeting_lease_valid(path, now=None):
    """A missing, malformed, stale, or implausibly long lease means stop."""
    if path is None:
        return True
    now = time.time() if now is None else now
    try:
        root = Path(os.getenv("MT_RUN_DIR", str(Path.home() / "Library/Application Support/Meeting Transcribe/run"))).resolve()
        path = Path(path)
        if path.parent.resolve() != root or not re.fullmatch(r"[0-9a-f]{32}\.json", path.name) or path.is_symlink():
            return False
        if path.with_suffix(".done").exists():
            return False
        expiry = float(json.loads(Path(path).read_text())["expires"])
        return now < expiry <= now + 20
    except (OSError, ValueError, KeyError, TypeError, OverflowError):
        return False


def main():
    ap = argparse.ArgumentParser(
        description="Запись созвона: мой микрофон и собеседник — раздельными треками."
    )
    ap.add_argument("name", nargs="?", default="", help="с кем созвон (в имя папки)")
    ap.add_argument("-r", "--root", default=DEFAULT_ROOT)
    ap.add_argument("--mic", default=None, help="часть имени устройства микрофона")
    ap.add_argument("--no-transcribe", action="store_true",
                    help="не расшифровывать сразу после остановки")
    ap.add_argument("--language", "-l", default="ru")
    ap.add_argument("--model", "-m", default="ggml-large-v3.bin")
    ap.add_argument("--meeting-lease", help=argparse.SUPPRESS)
    ap.add_argument("--room-id", help="Mark this recording with the exact approved collaborative room ID (no sending).")
    ap.add_argument("--consent", action="store_true", help="Confirm all participants have been informed and agreed to recording")
    args = ap.parse_args()
    if args.room_id and not re.fullmatch(r"[0-9a-f]{32}",args.room_id):
        ap.error("Use the exact 32-character meeting room ID.")
    if not args.consent:
        ap.error("Recording requires all participants' consent; pass --consent after obtaining it.")
    if not sys.stdin.isatty():
        ap.error("Run recording in an interactive terminal; Ctrl-C stops it.")
    if not meeting_lease_valid(args.meeting_lease):
        ap.error("The detected meeting ended or the reminder expired.")
    print("Recording will capture microphone and system audio. Close unrelated audio apps.")
    if args.room_id:
        print(f"Local capture bound to room {args.room_id}. No automatic sharing.")
    os.umask(0o077)

    stamp = datetime.datetime.now().strftime("%Y-%m-%d-%H%M%S")
    slug = re.sub(r"[^\w-]+", "-", args.name.strip()).strip("-").lower()
    session = os.path.join(args.root, f"{stamp}{'-' + slug if slug else ''}")
    os.makedirs(session, exist_ok=False)

    me = os.path.join(session, "me.wav")
    them = os.path.join(session, "them.wav")

    idx, mic_name = find_mic(args.mic)
    if idx is None:
        print("не нашёл микрофон в avfoundation", file=sys.stderr)
        return 1

    tap = SystemTap(them)
    mic = MicRecorder(me, idx)
    stop = threading.Event()
    started = datetime.datetime.now()
    tap_ok = False
    offsets = {}
    first_samples = {}

    def on_sig(*_):
        stop.set()

    def should_continue():
        return not stop.is_set() and meeting_lease_valid(args.meeting_lease)

    signal.signal(signal.SIGINT, on_sig)
    signal.signal(signal.SIGTERM, on_sig)
    try:
        if not should_continue():
            return 1
        tap_ok = tap.start()
        if not should_continue():
            return 1
        mic.start()
        offsets = measure_offsets({"me": me, "them": them if tap_ok else None},
                                  should_continue=should_continue, first_samples=first_samples)
        print(f"\nRecording: {session}")
        print(f"Microphone: [{idx}] {mic_name}")
        print(f"System audio: {'active' if tap_ok else 'NOT CAPTURED — ' + (tap.error or '')}")
        if offsets:
            print(f"Track offsets: {offsets}")
        print("Ctrl-C stops recording. Keep this console open.\n")
        while should_continue():
            if mic.proc and mic.proc.poll() is not None:
                print("\nMicrophone process ended; stopping.")
                break
            stop.wait(1)
            elapsed = int((datetime.datetime.now() - started).total_seconds())
            print(f"\r  {elapsed // 60:02d}:{elapsed % 60:02d}", end="", flush=True)
        if args.meeting_lease and not meeting_lease_valid(args.meeting_lease):
            print("\nDetected microphone session ended; stopping.")
    finally:
        print("\nStopping audio capture...")
        try:
            mic.stop()
        finally:
            tap.stop()
            if args.meeting_lease:
                done = Path(args.meeting_lease).with_suffix(".done")
                if not done.is_symlink():
                    done.touch(exist_ok=True)

    me_peak, me_dur = level(me)
    them_peak, them_dur = level(them)
    print(f"  мой трек:        {me_dur/60:.1f} мин, пик {me_peak}")
    print(f"  трек собеседника: {them_dur/60:.1f} мин, пик {them_peak}")

    warnings = []
    if me_peak < 200:
        warnings.append(
            "микрофон записал тишину — проверь разрешение на микрофон для терминала "
            "(Системные настройки → Конфиденциальность → Микрофон) и что не выключен mute"
        )
        tail = mic.stderr_tail()
        if tail:
            warnings.append(f"ffmpeg сказал: {tail}")
    if tap_ok and them_peak < 200:
        warnings.append(
            "собеседник записан тишиной — звук звонка должен идти в тот же выход, "
            "что снимает tap (не в наушники по Bluetooth-гарнитуре с отдельным профилем)"
        )
    for w in warnings:
        print(f"  ! {w}")

    json.dump({
        "started": started.isoformat(timespec="seconds"),
        "capture_id": uuid.uuid4().hex,
        "meeting_room_id": args.room_id,
        "started_utc": datetime.datetime.fromtimestamp(min(first_samples.values()), datetime.timezone.utc).isoformat(timespec="milliseconds") if first_samples else None,
        "clock_uncertainty_ms": None,  # OS clock has not been independently synchronized
        "duration_sec": round(max(me_dur, them_dur)),
        "mic_device": mic_name,
        "tracks": {"me": "me.wav" if me_dur > 0 else None, "them": "them.wav" if them_dur > 0 else None},
        "peaks": {"me": me_peak, "them": them_peak},
        "offsets": offsets,
        "warnings": warnings,
    }, open(os.path.join(session, "session.json"), "w"), ensure_ascii=False, indent=2)

    print(f"\nготово: {session}")
    if max(me_dur, them_dur) <= 0:
        print("No usable audio was captured; check input and system-audio permissions.", file=sys.stderr)
        return 1
    if args.no_transcribe:
        print(f"расшифровать: meeting --session {session}")
        return 0

    print("расшифровываю…\n")
    here = os.path.dirname(os.path.abspath(__file__))
    return subprocess.call(
        [sys.executable, os.path.join(here, "transcribe.py"), "--session", session, "--language", args.language, "--model", args.model]
    )


if __name__ == "__main__":
    sys.exit(main())
