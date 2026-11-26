"""Имена, склейка реплик, утечка с наушников и ремонт ASR.

Чистые функции без whisper/sherpa: их импортируют и transcribe.py, и тесты.
Диаризация по голосу остаётся в transcribe.diarize — здесь только сколько
кластеров просить и как не подписать комнату Zoom как человека.
"""
from __future__ import annotations

import json
import os
import re
import unicodedata

LOCAL_LABEL = os.getenv("MT_LOCAL_SPEAKER", "Я")
ME = tuple(x.casefold().strip() for x in os.getenv("MT_SELF_ALIASES", "").split(",") if x.strip())

# Слова-не-имена: площадки, комнаты, автозаголовки Zoom/Meet.
NOT_A_NAME = {
    "google", "chrome", "helper", "meet", "meeting", "impromptu", "zoom",
    "teams", "webex", "whereby", "jitsi", "telemost", "sync", "call", "room",
    "weekly", "daily", "standup", "видео", "звонок", "созвон", "встреча",
    "телемост", "конференция", "запись", "новая",
    "workplace", "personal", "зал", "персональной",
}

# Общие названия платформ и комнат не являются именами.
BANNED_SPEAKERS = {
    "impromptu",
    "impromptu zoom meeting",
    "конференция zoom",
    "zoom meeting",
    "zoom.us",
    "zoom workplace",
}

GENERIC_TITLE_RE = re.compile(
    r"(zoom\.us|^zoom$|zoom meeting|impromptu(\s+zoom)?|"
    r"конференция\s+zoom|"
    r"google chrome.*helper|^chrome$|^safari$|^firefox$|"
    r"^созвон$|^meeting$|^meet$|"
    r"telegram|discord|slack|^teams$|^skype$|^facetime$|^whatsapp$)",
    re.I,
)

HALLUCINATIONS = [
    "продолжение следует", "спасибо за просмотр", "субтитры",
    "редактор субтитров", "корректор", "спасибо за внимание",
    "подписывайтесь на канал",
    "субтитры dimatorzok",
]

# Custom vocabulary is supplied by the user instead of hard-coded client names.
PIPELINE_TERMS = []
ASR_FIXES = []
INVENTED_BRANDS = ()
LOCAL_NAMES = {"я", "me", LOCAL_LABEL.casefold(), *ME}


def _fold(s: str) -> str:
    return (s or "").lower().replace("ё", "е").strip()


def _norm_words(text: str) -> list[str]:
    return re.sub(r"[^\w\s]", " ", _fold(text)).split()


def is_generic_meeting_title(title: str | None) -> bool:
    """Автозаголовок Zoom/Meet/созвон — не тема и не имя человека."""
    if not title or not title.strip():
        return True
    t = title.strip()
    if GENERIC_TITLE_RE.search(t):
        return True
    low = _fold(t)
    if low.startswith("конференция zoom"):
        return True
    if low.startswith("impromptu"):
        return True
    return False


def looks_generic_title(title: str | None) -> bool:
    return is_generic_meeting_title(title)


def is_banned_speaker(name: str | None) -> bool:
    if not name or not str(name).strip():
        return True
    low = _fold(name)
    if low in BANNED_SPEAKERS:
        return True
    if low.startswith("конференция zoom"):
        return True
    if "impromptu" in low:
        return True
    return False


def is_valid_person_name(name: str | None) -> bool:
    if not name or is_banned_speaker(name):
        return False
    if is_generic_meeting_title(name):
        return False
    words = re.findall(r"[A-Za-zА-Яа-яЁё]+", name)
    if not words:
        return False
    low = [w.lower() for w in words]
    if any(w in NOT_A_NAME for w in low):
        return False
    if all(any(m in w.lower() for m in ME) for w in words):
        return False
    return True


def parse_attendees(raw) -> list[dict]:
    if not raw:
        return []
    if isinstance(raw, list):
        people = raw
    elif isinstance(raw, str):
        try:
            people = json.loads(raw)
        except Exception:
            return []
    else:
        return []
    out = []
    for p in people or []:
        if isinstance(p, str):
            label = p.strip()
            if label:
                out.append({"displayName": label, "email": ""})
            continue
        if not isinstance(p, dict):
            continue
        if p.get("self"):
            continue
        out.append({
            "displayName": (p.get("displayName") or p.get("name") or "").strip(),
            "email": (p.get("email") or "").strip(),
        })
    return out


def _name_from_label(label: str) -> str | None:
    label = (label or "").strip()
    if not label:
        return None
    if "@" in label and " " not in label:
        return None
    if is_banned_speaker(label) or not is_valid_person_name(label):
        return None
    low = label.lower()
    if any(m in low for m in ME):
        return None
    return label


