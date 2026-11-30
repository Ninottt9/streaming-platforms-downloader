"""Bot texts in English and Russian, and which one a user gets.

The language follows the user's Telegram app language unless they chose one
with /language. Messages coming out of the core (errors, notes) are English;
`tr_error` translates the ones users actually meet and passes the rest through.
"""

from __future__ import annotations

import re

EN, RU = "en", "ru"
LANGUAGES = {EN: "English", RU: "Русский"}
DEFAULT = EN


def pick_lang(language_code: str | None) -> str:
    """Telegram's language_code ("ru", "ru-RU", "en", ...) -> one of ours."""
    code = (language_code or "").lower().replace("_", "-").split("-")[0]
    return RU if code == RU else DEFAULT


def plural_ru(n: int, one: str, few: str, many: str) -> str:
    """1 трек, 2 трека, 5 треков, 21 трек, 112 треков."""
    n = abs(n)
    if n % 10 == 1 and n % 100 != 11:
        return one
    if 2 <= n % 10 <= 4 and not 12 <= n % 100 <= 14:
        return few
    return many


def tracks(lang: str, n: int) -> str:
    """'5 tracks' / '5 треков'."""
    if lang == RU:
        return f"{n} {plural_ru(n, 'трек', 'трека', 'треков')}"
    return f"{n} track{'' if n == 1 else 's'}"


