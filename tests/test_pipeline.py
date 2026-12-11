# -*- coding: utf-8 -*-
"""Сквозной прогон выпуска без сети: модель и Telegram подменены заглушками."""
import contextlib
import io
import logging
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.setdefault("ND_HOME", tempfile.mkdtemp(prefix="ndtest-"))

from newsdigest import (config, dedup, feedback, llm, pipeline,  # noqa: E402
                        storage, subscribers, telegram, threads, translate)
from newsdigest.config import CFG, now_iso  # noqa: E402
from newsdigest.llm import LLMError  # noqa: E402
from newsdigest.profiles import PROFILES  # noqa: E402

from test_core import item  # noqa: E402

logging.getLogger("nd").addHandler(logging.NullHandler())
logging.getLogger("nd").propagate = False

CHAT = "77"


class PipelineCase(unittest.TestCase):
    def setUp(self):
        conn = storage.db()
        for table in ("items", "sent", "leftover", "feedback", "meta", "runs",
                      "subscribers", "cards"):
            conn.execute("DELETE FROM %s" % table)
        conn.commit()
        conn.close()
        # классические проверки — про выпуск одного раздела: отбор, лимиты,
        # история. Подборка по всем разделам проверяется в test_sections.py
        self.saved = {"topic": CFG["topic"], "sections": CFG["sections"]}
        CFG["topic"] = "ai"
        CFG["sections"] = "ai"

        self.sent = []
        self.ranked_personas = []
        self._real = (pipeline.tg_send, pipeline.rank_clusters, pipeline.summarize)
        pipeline.tg_send = lambda chat, text, keyboard=None, silent=None: \
            self.sent.append((chat, text, keyboard))
        pipeline.rank_clusters = self.fake_rank
        pipeline.summarize = self.fake_summarize

    def tearDown(self):
        pipeline.tg_send, pipeline.rank_clusters, pipeline.summarize = self._real
        CFG.update(self.saved)

    def fake_rank(self, clusters, persona):
        """Все кандидаты выше порога — так проверяется отбор, а не порог."""
        self.ranked_personas.append(persona)
        return ([{"id": i, "score": 9.0 - i * 0.1, "category": "labs"}
                 for i in range(len(clusters))], {"in": 10, "out": 5})

    def fake_summarize(self, picked, persona, language):
        return ({i: {"headline": "Карточка %d" % i, "what": "суть", "why": "важно"}
                 for i in range(len(picked))}, {"in": 10, "out": 5})

    #: заголовки нарочно про разное — иначе кластеризация справедливо склеит
    #: их в одно событие, и в выпуске окажется одна новость вместо шести
    TITLES = [
        "Postgres 18 ускорил вакуум",
        "Nvidia показала ускоритель Rubin",
        "Rust добавил асинхронные трейты",
        "Kubernetes отказался от dockershim",
        "Firefox переписал рендеринг шрифтов",
        "Обнаружена уязвимость в OpenSSH",
        "Vim празднует тридцатилетие",
        "SQLite научился читать parquet",
        "Ceph выпустил релиз Squid",
        "Chrome включил партиционирование кэша",
        "Debian заморозил ветку trixie",
        "Zig переехал на собственный бэкенд",
        "Blender ускорил трассировку лучей",
        "Redis сменил лицензию обратно",
        "Curl отказался от поддержки gopher",
    ]

    def subscriber(self, chat_id, **fields):
        conn = storage.db()
        try:
            subscribers.add(conn, chat_id, role="member")
            for field, value in fields.items():
                subscribers.set_field(conn, chat_id, field, value)
            return subscribers.get(conn, chat_id)
        finally:
            conn.close()

    def source_ids(self, topic="ai"):
        """Материал попадает в выпуск, только если его источник есть в теме."""
        return [f[0] for f in PROFILES[topic]["feeds"]]

    def fill(self, count, topic="ai", titles=None):
        sources = self.source_ids(topic)
        titles = titles or self.TITLES
        conn = storage.db()
        try:
            for i in range(count):
                row = item("https://e.com/%s/%d" % (topic, i),
                           titles[i % len(titles)],
                           sources[i % len(sources)])
                conn.execute(
                    "INSERT OR REPLACE INTO items(url_hash,url,source_id,tier,category,"
                    "title,summary,published_at,fetched_at,sig,social) VALUES "
                    "(:url_hash,:url,:source_id,:tier,:category,:title,:summary,"
                    ":published_at,:fetched_at,:sig,:social)",
                    dict(row, fetched_at=now_iso()))
            conn.commit()
        finally:
            conn.close()