def names_from_attendees(attendees) -> list[str]:
    names = []
    for p in parse_attendees(attendees):
        for cand in (p.get("displayName"),):
            got = _name_from_label(cand or "")
            if got and got not in names:
                names.append(got)
    return names


def remote_name(title: str | None) -> str | None:
    """Имя собеседника из названия встречи из календаря.

    Uses self aliases if configured. Generic call titles are not person names.
    """
    if not title or is_generic_meeting_title(title):
        return None
    found = []
    for chunk in re.split(r"[()\[\],;/|]|\band\b|\bи\b", title):
        m = re.search(r"\b([A-ZА-ЯЁ][a-zа-яё]+)\s+([A-ZА-ЯЁ][a-zа-яё]+)\b", chunk)
        if not m:
            continue
        name = f"{m.group(1)} {m.group(2)}"
        if not is_valid_person_name(name):
            continue
        low = name.lower()
        if any(w in low for w in ME):
            continue
        if name not in found:
            found.append(name)
    return found[0] if len(found) == 1 else None


def counterpart_name(title=None, attendees=None, transcript_text=None) -> str | None:
    """Человеческое имя удалённого, никогда — название комнаты Zoom.

    Порядок: attendees → разбор заголовка. Не угадываем имя из произнесённого текста.
    """
    for n in names_from_attendees(attendees):
        if is_valid_person_name(n):
            return n
    got = remote_name(title)
    if got:
        return got
    return None


def sanitize_speaker(who: str | None, fallback: str = "Собеседник") -> str:
    if who and who.strip() and not is_banned_speaker(who) and not is_generic_meeting_title(who):
        if _fold(who) in LOCAL_NAMES or who.strip() == LOCAL_LABEL:
            return LOCAL_LABEL
        return who.strip()
    if who and _fold(who) in LOCAL_NAMES:
        return LOCAL_LABEL
    return fallback


def is_local_speaker(who: str | None) -> bool:
    if not who:
        return False
    low = _fold(who)
    return low in LOCAL_NAMES


def session_diarize_clusters(speakers_cli: int = 0, attendees=None) -> int:
    """Сколько удалённых голосов просить у sherpa. Default --session → 1."""
    if speakers_cli and int(speakers_cli) > 0:
        return max(1, int(speakers_cli) - 1)
    names = names_from_attendees(attendees)
    if names:
        return max(1, len(names))
    return 1


def session_should_diarize_remote(speakers_cli: int = 0, no_diarize: bool = False) -> bool:
    """Default argv сторожа (--session без -s) включает разметку удалённого трека."""
    if no_diarize:
        return False
    return True


def attendee_count(attendees) -> int | None:
    n = len(names_from_attendees(attendees))
    return n if n else None


def merge_turns(lines, max_gap: float | None = None):
    """Склеить подряд идущие реплики одного человека в один ход.

    Первая метка времени хода сохраняется. Смена говорящего — граница хода.
    max_gap не режет по умолчанию: критерий — ходы, а не окна whisper.
    """
    if not lines:
        return []
    merged = []
    cur_s, cur_e, cur_who, parts = None, None, None, []

    def flush():
        if not parts:
            return
        text = " ".join(p for p in parts if p).strip()
        text = re.sub(r" {2,}", " ", text)
        merged.append((cur_s, cur_e, cur_who, text))

    for row in lines:
        start, end, who, text = row[0], row[1], row[2], row[3]
        text = (text or "").strip()
        if not text:
            continue
        same = who == cur_who and parts
        if same and max_gap is not None and cur_e is not None and start is not None:
            if float(start) - float(cur_e) > max_gap:
                same = False
        if not parts:
            cur_s, cur_e, cur_who, parts = start, end, who, [text]
            continue
        if same:
            parts.append(text)
            if end is not None:
                cur_e = end
            continue
        flush()
        cur_s, cur_e, cur_who, parts = start, end, who, [text]
    flush()
    return merged


def leak_score(local_words: list[str], remote_words: list[str]) -> float:
    """Доля слов локальной реплики, которые уже есть у удалённого рядом по времени."""
    if not local_words:
        return 0.0
    inter = len(set(local_words) & set(remote_words))
    return inter / max(len(set(local_words)), 1)


