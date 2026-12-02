import os
import shutil
import subprocess
import threading
import time
from collections import deque

from adb_client import (
    adb_quote,
    collect_phone_folder_tree,
    ensure_phone_dirs,
    format_eta,
    format_size,
    get_phone_path_size,
    make_startupinfo,
    run_adb,
    verify_phone_item,
)
from journal import NullJournal
from verify import is_link_or_junction, remove_empty_dirs, remove_verified


class DummyLocalPane:
    """Тимчасовий об'єкт джерела або призначення для зовнішнього Drag & Drop чи Space Analyzer"""

    def __init__(self, current_path, mode="pc"):
        self.mode = mode
        self.current_path = current_path
        self.files_cache = []
        self.files_by_name = {}

    def refresh(self):
        pass


class SpeedTracker:
    """Розраховує згладжену швидкість передачі (байт/с) та орієнтовний час до кінця (ETA)."""

    def __init__(self, total_bytes, window_sec=3.0, clock=time.monotonic):
        self.total_bytes = max(0, total_bytes)
        self._clock = clock
        self.start_time = self._clock()
        self.window_sec = window_sec
        self.samples = deque([(self.start_time, 0)])

    def update(self, bytes_done):
        now = self._clock()
        self.samples.append((now, bytes_done))
        while len(self.samples) > 2 and (now - self.samples[0][0]) > self.window_sec:
            self.samples.popleft()

        dt = now - self.samples[0][0]
        db = bytes_done - self.samples[0][1]

        speed_bps = 0.0
        if dt >= 0.25 and db > 0:
            speed_bps = db / dt
        else:
            total_dt = now - self.start_time
            if total_dt >= 0.25 and bytes_done > 0:
                speed_bps = bytes_done / total_dt

        eta_sec = None
        if speed_bps > 0 and self.total_bytes > bytes_done:
            eta_sec = (self.total_bytes - bytes_done) / speed_bps
        elif self.total_bytes > 0 and bytes_done >= self.total_bytes:
            eta_sec = 0

        return speed_bps, eta_sec


def get_local_path_size(path):
    """Повертає розмір локального файлу або сумарний розмір усіх файлів у папці"""
    if not os.path.exists(path):
        return 0
    if os.path.isfile(path) or os.path.islink(path):
        try:
            return os.path.getsize(path)
        except OSError:
            return 0
    total = 0
    try:
        for root_d, _, files in os.walk(path):
            for fn in files:
                try:
                    total += os.path.getsize(os.path.join(root_d, fn))
                except OSError:
                    pass
    except OSError:
        pass
    return total


def is_subpath_conflict(mode: str, src_path: str, dst_dir: str) -> bool:
    """Перевіряє, чи не намагається користувач скопіювати/перемістити папку саму в себе"""
    if mode == "phone":
        s_norm = src_path.rstrip("/") or "/"
        d_norm = dst_dir.rstrip("/") or "/"
        return d_norm == s_norm or d_norm.startswith(s_norm + "/")
    s_abs = os.path.normcase(os.path.abspath(src_path))
    d_abs = os.path.normcase(os.path.abspath(dst_dir))
    return d_abs == s_abs or d_abs.startswith(s_abs + os.sep)


def is_same_local_file(src_file: str, dst_file: str) -> bool:
    """Перевіряє, чи вказують два шляхи на один і той самий локальний файл (захист від обнулення при 'wb')"""
    if os.path.normcase(os.path.abspath(src_file)) == os.path.normcase(os.path.abspath(dst_file)):
        return True
    if os.path.exists(dst_file):
        try:
            if os.path.samefile(src_file, dst_file):
                return True
        except OSError:
            pass
    return False


