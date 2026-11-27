#!/usr/bin/env python3
"""Расшифровка записи встречи целиком — локально, без облака.

Зачем отдельный инструмент, если есть OpenWhispr
------------------------------------------------
Живая расшифровка в приложении режет звук на пятисекундные куски и декодирует
каждый отдельно (`LOCAL_MEETING_CHUNK_INTERVAL_MS = 5000` в его коде). Whisper
обучен на тридцатисекундном окне, поэтому на таком куске он рвёт фразы, теряет
контекст и на тишине дописывает от себя. В расшифровке реальной встречи это
видно прямо: «Продолжение следует...» четыре раза и половина реплик, съехавших
в украинский.

Здесь запись обрабатывается одним файлом, с прижатым языком и словарём. Качество зависит от речи, языка и модели.

Про флаг --no-timestamps
------------------------
Приложение запускает whisper-server с `--no-timestamps`, чтобы обойти косметику:
whisper.cpp переносит строку по 60 символов и режет слова пополам. Но без
временных меток декодер теряет скользящее окно и на записи длиннее 30 секунд
молча выбрасывает середину — на 56-секундной проверке доехало 976 символов из
1572. Правильное лекарство — `--split-on-word`: перенос уезжает на границу
слова, а окно остаётся целым.
"""
import argparse
import array
import json
import math
import os
import platform
import re
import shutil
import signal
import sqlite3
import subprocess
import sys
import tempfile
import time
import wave
import urllib.error
import urllib.request

from collab_sidecar import from_rows as collab_track, write_session as collab_sidecar
import api_providers as providers

from pipeline import (  # noqa: E402
    HALLUCINATIONS,
    LOCAL_LABEL,
    _norm_words,
    apply_remote_labels,
    counterpart_name,
    drop_echo,
    is_banned_speaker,
    is_generic_meeting_title,
    is_hallucination,
    is_local_speaker,
    llm_repair_transcript,
    looks_generic_title,
    merge_turns,
    parse_transcript_md,
    repair_transcript,
    remote_name,
    render_turns,
    sanitize_speaker,
    session_diarize_clusters,
    session_should_diarize_remote,
    strip_leak,
    unique_remote_speakers,
    validate_repair_shape,
)

BIN = os.path.expanduser(os.getenv("MT_BIN_DIR", "/Applications/OpenWhispr.app/Contents/Resources/bin"))
MODELS = os.path.expanduser(os.getenv("MT_MODEL_DIR", "~/.cache/openwhispr/whisper-models"))
APPDB = os.path.expanduser(
    os.getenv("MT_OPENWHISPR_DB", "~/Library/Application Support/open-whispr/transcriptions.db")
)
BRIDGE = os.getenv("MT_NOTES_URL", "http://127.0.0.1:8787/v1/chat/completions")
USE_APPDB = False

NATIVE_ARCH = "x64" if platform.machine().lower() in ("x86_64", "amd64") else "arm64"
WHISPER = f"{BIN}/whisper-server-darwin-{NATIVE_ARCH}"
VAD_MODEL = f"{BIN}/whisper-vad/ggml-silero-v5.1.2.bin"
DIARIZE = f"{BIN}/sherpa-onnx-diarize-darwin-{NATIVE_ARCH}"
SEG_MODEL = f"{BIN}/diarization-models/sherpa-onnx-pyannote-segmentation-3-0/model.onnx"
EMB_MODEL = f"{BIN}/diarization-models/3dspeaker_speech_campplus_sv_en_voxceleb_16k.onnx"

# Замерено на FLEURS ru (60 записей живой речи): 0.5 даёт WER 2.2%, 0.6 — 2.7%.
# Более строгий порог срезает тихие начала фраз, и это дороже, чем редкие
# выдумки на тишине, которые всё равно ловит постфильтр HALLUCINATIONS.
# На синтезированной речи разницы не видно — она слишком ровная, чтобы её
# показать; это и был повод перемерить на живых голосах.
VAD_THRESHOLD = "0.5"


def die(msg):
    print(f"error: {msg}", file=sys.stderr)
    sys.exit(1)


def ffmpeg():
    exe = shutil.which("ffmpeg") or "/opt/homebrew/bin/ffmpeg"
    if not os.path.exists(exe):
        die("нужен ffmpeg (brew install ffmpeg)")
    return exe


def to_wav(src, dst):
    """Любой вход -> 16 кГц моно PCM, как ждут и whisper.cpp, и sherpa."""
    subprocess.run(
        [ffmpeg(), "-y", "-v", "error", "-i", src,
         "-ar", "16000", "-ac", "1", "-c:a", "pcm_s16le", dst],
        check=True,
    )
    return dst


def duration(path):
    exe = shutil.which("ffprobe") or "/opt/homebrew/bin/ffprobe"
    out = subprocess.run(
        [exe, "-v", "error", "-show_entries", "format=duration",
         "-of", "default=nw=1:nk=1", path],
        capture_output=True, text=True, check=True,
    )
    try:
        seconds = float(out.stdout.strip())
    except ValueError:
        die(f"Cannot determine audio duration; the file may be empty or invalid: {path}")
    if not math.isfinite(seconds) or seconds <= 0:
        die(f"Empty or invalid audio: {path}")
    return seconds


