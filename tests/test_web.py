# -*- coding: utf-8 -*-
"""Тесты страницы: гость и владелец, лента, уведомления, настройки, кнопки.

Страница только показывает: команд, строки ввода и истории их запусков на
ней нет — это проверяется отдельно. Новости открыты всем без пароля, всё
служебное — только владельцу; за это отвечает `TestGuest`. Сеть не
трогается: сервер поднимается на 127.0.0.1 со случайным портом.
"""
import json
import logging
import os
import re
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.setdefault("ND_HOME", tempfile.mkdtemp(prefix="ndtest-"))

from newsdigest import config, feedback, newsfeed, profiles  # noqa: E402
from newsdigest import render, sections, spend, storage, subscribers  # noqa: E402
from newsdigest import translate, userprofiles, web  # noqa: E402
from newsdigest.config import CFG, now_iso, to_local  # noqa: E402
from newsdigest.llm import LLMError  # noqa: E402

logging.getLogger("nd").addHandler(logging.NullHandler())
logging.getLogger("nd").propagate = False

TOKEN = "пароль-для-теста"
OWNER = "4242"


class WebCase(unittest.TestCase):
    def setUp(self):
        self.saved_token = CFG["web_token"]
        self.saved_owner = config.TG_CHAT
        CFG["web_token"] = TOKEN
        config.TG_CHAT = OWNER

        conn = storage.db()
        try:
            for table in ("outbox", "feedback", "saved", "subscribers",
                          "leftover", "sent", "items", "translations"):
                conn.execute("DELETE FROM %s" % table)
            conn.commit()
            subscribers.ensure_owner(conn)
        finally:
            conn.close()
        # лента помнит между запросами, за какие строки к модели ходить не
        # стоит; между тестами эта память мешает
        newsfeed._stubborn.clear()
        newsfeed._silent_until = 0.0

        self.server = web.build(worker=None, host="127.0.0.1", port=0)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        host, port = self.server.server_address[0], self.server.server_address[1]
        self.base = "http://%s:%d" % (host, port)
        self.cookie = ""

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        CFG["web_token"] = self.saved_token
        config.TG_CHAT = self.saved_owner
        web._FAILS.clear()

    # ------------------------------------------------------------ помощники
    def ask(self, path, body=None, headers=None):
        """Возвращает (код, тело-словарь). Ошибки HTTP — не исключение."""
        data = json.dumps(body).encode("utf-8") if body is not None else None
        request = urllib.request.Request(self.base + path, data=data,
                                         method="POST" if data else "GET")
        request.add_header("Content-Type", "application/json")
        if self.cookie:
            request.add_header("Cookie", self.cookie)
        for name, value in (headers or {}).items():
            request.add_header(name, value)
        try:
            with urllib.request.urlopen(request, timeout=10) as res:
                raw, code, info = res.read(), res.status, res.info()
        except urllib.error.HTTPError as exc:
            raw, code, info = exc.read(), exc.code, exc.headers
        cookie = info.get("Set-Cookie")
        if cookie and cookie.startswith(web.COOKIE + "="):
            self.cookie = cookie.split(";", 1)[0]
        if info.get_content_type() == "text/html":
            return code, raw.decode("utf-8")
        return code, json.loads(raw.decode("utf-8")) if raw else {}

    def raw(self, path, headers=None):
        """Ответ как есть: (код, тип содержимого, текст). Для RSS и манифеста —
        их не разобрать как json, и разбирать не надо."""
        request = urllib.request.Request(self.base + path)
        for name, value in (headers or {}).items():
            request.add_header(name, value)
        try:
            with urllib.request.urlopen(request, timeout=10) as res:
                return res.status, res.headers.get_content_type(), \
                    res.read().decode("utf-8")
        except urllib.error.HTTPError as exc:
            return exc.code, exc.headers.get_content_type(), \
                exc.read().decode("utf-8")

    def login(self, token=TOKEN):
        return self.ask("/api/login", {"token": token})

    def delivered(self, url_hash, title, source_id, section="", score=0.0,
                  summary="", url="", minute=0, chat=OWNER, headline=None,
                  hour=9, breaking=0):
        """Новость, которая читателю уже уходила, — из неё и состоит лента.

        headline='' — запись, сделанная до появления карточки в истории:
        заголовок у неё только из фида, а сути нет вовсе. Час отправки нужен
        «Уведомлениям»: по разрыву во времени они и делят историю на рассылки.
        breaking=1 — новость пришла вне расписания, по тревоге.
        """
        conn = storage.db()
        try:
            conn.execute(
                "INSERT OR REPLACE INTO sent(chat_id,url_hash,sig,title,url,"
                "source_id,category,section,headline,summary,score,breaking,"
                "digest_date,sent_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (chat, url_hash, "", title,
                 url or "https://example.com/%s" % url_hash, source_id, "media",
                 section, title if headline is None else headline, summary,
                 score, breaking, "2026-08-17",
                 "2026-08-17T%02d:%02d:00+00:00" % (hour, minute)))
            conn.commit()
        finally:
            conn.close()

    def material(self, url_hash, title, summary, source_id="theverge"):
        """Сам материал из фида: из него карточка берёт текст, если в истории
        его нет."""
        conn = storage.db()
        try:
            conn.execute(
                "INSERT OR REPLACE INTO items(url_hash,url,source_id,title,"
                "summary,fetched_at,state) VALUES (?,?,?,?,?,?,'sent')",
                (url_hash, "https://example.com/%s" % url_hash, source_id,
                 title, summary, now_iso()))
            conn.commit()
        finally:
            conn.close()

    def stored(self, url_hash, chat=OWNER):
        """Строка истории — что от карточки осело в базе."""
        conn = storage.db()
        try:
            return conn.execute(
                "SELECT * FROM sent WHERE chat_id=? AND url_hash=?",
                (chat, url_hash)).fetchone()
        finally:
            conn.close()


class TestAuth(WebCase):
    def test_page_opens_without_password(self):
        code, body = self.ask("/")
        self.assertEqual(code, 200)
        self.assertIn("<title>Hunter News</title>", body)

    def test_service_api_requires_password(self):
        code, body = self.ask("/api/tools")
        self.assertEqual(code, 401)
        self.assertIn("пароль", body["error"])

    def test_login_opens_the_page(self):
        self.assertEqual(self.login()[0], 200)
        self.assertTrue(self.cookie)
        code, body = self.ask("/api/alerts")
        self.assertEqual(code, 200)
        self.assertIn("state", body)

    def test_wrong_password_refused(self):
        code, _body = self.login("не тот")
        self.assertEqual(code, 403)
        self.assertFalse(self.cookie)
        self.assertEqual(self.ask("/api/tools")[0], 401)
        # не пустили — значит гость, и служебного в ответах нет
        self.assertFalse(self.ask("/api/alerts")[1]["state"]["admin"])

    def test_bearer_token_works_for_scripts(self):
        CFG["web_token"] = "ascii-token-42"     # в заголовок кириллица не влезет
        code, _body = self.ask("/api/alerts",
                               headers={"Authorization":
                                        "Bearer ascii-token-42"})  # nd-redact: allow
        self.assertEqual(code, 200)

    def test_cookie_does_not_contain_the_password(self):
        self.login()
        self.assertNotIn(TOKEN, self.cookie)

    def test_logout_closes_access(self):
        self.login()
        self.ask("/api/logout", {})
        self.cookie = web.COOKIE + "="            # браузер стёр значение
        self.assertEqual(self.ask("/api/tools")[0], 401)
        self.assertFalse(self.ask("/api/alerts")[1]["state"]["admin"])


