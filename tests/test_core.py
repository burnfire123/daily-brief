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


class RenderTest(unittest.TestCase):
    def test_groups_low_importance(self):
        m = Mail("gmail", 1, 1, "", "Lidl <n@lidl.ro>", "Oferte <b>", "")
        entries = [
            digest.Entry(1, m, llm.Summary("reclama", 1, "reclamă")),
            digest.Entry(2, m, llm.Summary("personal", 3, "ceva")),
            digest.Entry(3, m, llm.Summary("autoritati", 5, "urgent")),
            digest.Entry(4, m, None),
        ]
        msgs = list(digest.render(entries, ["yahoo: timeout"], datetime(2026, 12, 18, 8, 0)))
        self.assertIn("4 mailuri noi, 3 de citit", msgs[0][0])
        self.assertIn("yahoo: timeout", msgs[0][0])
        self.assertTrue(msgs[1][0].startswith("<b>5/5"))
        self.assertEqual(msgs[1][1], [[("🗑 Șterge", "d:3"), ("✓ Păstrează", "k:3")]])
        self.assertIn("Fără rezumat", "".join(t for t, *_ in msgs))
        low = msgs[-1]
        self.assertIn("Oferte &lt;b&gt;", low[0])
        self.assertEqual(low[3], [1])
        self.assertTrue(low[1][0][0][1].startswith("dg:"))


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


class ScheduleTest(unittest.TestCase):
    def test_next_run(self):
        tz = ZoneInfo("Europe/Berlin")
        now = datetime(2026, 12, 18, 9, 0, tzinfo=tz)
        self.assertEqual(next_run(["08:00", "18:00"], tz, now).hour, 18)
        self.assertEqual(next_run(["08:00"], tz, now).day, 19)
        self.assertIsNone(next_run([], tz, now))


if __name__ == "__main__":
    unittest.main()