def collect_pc_folder_tree(local_dir: str):
    """Повертає (rel_dirs, rel_files) з відносними POSIX-шляхами для локальної папки"""
    rel_dirs = [""]
    rel_files = []
    seen_dirs = {""}
    for root_d, dirs, files in os.walk(local_dir):
        rel_root = os.path.relpath(root_d, local_dir)
        posix_root = "" if rel_root == "." else rel_root.replace("\\", "/")
        if posix_root and posix_root not in seen_dirs:
            seen_dirs.add(posix_root)
            rel_dirs.append(posix_root)
        for d in dirs:
            sub_rel = f"{posix_root}/{d}" if posix_root else d
            if sub_rel not in seen_dirs:
                seen_dirs.add(sub_rel)
                rel_dirs.append(sub_rel)
        for fn in files:
            full_f = os.path.join(root_d, fn)
            rel_f = f"{posix_root}/{fn}" if posix_root else fn
            try:
                f_size = os.path.getsize(full_f)
            except OSError:
                f_size = 0
            rel_files.append((rel_f, f_size))
    return rel_dirs, rel_files


def plan_push_operations(
    src_path: str,
    dst_path: str,
    rel_files,
    small_threshold: int = 4 * 1024 * 1024,
    max_batch_files: int = 50,
    max_batch_chars: int = 6000,
):
    """Групує дрібні файли однієї підпапки у пакети ('batch'), а великі залишає поодинокими ('single')"""
    ops = []
    pending_dir = None
    pending_batch = []
    pending_chars = 0
    dst_clean = dst_path.rstrip("/")

    def flush():
        nonlocal pending_dir, pending_batch, pending_chars
        if pending_batch:
            ops.append(("batch", pending_dir, pending_batch))
            pending_dir = None
            pending_batch = []
            pending_chars = 0

    for rel_f, f_size in rel_files:
        l_file = os.path.join(src_path, *rel_f.split("/"))
        r_file = f"{dst_clean}/{rel_f}"
        r_parent = os.path.dirname(r_file) or dst_clean

        if f_size < small_threshold:
            if pending_dir is not None and (
                pending_dir != r_parent
                or len(pending_batch) >= max_batch_files
                or pending_chars + len(l_file) + 3 > max_batch_chars
            ):
                flush()
            pending_dir = r_parent
            pending_batch.append((l_file, rel_f, f_size))
            pending_chars += len(l_file) + 3
        else:
            flush()
            ops.append(("single", l_file, r_file, rel_f, f_size))

    flush()
    return ops


def copy_pc_file_chunked(src_file: str, dst_file: str, progress_cb, is_aborted_fn=None, chunk_size: int = 1024 * 1024):
    """Копіювання файлу на ПК блоками по 1 МБ із захистом від SameFileError та підтримкою скасування"""
    if is_same_local_file(src_file, dst_file):
        raise shutil.SameFileError(f"Вихідний та цільовий файли збігаються: {src_file}")

    with open(src_file, "rb") as fsrc, open(dst_file, "wb") as fdst:
        while True:
            if is_aborted_fn is not None and is_aborted_fn():
                fdst.close()
                try:
                    os.remove(dst_file)
                except OSError:
                    pass
                raise InterruptedError("Операцію скасовано")
            chunk = fsrc.read(chunk_size)
            if not chunk:
                break
            fdst.write(chunk)
            if progress_cb is not None:
                progress_cb(len(chunk))
    try:
        shutil.copystat(src_file, dst_file)
    except OSError:
        pass