class TestGuest(WebCase):
    """Гость без пароля: новости читает, служебного не видит, ничего не меняет.

    Проверяем не то, что страница прячет лишнее стилями, а то, что сервер
    его не отдаёт: чего нет в ответе, того не достать и из консоли браузера.
    """

    #: всё, чем страница рассказывает о службе, — этого гостю знать незачем
    SERVICE = ("sections", "each", "feeds", "next", "tz", "paused", "busy",
               "owner", "chat")

    def setUp(self):
        WebCase.setUp(self)
        self.delivered("g1", "Совет директоров собрался утром", "ria",
                       "politics", 7.2, "Коротко о встрече.",
                       "https://ria.ru/g1", minute=1)
        self.delivered("g2", "Apple представила новые MacBook", "theverge",
                       "hardware", 6.4, "Новый чип и экран.",
                       "https://www.theverge.com/g2", minute=2)

    def news(self, params=""):
        return self.ask("/api/news" + params)[1]

    # ------------------------------------------------------------ что видно
    def test_news_come_without_a_password(self):
        body = self.news()
        self.assertEqual({item["hash"] for item in body["items"]}, {"g1", "g2"})

    def test_sections_and_search_still_work(self):
        """Гостю оставили ровно то, ради чего ходят на новостной сайт."""
        self.assertEqual([i["hash"] for i in
                          self.news("?section=hardware")["items"]], ["g2"])
        self.assertEqual([i["hash"] for i in
                          self.news("?q=" + urllib.parse.quote("совет"))["items"]],
                         ["g1"])

    def test_side_panels_come_along(self):
        side = self.news()["side"]
        self.assertTrue(side["menu"])
        self.assertTrue(side["sources"])

    def test_feed_freshness_is_still_known(self):
        """Свежесть ленты — про новости, а не про службу: её отдают и гостю.
        Строку «Обновлено в 18:27» страница больше не рисует, но скрипт,
        читающий API, спросить её может по-прежнему."""
        conn = storage.db()
        try:
            storage.meta_set(conn, "last_collect", now_iso())
            conn.commit()
        finally:
            conn.close()
        self.assertRegex(self.news()["state"]["collected"], r"^\d{2}:\d{2}$")

    # --------------------------------------------------------- чего не видно
    def test_state_says_nothing_about_the_service(self):
        state = self.news()["state"]
        self.assertFalse(state["admin"])
        for field in self.SERVICE:
            self.assertNotIn(field, state, "гостю ушло служебное поле %s" % field)

    def test_alerts_carry_no_mailings(self):
        """Кому и когда уходит выпуск — дело служебное."""
        self.delivered("g3", "Ушло подписчикам", "ria", "politics", 7.0,
                       hour=10)
        code, body = self.ask("/api/alerts")
        self.assertEqual(code, 200)
        self.assertEqual(body["alerts"], [])
        self.assertFalse(body["state"]["admin"])

    def test_new_news_are_noticed_without_mailings(self):
        """Гость узнаёт о пополнении по самой свежей новости, а не по рассылке."""
        before = self.ask("/api/alerts")[1]["last"]
        self.assertEqual(before, "g2")            # самая свежая на этот час
        self.delivered("g3", "Пришло новое", "ria", "politics", 7.0, hour=10)
        self.assertEqual(self.ask("/api/alerts")[1]["last"], "g3")

    def test_settings_are_closed(self):
        code, body = self.ask("/api/tools")
        self.assertEqual(code, 401)
        self.assertIn("пароль", body["error"])

    def test_owner_marks_are_not_visible(self):
        """Закладки и оценки — вкусы владельца, и в чужой ленте их нет."""
        self.login()
        self.ask("/api/react", {"data": "fb:up:g1"})
        self.ask("/api/react", {"data": "fb:save:g1"})
        self.cookie = ""                       # снова гость
        card = [i for i in self.news()["items"] if i["hash"] == "g1"][0]
        self.assertEqual(card["verdict"], "")
        self.assertFalse(card["saved"])

    def test_saved_view_falls_back_to_the_feed(self):
        body = self.news("?view=saved")
        self.assertEqual(body["view"], "news")
        self.assertEqual(len(body["items"]), 2)

    def test_liked_view_falls_back_to_the_feed(self):
        self.assertEqual(self.news("?view=liked")["view"], "news")

    def test_page_source_says_nothing_about_the_server(self):
        """Страница приходит всем целиком — служебному в ней не место."""
        _code, page = self.ask("/")
        for secret in ("ND_WEB_TOKEN", ".newsdigest/env", "TELEGRAM_CHAT_ID",
                       "VPS"):
            self.assertNotIn(secret, page)

    # --------------------------------------------------------- чего нельзя
    def test_reaction_is_refused(self):
        code, body = self.ask("/api/react", {"data": "fb:up:g1"})
        self.assertEqual(code, 401)
        self.assertIn("пароль", body["error"])
        conn = storage.db()
        try:
            rows = conn.execute("SELECT COUNT(*) AS n FROM feedback").fetchone()
        finally:
            conn.close()
        self.assertEqual(rows["n"], 0)

    def test_bookmark_is_refused(self):
        self.assertEqual(self.ask("/api/react", {"data": "fb:save:g1"})[0], 401)
        conn = storage.db()
        try:
            rows = conn.execute("SELECT COUNT(*) AS n FROM saved").fetchone()
        finally:
            conn.close()
        self.assertEqual(rows["n"], 0)

    def test_logout_is_refused(self):
        self.assertEqual(self.ask("/api/logout", {})[0], 401)

    def test_unknown_post_is_refused_before_the_route(self):
        """Ошибки маршрута гостю не рассказывают: сначала пароль."""
        code, body = self.ask("/api/command", {"text": "/digest"})
        self.assertEqual(code, 401)
        self.assertIn("пароль", body["error"])

    # ------------------------------------------------------------- владелец
    def test_owner_sees_everything_again(self):
        self.login()
        state = self.news()["state"]
        self.assertTrue(state["admin"])
        for field in self.SERVICE:
            self.assertIn(field, state)


class TestAlerts(WebCase):
    """Уведомления: коротко о каждой рассылке и ссылки на главное из неё."""

    def alerts(self):
        return self.ask("/api/alerts")[1]

    def digest(self, hour, hashes, section="politics"):
        """Одна рассылка: новости, ушедшие подряд, минута в минуту."""
        for n, url_hash in enumerate(hashes):
            self.delivered(url_hash, "Новость %s" % url_hash, "ria", section,
                           7.0 + n / 10.0, url="https://ria.ru/%s" % url_hash,
                           hour=hour, minute=n)

    def test_state_reports_sections_and_schedule(self):
        self.login()
        body = self.alerts()
        ids = [s["id"] for s in body["state"]["sections"]]
        self.assertIn(CFG["topic"], ids)
        self.assertGreaterEqual(body["state"]["each"], 1)
        self.assertIn("в ", body["state"]["next"])
        self.assertTrue(body["state"]["owner"])

    def test_mailing_says_how_many_news_and_when(self):
        self.digest(9, ["a1", "a2", "a3"])
        self.login()
        mail = self.alerts()["alerts"]
        self.assertEqual(len(mail), 1)
        self.assertEqual(mail[0]["count"], 3)
        self.assertEqual(mail[0]["sections"], 1)
        self.assertRegex(mail[0]["time"], r"^\d{2}:\d{2}$")
        self.assertIn("августа", mail[0]["when"])

    def test_only_five_links_and_the_most_important_first(self):
        self.digest(9, ["b%d" % n for n in range(8)])
        self.login()
        links = self.alerts()["alerts"][0]["links"]
        self.assertEqual(len(links), newsfeed.MAILING_LINKS)
        scores = [link["score"] for link in links]
        self.assertEqual(scores, sorted(scores, reverse=True))
        self.assertEqual(links[0]["url"], "https://ria.ru/b7")
        self.assertEqual(links[0]["source"], "ria.ru")

    def test_two_digests_of_the_day_are_two_notifications(self):
        self.digest(9, ["m1", "m2"])
        self.digest(21, ["e1", "e2", "e3"])
        self.login()
        mail = self.alerts()["alerts"]
        self.assertEqual([m["count"] for m in mail], [3, 2])   # свежая сверху

    def test_news_of_one_digest_do_not_split(self):
        """Выпуск ложится в историю не мгновенно — минуты внутри него не в счёт."""
        self.digest(9, ["s%d" % n for n in range(6)])
        self.login()
        self.assertEqual(len(self.alerts()["alerts"]), 1)

    def test_last_marks_the_freshest_mailing(self):
        self.digest(9, ["l1"])
        self.login()
        body = self.alerts()
        self.assertEqual(body["last"], body["alerts"][0]["id"])

    def test_nothing_sent_yet_is_not_an_error(self):
        self.login()
        body = self.alerts()
        self.assertEqual(body["alerts"], [])
        self.assertEqual(body["last"], "")

    def test_other_chats_are_not_shown(self):
        self.delivered("z1", "Чужая новость", "ria", "politics", 7.0, chat="999")
        self.login()
        self.assertEqual(self.alerts()["alerts"], [])

    def test_link_of_a_foreign_scheme_is_dropped(self):
        """Ссылка приходит из чужого фида — javascript: наружу не пускаем."""
        self.delivered("j1", "Новость", "ria", "politics", 7.0,
                       url="javascript:alert(1)")
        self.login()
        link = self.alerts()["alerts"][0]["links"][0]
        self.assertEqual(link["url"], "")
        self.assertEqual(link["source"], "ria")

    def test_urgent_mailing_is_marked(self):
        """Срочное приходит одной новостью — по ней уведомление и красится."""
        self.delivered("s1", "Землетрясение у берегов Японии", "ria",
                       "incidents", 9.1, hour=14, breaking=1)
        self.login()
        mail = self.alerts()["alerts"][0]
        self.assertTrue(mail["breaking"])
        self.assertTrue(mail["links"][0]["breaking"])

    def test_ordinary_mailing_is_not_marked(self):
        self.digest(9, ["c1", "c2"])
        self.login()
        mail = self.alerts()["alerts"][0]
        self.assertFalse(mail["breaking"])
        self.assertFalse(any(link["breaking"] for link in mail["links"]))

    def test_urgent_inside_a_digest_marks_the_whole_mailing(self):
        """Срочное может лечь в историю рядом с плановым выпуском: тогда
        помечено и уведомление, и та самая ссылка внутри него."""
        self.digest(9, ["d1", "d2"])
        self.delivered("d3", "Землетрясение", "ria", "incidents", 9.5,
                       url="https://ria.ru/d3", hour=9, minute=2, breaking=1)
        self.login()
        mail = self.alerts()["alerts"][0]
        self.assertEqual(mail["count"], 3)
        self.assertTrue(mail["breaking"])
        hot = [link["title"] for link in mail["links"] if link["breaking"]]
        self.assertEqual(hot, ["Землетрясение"])

    def test_bot_messages_are_not_shown_anymore(self):
        """Переписка с ботом на странице больше не живёт — только рассылки."""
        conn = storage.db()
        storage.save_outbox(conn, OWNER, "Привет <b>мир</b>")
        conn.close()
        self.login()
        body = self.alerts()
        self.assertNotIn("messages", body)
        self.assertEqual(body["alerts"], [])


class TestNoCommands(WebCase):
    """Управление живёт на VPS: страница команд не показывает и не выполняет."""

    def test_command_endpoint_is_gone(self):
        self.login()
        code, _body = self.ask("/api/command", {"text": "/digest"})
        self.assertEqual(code, 404)

    def test_page_has_no_input_line(self):
        _code, page = self.ask("/")
        self.assertNotIn('id="ask"', page)
        self.assertNotIn("/api/command", page)

    def test_page_does_not_mention_commands(self):
        _code, page = self.ask("/")
        for command in ("/digest", "/more", "/status", "/set ", "/news "):
            self.assertNotIn(command, page)

    def test_settings_text_names_no_commands(self):
        """Описания настроек тоже читает человек — команд в них быть не должно."""
        self.login()
        for opt in self.ask("/api/tools")[1]["settings"]:
            self.assertNotRegex(opt["about"], r"/[a-z]",
                                "команда в описании настройки %s" % opt["name"])

    def test_page_has_no_collect_button(self):
        _code, page = self.ask("/")
        self.assertNotIn("Собрать выпуск", page)
        self.assertNotIn("Собрать новости", page)


