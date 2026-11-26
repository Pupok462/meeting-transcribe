#!/usr/bin/env python3
"""Сжатие записей созвонов после расшифровки: WAV → m4a (AAC, моно).

Зачем
-----
Сторож и remote.py пишут несжатый PCM (16–24 кГц моно, 2–3 МБ в минуту на
дорожку), а склейка перезахода `*.full.wav` ещё и дублирует куски. Удалять
звук после расшифровки никто не удалял: длительные записи занимают много места.

После того как транскрипт написан, звук нужен только переслушать или
перерасшифровать. Оба сценария работают с m4a: transcribe.py гонит любой
вход через ffmpeg в 16 кГц, а `--session` берёт `me/them.m4a`, если WAV нет.

Правила (чтобы не потерять запись):
- сжимается только сессия, где уже есть `*.transcript.md` и нет `.transcribing`;
- WAV моложе `min_age` не трогается — запись могла ещё дописываться;
- WAV удаляется только после того, как длительность m4a совпала с исходником;
- сессии без транскрипта (сорванные, ждущие) остаются как есть.

Вызывается сторожем (после каждой расшифровки и на старте) и remote.py.
Руками: `python3 compress.py [--dry-run] [--root DIR] [--min-age SEC]`.
"""
import argparse
import os
import shutil
import subprocess
import sys
import time

ROOT = os.path.expanduser(os.getenv("MT_RECORDINGS_DIR", "~/Recordings/meetings"))
BITRATE = "48k"          # речь моно: для whisper и на слух не хуже PCM
MIN_AGE = 600            # сек с последней записи в WAV
TOLERANCE = 1.0          # сек расхождения длительности; AAC добавляет ~0.02 с


def _bin(name):
    return shutil.which(name) or f"/opt/homebrew/bin/{name}"


def duration(path):
    out = subprocess.run(
        [_bin("ffprobe"), "-v", "error", "-show_entries", "format=duration",
         "-of", "default=nw=1:nk=1", path],
        capture_output=True, text=True, check=True)
    return float(out.stdout.strip())


def same_length(a, b):
    da, db = duration(a), duration(b)
    return abs(da - db) <= max(TOLERANCE, da * 0.002)


def eligible(session, now=None, min_age=MIN_AGE):
    """WAV-файлы сессии, которые можно сжать прямо сейчас ([] — нельзя)."""
    now = time.time() if now is None else now
    try:
        names = os.listdir(session)
    except OSError:
        return []
    if ".transcribing" in names:
        return []
    if not any(n.endswith(".transcript.md") for n in names):
        return []
    wavs = [os.path.join(session, n) for n in sorted(names) if n.endswith(".wav")]
    try:
        if wavs and now - max(os.path.getmtime(p) for p in wavs) < min_age:
            return []
    except OSError:
        return []
    return wavs


def compress_file(wav, dry_run=False):
    """WAV → m4a рядом, WAV удаляется. Возвращает освобождённые байты."""
    base = wav[:-4]
    dest = base + ".m4a"
    size = os.path.getsize(wav)
    if dry_run:
        return size
    if os.path.exists(dest):
        # m4a уже есть (сжат раньше, WAV остался) — WAV уходит только при совпадении.
        if not same_length(wav, dest):
            raise RuntimeError(f"{os.path.basename(dest)} уже есть, но другой длины")
    else:
        tmp = base + ".compressing.m4a"
        try:
            subprocess.run(
                [_bin("ffmpeg"), "-y", "-v", "error", "-i", wav, "-vn",
                 "-ac", "1", "-c:a", "aac", "-b:a", BITRATE,
                 "-movflags", "+faststart", tmp],
                check=True, capture_output=True, text=True)
            if not same_length(wav, tmp):
                raise RuntimeError("длительность m4a не совпала с WAV")
            st = os.stat(wav)
            os.utime(tmp, (st.st_atime, st.st_mtime))
            os.replace(tmp, dest)
        except Exception:
            if os.path.exists(tmp):
                os.remove(tmp)
            raise
    freed = size - os.path.getsize(dest)
    os.remove(wav)
    return max(freed, 0)


def compress_session(session, min_age=0, dry_run=False, log=print):
    """Сжать одну сессию. Возвращает (файлов, освобождено байт)."""
    n, freed = 0, 0
    for wav in eligible(session, min_age=min_age):
        try:
            freed += compress_file(wav, dry_run=dry_run)
            n += 1
        except Exception as e:
            log(f"не сжал {wav}: {e}")
    return n, freed


def sweep(root=ROOT, min_age=MIN_AGE, dry_run=False, log=print):
    """Пройти все сессии. Возвращает (сессий, файлов, освобождено байт)."""
    sessions, files, freed = 0, 0, 0
    try:
        names = sorted(os.listdir(root))
    except OSError:
        return 0, 0, 0
    for name in names:
        session = os.path.join(root, name)
        if not os.path.isdir(session):
            continue
        n, f = compress_session(session, min_age=min_age, dry_run=dry_run, log=log)
        if n:
            sessions += 1
            files += n
            freed += f
    return sessions, files, freed


def main():
    ap = argparse.ArgumentParser(description="Сжать WAV расшифрованных созвонов в m4a")
    ap.add_argument("--root", default=ROOT)
    ap.add_argument("--min-age", type=int, default=MIN_AGE)
    ap.add_argument("--dry-run", action="store_true",
                    help="только посчитать, сколько WAV подлежит сжатию")
    ap.add_argument("--apply", action="store_true", help="Convert WAV to lossy AAC and remove WAV originals")
    args = ap.parse_args()
    args.dry_run = args.dry_run or not args.apply
    s, f, b = sweep(args.root, args.min_age, args.dry_run)
    if args.dry_run:
        print(f"подлежит сжатию: {f} WAV в {s} сессиях, {b / 2**30:.1f} ГБ")
    else:
        print(f"сжато: {f} WAV в {s} сессиях, освобождено {b / 2**30:.1f} ГБ")
    return 0


if __name__ == "__main__":
    sys.exit(main())
