import os
import shutil
import subprocess
import sys
import tempfile
import tkinter as tk
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock, patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from adb_client import (
    DATE_FILTER_OPTIONS,
    build_phone_cp_cmd,
    build_phone_ls_cmd,
    matches_date_filter,
    natural_sort_key,
    parse_ls_datetime,
    parse_ls_la,
    sort_entries,
)
from adb_files_copy import ADBFileBrowserApp
from transfer import DummyLocalPane, TransferEngine


def _find_posix_sh():
    for candidate in (
        shutil.which("sh"),
        r"C:\Program Files\Git\bin\sh.exe",
        r"C:\Program Files\Git\usr\bin\sh.exe",
    ):
        if candidate and os.path.isfile(candidate):
            return candidate
    return None


class TestTimestampPreservation(unittest.TestCase):
    def test_phone_to_phone_copy_probes_preserve_without_or_fallback(self):
        popen_cmds = []

        def fake_popen(cmd, poll_fn, prog_cb, poll_interval=0.12, cwd=None, startupinfo=None):
            popen_cmds.append(cmd)
            return 0, "", ""

        engine = TransferEngine()
        src = DummyLocalPane("/sdcard/DCIM", mode="phone")
        dst = DummyLocalPane("/sdcard/Backup", mode="phone")
        items = [{"name": "IMG_001.jpg", "is_dir": False, "is_link": False, "size": 1024}]

        with patch.object(engine, "run_adb_popen_with_progress", side_effect=fake_popen):
            ok, skipped, deleted = engine.execute_transfer(
                items=items,
                src_pane=src,
                dst_pane=dst,
                is_move=False,
                delete_source=False,
                skip_dupes=False,
                device_id="DEV1",
            )

        self.assertEqual((ok, skipped, deleted), (1, 0, 0))
        self.assertEqual(len(popen_cmds), 1)
        shell_arg = popen_cmds[0][-1]
        self.assertIn('case "$(cp --help 2>&1)" in', shell_arg)
        self.assertIn("cp --preserve=timestamps -f", shell_arg)
        self.assertNotIn("2>/dev/null || cp ", shell_arg)

        # Також перевіряємо допоміжне копіювання відсутніх файлів при move на телефоні
        shell_cmds = []

        def fake_run_adb(args, device_id=None, timeout=20, strip_output=False):
            if args and args[0] == "shell":
                shell_cmds.append(args[1])
            return 0, "", ""

        with patch("transfer.run_adb", side_effect=fake_run_adb):
            engine._phone_copy_missing(
                {"is_folder": False, "src_path": "/sdcard/a.jpg", "dst_path": "/sdcard/b.jpg"},
                device_id="DEV1",
            )
        cp_missing = [c for c in shell_cmds if "cp --preserve=timestamps" in c]
        self.assertEqual(len(cp_missing), 1)
        self.assertIn("if [ ! -e '/sdcard/b.jpg' ] && [ ! -L '/sdcard/b.jpg' ]; then", cp_missing[0])
        self.assertNotIn("2>/dev/null || cp ", cp_missing[0])

    def test_phone_ls_and_cp_commands_never_run_twice_or_hide_errors(self):
        sh_exe = _find_posix_sh()
        if not sh_exe:
            self.skipTest("POSIX sh не знайдено для перевірки shell-логіки")

        with tempfile.TemporaryDirectory() as tmpdir:
            posix_tmp = tmpdir.replace("\\", "/")

            # 1. ls підтримує --full-time, але реальний лістинг частково падає (зник тимчасовий файл):
            #    повинен викликатися РІВНО ОДИН раз, без дублювання виводу та зі збереженням stderr.
            ls_cmd = build_phone_ls_cmd(posix_tmp)
            ls_script = (
                "ls() {\n"
                "  if [ \"$1\" = \"-d\" ] && [ \"$2\" = \"--full-time\" ]; then return 0; fi\n"
                "  echo \"CALL:$*\"\n"
                "  echo \"ls: vanished.tmp: No such file or directory\" >&2\n"
                "  return 1\n"
                "}\n"
                + ls_cmd
            )
            res = subprocess.run([sh_exe, "-c", ls_script], capture_output=True, text=True)
            self.assertNotEqual(res.returncode, 0)
            self.assertEqual(res.stdout.strip().splitlines(), ["CALL:-la --full-time"])
            self.assertIn("vanished.tmp", res.stderr)

            # 2. Старий ls без --full-time: запускає лише `ls -la`.
            ls_old_script = (
                "ls() {\n"
                "  if [ \"$1\" = \"-d\" ] && [ \"$2\" = \"--full-time\" ]; then return 1; fi\n"
                "  echo \"CALL:$*\"\n"
                "  return 0\n"
                "}\n"
                + ls_cmd
            )
            res_old = subprocess.run([sh_exe, "-c", ls_old_script], capture_output=True, text=True)
            self.assertEqual(res_old.returncode, 0)
            self.assertEqual(res_old.stdout.strip().splitlines(), ["CALL:-la"])

            # 3. cp підтримує --preserve, але падає через нестачу місця:
            #    не запускається вдруге та не ховає stderr.
            cp_cmd = build_phone_cp_cmd("/sdcard/src.mp4", "/sdcard/dst/", flags="-f")
            cp_script = (
                "cp() {\n"
                "  if [ \"$1\" = \"--help\" ]; then echo 'usage: cp [--preserve=motcxa]'; return 0; fi\n"
                "  echo \"CALL:$*\"\n"
                "  echo \"cp: No space left on device\" >&2\n"
                "  return 1\n"
                "}\n"
                + cp_cmd
            )
            res_cp = subprocess.run([sh_exe, "-c", cp_script], capture_output=True, text=True)
            self.assertNotEqual(res_cp.returncode, 0)
            self.assertEqual(
                res_cp.stdout.strip().splitlines(),
                ["CALL:--preserve=timestamps -f /sdcard/src.mp4 /sdcard/dst/"],
            )
            self.assertIn("No space left on device", res_cp.stderr)

            # 4. Старий cp без --preserve: запускає звичайний cp один раз.
            cp_old_script = (
                "cp() {\n"
                "  if [ \"$1\" = \"--help\" ]; then echo 'usage: cp [-rfp] SRC DST'; return 0; fi\n"
                "  echo \"CALL:$*\"\n"
                "  return 0\n"
                "}\n"
                + cp_cmd
            )
            res_cp_old = subprocess.run([sh_exe, "-c", cp_old_script], capture_output=True, text=True)
            self.assertEqual(res_cp_old.returncode, 0)
            self.assertEqual(
                res_cp_old.stdout.strip().splitlines(),
                ["CALL:-f /sdcard/src.mp4 /sdcard/dst/"],
            )

            # 5. skip_if_exists=True не чіпає існуючий файл.
            existing = os.path.join(tmpdir, "exists.jpg")
            with open(existing, "wb") as f:
                f.write(b"OK")
            cp_skip_cmd = build_phone_cp_cmd("/sdcard/a.jpg", existing.replace("\\", "/"), skip_if_exists=True)
            cp_skip_script = (
                "cp() {\n"
                "  echo \"SHOULD_NOT_RUN\"\n"
                "  return 1\n"
                "}\n"
                + cp_skip_cmd
            )
            res_skip = subprocess.run([sh_exe, "-c", cp_skip_script], capture_output=True, text=True)
            self.assertEqual(res_skip.returncode, 0)
            self.assertEqual(res_skip.stdout.strip(), "")