class TestPageLook(WebCase):
    """Как страница выглядит: значки разделов, тема, поиск и выбор тем.

    Проверяем не красоту, а то, что ломается не глядя: заведённый раздел без
    значка, потерянный переключатель темы, забытый Ctrl+K.
    """

    def code(self):
        """Страница без комментариев. Старое в них упоминается по делу —
        объяснить, почему его больше нет, — а проверять надо то, что работает."""
        _code, page = self.ask("/")
        return re.sub(r"/\*.*?\*/|<!--.*?-->", "", page, flags=re.S)

    def icons(self):
        """Разделы, для которых на странице нарисован значок."""
        _code, page = self.ask("/")
        body = page.split("var ICONS = {", 1)[1].split("\n};", 1)[0]
        return set(re.findall(r"^  '?([a-z]*)'?:", body, re.M))

    def test_every_section_has_its_own_icon(self):
        """Раздел без своего значка получает метку «прочее» и становится
        неотличим от соседа. Разделы живут в profiles, значки — на странице:
        добавили первое, не добавив второго, — вот это и ловим."""
        missing = sorted(set(profiles.PROFILES) - self.icons())
        self.assertEqual(missing, [], "разделы без значка: %s" % missing)

    def test_the_whole_feed_has_an_icon_too(self):
        """«Главное» стоит в том же столбце и тем же значком не обделено."""
        self.assertIn("", self.icons())

    def test_section_icons_take_the_colour_of_the_line(self):
        """Значок раздела рисуется линией, а не берётся эмодзи: у выбранного
        пункта он синий, у обычного серый, и в тёмной теме тоже."""
        _code, page = self.ask("/")
        self.assertIn('stroke="currentColor"', page)

    def test_theme_is_switched_on_the_page(self):
        """Переключатель темы живёт в «Настройках» и знает четыре положения:
        светлая, тёмная, новогодняя и «как в системе». Последнее — не тема, а отказ от
        выбора: без него к системной настройке не вернуться."""
        _code, page = self.ask("/")
        self.assertIn("Оформление", page)
        self.assertIn("setTheme(look.id)", page)
        for look in ("'light'", "'dark'", "'newyear'", "'auto'"):
            self.assertIn("{ id: %s" % look, page)
        self.assertIn("localStorage.removeItem(THEME)", page)

    def test_new_year_theme_survives_a_reload(self):
        """Новогоднюю тему знают оба места, где тема ставится: скрипт в
        голове и кнопка. Забудь её первый — после перезагрузки она пропала
        бы. Движение гаснет у тех, кто просил систему его убрать."""
        _code, page = self.ask("/")
        head = page.split("<style>", 1)[0]
        self.assertIn("pick !== 'newyear'", head)
        self.assertIn("name === 'newyear'", page)
        self.assertIn(':root[data-theme="newyear"] {', page)
        palette = page.split(':root[data-theme="newyear"] {', 1)[1]
        self.assertIn("color-scheme: light;", palette.split("}", 1)[0])
        still = page.split("prefers-reduced-motion: reduce", 1)[1]
        for layer in ("body::before", "body::after"):
            self.assertIn(layer, still.split("</style>", 1)[0])

    def test_cat_wears_a_hat_only_in_the_new_year_theme(self):
        """Колпак есть в знаке всегда, но виден лишь в новогодней теме, а в
        значок приложения не попадает: тот один на все темы."""
        from newsdigest import webpage
        _code, page = self.ask("/")
        self.assertEqual(page.count(webpage.LOGO + webpage.HAT), 2)
        self.assertIn(".logo .hat { display: none; }", page)
        self.assertIn(':root[data-theme="newyear"] .logo .hat '
                      '{ display: inline; }', page)
        self.assertNotIn('class="hat"', self.raw("/icon.svg")[2])

    def test_snow_over_the_cards_does_not_catch_taps(self):
        """Ближний слой снега лежит поверх карточек: перехвати он нажатия —
        в новогодней теме не открылась бы ни одна новость."""
        _code, page = self.ask("/")
        both = page.split(':root[data-theme="newyear"] body::after {', 1)[1]
        self.assertIn("pointer-events: none", both.split("}", 1)[0])

    def test_theme_is_not_a_button_in_the_header(self):
        """Шапка не резиновая: тему выбирают раз и надолго, а место рядом с
        поиском и рассылками нужно постоянно."""
        _code, page = self.ask("/")
        head = page.split('<div class="tools">', 1)[1].split("</div>", 1)[0]
        self.assertNotIn("Тема", head)
        self.assertNotIn("flipTheme", page)

    def test_the_page_has_no_favourites_of_its_own(self):
        """«Избранное» со страницы убрано: отмеченное руками лежит в
        «Сохранённых», и одного такого списка достаточно. Сам 👍 остался —
        он уходит боту и правит выпуск."""
        _code, page = self.ask("/")
        self.assertNotIn("id: 'liked'", page)
        self.assertNotIn("name: 'Избранное'", page)
        self.assertNotIn("go('liked')", page)
        self.assertIn("actButton('👍', 'up'", page)

    def test_topics_are_picked_with_an_explicit_all(self):
        """«Ничего не отмечено — показываем все» было правилом, которое
        читателю приходилось держать в голове. Теперь это строка «Все»:
        видно, что именно сейчас в ленте."""
        _code, page = self.ask("/")
        self.assertIn("pickRow('', 'Все'", page)
        self.assertIn("!S.pick.length", page)

    def test_search_keeps_the_rubrics_and_a_way_back(self):
        """Развёрнутый поиск не уносит с собой рубрики, а выйти из него можно
        стрелкой слева — не только тем же нажатием на лупу."""
        _code, page = self.ask("/")
        self.assertIn('id="back"', page)
        self.assertIn('onclick="hideSearch()"', page)
        self.assertNotIn("header.finding .rubrics { display: none; }", page)

    def test_chosen_theme_stays_in_the_browser(self):
        """Тема — дело читателя: серверу о ней знать нечего, а браузер помнит
        её и до первой отрисовки, чтобы тёмная страница не мигала белым."""
        _code, page = self.ask("/")
        self.assertIn("localStorage.setItem(THEME, pick)", page)
        self.assertIn("data-theme", page)
        self.assertNotIn("theme", json.dumps(self.ask("/api/state")[1]))

    def test_search_is_called_from_the_keyboard(self):
        """Ctrl+K зовёт поиск, и в самой строке об этом написано."""
        _code, page = self.ask("/")
        self.assertIn("Ctrl K", page)
        self.assertIn("event.key === 'k'", page)

    def test_the_sign_is_the_cat_with_the_bots_name(self):
        """Вывеска та же, что у бота в Telegram: кот над газетой и Hunter
        News. Кот нарисован линией и хранится в одном месте — шапка, вход и
        значок вкладки берут его оттуда."""
        from newsdigest import webpage
        _code, page = self.ask("/")
        self.assertNotIn("📡", page)
        self.assertNotIn("Дайджест", page)
        self.assertNotIn("{{", page)                  # подставлено всё
        self.assertEqual(page.count(webpage.LOGO), 2)     # шапка и вход
        self.assertIn('<link rel="icon" href="/icon.svg"', page)
        self.assertIn(webpage.LOGO, self.raw("/icon.svg")[2])

    def test_no_glyphs_that_phones_do_not_have(self):
        """⏻ на кнопке «Выйти» рисовался на Android квадратиком с крестом —
        в шрифтах телефона такого знака нет. Значки на кнопках — линией."""
        page = self.code()
        for glyph in ("⏻", "↻"):
            self.assertNotIn(glyph, page)
        self.assertIn("iconButton('ghost wide', 'logout', 'Выйти')", page)

    def test_no_refresh_button(self):
        """«Обновить» в правом блоке ничего не давал: лента и уведомления
        перечитываются опросом и переходами, а новый вид страницы приходит
        только с перезагрузкой. Кнопки нет, «Выйти» остаётся."""
        page = self.code()
        self.assertNotIn("'Обновить'", page)
        self.assertNotIn("toast('Обновлено')", page)
        self.assertIn("iconButton('ghost', 'logout', 'Выйти')", page)

    def test_sources_start_folded(self):
        """Шестнадцать строк разделов растягивали «Настройки» на лишний экран.
        Блок приходит свёрнутым и раскрывается нажатием на заголовок."""
        _code, page = self.ask("/")
        self.assertIn("feedsShown: false", page)
        self.assertIn("S.feedsShown = !S.feedsShown", page)

    def test_the_feed_has_no_service_lines(self):
        """Над лентой нет ни «Обновлено в 09:09 · 176 источников», ни подписей
        «⭐ Мои темы» / «Остальные темы»: первое — про службу, второе видно в
        настройках. Порядок «свои темы первыми» при этом остаётся."""
        page = self.code()
        for line in ("Обновлено в", "Мои темы", "Остальные темы", "runbar"):
            self.assertNotIn(line, page)
        self.assertIn("item.mine ? ':mine' : ':rest'", page)


class TestTools(WebCase):
    """Настройки: подписчики и значения настроек, всё только для чтения."""

    def tools(self):
        return self.ask("/api/tools")[1]

    def test_needs_password(self):
        code, body = self.ask("/api/tools")
        self.assertEqual(code, 401)
        self.assertIn("пароль", body["error"])

    def test_settings_are_listed_with_values(self):
        self.login()
        opts = {opt["name"]: opt for opt in self.tools()["settings"]}
        self.assertIn("breaking", opts)
        self.assertIn(opts["breaking"]["value"], ("вкл", "выкл"))
        self.assertTrue(opts["breaking"]["about"])
        self.assertEqual(opts["time"]["value"], CFG["send_at"])

    def test_personal_value_is_marked(self):
        conn = storage.db()
        try:
            subscribers.set_field(conn, OWNER, "send_at", "07:15")
        finally:
            conn.close()
        self.login()
        opts = {opt["name"]: opt for opt in self.tools()["settings"]}
        self.assertEqual(opts["time"]["value"], "07:15")
        self.assertTrue(opts["time"]["own"])

    def test_subscribers_are_listed(self):
        conn = storage.db()
        try:
            subscribers.add(conn, "777", role="member", title="Ваня")
            subscribers.add(conn, "999", role="pending")
        finally:
            conn.close()
        self.login()
        people = {man["chat"]: man for man in self.tools()["readers"]}
        self.assertEqual(people[OWNER]["role"], "owner")
        self.assertEqual(people["777"]["title"], "Ваня")
        self.assertEqual(people["999"]["role"], "pending")
        self.assertFalse(people["777"]["paused"])
        self.assertIn("умолчанию", people["777"]["own"])

    def test_personal_settings_of_a_reader_are_shown(self):
        conn = storage.db()
        try:
            subscribers.add(conn, "777", role="member", title="Ваня")
            subscribers.set_field(conn, "777", "send_at", "08:30")
        finally:
            conn.close()
        self.login()
        people = {man["chat"]: man for man in self.tools()["readers"]}
        self.assertIn("08:30", people["777"]["own"])

    def test_timezone_comes_along(self):
        self.login()
        self.assertTrue(self.tools()["tz"])

    def test_llm_spend_is_for_the_owner_only(self):
        """Расход и имена моделей — только владельцу: в ленте и на странице
        гостя их нет, а сами имена приходят из базы, не из кода страницы."""
        conn = storage.db()
        try:
            conn.execute("DELETE FROM model_spend")
            conn.execute("INSERT INTO model_spend VALUES (?,?,?,?,?,?)",
                         (spend.today(), "secret-paid-model", 3, 900, 100, 0.25))
            conn.commit()
        finally:
            conn.close()
        names = [m["name"] for m in self.ask("/api/news")[1].get("llm", {})
                 .get("models", [])]
        self.assertEqual(names, [])
        self.assertNotIn("secret-paid-model", json.dumps(self.ask("/api/news")[1]))
        self.assertNotIn("secret-paid-model", self.raw("/")[2])
        self.login()
        llm = self.tools()["llm"]
        self.assertEqual([p["id"] for p in llm["periods"]], ["day", "week", "month"])
        self.assertEqual(llm["models"], [{"name": "secret-paid-model", "calls": 3,
                                          "tokens": 1000, "cost": 0.25,
                                          "share": {"day": 100.0, "week": 100.0,
                                                    "month": 100.0},
                                          "windows": {"day": {"calls": 3, "tokens": 1000, "cost": 0.25}, "week": {"calls": 3, "tokens": 1000, "cost": 0.25},
                                                      "month": {"calls": 3, "tokens": 1000, "cost": 0.25}}}])
        self.assertNotIn("secret-paid-model", self.raw("/")[2])


