import os
import shutil
import subprocess
import sys
import tempfile
import tkinter as tk
import unittest
from unittest.mock import MagicMock, patch

from adb_client import (
    adb_quote,
    format_eta,
    format_size,
    get_file_category,
    get_file_icon,
    make_ascii_bar,
    parse_find_stat_tree,
    parse_ls_la,
    parse_ls_lar_tree,
    run_adb,
)
from adb_files_copy import ADBFileBrowserApp
from space_analyzer import SpaceAnalyzerDialog
from transfer import (
    DummyLocalPane,
    SpeedTracker,
    TransferEngine,
    collect_pc_folder_tree,
    copy_pc_file_chunked,
    is_same_local_file,
    is_subpath_conflict,
    plan_push_operations,
)


class TestAdbClient(unittest.TestCase):
    def test_adb_quote_escapes_single_quotes_and_spaces(self):
        self.assertEqual(adb_quote("/sdcard/My Music"), "'/sdcard/My Music'")
        self.assertEqual(adb_quote("/sdcard/O'Connor's/Трек.flac"), "'/sdcard/O'\\''Connor'\\''s/Трек.flac'")

    def test_run_adb_blocks_device_command_when_device_id_is_none(self):
        with patch("adb_client.subprocess.run") as mock_run:
            rc, out, err = run_adb(["shell", "ls"], device_id=None)
            self.assertEqual(rc, -1)
            self.assertEqual(out, "")
            self.assertIn("від'єднано", err)
            mock_run.assert_not_called()

    def test_run_adb_allows_global_commands_without_device_id(self):
        fake_res = MagicMock(returncode=0, stdout="List of devices attached\n\n", stderr="")
        with patch("adb_client.subprocess.run", return_value=fake_res) as mock_run:
            rc, out, _ = run_adb(["devices"], device_id=None, strip_output=True)
            self.assertEqual(rc, 0)
            self.assertEqual(out, "List of devices attached")
            called_cmd = mock_run.call_args[0][0]
            self.assertEqual(called_cmd, ["adb", "devices"])

    def test_run_adb_handles_timeout(self):
        with patch("adb_client.subprocess.run", side_effect=subprocess.TimeoutExpired(cmd=["adb"], timeout=5)):
            rc, out, err = run_adb(["devices"], timeout=5)
            self.assertEqual(rc, -1)
            self.assertEqual(out, "")
            self.assertIn("Timeout", err)

    def test_parse_ls_la_handles_android_formats_symlinks_and_cyrillic(self):
        sample = "\n".join([
            "total 128",
            "drwxrwx--x  4 root sdcard_rw    4096 2026-11-20 01:15 .",
            "drwxr-xr-x  6 root root         4096 2026-11-20 01:15 ..",
            "drwxrwx---+ 3 u0_a150 media_rw  3488 2026-10-05 14:22 Мої Фотографії",
            "-rw-rw----  1 u0_a150 media_rw 98765 Nov  9 08:30 Звіт за рік (фінал).pdf",
            "-rw-rw----  1 u0_a150 media_rw  1024 Jan 15  2024 old_notes.txt",
            "lrwxrwxrwx  1 root root           21 2009-01-01 01:00 sdcard -> /storage/self/primary",
            "??????????  ? ?    ?               ?            ? broken_entry",
        ])
        entries = parse_ls_la(sample)
        by_name = {e["name"]: e for e in entries}

        self.assertNotIn(".", by_name)
        self.assertNotIn("..", by_name)
        self.assertEqual(len(entries), 4)

        self.assertTrue(by_name["Мої Фотографії"]["is_dir"])
        self.assertIsNone(by_name["Мої Фотографії"]["size"])

        pdf = by_name["Звіт за рік (фінал).pdf"]
        self.assertFalse(pdf["is_dir"])
        self.assertEqual(pdf["size"], 98765)

        txt = by_name["old_notes.txt"]
        self.assertEqual(txt["size"], 1024)
        self.assertEqual(txt["date"], "Jan 15 2024")

        lnk = by_name["sdcard"]
        self.assertTrue(lnk["is_link"])
        self.assertEqual(lnk["link_target"], "/storage/self/primary")

    def test_parse_find_stat_and_ls_lar_trees(self):
        stat_out = "\n".join([
            "directory|4096|/sdcard/Album",
            "directory|4096|/sdcard/Album/CD1",
            "regular file|123456|/sdcard/Album/cover.jpg",
            "regular empty file|0|/sdcard/Album/CD1/track01.flac",
        ])
        r_dirs, r_files = parse_find_stat_tree("/sdcard/Album", stat_out)
        self.assertEqual(r_dirs, ["", "CD1"])
        self.assertEqual(r_files, [("cover.jpg", 123456), ("CD1/track01.flac", 0)])

        ls_lar_out = "\n".join([
            "/sdcard/Album:",
            "total 16",
            "drwxrwx--x 2 root sdcard_rw 4096 2026-11-20 10:00 CD1",
            "-rw-rw---- 1 root sdcard_rw 5500 2026-11-20 10:00 cover.jpg",
            "",
            "/sdcard/Album/CD1:",
            "total 8",
            "-rw-rw---- 1 root sdcard_rw 99000 2026-11-20 10:01 song.ape",
        ])
        r_dirs2, r_files2 = parse_ls_lar_tree("/sdcard/Album", ls_lar_out)
        self.assertIn("CD1", r_dirs2)
        self.assertEqual(r_files2, [("cover.jpg", 5500), ("CD1/song.ape", 99000)])

    def test_formatters_and_unified_categories(self):
        self.assertEqual(format_size(None), "")
        self.assertEqual(format_size(None, none_str="0 Б"), "0 Б")
        self.assertEqual(format_size(0), "0 Б")
        self.assertEqual(format_size(512), "512 Б")
        self.assertEqual(format_size(2048), "2.0 КБ")
        self.assertEqual(format_size(5 * 1024 * 1024), "5.0 МБ")
        self.assertEqual(format_eta(65), "01:05")
        self.assertEqual(format_eta(3661), "1:01:01")
        self.assertIn("50.0%", make_ascii_bar(50.0, length=10))

        # Розширення, які раніше розходилися між модулями (.dng, .ape, .wv, .obb)
        self.assertEqual(get_file_category("RAW_001.DNG"), "Фото")
        self.assertEqual(get_file_category("Album.ape"), "Аудіо")
        self.assertEqual(get_file_category("Album.wv"), "Аудіо")
        self.assertEqual(get_file_category("main.102.pkg.obb"), "APK/Додатки")
        self.assertEqual(get_file_icon("RAW_001.dng", False), "🖼️ ")
        self.assertEqual(get_file_icon("Album.ape", False), "🎵 ")
        self.assertEqual(get_file_icon("main.obb", False), "📱 ")