_TEXTS: dict[str, dict[str, str]] = {
    "help": {
        EN: (
            "Send me a link and I'll send back the audio as a tagged music file.\n\n"
            "Works with YouTube, YouTube Music, Spotify, SoundCloud and TikTok: single "
            "tracks, albums and playlists.\n\n"
            "✂️ Only a part? Put timecodes after the link, in the same message:\n"
            "https://youtu.be/… 1:23-4:56\n\n"
            "Several parts, with names (Artist - Title tags them properly):\n"
            "1:00-4:10 Artist - Song\n"
            "12:30-15:02 Another one\n\n"
            "A whole mix by its tracklist (each part lasts until the next starts):\n"
            "0:00 Intro\n"
            "3:45 Artist - Track two\n\n"
            "Or just the word chapters: I split by the video's chapters or the tracklist "
            "in its description. Timecodes sent on their own apply to your last link. "
            "Only the needed parts are downloaded.\n\n"
            "/format — choose m4a or mp3\n"
            "/language — English or Russian\n"
            "/cancel — stop the current download and clear your queue\n"
            "/help — this message"
        ),
        RU: (
            "Пришлите ссылку, и я отправлю аудио в виде музыкального файла с тегами.\n\n"
            "Работаю с YouTube, YouTube Music, Spotify, SoundCloud и TikTok: отдельные "
            "треки, альбомы и плейлисты.\n\n"
            "✂️ Нужен только кусок? Напишите таймкоды после ссылки в том же сообщении:\n"
            "https://youtu.be/… 1:23-4:56\n\n"
            "Несколько кусков с названиями (Исполнитель - Название попадёт в теги):\n"
            "1:00-4:10 Исполнитель - Песня\n"
            "12:30-15:02 Другая песня\n\n"
            "Весь микс по треклисту (каждый трек длится до начала следующего):\n"
            "0:00 Интро\n"
            "3:45 Исполнитель - Второй трек\n\n"
            "Или просто слово главы: я разделю видео по его главам или по треклисту из "
            "описания. Таймкоды отдельным сообщением относятся к последней ссылке. "
            "Скачиваются только нужные куски.\n\n"
            "/format — выбрать m4a или mp3\n"
            "/language — русский или английский\n"
            "/cancel — остановить загрузку и очистить очередь\n"
            "/help — это сообщение"
        ),
    },
    # --- parts of one video ---
    "timecode_error": {
        EN: (
            "⚠️ I couldn't read the timecodes ({detail}).\n\nExamples:\n"
            "1:23-4:56\n0:10-0:40, 2:00-2:30\n0:00 Intro\n3:45 Artist - Song\nchapters"
        ),
        RU: (
            "⚠️ Не получилось разобрать таймкоды ({detail}).\n\nПримеры:\n"
            "1:23-4:56\n0:10-0:40, 2:00-2:30\n0:00 Интро\n3:45 Исполнитель - Песня\nглавы"
        ),
    },
    "one_link_only": {
        EN: "Timecodes work with one link at a time. Send the link and its timecodes together.",
        RU: "Таймкоды работают с одной ссылкой за раз. Пришлите ссылку и таймкоды вместе.",
    },
    "no_link_for_timecodes": {
        EN: "I got the timecodes, but which video are they for? Send the link with them.",
        RU: "Таймкоды есть, но для какого видео? Пришлите их вместе со ссылкой.",
    },
    "offer_split": {EN: "📑 Split into {tracks}", RU: "📑 Разделить: {tracks}"},
    "offer_whole": {EN: "🎵 Whole audio", RU: "🎵 Целиком"},
    "offer_whole_parts": {
        EN: "🎵 Whole audio ({n} parts)",
        RU: "🎵 Целиком ({n} частей)",
    },
    "help_admin": {
        EN: "\n/users — manage who has access",
        RU: "\n/users — управление доступом",
    },
    "private": {EN: "⛔ This bot is private.", RU: "⛔ Это закрытый бот."},
    "asked_owner": {
        EN: "I've asked the owner to let you in. You'll get a message here if they do.",
        RU: "Я отправил владельцу запрос на доступ. Если он разрешит, вы получите сообщение здесь.",
    },
    "still_waiting": {
        EN: "⏳ Your request is still waiting for the owner.",
        RU: "⏳ Ваш запрос ещё ждёт решения владельца.",
    },
    "send_link": {
        EN: "Send me a link to a track, album or playlist. /help",
        RU: "Пришлите ссылку на трек, альбом или плейлист. /help",
    },
    "looking_up": {EN: "🔎 Looking up the link…", RU: "🔎 Проверяю ссылку…"},
    "starting": {EN: "⏳ Starting…", RU: "⏳ Начинаю…"},
    "queued_one": {
        EN: "⏳ Queued: 1 of your downloads is ahead of this one.",
        RU: "⏳ В очереди: перед этой загрузкой ещё одна ваша.",
    },
    "queued_many": {
        EN: "⏳ Queued: {n} of your downloads are ahead of this one.",
        RU: "⏳ В очереди: перед этой загрузкой ещё {n} ваших.",
    },
    "playlist_empty": {
        EN: "❌ This playlist is empty or unavailable.",
        RU: "❌ Плейлист пуст или недоступен.",
    },
    "playlist": {EN: "Playlist", RU: "Плейлист"},
    "more_than": {EN: "more than {n} tracks.", RU: "больше {n} треков."},
    "cap_notice": {
        EN: (
            "⚠️ I send at most {cap} tracks per run, so this will be tracks 1–{cap}. "
            "When they are done you get a button to continue with the next ones."
        ),
        RU: (
            "⚠️ За один раз я отправляю не больше {cap} треков, поэтому сейчас будут треки "
            "1–{cap}. Когда они придут, появится кнопка, чтобы продолжить со следующих."
        ),
    },
    "download_range": {EN: "⬇️ Download 1–{cap}", RU: "⬇️ Скачать 1–{cap}"},
    "download_n": {EN: "⬇️ Download {tracks}", RU: "⬇️ Скачать {tracks}"},
    "download": {EN: "⬇️ Download", RU: "⬇️ Скачать"},
    "cancel_button": {EN: "✖️ Cancel", RU: "✖️ Отмена"},
    "cancelled": {EN: "✖️ Cancelled.", RU: "✖️ Отменено."},
    "cancelled_toast": {EN: "Cancelled", RU: "Отменено"},
    "button_expired": {
        EN: "This button has expired. Send the link again.",
        RU: "Кнопка устарела. Пришлите ссылку ещё раз.",
    },
    "format_question": {
        EN: (
            "Which format should I send?\nm4a keeps the original quality (no re-encoding "
            "for most sources); mp3 is converted but plays everywhere."
        ),
        RU: (
            "В каком формате отправлять?\nm4a сохраняет исходное качество (для большинства "
            "источников без перекодирования); mp3 перекодируется, зато играет везде."
        ),
    },
    "format_set": {EN: "✅ I'll send {fmt} from now on.", RU: "✅ Теперь буду отправлять {fmt}."},
    "format_toast": {EN: "Format set to {fmt}", RU: "Формат: {fmt}"},
    "format_unknown": {EN: "Unknown format.", RU: "Неизвестный формат."},
    "language_question": {
        EN: "Which language should I use?",
        RU: "На каком языке мне писать?",
    },
    "language_auto": {EN: "🌐 Same as my Telegram", RU: "🌐 Как в моём Telegram"},
    "language_set": {EN: "✅ I'll write in English.", RU: "✅ Буду писать по-русски."},
    "language_auto_set": {
        EN: "✅ I'll follow your Telegram language (now English).",
        RU: "✅ Буду использовать язык вашего Telegram (сейчас русский).",
    },
    "nothing_running": {EN: "Nothing is running.", RU: "Сейчас ничего не загружается."},
    "stopping": {
        EN: "Stopping after the current track.",
        RU: "Остановлюсь после текущего трека.",
    },
    "removed_queued_one": {
        EN: "Removed 1 queued download.",
        RU: "Убрал из очереди 1 загрузку.",
    },
    "removed_queued_many": {
        EN: "Removed {n} queued downloads.",
        RU: "Убрал из очереди загрузок: {n}.",
    },
    # --- access ---
    "owner_only_manage": {
        EN: "Only the owner can manage access.",
        RU: "Управлять доступом может только владелец.",
    },
    "owner_only": {EN: "Only the owner can do this.", RU: "Это может сделать только владелец."},
    "unknown_button": {EN: "Unknown button.", RU: "Неизвестная кнопка."},
    "unknown_action": {EN: "Unknown action.", RU: "Неизвестное действие."},
    "wants_access": {
        EN: "🔔 {who} wants to use the bot.",
        RU: "🔔 {who} хочет пользоваться ботом.",
    },
    "allow": {EN: "✅ Allow", RU: "✅ Разрешить"},
    "ignore": {EN: "🚫 Ignore", RU: "🚫 Игнорировать"},
    "allow_name": {EN: "✅ Allow {name}", RU: "✅ Разрешить: {name}"},
    "ignore_name": {EN: "🚫 Ignore {name}", RU: "🚫 Игнорировать: {name}"},
    "remove_name": {EN: "❌ Remove {name}", RU: "❌ Убрать: {name}"},
    "unblock_name": {EN: "↩️ Unblock {name}", RU: "↩️ Разблокировать: {name}"},
    "you_are_in": {
        EN: "✅ You now have access. Send me a link to a track, album or playlist.",
        RU: "✅ Доступ открыт. Пришлите ссылку на трек, альбом или плейлист.",
    },
    "now_allowed": {EN: "✅ {who} can now use the bot.", RU: "✅ {who}: доступ открыт."},
    "now_ignored": {
        EN: "🚫 {who} is ignored and cannot ask again. Undo with /users.",
        RU: "🚫 {who}: запросы игнорируются. Отменить можно в /users.",
    },
    "now_removed": {EN: "❌ {who} no longer has access.", RU: "❌ {who}: доступ закрыт."},
    "now_unblocked": {
        EN: "↩️ {who} is unblocked and may ask again.",
        RU: "↩️ {who}: разблокирован и может снова запросить доступ.",
    },
    "users_fixed": {
        EN: "👑 Always allowed (from .env): {ids}",
        RU: "👑 Всегда разрешены (из .env): {ids}",
    },
    "users_allowed": {EN: "✅ Allowed:", RU: "✅ Разрешены:"},
    "users_waiting": {EN: "⏳ Waiting for your decision:", RU: "⏳ Ждут вашего решения:"},
    "users_ignored": {EN: "🚫 Ignored:", RU: "🚫 Игнорируются:"},
    "users_nobody": {
        EN: "Nobody else yet. When someone new writes to the bot, you get a request here.",
        RU: "Больше никого нет. Когда боту напишет кто-то новый, сюда придёт запрос.",
    },
    # --- YouTube watcher (to admins) ---
    "yt_blocked": {
        EN: (
            "⚠️ YouTube has started refusing downloads from the server (it asks to sign "
            "in). YouTube, YouTube Music and Spotify links will fail until the cookies "
            'are renewed: README, section "Moving to a server", steps 3–6.'
        ),
        RU: (
            "⚠️ YouTube перестал отдавать загрузки серверу (просит войти в аккаунт). "
            "Ссылки на YouTube, YouTube Music и Spotify не будут работать, пока не "
            'обновить cookies: README, раздел "Moving to a server", шаги 3–6.'
        ),
    },
    "yt_ok_again": {
        EN: "✅ YouTube downloads from the server work again.",
        RU: "✅ Загрузки с YouTube на сервере снова работают.",
    },
    # --- jobs ---
    "tracks_window": {EN: "tracks {span}", RU: "треки {span}"},
    "tracks_window_of": {EN: "tracks {span} of {total}", RU: "треки {span} из {total}"},
    "done": {EN: "✅ Done.", RU: "✅ Готово."},
    "not_found_one": {
        EN: (
            "❓ Not found on YouTube Music: {title}\nI skip a track rather than send a wrong one."
        ),
        RU: ("❓ Не нашёл на YouTube Music: {title}\nЛучше пропустить трек, чем отправить не тот."),
    },
    "failed_one": {EN: "❌ Failed: {reason}", RU: "❌ Не получилось: {reason}"},
    "nothing_downloaded": {EN: "nothing was downloaded", RU: "ничего не скачалось"},
    "finished": {EN: "✅ Finished: {title}", RU: "✅ Готово: {title}"},
    "stopped": {EN: "⏹ Stopped: {title}", RU: "⏹ Остановлено: {title}"},
    "sent": {EN: "Sent {n}", RU: "Отправлено: {n}"},
    "not_found_many": {
        EN: "❓ Not found on YouTube Music ({n}):",
        RU: "❓ Не найдено на YouTube Music ({n}):",
    },
    "failed_many": {EN: "❌ Failed ({n}):", RU: "❌ Не получилось ({n}):"},
    "and_more": {EN: "…and {n} more", RU: "…и ещё {n}"},
    "stopped_before": {
        EN: "Stopped before track {n}.",
        RU: "Остановлено перед треком {n}.",
    },
    "cut_off": {
        EN: "⚠️ This playlist was cut off at the limit.",
        RU: "⚠️ Плейлист обрезан по лимиту.",
    },
    "cap_per_run": {
        EN: " I send at most {cap} per run.",
        RU: " За один раз я отправляю не больше {cap}.",
    },
    "more_remain_n": {EN: "{n} more tracks remain.", RU: "Осталось треков: {n}."},
    "more_remain": {EN: "More tracks remain.", RU: "Остались ещё треки."},
    "limit_maybe_more": {
        EN: "⚠️ Stopped at the limit. There may be more tracks.",
        RU: "⚠️ Остановлено по лимиту. Возможно, есть ещё треки.",
    },
    "limit_maybe_more_cap": {
        EN: "⚠️ Stopped at the limit of {cap} per run. There may be more tracks.",
        RU: "⚠️ Остановлено по лимиту ({cap} за раз). Возможно, есть ещё треки.",
    },
    "continue_from": {EN: "▶️ Continue from {first}", RU: "▶️ Продолжить с {first}"},
    "continue_range": {EN: "▶️ Continue: {first}–{last}", RU: "▶️ Продолжить: {first}–{last}"},
    "unexpected": {EN: "❌ Unexpected error: {error}", RU: "❌ Непредвиденная ошибка: {error}"},
    "unknown_error": {EN: "unknown error", RU: "неизвестная ошибка"},
    "cache_expired": {
        EN: "cached copy expired, send the link again",
        RU: "сохранённая копия устарела, пришлите ссылку ещё раз",
    },
    "file_missing": {EN: "the downloaded file went missing", RU: "скачанный файл пропал"},
    "too_big": {
        EN: "file is {mb} MB; Telegram bots can send at most 50 MB",
        RU: "файл весит {mb} МБ, а боты Telegram могут отправлять не больше 50 МБ",
    },
}


