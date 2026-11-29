# Verified Delete (md5 + journal) Implementation Plan

> **Для виконавця (агента):** виконуй задачі по черзі, крок за кроком, позначаючи `- [x]`. Спочатку тест, потім код. Не переходь далі, поки тести не зелені.

**Goal:** при переміщенні видаляти лише ті файли, md5 копії яких підтверджено, і вести журнал видалень.

**Architecture:** новий `verify.py` вирішує, що можна видаляти, і видаляє пофайлово; новий `journal.py` пише `operations.log`; `transfer.py` викликає `verify` замість перевірок за розміром.

**Tech Stack:** Python 3.10+, лише стандартна бібліотека, `unittest`, Tkinter, ADB.

**Специфікація:** `docs/superpowers/specs/2026-11-29-verified-delete-design.md`. Якщо план суперечить специфікації, зупинись і запитай.

## Обмеження

- Працюй на гілці `feature/md5-verified-delete`. **Не пушити і не вливати в `main`.**
- **Не запускати жодних команд на реальному телефоні.** У тестах adb завжди імітований.
- Без сторонніх залежностей. Повідомлення для користувача та коментарі українською.
- Не видаляти й не послаблювати наявні тести, крім одного, названого в Задачі 3.
- `InterruptedError` є підкласом `OSError`: перед `except OSError` завжди пропускай його далі.
- `ok = True` у `transfer.py` ставиться **тільки після** успішного видалення джерела.

Запуск тестів: `python -m unittest discover -s tests -v`. Перед початком: 20 тестів, OK.

## Карта файлів

| Файл | Дія | Відповідальність |
|---|---|---|
| `journal.py` | створити | запис `operations.log` |
| `verify.py` | створити | md5, порівняння, видалення підтвердженого |
| `transfer.py` | змінити | планування дублікатів, виклики `verify` |
| `adb_files_copy.py` | змінити | передати `Journal`, записувати F8 |
| `space_analyzer.py` | змінити | записувати видалення |
| `tests/test_verify.py` | створити | тести нових правил |
| `tests/test_core.py` | змінити | один застарілий тест |
| `.gitignore`, `README.md` | змінити | `operations.log`, опис |

### Задача 0: гілка

- [x] `git switch -c feature/md5-verified-delete`
- [x] `git add docs && git commit -m "Add verified delete spec and plan"`

---

### Задача 1: журнал

**Files:** Create `journal.py`, `tests/test_verify.py`.

- [x] **Крок 1: тест.** Створи `tests/test_verify.py`:

```python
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
```

- [x] **Крок 2:** запусти тести, очікується `ModuleNotFoundError: journal`.
- [x] **Крок 3:** створи `journal.py`:

```python
import os
import threading
from datetime import datetime

DEFAULT_LOG_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "operations.log")


class Journal:
    """Дописує по одному рядку на кожну дію з файлами. Помилка запису не зупиняє операцію."""

    def __init__(self, path=DEFAULT_LOG_PATH):
        self.path = path
        self._lock = threading.Lock()

    def record(self, action, source, destination="", result="ok", detail=""):
        fields = [datetime.now().strftime("%Y-%m-%d %H:%M:%S"), action, source, destination, result, detail]
        line = "\t".join(str(v).replace("\t", " ").replace("\r", " ").replace("\n", " ") for v in fields)
        try:
            with self._lock, open(self.path, "a", encoding="utf-8", errors="replace") as f:
                f.write(line + "\n")
        except OSError:
            pass


class NullJournal:
    def record(self, *args, **kwargs):
        pass
```

- [x] **Крок 4:** тести зелені. Додай `operations.log` у `.gitignore`.
- [x] **Крок 5:** `git add journal.py tests/test_verify.py .gitignore && git commit -m "Add operations journal"`

---

### Задача 2: `verify.py`

**Files:** Create `verify.py`; Modify `tests/test_verify.py`.

- [x] **Крок 1: тести.** Додай у `tests/test_verify.py` (імпорти нагору):