class TestTransferAndDataSafety(unittest.TestCase):
    def test_critical_bug1_same_file_copy_never_truncates_file(self):
        """Регресійний тест Багу №1: копіювання файлу сам у себе НЕ обнуляє його вміст"""
        with tempfile.TemporaryDirectory() as tmpdir:
            fpath = os.path.join(tmpdir, "важливий_документ.txt")
            payload = b"Important non-empty payload 1234567890!\n" * 50
            with open(fpath, "wb") as f:
                f.write(payload)

            self.assertTrue(is_same_local_file(fpath, fpath))
            with self.assertRaises(shutil.SameFileError):
                copy_pc_file_chunked(fpath, fpath, progress_cb=None)

            # Перевіряємо, що файл не став порожнім!
            with open(fpath, "rb") as f:
                self.assertEqual(f.read(), payload)

            # Також перевіряємо через повний TransferEngine (ПК -> ПК, і copy, і move, skip_dupes=False)
            engine = TransferEngine()
            errors = []
            items = [{"name": "важливий_документ.txt", "is_dir": False, "is_link": False, "size": len(payload)}]
            src_pane = DummyLocalPane(tmpdir, mode="pc")
            dst_pane = DummyLocalPane(tmpdir, mode="pc")

            for is_move in (False, True):
                ok, skipped, deleted = engine.execute_transfer(
                    items=items,
                    src_pane=src_pane,
                    dst_pane=dst_pane,
                    is_move=is_move,
                    delete_source=is_move,
                    skip_dupes=False,
                    on_error=lambda name, err: errors.append((name, err)),
                )
                self.assertEqual(ok, 0)
                self.assertEqual(deleted, 0)
                with open(fpath, "rb") as f:
                    self.assertEqual(f.read(), payload)

            self.assertEqual(len(errors), 2)

    def test_subpath_conflict_detection_phone_and_pc(self):
        self.assertTrue(is_subpath_conflict("phone", "/sdcard/DCIM", "/sdcard/DCIM"))
        self.assertTrue(is_subpath_conflict("phone", "/sdcard/DCIM", "/sdcard/DCIM/Camera"))
        self.assertFalse(is_subpath_conflict("phone", "/sdcard/DCIM", "/sdcard/DCIM_Backup"))

        with tempfile.TemporaryDirectory() as tmpdir:
            src = os.path.join(tmpdir, "Photos")
            sub = os.path.join(src, "2026")
            sibling = os.path.join(tmpdir, "Photos_Backup")
            self.assertTrue(is_subpath_conflict("pc", src, src))
            self.assertTrue(is_subpath_conflict("pc", src, sub))
            self.assertFalse(is_subpath_conflict("pc", src, sibling))

    def test_collect_pc_folder_tree_and_copy_with_case_insensitive_skip_dupes(self):
        with tempfile.TemporaryDirectory() as src_root, tempfile.TemporaryDirectory() as dst_root:
            album_dir = os.path.join(src_root, "Rock")
            os.makedirs(os.path.join(album_dir, "CD1"))
            with open(os.path.join(album_dir, "cover.jpg"), "wb") as f:
                f.write(b"JPGDATA")
            with open(os.path.join(album_dir, "CD1", "track1.flac"), "wb") as f:
                f.write(b"FLACDATA1234")

            rel_dirs, rel_files = collect_pc_folder_tree(album_dir)
            self.assertIn("CD1", rel_dirs)
            self.assertEqual(dict(rel_files), {"cover.jpg": 7, "CD1/track1.flac": 12})

            engine = TransferEngine()
            items = [{"name": "Rock", "is_dir": True, "is_link": False, "size": None}]
            src_pane = DummyLocalPane(src_root, mode="pc")
            dst_pane = DummyLocalPane(dst_root, mode="pc")

            ok, skipped, _ = engine.execute_transfer(items, src_pane, dst_pane, False, False, skip_dupes=True)
            self.assertEqual((ok, skipped), (1, 0))
            self.assertTrue(os.path.isfile(os.path.join(dst_root, "Rock", "CD1", "track1.flac")))

            # Повторний запуск із skip_dupes=True має пропустити вже скопійовану папку
            ok2, skipped2, _ = engine.execute_transfer(items, src_pane, dst_pane, False, False, skip_dupes=True)
            self.assertEqual((ok2, skipped2), (0, 1))

    def test_plan_push_operations_batches_small_files_and_splits_large(self):
        rel_files = [(f"sub1/f_{i}.txt", 100) for i in range(65)] + [
            ("sub1/huge.mp4", 10 * 1024 * 1024),
            ("sub2/a.txt", 200),
            ("sub2/b.txt", 300),
        ]
        ops = plan_push_operations("/pc/src", "/sdcard/dst", rel_files, max_batch_files=50)
        # 65 малих у sub1 -> batch(50) + batch(15), далі single(huge.mp4), далі batch(2) у sub2
        self.assertEqual([op[0] for op in ops], ["batch", "batch", "single", "batch"])
        self.assertEqual(len(ops[0][2]), 50)
        self.assertEqual(len(ops[1][2]), 15)
        self.assertEqual(ops[2][3], "sub1/huge.mp4")
        self.assertEqual(ops[3][1], "/sdcard/dst/sub2")
        self.assertEqual(len(ops[3][2]), 2)

    def test_speed_tracker_deterministic_clock(self):
        now = [100.0]
        tracker = SpeedTracker(total_bytes=1000, window_sec=3.0, clock=lambda: now[0])
        now[0] = 101.0
        speed, eta = tracker.update(250)
        self.assertAlmostEqual(speed, 250.0)
        self.assertAlmostEqual(eta, 3.0)

        now[0] = 104.0
        speed2, eta2 = tracker.update(1000)
        self.assertGreater(speed2, 0)
        self.assertEqual(eta2, 0)

    def test_pull_phone_file_uses_ascii_temp_name_for_cyrillic_target(self):
        engine = TransferEngine()
        with tempfile.TemporaryDirectory() as tmpdir:
            target = os.path.join(tmpdir, "Кирилична Назва Файлу.mp4")

            def fake_popen(cmd, poll_fn, prog_cb, poll_interval=0.12, cwd=None, startupinfo=None):
                self.assertIn("-a", cmd)
                tmp_name = cmd[-1]
                # Переконуємось, що adb.exe отримує суто ASCII тимчасове ім'я
                self.assertTrue(tmp_name.isascii())
                with open(os.path.join(cwd, tmp_name), "wb") as f:
                    f.write(b"VIDEO_BYTES")
                prog_cb(poll_fn())
                return 0, "1 file pulled", ""

            with patch.object(engine, "run_adb_popen_with_progress", side_effect=fake_popen):
                ok, err = engine.pull_phone_file("/sdcard/Кирилична Назва Файлу.mp4", target, lambda _: None, "DEV123")
                self.assertTrue(ok)
                self.assertEqual(err, "")
                self.assertTrue(os.path.isfile(target))
                with open(target, "rb") as f:
                    self.assertEqual(f.read(), b"VIDEO_BYTES")


