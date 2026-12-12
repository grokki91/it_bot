# -*- coding: utf-8 -*-
"""Фоновый режим: расписание в одной нити, приём нажатий — в главной.

Демон не только спит и просыпается по часам — он ещё и слушает Telegram,
поэтому нитей три:
    главная   — long-poll getUpdates: кнопки под выпуском и заявки новых чатов;
    scheduler — раз в минуту смотрит, не пора ли собрать или отправить;
    worker    — выполняет тяжёлое (сбор, запросы к модели) по одной задаче.

Команд в Telegram нет: бот там только рассылает выпуски. Управление живёт на
странице в браузере (web.py) и в терминале.
"""
from __future__ import annotations

import sys
import threading
from datetime import datetime, timedelta, timezone

from . import breaking, config, sections, subscribers
from .bot import Worker, drain_backlog, poll_forever
from .config import CFG, HOME, LOG_FILE, log, tz_label
from .feedparse import parse_date
from .pipeline import build_group
from .sources import archive_stale, collect
from .storage import db, meta_get
from .telegram import tg_send

TICK_SECONDS = 60


def send_at_minutes() -> int:
    hour, minute = [int(x) for x in CFG["send_at"].split(":")]
    return hour * 60 + minute


def digest_job(subs):
    """Плановые выпуски всем, кому пора, — одной задачей.

    Одной, а не по задаче на человека: кандидатов ранжирует модель, и
    читателям с одинаковым портретом она ответила бы одно и то же. Вместе
    они ранжируются одним запросом на раздел (`pipeline.build_group`), а
    время, разделы и история у каждого остаются свои.
    """
    chat_ids = [sub["chat_id"] for sub in subs]

    def job():
        conn = db()
        try:
            fresh = [subscribers.get(conn, chat_id) for chat_id in chat_ids]
        finally:
            conn.close()
        # успел отписаться или поставить паузу, пока ждал
        fresh = [sub for sub in fresh if sub is not None and not sub["paused"]]
        if not fresh:
            return
        log.info("Время выпуска для %s",
                 ", ".join(str(sub["chat_id"]) for sub in fresh))
        for sub, stats in zip(fresh, build_group(fresh)):
            if stats is not None and stats.get("sent"):
                continue
            # день не закрываем: новости могут появиться позже, а сбой — пройти.
            # Но и повторять каждую минуту нельзя: каждый заход — это сбор лент
            # и платное ранжирование. Выпуск, упавший с ошибкой (None), ждёт
            # так же, как пустой: раньше он уходил на новый круг через минуту
            # и крутил конвейер до конца слота
            conn = db()
            try:
                subscribers.note_empty(conn, sub["chat_id"])
            finally:
                conn.close()
            log.info("Для %s выпуска %s — вернусь через час", sub["chat_id"],
                     "не собрался (ошибка выше)" if stats is None
                     else "не набралось")
    return job


def urgent_job(subs, wire=False):
    """Проверка срочного: при желании — со своим коротким обходом агентств.

    Подписчиков проверяем разом: у кого разделы совпадают, тем хватит одной
    оценки модели на всех. Сводка накопленного важного идёт следом, тем же
    заходом: отдельный таймер ей не нужен, она сама решает, пора ли.
    """
    def job():
        if wire:
            collect(wire_only=True)
        breaking.check_all(subs)
        breaking.flush_all(subs)
    return job


def retire_silent() -> None:
    """Убрать в архив то, что молчит неделями, и сказать об этом владельцу.

    Молчащий источник — не авария, которую надо чинить немедленно: он просто
    перестал существовать, и чинится это не ожиданием, а заменой. Поэтому
    сообщение одно и по делу: кого убрали, почему и чем это лечится. Без него
    архив стал бы тихой свалкой, а раздел незаметно остался бы без источника.
    """
    conn = db()
    try:
        gone = archive_stale(conn)
    finally:
        conn.close()
    if not gone or not config.TG_CHAT:
        return
    lines = ["🗄 <b>Источники убраны в архив</b>", ""]
    for row in gone:
        lines.append("· <b>%s</b> — %s (%s)"
                     % (row["source_id"], row["reason"], row["topic"] or "?"))
    lines += ["", "Они больше не опрашиваются, но не потеряны.",
              "Проверить, не ожили ли: <code>digest.py feeds --archive</code>",
              "Поискать замену: <code>digest.py feeds --candidates</code>"]
    try:
        tg_send(config.TG_CHAT, "\n".join(lines))
    except Exception as exc:  # noqa: BLE001 — почта важнее, чем её доставка
        log.warning("Не смог сообщить об архиве: %s", exc)