```python
from verify import remove_empty_dirs, remove_verified


def _write(path, data):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "wb") as f:
        f.write(data)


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
```

- [x] **Крок 2:** тести падають з `ModuleNotFoundError: verify`.
- [x] **Крок 3:** створи `verify.py`:

```python
"""Звірка вмісту за md5 і видалення лише підтверджених копій."""
import hashlib
import os

from adb_client import adb_quote, run_adb
from journal import NullJournal

MAX_CMD_CHARS = 5000
CHUNK_SIZE = 1024 * 1024
PHONE_HASH_BYTES_PER_SEC = 20 * 1024 * 1024


def _check_abort(is_aborted_fn):
    if is_aborted_fn is not None and is_aborted_fn():
        raise InterruptedError("Операцію скасовано")


def _batches(items, cost_fn):
    batch, used = [], 0
    for item in items:
        cost = cost_fn(item)
        if batch and used + cost > MAX_CMD_CHARS:
            yield batch
            batch, used = [], 0
        batch.append(item)
        used += cost
    if batch:
        yield batch


def md5_local(path, is_aborted_fn=None):
    """md5 локального файлу або None, якщо його не вдалося прочитати."""
    digest = hashlib.md5()
    try:
        with open(path, "rb") as f:
            while True:
                _check_abort(is_aborted_fn)
                chunk = f.read(CHUNK_SIZE)
                if not chunk:
                    break
                digest.update(chunk)
    except InterruptedError:
        raise
    except OSError:
        return None
    return digest.hexdigest()


def md5_phone(files, device_id, is_aborted_fn=None):
    """files: [(path, size)]. Повертає {path: md5} лише для файлів, які вдалося порахувати."""
    result = {}
    for batch in _batches(files, lambda item: len(adb_quote(item[0])) + 1):
        _check_abort(is_aborted_fn)
        wanted = {path for path, _ in batch}
        timeout = 60 + sum(size or 0 for _, size in batch) // PHONE_HASH_BYTES_PER_SEC
        cmd = "md5sum " + " ".join(adb_quote(path) for path, _ in batch)
        _, out, _ = run_adb(["shell", cmd], device_id=device_id, timeout=timeout)
        for line in out.splitlines():
            digest, path = line[:32], line[34:]
            if path in wanted and len(digest) == 32 and all(c in "0123456789abcdef" for c in digest):
                result[path] = digest
    return result


def _hash_files(mode, files, device_id, is_aborted_fn):
    if mode == "phone":
        return md5_phone(files, device_id, is_aborted_fn)
    hashes = {}
    for path, _ in files:
        digest = md5_local(path, is_aborted_fn)
        if digest:
            hashes[path] = digest
    return hashes


def _aliased_sources(pairs, src_mode, dst_mode, device_id):
    """Джерела, які є тим самим файлом, що й призначення. Неясна відповідь вважається збігом."""
    if src_mode != dst_mode:
        return set()
    aliased = set()
    if src_mode == "pc":
        for src, dst, _ in pairs:
            try:
                if os.path.exists(dst) and os.path.samefile(src, dst):
                    aliased.add(src)
            except OSError:
                aliased.add(src)
        return aliased

    def command(pair):
        return f"[ {adb_quote(pair[0])} -ef {adb_quote(pair[1])} ] && echo 1 || echo 0"

    for batch in _batches(pairs, lambda pair: len(command(pair)) + 2):
        _, out, _ = run_adb(["shell", "; ".join(command(p) for p in batch)], device_id=device_id, timeout=60)
        answers = out.split()
        if len(answers) != len(batch):
            answers = ["1"] * len(batch)
        aliased.update(pair[0] for pair, answer in zip(batch, answers) if answer != "0")
    return aliased


def _reached_through_link(path, root):
    """True, якщо всередині root на шляху до path є symlink або junction."""
    expected = os.path.join(os.path.realpath(root), os.path.relpath(path, root))
    return os.path.normcase(os.path.realpath(path)) != os.path.normcase(os.path.normpath(expected))


def _delete_files(mode, paths, device_id):
    """Повертає множину шляхів, яких після видалення справді немає."""
    deleted = set()
    if mode == "pc":
        for path in paths:
            try:
                os.remove(path)
                deleted.add(path)
            except OSError:
                pass
        return deleted

    for batch in _batches(paths, lambda path: len(adb_quote(path)) + 1):
        quoted = " ".join(adb_quote(path) for path in batch)
        cmd = (
            f"for f in {quoted}; do rm -f \"$f\" 2>/dev/null; "
            "[ -e \"$f\" ] || [ -L \"$f\" ] || printf '%s\\n' \"$f\"; done"
        )
        _, out, _ = run_adb(["shell", cmd], device_id=device_id, timeout=60)
        deleted.update(set(out.splitlines()) & set(batch))
    return deleted


def remove_verified(pairs, src_mode, dst_mode, device_id=None, journal=None, is_aborted_fn=None, src_root=None):
    """pairs: [(src, dst, size)]. Видаляє src лише при однаковому md5.

    Повертає [(src, причина)] для всього, що лишилося.
    """
    journal = journal or NullJournal()
    problems = []
    candidates = []
    for src, dst, size in pairs:
        if src_mode == "pc" and src_root and _reached_through_link(src, src_root):
            problems.append((src, "доступний лише через посилання або junction"))
        else:
            candidates.append((src, dst, size))

    _check_abort(is_aborted_fn)
    src_hashes = _hash_files(src_mode, [(s, n) for s, _, n in candidates], device_id, is_aborted_fn)
    dst_hashes = _hash_files(dst_mode, [(d, n) for _, d, n in candidates], device_id, is_aborted_fn)
    aliased = _aliased_sources(candidates, src_mode, dst_mode, device_id)

    confirmed = {}
    for src, dst, _ in candidates:
        if src in aliased:
            problems.append((src, "джерело і копія є тим самим файлом"))
        elif src not in src_hashes or dst not in dst_hashes:
            problems.append((src, "не вдалося порахувати md5"))
        elif src_hashes[src] != dst_hashes[dst]:
            problems.append((src, "вміст різний"))
        else:
            confirmed[src] = dst

    _check_abort(is_aborted_fn)
    deleted = _delete_files(src_mode, list(confirmed), device_id)
    for src, dst in confirmed.items():
        if src in deleted:
            journal.record("delete-source", src, dst, "ok", "md5 " + src_hashes[src])
        else:
            problems.append((src, "не вдалося видалити"))

    destinations = {src: dst for src, dst, _ in pairs}
    for src, reason in problems:
        journal.record("keep-source", src, destinations.get(src, ""), "kept", reason)
    return problems


def remove_empty_dirs(mode, root, rel_dirs, device_id=None):
    """Прибирає лише порожні папки, від найглибших. True, якщо root більше немає."""
    ordered = sorted((d for d in rel_dirs if d), key=lambda d: d.count("/"), reverse=True)
    if mode == "pc":
        paths = [os.path.join(root, *d.split("/")) for d in ordered]
        for path in paths:
            if not _reached_through_link(path, root):
                try:
                    os.rmdir(path)
                except OSError:
                    pass
        try:
            os.rmdir(root)
        except OSError:
            pass
        return not os.path.exists(root)

    base = root.rstrip("/")
    paths = [f"{base}/{d}" for d in ordered] + [base]
    for batch in _batches(paths, lambda path: len(adb_quote(path)) + 22):
        cmd = "; ".join(f"rmdir {adb_quote(path)} 2>/dev/null" for path in batch)
        run_adb(["shell", cmd], device_id=device_id, timeout=60)
    _, out, _ = run_adb(["shell", f"[ -e {adb_quote(base)} ] && echo LEFT || echo GONE"], device_id=device_id)
    return out.strip() == "GONE"
```