# The command list Telegram shows when the user types "/".
MENU: dict[str, list[tuple[str, str]]] = {
    EN: [
        ("format", "Choose m4a or mp3"),
        ("language", "English or Russian"),
        ("cancel", "Stop the current download"),
        ("help", "How to use the bot"),
        ("users", "Owner: manage who has access"),
    ],
    RU: [
        ("format", "Выбрать m4a или mp3"),
        ("language", "Русский или английский"),
        ("cancel", "Остановить загрузку"),
        ("help", "Как пользоваться ботом"),
        ("users", "Владелец: управление доступом"),
    ],
}


def _clock(seconds: float) -> str:
    s = int(round(seconds))
    h, rest = divmod(s, 3600)
    m, s = divmod(rest, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"


def offer_text(lang: str, choice) -> str:
    """The question for a long single video (see NeedsChoice)."""
    title = choice.title or ("Audio" if lang == EN else "Аудио")
    facts = []
    if choice.duration:
        facts.append(_clock(choice.duration))
    if choice.est_bytes:
        facts.append(f"~{choice.est_bytes / 2**20:.0f} MB" if lang == EN
                     else f"~{choice.est_bytes / 2**20:.0f} МБ")  # fmt: skip
    lines = [f"🎧 {title}", " · ".join(facts), ""]
    if choice.tracks:
        where = {
            EN: {"chapters": "chapters", "description": "description"},
            RU: {"chapters": "главах", "description": "описании"},
        }[lang if lang in (EN, RU) else EN].get(choice.tracks_source or "", "")
        if lang == RU:
            lines.append(f"📑 Нашёл {tracks(lang, choice.tracks)} в {where}.")
        else:
            lines.append(f"📑 Found {tracks(lang, choice.tracks)} in the {where}.")
    if choice.whole_parts > 1:
        if lang == RU:
            lines.append(
                f"📦 Целиком не влезет в одно сообщение Telegram, поэтому придёт "
                f"{choice.whole_parts} частями."
            )
        else:
            lines.append(
                f"📦 Too big for one Telegram message, so the whole audio comes in "
                f"{choice.whole_parts} parts."
            )
    if lang == RU:
        lines.append("Что отправить? Или пришлите таймкоды, например 1:23-4:56.")
    else:
        lines.append("What should I send? Or reply with timecodes, e.g. 1:23-4:56.")
    return "\n".join(lines)


def t(lang: str, key: str, **values: object) -> str:
    variants = _TEXTS[key]
    text = variants.get(lang) or variants[DEFAULT]
    return text.format(**values) if values else text


# Core messages (English) -> Russian. Patterns are matched against the whole message.
_KIND_RU = {"track": "Трек", "album": "Альбом", "playlist": "Плейлист"}
_ERRORS_RU: list[tuple[re.Pattern[str], object]] = [
    (re.compile(r"YouTube is refusing downloads from this server.*", re.S),
     "YouTube сейчас не отдаёт загрузки этому серверу (просит войти в аккаунт). "
     "Владельцу бота нужно добавить или обновить файл cookies."),
    (re.compile(r".*HTTP Error 403.*", re.S),
     "Сайт отказал в загрузке этого трека. Попробуйте ещё раз позже."),
    (re.compile(r"This playlist is empty or unavailable\."), "Плейлист пуст или недоступен."),
    (re.compile(r"This (?:playlist|album) has no item number (\d+)\."),
     lambda m: f"В этом плейлисте нет трека с номером {m.group(1)}."),
    (re.compile(r"Spotify (track|album|playlist) not found\..*"),
     lambda m: f"{_KIND_RU[m.group(1)]} не найден в Spotify. "
               "Возможно, он закрытый или ссылка неверная."),
    (re.compile(r"This Spotify (album|playlist) is empty or unavailable\."),
     lambda m: f"{_KIND_RU[m.group(1)]} в Spotify пуст или недоступен."),
    (re.compile(r"Short spotify\.link addresses are not supported.*", re.S),
     "Короткие ссылки spotify.link не поддерживаются. Откройте ссылку и скопируйте "
     "полный адрес open.spotify.com."),
    (re.compile(r"Only Spotify track, album and playlist links are supported\."),
     "Из Spotify поддерживаются только ссылки на треки, альбомы и плейлисты."),
    (re.compile(r"Not a valid link: (.*)", re.S), lambda m: f"Это не ссылка: {m.group(1)}"),
    (re.compile(r"Empty link\."), "Пустая ссылка."),
    (re.compile(r"Could not reach Spotify: .*", re.S), "Не удалось связаться со Spotify."),
    (re.compile(r"Could not read Spotify's page.*", re.S),
     "Не удалось прочитать страницу Spotify. Возможно, Spotify изменил её устройство."),
    (re.compile(r"YouTube Music search failed: .*", re.S), "Поиск в YouTube Music не сработал."),
    (re.compile(r"Spotify's public page lists only the first (\d+) tracks.*", re.S),
     lambda m: f"Публичная страница Spotify показывает только первые {m.group(1)} треков. "
               "Если плейлист длиннее, остальные прочитать нельзя."),
    (re.compile(r"No confident match on YouTube Music"),
     "Не нашлось уверенного совпадения на YouTube Music"),
    (re.compile(r".*(?:Video unavailable|This video is unavailable).*", re.S),
     "Видео недоступно."),
    (re.compile(r".*Private video.*", re.S), "Это закрытое видео."),
    (re.compile(r".*(?:is not available in your country|geo.?restricted).*", re.S | re.I),
     "Недоступно в стране, где работает бот."),
    (re.compile(r".*Unsupported URL.*", re.S), "Этот сайт или тип ссылки не поддерживается."),
    (re.compile(r"Download finished but the audio file is missing\."),
     "Загрузка завершилась, но аудиофайл не появился."),
    (re.compile(r"Nothing found at this link\."), "По этой ссылке ничего не найдено."),
    (re.compile(r"Timecodes work with a single video or track, not a playlist\."),
     "Таймкоды работают с одним видео или треком, а не с плейлистом."),
    (re.compile(r"Spotify links can't be cut by timecodes.*", re.S),
     "Ссылки Spotify нельзя резать по таймкодам. Пришлите ссылку на ту же песню или микс "
     "с YouTube."),
    (re.compile(r"This video has no chapters or tracklist.*", re.S),
     "У этого видео нет глав или треклиста. Пришлите таймкоды после ссылки."),
    (re.compile(r"This is a live stream.*", re.S),
     "Это прямой эфир. Пришлите ссылку ещё раз, когда он закончится."),
    (re.compile(r"Timecodes: (.*?)\.?", re.S), lambda m: f"Таймкоды: {m.group(1)}."),
    (re.compile(r"That is (\d+) parts; the limit is (\d+) per request\."),
     lambda m: f"Получается {m.group(1)} кусков, а за раз можно не больше {m.group(2)}."),
    (re.compile(r"There is no part number (\d+)\."),
     lambda m: f"Куска с номером {m.group(1)} нет."),
    (re.compile(r"(\d+) part\(s\) were too big for one message.*", re.S),
     lambda m: f"Кусков, слишком больших для одного сообщения: {m.group(1)}. "
               "Они придут частями."),
    (re.compile(r"Cutting the audio failed.*", re.S), "Не получилось вырезать кусок аудио."),
]  # fmt: skip


def tr_error(lang: str, message: str) -> str:
    """Translate a message that came from the core; unknown ones stay as they are."""
    if lang != RU or not message:
        return message
    for pattern, replacement in _ERRORS_RU:
        found = pattern.fullmatch(message.strip())
        if found:
            return replacement(found) if callable(replacement) else str(replacement)
    return message