class TestBuildAndSend(PipelineCase):
    def test_sends_and_records_history(self):
        self.fill(6)
        stats = pipeline.build_and_send(chat_id=CHAT)
        self.assertEqual(stats["sent"], 1)
        self.assertEqual(stats["selected"], min(6, CFG["max_items"]))
        chat, text, keyboard = self.sent[0]
        self.assertEqual(chat, CHAT)
        self.assertIn("Карточка 0", text)
        # 👍/👎/🔖 под выпуском нет — они на сайте; под текстом только
        # переходы, и последняя строка — «Поделиться»
        datas = [b.get("callback_data", "") for row in keyboard for b in row]
        self.assertFalse([d for d in datas if d.startswith("fb:")])
        self.assertTrue(keyboard[-1][-1]["callback_data"].endswith(":share:sec:ai"))

        conn = storage.db()
        try:
            sent_rows = list(conn.execute("SELECT * FROM sent"))
            self.assertEqual(len(sent_rows), stats["selected"])
            self.assertTrue(all(r["source_id"] for r in sent_rows))
            unsent = conn.execute(
                "SELECT COUNT(*) c FROM items WHERE state='new'").fetchone()["c"]
            self.assertEqual(unsent, 6 - stats["selected"])
        finally:
            conn.close()

    def test_second_run_finds_nothing_new(self):
        self.fill(6)
        pipeline.build_and_send(chat_id=CHAT)
        before = len(self.sent)
        stats = pipeline.build_and_send(chat_id=CHAT)
        self.assertEqual(stats["sent"], 0)
        self.assertEqual(len(self.sent), before)

    def test_leftover_is_saved_for_more(self):
        extra = 4
        self.fill(CFG["max_items"] + extra)
        stats = pipeline.build_and_send(chat_id=CHAT)
        self.assertEqual(stats["selected"], CFG["max_items"])
        conn = storage.db()
        try:
            rows = storage.take_leftover(conn, CHAT, 10)
            self.assertEqual(len(rows), extra)
            self.assertTrue(all(r["title"] for r in rows))
            # хвост отсортирован по оценке модели, лучшее — первым
            self.assertEqual([r["score"] for r in rows],
                             sorted((r["score"] for r in rows), reverse=True))
        finally:
            conn.close()

    def test_empty_database_is_not_an_error(self):
        stats = pipeline.build_and_send(chat_id=CHAT)
        self.assertEqual(stats["sent"], 0)
        self.assertEqual(self.sent, [])

    def test_dry_run_sends_nothing(self):
        self.fill(5)
        with contextlib.redirect_stdout(io.StringIO()) as out:
            stats = pipeline.build_and_send(dry_run=True, chat_id=CHAT)
        self.assertIn("dry-run", out.getvalue())
        self.assertEqual(self.sent, [])
        self.assertEqual(stats["sent"], 0)
        conn = storage.db()
        self.assertEqual(conn.execute("SELECT COUNT(*) c FROM sent").fetchone()["c"], 0)
        conn.close()

    def test_ranking_failure_degrades_to_prescore(self):
        self.fill(5)

        def broken(clusters, persona):
            raise LLMError("модель недоступна")

        pipeline.rank_clusters = broken
        stats = pipeline.build_and_send(chat_id=CHAT)
        self.assertEqual(stats["sent"], 1)          # выпуск всё равно ушёл

    def test_summary_failure_falls_back_to_titles(self):
        self.fill(5)

        def broken(picked, persona, language):
            raise LLMError("модель недоступна")

        pipeline.summarize = broken
        pipeline.build_and_send(chat_id=CHAT)
        self.assertIn(self.TITLES[0], self.sent[0][1])

    def test_feedback_reaches_the_prompt(self):
        conn = storage.db()
        feedback.record(conn, CHAT, "x", feedback.UP,
                        {"title": "Прошлая любимая новость", "source_id": "s"})
        conn.close()
        self.fill(3)
        pipeline.build_and_send(chat_id=CHAT)
        self.assertIn("Прошлая любимая новость", self.ranked_personas[0])

    def test_issue_of_one_section_has_only_share(self):
        self.fill(3)
        pipeline.build_and_send(chat_id=CHAT)
        # реакций нет, разделов не из чего выбирать — остаётся «Поделиться»
        self.assertEqual([b["text"] for row in self.sent[0][2] for b in row],
                         ["📤 Поделиться"])

    def test_feed_goes_out_without_buttons(self):
        """Сплошная лента — те же новости без экранов. Кнопок под ней нет:
        ни рядов 👍/👎/🔖, ни свёрнутого «Оценить новости»."""
        self.addCleanup(CFG.update, {"tg_view": CFG["tg_view"]})
        CFG["tg_view"] = "feed"
        self.fill(3)
        pipeline.build_and_send(chat_id=CHAT)
        self.assertTrue(self.sent)
        self.assertEqual([keyboard for _chat, _text, keyboard in self.sent],
                         [None] * len(self.sent))