class TestFeedList(WebCase):
    """Источники в настройках: откуда бот берёт новости — список для чтения.

    Владелец видит и сам список, и состояние каждой ленты: сбоит она,
    молчит или отвечает. Править отсюда нечего — на это есть /feed в чате.
    """

    def setUp(self):
        WebCase.setUp(self)
        self.forget_health()

    def tearDown(self):
        self.forget_health()
        userprofiles.write({})
        userprofiles.apply()
        WebCase.tearDown(self)

    def forget_health(self):
        conn = storage.db()
        try:
            conn.execute("DELETE FROM health")
            conn.commit()
        finally:
            conn.close()

    def health(self, source_id, **fields):
        """Строка о состоянии источника — как её пишет обход фидов."""
        fields.setdefault("fails", 0)
        columns = ", ".join(fields)
        conn = storage.db()
        try:
            conn.execute("INSERT OR REPLACE INTO health(source_id, %s) "
                         "VALUES (?%s)" % (columns, ",?" * len(fields)),
                         [source_id] + list(fields.values()))
            conn.commit()
        finally:
            conn.close()

    def feeds(self):
        self.login()
        return self.ask("/api/tools")[1]["feeds"]

    def find(self, data, source_id, topic="ai"):
        for group in data["groups"]:
            if group["id"] != topic:
                continue
            for feed in group["feeds"]:
                if feed["id"] == source_id:
                    return feed
        return None

    def test_needs_password(self):
        """Список источников — служебное: гостю его не отдают."""
        self.assertEqual(self.ask("/api/tools")[0], 401)

    def test_sections_and_their_feeds_are_listed(self):
        data = self.feeds()
        names = {group["id"] for group in data["groups"]}
        self.assertIn("ai", names)
        feed = self.find(data, "openai")
        self.assertEqual(feed["url"], "https://openai.com/news/rss.xml")
        self.assertEqual(feed["host"], "openai.com")
        self.assertEqual(feed["tier"], 1)
        self.assertEqual(feed["category"], "labs")
        self.assertFalse(feed["custom"])

    def test_totals_count_every_feed_once(self):
        """Один и тот же источник в двух разделах — это один источник."""
        userprofiles.add_feed("ai", "https://example.com/rss")
        userprofiles.add_feed("dev", "https://example.com/rss")
        data = self.feeds()
        seen = {feed["id"] for group in data["groups"] for feed in group["feeds"]}
        self.assertEqual(data["total"], len(seen))
        self.assertEqual(data["total"],
                         sum(group["count"] for group in data["groups"]) - 1)

    def test_working_source_tells_when_it_answered(self):
        self.health("openai", ok_at=now_iso(), last_count=4)
        feed = self.find(self.feeds(), "openai")
        self.assertEqual(feed["state"], "ok")
        self.assertIn("4", feed["note"])
        self.assertTrue(feed["when"])

    def test_broken_source_shows_the_error(self):
        self.health("openai", err="HTTP 403", err_at=now_iso(), fails=2)
        feed = self.find(self.feeds(), "openai")
        self.assertEqual(feed["state"], "fail")
        self.assertIn("HTTP 403", feed["note"])
        self.assertEqual(self.feeds()["bad"], 1)

    def test_muted_source_is_told_apart_from_a_stumble(self):
        """После mute_after_fails сбоев источник сутки не опрашивается —
        и в списке это видно, иначе непонятно, почему из него тихо."""
        self.health("openai", err="таймаут", err_at=now_iso(),
                    fails=CFG["mute_after_fails"] + 2)
        feed = self.find(self.feeds(), "openai")
        self.assertEqual(feed["state"], "muted")
        self.assertIn("отключён", feed["note"])

    def test_quiet_source_is_visible(self):
        """Фид отвечает двухсоткой и не отдаёт ничего — беда молчаливая."""
        self.health("openai", ok_at=now_iso(),
                    empty=CFG["quiet_after_empty"] + 1, empty_at=now_iso())
        feed = self.find(self.feeds(), "openai")
        self.assertEqual(feed["state"], "quiet")
        self.assertIn("пусто", feed["note"])
        self.assertEqual(self.feeds()["bad"], 1)

    def test_unpolled_source_says_so(self):
        feed = self.find(self.feeds(), "openai")
        self.assertEqual(feed["state"], "new")
        self.assertEqual(self.feeds()["bad"], 0)

    def test_own_source_is_marked(self):
        userprofiles.add_feed("ai", "https://example.com/rss", 1, "labs")
        feed = self.find(self.feeds(), "example")
        self.assertTrue(feed["custom"])

    def test_password_in_a_feed_address_is_hidden(self):
        """Ссылку с ключом внутри показывать нельзя даже владельцу: страницу
        открывают на людях, а скриншот живёт дольше ключа."""
        userprofiles.add_feed(
            "ai", "https://example.com/rss?api_key=sk-secret-value-42")  # nd-redact: allow
        feed = self.find(self.feeds(), "example")
        self.assertNotIn("sk-secret-value-42", json.dumps(feed))  # nd-redact: allow


class TestButtons(WebCase):
    """Кнопки 👍/👎/🔖 под карточками — единственное, что страница меняет."""

    def press(self, data):
        return self.ask("/api/react", {"data": data})

    def test_thumbs_up_is_recorded(self):
        self.login()
        _code, body = self.press("fb:up:hash1")
        self.assertIn("👍", body["toast"])
        self.assertTrue(body["pressed"]["up"])
        conn = storage.db()
        try:
            row = conn.execute("SELECT verdict FROM feedback WHERE chat_id=? AND "
                               "url_hash='hash1'", (OWNER,)).fetchone()
        finally:
            conn.close()
        self.assertEqual(row["verdict"], feedback.UP)

    def test_thumbs_down_replaces_thumbs_up(self):
        self.login()
        self.press("fb:up:hash2")
        _code, body = self.press("fb:down:hash2")
        self.assertFalse(body["pressed"]["up"])
        self.assertTrue(body["pressed"]["down"])

    def test_bookmark_toggles(self):
        self.login()
        _code, body = self.press("fb:save:hash3")
        self.assertTrue(body["pressed"]["save"])
        _code, body = self.press("fb:save:hash3")
        self.assertFalse(body["pressed"]["save"])

    def test_press_needs_password(self):
        code, _body = self.press("fb:up:hash5")
        self.assertEqual(code, 401)

    def test_garbage_press_is_ignored(self):
        self.login()
        code, body = self.press("что-то не то")
        self.assertEqual(code, 200)
        self.assertEqual(body["toast"], "")

    def test_signup_press_does_nothing(self):
        """Заявки одобряет владелец в чате: страница чужие подписки не трогает."""
        conn = storage.db()
        subscribers.add(conn, "777", role="pending")
        conn.close()
        self.login()
        _code, body = self.press("sub:ok:777")
        self.assertEqual(body["toast"], "")
        conn = storage.db()
        try:
            self.assertEqual(subscribers.get(conn, "777")["role"], "pending")
        finally:
            conn.close()