class TestNumericMtimeAndSorting(unittest.TestCase):
    def test_parse_ls_la_full_time_preserves_subsecond_order_and_clean_display(self):
        raw = "\n".join([
            "total 16",
            "-rw-rw---- 1 u0_a200 media_rw 2048 2026-11-29 14:05:02.100000000 +0200 earlier.jpg",
            "-rw-rw---- 1 u0_a200 media_rw 2048 2026-11-29 14:05:49.950000000 +0200 later_same_minute.jpg",
        ])
        entries = parse_ls_la(raw)
        by_name = {e["name"]: e for e in entries}

        self.assertEqual(by_name["earlier.jpg"]["date"], "2026-11-29 14:05")
        self.assertEqual(by_name["later_same_minute.jpg"]["date"], "2026-11-29 14:05")
        self.assertLess(by_name["earlier.jpg"]["mtime"], by_name["later_same_minute.jpg"]["mtime"])

        sorted_desc = sort_entries(entries, sort_column="date", sort_reverse=True)
        self.assertEqual([e["name"] for e in sorted_desc], ["later_same_minute.jpg", "earlier.jpg"])

    def test_parse_ls_datetime_handles_mixed_legacy_and_iso_formats(self):
        ref = datetime(2026, 12, 2, 12, 0, 0)
        ts_old, disp_old = parse_ls_datetime("Jan 15", "2024", now_dt=ref)
        ts_mon, disp_mon = parse_ls_datetime("Nov  9", "08:30", now_dt=ref)
        ts_iso, disp_iso = parse_ls_datetime("2026-12-01", "17:45", now_dt=ref)

        self.assertEqual(disp_old, "Jan 15 2024")
        self.assertEqual(disp_mon, "Nov  9 08:30")
        self.assertEqual(disp_iso, "2026-12-01 17:45")
        self.assertIsNotNone(ts_old)
        self.assertIsNotNone(ts_mon)
        self.assertIsNotNone(ts_iso)
        self.assertTrue(ts_old < ts_mon < ts_iso)

    def test_natural_sort_orders_numbers_like_explorer(self):
        names = ["photo_10.jpg", "photo_2.jpg", "Photo_1.jpg", "photo_20.jpg"]
        ordered = sorted(names, key=natural_sort_key)
        self.assertEqual(ordered, ["Photo_1.jpg", "photo_2.jpg", "photo_10.jpg", "photo_20.jpg"])

    def test_sort_entries_by_ext_and_none_values_stay_last(self):
        entries = [
            {"name": "no_date.bin", "is_dir": False, "is_link": False, "size": None, "date": "", "mtime": None},
            {"name": "img_10.jpg", "is_dir": False, "is_link": False, "size": 500, "date": "2026-12-01 10:00", "mtime": 200.0},
            {"name": " clip.mp4", "is_dir": False, "is_link": False, "size": 9000, "date": "2026-12-01 12:00", "mtime": 300.0},
            {"name": "app.apk", "is_dir": False, "is_link": False, "size": 100, "date": "2026-12-01 09:00", "mtime": 100.0},
            {"name": "img_2.jpg", "is_dir": False, "is_link": False, "size": 400, "date": "2026-12-01 11:00", "mtime": 250.0},
            {"name": "DCIM", "is_dir": True, "is_link": False, "size": None, "date": "2026-12-01 08:00", "mtime": 50.0},
        ]

        by_ext = sort_entries(entries, sort_column="ext", sort_reverse=False)
        self.assertEqual(
            [e["name"] for e in by_ext],
            ["DCIM", "app.apk", "no_date.bin", "img_2.jpg", "img_10.jpg", " clip.mp4"],
        )

        # Записи без mtime / розміру залишаються внизу своєї групи і при ▲, і при ▼
        by_date_desc = sort_entries(entries, sort_column="date", sort_reverse=True)
        self.assertEqual(by_date_desc[0]["name"], "DCIM")
        self.assertEqual(by_date_desc[1]["name"], " clip.mp4")
        self.assertEqual(by_date_desc[-1]["name"], "no_date.bin")

        by_date_asc = sort_entries(entries, sort_column="date", sort_reverse=False)
        self.assertEqual(by_date_asc[0]["name"], "DCIM")
        self.assertEqual(by_date_asc[1]["name"], "app.apk")
        self.assertEqual(by_date_asc[-1]["name"], "no_date.bin")

        by_size_desc = sort_entries(entries, sort_column="size", sort_reverse=True)
        self.assertEqual(by_size_desc[1]["name"], " clip.mp4")
        self.assertEqual(by_size_desc[-1]["name"], "no_date.bin")