def strip_leak(lines, window: float = 10.0, similarity: float = 0.5):
    """Убрать с дорожки локального микрофона чужие слова, утекающие через наушники.

    Источник правды для чужого голоса — удалённый трек. Локальная-только
    реплика остаётся локальной. Возвращает (kept, removed_count).
    """
    remote = [
        (s, _norm_words(t))
        for s, _e, who, t in lines
        if who and not is_local_speaker(who) and s is not None
    ]
    if not remote:
        return list(lines), 0
    kept, removed = [], 0
    for row in lines:
        start, _end, who, text = row[0], row[1], row[2], row[3]
        if not is_local_speaker(who) or start is None:
            kept.append(row)
            continue
        mine = _norm_words(text)
        if not mine:
            kept.append(row)
            continue
        echo = False
        for s, theirs in remote:
            if abs(s - start) > window or not theirs:
                continue
            score = leak_score(mine, theirs)
            if score >= similarity:
                echo = True
                break
            if len(mine) <= 2 and set(mine) <= set(theirs):
                echo = True
                break
        if echo:
            removed += 1
        else:
            kept.append(row)
    return kept, removed


def drop_echo(lines, window: float = 10.0, similarity: float = 0.5):
    """Совместимое имя: то же, что strip_leak."""
    return strip_leak(lines, window=window, similarity=similarity)


def is_hallucination(text: str) -> bool:
    t = (text or "").strip().lower().strip(".!… ")
    t = unicodedata.normalize("NFKC", t)
    if not t:
        return True
    if "dimatorzok" in t:
        return True
    return any(
        t == h or (t.startswith(h) and len(t) < len(h) + 12)
        for h in HALLUCINATIONS
    )


def apply_asr_fixes(text: str) -> str:
    out = text
    for rx, repl in ASR_FIXES:
        out = rx.sub(repl, out)
    out = re.sub(r" {2,}", " ", out).strip(" ,;.")
    return out


def _close_to_term(token: str, terms: list[str]) -> str | None:
    """Совпадение токена с термином словаря.

    Точное — всегда. Префикс — только как окончание (1–3 буквы), не как
    короткий корень внутри длинного термина: иначе «мастер» становится
    «мастермайнд», а «вебмастер»/Search Console ломаются.
    """
    core = re.sub(r"[\s\-]+", "", _fold(token))
    if len(core) < 5:
        return None
    if core in INVENTED_BRANDS:
        return ""
    for term in terms:
        ft = re.sub(r"[\s\-]+", "", _fold(term))
        if not ft or ft in INVENTED_BRANDS:
            continue
        if core == ft:
            return term
        if ft.startswith(core) or core.startswith(ft):
            shorter, longer = (core, ft) if len(core) <= len(ft) else (ft, core)
            extra = longer[len(shorter):]
            # «мастер» ⊂ «мастермайнд»: extra = «майнд» — это второй корень, не падеж.
            if len(shorter) < 8 or len(extra) > 3:
                continue
            return term
    return None


def dictionary_words(dictionary_text: str | None) -> list[str]:
    words = list(PIPELINE_TERMS)
    if dictionary_text:
        for w in re.split(r"[,;\n]+", dictionary_text):
            w = w.strip()
            if w and w not in words:
                words.append(w)
    return words


def repair_text(text: str, dictionary_text: str | None = None) -> str:
    if not text:
        return text
    out = apply_asr_fixes(text)
    if is_hallucination(out):
        return ""
    terms = dictionary_words(dictionary_text)
    rebuilt = []
    for tok in re.findall(r"\S+|\s+", out):
        if tok.isspace():
            rebuilt.append(tok)
            continue
        core = re.sub(r"^[^\w]+|[^\w]+$", "", tok)
        hit = _close_to_term(core, terms) if core else None
        if hit == "":
            continue
        if hit:
            rebuilt.append(tok.replace(core, hit))
        else:
            rebuilt.append(tok)
    out = "".join(rebuilt)
    out = re.sub(r" {2,}", " ", out).strip()
    return out


def repair_transcript(lines, dictionary_text: str | None = None):
    """Детерминированный ремонт ASR. Таймкоды и стороны не меняет."""
    out = []
    for row in lines:
        start, end, who, text = row[0], row[1], row[2], row[3]
        who = sanitize_speaker(who, fallback="Собеседник") if not is_local_speaker(who) else LOCAL_LABEL
        if is_local_speaker(row[2]):
            who = LOCAL_LABEL
        fixed = repair_text(text or "", dictionary_text)
        if not fixed or is_hallucination(fixed):
            continue
        low = _fold(fixed)
        if any(b in low for b in INVENTED_BRANDS):
            for b in INVENTED_BRANDS:
                fixed = re.sub(rf"\b{b}\b", "", fixed, flags=re.I)
            fixed = re.sub(r" {2,}", " ", fixed).strip()
            if not fixed:
                continue
        out.append((start, end, who, fixed))
    return out


def apply_remote_labels(lines, remote: str, local: str = LOCAL_LABEL):
    """Один удалённый человек — одна метка. Не плодить Говорящий 1/2/3."""
    remote = sanitize_speaker(remote, fallback="Собеседник")
    out = []
    for s, e, who, t in lines:
        if is_local_speaker(who) or who == local:
            out.append((s, e, local, t))
        else:
            out.append((s, e, remote, t))
    return out


