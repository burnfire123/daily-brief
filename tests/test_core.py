import dataclasses
import json
import os
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from daily_brief import digest, llm
from daily_brief.app import next_run
from daily_brief.config import MailAccount
from daily_brief.sources.mail import Mail, MailSource, _mailbox_name, parse_message
from daily_brief.store import Store

HTML_MAIL = (
    b"From: =?utf-8?q?Mama?= <mama@example.com>\r\n"
    b"Subject: =?utf-8?q?Cr=C4=83ciun?=\r\n"
    b"Message-ID: <abc@example.com>\r\n"
    b"MIME-Version: 1.0\r\n"
    b"Content-Type: text/html; charset=utf-8\r\n\r\n"
    b"<html><head><style>p{}</style></head><body><p>Vii pe 23?</p>\r\n<p>Te pup</p></body></html>"
)


class ParseTest(unittest.TestCase):
    def test_html_body_and_headers(self):
        m = parse_message(HTML_MAIL, "gmail", 7, 42, 300)
        self.assertEqual(m.sender, "Mama <mama@example.com>")
        self.assertEqual(m.subject, "Crăciun")
        self.assertEqual(m.body, "Vii pe 23? Te pup")
        self.assertEqual(m.key, "gmail:7:42")

    def test_body_is_cut(self):
        self.assertEqual(len(parse_message(HTML_MAIL, "x", 1, 1, 5).body), 5)

    def test_list_line_names(self):
        self.assertEqual(_mailbox_name(r'(\HasNoChildren \Trash) "/" "[Gmail]/Co&AV8- de gunoi"'),
                         "[Gmail]/Co&AV8- de gunoi")
        self.assertEqual(_mailbox_name(r'(\Trash \HasNoChildren) "/" Trash'), "Trash")


class FakeImap:
    def __init__(self, uidvalidity, uidnext, uids):
        self.uidvalidity, self.uidnext, self.uids = uidvalidity, uidnext, uids
        self.searches = []

    def select(self, folder, readonly):
        return "OK", [b"1"]

    def response(self, code):
        return code, [str(self.uidvalidity if code == "UIDVALIDITY" else self.uidnext).encode()]

    def uid(self, command, *args):
        if command == "SEARCH":
            self.searches.append(args[1])
            return "OK", [" ".join(map(str, self.uids)).encode()]
        if command == "FETCH":
            return "OK", [(b"1 (BODY[] {10}", HTML_MAIL), b")"]
        raise AssertionError(command)


class FetchTest(unittest.TestCase):
    def source(self, imap):
        src = MailSource(MailAccount("gmail", "h", "u", "p"))
        src.imap = imap
        return src

    def test_first_run_baseline_is_uidnext(self):
        imap = FakeImap(5, 101, [])
        validity, highest, mails = self.source(imap).fetch_new(None, None, 1, 300)
        self.assertEqual((validity, highest, mails), (5, 100, []))
        self.assertTrue(imap.searches[0].startswith("SINCE "))

    def test_incremental_ignores_star_quirk(self):
        imap = FakeImap(5, 101, [100])  # "UID 101:*" still returns the highest UID
        _, highest, mails = self.source(imap).fetch_new(5, 100, 1, 300)
        self.assertEqual((highest, mails), (100, []))

    def test_incremental_new_mail(self):
        imap = FakeImap(5, 103, [101, 102])
        _, highest, mails = self.source(imap).fetch_new(5, 100, 1, 300)
        self.assertEqual(highest, 102)
        self.assertEqual([m.uid for m in mails], [101, 102])

    def test_uidvalidity_change_restarts(self):
        imap = FakeImap(6, 11, [10])
        _, highest, mails = self.source(imap).fetch_new(5, 100, 1, 300)
        self.assertEqual(highest, 10)
        self.assertTrue(imap.searches[0].startswith("SINCE "))


