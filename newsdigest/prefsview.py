# -*- coding: utf-8 -*-
"""Экраны «Мои темы»: читатель сам выбирает, что ему присылать и что первым.

Команд в Telegram нет и заводить их не хочется: бот там только рассылает.
Но две настройки читатель хочет трогать сам: какие разделы ему вообще
приходят («спорт мне не нужен») и какие идут первыми («наука важнее
политики»). Гонять его за этим на VPS неправильно, поэтому обе живут там же,
где читается выпуск, — на кнопках.

    ⭐ Мои темы      строка на раздел: нажал — раздел пошёл первым, ещё раз — снял
    🗂 Что присылать  сетка разделов: ✅ приходит, ▫️ нет; нажатие переключает

Правка всегда личная, и у владельца тоже: экран называется «Мои темы», и
выключенный у себя раздел не должен пропадать у подписчиков. Общие умолчания
— `ND_SECTIONS` и `ND_FAVORITES` в env.

Экран описывается маршрутом в callback_data: `pref:<действие>:<раздел>:<выпуск>`.

    open           экран ⭐
    fav:<раздел>   отметить раздел или снять отметку
    clear          сбросить топ, вернуть обычный порядок
    list           экран «Что присылать»
    inc:<раздел>   включить раздел или выключить

Номер выпуска едет с собой только ради кнопки «← К выпуску»: экран открывают
из оглавления, и вернуться в него надо в то же самое сообщение. Ноль значит
«пришли не из выпуска» — тогда кнопки возврата просто нет.

Списки хранятся строками в `subscribers.favorites` и `subscribers.sections`,
разбираются и применяются в `sections.plan()`; здесь только показ и
переключение, а запись — в `bot.handle_prefs_callback`.
"""
from __future__ import annotations

from . import sections
from .profiles import PROFILES, emoji, label, short
from .render import esc, plural
from .telegram import TG_LIMIT

PREF = "pref"
OPEN, FAV, CLEAR = "open", "fav", "clear"
LIST, INC = "list", "inc"
#: кнопок разделов в ряду на экране «Что присылать»: сеткой, как в выпуске
LIST_ROW = 2

#: Telegram даёт на callback_data 64 байта — раздел с длинным именем из
#: profiles.json в маршрут не влезет, и кнопку для него мы просто не рисуем
CALLBACK_LIMIT = 64


def route(name=OPEN, topic="", ident=0) -> str:
    """Маршрут экрана в callback_data."""
    return ":".join((PREF, name, str(topic or ""), str(int(ident or 0))))


def parse(data) -> tuple:
    """'pref:fav:ai:12' -> ('fav', 'ai', 12). Чужой маршрут -> ('', '', 0)."""
    parts = str(data or "").split(":")
    if len(parts) < 2 or parts[0] != PREF:
        return "", "", 0
    ident = parts[3] if len(parts) > 3 else "0"
    topic = sections.resolve(parts[2]) if len(parts) > 2 else ""
    return parts[1], topic, (int(ident) if ident.isdigit() else 0)


def fits(data) -> bool:
    return len(data.encode("utf-8")) <= CALLBACK_LIMIT


# --------------------------------------------------------------------- текст
def toggle(chosen, topic) -> tuple:
    """Новый список избранного и что сказать читателю во всплывашке.

    Список не заменяется, а дополняется с конца: порядок отметок — это и есть
    порядок разделов в выпуске, и добавление шестой темы не должно молча
    выкидывать первую.
    """
    if topic in chosen:
        return [t for t in chosen if t != topic], "Убрал %s" % label(topic)
    if len(chosen) >= sections.MAX_FAVORITES:
        return list(chosen), ("Уже %d — сначала снимите одну"
                              % sections.MAX_FAVORITES)
    return list(chosen) + [topic], "%s — теперь №%d" % (label(topic),
                                                        len(chosen) + 1)


def text(sub) -> str:
    """Что написано на экране: сам топ и что он значит."""
    chosen = sections.favorites(sub)
    lines = ["⭐ <b>МОИ ТЕМЫ</b>", ""]
    if chosen:
        lines += ["%d. %s" % (at, esc(label(topic)))
                  for at, topic in enumerate(chosen, 1)]
        left = sections.MAX_FAVORITES - len(chosen)
        lines += ["", "<i>Эти разделы идут в выпуске первыми, остальные — "
                      "следом.%s</i>"
                  % ("" if not left else " Можно отметить ещё %d." % left)]
    else:
        lines += ["<i>Пока ничего не отмечено — разделы идут обычным порядком.",
                  "Отметьте до %d разделов, и выпуск будет начинаться "
                  "с них.</i>" % sections.MAX_FAVORITES]
    return "\n".join(lines)[:TG_LIMIT]