class TestPhoneListingFailureNeverDeletes(unittest.TestCase):
    """Невдалий або неповний список файлів не можна трактувати як порожню папку"""

    ROOT_ONLY = "directory|4096|/sdcard/DCIM/\n"

    @staticmethod
    def _timeout(cmd):
        raise subprocess.TimeoutExpired(cmd=cmd, timeout=60)

    @staticmethod
    def _partial(cmd):
        if cmd[-1].startswith("find "):
            return MagicMock(returncode=1, stdout="", stderr="find: error")
        listing = "/sdcard/DCIM/:\ntotal 4\n-rw-rw---- 1 root sdcard_rw 10 2026-11-20 10:00 a.jpg\n"
        return MagicMock(returncode=1, stdout=listing, stderr="ls: Permission denied")

    def _transfer(self, listing, src_pane, dst_pane, item_name, is_move):
        """Запускає передачу однієї папки з повністю імітованим adb"""
        shell_cmds, errors = [], []

        def fake_run(cmd, **kwargs):
            shell_cmds.append(cmd[-1])
            if cmd[-1].startswith(("find ", "ls -laR")):
                return listing(cmd)
            return MagicMock(returncode=0, stdout="OK\n", stderr="")

        def fake_pull(remote_file, local_file, progress_cb, device_id, startupinfo=None):
            with open(local_file, "wb") as f:
                f.write(b"x" * 10)
            return True, ""

        engine = TransferEngine()
        with patch("adb_client.subprocess.run", side_effect=fake_run), \
             patch.object(engine, "pull_phone_file", side_effect=fake_pull), \
             patch.object(engine, "push_pc_files_batch", return_value=(True, "")):
            result = engine.execute_transfer(
                items=[{"name": item_name, "is_dir": True, "is_link": False, "size": None}],
                src_pane=src_pane,
                dst_pane=dst_pane,
                is_move=is_move,
                delete_source=is_move,
                device_id="FAKE",
                on_error=lambda name, err: errors.append(err),
            )
        removals = [c for c in shell_cmds if c.startswith("rm ")]
        return result, removals, errors

    def test_phone_folder_is_kept_when_listing_fails(self):
        for listing in (self._timeout, self._partial):
            for is_move in (True, False):
                with self.subTest(listing=listing.__name__, is_move=is_move), \
                     tempfile.TemporaryDirectory() as dst:
                    result, removals, errors = self._transfer(
                        listing,
                        DummyLocalPane("/sdcard", mode="phone"),
                        DummyLocalPane(dst, mode="pc"),
                        "DCIM",
                        is_move,
                    )
                    self.assertEqual(result, (0, 0, 0))
                    self.assertEqual(removals, [])
                    self.assertEqual(len(errors), 1)

    def test_pc_folder_is_kept_when_push_cannot_be_verified(self):
        with tempfile.TemporaryDirectory() as src:
            album = os.path.join(src, "Album")
            os.makedirs(album)
            with open(os.path.join(album, "a.jpg"), "wb") as f:
                f.write(b"DATA")

            result, _, errors = self._transfer(
                self._timeout,
                DummyLocalPane(src, mode="pc"),
                DummyLocalPane("/sdcard", mode="phone"),
                "Album",
                True,
            )
            self.assertEqual(result, (0, 0, 0))
            self.assertTrue(os.path.isfile(os.path.join(album, "a.jpg")))
            self.assertEqual(len(errors), 1)