class TestDateFilterLogic(unittest.TestCase):
    def test_matches_date_filter_all_periods(self):
        ref = datetime(2026, 12, 2, 15, 30, 0, tzinfo=timezone.utc)
        ts_today = datetime(2026, 12, 2, 0, 15, 0, tzinfo=timezone.utc).timestamp()
        ts_yesterday = datetime(2026, 12, 1, 22, 0, 0, tzinfo=timezone.utc).timestamp()
        ts_5d_ago = (ref - timedelta(days=5)).timestamp()
        ts_20d_ago = (ref - timedelta(days=20)).timestamp()
        ts_feb_this_year = datetime(2026, 2, 10, 12, 0, 0, tzinfo=timezone.utc).timestamp()
        ts_last_year = datetime(2025, 5, 1, 12, 0, 0, tzinfo=timezone.utc).timestamp()

        self.assertTrue(matches_date_filter(None, "📅 Усі дати", now_dt=ref))
        self.assertFalse(matches_date_filter(None, "📅 Сьогодні", now_dt=ref))

        self.assertTrue(matches_date_filter(ts_today, "📅 Сьогодні", now_dt=ref))
        self.assertFalse(matches_date_filter(ts_yesterday, "📅 Сьогодні", now_dt=ref))

        self.assertTrue(matches_date_filter(ts_yesterday, "📅 Вчора", now_dt=ref))
        self.assertFalse(matches_date_filter(ts_today, "📅 Вчора", now_dt=ref))
        self.assertFalse(matches_date_filter(ts_5d_ago, "📅 Вчора", now_dt=ref))

        self.assertTrue(matches_date_filter(ts_5d_ago, "📅 Останні 7 днів", now_dt=ref))
        self.assertFalse(matches_date_filter(ts_20d_ago, "📅 Останні 7 днів", now_dt=ref))

        self.assertTrue(matches_date_filter(ts_20d_ago, "📅 Останні 30 днів", now_dt=ref))
        self.assertFalse(matches_date_filter(ts_feb_this_year, "📅 Останні 30 днів", now_dt=ref))

        self.assertTrue(matches_date_filter(ts_feb_this_year, "📅 Цього року", now_dt=ref))
        self.assertFalse(matches_date_filter(ts_last_year, "📅 Цього року", now_dt=ref))

        self.assertTrue(matches_date_filter(ts_feb_this_year, "📅 Старіші за 6 міс.", now_dt=ref))
        self.assertTrue(matches_date_filter(ts_last_year, "📅 Старіші за 6 міс.", now_dt=ref))
        self.assertFalse(matches_date_filter(ts_20d_ago, "📅 Старіші за 6 міс.", now_dt=ref))


