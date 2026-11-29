import os
import tempfile
import unittest

from journal import Journal
from verify import remove_empty_dirs, remove_verified


def _write(path, data):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "wb") as f:
        f.write(data)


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


class TestRemoveVerifiedOnPc(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = self._tmp.name
        self.journal = Journal(os.path.join(self.tmp, "operations.log"))

    def tearDown(self):
        self._tmp.cleanup()

    def _p(self, *parts):
        return os.path.join(self.tmp, *parts)

    def _remove(self, pairs, **kwargs):
        return remove_verified(pairs, "pc", "pc", journal=self.journal, **kwargs)

    def test_identical_copy_is_deleted_and_different_content_is_kept(self):
        _write(self._p("src", "same"), b"AAAA")
        _write(self._p("dst", "same"), b"AAAA")
        _write(self._p("src", "diff"), b"AAAA")
        _write(self._p("dst", "diff"), b"BBBB")
        problems = self._remove([
            (self._p("src", "same"), self._p("dst", "same"), 4),
            (self._p("src", "diff"), self._p("dst", "diff"), 4),
        ])
        self.assertFalse(os.path.exists(self._p("src", "same")))
        self.assertTrue(os.path.exists(self._p("src", "diff")))
        self.assertEqual([p for p, _ in problems], [self._p("src", "diff")])
        with open(self.journal.path, encoding="utf-8") as f:
            self.assertEqual(len(f.read().splitlines()), 2)

    def test_missing_copy_is_kept(self):
        _write(self._p("src", "a"), b"AAAA")
        problems = self._remove([(self._p("src", "a"), self._p("dst", "a"), 4)])
        self.assertTrue(os.path.exists(self._p("src", "a")))
        self.assertEqual(len(problems), 1)

    def test_same_file_under_two_names_is_kept(self):
        _write(self._p("src", "a"), b"AAAA")
        os.makedirs(self._p("dst"))
        os.link(self._p("src", "a"), self._p("dst", "a"))
        problems = self._remove([(self._p("src", "a"), self._p("dst", "a"), 4)])
        self.assertTrue(os.path.exists(self._p("src", "a")))
        self.assertEqual(len(problems), 1)

    def test_abort_deletes_nothing(self):
        _write(self._p("src", "a"), b"AAAA")
        _write(self._p("dst", "a"), b"AAAA")
        with self.assertRaises(InterruptedError):
            self._remove([(self._p("src", "a"), self._p("dst", "a"), 4)], is_aborted_fn=lambda: True)
        self.assertTrue(os.path.exists(self._p("src", "a")))

    @unittest.skipUnless(os.name == "nt", "junction є лише на Windows")
    def test_nothing_is_deleted_through_a_junction(self):
        import _winapi

        _write(self._p("outside", "precious"), b"AAAA")
        _write(self._p("dst", "link", "precious"), b"AAAA")
        os.makedirs(self._p("src"))
        _winapi.CreateJunction(self._p("outside"), self._p("src", "link"))
        problems = self._remove(
            [(self._p("src", "link", "precious"), self._p("dst", "link", "precious"), 4)],
            src_root=self._p("src"),
        )
        remove_empty_dirs("pc", self._p("src"), ["", "link"])
        self.assertTrue(os.path.exists(self._p("outside", "precious")))
        self.assertTrue(os.path.exists(self._p("src", "link")))
        self.assertEqual(len(problems), 1)

    def test_remove_empty_dirs_keeps_folder_with_unknown_file(self):
        os.makedirs(self._p("src", "empty"))
        _write(self._p("src", "sub", "new"), b"x")
        self.assertFalse(remove_empty_dirs("pc", self._p("src"), ["", "empty", "sub"]))
        self.assertFalse(os.path.exists(self._p("src", "empty")))
        self.assertTrue(os.path.exists(self._p("src", "sub", "new")))


if __name__ == "__main__":
    unittest.main()