class TestLanguage(PipelineCase):
    """Выпуск на русском, откуда бы новость ни пришла.

    Источники международные, и это правильно, но в русский выпуск английский
    заголовок попадать не должен — ни из фида, ни от модели.
    """

    #: заголовки нарочно английские: ровно то, что приходит от phoronix,
    #: reuters и arxiv
    ENGLISH = [
        "Boot Option Submitted Ahead Of Linux Kernel Release",
        "Rust Adds Async Traits To The Standard Library",
        "Chrome Enables Cache Partitioning For All Users",
        "OpenSSH Vulnerability Found In Agent Forwarding",
        "SQLite Learns To Read Parquet Files Natively",
    ]
    TRANSLATED = "Русский перевод строки номер %d"

    def setUp(self):
        super().setUp()
        self.asked = []
        self._real_tr = translate.translate_texts
        translate.translate_texts = self.fake_translate
        conn = storage.db()
        conn.execute("DELETE FROM translations")
        conn.commit()
        conn.close()

    def tearDown(self):
        translate.translate_texts = self._real_tr
        super().tearDown()

    def fake_translate(self, texts, language, **_kw):
        self.asked.extend(texts)
        return ({i: self.TRANSLATED % i for i in range(len(texts))},
                {"in": 10, "out": 5})

    def test_english_cards_are_translated_before_sending(self):
        """Модель оставила заголовок как в источнике — правим перед отправкой."""
        self.fill(3, titles=self.ENGLISH)
        pipeline.summarize = lambda picked, persona, language: (
            {i: {"headline": self.ENGLISH[i], "what": "Details are scarce for now",
                 "why": ""} for i in range(len(picked))}, {"in": 10, "out": 5})
        pipeline.build_and_send(chat_id=CHAT)
        text = self.sent[0][1]
        self.assertIn("Русский перевод", text)
        for title in self.ENGLISH[:3]:
            self.assertNotIn(title, text)

    def test_fallback_titles_are_translated_too(self):
        """Саммари не написалось — в выпуск идёт заголовок фида, тоже русский."""
        def broken(picked, persona, language):
            raise LLMError("модель недоступна")

        self.fill(3, titles=self.ENGLISH)
        pipeline.summarize = broken
        pipeline.build_and_send(chat_id=CHAT)
        text = self.sent[0][1]
        self.assertIn("Русский перевод", text)
        self.assertNotIn(self.ENGLISH[0], text)

    def test_leftover_is_not_translated(self):
        """Хвост для /more лежит как есть: команды в Telegram нет, и платить за
        перевод до тридцати заголовков в каждом выпуске никому не нужно."""
        self.fill(len(self.ENGLISH), titles=self.ENGLISH)
        limit = CFG["max_items"]
        CFG["max_items"] = 2                # остальное уйдёт в запас для /more
        try:
            pipeline.build_and_send(chat_id=CHAT)
        finally:
            CFG["max_items"] = limit
        conn = storage.db()
        try:
            rows = storage.take_leftover(conn, CHAT, 10)
        finally:
            conn.close()
        self.assertTrue(rows, "запас должен сохраниться")
        for row in rows:
            self.assertIn(row["title"], self.ENGLISH)
        self.assertEqual(self.asked, [], "хвост ушёл на перевод")

    def test_half_written_card_is_filled_and_translated(self):
        """Модель дала заголовок, но не суть: остальное берём из источника."""
        self.fill(2, titles=self.ENGLISH)
        pipeline.summarize = lambda picked, persona, language: (
            {i: {"headline": "Русский заголовок %d" % i}
             for i in range(len(picked))}, {"in": 10, "out": 5})
        pipeline.build_and_send(chat_id=CHAT)
        text = self.sent[0][1]
        self.assertIn("Русский заголовок 0", text)
        self.assertIn("Русский перевод", text)      # суть — из фида, но по-русски
        for title in self.ENGLISH[:2]:
            self.assertNotIn(title, text)

    def test_russian_issue_never_asks_for_translation(self):
        self.fill(4)
        pipeline.build_and_send(chat_id=CHAT)
        self.assertEqual(self.asked, [])

    def test_headline_of_the_card_is_kept_for_bookmarks(self):
        """Нажав 🔖, читатель кладёт в закладки то, что видел в выпуске."""
        self.fill(2, titles=self.ENGLISH)
        pipeline.build_and_send(chat_id=CHAT)
        conn = storage.db()
        try:
            row = conn.execute("SELECT url_hash FROM sent WHERE chat_id=? LIMIT 1",
                               (CHAT,)).fetchone()
            title = storage.item_facts(conn, row["url_hash"])["title"]
        finally:
            conn.close()
        self.assertNotIn(title, self.ENGLISH)