class TestUiSortAndDateFilterHeadless(unittest.TestCase):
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

    def test_sort_headings_default_directions_and_date_filter_reset(self):
        pane = self.app.left_pane
        now = datetime.now()
        today_ts = now.timestamp()
        old_ts = (now - timedelta(days=40)).timestamp()

        entries = [
            {
                "name": "Camera",
                "is_dir": True,
                "is_link": False,
                "size": None,
                "date": now.strftime("%Y-%m-%d %H:%M"),
                "mtime": today_ts,
            },
            {
                "name": "old_photo.jpg",
                "is_dir": False,
                "is_link": False,
                "size": 5000,
                "date": "2026-01-10 09:00",
                "mtime": old_ts,
            },
            {
                "name": "fresh_note.txt",
                "is_dir": False,
                "is_link": False,
                "size": 200,
                "date": now.strftime("%Y-%m-%d %H:%M"),
                "mtime": today_ts,
            },
        ]
        pane._nav_seq = 1
        pane._apply_directory("/sdcard/Test", entries, req_id=1)

        # Перший клік по "Дата зміни" сортує за спаданням (найновіші зверху, ▼)
        pane.sort_by("date")
        self.assertTrue(pane.sort_reverse)
        self.assertEqual(pane.tree.heading("date", "text"), "Дата зміни ▼")
        self.assertEqual(pane.btn_sort_dir.cget("text"), "▼")
        names = [pane.iid_to_name[iid] for iid in pane.tree.get_children()]
        self.assertEqual(names, ["Camera", "fresh_note.txt", "old_photo.jpg"])

        # Повторний клік по "Дата зміни" перемикає на зростання (▲)
        pane.sort_by("date")
        self.assertFalse(pane.sort_reverse)
        self.assertEqual(pane.tree.heading("date", "text"), "Дата зміни ▲")

        # Перший клік по "Розмір" також одразу дає спадання (▼ — найбільші зверху)
        pane.sort_by("size")
        self.assertTrue(pane.sort_reverse)
        self.assertEqual(pane.tree.heading("size", "text"), "Розмір ▼")
        names_by_size = [pane.iid_to_name[iid] for iid in pane.tree.get_children()]
        self.assertEqual(names_by_size, ["Camera", "old_photo.jpg", "fresh_note.txt"])

        # Сортування за типом (Ctrl+F4 / меню) позначається на колонці "Назва"
        pane.sort_by("ext")
        self.assertFalse(pane.sort_reverse)
        self.assertEqual(pane.tree.heading("name", "text"), "Назва (тип ▲)")

        # Фільтр за датою "📅 Сьогодні" залишає свіжий файл і навігаційну папку Camera
        pane.date_filter_var.set("📅 Сьогодні")
        pane.render_file_tree()
        filtered_names = [pane.iid_to_name[iid] for iid in pane.tree.get_children()]
        self.assertEqual(filtered_names, ["Camera", "fresh_note.txt"])
        self.assertIn("Показано: 2", pane.info_status_label.cget("text"))

        # Якщо вимкнути чекбокс "Папки", залишається суто свіжий файл
        pane.show_folders_var.set(False)
        pane.render_file_tree()
        only_files = [pane.iid_to_name[iid] for iid in pane.tree.get_children()]
        self.assertEqual(only_files, ["fresh_note.txt"])

        # Скидання фільтрів повертає всі елементи та стан за замовчуванням
        pane.reset_filters()
        self.assertEqual(pane.date_filter_var.get(), DATE_FILTER_OPTIONS[0])
        self.assertTrue(pane.show_folders_var.get())
        restored_names = [pane.iid_to_name[iid] for iid in pane.tree.get_children()]
        self.assertEqual(len(restored_names), 3)

    def test_fetch_phone_directory_requests_full_time_with_ls_fallback(self):
        pane = self.app.left_pane
        pane._nav_seq = 10
        captured_cmds = []

        def fake_exec(args, timeout=20, device_id=None):
            captured_cmds.append(args)
            return 0, "total 0\n", ""

        with patch.object(self.app, "execute_adb", side_effect=fake_exec), \
             patch.object(self.app, "safe_after", lambda ms, cb: cb()):
            pane._fetch_phone_directory("/sdcard/DCIM", req_id=10, device_id="DEV1")

        self.assertEqual(len(captured_cmds), 1)
        self.assertEqual(captured_cmds[0][0], "shell")
        self.assertIn("if ls -d --full-time . >/dev/null 2>&1; then ls -la --full-time; else ls -la; fi", captured_cmds[0][1])
        self.assertNotIn("2>/dev/null || ls -la", captured_cmds[0][1])


if __name__ == "__main__":
    unittest.main()