- [x] **Крок 4:** тести зелені.
- [x] **Крок 5:** `git add verify.py tests/test_verify.py && git commit -m "Add md5-verified source removal"`

---

### Задача 3: підключити до `TransferEngine`

**Files:** Modify `transfer.py`, `tests/test_verify.py`, `tests/test_core.py`.

- [ ] **Крок 1: тести з імітованим телефоном.** Додай у `tests/test_verify.py`:

```python
import hashlib
import shlex
from unittest.mock import patch

from transfer import DummyLocalPane, TransferEngine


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
```

- [ ] **Крок 2:** переконайся, що ці тести падають.
- [ ] **Крок 3: зміни в `transfer.py`.**

Імпорти:

```python
from journal import NullJournal
from verify import remove_empty_dirs, remove_verified
```

Конструктор і новий метод (метод поставити перед `execute_transfer`):

```python
    def __init__(self, journal=None):
        self.current_process = None
        self.abort_transfer = False
        self.journal = journal or NullJournal()

    def _remove_source(self, entry, src_mode, dst_mode, device_id):
        """Видаляє джерело лише за підтвердженим md5. Кидає RuntimeError, якщо щось лишилося."""
        src_root, dst_root = entry["src_path"], entry["dst_path"]

        if src_mode == "pc" and entry["is_folder"] and entry["item"].get("is_link"):
            os.rmdir(src_root)  # прибираємо лише саме посилання
            return

        def join(mode, root, rel):
            return f"{root.rstrip('/')}/{rel}" if mode == "phone" else os.path.join(root, *rel.split("/"))

        if entry["is_folder"]:
            files = list(entry.get("rel_files", [])) + list(entry.get("rel_skipped", []))
            pairs = [(join(src_mode, src_root, rel), join(dst_mode, dst_root, rel), size) for rel, size in files]
        else:
            pairs = [(src_root, dst_root, entry.get("verify_size", entry["expected_size"]))]

        problems = remove_verified(
            pairs, src_mode, dst_mode, device_id=device_id, journal=self.journal,
            is_aborted_fn=lambda: self.abort_transfer,
            src_root=src_root if entry["is_folder"] else None,
        )
        root_gone = True
        if entry["is_folder"]:
            root_gone = remove_empty_dirs(src_mode, src_root, entry.get("rel_dirs", []), device_id=device_id)

        if problems:
            path, reason = problems[0]
            name = os.path.basename(path.rstrip("/"))
            raise RuntimeError(f"Оригінал лишено ({len(problems)} ф.): «{name}»: {reason}")
        if not root_gone:
            raise RuntimeError("Оригінал лишено: у папці джерела є файли, яких не було у списку")
```