class TestNews(WebCase):
    """Лента новостей: то, ради чего страница перестала быть чатом."""

    def setUp(self):
        WebCase.setUp(self)
        self.delivered("h1", "В Иране заявили о проходе через пролив", "ria",
                       "incidents", 8.4, "Тегеран ответил на заявление США.",
                       "https://ria.ru/one", minute=1)
        self.delivered("h2", "Переговоры по Украине: главы МИД встретятся",
                       "interfax", "politics", 7.8,
                       "Экстренная встреча 18 августа.",
                       "https://www.interfax.ru/two", minute=2)
        self.delivered("h3", "Иран и нефть: цены пошли вверх", "rbc", "economy",
                       7.1, "", "https://rbc.ru/three", minute=3)
        # запись без раздела: так выглядит история, собранная до обновления
        self.delivered("h4", "Apple представила новые MacBook", "theverge",
                       "", 0.0, "", "https://www.theverge.com/four", minute=4)

    def news(self, params=""):
        return self.ask("/api/news" + params)[1]

    def test_news_opens_without_password(self):
        """Лента — это и есть сайт: за ней приходят без пароля."""
        code, body = self.ask("/api/news")
        self.assertEqual(code, 200)
        self.assertEqual(len(body["items"]), 4)

    def test_cards_carry_section_source_and_score(self):
        self.login()
        items = self.news()["items"]
        self.assertEqual(len(items), 4)
        first = items[0]                       # свежая новость идёт первой
        self.assertEqual(first["hash"], "h4")
        card = [i for i in items if i["hash"] == "h1"][0]
        self.assertEqual(card["section"], "incidents")
        self.assertEqual(card["label"], profiles.title("incidents"))
        self.assertEqual(card["source"], "ria.ru")     # домен, а не source_id
        self.assertEqual(card["score"], 8.4)
        self.assertIn("Тегеран", card["summary"])
        self.assertTrue(card["tone"])

    def test_card_carries_the_text_of_the_news(self):
        """Превью — это заголовок И текст: по одному заголовку новость не понять."""
        self.login()
        card = [i for i in self.news()["items"] if i["hash"] == "h1"][0]
        self.assertEqual(card["title"], "В Иране заявили о проходе через пролив")
        self.assertEqual(card["summary"], "Тегеран ответил на заявление США.")

    def test_card_without_a_summary_takes_it_from_the_material(self):
        """У записи до 3.5 сути нет — текст берём из самого материала."""
        self.material("h4", "Apple представила новые MacBook",
                      "Ноутбуки получили процессор M6 и поступят в продажу "
                      "на следующей неделе.")
        self.login()
        card = [i for i in self.news()["items"] if i["hash"] == "h4"][0]
        self.assertIn("M6", card["summary"])

    def test_long_text_is_cut_by_the_word(self):
        self.delivered("h9", "Длинная новость", "ria", "incidents", 7.0,
                       summary="Подробности события. " * 40, minute=9)
        self.login()
        card = [i for i in self.news()["items"] if i["hash"] == "h9"][0]
        self.assertLessEqual(len(card["summary"]), newsfeed.LEAD + 1)
        self.assertTrue(card["summary"].endswith("…"))
        self.assertNotIn("Подроб…", card["summary"])

    def test_search_looks_into_the_material_text(self):
        """Найтись должно и то, что видно в карточке, а лежит в материалах."""
        self.material("h4", "Apple представила новые MacBook",
                      "Ноутбуки получили процессор M6.")
        self.login()
        found = self.news("?q=" + urllib.parse.quote("процессор"))["items"]
        self.assertEqual([i["hash"] for i in found], ["h4"])

    def test_old_row_gets_its_section_from_the_source(self):
        """У истории до обновления раздела нет — берём его по источнику."""
        self.login()
        card = [i for i in self.news()["items"] if i["hash"] == "h4"][0]
        self.assertEqual(card["section"], sections.by_source("theverge"))
        self.assertTrue(card["section"])

    def test_section_filter(self):
        self.login()
        items = self.news("?section=incidents")["items"]
        self.assertEqual([i["hash"] for i in items], ["h1"])

    def test_section_filter_reaches_rows_without_a_section(self):
        self.login()
        topic = sections.by_source("theverge")
        items = self.news("?section=" + topic)["items"]
        self.assertIn("h4", [i["hash"] for i in items])

    def test_unknown_section_shows_everything(self):
        self.login()
        self.assertEqual(len(self.news("?section=no-such-thing")["items"]), 4)

    def test_filters_keep_several_sections_at_once(self):
        """Фильтры страницы: «только происшествия и экономика»."""
        self.login()
        body = self.news("?sections=incidents,economy")
        self.assertEqual(sorted(i["hash"] for i in body["items"]), ["h1", "h3"])
        self.assertEqual(body["sections"], ["incidents", "economy"])

    def test_filter_of_one_section_works_like_the_section_itself(self):
        self.login()
        items = self.news("?sections=incidents")["items"]
        self.assertEqual([i["hash"] for i in items], ["h1"])

    def test_filters_reach_rows_without_a_section(self):
        """У старых записей раздела нет — фильтр находит их по источнику."""
        self.login()
        topic = sections.by_source("theverge")
        items = self.news("?sections=" + topic + ",politics")["items"]
        self.assertEqual(sorted(i["hash"] for i in items), ["h2", "h4"])

    def test_filters_understand_human_names(self):
        """Плашки шлют идентификаторы, но руками можно набрать и по-русски."""
        self.login()
        found = self.news("?sections=" + urllib.parse.quote("политика"))["items"]
        self.assertEqual([i["hash"] for i in found], ["h2"])

    def test_unknown_names_drop_out_of_the_filter(self):
        self.login()
        body = self.news("?sections=politics,no-such-thing")
        self.assertEqual([i["hash"] for i in body["items"]], ["h2"])
        self.assertEqual(body["sections"], ["politics"])

    def test_empty_filter_shows_everything(self):
        self.login()
        body = self.news("?sections=")
        self.assertEqual(len(body["items"]), 4)
        self.assertEqual(body["sections"], [])

    def test_open_section_beats_the_filters(self):
        """Читатель зашёл в раздел — показываем раздел, а не набор плашек."""
        self.login()
        body = self.news("?section=politics&sections=incidents,economy")
        self.assertEqual([i["hash"] for i in body["items"]], ["h2"])
        self.assertEqual(body["section"], "politics")

    def test_filters_work_together_with_search(self):
        self.login()
        found = self.news("?sections=incidents,economy&q=" +
                          urllib.parse.quote("иран"))["items"]
        self.assertEqual(sorted(i["hash"] for i in found), ["h1", "h3"])
        narrow = self.news("?sections=economy&q=" +
                           urllib.parse.quote("иран"))["items"]
        self.assertEqual([i["hash"] for i in narrow], ["h3"])

    def test_search_ignores_case_in_russian(self):
        """LOWER() в SQLite кириллицу не знает — поиск обязан знать."""
        self.login()
        found = self.news("?q=" + urllib.parse.quote("иран"))["items"]
        self.assertEqual(sorted(i["hash"] for i in found), ["h1", "h3"])

    def test_search_looks_into_summary_and_source(self):
        self.login()
        self.assertEqual([i["hash"] for i in
                          self.news("?q=" + urllib.parse.quote("Тегеран"))["items"]],
                         ["h1"])
        self.assertEqual([i["hash"] for i in self.news("?q=interfax")["items"]],
                         ["h2"])

    def test_search_finds_other_forms_of_the_word(self):
        """«Иране» и «Иран» — одна новость: искать по падежам читатель не обязан."""
        self.login()
        found = self.news("?q=" + urllib.parse.quote("Иране"))["items"]
        self.assertEqual(sorted(i["hash"] for i in found), ["h1", "h3"])
        # и наоборот: плашка «Иран» из популярных тем находит «в Иране»
        found = self.news("?q=" + urllib.parse.quote("Ирана"))["items"]
        self.assertEqual(sorted(i["hash"] for i in found), ["h1", "h3"])

    def test_search_words_narrow_the_answer(self):
        self.login()
        found = self.news("?q=" + urllib.parse.quote("иран нефть"))["items"]
        self.assertEqual([i["hash"] for i in found], ["h3"])

    def test_nothing_found_is_not_an_error(self):
        self.login()
        body = self.news("?q=" + urllib.parse.quote("криптовалюты"))
        self.assertEqual(body["items"], [])
        self.assertFalse(body["more"])

    def test_show_more_pages_through_the_history(self):
        for n in range(25):
            self.delivered("p%d" % n, "Новость номер %d" % n, "ria", "incidents",
                           6.0, minute=10 + n)
        self.login()
        first = self.news()
        self.assertEqual(len(first["items"]), 20)
        self.assertTrue(first["more"])
        second = self.news("?offset=20")
        self.assertEqual(len(second["items"]), 9)       # 25 плюс четыре из setUp
        self.assertFalse(second["more"])
        # страницы не пересекаются
        self.assertFalse(set(i["hash"] for i in first["items"]) &
                         set(i["hash"] for i in second["items"]))

    def test_panels_come_with_the_first_page_only(self):
        self.login()
        self.assertIn("side", self.news())
        self.assertNotIn("side", self.news("?offset=20"))

    def test_menu_counts_sections(self):
        self.login()
        menu = self.news()["side"]["menu"]
        home = menu[0]
        self.assertEqual(home["id"], "")
        self.assertEqual(home["count"], 4)
        found = [m for m in menu if m["id"] == "incidents"]
        self.assertEqual(found[0]["count"], 1)

    def test_popular_sources_carry_the_rating(self):
        self.delivered("h5", "Ещё одна новость РИА", "ria", "incidents", 9.0,
                       url="https://ria.ru/five", minute=5)
        self.login()
        sources = self.news()["side"]["sources"]
        top = sources[0]
        self.assertEqual(top["name"], "ria.ru")
        self.assertEqual(top["count"], 2)
        self.assertEqual(top["rating"], 8.7)            # среднее 8.4 и 9.0

    def test_popular_topics_are_words_from_headlines(self):
        self.login()
        words = [t["word"] for t in self.news()["side"]["topics"]]
        self.assertIn("Иран", words)                    # встречается дважды
        self.assertNotIn("новые", words)                # служебное слово

    def test_saved_view_shows_bookmarks(self):
        self.login()
        self.ask("/api/react", {"data": "fb:save:h2"})
        items = self.news("?view=saved")["items"]
        self.assertEqual([i["hash"] for i in items], ["h2"])
        self.assertTrue(items[0]["saved"])
        # раздел и суть подтянулись из истории, а не потерялись
        self.assertEqual(items[0]["section"], "politics")
        self.assertIn("Экстренная", items[0]["summary"])

    def test_bookmark_removed_leaves_the_saved_view(self):
        self.login()
        self.ask("/api/react", {"data": "fb:save:h2"})
        self.ask("/api/react", {"data": "fb:save:h2"})
        self.assertEqual(self.news("?view=saved")["items"], [])

    def test_liked_view_shows_only_thumbs_up(self):
        self.login()
        self.ask("/api/react", {"data": "fb:up:h1"})
        self.ask("/api/react", {"data": "fb:down:h3"})
        items = self.news("?view=liked")["items"]
        self.assertEqual([i["hash"] for i in items], ["h1"])
        self.assertEqual(items[0]["verdict"], "up")

    def test_pressed_state_shows_on_the_cards(self):
        self.login()
        self.ask("/api/react", {"data": "fb:save:h1"})
        card = [i for i in self.news()["items"] if i["hash"] == "h1"][0]
        self.assertTrue(card["saved"])
        self.assertEqual(card["verdict"], "")

    def test_other_readers_history_is_not_shown(self):
        self.delivered("z1", "Чужая новость", "ria", "incidents", 7.0,
                       minute=9, chat="999")
        self.login()
        self.assertNotIn("z1", [i["hash"] for i in self.news()["items"]])

    def test_unknown_view_falls_back_to_the_feed(self):
        self.login()
        body = self.news("?view=whatever")
        self.assertEqual(body["view"], "news")
        self.assertEqual(len(body["items"]), 4)

    def test_state_says_when_the_sources_were_read(self):
        conn = storage.db()
        storage.meta_set(conn, "last_collect", "2026-08-17T15:27:00+00:00")
        conn.close()
        self.login()
        self.assertRegex(self.news()["state"]["collected"], r"^\d{2}:\d{2}$")