class TestPerSubscriber(PipelineCase):
    """У каждого подписчика своя тема, свои лимиты и своя история."""

    def test_history_is_personal(self):
        self.fill(5)
        first = self.subscriber("a")
        second = self.subscriber("b")
        pipeline.build_and_send(sub=first)
        pipeline.build_and_send(sub=second)
        self.assertEqual(len(self.sent), 2)
        self.assertEqual({chat for chat, _t, _k in self.sent}, {"a", "b"})
        # повтор тому же читателю — молчок, а второму всё ещё есть что слать
        self.assertEqual(pipeline.build_and_send(sub=first)["sent"], 0)

    def test_personal_sections_filter_sources(self):
        self.fill(5, topic="ai")
        self.fill(5, topic="crypto")
        sub = self.subscriber("c", sections="crypto")
        pipeline.build_and_send(sub=sub)
        conn = storage.db()
        try:
            sources = {r["source_id"] for r in
                       conn.execute("SELECT source_id FROM sent WHERE chat_id='c'")}
        finally:
            conn.close()
        self.assertTrue(sources)
        self.assertTrue(sources <= set(self.source_ids("crypto")),
                        "в крипто-выпуск просочились чужие источники: %s" % sources)

    def test_personal_limit_applies(self):
        self.fill(12)
        sub = self.subscriber("d", max_items=3)
        stats = pipeline.build_and_send(sub=sub)
        self.assertEqual(stats["selected"], 3)
        self.assertEqual(CFG["max_items"], 8)      # общая настройка не съехала

    def test_overlay_restores_even_after_failure(self):
        self.fill(3)
        sub = self.subscriber("e", max_items=2, language="английский")

        def boom(picked, persona, language):
            raise RuntimeError("что-то сломалось")

        pipeline.summarize = boom
        with self.assertRaises(RuntimeError):
            pipeline.build_and_send(sub=sub)
        self.assertEqual(CFG["max_items"], 8)
        self.assertEqual(CFG["language"], "русский")

    def test_last_digest_is_recorded(self):
        self.fill(4)
        sub = self.subscriber("f")
        pipeline.build_and_send(sub=sub)
        conn = storage.db()
        try:
            fresh = subscribers.get(conn, "f")
            self.assertTrue(fresh["last_digest"])
            self.assertEqual(subscribers.due(conn), [])
        finally:
            conn.close()