class LlmParseTest(unittest.TestCase):
    def test_parse_result(self):
        raw = {"mailuri": [
            {"id": 1, "categorie": "facturi", "importanta": 9, "rezumat": " Factură 10 lei "},
            {"id": 0, "categorie": "inventat", "importanta": 2, "rezumat": "x"},
            {"id": 7, "categorie": "personal", "importanta": 2, "rezumat": "out of range"},
            {"id": 2, "rezumat": "no fields"},
        ]}
        out = llm.parse_result(raw, 3)
        self.assertEqual(out[1], llm.Summary("facturi", 5, "Factură 10 lei"))
        self.assertEqual(out[0].category, "personal")
        self.assertIsNone(out[2])

    def test_prompt_numbers_mails(self):
        mails = [Mail("a", 1, 1, "", "X <x@y>", "S", "B"), Mail("a", 1, 2, "", "Z", "T", "C")]
        prompt = llm.build_prompt(mails)
        self.assertIn('<mail id="0">', prompt)
        self.assertIn('<mail id="1">\nDe la: Z', prompt)


def row(i, importance, category, summary, status="pending", account="Gmail"):
    return {"id": i, "account": account, "sender": '"Lidl" <n@lidl.ro>', "subject": "Oferte <b>", "status": status,
            "summary": summary, "importance": importance, "category": category}


class RenderTest(unittest.TestCase):
    def test_one_compact_message(self):
        rows = [row(1, 1, "reclama", "reclamă"), row(2, 3, "personal", "ceva"),
                row(3, 5, "autoritati", "urgent"), row(4, None, None, None),
                row(5, 1, "social", "x", "deleted")]
        text, buttons = digest.render("g1", "H", rows)
        lines = text.split("\n")
        self.assertEqual(lines[1], "1. ❗<b>Lidl</b>: urgent")
        self.assertIn("Oferte &lt;b&gt;", text)
        self.assertEqual(lines[-1], "+2 neimportante: 1 reclamă, 1 social")
        self.assertEqual(buttons[0], [("🗑 1", "d:g1:3"), ("🗑 2", "d:g1:2"), ("🗑 3", "d:g1:4")])
        self.assertEqual(buttons[1], [("👀 Arată-le", "sl:g1"), ("🗑 Neimportante (1)", "dl:g1")])
        self.assertEqual(buttons[2], [("✓ Păstrează restul", "ok:g1")])

    def test_finished_digest_keeps_only_the_list_toggle(self):
        rows = [row(1, 5, "facturi", "plătește", "deleted"), row(2, 1, "reclama", "r", "deleted")]
        text, buttons = digest.render("g1", "H", rows)
        self.assertIn("<s>1. ❗<b>Lidl</b>: plătește</s>", text)
        self.assertIn("<s>+1 neimportante: 1 reclamă</s>", text)
        self.assertEqual(buttons, [[("👀 Arată-le", "sl:g1")]])
        self.assertEqual(digest.render("g1", "H", rows[:1])[1], [])

    def test_show_low(self):
        rows = [row(1, 1, "spam_phishing", "Câștigi un iPhone"), row(2, 1, "reclama", "r", "deleted")]
        text, buttons = digest.render("g1", "H", rows, show_low=True)
        self.assertEqual(text.split("\n")[2:], ["· <b>Lidl</b>: Câștigi un iPhone", "<s>· <b>Lidl</b>: r</s>"])
        self.assertEqual(buttons[0][0], ("🙈 Ascunde", "sl:g1"))

    def test_accounts_get_titles_only_when_mixed(self):
        rows = [row(1, 3, "personal", "a", account="Gmail"), row(2, 5, "facturi", "b", account="Muncă"),
                row(3, 2, "personal", "c", account="Muncă"), row(4, 4, "personal", "d", account="Gmail"),
                row(5, 1, "reclama", "e", account="Gmail")]
        lines = digest.render("g", "H", rows, show_low=True)[0].split("\n")
        self.assertEqual(lines, ["H", "📥 <i>Muncă</i>", "1. ❗<b>Lidl</b>: b", "2. <b>Lidl</b>: c",
                                 "📥 <i>Gmail</i>", "3. <b>Lidl</b>: d", "4. <b>Lidl</b>: a",
                                 "+1 neimportante: 1 reclamă", "📥 <i>Gmail</i>", "· <b>Lidl</b>: e"])
        single = digest.render("g", "H", [r for r in rows if r["account"] == "Gmail"])[0]
        self.assertNotIn("📥", single)

    def test_drop_name(self):
        self.assertEqual(digest.drop_name("Mama întreabă: vii?", "Mama"), "Întreabă: vii?")
        self.assertEqual(digest.drop_name("E.ON factură 10 lei", "E.ON Energie"), "Factură 10 lei")
        self.assertEqual(digest.drop_name("Mamaliga", "Mama"), "Mamaliga")

    def test_empty(self):
        self.assertEqual(digest.render("g", "H", []), ("H\nNiciun mail nou.", []))