Планування, окремий файл. Замість наявного `if is_dupe:`:

```python
                if is_dupe:
                    if not delete_source:
                        skipped_count += 1
                        continue
                    work_queue.append({
                        "item": item, "name": name, "is_folder": False,
                        "src_path": src_path, "dst_path": dst_path,
                        "expected_size": 0, "verify_size": item_size, "only_dupes": True,
                    })
                    continue
```

Планування, папка. Перед `rel_dirs = []` додай `only_dupes = False`. Замість блоку `if dst_dir_exists:`:

```python
                    if dst_dir_exists:
                        if not delete_source:
                            skipped_count += 1
                            continue
                        only_dupes = True
```

У словник, що додається в `work_queue` наприкінці планування, додай два ключі (`all_files` існує лише для папок не в режимі телефон → телефон, тому обчислюй усередині того `if`):

```python
                "rel_skipped": rel_skipped,
                "only_dupes": only_dupes,
```

де перед `rel_dirs = []` також `rel_skipped = []`, а одразу після `expected_size = sum(sz for _, sz in rel_files)`:

```python
                copied = {rel for rel, _ in rel_files}
                rel_skipped = [(rel, sz) for rel, sz in all_files if rel not in copied]
```

Виконання. Першою гілкою всередині `try:` (наступна гілка `if src_mode == "phone"...` стає `elif`):