def mark(topic, chosen, mine) -> str:
    """⭐ с номером — в топе, ✅ — просто в выпуске, ▫️ — не приходит вовсе."""
    if topic in chosen:
        return "⭐%d" % (chosen.index(topic) + 1)
    return "✅" if topic in mine else "▫️"


def back(ident, other) -> list:
    """Нижний ряд: «← К выпуску» (если пришли из него) и соседний экран."""
    row = []
    if ident:
        from .issueview import HOME
        from .issueview import route as issue_route
        row.append({"text": "← К выпуску", "callback_data": issue_route(ident,
                                                                         HOME)})
    return row + [other]


def keyboard(sub, ident=0) -> list:
    """Строка на каждый раздел плюс «сбросить», «что присылать» и возврат."""
    chosen = sections.favorites(sub)
    mine = set(sections.plan(sub))
    rows = []
    for topic in sections.known():
        data = route(FAV, topic, ident)
        if not fits(data):              # раздел из profiles.json с длинным именем
            continue
        rows.append([{"text": "%s %s" % (mark(topic, chosen, mine), label(topic)),
                      "callback_data": data}])
    if chosen:
        rows.append([{"text": "♻️ Сбросить (%d %s)"
                              % (len(chosen), plural(len(chosen), "тема", "темы",
                                                     "тем")),
                      "callback_data": route(CLEAR, "", ident)}])
    rows.append(back(ident, picker(ident)))
    return rows


# ------------------------------------------------------- что присылать
def volume(sub) -> int:
    """Сколько новостей, самое большее, придёт в выпуске с этими разделами."""
    from .pipeline import count_for, per_section_count   # pipeline знает про нас
    mine = sections.plan(sub)
    each = per_section_count(mine, sub)
    return sum(count_for(topic, each, len(mine) > 1) for topic in mine)


def list_text(sub) -> str:
    """Шапка экрана «Что присылать»: как пользоваться и что выходит сейчас."""
    mine = sections.plan(sub)
    count = volume(sub)
    return "\n".join([
        "🗂 <b>ЧТО ПРИСЫЛАТЬ</b>", "",
        "Нажмите на раздел, чтобы включить ✅ или выключить ▫️.",
        "<i>Сейчас: %d из %d · в выпуске до %d %s.</i>"
        % (len(mine), len(sections.known()), count,
           plural(count, "новости", "новостей", "новостей"))])[:TG_LIMIT]


def list_keyboard(sub, ident=0) -> list:
    """Сетка разделов ✅/▫️ и нижний ряд: возврат в выпуск и экран ⭐."""
    mine = set(sections.plan(sub))
    buttons = []
    for topic in sections.known():
        data = route(INC, topic, ident)
        if not fits(data):
            continue
        buttons.append({"text": "%s %s %s" % ("✅" if topic in mine else "▫️",
                                              emoji(topic), short(topic)),
                        "callback_data": data})
    rows = [buttons[at:at + LIST_ROW] for at in range(0, len(buttons), LIST_ROW)]
    rows.append(back(ident, {"text": "⭐ Порядок",
                             "callback_data": route(OPEN, "", ident)}))
    return rows


def screen(sub, ident=0, name=OPEN) -> tuple:
    """Текст экрана и кнопки под ним: ⭐ или «Что присылать» (`LIST`)."""
    if name == LIST:
        return list_text(sub), list_keyboard(sub, ident)
    return text(sub), keyboard(sub, ident)


def entry(ident=0) -> list:
    """Строка-кнопка «Мои темы» — её подставляют под выпуск и под расписание."""
    return [{"text": "⭐ Мои темы", "callback_data": route(OPEN, "", ident)}]


def picker(ident=0, caption="🗂 Что присылать") -> dict:
    """Кнопка экрана «Что присылать»."""
    return {"text": caption, "callback_data": route(LIST, "", ident)}


def store(topics) -> str:
    """Список избранного в том виде, в каком его принимает /set top."""
    return sections.store([t for t in topics if t in PROFILES]) or "сброс"