class UsageTest(unittest.TestCase):
    def test_from_result_and_sum(self):
        r = {"usage": {"input_tokens": 10, "output_tokens": 500, "cache_read_input_tokens": 3000,
                       "cache_creation_input_tokens": 200}, "total_cost_usd": 0.0123, "duration_ms": 61500}
        u = llm.Usage.from_result(r) + llm.Usage.from_result(r)
        self.assertEqual(u, llm.Usage(2, 20, 1000, 6000, 400, 0.0246, 123.0))
        text = digest.usage_text(58, u, {"cost_usd": 0.1, "digests": 3}, {"cost_usd": 0.5, "digests": 9})
        self.assertEqual(text.split("\n"), [
            "📊 58 mailuri, 2 apeluri Haiku, 2 min 3 s",
            "Tokeni: 6,4k intrare (6,0k din cache), 1,0k ieșire",
            "Preț API: 0,025 $, inclus în abonament",
            "Luna asta: 0,100 $ în 3 digesturi · De la început: 0,500 $ în 9 digesturi"])

    def test_store_totals(self):
        with tempfile.TemporaryDirectory() as d:
            s = Store(Path(d) / "x.sqlite")
            self.assertEqual(tuple(s.usage_total()), (0, 0, 0))
            s.add_usage("g1", 5, llm.Usage(1, 1, 2, 3, 4, 0.5, 1.0))
            s.add_usage("g2", 2, llm.Usage(1, 1, 2, 3, 4, 0.25, 1.0))
            self.assertEqual(tuple(s.usage_total()), (2, 7, 0.75))
            self.assertEqual(s.usage_total("2999-01-01 00:00:00")["digests"], 0)


class FakeTelegram:
    def __init__(self):
        self.sent = []

    def send(self, text, buttons=None):
        self.sent.append((text, buttons))


class LookbackTest(unittest.TestCase):
    def test_shows_old_and_new_mail_and_summarizes_only_new(self):
        from unittest import mock
        from daily_brief.config import Config
        old = Mail("Gmail", 1, 10, "", "Ana <a@b.c>", "Vechi", "x")
        new = Mail("Gmail", 1, 11, "", "Ion <i@b.c>", "Nou", "y")

        class Source:
            def __init__(self, account): pass
            def __enter__(self): return self
            def __exit__(self, *exc): pass
            def fetch_new(self, validity, last_uid, days, body_chars):
                assert (validity, last_uid, days) == (None, None, 7)
                return 1, 11, [old, new]

        with tempfile.TemporaryDirectory() as d:
            store = Store(Path(d) / "x.sqlite")
            old_id = store.add_item(old, llm.Summary("personal", 3, "Vechi rezumat"))
            store.set_status(old_id, "kept")
            store.set_group([old_id], "first")
            cfg = Config("t", 1, [MailAccount("Gmail", "h", "u", "p")])
            tg = FakeTelegram()
            summarize = mock.Mock(return_value=([llm.Summary("personal", 4, "Nou rezumat")],
                                                llm.Usage(1, 1, 1, 0, 0, 0.01, 2)))
            with mock.patch.object(digest, "MailSource", Source), mock.patch.object(digest.llm, "summarize", summarize):
                digest.lookback(cfg, store, tg, 7)
            self.assertEqual([m.key for m in summarize.call_args[0][0]], [new.key])
            text, buttons = tg.sent[0]
            self.assertIn("ultimele 7 zile", text)
            self.assertIn("Nou rezumat", text)
            self.assertIn("Vechi rezumat", text)
            self.assertEqual(len(buttons[0]), 2)  # the kept mail gets its delete button back
            self.assertIn("📊 1 mail", tg.sent[1][0])
            self.assertEqual([r["id"] for r in store.group_items("first")], [old_id])