```python
                if entry.get("only_dupes"):
                    self._remove_source(entry, src_mode, dst_mode, device_id)
                    skipped_count += 1
                    deleted_count += 1

                elif src_mode == "phone" and dst_mode == "pc":
```

Далі заміни **кожне** місце видалення джерела у сценаріях 1, 2 і 4.

Окремий файл (телефон → ПК, ПК → телефон, ПК → ПК), після копіювання, коли `ok` істинний:

```python
                        if ok and delete_source:
                            ok = False
                            self._remove_source(entry, src_mode, dst_mode, device_id)
                            deleted_count += 1
                            ok = True
```

У ПК → ПК окремого файлу `copy_pc_file_chunked` не повертає значення, тому там після копіювання:

```python
                        if delete_source:
                            self._remove_source(entry, src_mode, dst_mode, device_id)
                            deleted_count += 1
                        ok = True
```

Папка (усі три сценарії), після циклу копіювання:

```python
                        if delete_source:
                            self._remove_source(entry, src_mode, dst_mode, device_id)
                            deleted_count += 1
                        ok = True
```

Прибери змінну `all_verified`, перевірки розміру перед видаленням, `rm -rf`, `shutil.rmtree(src_path)` і пост-перевірку через `collect_phone_folder_tree` у сценаріях 1, 2, 4. `verify_phone_item` у плануванні дублікатів **залишається**.

ПК → ПК, гілка `shutil.move` лишається, після `shutil.move(src_path, dst_path)` додай:

```python
                        self.journal.record("move", src_path, dst_path)
```

- [ ] **Крок 4:** у `tests/test_core.py` видали **лише** тест `test_really_empty_phone_folder_still_moves`: він очікує `rm -rf`. Натомість додай у `TestMoveFromPhone`:

```python
    def test_really_empty_phone_folder_still_moves(self):
        self.phone.files = {}
        self.assertEqual(self._move(), (1, 0, 1))
        self.assertNotIn("/sdcard/DCIM", self.phone.dirs)
```

- [ ] **Крок 5:** усі тести зелені, зокрема `test_critical_bug1_same_file_copy_never_truncates_file` і `test_pc_folder_is_kept_when_push_cannot_be_verified`.
- [ ] **Крок 6:** `git add transfer.py tests && git commit -m "Delete move sources only after md5 verification"`

---

### Задача 4: телефон → телефон

**Files:** Modify `transfer.py`, `tests/test_verify.py`.

- [ ] **Крок 1: тести.**

```python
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
```

- [ ] **Крок 2:** тести падають.
- [ ] **Крок 3:** додай методи в `TransferEngine`:

```python
    def _phone_rename(self, src_path, dst_path, device_id):
        """True, якщо перейменовано. False, якщо треба копіювати зі звіркою."""
        q_src, q_dst = adb_quote(src_path), adb_quote(dst_path)
        ret, out, err = run_adb(
            ["shell", f"if [ -e {q_dst} ] || [ -L {q_dst} ]; then echo EXISTS; else mv {q_src} {q_dst} && echo MOVED; fi"],
            device_id=device_id, timeout=60,
        )
        if "MOVED" in out:
            return True
        if ret == -1:
            raise RuntimeError(err or "Стан переміщення невідомий, перевірте обидві папки")
        return False

    def _phone_copy_missing(self, entry, device_id):
        """Копіює лише відсутні в цілі файли. Наявні не перезаписує."""
        src_path, dst_path = entry["src_path"], entry["dst_path"]
        if entry["is_folder"]:
            rel_dirs, rel_files = collect_phone_folder_tree(src_path, device_id=device_id)
            base = dst_path.rstrip("/")
            ensure_phone_dirs([base] + [f"{base}/{d}" for d in rel_dirs if d], device_id=device_id)
            entry["rel_dirs"], entry["rel_files"] = rel_dirs, rel_files
            pairs = [(f"{src_path.rstrip('/')}/{rel}", f"{base}/{rel}") for rel, _ in rel_files]
        else:
            pairs = [(src_path, dst_path)]
        for src, dst in pairs:
            if self.abort_transfer:
                raise InterruptedError("Операцію скасовано")
            q_src, q_dst = adb_quote(src), adb_quote(dst)
            run_adb(["shell", f"[ -e {q_dst} ] || [ -L {q_dst} ] || cp {q_src} {q_dst}"], device_id=device_id, timeout=600)
```

