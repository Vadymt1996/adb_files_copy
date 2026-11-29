import os
import tempfile
import unittest

from journal import Journal


class TestJournal(unittest.TestCase):
    def test_record_appends_one_clean_line_per_call(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "operations.log")
            journal = Journal(path)
            journal.record("delete-source", "/sdcard/a\tb", "C:\\x", "ok")
            journal.record("delete", "/sdcard/c", result="error", detail="line1\nline2")
            with open(path, encoding="utf-8") as f:
                lines = f.read().splitlines()
            self.assertEqual(len(lines), 2)
            self.assertEqual(lines[0].split("\t")[1:5], ["delete-source", "/sdcard/a b", "C:\\x", "ok"])
            self.assertEqual(lines[1].split("\t")[5], "line1 line2")

    def test_unwritable_journal_does_not_raise(self):
        with tempfile.TemporaryDirectory() as tmp:
            Journal(tmp).record("delete", "/sdcard/a")  # шлях є папкою


if __name__ == "__main__":
    unittest.main()