class TestMineFirst(WebCase):
    """«Мои темы» из Telegram — порядок и на сайте: их новости открывают день."""

    news = TestNews.news

    def setUp(self):
        TestNews.setUp(self)            # та же лента из четырёх новостей
        conn = storage.db()
        try:
            subscribers.set_field(conn, OWNER, "favorites", "economy,incidents")
            # «своя» новость позавчерашнего дня: сегодняшние она не обгоняет
            conn.execute(
                "INSERT INTO sent(chat_id,url_hash,sig,title,url,source_id,"
                "category,section,headline,summary,score,breaking,digest_date,"
                "sent_at) VALUES (?,?,'',?,?,'ria','media','incidents',?,'',"
                "7.0,0,'2026-08-15','2026-08-15T12:00:00+00:00')",
                (OWNER, "h5", "Старая своя новость", "https://ria.ru/five",
                 "Старая своя новость"))
            conn.commit()
        finally:
            conn.close()

    def test_favorites_open_each_day(self):
        data = self.news()
        self.assertEqual(data["first"], ["economy", "incidents"])
        self.assertEqual([i["hash"] for i in data["items"]],
                         ["h3", "h1", "h4", "h2", "h5"])
        self.assertEqual([i["mine"] for i in data["items"]],
                         [True, True, False, False, True])

    def test_menu_starts_with_favorites(self):
        menu = [m["id"] for m in self.news()["side"]["menu"]]
        self.assertEqual(menu[1:3], ["economy", "incidents"])

    def test_filters_keep_the_order(self):
        data = self.news("?sections=politics,incidents")
        self.assertEqual([i["hash"] for i in data["items"]], ["h1", "h2", "h5"])

    def test_open_section_and_search_stay_by_time(self):
        data = self.news("?section=incidents")
        self.assertEqual(data["first"], [])
        self.assertEqual([i["hash"] for i in data["items"]], ["h1", "h5"])
        data = self.news("?q=" + urllib.parse.quote("Иран"))
        self.assertEqual(data["first"], [])
        self.assertEqual([i["hash"] for i in data["items"]], ["h3", "h1"])

    def test_paging_continues_the_same_order(self):
        conn = storage.db()
        try:
            first_page, more = newsfeed.page(conn, OWNER, limit=2,
                                             first=["economy", "incidents"])
            rest, _more = newsfeed.page(conn, OWNER, offset=2, limit=10,
                                        first=["economy", "incidents"])
            rows = list(first_page) + list(rest)
        finally:
            conn.close()
        self.assertTrue(more)
        self.assertEqual([r["url_hash"] for r in rows],
                         ["h3", "h1", "h4", "h2", "h5"])

    def test_without_favorites_the_feed_is_by_time(self):
        conn = storage.db()
        try:
            subscribers.set_field(conn, OWNER, "favorites", "")
        finally:
            conn.close()
        data = self.news()
        self.assertEqual(data["first"], [])
        self.assertEqual([i["hash"] for i in data["items"]],
                         ["h4", "h3", "h2", "h1", "h5"])
        self.assertFalse(any(i["mine"] for i in data["items"]))


class TestFeedDays(WebCase):
    """День новости считает сервер, а не браузер: часовой пояс задаёт бот."""

    def marks(self):
        _code, data = self.ask("/api/news")
        return [(card["day"], card["dayName"]) for card in data["items"]]

    def test_today_and_yesterday_are_named(self):
        now = to_local(datetime.now(timezone.utc))
        self.at_hour("d1", "Сегодняшняя новость", now)
        self.at_hour("d2", "Вчерашняя новость", now - timedelta(days=1))
        names = dict((day, name) for day, name in self.marks())
        self.assertIn("Сегодня", names.values())
        self.assertIn("Вчера", names.values())

    def test_an_older_day_is_named_by_its_date(self):
        when = to_local(datetime.now(timezone.utc)) - timedelta(days=5)
        self.at_hour("d3", "Позавчерашняя и раньше", when)
        found = [name for day, name in self.marks() if day == when.date().isoformat()]
        self.assertEqual(found, ["%d %s" % (when.day, render.MONTHS[when.month - 1])])

    def test_news_of_one_day_share_a_mark(self):
        # полдень, а не «сейчас минус двое суток»: вторая новость на три часа
        # раньше первой, и ночью такая пара перескакивала через полночь — тест
        # падал с часу до трёх ночи по поясу бота и проходил всё остальное время
        when = (to_local(datetime.now(timezone.utc)) - timedelta(days=2)
                ).replace(hour=12, minute=0, second=0, microsecond=0)
        self.at_hour("d4", "Первая", when)
        self.at_hour("d5", "Вторая", when - timedelta(hours=3))
        days = {day for day, _name in self.marks()}
        self.assertEqual(len(days), 1)

    def test_every_card_carries_the_time_it_came(self):
        """По нему страница отмечает, что пришло с прошлого захода."""
        self.at_hour("d6", "Новость", to_local(datetime.now(timezone.utc)))
        _code, data = self.ask("/api/news")
        self.assertTrue(data["items"][0]["iso"])

    def at_hour(self, url_hash, title, when):
        """`when` — МЕСТНОЕ время читателя, а в базе `sent_at` лежит в UTC:
        так его пишет бот (`now_iso`) и так же разбирает обратно страница.

        Раньше сюда клалось местное время как есть, и страница перечитывала
        его как UTC — прибавляя пояс второй раз. В Риге (UTC+3) всё, что
        отправлено после девяти вечера, уезжало на сутки вперёд, и тест
        «Сегодня и Вчера названы» падал вечером, а утром проходил.
        """
        now = datetime.now(timezone.utc)
        stamp = (when - (to_local(now) - now.replace(tzinfo=None))
                 ).replace(tzinfo=timezone.utc)
        conn = storage.db()
        try:
            conn.execute(
                "INSERT OR REPLACE INTO sent(chat_id,url_hash,sig,title,url,"
                "source_id,category,section,headline,summary,digest_date,sent_at)"
                " VALUES (?,?,?,?,?,?,'media','ai',?,'',?,?)",
                (OWNER, url_hash, "", title, "https://example.com/" + url_hash,
                 "theverge", title, when.date().isoformat(), stamp.isoformat()))
            conn.commit()
        finally:
            conn.close()


class TestRss(WebCase):
    """Лента для чужой читалки: то же, что видит гость, и ничего сверх."""

    def setUp(self):
        WebCase.setUp(self)
        self.delivered("r1", "Землетрясение магнитудой 7,1 на Хонсю", "bbc",
                       section="science", score=9.0,
                       summary="Толчки в 40 км от побережья.")
        self.delivered("r2", "Nvidia представила ускоритель Rubin", "verge",
                       section="ai", score=7.0, summary="Восемь тысяч ядер.")

    def feed(self, path="/rss"):
        code, ctype, body = self.raw(path)
        self.assertEqual(code, 200)
        self.assertEqual(ctype, "application/rss+xml")
        return body

    def parsed(self, path="/rss"):
        return ET.fromstring(self.feed(path))

    def test_the_channel_is_named_like_the_page(self):
        self.assertEqual(self.parsed().find("channel/title").text, "Hunter News")

    def test_a_guest_gets_the_feed_without_a_password(self):
        titles = [node.text for node in self.parsed().findall(".//item/title")]
        self.assertIn("Землетрясение магнитудой 7,1 на Хонсю", titles)
        self.assertIn("Nvidia представила ускоритель Rubin", titles)

    def test_a_section_narrows_the_feed(self):
        items = self.parsed("/rss?section=" + urllib.parse.quote("наука"))
        titles = [node.text for node in items.findall(".//item/title")]
        self.assertEqual(titles, ["Землетрясение магнитудой 7,1 на Хонсю"])

    def test_a_query_narrows_the_feed(self):
        items = self.parsed("/rss?q=" + urllib.parse.quote("nvidia"))
        titles = [node.text for node in items.findall(".//item/title")]
        self.assertEqual(titles, ["Nvidia представила ускоритель Rubin"])

    def test_every_item_has_a_stable_id_and_a_date(self):
        for item in self.parsed().findall(".//item"):
            self.assertTrue((item.findtext("guid") or "").strip())
            self.assertTrue((item.findtext("pubDate") or "").strip())

    def test_a_control_character_does_not_break_the_document(self):
        """Заголовок из чужого фида бывает каким угодно — лента должна остаться
        разбираемой."""
        self.delivered("r3", "Сбой\x0bв ленте", "reuters", section="ai")
        self.assertEqual(len(self.parsed().findall(".//item")), 3)

    def test_the_host_header_is_not_trusted(self):
        """Host приходит от клиента: не похож на хост — ссылки в ленте нет."""
        code, _ctype, body = self.raw("/rss", {"Host": 'zlo"><script>'})
        self.assertEqual(code, 200)
        self.assertNotIn("zlo", body)
        # ссылки на саму страницу нет вовсе: подставить туда чужую строку было
        # бы хуже, чем обойтись без неё. У самих новостей ссылки при этом свои
        channel = ET.fromstring(body).find("channel")
        self.assertIsNone(channel.find("link"))
        self.assertTrue(channel.findall("item/link"))

    def test_nothing_administrative_leaks_into_the_feed(self):
        body = self.feed()
        for secret in (TOKEN, OWNER, "subscribers", "web_token"):
            self.assertNotIn(secret, body)


class TestAppManifest(WebCase):
    """Манифест и значок: страница ставится на телефон как приложение."""

    def test_the_manifest_is_open_to_everyone(self):
        code, ctype, body = self.raw("/manifest.webmanifest")
        self.assertEqual(code, 200)
        self.assertEqual(ctype, "application/manifest+json")
        data = json.loads(body)
        self.assertEqual(data["name"], "Hunter News")
        self.assertEqual(data["start_url"], "/")
        self.assertEqual(data["display"], "standalone")
        self.assertTrue(data["icons"])

    def test_the_icon_is_served(self):
        code, ctype, body = self.raw("/icon.svg")
        self.assertEqual(code, 200)
        self.assertEqual(ctype, "image/svg+xml")
        self.assertIn("<svg", body)

    def test_the_page_offers_both_of_them(self):
        _code, page = self.ask("/")
        self.assertIn('rel="manifest"', page)
        self.assertIn('type="application/rss+xml"', page)

    def test_the_policy_allows_the_manifest_and_the_icon(self):
        """Иначе телефон молча не поставит значок, а браузер не скажет почему."""
        self.assertIn("manifest-src 'self'", web.CSP)
        self.assertIn("img-src 'self' data:", web.CSP)


