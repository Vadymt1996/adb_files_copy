import hashlib
import os
import shlex
import tempfile
import unittest
from unittest.mock import patch

from journal import Journal
from transfer import DummyLocalPane, TransferEngine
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


class FakePhone:
    """Мінімальна імітація shell-команд, які використовують переміщення та звірка"""

    def __init__(self, files):
        self.files = dict(files)
        self.dirs = {"/sdcard/DCIM"}
        self.broken_md5 = False
        self.commands = []

    def run(self, args, device_id=None, timeout=20, strip_output=False):
        cmd = args[-1]
        self.commands.append(cmd)
        if cmd.startswith("find "):
            root = shlex.split(cmd)[1].rstrip("/")
            lines = [f"directory|4096|{root}/"]
            lines += [f"regular file|{len(v)}|{k}" for k, v in self.files.items() if k.startswith(root + "/")]
            return 0, "\n".join(lines) + "\n", ""
        if cmd.startswith("md5sum "):
            if self.broken_md5:
                return 127, "", "md5sum: not found"
            out = [f"{hashlib.md5(self.files[p]).hexdigest()}  {p}" for p in shlex.split(cmd)[1:] if p in self.files]
            return 0, "\n".join(out) + "\n", ""
        if cmd.startswith("for f in "):
            paths = shlex.split(cmd[len("for f in "):cmd.index("; do ")])
            for path in paths:
                self.files.pop(path, None)
            return 0, "\n".join(paths) + "\n", ""
        if cmd.startswith("rmdir "):
            for part in cmd.split("; "):
                path = shlex.split(part)[1]
                if not any(k.startswith(path + "/") for k in self.files):
                    self.dirs.discard(path)
            return 0, "", ""
        if cmd.startswith("[ -e "):
            path = shlex.split(cmd)[2]
            return 0, "LEFT\n" if path in self.dirs else "GONE\n", ""
        raise AssertionError(f"Неочікувана команда: {cmd}")