def concat_with_gaps(items, dest):
    """Склеить wav-куски перезахода. items: [(path, пауза_перед_ним_сек), ...]."""
    items = [(p, g) for p, g in items if p and os.path.exists(p)]
    if not items:
        return None
    if len(items) == 1:
        src = os.path.abspath(items[0][0])
        dst = os.path.abspath(dest)
        if src != dst:
            shutil.copy2(src, dest)
        return dest
    tmp = tempfile.mkdtemp(prefix="mt-stitch-")
    try:
        lst = os.path.join(tmp, "list.txt")
        with open(lst, "w") as f:
            for i, (path, gap) in enumerate(items):
                if i and gap and gap > 0.05:
                    sil = os.path.join(tmp, f"gap{i}.wav")
                    subprocess.run(
                        [ffmpeg(), "-y", "-v", "error", "-f", "lavfi",
                         "-i", "anullsrc=r=16000:cl=mono", "-t", f"{float(gap):.3f}",
                         "-c:a", "pcm_s16le", sil],
                        check=True)
                    f.write(f"file '{sil}'\n")
                f.write(f"file '{os.path.abspath(path)}'\n")
        subprocess.run(
            [ffmpeg(), "-y", "-v", "error", "-f", "concat", "-safe", "0",
             "-i", lst, "-c", "copy", dest],
            check=True)
        return dest
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def stitch_rejoin(session):
    """Если встреча писалась кусками после перезахода — склеить в *.full.wav.

    Без сегментов в session.json ничего не делает: обычная запись как была,
    me.wav/them.wav. Пауза между кусками берётся из gap_after (стена часов),
    а не из длины файлов — иначе в транскрипте пропадёт время, пока человека
    не было в звонке.
    """
    meta = {}
    path = os.path.join(session, "session.json")
    if os.path.exists(path):
        try:
            meta = json.load(open(path))
        except Exception:
            meta = {}
    segs = meta.get("segments") or []
    if len(segs) < 2:
        return None
    made = {}
    for stem in ("me", "them"):
        items = []
        for i, seg in enumerate(segs):
            name = (seg.get("files") or {}).get(stem)
            if not name:
                continue
            wav = os.path.join(session, name)
            gap = float(segs[i - 1].get("gap_after") or 0) if i else 0
            items.append((wav, gap))
        if len(items) < 2:
            continue
        dest = os.path.join(session, f"{stem}.full.wav")
        concat_with_gaps(items, dest)
        made[stem] = dest
        print(f"  склейка {stem}: {len(items)} кусков → {os.path.basename(dest)}")
    return made or None


def dictionary():
    """Словарь берётся из базы OpenWhispr, чтобы не заводить второй источник.

    Порядок строк важен: они склеиваются в initial_prompt, а whisper читает
    только последние 224 токена и сильнее опирается на хвост.
    """
    vocab = os.getenv("MT_DICTIONARY_FILE")
    if vocab:
        with open(os.path.expanduser(vocab), encoding="utf-8") as f:
            return ", ".join(line.strip() for line in f if line.strip())
    if not USE_APPDB or not os.path.exists(APPDB):
        return ""
    try:
        db = sqlite3.connect(f"file:{APPDB}?mode=ro", uri=True)
        rows = db.execute(
            "SELECT word FROM custom_dictionary WHERE deleted_at IS NULL ORDER BY id ASC"
        ).fetchall()
        db.close()
        return ", ".join(r[0] for r in rows)
    except sqlite3.Error:
        return ""


def free_port():
    import socket
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class WhisperServer:
    """Поднимает whisper-server на свободном порту и глушит его на выходе."""

    def __init__(self, model, language, port=None, threads=8):
        path = os.path.join(MODELS, model)
        if not os.path.exists(path):
            die(f"нет модели {path} — скачай её в OpenWhispr (Settings -> Speech to Text)")
        # Порт берём у ядра, а не из константы: фиксированный номер рано или
        # поздно совпадает с чужим сервисом, и запрос молча уходит не туда —
        # на 8791 уже сидел чужой node и отвечал 404.
        self.port = port or free_port()
        # Вывод сервера держим в файле, а не в /dev/null: когда он падает на
        # старте, это единственное место, где написана причина.
        self.log = tempfile.NamedTemporaryFile(
            prefix="whisper-server-", suffix=".log", delete=False, mode="w+"
        )
        self.proc = subprocess.Popen(
            [WHISPER,
             "--model", path,
             "--host", "127.0.0.1", "--port", str(self.port),
             "--threads", str(threads),
             "--language", language,
             # см. шапку файла: без временных меток теряется середина записи
             "--split-on-word",
             "--suppress-nst",
             # Главное лекарство от зацикливания. По умолчанию max-context = -1:
             # whisper тащит распознанный текст как контекст из окна в окно через
             # всю запись. На часовой дорожке контекст рано или поздно схлопывается
             # в одну фразу, и дальше модель повторяет её до конца файла — 27.08
             # так было потеряно 20 минут второго созвона подряд (1120 копий одной
             # строки). Ноль означает «каждое окно с чистого листа»: связность
             # внутри окна остаётся, накопление мусора между окнами исчезает.
             "--max-context", "0",
             # Без этого словарь живёт только в первом 30-секундном окне:
             # max-context 0 обнуляет контекст между окнами, и initial_prompt
             # теряется. carry тащит словарь в каждое окно.
             "--carry-initial-prompt",
             "--vad", "--vad-model", VAD_MODEL,
             "--vad-threshold", VAD_THRESHOLD,
             "--vad-min-speech-duration-ms", "250",
             "--vad-min-silence-duration-ms", "200",
             "--vad-speech-pad-ms", "100",
             "--vad-samples-overlap", "0.5"],
            stdout=self.log, stderr=subprocess.STDOUT,
        )

    def _tail(self, n=8):
        try:
            self.log.flush()
            lines = open(self.log.name).read().strip().splitlines()
            return "\n  ".join(lines[-n:])
        except Exception:
            return "(лог недоступен)"

    def wait_ready(self, timeout=180):
        deadline = time.time() + timeout
        while time.time() < deadline:
            if self.proc.poll() is not None:
                die(f"whisper-server умер на старте:\n  {self._tail()}")
            try:
                urllib.request.urlopen(f"http://127.0.0.1:{self.port}/", timeout=2)
                return
            except urllib.error.HTTPError:
                return
            except Exception:
                time.sleep(1)
        die("whisper-server не поднялся")

    def transcribe(self, wav, language, prompt):
        boundary = "----owmt"
        parts = []

        def field(name, value):
            parts.append(
                f"--{boundary}\r\nContent-Disposition: form-data; name=\"{name}\"\r\n\r\n{value}\r\n"
                .encode()
            )

        field("temperature", "0.0")
        field("response_format", "verbose_json")
        field("language", language)
        if prompt:
            field("prompt", prompt)
        head = (
            f"--{boundary}\r\nContent-Disposition: form-data; name=\"file\"; "
            f"filename=\"audio.wav\"\r\nContent-Type: audio/wav\r\n\r\n"
        ).encode()
        body = b"".join(parts) + head + open(wav, "rb").read() + \
            f"\r\n--{boundary}--\r\n".encode()
        req = urllib.request.Request(
            f"http://127.0.0.1:{self.port}/inference", data=body,
            headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
        )
        with urllib.request.urlopen(req, timeout=7200) as r:
            return json.load(r)

    def close(self):
        try:
            self.proc.send_signal(signal.SIGTERM)
            self.proc.wait(timeout=10)
        except Exception:
            try:
                self.proc.kill()
            except Exception:
                pass