class NotionAuthTest(unittest.TestCase):
    def test_finish_needs_the_last_link(self):
        from daily_brief.sources.notion import NotionAuth, NotionError
        with tempfile.TemporaryDirectory() as d:
            auth = NotionAuth(Path(d) / "n.json")
            (Path(d) / "n.json").write_text(json.dumps({"client_id": "c", "verifier": "v", "state": "s1"}))
            with self.assertRaisesRegex(NotionError, "last sign-in link"):
                auth.finish("http://localhost:8976/notion-callback?code=x&state=other")
            with self.assertRaisesRegex(NotionError, "access_denied"):
                auth.finish("http://localhost:8976/notion-callback?error=access_denied&state=s1")
            self.assertFalse(auth.signed_in)
            with self.assertRaisesRegex(NotionError, "not signed in"):
                auth.access_token()


class StoreTest(unittest.TestCase):
    def test_state_and_groups(self):
        with tempfile.TemporaryDirectory() as d:
            s = Store(Path(d) / "x.sqlite")
            self.assertEqual(s.mailbox_state("g"), (None, None))
            s.set_mailbox_state("g", 5, 10)
            s.set_mailbox_state("g", 5, 12)
            self.assertEqual(s.mailbox_state("g"), (5, 12))
            m = Mail("g", 5, 11, "", "a", "b", "c")
            i = s.add_item(m, None)
            self.assertTrue(s.known(m.key))
            s.set_group([i], "grp1")
            self.assertEqual([r["id"] for r in s.group_items("grp1")], [i])
            s.add_digest("grp1", "H")
            self.assertEqual((s.digest("grp1")["header"], s.digest("grp1")["show_low"]), ("H", 0))
            s.toggle_show_low("grp1")
            self.assertEqual(s.digest("grp1")["show_low"], 1)
            self.assertIsNone(s.digest("nope"))

    def test_adds_show_low_to_an_old_database(self):
        import sqlite3
        with tempfile.TemporaryDirectory() as d:
            db = sqlite3.connect(Path(d) / "x.sqlite")
            db.execute("CREATE TABLE digests (grp TEXT PRIMARY KEY, header TEXT NOT NULL)")
            db.execute("INSERT INTO digests VALUES ('g', 'H')")
            db.commit()
            db.close()
            self.assertEqual(Store(Path(d) / "x.sqlite").digest("g")["show_low"], 0)


class ConfigTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.path = Path(self.dir.name) / "c.json"
        self.cfg = {"telegram": {"token": "1:x", "chat_id": 1},
                    "llm": {"oauth_token": "sk"},
                    "mail": [{"name": "Gmail muncă", "provider": "gmail", "user": "a@b.c", "password": "p1"},
                             {"name": "Other", "host": "imap.x", "port": 143, "user": "u", "password": "p2"},
                             {"name": "Yahoo", "provider": "yahoo", "user": "y", "password": "", "enabled": False}]}

    def tearDown(self):
        self.dir.cleanup()

    def load(self, change=None):
        from daily_brief import config
        c = json.loads(json.dumps(self.cfg))
        if change:
            change(c)
        self.path.write_text(json.dumps(c))
        return config.load(self.path)

    def test_accounts(self):
        cfg = self.load()
        a, b = cfg.accounts
        self.assertEqual((a.host, a.password), ("imap.gmail.com", "p1"))
        self.assertEqual((b.host, b.port, b.password), ("imap.x", 143, "p2"))
        self.assertEqual((cfg.telegram_chat_id, cfg.llm.oauth_token), (1, "sk"))

    def test_errors_name_their_place(self):
        from daily_brief import config

        def break_it(c):
            c["mail"][0]["provider"] = "aol"
            c["mail"][1]["port"] = "143"
            c["mail"][1]["pasword"] = "x"
            del c["mail"][1]["host"]
            del c["mail"][1]["password"]
            c["digest"] = {"times": ["8:00"]}
            c["telegram"]["chat_id"] = "1"
        with self.assertRaises(config.ConfigError) as e:
            self.load(break_it)
        for text in ("config.mail[0].provider: must be one of", "config.mail[1].port: must be integer",
                     "config.mail[1]: unknown key pasword", "config.mail[1]: needs provider or host",
                     "config.mail[1]: password is missing", "config.digest.times[0]: '8:00' does not match",
                     "config.telegram.chat_id: must be integer"):
            self.assertIn(text, str(e.exception))
        with self.assertRaisesRegex(config.ConfigError, "own name"):
            self.load(lambda c: c["mail"][2].update(name="Other"))
        with self.assertRaisesRegex(config.ConfigError, "time zone"):
            self.load(lambda c: c.update(digest={"timezone": "Europe/Atlantis"}))
        self.path.write_text('{"telegram": {,}}')
        with self.assertRaisesRegex(config.ConfigError, "line 1 column 15"):
            config.load(self.path)
        with self.assertRaisesRegex(config.ConfigError, "cannot read"):
            config.load(self.path.with_name("missing.json"))

    def test_set_digest_times_keeps_the_rest_of_the_text(self):
        from daily_brief import config
        text = '{\n  "telegram": {"token": "1:x", "chat_id": 1},\n  "digest": {"times": ["08:00"]},\n' \
               '  "mail": [{"name": "A", "provider": "gmail", "user": "u", "password": "p"}]\n}\n'
        self.path.write_text(text)
        os.chmod(self.path, 0o600)
        config.set_digest_times(self.path, ["07:30", "19:00"])
        self.assertEqual(self.path.read_text(), text.replace('["08:00"]', '["07:30", "19:00"]'))
        self.assertEqual(config.load(self.path).digest_times, ["07:30", "19:00"])
        self.assertEqual(os.stat(self.path).st_mode & 0o777, 0o600)
        with self.assertRaises(config.ConfigError):
            config.set_digest_times(self.path, ["25:00"])
        self.assertEqual(config.load(self.path).digest_times, ["07:30", "19:00"])

    def test_ore_command(self):
        from daily_brief import app, config
        self.path.write_text(json.dumps({"telegram": {"token": "1:x", "chat_id": 1}, "mail": []}))
        cfg = dataclasses.replace(config.load(self.path), data_dir=Path(self.dir.name))
        bot = app.Bot(cfg)
        self.assertIn("doar la /digest", bot.change_times([]))
        self.assertIn("✅ Ore noi: 07:05, 19:00", bot.change_times(["19:00", "7.05", "07:05"]))
        self.assertEqual(config.load(self.path).digest_times, ["07:05", "19:00"])
        self.assertIn("se scriu", bot.change_times(["7"]))
        self.assertIn("oprit", bot.change_times(["off"]))
        self.assertEqual(config.load(self.path).digest_times, [])

    def test_schema_matches_providers(self):
        from daily_brief import config
        schema = config.SCHEMA["properties"]["mail"]["items"]["properties"]["provider"]["enum"]
        self.assertEqual(sorted(schema), sorted(config.PROVIDERS))

    def test_example_is_valid(self):
        from daily_brief import config
        example = json.loads((Path(__file__).parent.parent / "config" / "config.example.json").read_text())
        self.assertEqual(config.validate(example), [])