class TestUiLogicHeadless(unittest.TestCase):
    def setUp(self):
        self.root = tk.Tk()
        self.root.withdraw()
        with patch("adb_files_copy.ADBFileBrowserApp.adb_monitor_loop", lambda self_app: None):
            self.app = ADBFileBrowserApp(self.root)

    def tearDown(self):
        self.app.running = False
        try:
            self.root.destroy()
        except Exception:
            pass

    def test_finished_transfer_with_failures_is_not_reported_as_success(self):
        pane = DummyLocalPane("/tmp")
        with patch("adb_files_copy.messagebox.showinfo") as mock_info, \
             patch("adb_files_copy.messagebox.showwarning") as mock_warn:
            self.app._on_transfer_finished(pane, pane, True, success=0, skipped=0, deleted=0, total=1)
            mock_info.assert_not_called()
            mock_warn.assert_called_once()
        self.assertNotIn("✅", self.app.progress_status_label.cget("text"))

    def test_external_drop_into_same_pc_folder_is_blocked(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            fpath = os.path.join(tmpdir, "photo.jpg")
            with open(fpath, "wb") as f:
                f.write(b"ORIGINAL_IMAGE_DATA")

            self.app.right_pane.set_mode("pc", tmpdir)
            self.app.set_active_pane(self.app.right_pane)

            with patch("adb_files_copy.messagebox.showinfo") as mock_info, \
                 patch("adb_files_copy.messagebox.askyesno") as mock_ask:
                # Координати поза панелями -> використовується active_pane (right_pane з tmpdir)
                self.app.handle_external_dropped_files([fpath], -5000, -5000)
                mock_info.assert_called_once()
                mock_ask.assert_not_called()

            with open(fpath, "rb") as f:
                self.assertEqual(f.read(), b"ORIGINAL_IMAGE_DATA")

    def test_pane_reverse_sort_keeps_folders_on_top_and_preserves_selection_and_tab_count(self):
        pane = self.app.left_pane
        entries = [
            {"name": "b_file.txt", "is_dir": False, "is_link": False, "size": 100, "date": "2026-01-01 10:00"},
            {"name": "a_folder", "is_dir": True, "is_link": False, "size": None, "date": "2026-01-01 10:00"},
            {"name": "z_folder", "is_dir": True, "is_link": False, "size": None, "date": "2026-01-01 10:00"},
            {"name": "a_file.txt", "is_dir": False, "is_link": False, "size": 200, "date": "2026-01-01 10:00"},
        ]
        pane._nav_seq = 5
        pane._apply_directory("/sdcard/Test", entries, req_id=5)

        # Навіть коли телефон не підключено або інша панель не готова, вкладка "Всі" показує 2 файли (не 0!)
        self.assertIn("(2)", pane.notebook.tab(0, "text"))

        # Виділяємо елемент і робимо зворотне сортування
        target_iid = [iid for iid, n in pane.iid_to_name.items() if n == "b_file.txt"][0]
        pane.tree.selection_set(target_iid)
        pane.sort_by("name")  # sort_reverse = True (оскільки sort_column вже "name")

        ordered_names = [pane.iid_to_name[iid] for iid in pane.tree.get_children()]
        # Папки ЗАВЖДИ зверху навіть при зворотному сортуванні!
        self.assertEqual(ordered_names, ["z_folder", "a_folder", "b_file.txt", "a_file.txt"])
        # Виділення збережено!
        self.assertEqual([i["name"] for i in pane.get_selected_items()], ["b_file.txt"])

        # Застарілий запит (req_id=4 < _nav_seq=5) ігнорується (захист від гонки навігації)
        pane._apply_directory("/sdcard/OldStalePath", [], req_id=4)
        self.assertEqual(pane.current_path, "/sdcard/Test")
        self.assertEqual(len(pane.files_cache), 4)

    def test_space_analyzer_open_in_manager_uses_is_dir_not_dot_heuristic(self):
        with patch.object(SpaceAnalyzerDialog, "refresh_storage_overview", lambda s: None), \
             patch.object(SpaceAnalyzerDialog, "scan_current_folder", lambda s: None):
            dlg = SpaceAnalyzerDialog(self.root, self.app)
            try:
                dlg.notebook.select(dlg.tab_presets)
                dlg._apply_preset_items([
                    {"name": "🗑️ .thumbnails", "size": 1024, "size_str": "1.0 КБ", "type": "Кеш ескізів", "path": "/sdcard/DCIM/.thumbnails", "is_dir": True},
                    {"name": "📥 README", "size": 512, "size_str": "512 Б", "type": "Інше", "path": "/sdcard/Download/README", "is_dir": False},
                ], "Тест")

                children = dlg.tree_presets.get_children()
                navigated = []
                self.app.navigate_phone_pane = lambda p: navigated.append(p)

                # 1) Папка з крапкою (.thumbnails) має відкриватися сама, а не її батьківська папка
                dlg.tree_presets.selection_set(children[0])
                dlg.action_open_in_manager()
                self.assertEqual(navigated[-1], "/sdcard/DCIM/.thumbnails")

                # 2) Файл без розширення (README) має відкривати батьківську папку /sdcard/Download
                dlg.tree_presets.selection_set(children[1])
                dlg.action_open_in_manager()
                self.assertEqual(navigated[-1], "/sdcard/Download")
            finally:
                dlg.on_close()


# Окремий процес: помилка з GIL валить увесь інтерпретатор, а не лише тест.
DROP_SCRIPT = r'''
import ctypes, sys, threading, time, tkinter as tk
from ctypes import wintypes
from unittest.mock import patch
import adb_files_copy

class DROPFILES(ctypes.Structure):
    _fields_ = [("pFiles", wintypes.DWORD), ("pt", wintypes.POINT),
                ("fNC", wintypes.BOOL), ("fWide", wintypes.BOOL)]

k32, u32 = ctypes.windll.kernel32, ctypes.windll.user32
k32.GlobalAlloc.restype = k32.GlobalLock.restype = ctypes.c_void_p
k32.GlobalLock.argtypes = k32.GlobalUnlock.argtypes = [ctypes.c_void_p]
u32.PostMessageW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]

def make_hdrop(path):
    names = (path + "\0\0").encode("utf-16-le")
    head = DROPFILES(ctypes.sizeof(DROPFILES), wintypes.POINT(10, 10), False, True)
    handle = k32.GlobalAlloc(0x0042, ctypes.sizeof(head) + len(names))
    ptr = k32.GlobalLock(handle)
    ctypes.memmove(ptr, ctypes.byref(head), ctypes.sizeof(head))
    ctypes.memmove(ptr + ctypes.sizeof(head), names, len(names))
    k32.GlobalUnlock(handle)
    return handle

root = tk.Tk()
root.withdraw()
with patch("adb_files_copy.ADBFileBrowserApp.adb_monitor_loop", lambda self: None):
    app = adb_files_copy.ADBFileBrowserApp(root)
received = []

def on_drop(paths, x, y):
    received.append(paths)
    root.after(100, app.on_closing)

app.handle_external_dropped_files = on_drop

def post(hwnd):
    time.sleep(0.5)
    u32.PostMessageW(hwnd, adb_files_copy.WM_DROPFILES, make_hdrop(r"C:\dropped.txt"), 0)

root.after(300, lambda: threading.Thread(target=post, args=(root.winfo_id(),), daemon=True).start())
root.after(8000, app.on_closing)
root.mainloop()
print("received", received)
'''


@unittest.skipUnless(os.name == "nt", "перетягування з Провідника є лише на Windows")
class TestWindowsDrop(unittest.TestCase):
    def test_explorer_drop_does_not_crash_interpreter(self):
        project = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        res = subprocess.run(
            [sys.executable, "-c", DROP_SCRIPT], cwd=project,
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=60,
        )
        self.assertEqual(res.returncode, 0, res.stderr[-800:])
        self.assertIn("received [['C:\\\\dropped.txt']]", res.stdout)


if __name__ == "__main__":
    unittest.main()