def unique_remote_speakers(lines, local: str = LOCAL_LABEL) -> set[str]:
    return {who for _s, _e, who, _t in lines if who and not is_local_speaker(who) and who != local}


def parse_transcript_md(text: str):
    """Разобрать уже написанный .transcript.md в список (start, end, who, text)."""
    lines = []
    who = None

    def stamp_to_sec(mmss: str) -> float:
        p = [int(x) for x in mmss.split(":")]
        if len(p) == 2:
            return p[0] * 60 + p[1]
        return p[0] * 3600 + p[1] * 60 + p[2]

    for raw in (text or "").splitlines():
        hm = re.match(r"^\*\*(.+)\*\*\s*$", raw)
        if hm:
            who = hm.group(1).strip()
            continue
        tm = re.match(r"^\[(\d+:\d+(?::\d+)?)\]\s*(.*)$", raw)
        if tm and who is not None:
            t = stamp_to_sec(tm.group(1))
            chunk = (tm.group(2) or "").strip()
            if chunk:
                lines.append((t, t, who, chunk))
    return lines


def render_turns(lines) -> str:
    """Тело транскрипта: один абзац на ход, первая метка времени."""
    body = []
    last_who = None

    def stamp(t):
        if t is None:
            return None
        t = int(t)
        return f"[{t // 60:02d}:{t % 60:02d}]"

    for start, _end, who, text in lines:
        text = (text or "").strip()
        if not text:
            continue
        if who and who != last_who:
            body.append(f"\n**{who}**")
            last_who = who
        mark = stamp(start)
        body.append(f"{mark} {text}" if mark else text)
    return "\n".join(body).strip() + "\n"


def median_turn_chars(lines) -> float:
    lens = [len((r[3] or "").strip()) for r in lines if (r[3] or "").strip()]
    if not lens:
        return 0.0
    lens.sort()
    n = len(lens)
    if n % 2:
        return float(lens[n // 2])
    return (lens[n // 2 - 1] + lens[n // 2]) / 2


def llm_repair_transcript(lines, dictionary_text, ask_fn):
    """Необязательный проход LLM. При любой порче формы — вернуть вход."""
    if not lines or ask_fn is None:
        return lines
    payload = [
        {"start": s, "end": e, "who": w, "text": t}
        for s, e, w, t in lines
    ]
    system = (
        "Правишь расшифровку встречи. Меняй только явные ошибки ASR. "
        "Канон терминов: " + (dictionary_text or "") + ". "
        "Не добавляй слова или сведения, которых не было в речи. "
        "Не меняй who и start. Не удаляй реплики. "
        "Верни JSON-массив тех же объектов."
    )
    try:
        raw = ask_fn(system, json.dumps(payload, ensure_ascii=False)[:120000])
    except Exception:
        return lines
    try:
        data = json.loads(raw)
        if isinstance(data, dict) and "lines" in data:
            data = data["lines"]
    except Exception:
        m = re.search(r"\[.*\]", raw or "", re.S)
        if not m:
            return lines
        try:
            data = json.loads(m.group(0))
        except Exception:
            return lines
    if not isinstance(data, list) or len(data) != len(lines):
        return lines
    out = []
    for src, row in zip(lines, data):
        if not isinstance(row, dict):
            return lines
        who = row.get("who", src[2])
        if who != src[2]:
            return lines
        try:
            start = float(row["start"]) if row.get("start") is not None else src[0]
        except Exception:
            start = src[0]
        if src[0] is not None and start is not None and abs(start - src[0]) > 1:
            return lines
        text = repair_text(row.get("text") or src[3], dictionary_text)
        if not text:
            text = src[3]
        out.append((src[0], src[1], src[2], text))
    errs = validate_repair_shape(lines, out)
    return lines if errs else out


def validate_repair_shape(before, after) -> list[str]:
    """Стороны и покрытие по времени не должны разъехаться после ремонта."""
    errors = []
    if not after:
        errors.append("empty after repair")
        return errors
    b_times = [r[0] for r in before if r[0] is not None]
    a_times = [r[0] for r in after if r[0] is not None]
    if b_times and a_times:
        if min(a_times) > min(b_times) + 30:
            errors.append("start drifted")
        if max(a_times) + 30 < max(b_times):
            errors.append("coverage dropped")
    for s, e, who, t in after:
        if is_banned_speaker(who) and not is_local_speaker(who):
            errors.append(f"banned speaker {who}")
        low = _fold(t)
        for b in INVENTED_BRANDS:
            if b in low:
                errors.append(f"invented {b}")
    return errors