class TransferEngine:
    """Рушій передачі файлів між панелями (Телефон ⇄ ПК, Телефон ⇄ Телефон, ПК ⇄ ПК)"""

    def __init__(self, journal=None):
        self.current_process = None
        self.abort_transfer = False
        self.journal = journal or NullJournal()

    def reset(self):
        self.abort_transfer = False

    def request_abort(self):
        self.abort_transfer = True
        proc = self.current_process
        if proc and proc.poll() is None:
            try:
                proc.terminate()
            except Exception:
                pass

    def run_adb_popen_with_progress(
        self, cmd, poll_size_fn, progress_cb, poll_interval=0.12, cwd=None, startupinfo=None
    ):
        """Запускає довгу ADB-команду з безпечним UTF-8 читанням потоків та відстеженням прогресу"""
        proc = subprocess.Popen(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            cwd=cwd,
            startupinfo=startupinfo if startupinfo is not None else make_startupinfo(),
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        self.current_process = proc
        out_parts = []
        err_parts = []

        def drain(stream, buf):
            try:
                buf.append(stream.read())
            except Exception:
                pass

        t_out = threading.Thread(target=drain, args=(proc.stdout, out_parts), daemon=True)
        t_err = threading.Thread(target=drain, args=(proc.stderr, err_parts), daemon=True)
        t_out.start()
        t_err.start()

        try:
            while proc.poll() is None:
                if self.abort_transfer:
                    proc.terminate()
                    break
                if poll_size_fn is not None:
                    progress_cb(poll_size_fn())
                time.sleep(poll_interval)
            proc.wait()
            t_out.join(timeout=2.0)
            t_err.join(timeout=2.0)
            return proc.returncode, "".join(out_parts), "".join(err_parts)
        finally:
            self.current_process = None

    def pull_phone_file(self, remote_file, local_file, progress_cb, device_id, startupinfo=None):
        """Завантажує один файл з телефону через тимчасове ASCII-ім'я у цільовій папці (обхід багу кирилиці в adb.exe)"""
        if not device_id:
            return False, "Смартфон від'єднано"

        parent_dir = os.path.dirname(os.path.abspath(local_file))
        os.makedirs(parent_dir, exist_ok=True)
        tmp_name = f".__adb_pull_{os.getpid()}_{int(time.monotonic() * 1000000) % 100000000}.part"
        tmp_full = os.path.join(parent_dir, tmp_name)

        max_seen = 0

        def poll_tmp():
            nonlocal max_seen
            try:
                sz = os.path.getsize(tmp_full) if os.path.exists(tmp_full) else 0
            except OSError:
                sz = 0
            if sz > max_seen:
                max_seen = sz
            return max_seen

        cmd = ["adb", "-s", str(device_id), "pull", "-a", remote_file, tmp_name]
        try:
            rc, out, err = self.run_adb_popen_with_progress(
                cmd, poll_tmp, progress_cb, poll_interval=0.12, cwd=parent_dir, startupinfo=startupinfo
            )
            if self.abort_transfer:
                raise InterruptedError("Операцію скасовано")
            if rc == 0 and os.path.exists(tmp_full):
                os.replace(tmp_full, local_file)
                return True, ""
            return False, err.strip() or out.strip() or "Помилка adb pull"
        finally:
            if os.path.exists(tmp_full):
                try:
                    os.remove(tmp_full)
                except OSError:
                    pass

    def push_pc_file(self, local_file, remote_file, progress_cb, device_id, expected_size=0, startupinfo=None):
        """Надсилає один файл із ПК на телефон (опитує stat лише для файлів >= 4 МБ)"""
        if not device_id:
            return False, "Смартфон від'єднано"

        dev_str = str(device_id)
        max_seen = 0
        use_remote_poll = expected_size >= 4 * 1024 * 1024
        poll_interval = (1.0 if ":" in dev_str else 0.6) if use_remote_poll else 0.12

        def poll_remote():
            nonlocal max_seen
            polled = get_phone_path_size(remote_file, is_dir=False, device_id=dev_str)
            if polled > max_seen:
                max_seen = polled
            return max_seen

        cmd = ["adb", "-s", dev_str, "push", local_file, remote_file]
        rc, out, err = self.run_adb_popen_with_progress(
            cmd,
            poll_remote if use_remote_poll else None,
            progress_cb,
            poll_interval=poll_interval,
            startupinfo=startupinfo,
        )
        if self.abort_transfer:
            raise InterruptedError("Операцію скасовано")
        if rc == 0:
            return True, ""
        return False, err.strip() or out.strip() or "Помилка adb push"

    def push_pc_files_batch(self, local_files, remote_dir, device_id, startupinfo=None):
        """Пакетне надсилання групи невеликих файлів у одну папку на телефоні за один виклик adb push"""
        if not device_id:
            return False, "Смартфон від'єднано"
        target_dir = remote_dir.rstrip("/") + "/"
        cmd = ["adb", "-s", str(device_id), "push", *local_files, target_dir]
        rc, out, err = self.run_adb_popen_with_progress(
            cmd, None, lambda _: None, poll_interval=0.1, startupinfo=startupinfo
        )
        if self.abort_transfer:
            raise InterruptedError("Операцію скасовано")
        if rc == 0:
            return True, ""
        return False, err.strip() or out.strip() or "Помилка пакетного adb push"

    def _remove_source(self, entry, src_mode, dst_mode, device_id):
        """Видаляє джерело лише за підтвердженим md5. Кидає RuntimeError, якщо щось лишилося."""
        src_root, dst_root = entry["src_path"], entry["dst_path"]

        if src_mode == "pc" and entry["is_folder"] and entry["item"].get("is_link"):
            os.rmdir(src_root)  # прибираємо лише саме посилання
            return
        if src_mode == "pc" and entry["is_folder"] and is_link_or_junction(src_root):
            # junction виглядає звичайною папкою, але її вміст належить іншій папці
            self.journal.record("keep-source", src_root, dst_root, "kept", "джерело є junction")
            raise RuntimeError("Оригінал лишено: папка є junction, її вміст належить іншій папці")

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
            cp_cmd = (
                f"[ -e {q_dst} ] || [ -L {q_dst} ] || "
                f"cp --preserve=timestamps {q_src} {q_dst} 2>/dev/null || cp {q_src} {q_dst}"
            )
            run_adb(["shell", cp_cmd], device_id=device_id, timeout=600)

    def execute_transfer(
        self,
        items,
        src_pane,
        dst_pane,
        is_move,
        delete_source,
        skip_dupes=False,
        dst_target_dir=None,
        device_id=None,
        on_progress=None,
        on_error=None,
    ):
        """Виконує повний цикл передачі черги items та повертає (success_count, skipped_count, deleted_count)"""
        src_mode = src_pane.mode
        dst_mode = dst_pane.mode
        src_dir = src_pane.current_path
        dst_dir = dst_target_dir if dst_target_dir else dst_pane.current_path

        success_count = 0
        skipped_count = 0
        deleted_count = 0

        case_insensitive = src_mode == "pc" or dst_mode == "pc"
        norm_key = (lambda s: s.lower()) if case_insensitive else (lambda s: s)
        dst_cache_map = (
            {norm_key(i["name"]): i for i in dst_pane.files_cache}
            if (not dst_target_dir or dst_target_dir == dst_pane.current_path)
            else {}
        )

        startupinfo = make_startupinfo()

        if on_progress is not None:
            on_progress(0.0, 0.0, "Підрахунок розміру вибраних файлів...")

        # 1. Формуємо чергу (відсіюємо дублікати, розгортаємо папки) та визначаємо обсяг у байтах
        work_queue = []
        for item in items:
            if self.abort_transfer:
                break

            name = item["name"]
            is_folder = item["is_dir"]
            src_path = (
                item.get("local_full_path")
                or item.get("remote_full_path")
                or (f"{src_dir.rstrip('/')}/{name}" if src_mode == "phone" else os.path.join(src_dir, name))
            )
            dst_path = f"{dst_dir.rstrip('/')}/{name}" if dst_mode == "phone" else os.path.join(dst_dir, name)

            if is_folder and src_mode == dst_mode and is_subpath_conflict(src_mode, src_path, dst_dir):
                work_queue.append({
                    "item": item,
                    "name": name,
                    "is_folder": True,
                    "src_path": src_path,
                    "dst_path": dst_path,
                    "expected_size": 0,
                    "error": "Неможливо скопіювати або перемістити папку саму в себе!",
                })
                continue

            item_size = item["size"] or 0
            if skip_dupes and not is_folder:
                is_dupe = False
                if dst_mode == "pc" and os.path.exists(dst_path):
                    try:
                        if os.path.getsize(dst_path) == item_size:
                            is_dupe = True
                    except OSError:
                        pass
                elif dst_mode == "phone":
                    existing = dst_cache_map.get(norm_key(name))
                    if existing and not existing["is_dir"] and existing["size"] == item_size:
                        is_dupe = True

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

            only_dupes = False
            rel_skipped = []
            rel_dirs = []
            rel_files = []
            if is_folder and not (src_mode == "phone" and dst_mode == "phone"):
                existing_phone_files = {}
                try:
                    if src_mode == "pc":
                        rel_dirs, all_files = collect_pc_folder_tree(src_path)
                    else:
                        rel_dirs, all_files = collect_phone_folder_tree(src_path, device_id=device_id)

                    if skip_dupes and all_files and dst_mode == "phone":
                        existing_dst = dst_cache_map.get(norm_key(name))
                        if (existing_dst and existing_dst["is_dir"]) or verify_phone_item(dst_path, True, 0, device_id):
                            _, dst_existing_list = collect_phone_folder_tree(dst_path, device_id=device_id)
                            existing_phone_files = {norm_key(k): v for k, v in dst_existing_list}
                except RuntimeError as e:
                    work_queue.append({
                        "item": item,
                        "name": name,
                        "is_folder": True,
                        "src_path": src_path,
                        "dst_path": dst_path,
                        "expected_size": 0,
                        "error": str(e),
                    })
                    continue

                if skip_dupes and all_files:
                    filtered_files = []
                    for rel_f, f_sz in all_files:
                        is_nested_dupe = False
                        if dst_mode == "pc":
                            l_dst = os.path.join(dst_path, *rel_f.split("/"))
                            try:
                                if os.path.isfile(l_dst) and os.path.getsize(l_dst) == f_sz:
                                    is_nested_dupe = True
                            except OSError:
                                pass
                        elif dst_mode == "phone":
                            nk = norm_key(rel_f)
                            if nk in existing_phone_files and existing_phone_files[nk] == f_sz:
                                is_nested_dupe = True
                        if not is_nested_dupe:
                            filtered_files.append((rel_f, f_sz))
                    rel_files = filtered_files
                else:
                    rel_files = all_files

                if skip_dupes and all_files and not rel_files:
                    dst_dir_exists = (
                        os.path.isdir(dst_path)
                        if dst_mode == "pc"
                        else (
                            bool(dst_cache_map.get(norm_key(name), {}).get("is_dir"))
                            or verify_phone_item(dst_path, True, 0, device_id)
                        )
                    )
                    if dst_dir_exists:
                        if not delete_source:
                            skipped_count += 1
                            continue
                        only_dupes = True

                expected_size = sum(sz for _, sz in rel_files)
                copied = {rel for rel, _ in rel_files}
                rel_skipped = [(rel, sz) for rel, sz in all_files if rel not in copied]
            elif is_folder:
                expected_size = get_phone_path_size(src_path, is_dir=True, device_id=device_id)
            else:
                if src_mode == "pc":
                    expected_size = get_local_path_size(src_path)
                else:
                    expected_size = (
                        item["size"]
                        if item["size"] is not None
                        else get_phone_path_size(src_path, is_dir=False, device_id=device_id)
                    )

            work_queue.append({
                "item": item,
                "name": name,
                "is_folder": is_folder,
                "src_path": src_path,
                "dst_path": dst_path,
                "rel_dirs": rel_dirs,
                "rel_files": rel_files,
                "rel_skipped": rel_skipped,
                "only_dupes": only_dupes,
                "expected_size": max(0, expected_size or 0),
            })

        total_to_transfer = len(work_queue)
        total_batch_bytes = sum(entry["expected_size"] for entry in work_queue)
        tracker = SpeedTracker(total_batch_bytes)
        bytes_done_before = 0
        last_ui_time = 0.0
        action_word = "Переміщення" if is_move else "Копіювання"

        def report_progress(idx, name, cur_bytes, expected_size, force=False):
            nonlocal last_ui_time
            if on_progress is None:
                return
            now = time.monotonic()
            if not force and (now - last_ui_time) < 0.09:
                return
            last_ui_time = now

            cur_clamped = min(cur_bytes, expected_size) if expected_size > 0 else cur_bytes
            total_done = bytes_done_before + cur_clamped

            if expected_size > 0:
                file_pct = min(100.0, (cur_clamped / expected_size) * 100.0)
            else:
                file_pct = 100.0 if force else 0.0

            if total_batch_bytes > 0:
                total_pct = min(100.0, (total_done / total_batch_bytes) * 100.0)
            else:
                total_pct = min(100.0, ((idx - 1 + file_pct / 100.0) / max(1, total_to_transfer)) * 100.0)

            speed_bps, eta_sec = tracker.update(total_done)
            speed_str = f"{format_size(speed_bps)}/с" if speed_bps > 0 else "розрахунок..."
            eta_str = f"~{format_eta(eta_sec)}" if eta_sec is not None else "--:--"

            size_part = f"({format_size(cur_clamped)} / {format_size(expected_size)})" if expected_size > 0 else ""
            total_part = (
                f" | Всього: {format_size(total_done)} / {format_size(total_batch_bytes)}"
                if total_batch_bytes > 0
                else ""
            )
            status_txt = (
                f"[{idx}/{total_to_transfer}] {action_word}: {name} {size_part}{total_part} "
                f"| 🚀 {speed_str} | ⏱️ Залишилось: {eta_str}"
            )
            on_progress(file_pct, total_pct, status_txt)

        # 2. Виконуємо перенесення кожного елемента
        for idx, entry in enumerate(work_queue, start=1):
            if self.abort_transfer:
                break

            item = entry["item"]
            name = entry["name"]
            is_folder = entry["is_folder"]
            src_path = entry["src_path"]
            dst_path = entry["dst_path"]
            expected_size = entry["expected_size"]

            if entry.get("error"):
                if on_error is not None:
                    on_error(name, entry["error"])
                continue

            report_progress(idx, name, 0, expected_size, force=True)

            ok = False
            err_msg = ""
            bytes_done_in_entry = 0

            try:
                if entry.get("only_dupes"):
                    if is_folder:
                        # без цього порожні підпапки джерела зникли б, не з'явившись у призначенні
                        sub_dirs = [d for d in entry["rel_dirs"] if d]
                        if dst_mode == "pc":
                            for rel_d in sub_dirs:
                                os.makedirs(os.path.join(dst_path, *rel_d.split("/")), exist_ok=True)
                        else:
                            ensure_phone_dirs(
                                [f"{dst_path.rstrip('/')}/{d}" for d in sub_dirs], device_id=device_id
                            )
                    self._remove_source(entry, src_mode, dst_mode, device_id)
                    skipped_count += 1
                    deleted_count += 1

                # Сценарій 1: Телефон -> ПК (adb pull)
                elif src_mode == "phone" and dst_mode == "pc":
                    if not is_folder:
                        ok, err_msg = self.pull_phone_file(
                            src_path,
                            dst_path,
                            lambda cur: report_progress(idx, name, cur, expected_size),
                            device_id=device_id,
                            startupinfo=startupinfo,
                        )
                        if ok and delete_source:
                            ok = False
                            self._remove_source(entry, src_mode, dst_mode, device_id)
                            deleted_count += 1
                            ok = True
                    else:
                        os.makedirs(dst_path, exist_ok=True)
                        for rel_d in entry["rel_dirs"]:
                            if rel_d:
                                os.makedirs(os.path.join(dst_path, *rel_d.split("/")), exist_ok=True)

                        for rel_f, f_size in entry["rel_files"]:
                            if self.abort_transfer:
                                raise InterruptedError("Операцію скасовано")
                            r_file = f"{src_path.rstrip('/')}/{rel_f}"
                            l_file = os.path.join(dst_path, *rel_f.split("/"))
                            disp_name = f"{name}/{rel_f}"
                            report_progress(idx, disp_name, 0, f_size, force=True)
                            f_ok, f_err = self.pull_phone_file(
                                r_file,
                                l_file,
                                lambda cur, dn=disp_name, fs=f_size: report_progress(idx, dn, cur, fs),
                                device_id=device_id,
                                startupinfo=startupinfo,
                            )
                            if not f_ok:
                                raise RuntimeError(f"Файл «{rel_f}»: {f_err}")
                            report_progress(idx, disp_name, f_size, f_size, force=True)
                            bytes_done_before += f_size
                            bytes_done_in_entry += f_size

                        if delete_source:
                            self._remove_source(entry, src_mode, dst_mode, device_id)
                            deleted_count += 1
                        ok = True

                # Сценарій 2: ПК -> Телефон (adb push)
                elif src_mode == "pc" and dst_mode == "phone":
                    if not is_folder:
                        ok, err_msg = self.push_pc_file(
                            src_path,
                            dst_path,
                            lambda cur: report_progress(idx, name, cur, expected_size),
                            device_id=device_id,
                            expected_size=expected_size,
                            startupinfo=startupinfo,
                        )
                        if ok and delete_source:
                            ok = False
                            self._remove_source(entry, src_mode, dst_mode, device_id)
                            deleted_count += 1
                            ok = True
                    else:
                        remote_dirs = [dst_path] + [f"{dst_path.rstrip('/')}/{rd}" for rd in entry["rel_dirs"] if rd]
                        ensure_phone_dirs(remote_dirs, device_id=device_id)

                        for op in plan_push_operations(src_path, dst_path, entry["rel_files"]):
                            if self.abort_transfer:
                                raise InterruptedError("Операцію скасовано")
                            if op[0] == "batch":
                                _, r_parent, batch_items = op
                                b_files = [lf for lf, _, _ in batch_items]
                                b_bytes = sum(fs for _, _, fs in batch_items)
                                first_rel = batch_items[0][1]
                                disp_b = (
                                    f"{name}/{first_rel}"
                                    if len(batch_items) == 1
                                    else f"{name}/... ({len(batch_items)} ф.)"
                                )
                                report_progress(idx, disp_b, 0, b_bytes, force=True)
                                b_ok, b_err = self.push_pc_files_batch(
                                    b_files, r_parent, device_id=device_id, startupinfo=startupinfo
                                )
                                if not b_ok:
                                    raise RuntimeError(f"Пакет у «{r_parent}»: {b_err}")
                                report_progress(idx, disp_b, b_bytes, b_bytes, force=True)
                                bytes_done_before += b_bytes
                                bytes_done_in_entry += b_bytes
                            else:
                                _, l_file, r_file, rel_f, f_size = op
                                disp_name = f"{name}/{rel_f}"
                                report_progress(idx, disp_name, 0, f_size, force=True)
                                f_ok, f_err = self.push_pc_file(
                                    l_file,
                                    r_file,
                                    lambda cur, dn=disp_name, fs=f_size: report_progress(idx, dn, cur, fs),
                                    device_id=device_id,
                                    expected_size=f_size,
                                    startupinfo=startupinfo,
                                )
                                if not f_ok:
                                    raise RuntimeError(f"Файл «{rel_f}»: {f_err}")
                                report_progress(idx, disp_name, f_size, f_size, force=True)
                                bytes_done_before += f_size
                                bytes_done_in_entry += f_size

                        if delete_source:
                            self._remove_source(entry, src_mode, dst_mode, device_id)
                            deleted_count += 1
                        ok = True

                # Сценарій 3: Телефон -> Телефон (adb shell cp / mv)
                elif src_mode == "phone" and dst_mode == "phone":
                    if not device_id:
                        raise RuntimeError("Смартфон від'єднано")
                    dev_str = str(device_id)

                    if delete_source:
                        if self._phone_rename(src_path, dst_path, dev_str):
                            self.journal.record("move", src_path, dst_path)
                        else:
                            self._phone_copy_missing(entry, dev_str)
                            self._remove_source(entry, "phone", "phone", dev_str)
                        deleted_count += 1
                        ok = True
                    else:
                        q_src = adb_quote(src_path)
                        q_dst = adb_quote(f"{dst_dir.rstrip('/')}/")
                        poll_int_phone = 1.0 if ":" in dev_str else 0.5
                        flag = "-rf" if is_folder else "-f"
                        cp_shell = f"cp --preserve=timestamps {flag} {q_src} {q_dst} 2>/dev/null || cp {flag} {q_src} {q_dst}"
                        cmd = ["adb", "-s", dev_str, "shell", cp_shell]
                        max_seen = 0
                        use_cp_poll = is_folder or expected_size >= 4 * 1024 * 1024

                        def poll_cp():
                            nonlocal max_seen
                            polled = get_phone_path_size(dst_path, is_folder, device_id=dev_str)
                            if polled > max_seen:
                                max_seen = polled
                            return max_seen

                        rc, out, err = self.run_adb_popen_with_progress(
                            cmd,
                            poll_cp if use_cp_poll else None,
                            lambda cur: report_progress(idx, name, cur, expected_size),
                            poll_interval=poll_int_phone,
                            startupinfo=startupinfo,
                        )
                        if rc == 0:
                            ok = True
                        else:
                            err_msg = err.strip() or out.strip() or "Помилка копіювання на телефоні"

                # Сценарій 4: ПК -> ПК (локальне копіювання / переміщення з реальним прогресом)
                elif src_mode == "pc" and dst_mode == "pc":
                    if is_same_local_file(src_path, dst_path):
                        raise shutil.SameFileError(f"Вихідний та цільовий шляхи збігаються: {src_path}")
                    same_drive = (
                        os.path.splitdrive(os.path.abspath(src_path))[0].lower()
                        == os.path.splitdrive(os.path.abspath(dst_path))[0].lower()
                    )
                    if delete_source and same_drive and (not is_folder or not os.path.exists(dst_path)):
                        if os.path.exists(dst_path):
                            if os.path.isdir(dst_path) and not is_folder:
                                raise RuntimeError("У цільовій папці вже є каталог з таким ім'ям")
                            if not os.path.isdir(dst_path):
                                os.remove(dst_path)
                        shutil.move(src_path, dst_path)
                        self.journal.record("move", src_path, dst_path)
                        deleted_count += 1
                        ok = True
                    elif not is_folder:
                        cur_pc_bytes = 0

                        def on_chunk(delta):
                            nonlocal cur_pc_bytes
                            cur_pc_bytes += delta
                            report_progress(idx, name, cur_pc_bytes, expected_size)

                        copy_pc_file_chunked(src_path, dst_path, on_chunk, is_aborted_fn=lambda: self.abort_transfer)
                        if delete_source:
                            self._remove_source(entry, src_mode, dst_mode, device_id)
                            deleted_count += 1
                        ok = True
                    else:
                        os.makedirs(dst_path, exist_ok=True)
                        for rel_d in entry["rel_dirs"]:
                            if rel_d:
                                os.makedirs(os.path.join(dst_path, *rel_d.split("/")), exist_ok=True)

                        for rel_f, f_size in entry["rel_files"]:
                            if self.abort_transfer:
                                raise InterruptedError("Операцію скасовано")
                            l_src = os.path.join(src_path, *rel_f.split("/"))
                            l_dst = os.path.join(dst_path, *rel_f.split("/"))
                            disp_name = f"{name}/{rel_f}"
                            cur_f_bytes = 0
                            report_progress(idx, disp_name, 0, f_size, force=True)

                            def on_file_chunk(delta, fs=f_size, dn=disp_name):
                                nonlocal cur_f_bytes
                                cur_f_bytes += delta
                                report_progress(idx, dn, cur_f_bytes, fs)

                            copy_pc_file_chunked(
                                l_src, l_dst, on_file_chunk, is_aborted_fn=lambda: self.abort_transfer
                            )
                            report_progress(idx, disp_name, f_size, f_size, force=True)
                            bytes_done_before += f_size
                            bytes_done_in_entry += f_size

                        if delete_source:
                            self._remove_source(entry, src_mode, dst_mode, device_id)
                            deleted_count += 1
                        ok = True

            except InterruptedError:
                pass
            except Exception as e:
                err_msg = str(e)

            if ok:
                success_count += 1
                remaining = max(0, expected_size - bytes_done_in_entry)
                if remaining > 0 or not is_folder:
                    report_progress(idx, name, expected_size, expected_size, force=True)
                    bytes_done_before += remaining
            elif not self.abort_transfer and err_msg:
                if on_error is not None:
                    on_error(name, err_msg)

        return success_count, skipped_count, deleted_count