class TestGroup(PipelineCase):
    """Плановые выпуски группой: ранжирование общее, всё остальное — своё."""

    def urls(self, chat_id):
        conn = storage.db()
        try:
            return [r["url"] for r in conn.execute(
                "SELECT url FROM sent WHERE chat_id=?", (chat_id,))]
        finally:
            conn.close()

    def test_same_sections_share_one_request(self):
        self.fill(5)
        subs = [self.subscriber(chat) for chat in ("a", "b", "c")]
        results = pipeline.build_group(subs)
        self.assertEqual(len(self.ranked_personas), 1)       # а не три
        self.assertEqual([r["sent"] for r in results], [1, 1, 1])
        # замер «до»: те же трое по одному — запрос на каждого, и дороже
        alone = [self.subscriber(chat) for chat in ("x", "y", "z")]
        before = sum(pipeline.build_and_send(sub=sub)["cost"] for sub in alone)
        self.assertEqual(len(self.ranked_personas), 4)
        self.assertLess(sum(r["cost"] for r in results), before)

    def test_personal_history_splits_the_issue(self):
        self.fill(3)
        first = self.subscriber("a")
        pipeline.build_and_send(sub=first)            # «a» уже видел три
        seen = set(self.urls("a"))
        self.fill(6)
        del self.ranked_personas[:]
        pipeline.build_group([first, self.subscriber("b")])
        self.assertEqual(len(self.ranked_personas), 1)
        fresh_a = set(self.urls("a")) - seen
        got_b = set(self.urls("b"))
        self.assertNotEqual(fresh_a, got_b)            # выпуски различаются
        # личный дедуп не протёк: «a» не получил виденного, а «b» получил
        # и то, что видел «a», — чужая история его не касается
        self.assertFalse(fresh_a & seen)
        self.assertEqual(len(self.urls("a")), len(set(self.urls("a"))))
        self.assertTrue(seen <= got_b)

    def test_different_tastes_rank_separately(self):
        self.fill(3)
        conn = storage.db()
        feedback.record(conn, "a", "x", feedback.UP,
                        {"title": "Прошлая любимая новость", "source_id": "s"})
        conn.close()
        pipeline.build_group([self.subscriber("a"), self.subscriber("b")])
        self.assertEqual(len(self.ranked_personas), 2)
        self.assertEqual(sum("Прошлая любимая новость" in p
                             for p in self.ranked_personas), 1)

    def test_one_failure_does_not_stop_the_rest(self):
        self.fill(3)
        real = pipeline.send_issue

        def picky(conn, chat_id, cards, info):
            if chat_id == "a":
                raise RuntimeError("Telegram недоступен")
            return real(conn, chat_id, cards, info)

        pipeline.send_issue = picky
        try:
            results = pipeline.build_group([self.subscriber("a"),
                                            self.subscriber("b")])
        finally:
            pipeline.send_issue = real
        self.assertIsNone(results[0])
        self.assertEqual(results[1]["sent"], 1)

    def test_big_pool_is_split(self):
        saved = CFG["section_candidates"]
        CFG["section_candidates"] = 2
        try:
            groups = [[{"url_hash": str(i)}] for i in range(7)]
            ranking, _cost, requests = pipeline.rank_pool(groups, "читатель")
        finally:
            CFG["section_candidates"] = saved
        self.assertEqual(requests, 2)                  # 6 + 1
        self.assertEqual(sorted(e["id"] for e in ranking), list(range(7)))