class TestSearchIndex(WebCase):
    """Поиск идёт через FTS5, а без него — перебором, и ответ один и тот же.

    Один и тот же набор запросов прогоняется дважды: с индексом и без него.
    Разойдись они — читатель заметил бы это раньше нас.
    """

    #: запрос -> что должно найтись. Падежи, регистр, два слова подряд,
    #: текст материала, источник и домен — всё, за чем ходят в поиск
    CASES = (
        ("иран", ["s1", "s2"]),
        ("Иране", ["s1", "s2"]),
        ("ИРАНА", ["s1", "s2"]),
        ("ормузский", ["s1"]),
        ("Тегеран", ["s1"]),
        ("иран нефть", ["s2"]),
        ("процессор", ["s3"]),
        ("interfax", ["s2"]),
        ("ria.ru", ["s1"]),
        ("криптовалюты", []),
    )

    def setUp(self):
        WebCase.setUp(self)
        self.delivered("s1", "В Иране заявили о проходе через Ормузский пролив",
                       "ria", "incidents", 8.4, "Тегеран ответил на заявление "
                       "США.", "https://ria.ru/one", minute=1)
        self.delivered("s2", "Нефть подорожала из-за Ирана", "interfax",
                       "economy", 7.1, "Баррель прибавил три процента.",
                       "https://www.interfax.ru/two", minute=2)
        # запись до 3.5: сути в истории нет, текст карточки лежит в материале
        self.delivered("s3", "Apple представила новые MacBook", "theverge",
                       "hardware", 0.0, "", "https://www.theverge.com/three",
                       minute=3, headline="")
        self.material("s3", "Apple представила новые MacBook",
                      "Ноутбуки получили процессор M6.")

    def found(self, query, params=""):
        body = self.ask("/api/news?q=" + urllib.parse.quote(query) + params)[1]
        return sorted(item["hash"] for item in body["items"])

    def indexed(self):
        conn = storage.db()
        try:
            return conn.execute(
                "SELECT COUNT(*) c FROM sent_fts").fetchone()["c"]
        finally:
            conn.close()

    # -------------------------------------------------------------- с индексом
    def test_index_is_available_and_filled(self):
        conn = storage.db()
        try:
            self.assertTrue(storage.searchable(conn))
        finally:
            conn.close()
        self.assertEqual(self.indexed(), 3)

    def test_search_goes_through_the_index(self):
        for query, expected in self.CASES:
            with self.subTest(query=query):
                self.assertEqual(self.found(query), expected)

    def test_index_does_not_read_the_whole_history(self):
        """Ради чего всё затевалось: поиск больше не перебирает историю.

        Строк в истории больше, чем поиск согласен прочитать перебором, —
        и всё равно находится ровно то, что нужно.
        """
        saved = newsfeed.SEARCH_ROWS
        newsfeed.SEARCH_ROWS = 1                  # перебор нашёл бы одну строку
        try:
            self.assertEqual(self.found("иран"), ["s1", "s2"])
        finally:
            newsfeed.SEARCH_ROWS = saved

    def test_index_follows_the_history(self):
        """Новость пришла, ушла, поменялась — индекс идёт следом."""
        self.delivered("s4", "Ормузский пролив снова закрыт", "ria",
                       "incidents", 8.0, "Судоходство остановлено.", minute=4)
        self.assertEqual(self.found("ормузский"), ["s1", "s4"])

        conn = storage.db()
        try:
            newsfeed.remember(conn, OWNER, [{"hash": "s4",
                                             "title": "Пролив снова закрыт",
                                             "summary": "Танкеры ждут."}])
        finally:
            conn.close()
        self.assertEqual(self.found("судоходство"), [])   # прежней сути нет
        self.assertEqual(self.found("танкеры"), ["s4"])

        conn = storage.db()
        try:
            conn.execute("DELETE FROM sent WHERE url_hash='s4'")
            conn.commit()
        finally:
            conn.close()
        self.assertEqual(self.found("танкеры"), [])
        self.assertEqual(self.indexed(), 3)

    def test_index_follows_the_material(self):
        """Текст материала — часть карточки, значит, и часть индекса."""
        self.material("s3", "Apple представила новые MacBook",
                      "Ноутбуки получили экран mini-LED.")
        self.assertEqual(self.found("процессор"), [])
        self.assertEqual(self.found("экран"), ["s3"])
        conn = storage.db()
        try:
            conn.execute("DELETE FROM items WHERE url_hash='s3'")
            conn.commit()
        finally:
            conn.close()
        self.assertEqual(self.found("экран"), [])
        self.assertEqual(self.found("MacBook"), ["s3"])

    def test_filters_and_paging_still_belong_to_the_database(self):
        for number in range(25):
            self.delivered("p%d" % number, "Иран: новость номер %d" % number,
                           "rbc", "economy", 6.0, minute=10 + number)
        first = self.ask("/api/news?q=" + urllib.parse.quote("иран"))[1]
        self.assertEqual(len(first["items"]), 20)
        self.assertTrue(first["more"])
        second = self.ask("/api/news?offset=20&q=" +
                          urllib.parse.quote("иран"))[1]
        self.assertEqual(len(second["items"]), 7)     # 25 плюс s1 и s2
        self.assertFalse(second["more"])
        self.assertFalse({i["hash"] for i in first["items"]} &
                         {i["hash"] for i in second["items"]})
        self.assertEqual(self.found("иран", "&sections=incidents"), ["s1"])

    #: запросы, в которых для FTS5 есть синтаксис, а для читателя — буквы
    TRICKY = ("???", 'иран "', "ria.ru", "AND")

    def test_punctuation_in_a_query_is_not_an_error(self):
        """Кавычки и скобки для FTS5 — синтаксис, а читатель набирает что
        придётся. Ответ должен получиться тот же, что и без индекса."""
        with_index = {query: self.found(query) for query in self.TRICKY}
        self.without_fts5()
        self.assertEqual({query: self.found(query) for query in self.TRICKY},
                         with_index)

    # --------------------------------------------------------------- без него
    def test_without_the_index_the_answers_are_the_same(self):
        """FTS5 в сборке нет — поиск остаётся прежним, перебором."""
        self.without_fts5()
        conn = storage.db()
        try:
            self.assertFalse(storage.searchable(conn))
        finally:
            conn.close()
        for query, expected in self.CASES:
            with self.subTest(query=query):
                self.assertEqual(self.found(query), expected)

    def test_without_the_index_the_history_is_still_written(self):
        self.without_fts5()
        self.delivered("s5", "Ормузский пролив снова закрыт", "ria",
                       "incidents", 8.0, "Судоходство остановлено.", minute=5)
        self.assertEqual(self.found("ормузский"), ["s1", "s5"])

    def without_fts5(self):
        """Сборка SQLite без FTS5: индекс не заводится, триггеры снимаются."""
        saved = storage.SEARCH_SCHEMA
        storage.SEARCH_SCHEMA = ("CREATE VIRTUAL TABLE IF NOT EXISTS "
                                 "нет_такого USING fts_которого_нет(text);")
        self.addCleanup(setattr, storage, "SEARCH_SCHEMA", saved)
        # схема идёт один раз на процесс: «сборку без FTS5» она увидит только
        # при новом запуске, а следующему тесту индекс надо завести заново
        key = str(storage.DB_FILE)
        storage._ready.discard(key)
        self.addCleanup(storage._ready.discard, key)
        storage.db().close()


class TestUrgent(WebCase):
    """Срочное в ленте: карточка должна отличаться от плановой новости."""

    def setUp(self):
        WebCase.setUp(self)
        self.delivered("u1", "Землетрясение у берегов Японии", "ria",
                       "incidents", 9.1, "Магнитуда 7,4.",
                       "https://ria.ru/quake", minute=1, breaking=1)
        self.delivered("p1", "Apple представила новые MacBook", "theverge",
                       "hardware", 6.2, "Новый чип.",
                       "https://www.theverge.com/mac", minute=2)

    def news(self, params=""):
        return self.ask("/api/news" + params)[1]

    def test_urgent_card_is_marked(self):
        self.login()
        cards = {i["hash"]: i for i in self.news()["items"]}
        self.assertTrue(cards["u1"]["breaking"])

    def test_ordinary_card_is_not_marked(self):
        self.login()
        cards = {i["hash"]: i for i in self.news()["items"]}
        self.assertFalse(cards["p1"]["breaking"])

    def test_mark_survives_in_bookmarks(self):
        """Закладка и оценка тянут строку из истории — метка тянется вместе."""
        self.login()
        self.ask("/api/react", {"data": "fb:save:u1"})
        self.assertTrue(self.news("?view=saved")["items"][0]["breaking"])

    def test_mark_survives_in_favourites(self):
        self.login()
        self.ask("/api/react", {"data": "fb:up:u1"})
        self.assertTrue(self.news("?view=liked")["items"][0]["breaking"])

    def test_old_row_without_the_column_is_ordinary(self):
        """История, собранная до появления метки, срочной не становится."""
        self.assertFalse(newsfeed.urgent({"title": "Без колонки"}))


