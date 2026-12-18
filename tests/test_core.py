import json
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
        self.assertEqual(buttons[0], [("🗑 1", "d:3"), ("🗑 2", "d:2"), ("🗑 3", "d:4")])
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

    def test_schema_matches_providers(self):
        from daily_brief import config
        schema = config.SCHEMA["properties"]["mail"]["items"]["properties"]["provider"]["enum"]
        self.assertEqual(sorted(schema), sorted(config.PROVIDERS))

    def test_example_is_valid(self):
        from daily_brief import config
        example = json.loads((Path(__file__).parent.parent / "config.example.json").read_text())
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