class TestOneEventTwoNotes(PipelineCase):
    """Две заметки одного раздела об одном событии — одна карточка на двоих.

    Тот самый случай с Эль-Ниньо: «Глобальное потепление усилило Эль-Ниньо —
    кораллы Галапагосов» и «Кораллы показали усиление Эль-Ниньо из-за климата»
    пришли в «Климат» одним выпуском, в 9:03, одна за другой. Общих слов у них
    мало, кластеризация их не свела, а связывание внутри раздела не работает:
    список кандидатов фильтруется один раз, ДО отбора.
    """

    FIRST = "Глобальное потепление усилило Эль-Ниньо — кораллы Галапагосов"
    SECOND = "Кораллы показали усиление циклов из-за изменения климата"

    def setUp(self):
        PipelineCase.setUp(self)
        conn = storage.db()
        try:
            # вердикты модели переживают пересборку выпуска — это их работа,
            # но соседний тест не должен получать чужой ответ из кэша
            conn.execute("DELETE FROM dupes")
            conn.commit()
        finally:
            conn.close()
        self.written = []
        self._judge = dedup.judge_duplicates
        self.same(True)
        pipeline.summarize = self.record_summarize

    def tearDown(self):
        dedup.judge_duplicates = self._judge
        PipelineCase.tearDown(self)

    def same(self, verdict, follows=False):
        answer = llm.Verdict(bool(verdict), not verdict and bool(follows))
        dedup.judge_duplicates = lambda pairs: (
            {i: answer for i in range(len(pairs))}, {"in": 5, "out": 5})

    def record_summarize(self, picked, persona, language):
        """Запоминаем, по каким источникам модель писала каждую карточку."""
        self.written = [sorted(i["source_id"] for i in group)
                        for group, _score, _cat in picked]
        return self.fake_summarize(picked, persona, language)

    def test_the_pair_arrives_as_one_card(self):
        self.fill(2, titles=[self.FIRST, self.SECOND])
        stats = pipeline.build_and_send(chat_id=CHAT)
        self.assertEqual(stats["selected"], 1)

        # и карточку эту модель писала по обеим заметкам сразу — ради этого
        # склейка и делалась: подробностей в блоке больше, чем было в каждой
        self.assertEqual(len(self.written), 1)
        self.assertEqual(len(self.written[0]), 2)

        conn = storage.db()
        try:
            self.assertEqual(
                conn.execute("SELECT COUNT(*) c FROM sent").fetchone()["c"], 1)
            # обе заметки помечены отправленными: вторая не всплывёт завтра
            self.assertEqual(
                conn.execute("SELECT COUNT(*) c FROM items "
                             "WHERE state='sent'").fetchone()["c"], 2)
        finally:
            conn.close()

    def test_two_different_events_still_come_as_two(self):
        """Дедупликация не должна затыкать рот новостям, которые ДРУГИЕ."""
        self.same(False)
        self.fill(2, titles=[self.FIRST, self.SECOND])
        stats = pipeline.build_and_send(chat_id=CHAT)
        self.assertEqual(stats["selected"], 2)