def tick(worker) -> None:
    """Один заход планировщика: решает, что запустить, и уходит."""
    conn = db()
    try:
        subscribers.ensure_owner(conn)
        last_collect = parse_date(meta_get(conn, "last_collect", ""))
        last_wire = parse_date(meta_get(conn, "last_wire", ""))
        ready = subscribers.due(conn)
        waiting = subscribers.active(conn)
    finally:
        conn.close()

    now = datetime.now(timezone.utc)
    need_collect = (last_collect is None or
                    now - last_collect >= timedelta(hours=CFG["collect_every_h"]))
    # быстрая полоса: пара десятков агентств и служб оповещения. Обход занимает
    # секунды, поэтому срочное проверяется раз в четверть часа, а не раз в
    # четыре — землетрясение не должно ждать очередного полного сбора
    need_wire = (last_wire is None or
                 now - last_wire
                 >= timedelta(minutes=max(1, int(CFG["breaking_every_min"]))))

    if ready:
        # свежее собираем один раз на всех, дальше выпуск каждому свой
        worker.submit("collect", collect)
        worker.submit("digests", digest_job(ready))
        # ...и срочное проверяем тоже. Раньше здесь стоял ранний выход, и в
        # часы планового выпуска проверка не выполнялась вовсе
        worker.submit("breaking", urgent_job(waiting))
        return

    if need_collect:
        # срочное ищем сразу после сбора: свежие материалы уже в базе
        def job():
            collect()
            retire_silent()          # сразу после обхода: здоровье только что обновлено
            urgent_job(waiting)()
        worker.submit("collect", job)
    elif need_wire:
        worker.submit("wire", urgent_job(waiting, wire=True))


def scheduler_loop(worker, stop) -> None:
    while not stop.is_set():
        try:
            tick(worker)
        except Exception as exc:  # noqa: BLE001 — планировщик не должен умирать
            log.exception("Ошибка планировщика: %s", exc)
        stop.wait(TICK_SECONDS)


def daemon():
    plan = sections.plan()
    log.info("Демон запущен. Разделов: %d (%s). Отправка в %s (%s) по %d новости "
             "на раздел. Сбор раз в %d ч.",
             len(plan), ", ".join(plan), subscribers.schedule_human(), tz_label(),
             CFG["per_section"], CFG["collect_every_h"])
    log.info("Каталог данных: %s | лог: %s", HOME, LOG_FILE)
    from .cli import require_secrets
    require_secrets()
    try:
        send_at_minutes()
    except ValueError:
        sys.exit("Некорректное время отправки: %r. Формат ЧЧ:ММ" % CFG["send_at"])

    worker = Worker().start()
    stop = threading.Event()
    threading.Thread(target=scheduler_loop, args=(worker, stop),
                     name="nd-scheduler", daemon=True).start()

    if CFG["web"]:
        # страница живёт в том же процессе: тот же worker нужен ей, чтобы
        # показывать, чем бот занят прямо сейчас
        from . import web as webui
        webui.start_background(worker)

    if not CFG["listen"]:
        log.info("Telegram не слушаю (ND_LISTEN=0) — только отправка по расписанию")
        try:
            while True:
                stop.wait(3600)
        except KeyboardInterrupt:
            stop.set()
        return

    conn = db()
    try:
        drain_backlog(conn)
        count = len(subscribers.all_rows(conn))
    finally:
        conn.close()
    log.info("Слушаю Telegram: кнопки под выпуском и заявки новых чатов. "
             "Команды бот не выполняет — они на странице в браузере. "
             "Владелец: chat_id %s, подписчиков: %d", config.TG_CHAT, count)
    try:
        poll_forever(worker, stop)
    except KeyboardInterrupt:
        stop.set()
        log.info("Остановлен по Ctrl+C")