Невдале `cp` окремо не перевіряється: звірка md5 не пропустить видалення.

- [ ] **Крок 4:** у сценарії 3 заміни всю гілку `if delete_source:` (з `mv -f`, `cp -rf`, `rm -rf`) на:

```python
                    if delete_source:
                        if self._phone_rename(src_path, dst_path, dev_str):
                            self.journal.record("move", src_path, dst_path)
                        else:
                            self._phone_copy_missing(entry, dev_str)
                            self._remove_source(entry, "phone", "phone", dev_str)
                        ok = True
                        deleted_count += 1
```

Гілка `else:` (звичайне копіювання) не змінюється.

- [ ] **Крок 5:** тести зелені.
- [ ] **Крок 6:** `git add transfer.py tests/test_verify.py && git commit -m "Verify phone-to-phone moves and never overwrite"`

---

### Задача 5: журнал в інтерфейсі та документація

**Files:** Modify `adb_files_copy.py`, `space_analyzer.py`, `README.md`.

- [ ] **Крок 1:** у `adb_files_copy.py` імпортуй `from journal import Journal`; там, де створюється `TransferEngine()` у `ADBFileBrowserApp.__init__`:

```python
        self.journal = Journal()
        self.transfer_engine = TransferEngine(journal=self.journal)
```

- [ ] **Крок 2:** у `_delete_worker`. У гілці телефона після отримання `ret, out, err`:

```python
                self.journal.record(
                    "delete", remote_path, result="ok" if ret == 0 else "error",
                    detail="" if ret == 0 else (err or out).strip(),
                )
```

У гілці ПК: після `deleted += 1` додай `self.journal.record("delete", local_path)`, а в `except Exception as e:` додай `self.journal.record("delete", local_path, result="error", detail=str(e))`.

- [ ] **Крок 3:** у `space_analyzer.py`, `action_delete_selected` → `task()`, після `execute_adb_command(["shell", del_cmd], ...)`:

```python
                journal = getattr(self.app, "journal", None)
                if journal is not None:
                    journal.record(
                        "delete", p, result="ok" if ret == 0 else "error",
                        detail="" if ret == 0 else (err or out).strip(),
                    )
```

- [ ] **Крок 4:** `README.md`: у «Розумна передача та синхронізація» напиши, що при переміщенні оригінал видаляється лише після звірки md5, а дії записуються в `operations.log`. У «Структура проєкту» додай `verify.py`, `journal.py`, `tests/test_verify.py`.
- [ ] **Крок 5:** усі тести зелені; `python -c "import adb_files_copy, space_analyzer, verify, journal"` без помилок.
- [ ] **Крок 6:** `git add adb_files_copy.py space_analyzer.py README.md && git commit -m "Log deletions to operations journal"`

## Звіт виконавця

Наприкінці перелічи: хеші комітів, повний вивід тестів, усе, що зробив інакше, ніж у плані, і чому. Не пиши, що щось перевірено на телефоні: це робить власник вручну.

## Ручна перевірка власником (на тестових копіях файлів)

1. F6 папки телефон → ПК: файли переїхали, папка на телефоні зникла, є рядки в `operations.log`.
2. Те саме, коли на ПК уже є файл з тим самим ім'ям і розміром, але іншим вмістом: оригінал лишився, є повідомлення «вміст різний».
3. F6 між папками телефона з наявним однойменним файлом: ніщо не перезаписано.
4. F6 великого відео й «Скасувати» після 100% копіювання, поки триває звірка (рядок стану в цей час не змінюється): оригінал лишається, якщо скасування встигло до видалення.