def diarize(wav, speakers):
    """Возвращает [(start, end, speaker)] или [] если разметка не удалась."""
    if not os.access(DIARIZE, os.X_OK) or not os.path.exists(SEG_MODEL) or not os.path.exists(EMB_MODEL):
        return []
    cmd = [DIARIZE,
           f"--segmentation.pyannote-model={SEG_MODEL}",
           f"--embedding.model={EMB_MODEL}",
           "--segmentation.num-threads=4",
           "--embedding.num-threads=4"]
    if speakers and speakers > 0:
        cmd.append(f"--clustering.num-clusters={speakers}")
    else:
        cmd.append("--clustering.cluster-threshold=0.65")
    cmd.append(wav)
    try:
        out = subprocess.run(cmd, capture_output=True, text=True, timeout=7200)
    except subprocess.TimeoutExpired:
        return []
    segs = []
    for line in (out.stdout + out.stderr).splitlines():
        m = re.search(
            r"([\d.]+)\s*--\s*([\d.]+)\s*speaker_?(\d+)", line
        )
        if m:
            segs.append((float(m.group(1)), float(m.group(2)), f"Говорящий {int(m.group(3)) + 1}"))
    return sorted(segs)


def speaker_at(segs, start, end):
    """Кто говорит в отрезке: тот, чьё перекрытие с ним больше."""
    best, best_ov = None, 0.0
    for s, e, who in segs:
        ov = min(end, e) - max(start, s)
        if ov > best_ov:
            best, best_ov = who, ov
    return best