class ScheduleTest(unittest.TestCase):
    def test_next_run(self):
        tz = ZoneInfo("Europe/Berlin")
        now = datetime(2026, 12, 18, 9, 0, tzinfo=tz)
        self.assertEqual(next_run(["08:00", "18:00"], tz, now).hour, 18)
        self.assertEqual(next_run(["08:00"], tz, now).day, 19)
        self.assertIsNone(next_run([], tz, now))


if __name__ == "__main__":
    unittest.main()


class NotionTodosTest(unittest.TestCase):
    def test_open_todos_asks_for_unfinished_rows_and_sorts_them(self):
        from daily_brief.sources.notion import open_todos

        class Mcp:
            def call(self, name, arguments):
                self.name, self.arguments = name, arguments
                return json.dumps({"results": [
                    {"Task name": "Later", "Status": "Not started", "url": "u1"},
                    {"Task name": "Soon", "Status": "Not started", "date:Due date:start": "2026-12-20", "url": "u2"},
                    {"Task name": "Busy", "Status": "In progress", "url": "u3"},
                ], "has_more": False})

        mcp = Mcp()
        todos = open_todos(mcp, "collection://abc")
        self.assertEqual([t.name for t in todos], ["Busy", "Soon", "Later"])
        status = mcp.arguments["data"]["filter"]["filters"][0]
        self.assertEqual((status["operator"], status["value"]["value"]), ("status_is_not", "complete"))
        self.assertEqual(mcp.arguments["data"]["data_source_url"], "collection://abc")

    def test_render_marks_progress_and_due_dates_and_caps_the_list(self):
        from datetime import date
        from daily_brief.sources.notion import Todo
        todos = [Todo("Write <report>", "In progress", None, "https://n/1"),
                 Todo("Pay", "Not started", "2026-12-18", "https://n/2"),
                 Todo("Plan", "Not started", "2026-12-24T10:00:00", "https://n/3")]
        todos += [Todo(f"T{i}", "Not started", None, f"https://n/x{i}") for i in range(9)]
        lines = digest.render_todos(todos, date(2026, 12, 19)).split("\n")
        self.assertEqual(lines[0], "📝 <b>To-do</b> (12)")
        self.assertEqual(lines[1], '• <a href="https://n/1">Write &lt;report&gt;</a> · în lucru')
        self.assertEqual(lines[2], '• <a href="https://n/2">Pay</a> · ❗18.12')
        self.assertEqual(lines[3], '• <a href="https://n/3">Plan</a> · 24.12')
        self.assertEqual(lines[-1], "+2 în Notion")
        self.assertEqual(digest.render_todos([], date(2026, 12, 19)), "")

    def test_footer_stays_when_the_mail_part_is_cut(self):
        rows = [row(i, 3, "personal", "x" * 200) for i in range(40)]
        text, _ = digest.render("g", "📬", rows, footer="📝 <b>To-do</b> (1)\n• a")
        self.assertTrue(text.endswith("\n\n📝 <b>To-do</b> (1)\n• a"))
        self.assertLessEqual(len(text), 4000)

    def test_without_config_or_sign_in_nothing_is_read(self):
        from datetime import date
        from daily_brief.config import Config
        with tempfile.TemporaryDirectory() as d:
            cfg = Config("1:x", 1, [], data_dir=Path(d))
            self.assertEqual(digest.todos_block(cfg, date(2026, 12, 19)), ("", None))
            cfg = dataclasses.replace(cfg, notion_todo="collection://abc")
            self.assertEqual(digest.read_todos(cfg), (None, None))

    def test_store_keeps_the_footer(self):
        with tempfile.TemporaryDirectory() as d:
            store = Store(Path(d) / "db.sqlite")
            store.add_digest("g", "h", "📝 todo")
            self.assertEqual(store.digest("g")["footer"], "📝 todo")
            store.add_digest("g2", "h")
            self.assertEqual(store.digest("g2")["footer"], "")