class TestNewsLanguage(WebCase):
    """Лента на языке читателя — чем бы ни закончилась сборка выпуска.

    Модель подменена: проверяется не качество перевода, а то, что английская
    карточка вообще замечена, переведена один раз и осела в истории.
    """

    ENGLISH = "Boot Option Submitted Ahead Of Linux Kernel Release"
    LEAD = "A last minute pull request was submitted for the new boot option."
    #: чем «переводит» подменённая модель: номер говорит, какую строку она
    #: получила, а кириллицы в ответе достаточно, чтобы он сошёл за перевод
    RUSSIAN = "Русский текст строки номер %d"

    def setUp(self):
        WebCase.setUp(self)
        self.asked = []
        self._real_translate = translate.translate_texts
        translate.translate_texts = self.fake

    def tearDown(self):
        translate.translate_texts = self._real_translate
        WebCase.tearDown(self)

    def fake(self, texts, language, **_kw):
        self.asked.append(list(texts))
        return ({i: self.RUSSIAN % i for i in range(len(texts))},
                {"in": 10, "out": 5})

    def english(self, url_hash="e1", headline=None):
        self.delivered(url_hash, self.ENGLISH, "phoronix", "hardware", 8.0,
                       summary=self.LEAD, minute=1, headline=headline)

    def items(self):
        return self.ask("/api/news")[1]["items"]

    def test_english_card_becomes_russian(self):
        self.english()
        self.login()
        card = self.items()[0]
        self.assertEqual(card["title"], self.RUSSIAN % 0)
        self.assertEqual(card["summary"], self.RUSSIAN % 1)

    def test_whole_page_costs_one_request(self):
        for n in range(5):
            self.delivered("e%d" % n, "%s %d" % (self.ENGLISH, n), "phoronix",
                           "hardware", 8.0, summary=self.LEAD, minute=n)
        self.login()
        self.items()
        self.assertEqual(len(self.asked), 1)

    def test_old_row_without_a_card_is_translated_too(self):
        """До 3.5 в истории лежал только заголовок из фида — и тот английский."""
        self.english(headline="")
        self.material("e1", self.ENGLISH, self.LEAD, "phoronix")
        self.login()
        card = self.items()[0]
        self.assertEqual(card["title"], self.RUSSIAN % 0)
        self.assertEqual(card["summary"], self.RUSSIAN % 1)

    def test_translation_settles_in_the_history(self):
        self.english()
        self.login()
        self.items()
        row = self.stored("e1")
        self.assertEqual(row["headline"], self.RUSSIAN % 0)
        self.assertEqual(row["summary"], self.RUSSIAN % 1)

    def test_second_visit_is_free(self):
        self.english()
        self.login()
        self.items()
        self.asked = []
        card = self.items()[0]
        self.assertEqual(self.asked, [])
        self.assertEqual(card["title"], self.RUSSIAN % 0)

    def test_search_finds_the_card_by_its_russian_words(self):
        """Перевод осел в истории — значит, и поиск теперь по-русски."""
        self.english()
        self.login()
        self.items()
        found = self.ask("/api/news?q=" + urllib.parse.quote("русская"))[1]["items"]
        self.assertEqual([i["hash"] for i in found], ["e1"])

    def test_russian_card_never_reaches_the_model(self):
        self.delivered("r1", "Ядро Linux получило новую опцию загрузки", "ria",
                       "hardware", 8.0, summary="Патч приняли перед релизом.",
                       minute=1)
        self.login()
        self.items()
        self.assertEqual(self.asked, [])

    def test_unreachable_model_leaves_the_card_readable(self):
        def broken(texts, language, **_kw):
            self.asked.append(list(texts))
            raise LLMError("модель недоступна")

        translate.translate_texts = broken
        self.english()
        self.login()
        card = self.items()[0]
        self.assertEqual(card["title"], self.ENGLISH)      # лента всё же открылась
        self.assertEqual(card["summary"], self.LEAD)

    def test_unreachable_model_is_not_asked_on_every_scroll(self):
        """Иначе каждая прокрутка ленты ждёт таймаутов и повторов."""
        def broken(texts, language, **_kw):
            self.asked.append(list(texts))
            raise LLMError("модель недоступна")

        translate.translate_texts = broken
        self.english()
        self.login()
        self.items()
        self.items()
        self.assertEqual(len(self.asked), 1)

    def test_line_the_model_refuses_is_not_paid_for_twice(self):
        """Строку вроде «Bump version to 4.7.2» модель вернёт как есть — и это
        не повод спрашивать её о том же на каждом показе ленты."""
        def partly(texts, language, **_kw):
            self.asked.append(list(texts))
            return ({i: (self.RUSSIAN % i if i == 0 else text)
                     for i, text in enumerate(texts)}, {"in": 1, "out": 1})

        translate.translate_texts = partly
        self.english()
        self.login()
        self.items()
        self.assertEqual(self.items()[0]["summary"], self.LEAD)
        self.assertEqual(len(self.asked), 1)

    def test_switch_off_stops_asking_the_model(self):
        CFG["translate"] = False
        try:
            self.english()
            self.login()
            card = self.items()[0]
        finally:
            CFG["translate"] = True
        self.assertEqual(self.asked, [])
        self.assertEqual(card["title"], self.ENGLISH)

    def test_cached_translation_works_without_the_model(self):
        """Кэш перевода — не роскошь: он закрывает почти всю ленту даром."""
        conn = storage.db()
        try:
            translate.remember(conn, [(self.ENGLISH, "Опция загрузки в ядре")])
        finally:
            conn.close()
        CFG["translate"] = False
        try:
            self.english()
            self.login()
            card = self.items()[0]
        finally:
            CFG["translate"] = True
        self.assertEqual(card["title"], "Опция загрузки в ядре")

    def test_bookmarks_speak_russian_too(self):
        self.english()
        self.login()
        self.ask("/api/react", {"data": "fb:save:e1"})
        card = self.ask("/api/news?view=saved")[1]["items"][0]
        self.assertEqual(card["title"], self.RUSSIAN % 0)


class TestBehindProxy(WebCase):
    """Страница за обратным прокси: TLS и настоящий адрес гостя — от него.

    Сам сервер шифровать не умеет: 443 и сертификат держит nginx
    (`digest.py site`), а сюда запрос доходит по http внутри машины. Что
    снаружи он был https, знает только прокси — и говорит заголовком.
    Верим ему, лишь когда владелец сам включил ND_WEB_PROXY: иначе те же
    заголовки пришлёт любой гость.
    """

    def setUp(self):
        WebCase.setUp(self)
        self.saved_proxy = CFG["web_proxy"]
        CFG["web_proxy"] = True

    def tearDown(self):
        CFG["web_proxy"] = self.saved_proxy
        WebCase.tearDown(self)

    def headers(self, path, body=None, headers=None):
        """Ответ вместе с заголовками: cookie здесь и проверяем."""
        data = json.dumps(body).encode("utf-8") if body is not None else None
        request = urllib.request.Request(self.base + path, data=data,
                                         method="POST" if data else "GET")
        request.add_header("Content-Type", "application/json")
        for name, value in (headers or {}).items():
            request.add_header(name, value)
        try:
            with urllib.request.urlopen(request, timeout=10) as res:
                return res.status, res.headers
        except urllib.error.HTTPError as exc:
            return exc.code, exc.headers

    def login_cookie(self, proto="https"):
        code, info = self.headers("/api/login", {"token": TOKEN},
                                  {"X-Forwarded-Proto": proto})
        self.assertEqual(code, 200)
        return info.get("Set-Cookie") or ""

    # -------------------------------------------------------------- cookie
    def test_cookie_of_a_tls_visit_is_marked_secure(self):
        # без Secure браузер отдаст её и по http — а по http ходить уже нечему
        self.assertIn("; Secure", self.login_cookie())

    def test_cookie_of_a_plain_visit_is_not(self):
        self.assertNotIn("Secure", self.login_cookie("http"))

    def test_logout_erases_the_same_cookie(self):
        self.cookie = self.login_cookie().split(";", 1)[0]
        code, info = self.headers("/api/logout", {},
                                  {"Cookie": self.cookie,
                                   "X-Forwarded-Proto": "https"})
        self.assertEqual(code, 200)
        self.assertIn("Max-Age=0", info.get("Set-Cookie"))
        self.assertIn("; Secure", info.get("Set-Cookie"))

    def test_only_the_first_proxy_in_the_chain_is_read(self):
        self.assertIn("; Secure", self.login_cookie("https, http"))

    # ----------------------------------------------------------------- RSS
    def test_feed_links_to_itself_by_https(self):
        code, _ctype, body = self.raw("/rss", {"Host": "news.example.org",
                                               "X-Forwarded-Proto": "https"})
        self.assertEqual(code, 200)
        self.assertIn("<link>https://news.example.org</link>", body)

    def test_the_forged_host_is_still_refused(self):
        _code, _ctype, body = self.raw("/rss", {"Host": 'zlo"><script>',
                                                "X-Forwarded-Proto": "https"})
        self.assertNotIn("zlo", body)

    # ------------------------------------------------------- адрес гостя
    def test_wrong_passwords_are_counted_per_visitor(self):
        for _ in range(5):
            self.headers("/api/login", {"token": "не тот"},
                         {"X-Forwarded-For": "203.0.113.7"})
        code, _info = self.headers("/api/login", {"token": "не тот"},
                                   {"X-Forwarded-For": "203.0.113.7"})
        self.assertEqual(code, 429)                 # этот гость подождёт
        code, _info = self.headers("/api/login", {"token": "не тот"},
                                   {"X-Forwarded-For": "203.0.113.8"})
        self.assertEqual(code, 403)                 # соседу его блокировка не мешает

    def test_without_the_proxy_the_headers_mean_nothing(self):
        """ND_WEB_PROXY выключен — заголовки пишет кто угодно, и им не верят."""
        CFG["web_proxy"] = False
        self.assertNotIn("Secure", self.login_cookie())
        for n in range(6):
            code, _info = self.headers("/api/login", {"token": "не тот"},
                                       {"X-Forwarded-For": "203.0.113.%d" % n})
        # адрес в заголовке каждый раз новый, но считают по настоящему сокету
        self.assertEqual(code, 429)


class TestOutwardLinks(unittest.TestCase):
    """Адреса приходят из чужих фидов — на страницу пускаем только http(s)."""

    def test_http_links_pass(self):
        self.assertEqual(newsfeed.outward("https://e.com/x"), "https://e.com/x")
        self.assertEqual(newsfeed.outward("HTTP://e.com/x"), "HTTP://e.com/x")

    def test_javascript_is_dropped(self):
        self.assertEqual(newsfeed.outward("javascript:alert(1)"), "")

    def test_data_url_is_dropped(self):
        self.assertEqual(newsfeed.outward("data:text/html,<script>"), "")

    def test_empty_stays_empty(self):
        self.assertEqual(newsfeed.outward(""), "")
        self.assertEqual(newsfeed.outward(None), "")


if __name__ == "__main__":
    unittest.main()