def live_share(path, floor_db=-45.0):
    """Доля секунд, где в дорожке есть звук. Нужна, чтобы поймать отвалившийся
    системный tap: он отдаёт ровные нули, и это НЕ видно ни по размеру файла,
    ни по логу, ни по ошибкам — только по содержимому."""
    try:
        w = wave.open(path, "rb")
    except Exception:
        return None
    try:
        sr, n, ch = w.getframerate(), w.getnframes(), w.getnchannels()
        if not sr or not n:
            return None
        step = sr * ch
        live = total = 0
        while True:
            raw = w.readframes(sr)
            if not raw:
                break
            a = array.array("h")
            a.frombytes(raw[:len(raw) // 2 * 2])
            if not a:
                break
            total += 1
            peak = max(max(a), -min(a))
            if peak and 20 * math.log10(peak / 32768) > floor_db:
                live += 1
        return live / total if total else None
    finally:
        w.close()


def wav_tail_live(path, seconds=15, floor_db=-45.0):
    """Есть ли речь в хвосте файла. Нужна сторожу: человек замьютился,
    а собеседник говорит — запись нельзя останавливать."""
    try:
        w = wave.open(path, "rb")
    except Exception:
        return False
    try:
        sr, n, ch, sw = w.getframerate(), w.getnframes(), w.getnchannels(), w.getsampwidth()
        if not sr or not n or sw != 2:
            return False
        take = min(n, int(sr * seconds))
        w.setpos(n - take)
        raw = w.readframes(take)
        a = array.array("h")
        a.frombytes(raw[:len(raw) // 2 * 2])
        if not a:
            return False
        # Смотрим посекундно: одна громкая щелчок не считается речью.
        live = 0
        step = sr * ch
        for i in range(0, len(a), step):
            chunk = a[i:i + step]
            if not chunk:
                continue
            peak = max(max(chunk), -min(chunk))
            if peak and 20 * math.log10(peak / 32768) > floor_db:
                live += 1
        return live >= 2
    except Exception:
        return False
    finally:
        w.close()


def health_report(tracks, wall, lines):
    """Три числа, по которым видно, что запись цела. Все четыре поломки 27.08
    были молчаливыми: процессы живы, файлы растут, в логе чисто. Поэтому итог
    каждой расшифровки теперь сам говорит, чему верить."""
    rows, alarms = [], []
    for path, who, off, k in tracks:
        d = duration(path)
        want = wall - off
        lost = 100 * (1 - d / want) if want > 0 else 0.0
        share = live_share(path)
        row = f"{who}: {d/60:.1f} мин из {want/60:.1f}"
        if abs(lost) >= 2:
            row += f" (потеряно {lost:.0f}%)"
        if share is not None:
            row += f", звук в {100*share:.0f}% секунд"
        rows.append(row)
        if lost >= 5:
            alarms.append(f"дорожка «{who}» короче встречи на {lost:.0f}% — "
                          f"проверь ключи записи в record.py")
        if share is not None and share < 0.15:
            alarms.append(f"в дорожке «{who}» звук лишь в {100*share:.0f}% секунд — "
                          f"похоже, источник отвалился (наушники? смена выхода?)")
    # Считаем не любые повторы, а те, что бывают только у петли. Фраза,
    # встретившаяся ДВАЖДЫ, — это обычно эхо из динамиков (одна и та же реплика
    # с двух дорожек) или живой повтор человека; петля же выдаёт одну строку
    # сотнями. Порог «трижды и больше» разводит эти два случая начисто.
    keys = [" ".join(_norm_words(r[3])) for r in lines if r[3].strip()]
    seen = {}
    for k in keys:
        seen[k] = seen.get(k, 0) + 1
    looped = sum(1 for k in keys if seen[k] >= 3)
    rep = 100 * looped / len(keys) if keys else 0.0
    rows.append(f"строк из повторов: {rep:.1f}%")
    if rep > 10:
        alarms.append(f"{rep:.0f}% строк — повтор одного и того же: модель "
                      f"зацикливалась, расшифровке верить нельзя")
    return rows, alarms


def collapse_loops(lines, limit=2, max_period=4):
    """Схлопывает зацикливание whisper: повторяющийся цикл из 1-4 реплик.

    Страховка на случай, если модель всё-таки уйдёт в петлю (её основную
    причину снимает --max-context 0). Период больше единицы обязателен: 27.08
    в одном длинном разговоре петля состояла из двух повторяющихся строк, и фильтр по одинаковым соседям
    поймал бы 8% вместо 92%. Оставляем две копии цикла — человек может дважды
    повторить фразу, но не двести раз, — и режем всё, что дальше.
    """
    keys = [" ".join(_norm_words(r[3])) for r in lines]
    n = len(lines)
    drop = [False] * n
    i = 0
    while i < n:
        found = None
        for period in range(1, max_period + 1):
            if i + 2 * period > n:
                continue
            cycle = keys[i:i + period]
            if not all(cycle) or keys[i + period:i + 2 * period] != cycle:
                continue
            j = i + period
            while j + period <= n and keys[j:j + period] == cycle:
                j += period
            if found is None or j - i > found[1] - found[0]:
                found = (i, j, period)
        if found:
            s0, e0, period = found
            for k in range(s0 + period * limit, e0):
                drop[k] = True
            i = e0
        else:
            i += 1
    return [r for r, d in zip(lines, drop) if not d], sum(drop)


def ask_bridge(model, system, user, timeout=1800):
    # Legacy explicit notes mode uses the same safe transport as new profiles.
    has_key=bool(os.getenv("MT_NOTES_API_KEY"))
    p=providers.Profile("legacy-notes","openai-chat",BRIDGE,model,
                        auth="bearer" if has_key else "none",
                        key_env="MT_NOTES_API_KEY" if has_key else None,timeout=timeout)
    return providers.chat(p,system,user,authorized=True)


def title_from_context(plain, current, model, ask=None):
    """Если календарь и окно не дали темы — короткое имя из расшифровки."""
    if not looks_generic_title(current):
        return current
    sample = (plain or "").strip()[:4000]
    if len(sample) < 80:
        return current or "созвон"
    system = (
        "Придумай короткое название рабочей встречи по расшифровке. "
        "4–12 слов, язык разговора. Без кавычек, без даты, без префикса "
        "«Расшифровка». Только название одной строкой."
    )
    try:
        got = ((ask or ask_bridge)(model, system, sample, timeout=120) or "").strip()
    except Exception:
        return current or "созвон"
    got = got.splitlines()[0].strip().strip("«»\"'")
    got = re.sub(r"^#+\s*", "", got)
    if not got or len(got) > 120 or looks_generic_title(got):
        return current or "созвон"
    return got


def publish_openwhispr(title, source, secs, lines, protocol):
    """Кладёт расшифровку в OpenWhispr, чтобы её можно было открыть и спросить.

    Запись делает сторож, не OpenWhispr. Без этой публикации в приложении
    видны только его собственные (худшие) заметки, и сверка настройки
    невозможна. Повторный прогон той же папки обновляет заметку, не плодит.
    """
    import uuid
    if not os.path.exists(APPDB):
        print("  OpenWhispr: нет базы, пропускаю публикацию")
        return
    segs = []
    for start, _end, who, text in lines:
        text = (text or "").strip()
        if not text:
            continue
        if is_local_speaker(who):
            source_tag, speaker = "mic", "you"
        else:
            source_tag, speaker = "system", "speaker_0"
        item = {
            "text": text,
            "source": source_tag,
            "timestamp": float(start) if start is not None else 0.0,
            "speaker": speaker,
            "speakerIsPlaceholder": False,
            "speakerStatus": "confirmed",
            "speakerLocked": False,
        }
        if who:
            item["speakerName"] = who
        segs.append(item)
    if not segs:
        return
    now = time.strftime("%Y-%m-%d %H:%M:%S")
    body = "\n".join(
        (f"{who}: {text}" if who else text) for _, _, who, text in lines
    )
    try:
        db = sqlite3.connect(APPDB, timeout=10)
        db.execute("PRAGMA busy_timeout=8000")
        folder = db.execute(
            "SELECT id FROM folders WHERE name = 'Meetings' AND deleted_at IS NULL"
        ).fetchone()
        folder_id = folder[0] if folder else None
        row = db.execute(
            "SELECT id FROM notes WHERE source_file = ? AND deleted_at IS NULL",
            (source,),
        ).fetchone()
        payload = {
            "title": title[:180],
            "content": body,
            "note_type": "meeting",
            "source_file": source,
            "audio_duration_seconds": secs,
            "updated_at": now,
            "enhanced_content": protocol,
            "folder_id": folder_id,
            "transcript": json.dumps(segs, ensure_ascii=False),
            "diarization_enabled": 1,
            "sync_status": "pending",
        }
        if row:
            db.execute(
                """UPDATE notes SET title=:title, content=:content, note_type=:note_type,
                   source_file=:source_file, audio_duration_seconds=:audio_duration_seconds,
                   updated_at=:updated_at, enhanced_content=:enhanced_content,
                   folder_id=:folder_id, transcript=:transcript,
                   diarization_enabled=:diarization_enabled, sync_status=:sync_status
                   WHERE id = :id""",
                {**payload, "id": row[0]},
            )
            print(f"  OpenWhispr: обновил заметку id={row[0]}")
        else:
            db.execute(
                """INSERT INTO notes (
                     title, content, note_type, source_file, audio_duration_seconds,
                     created_at, updated_at, enhanced_content, folder_id, transcript,
                     diarization_enabled, client_note_id, sync_status, is_shared
                   ) VALUES (
                     :title, :content, :note_type, :source_file, :audio_duration_seconds,
                     :created_at, :updated_at, :enhanced_content, :folder_id, :transcript,
                     :diarization_enabled, :client_note_id, :sync_status, 0
                   )""",
                {
                    **payload,
                    "created_at": now,
                    "client_note_id": str(uuid.uuid4()),
                },
            )
            print(f"  OpenWhispr: новая заметка «{title[:60]}»")
        db.commit()
        db.close()
    except sqlite3.Error as e:
        print(f"  OpenWhispr: не опубликовал ({e})", file=sys.stderr)


def note_prompt(name):
    """Промпт заметки берётся из OpenWhispr, чтобы правка в приложении
    меняла поведение и здесь."""
    if not USE_APPDB:
        return "Create factual structured meeting notes in the language of the conversation. Distinguish decisions, action items, owners, and open questions. Do not invent facts."
    try:
        db = sqlite3.connect(f"file:{APPDB}?mode=ro", uri=True)
        row = db.execute(
            "SELECT prompt FROM actions WHERE name = ?", (name,)
        ).fetchone()
        db.close()
        if row:
            return row[0]
    except sqlite3.Error:
        pass
    return "Составь по расшифровке структурированный протокол встречи на русском."


def main():
    try:
        return _main()
    except providers.ProviderError as exc:
        print(f"Provider operation failed: {exc}. Original audio preserved.",file=sys.stderr)
        return 1


def _main():
    global USE_APPDB
    os.umask(0o077)
    ap = argparse.ArgumentParser(
        description="Локальная расшифровка встречи: транскрипт + протокол."
    )
    ap.add_argument("audio", nargs="?",
                    help="файл записи (любой формат, который читает ffmpeg)")
    ap.add_argument("--session", default=None,
                    help="папка записи от record.py: me.wav + them.wav двумя треками")
    ap.add_argument("-o", "--out-dir", default=None,
                    help="куда класть результат (по умолчанию рядом с записью)")
    ap.add_argument("-l", "--language", default="ru",
                    help="язык записи; 'auto' только если язык заранее неизвестен")
    ap.add_argument("-m", "--model", default="ggml-large-v3.bin",
                    help="ggml-large-v3.bin (точнее) или ggml-large-v3-turbo.bin (быстрее)")
    ap.add_argument("-s", "--speakers", type=int, default=0,
                    metavar="N",
                    help="сколько людей в звонке всего. 0 (дефолт сессии) — "
                         "один удалённый голос. N>1 задаёт число кластеров "
                         "на удалённом треке как N-1")
    ap.add_argument("--no-diarize", action="store_true", help="без разметки говорящих")
    ap.add_argument("--keep-echo", action="store_true",
                    help="не убирать из моего трека реплики, пойманные микрофоном с колонок")
    ap.add_argument("--no-notes", action="store_true", help="только транскрипт, без протокола")
    ap.add_argument("--reprocess", action="store_true",
                    help="пересобрать .transcript.md без whisper: имена, склейка, утечка, ремонт")
    ap.add_argument("--no-repair", action="store_true",
                    help="не чинить ASR словарём после расшифровки")
    ap.add_argument("--action", default="Протокол встречи (RU)",
                    help="какое действие OpenWhispr взять как промпт заметки")
    ap.add_argument("--notes", action="store_true", help="Opt in to sending the transcript to the configured LLM endpoint")
    ap.add_argument("--notes-model", default=os.getenv("MT_NOTES_MODEL"))
    ap.add_argument("--llm-repair", action="store_true", help="Opt in to LLM-based text correction (requires --notes)")
    ap.add_argument("--use-openwhispr-dictionary", action="store_true", help="Read vocabulary and note prompt from the OpenWhispr database")
    ap.add_argument("--publish-openwhispr", action="store_true", help="Write result to OpenWhispr database (may sync via that app)")
    providers.add_arguments(ap)
    args = ap.parse_args()
    stt, notes_provider = providers.selected(args)
    if stt and args.reprocess:
        ap.error("--reprocess does not decode audio; omit --stt-provider")
    if notes_provider and args.no_notes:
        ap.error("--notes-provider conflicts with --no-notes")
    if notes_provider:
        args.notes = True
        args.notes_model = notes_provider.model
    notes_key = providers.resolve_key(notes_provider) if notes_provider else None
    def ask_notes(model, system, user, timeout=1800):
        if notes_provider:
            return providers.chat(notes_provider,system,user,authorized=True,key=notes_key)
        return ask_bridge(model,system,user,timeout)
    engine_name = f"API {stt.name} ({stt.model})" if stt else args.model
    def engine():
        return providers.APISTT(stt,authorized=True) if stt else WhisperServer(args.model,args.language)
    USE_APPDB = args.use_openwhispr_dictionary
    args.no_notes = args.no_notes or not args.notes
    if not args.no_notes and not args.notes_model:
        ap.error("--notes requires --notes-model or MT_NOTES_MODEL")
    if args.llm_repair and args.no_notes:
        ap.error("--llm-repair requires --notes")
    if args.audio and args.session:
        ap.error("Choose either an audio file or --session")
    if args.reprocess and not args.session:
        ap.error("--reprocess requires --session")

    if not args.audio and not args.session:
        die("нужен файл записи или --session <папка>")

    dropped = 0
    health_rows, health_alarms = [], []

    def collect(res, speakers, label):
        """Сегменты whisper -> (начало, конец, кто, текст), без выдумок."""
        nonlocal dropped
        out = []
        for s in res.get("segments") or []:
            text = (s.get("text") or "").strip()
            if not text:
                continue
            if is_hallucination(text):
                dropped += 1
                continue
            start, end = s.get("start"), s.get("end")
            if isinstance(start, str) or start is None:
                out.append((None, None, label, text))
                continue
            who = label or (
                speaker_at(speakers, float(start), float(end)) if speakers else None
            )
            out.append((float(start), float(end), who, text))
        if not out:
            whole = (res.get("text") or "").strip()
            if whole:
                out = [(None, None, label, whole)]
        return out

    if args.session:
        # Треки писались одновременно с нуля, поэтому их тайм-коды сравнимы
        # напрямую: достаточно расшифровать каждый и слить по времени. Гадать,
        # кто говорит, не нужно — это задано источником звука.
        session = os.path.abspath(args.session)
        if not os.path.isdir(session):
            die(f"нет папки {session}")
        # Дорожки стартуют не одновременно: ffmpeg открывает микрофон через
        # avfoundation с задержкой, системный tap отдаёт первый чанк сразу.
        # record.py/watch.py замеряют разбежку по появлению первых данных в
        # файлах и кладут её в session.json; без этой поправки реплики уезжают
        # относительно друг друга и склейка врёт, кто говорил раньше.
        offsets = {}
        meta = {}
        meta_path = os.path.join(session, "session.json")
        if os.path.exists(meta_path):
            try:
                meta = json.load(open(meta_path))
                offsets = meta.get("offsets") or {}
            except Exception:
                meta, offsets = {}, {}
        stitched = {} if args.reprocess else (stitch_rejoin(session) or {})

        def _track(stem):
            if stitched.get(stem):
                return stitched[stem]
            full = os.path.join(session, f"{stem}.full.wav")
            if args.reprocess and os.path.exists(full):
                return full
            wav = os.path.join(session, f"{stem}.wav")
            if os.path.exists(wav):
                return wav
            # Сессия уже сжата compress.py: склейка перезахода полнее одного куска.
            for name in (f"{stem}.full.m4a", f"{stem}.m4a"):
                if os.path.exists(os.path.join(session, name)):
                    return os.path.join(session, name)
            return wav

        tracks = [(_track("me"),
                   LOCAL_LABEL, float(offsets.get("me", 0) or 0)),
                  (_track("them"),
                   "Собеседник", float(offsets.get("them", 0) or 0))]
        usable = []
        lengths = {}
        for track in tracks:
            path = track[0]
            if not os.path.isfile(path):
                continue
            try:
                lengths[path] = duration(path)
            except (SystemExit, OSError, subprocess.CalledProcessError, ValueError):
                print(f"  Skipping empty or unreadable track: {path}", file=sys.stderr)
                continue
            usable.append(track)
        tracks = usable
        if not tracks:
            die(f"в {session} нет ни me.wav, ни them.wav")
        if any(t[2] for t in tracks):
            print("  поправка на рассинхрон треков: " +
                  ", ".join(f"{w} +{o:.1f}с" for _, w, o in tracks if o))
        # Одной сдвижки на старте мало: микрофон через avfoundation теряет сэмплы
        # равномерно по ходу записи, и файл выходит КОРОЧЕ реального времени —
        # 27.08 на 59,5-минутном созвоне me.wav оказался 53,0 мин (-11%), на
        # 85,6-минутном — 73,5 мин (-14%). Системный tap считает сэмплы точно,
        # поэтому реальную длину берём по самой длинной дорожке, а короткую
        # растягиваем по времени. Без этого реплики расходятся пропорционально:
        # 33 секунды на пятой минуте, шесть с половиной минут к концу часа —
        # и склейка врёт, кто и когда говорил, а поиск эха перестаёт находить
        # дубли (окно в 5 секунд против расхождения в минуты).
        spans = [(o + lengths[p]) for p, _w, o in tracks]
        wall = max(spans)
        scaled = []
        for (path, who, off), span in zip(tracks, spans):
            d = lengths[path]
            k = (wall - off) / d if d > 0 else 1.0
            # >1.5 — это не дрейф, а оборвавшаяся дорожка: тянуть её нельзя,
            # иначе речь размажется по времени, которого в ней нет.
            if k > 1.5:
                print(f"  ! {who}: дорожка короче записи в {k:.2f} раза — "
                      f"похоже, запись оборвалась, растягивать не буду")
                k = 1.0
            elif abs(k - 1.0) > 0.02:
                print(f"  поправка на дрейф {who}: файл {d/60:.1f} мин против "
                      f"{(wall-off)/60:.1f} мин реального времени, растягиваю в {k:.3f}")
            else:
                k = 1.0
            scaled.append((path, who, off, k))
        tracks = scaled
        out_dir = args.out_dir or session
        stem = os.path.basename(session.rstrip("/"))
        ow_title = stem
        dic = dictionary()
        print(f"словарь: {len(dic.split(', ')) if dic else 0} слов")
        secs = wall
        print(f"запись: {secs/60:.1f} мин, треков: {len(tracks)}")

        meta_title = meta.get("title") or ""
        attendees = meta.get("attendees")
        ow_title = meta_title or stem
        if is_generic_meeting_title(ow_title):
            ow_title = stem
        # Автозаголовок Zoom не имя. Имя — из attendees, живого заголовка или
        # позже из самой расшифровки.
        who_remote = counterpart_name(meta_title, attendees) or "Собеседник"
        who_remote = sanitize_speaker(who_remote, fallback="Собеседник")
        if who_remote != "Собеседник":
            print(f"  собеседник: {who_remote}")
            tracks = [(pth, who_remote if w == "Собеседник" else w, off, k)
                      for pth, w, off, k in tracks]
        # Эмбеддинг campplus на русской речи без num-clusters плодит третьего.
        # Default --session (без -s) всегда просит явный счётчик, обычно 1.
        remote_n = session_diarize_clusters(args.speakers, attendees)
        remote_segs = []
        them_path = _track("them")
        if not args.reprocess and session_should_diarize_remote(args.speakers, args.no_diarize) and them_path in lengths:
            share = live_share(them_path)
            if share is not None and share < 0.15:
                print(f"  голоса не развожу: в них звук лишь в {100*share:.0f}% "
                      f"секунд, размечать нечего")
            else:
                print(f"  развожу удалённых по голосам ({remote_n})…")
                with tempfile.TemporaryDirectory() as dtmp:
                    remote_segs = diarize(
                        to_wav(them_path, os.path.join(dtmp, "d.wav")), remote_n)
                if remote_n <= 1:
                    remote_segs = [(a, b, who_remote) for a, b, _w in remote_segs]
                else:
                    remote_segs = [(a, b, w.replace("Говорящий", "Собеседник"))
                                   for a, b, w in remote_segs]
                nvoices = len({s[2] for s in remote_segs}) if remote_segs else 0
                print(f"  sherpa: {len(remote_segs)} отрезков, {nvoices} меток")
                if not remote_segs:
                    print("  разметка не удалась, оставляю одну метку")

        existing_tr = os.path.join(session, f"{stem}.transcript.md")
        if args.reprocess:
            src_tr = existing_tr
            if not os.path.exists(src_tr):
                cands = [f for f in os.listdir(session) if f.endswith(".transcript.md")]
                src_tr = os.path.join(session, cands[0]) if cands else ""
            if not src_tr or not os.path.exists(src_tr):
                die(f"--reprocess: нет .transcript.md в {session}")
            print(f"пересобираю без whisper: {os.path.basename(src_tr)}")
            lines = parse_transcript_md(open(src_tr).read())
            attribution = "точно, по источнику звука (отдельные треки)"
            source_label = session
        else:
            print(f"расшифровываю ({engine_name}, язык={args.language})…")
            srv = engine()
            lines = []
            source_tracks = []
            try:
                srv.wait_ready()
                with tempfile.TemporaryDirectory() as tmp:
                    for path, who, shift, k in tracks:
                        safe = re.sub(r"[^\w]+", "_", who)[:40] or "track"
                        norm = to_wav(path, os.path.join(tmp, f"{safe}.wav"))
                        t0 = time.time()
                        res = srv.transcribe(norm, args.language, dic)
                        if (not is_local_speaker(who)) and remote_segs:
                            got = collect(res, remote_segs, None)
                            got = [(st, en, w or who, tx) for st, en, w, tx in got]
                        else:
                            got = collect(res, [], who)
                        # Collaborative evidence uses raw track time, without
                        # the single-device duration-stretch heuristic.
                        source_tracks.append(collab_track(
                            "mic" if os.path.basename(path).startswith("me.") else "system",
                            path, got, shift, lengths[path]))
                        got, looped = collapse_loops(got)
                        if looped:
                            print(f"  {who}: схлопнуто зацикливаний {looped} строк")
                        if shift or k != 1.0:
                            got = [(None if s is None else s * k + shift,
                                    None if e is None else e * k + shift, w, t)
                                   for s, e, w, t in got]
                        lines += got
                        print(f"  {who}: {time.time()-t0:.0f}с")
            finally:
                srv.close()
            collab_sidecar(session, source_tracks, engine_name, args.language, meta)
        lines.sort(key=lambda r: (r[0] is None, r[0] or 0))
        attribution = "точно, по источнику звука (отдельные треки)"
        source_label = session
        if len(tracks) == 2 and not args.keep_echo:
            lines, echoed = strip_leak(lines)
            if echoed:
                print(f"  убрано эхо из микрофона: {echoed} реплик")
        # Имя из расшифровки, если заголовок был комнатой Zoom.
        plain_guess = " ".join(t for *_a, t in lines)
        recovered = counterpart_name(meta_title, attendees, plain_guess)
        if recovered:
            who_remote = sanitize_speaker(recovered, fallback=who_remote)
            print(f"  собеседник (итог): {who_remote}")
        if remote_n <= 1:
            lines = apply_remote_labels(lines, who_remote)
        n_before = len(lines)
        if not stt or all(r[0] is not None for r in lines):
            lines = merge_turns(lines)
        print(f"  склейка ходов: {n_before} шардов → {len(lines)} реплик")
        if not args.no_repair:
            repaired = repair_transcript(lines, dic)
            errs = validate_repair_shape(lines, repaired)
            if errs:
                print(f"  ремонт ASR отклонён ({', '.join(errs)}), оставляю исходное")
            else:
                lines = repaired
                print("  ремонт ASR: словарь")
            if args.llm_repair:
                def _ask(system, user):
                    return ask_notes(args.notes_model, system, user, timeout=180)
                llm_out = llm_repair_transcript(lines, "" if notes_provider else dic, _ask)
                if llm_out is not lines:
                    print("  ремонт ASR: LLM")
                    lines = llm_out
        health_rows, health_alarms = health_report(tracks, wall, lines)
        for row in health_rows:
            print(f"  {row}")
        for a in health_alarms:
            print(f"  ! {a}")
    else:
        src = os.path.abspath(args.audio)
        if not os.path.exists(src):
            die(f"нет файла {src}")
        out_dir = args.out_dir or os.path.dirname(src)
        stem = re.sub(r"\.[^.]+$", "", os.path.basename(src))
        ow_title = stem

        with tempfile.TemporaryDirectory() as tmp:
            wav = to_wav(src, os.path.join(tmp, "audio.wav"))
            secs = duration(wav)
            print(f"запись: {secs/60:.1f} мин")

            dic = dictionary()
            print(f"словарь: {len(dic.split(', ')) if dic else 0} слов")

            speakers = []
            if not args.no_diarize:
                print("размечаю говорящих…")
                t0 = time.time()
                speakers = diarize(wav, args.speakers)
                print(f"  {len(speakers)} отрезков, "
                      f"{len({s[2] for s in speakers})} голосов, {time.time()-t0:.0f}с")

            print(f"расшифровываю ({engine_name}, язык={args.language})…")
            srv = engine()
            try:
                srv.wait_ready()
                t0 = time.time()
                res = srv.transcribe(wav, args.language, dic)
                took = time.time() - t0
            finally:
                srv.close()
            print(f"  готово за {took:.0f}с ({secs/max(took,0.1):.1f}x реального времени)")
            lines = collect(res, speakers, None)
            attribution = "размечены по голосу" if speakers else "не размечались"
            source_label = src

    if not args.session:
        lines, looped = collapse_loops(lines)
        if looped:
            print(f"  схлопнуто зацикливаний: {looped} строк")

    os.makedirs(out_dir, exist_ok=True)
    if dropped:
        print(f"  выброшено выдумок на тишине: {dropped}")

    if args.session:
        lines = [
            (s, e, LOCAL_LABEL if is_local_speaker(w) else sanitize_speaker(w), t)
            for s, e, w, t in lines
        ]

    body = render_turns(lines)

    tr_path = os.path.join(out_dir, f"{stem}.transcript.md")
    with open(tr_path, "w") as f:
        f.write(f"# Расшифровка: {stem}\n\n")
        f.write(f"- Источник: `{source_label}`\n")
        f.write(f"- Длительность: {secs/60:.1f} мин\n")
        f.write(f"- Модель: {engine_name}, язык {args.language}\n")
        if stt and any(r[0] is None for r in lines):
            f.write("- Warning: API did not provide complete timestamps. Untimed text is preserved; collaboration cannot align it.\n")
        f.write(f"- Говорящие: {attribution}\n")
        f.write("- ASR output; review against audio before relying on it.\n")
        if health_rows:
            f.write("\n**Сохранность записи.** " + "; ".join(health_rows) + ".\n")
        if health_alarms:
            f.write("\n> ⚠️ " + "\n> ".join(health_alarms) + "\n")
        f.write("\n---\n\n")
        f.write(body if body.endswith("\n") else body + "\n")
    print(f"транскрипт: {tr_path}")

    protocol = None
    plain = "\n".join(
        (f"{who}: {text}" if who else text) for _, _, who, text in lines
    )
    named = ow_title or stem
    if not args.no_notes:
        named = title_from_context(plain, ow_title or stem, args.notes_model, ask=ask_notes)
    if named != (ow_title or stem):
        print(f"название из контекста: {named}")
        ow_title = named
        if args.session:
            try:
                meta_path = os.path.join(os.path.abspath(args.session), "session.json")
                meta = json.load(open(meta_path)) if os.path.exists(meta_path) else {}
                meta["title"] = named
                meta["title_source"] = "context"
                json.dump(meta, open(meta_path, "w"), ensure_ascii=False, indent=2)
            except Exception:
                pass
    if not args.no_notes:
        print(f"собираю протокол ({args.notes_model})…")
        # Словарь идёт и в заметку, не только в whisper: распознанное имя может
        # уцелеть в транскрипте, но модель всё равно перепишет его на слух
        # (технический термин с неверным написанием), если не показать ей правильное написание.
        system = note_prompt(args.action)
        if dic and not notes_provider:
            # Простое «вот список правильных написаний» поднимает узнавание терминов
            # с 8 до 10 из 14; примеры того, КАК именно распознаватель их коверкает,
            # добирают до 12. Модели нужно показать форму ошибки, а не только цель.
            system += (
                "\n\nНиже термины и имена в правильном написании. Распознаватель часто "
                "отдаёт их на слух кириллицей или коверкает («гео», «клод-код», "
                "«эм си пи», «в CP», «апи», «ар-эй-джи») — приводи такие "
                "места к написанию из списка, когда по смыслу речь идёт именно о них:\n"
                + dic
            )
        try:
            protocol = ask_notes(args.notes_model, system, plain)
        except Exception as e:
            print(f"  протокол не собрался: {e}", file=sys.stderr)
            print("  (проверь, что мост жив: MT_NOTES_URL)",
                  file=sys.stderr)
        if protocol:
            np_path = os.path.join(out_dir, f"{stem}.РАЗБОР.md")
            with open(np_path, "w") as f:
                f.write(f"# Разбор: {stem}\n\n")
                f.write(f"Собрано из `{os.path.basename(tr_path)}` моделью {args.notes_model}.\n\n---\n\n")
                f.write(protocol.strip() + "\n")
            print(f"протокол: {np_path}")

    if args.publish_openwhispr:
        publish_openwhispr(ow_title or stem, source_label, secs, lines,
                           protocol.strip() if protocol else None)
    return 0 if (args.no_notes or protocol) else 1


if __name__ == "__main__":
    sys.exit(main())