class TestGone(unittest.TestCase):
    """Отказ Telegram навсегда отличается от «Telegram сейчас лежит»."""

    def test_reasons_of_a_chat_that_will_not_answer(self):
        for answer, reason in (
                ("403: Forbidden: bot was blocked by the user", "заблокировал"),
                ("403: Forbidden: bot was kicked from the group chat", "удалили"),
                ("403: Forbidden: user is deactivated", "аккаунт удалён"),
                ("400: Bad Request: chat not found", "не найден"),
                ("400: Bad Request: not enough rights to send text messages "
                 "to the chat", "нет прав")):
            exc = RuntimeError("%s: %s" % (telegram.REJECTED, answer))
            self.assertIn(reason, telegram.gone(exc), answer)

    def test_outage_and_bad_markup_are_not_gone(self):
        for text in ("Telegram недоступен: 502: Bad Gateway",
                     "%s: 400: Bad Request: can't parse entities"
                     % telegram.REJECTED,
                     "TELEGRAM_BOT_TOKEN не задан"):
            self.assertEqual(telegram.gone(RuntimeError(text)), "", text)


class TestEmptyNote(unittest.TestCase):
    def test_many_empty_sections_are_counted_in_words(self):
        for count, words in ((5, "5 разделов"), (21, "21 раздел"),
                             (22, "22 раздела")):
            self.assertEqual(
                pipeline.empty_note({"empty": ["x"] * count, "sections": 3}),
                "без новостей: " + words)


class TestUnreachableChat(PipelineCase):
    """Чат, который больше не примет выпуск, ставится на паузу.

    Раньше упавшая отправка уходила в лог, день не закрывался, и через минуту
    тот же выпуск собирался заново — со сбором лент и платным ранжированием,
    и так до конца слота.
    """

    OWNER = "1"
    BLOCKED = "403: Forbidden: bot was blocked by the user"

    def setUp(self):
        super().setUp()
        self.told = []
        self.addCleanup(setattr, config, "TG_CHAT", config.TG_CHAT)
        self.addCleanup(setattr, telegram, "tg_send", telegram.tg_send)
        config.TG_CHAT = self.OWNER
        telegram.tg_send = lambda chat, text, keyboard=None, silent=None: \
            self.told.append((str(chat), text))
        self.fill(6)

    def refuse(self, answer):
        def send(chat, text, keyboard=None, silent=None):
            raise RuntimeError("%s: %s" % (telegram.REJECTED, answer))
        pipeline.tg_send = send

    def paused(self, chat_id):
        conn = storage.db()
        try:
            return subscribers.get(conn, chat_id)["paused"]
        finally:
            conn.close()

    def test_blocked_member_is_paused_and_the_owner_is_told(self):
        self.refuse(self.BLOCKED)
        stats = pipeline.build_and_send(sub=self.subscriber("555", title="друг"))
        self.assertEqual(stats["sent"], 0)
        self.assertEqual(self.paused("555"), 1)
        self.assertEqual([chat for chat, _text in self.told], [self.OWNER])
        self.assertIn("заблокировал бота", self.told[0][1])
        conn = storage.db()
        try:              # история не пишется: читатель ничего не получил
            self.assertIsNone(conn.execute(
                "SELECT 1 FROM sent WHERE chat_id='555'").fetchone())
        finally:
            conn.close()

    def test_owner_is_not_paused(self):
        conn = storage.db()
        try:
            owner = subscribers.ensure_owner(conn)
        finally:
            conn.close()
        self.refuse(self.BLOCKED)
        self.assertEqual(pipeline.build_and_send(sub=owner)["sent"], 0)
        self.assertEqual(self.paused(self.OWNER), 0)
        self.assertEqual(self.told, [])

    def test_outage_is_not_mistaken_for_a_block(self):
        def send(chat, text, keyboard=None, silent=None):
            raise RuntimeError("Telegram недоступен: 502: Bad Gateway")
        pipeline.tg_send = send
        with self.assertRaises(RuntimeError):
            pipeline.build_and_send(sub=self.subscriber("556"))
        self.assertEqual(self.paused("556"), 0)


if __name__ == "__main__":
    unittest.main()