class TestMoveFromPhone(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.dst = self._tmp.name
        self.phone = FakePhone({"/sdcard/DCIM/a.jpg": b"AAAA", "/sdcard/DCIM/b.jpg": b"BBBB"})
        self.errors = []
        self.on_pull = lambda remote: None

    def tearDown(self):
        self._tmp.cleanup()

    def _move(self, skip_dupes=False):
        engine = TransferEngine()

        def fake_pull(remote, local, progress_cb, device_id, startupinfo=None):
            os.makedirs(os.path.dirname(local), exist_ok=True)
            with open(local, "wb") as f:
                f.write(self.phone.files[remote])
            self.on_pull(remote)
            return True, ""

        with patch("adb_client.run_adb", self.phone.run), patch("verify.run_adb", self.phone.run), \
             patch.object(engine, "pull_phone_file", side_effect=fake_pull):
            return engine.execute_transfer(
                [{"name": "DCIM", "is_dir": True, "is_link": False, "size": None}],
                DummyLocalPane("/sdcard", mode="phone"), DummyLocalPane(self.dst, mode="pc"),
                is_move=True, delete_source=True, skip_dupes=skip_dupes, device_id="FAKE",
                on_error=lambda name, err: self.errors.append(err),
            )

    def test_verified_files_and_empty_folder_are_removed(self):
        self.assertEqual(self._move(), (1, 0, 1))
        self.assertEqual(self.phone.files, {})
        self.assertNotIn("/sdcard/DCIM", self.phone.dirs)
        self.assertFalse(any("rm -rf" in c for c in self.phone.commands))

    def test_skipped_duplicate_with_other_content_is_kept(self):
        _write(os.path.join(self.dst, "DCIM", "a.jpg"), b"XXXX")
        self.assertEqual(self._move(skip_dupes=True), (0, 0, 0))
        self.assertEqual(list(self.phone.files), ["/sdcard/DCIM/a.jpg"])
        self.assertIn("вміст різний", self.errors[0])

    def test_all_identical_duplicates_are_removed_without_copying(self):
        _write(os.path.join(self.dst, "DCIM", "a.jpg"), b"AAAA")
        _write(os.path.join(self.dst, "DCIM", "b.jpg"), b"BBBB")
        self.assertEqual(self._move(skip_dupes=True), (0, 1, 1))
        self.assertEqual(self.phone.files, {})

    def test_md5_failure_keeps_everything(self):
        self.phone.broken_md5 = True
        self.assertEqual(self._move(), (0, 0, 0))
        self.assertEqual(len(self.phone.files), 2)
        self.assertEqual(len(self.errors), 1)

    def test_file_that_appears_during_transfer_survives(self):
        self.on_pull = lambda remote: self.phone.files.setdefault("/sdcard/DCIM/new.jpg", b"NEW!")
        self.assertEqual(self._move(), (0, 0, 0))
        self.assertEqual(list(self.phone.files), ["/sdcard/DCIM/new.jpg"])
        self.assertEqual(len(self.errors), 1)

    def test_really_empty_phone_folder_still_moves(self):
        self.phone.files = {}
        self.assertEqual(self._move(), (1, 0, 1))
        self.assertNotIn("/sdcard/DCIM", self.phone.dirs)


class TestPhoneToPhoneMove(unittest.TestCase):
    def _move(self, answers):
        engine = TransferEngine()
        commands, errors = [], []

        def fake(args, device_id=None, timeout=20, strip_output=False):
            cmd = args[-1]
            commands.append(cmd)
            for prefix, reply in answers:
                if cmd.startswith(prefix):
                    return reply(cmd) if callable(reply) else reply
            return 0, "", ""

        with patch("transfer.run_adb", fake), patch("verify.run_adb", fake), patch("adb_client.run_adb", fake):
            result = engine.execute_transfer(
                [{"name": "a.jpg", "is_dir": False, "is_link": False, "size": 4}],
                DummyLocalPane("/sdcard/A", mode="phone"), DummyLocalPane("/sdcard/B", mode="phone"),
                is_move=True, delete_source=True, device_id="FAKE",
                on_error=lambda name, err: errors.append(err),
            )
        return result, commands, errors

    def test_free_destination_is_a_plain_rename(self):
        result, commands, errors = self._move([("if [ -e ", (0, "MOVED\n", ""))])
        self.assertEqual((result, errors), ((1, 0, 1), []))
        self.assertEqual(len(commands), 1)
        self.assertNotIn("mv -f", commands[0])

    def test_existing_different_file_is_not_overwritten_or_deleted(self):
        def md5(cmd):
            path = shlex.split(cmd)[1]
            digest = ("a" if "/A/" in path else "b") * 32
            return 0, f"{digest}  {path}\n", ""

        result, commands, errors = self._move([
            ("if [ -e ", (0, "EXISTS\n", "")),
            ("md5sum ", md5),
            ("[ '/sdcard/A/a.jpg' -ef ", (0, "0\n", "")),
        ])
        self.assertEqual(result, (0, 0, 0))
        self.assertIn("вміст різний", errors[0])
        self.assertFalse(any(c.startswith("for f in ") for c in commands))

    def test_timeout_during_rename_keeps_source(self):
        result, commands, errors = self._move([("if [ -e ", (-1, "", "Timeout"))])
        self.assertEqual(result, (0, 0, 0))
        self.assertEqual((len(commands), len(errors)), (1, 1))


class TestPcFolderMove(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = self._tmp.name
        self.src = os.path.join(self.tmp, "src")
        self.dst = os.path.join(self.tmp, "dst")
        os.makedirs(self.src)
        self.errors = []

    def tearDown(self):
        self._tmp.cleanup()

    def _move(self, name, skip_dupes=False):
        return TransferEngine().execute_transfer(
            [{"name": name, "is_dir": True, "is_link": False, "size": None}],
            DummyLocalPane(self.src, mode="pc"), DummyLocalPane(self.dst, mode="pc"),
            is_move=True, delete_source=True, skip_dupes=skip_dupes,
            on_error=lambda n, err: self.errors.append(err),
        )

    @unittest.skipUnless(os.name == "nt", "junction є лише на Windows")
    def test_source_folder_that_is_a_junction_keeps_its_target(self):
        import _winapi

        target = os.path.join(self.tmp, "real_photos")
        _write(os.path.join(target, "a.jpg"), b"AAAA")
        _write(os.path.join(target, "sub", "b.jpg"), b"BBBB")
        os.makedirs(os.path.join(self.dst, "Photos"))  # злиття: шлях з копіюванням, не rename
        _winapi.CreateJunction(target, os.path.join(self.src, "Photos"))

        self.assertEqual(self._move("Photos"), (0, 0, 0))
        self.assertTrue(os.path.isfile(os.path.join(target, "a.jpg")))
        self.assertTrue(os.path.isfile(os.path.join(target, "sub", "b.jpg")))
        self.assertTrue(os.path.isdir(os.path.join(self.src, "Photos")))
        self.assertTrue(os.path.isfile(os.path.join(self.dst, "Photos", "sub", "b.jpg")))
        self.assertIn("junction", self.errors[0])

    def test_all_duplicates_move_keeps_empty_subfolders(self):
        _write(os.path.join(self.src, "Album", "a.jpg"), b"AAAA")
        os.makedirs(os.path.join(self.src, "Album", "empty", "deeper"))
        _write(os.path.join(self.dst, "Album", "a.jpg"), b"AAAA")

        self.assertEqual(self._move("Album", skip_dupes=True), (0, 1, 1))
        self.assertFalse(os.path.exists(os.path.join(self.src, "Album")))
        self.assertTrue(os.path.isdir(os.path.join(self.dst, "Album", "empty", "deeper")))


if __name__ == "__main__":
    unittest.main()
