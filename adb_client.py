import os
import re
import subprocess
from datetime import datetime, timedelta, timezone

GLOBAL_ADB_COMMANDS = {
    "devices",
    "connect",
    "disconnect",
    "pair",
    "start-server",
    "kill-server",
    "version",
}

# Регулярний вираз для парсингу виводу adb shell ls -la (включно з --full-time)
LS_REGEX = re.compile(
    r'^([bcdlps-])([rwxstST-]{9}\+?)\s+'                              # 1: тип, 2: права
    r'(?:\d+\s+)?'                                                    # необов'язкова к-ть посилань
    r'(\S+)\s+'                                                       # 3: власник
    r'(\S+)\s+'                                                       # 4: група
    r'(\d+)\s+'                                                       # 5: розмір у байтах
    r'([A-Za-z]{3}\s+\d+|\d{4}-\d{2}-\d{2})\s+'                       # 6: дата ч.1
    r'(\d{2}:\d{2}(?::\d{2}(?:\.\d+)?)?(?:\s+[+-]\d{4})?|\d{4})\s+'   # 7: час (з сек/зоною) або рік
    r'(.+)$'                                                          # 8: назва
)

_MONTHS_EN = {
    "jan": 1, "feb": 2, "mar": 3, "apr": 4, "may": 5, "jun": 6,
    "jul": 7, "aug": 8, "sep": 9, "oct": 10, "nov": 11, "dec": 12,
}
_NAT_SPLIT_RE = re.compile(r"(\d+)")

# Єдиний реєстр категорій та розширень файлів для всіх модулів проєкту
FILE_CATEGORIES = {
    "🌐 Всі типи": None,
    "🖼️ Зображення": [
        ".jpg", ".jpeg", ".png", ".gif", ".webp", ".bmp", ".heic", ".raw", ".dng", ".svg", ".tiff"
    ],
    "🎬 Відео": [
        ".mp4", ".mkv", ".avi", ".mov", ".3gp", ".webm", ".wmv", ".flv", ".ts", ".m4v"
    ],
    "🎵 Музика / Аудіо": [
        ".mp3", ".m4a", ".wav", ".flac", ".ape", ".wv", ".ogg", ".aac", ".wma", ".opus", ".mid"
    ],
    "📄 Документи": [
        ".pdf", ".doc", ".docx", ".xls", ".xlsx", ".ppt", ".pptx", ".txt", ".csv",
        ".log", ".md", ".rtf", ".html", ".htm", ".xml", ".json"
    ],
    "📦 Архіви": [
        ".zip", ".rar", ".7z", ".tar", ".gz", ".bz2", ".xz", ".tgz"
    ],
    "📱 Додатки (APK)": [
        ".apk", ".obb", ".xapk", ".apks"
    ],
}

DATE_FILTER_OPTIONS = [
    "📅 Усі дати",
    "📅 Сьогодні",
    "📅 Вчора",
    "📅 Останні 7 днів",
    "📅 Останні 30 днів",
    "📅 Цього року",
    "📅 Старіші за 6 міс.",
]

_EXT_TO_ANALYZER_CATEGORY = {}
for _ui_cat, _short_cat in (
    ("🎬 Відео", "Відео"),
    ("🎵 Музика / Аудіо", "Аудіо"),
    ("🖼️ Зображення", "Фото"),
    ("📦 Архіви", "Архіви"),
    ("📱 Додатки (APK)", "APK/Додатки"),
    ("📄 Документи", "Документи"),
):
    for _ext in FILE_CATEGORIES[_ui_cat]:
        _EXT_TO_ANALYZER_CATEGORY[_ext] = _short_cat

_EXT_TO_ICON = {}
for _ui_cat, _icon in (
    ("🖼️ Зображення", "🖼️ "),
    ("🎬 Відео", "🎬 "),
    ("🎵 Музика / Аудіо", "🎵 "),
    ("📦 Архіви", "📦 "),
    ("📱 Додатки (APK)", "📱 "),
    ("📄 Документи", "📄 "),
):
    for _ext in FILE_CATEGORIES[_ui_cat]:
        _EXT_TO_ICON[_ext] = _icon


def adb_quote(value: str) -> str:
    """Безпечне екранування рядка для передачі в одинарних лапках у POSIX shell на Android"""
    return "'" + value.replace("'", "'\\''") + "'"


def build_phone_ls_cmd(path: str) -> str:
    """Будує shell-команду лістингу папки на Android без ризику дублювання через `||`.

    Спершу окремо перевіряється підтримка `--full-time` на `.`, після чого виконується
    лише ОДНА команда (`ls -la --full-time` або `ls -la`) зі збереженням stderr і коду виходу.
    """
    q_path = adb_quote(path)
    return (
        f"cd {q_path} && "
        f"if ls -d --full-time . >/dev/null 2>&1; then ls -la --full-time; else ls -la; fi"
    )


def build_phone_cp_cmd(src_path: str, dst_path: str, flags: str = "", skip_if_exists: bool = False) -> str:
    """Будує shell-команду копіювання на Android зі збереженням mtime без повторного запуску при помилці.

    Підтримка `--preserve` перевіряється окремо через `cp --help`, тож фактичне копіювання
    виконується рівно один раз і повертає справжній stderr без `2>/dev/null`.
    """
    q_src = adb_quote(src_path)
    q_dst = adb_quote(dst_path)
    flag_part = f" {flags.strip()}" if flags and flags.strip() else ""
    cp_block = (
        f'case "$(cp --help 2>&1)" in '
        f"*--preserve*) cp --preserve=timestamps{flag_part} {q_src} {q_dst} ;; "
        f"*) cp{flag_part} {q_src} {q_dst} ;; "
        f"esac"
    )
    if skip_if_exists:
        return f"if [ ! -e {q_dst} ] && [ ! -L {q_dst} ]; then {cp_block}; fi"
    return cp_block


def make_startupinfo():
    """Створює STARTUPINFO для приховування консольних вікон adb.exe на Windows"""
    if os.name == "nt":
        si = subprocess.STARTUPINFO()
        si.dwFlags |= subprocess.STARTF_USESHOWWINDOW
        return si
    return None


def format_size(bytes_val, none_str=""):
    """Форматування розміру у читабельний вигляд (Б, КБ, МБ, ГБ, ТБ)"""
    if bytes_val is None:
        return none_str
    if bytes_val < 0:
        return "0 Б"
    val = float(bytes_val)
    if val < 1024.0:
        return f"{int(round(val))} Б"
    elif val < 1024.0 ** 2:
        return f"{val / 1024.0:.1f} КБ"
    elif val < 1024.0 ** 3:
        return f"{val / (1024.0 ** 2):.1f} МБ"
    elif val < 1024.0 ** 4:
        return f"{val / (1024.0 ** 3):.2f} ГБ"
    return f"{val / (1024.0 ** 4):.2f} ТБ"


def format_eta(seconds):
    """Форматує залишок часу у вигляді ММ:СС або Г:ММ:СС"""
    if seconds is None or seconds < 0:
        return "--:--"
    seconds = int(round(seconds))
    h, rem = divmod(seconds, 3600)
    m, s = divmod(rem, 60)
    if h > 0:
        return f"{h}:{m:02d}:{s:02d}"
    return f"{m:02d}:{s:02d}"


def make_ascii_bar(pct, length=14):
    """Створює компактну візуальну діаграму-бар за допомогою блокових символів Unicode"""
    pct = max(0.0, min(100.0, pct))
    filled = int(round((pct / 100.0) * length))
    filled = max(0, min(length, filled))
    bar = "█" * filled + "░" * (length - filled)
    return f"[{bar}] {pct:5.1f}%"


def get_file_category(filename: str) -> str:
    """Повертає коротку назву категорії файлу за розширенням (для аналізатора пам'яті)"""
    _, ext = os.path.splitext(filename.lower())
    return _EXT_TO_ANALYZER_CATEGORY.get(ext, "Інше")


def get_file_icon(name: str, is_dir: bool, is_link: bool = False) -> str:
    """Повертає піктограму для відображення у файловій панелі"""
    if is_dir:
        return "📁 "
    if is_link:
        return "🔗 "
    ext = os.path.splitext(name)[1].lower()
    return _EXT_TO_ICON.get(ext, "📎 ")


def run_adb(args, device_id=None, timeout=20, strip_output=False):
    """Єдина точка запуску коротких команд ADB із таймаутом та явною прив'язкою до device_id"""
    full_cmd = ["adb"]
    if args and args[0] not in GLOBAL_ADB_COMMANDS:
        if not device_id:
            return -1, "", "Смартфон від'єднано"
        full_cmd.extend(["-s", str(device_id)])
    full_cmd.extend(args)

    try:
        res = subprocess.run(
            full_cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            startupinfo=make_startupinfo(),
            timeout=timeout,
        )
        out = res.stdout.strip() if strip_output else res.stdout
        err = res.stderr.strip() if strip_output else res.stderr
        return res.returncode, out, err
    except subprocess.TimeoutExpired:
        return -1, "", "Час очікування відповіді ADB вичерпано (Timeout)"
    except FileNotFoundError:
        return -1, "", "ADB не знайдено в системі PATH"
    except Exception as e:
        return -1, "", str(e)


def execute_adb_command(cmd_args, device_id=None, timeout=20):
    """Обгортка над run_adb зі strip() виводу (для діалогів Wi-Fi та Space Analyzer)"""
    return run_adb(cmd_args, device_id=device_id, timeout=timeout, strip_output=True)


def natural_sort_key(text: str) -> tuple:
    """Ключ природного ('людського') сортування: 'photo_2.jpg' іде перед 'photo_10.jpg'."""
    lowered = text.lower()
    parts = _NAT_SPLIT_RE.split(lowered)
    return (tuple(int(p) if i % 2 == 1 else p for i, p in enumerate(parts)), lowered)


def parse_ls_datetime(date_part: str, time_part: str, now_dt: datetime | None = None):
    """Перетворює частини дати/часу з `ls -la` (або `--full-time`) у (mtime_float | None, display_str)."""
    d_clean = date_part.strip()
    t_clean = time_part.strip()

    # 1. Сучасний формат YYYY-MM-DD + HH:MM[:SS[.fffffffff] [+HHMM]]
    if len(d_clean) == 10 and d_clean[4] == "-" and d_clean[7] == "-":
        try:
            year = int(d_clean[0:4])
            month = int(d_clean[5:7])
            day = int(d_clean[8:10])
            t_tokens = t_clean.split()
            hms = t_tokens[0]
            tz_str = t_tokens[1] if len(t_tokens) > 1 else None

            hour = int(hms[0:2])
            minute = int(hms[3:5])
            sec = 0
            micro = 0
            if len(hms) >= 8 and hms[5] == ":":
                sec_part = hms[6:]
                if "." in sec_part:
                    s_str, frac_str = sec_part.split(".", 1)
                    sec = int(s_str)
                    micro = int((frac_str + "000000")[:6])
                else:
                    sec = int(sec_part)

            tzinfo = None
            if tz_str and len(tz_str) == 5 and tz_str[0] in "+-":
                sign = 1 if tz_str[0] == "+" else -1
                tz_h = int(tz_str[1:3])
                tz_m = int(tz_str[3:5])
                tzinfo = timezone(timedelta(minutes=sign * (tz_h * 60 + tz_m)))

            dt = datetime(year, month, day, hour, minute, sec, micro, tzinfo=tzinfo)
            return dt.timestamp(), f"{d_clean} {hms[:5]}"
        except ValueError:
            return None, f"{d_clean} {t_clean}"

    # 2. Класичний англомовний формат місяця: 'Nov  9' + '08:30' або 'Jan 15' + '2024'
    d_parts = d_clean.split()
    if len(d_parts) == 2 and d_parts[0].lower() in _MONTHS_EN:
        try:
            mon = _MONTHS_EN[d_parts[0].lower()]
            day = int(d_parts[1])
            display = f"{date_part} {time_part}"
            if ":" in t_clean:
                hh, mm = t_clean.split(":", 1)
                ref = now_dt or datetime.now()
                dt = datetime(ref.year, mon, day, int(hh), int(mm))
                if (dt - ref).total_seconds() > 2 * 86400:
                    dt = datetime(ref.year - 1, mon, day, int(hh), int(mm))
                return dt.timestamp(), display
            year = int(t_clean)
            dt = datetime(year, mon, day, 0, 0)
            return dt.timestamp(), display
        except ValueError:
            pass

    return None, f"{date_part} {time_part}"


def extract_entry_mtime(item: dict, now_dt: datetime | None = None):
    """Повертає числовий mtime елемента (або парсить його з рядка 'date', якщо mtime ще не заданий)."""
    mtime = item.get("mtime")
    if mtime is not None:
        return float(mtime)
    date_str = (item.get("date") or "").strip()
    if not date_str:
        return None
    parts = date_str.rsplit(" ", 1)
    if len(parts) == 2:
        ts, _ = parse_ls_datetime(parts[0], parts[1], now_dt=now_dt)
        return ts
    return None


def matches_date_filter(mtime: float | None, filter_label: str, now_dt: datetime | None = None) -> bool:
    """Перевіряє, чи потрапляє числовий час зміни (epoch mtime) у вибраний період фільтра."""
    if not filter_label or filter_label == DATE_FILTER_OPTIONS[0]:
        return True
    if mtime is None:
        return False

    ref = now_dt if now_dt is not None else datetime.now()
    today_start = datetime(ref.year, ref.month, ref.day, tzinfo=ref.tzinfo)

    if filter_label == "📅 Сьогодні":
        return mtime >= today_start.timestamp()
    if filter_label == "📅 Вчора":
        yesterday_start = today_start - timedelta(days=1)
        return yesterday_start.timestamp() <= mtime < today_start.timestamp()
    if filter_label == "📅 Останні 7 днів":
        return mtime >= (ref - timedelta(days=7)).timestamp()
    if filter_label == "📅 Останні 30 днів":
        return mtime >= (ref - timedelta(days=30)).timestamp()
    if filter_label == "📅 Цього року":
        year_start = datetime(ref.year, 1, 1, tzinfo=ref.tzinfo)
        return mtime >= year_start.timestamp()
    if filter_label == "📅 Старіші за 6 міс.":
        return mtime < (ref - timedelta(days=182)).timestamp()
    return True


def sort_entries(entries: list, sort_column: str = "name", sort_reverse: bool = False) -> list:
    """Сортує записи панелі (папки завжди зверху; підтримує name, ext, size, date, status, num)."""
    indexed_folders = [(i, it) for i, it in enumerate(entries) if it["is_dir"] or it["is_link"]]
    indexed_files = [(i, it) for i, it in enumerate(entries) if not (it["is_dir"] or it["is_link"])]

    def _sort_group(group, is_folder_group: bool):
        if sort_column == "num":
            group.sort(key=lambda pair: pair[0], reverse=sort_reverse)
            return [it for _, it in group]

        if sort_column == "name":
            group.sort(key=lambda pair: natural_sort_key(pair[1]["name"]), reverse=sort_reverse)
            return [it for _, it in group]

        if sort_column == "ext":
            if is_folder_group:
                group.sort(key=lambda pair: natural_sort_key(pair[1]["name"]), reverse=sort_reverse)
            else:
                group.sort(
                    key=lambda pair: (
                        os.path.splitext(pair[1]["name"])[1].lower(),
                        natural_sort_key(pair[1]["name"]),
                    ),
                    reverse=sort_reverse,
                )
            return [it for _, it in group]

        if sort_column == "size":
            with_val = [(i, it, it["size"]) for i, it in group if it.get("size") is not None]
            without_val = [(i, it) for i, it in group if it.get("size") is None]
            with_val.sort(key=lambda t: (t[2], natural_sort_key(t[1]["name"])), reverse=sort_reverse)
            without_val.sort(key=lambda pair: natural_sort_key(pair[1]["name"]))
            return [it for _, it, _ in with_val] + [it for _, it in without_val]

        if sort_column == "date":
            with_ts = []
            without_ts = []
            for i, it in group:
                ts = extract_entry_mtime(it)
                if ts is not None:
                    with_ts.append((i, it, ts))
                else:
                    without_ts.append((i, it))
            with_ts.sort(key=lambda t: (t[2], natural_sort_key(t[1]["name"])), reverse=sort_reverse)
            without_ts.sort(key=lambda pair: natural_sort_key(pair[1]["name"]))
            return [it for _, it, _ in with_ts] + [it for _, it in without_ts]

        if sort_column == "status":
            group.sort(
                key=lambda pair: (pair[1].get("sync_status", ""), natural_sort_key(pair[1]["name"])),
                reverse=sort_reverse,
            )
            return [it for _, it in group]

        group.sort(key=lambda pair: natural_sort_key(pair[1]["name"]), reverse=sort_reverse)
        return [it for _, it in group]

    return _sort_group(indexed_folders, True) + _sort_group(indexed_files, False)


def parse_ls_la(stdout: str, now_dt: datetime | None = None) -> list:
    """Чиста функція парсингу виводу `adb shell ls -la` (або `--full-time`) у список словників"""
    entries = []
    for line in stdout.splitlines():
        line_str = line.strip()
        if not line_str or line_str.startswith("total ") or "??" in line_str:
            continue

        match = LS_REGEX.match(line_str)
        if match:
            ftype = match.group(1)
            size = int(match.group(5))
            mtime, date_str = parse_ls_datetime(match.group(6), match.group(7), now_dt=now_dt)
            full_name = match.group(8)

            is_dir = ftype == "d"
            is_link = ftype == "l"
            name = full_name
            link_target = ""

            if is_link and " -> " in full_name:
                name, link_target = full_name.split(" -> ", 1)

            name = os.path.basename(name.strip().rstrip("/"))
            if not name or name in (".", ".."):
                continue

            entries.append({
                "name": name,
                "is_dir": is_dir,
                "is_link": is_link,
                "link_target": link_target.strip(),
                "size": size if not is_dir else None,
                "date": date_str,
                "mtime": mtime,
                "raw_type": ftype,
            })
        else:
            parts = line_str.split()
            if len(parts) >= 8:
                ftype = parts[0][0] if parts[0] else "-"
                is_dir = ftype == "d"
                is_link = ftype == "l"
                name = " ".join(parts[7:])
                if is_link and " -> " in name:
                    name, _ = name.split(" -> ", 1)
                name = os.path.basename(name.strip().rstrip("/"))
                if name and name not in (".", ".."):
                    mtime, date_str = parse_ls_datetime(parts[5], parts[6], now_dt=now_dt)
                    entries.append({
                        "name": name,
                        "is_dir": is_dir,
                        "is_link": is_link,
                        "link_target": "",
                        "size": None,
                        "date": date_str,
                        "mtime": mtime,
                        "raw_type": ftype,
                    })
    return entries


def parse_find_stat_tree(base: str, stdout: str):
    """Чистий парсер виводу `find '<base>/' -exec stat -c '%F|%s|%n' {} +`"""
    base = base.rstrip("/")
    prefix = f"{base}/"
    rel_dirs = [""]
    rel_files = []
    seen_dirs = {""}

    for line in stdout.splitlines():
        line = line.rstrip("\r")
        parts = line.split("|", 2)
        if len(parts) != 3:
            continue
        ftype, size_str, full_path = parts
        if full_path == base or full_path == prefix:
            rel_path = ""
        elif full_path.startswith(prefix):
            rel_path = full_path[len(prefix):].rstrip("/")
        else:
            continue
        if "directory" in ftype:
            if rel_path and rel_path not in seen_dirs:
                seen_dirs.add(rel_path)
                rel_dirs.append(rel_path)
        elif "regular" in ftype:
            rel_files.append((rel_path, int(size_str) if size_str.isdigit() else 0))

    return rel_dirs, rel_files


def parse_ls_lar_tree(base: str, stdout: str):
    """Резервний чистий парсер рекурсивного виводу `ls -laR '<base>/'`"""
    base = base.rstrip("/")
    prefix = f"{base}/"
    rel_dirs = [""]
    rel_files = []
    seen_dirs = {""}
    cur_rel_dir = ""

    for raw_line in stdout.splitlines():
        stripped = raw_line.rstrip("\r").strip()
        if not stripped:
            continue
        if stripped.endswith(":") and (stripped.startswith(base) or stripped.startswith("./")):
            header_path = stripped[:-1].rstrip("/")
            if header_path == base or header_path == prefix.rstrip("/"):
                cur_rel_dir = ""
            elif header_path.startswith(prefix):
                cur_rel_dir = header_path[len(prefix):].rstrip("/")
            if cur_rel_dir and cur_rel_dir not in seen_dirs:
                seen_dirs.add(cur_rel_dir)
                rel_dirs.append(cur_rel_dir)
            continue
        if stripped.startswith("total "):
            continue
        m = LS_REGEX.match(stripped)
        if not m:
            continue
        ftype_char = m.group(1)
        fsize = int(m.group(5))
        fname = m.group(8)
        if fname in (".", ".."):
            continue
        if ftype_char == "l" and " -> " in fname:
            fname = fname.split(" -> ", 1)[0]
        rel_item = f"{cur_rel_dir}/{fname}" if cur_rel_dir else fname
        if ftype_char == "d":
            if rel_item not in seen_dirs:
                seen_dirs.add(rel_item)
                rel_dirs.append(rel_item)
        elif ftype_char == "-":
            rel_files.append((rel_item, fsize))

    return rel_dirs, rel_files


def verify_phone_item(remote_path: str, is_dir: bool, expected_size, device_id: str) -> bool:
    """Перевірка наявності та розміру файлу/папки на телефоні після adb push"""
    quoted = adb_quote(remote_path)
    if is_dir:
        ret, out, _ = run_adb(["shell", f"test -d {quoted} && echo OK"], device_id=device_id)
        return ret == 0 and "OK" in out
    ret, out, _ = run_adb(["shell", f"ls -l {quoted}"], device_id=device_id)
    if ret != 0:
        return False
    for line in out.splitlines():
        m = LS_REGEX.match(line.strip())
        if m:
            remote_size = int(m.group(5))
            return expected_size is None or expected_size == 0 or remote_size == expected_size
    return False


def get_phone_path_size(remote_path: str, is_dir: bool, device_id: str) -> int:
    """Отримує розмір файлу або папки на телефоні через ADB"""
    quoted = adb_quote(remote_path)
    if is_dir:
        ret, out, _ = run_adb(["shell", f"du -s -k {quoted}"], device_id=device_id, timeout=30)
        if ret == 0 and out.strip():
            first_tok = out.strip().split()[0]
            if first_tok.isdigit():
                return int(first_tok) * 1024
        return 0

    ret, out, _ = run_adb(
        ["shell", f"stat -c %s {quoted} 2>/dev/null || ls -l {quoted}"],
        device_id=device_id,
        timeout=10,
    )
    if ret == 0 and out.strip():
        first_line = out.strip().splitlines()[0].strip()
        if first_line.isdigit():
            return int(first_line)
        m = LS_REGEX.match(first_line)
        if m:
            return int(m.group(5))
    return 0


def collect_phone_folder_tree(remote_dir: str, device_id: str):
    """Повертає (rel_dirs, rel_files) з відносними POSIX-шляхами для папки на телефоні.

    Кидає RuntimeError, якщо повний список отримати не вдалося: порожній результат означає
    лише справді порожню папку, бо після нього джерело може бути видалене.
    """
    base = remote_dir.rstrip("/")
    quoted_slash = adb_quote(base + "/")

    ret, out, _ = run_adb(
        ["shell", f"find {quoted_slash} -exec stat -c '%F|%s|%n' {{}} +"],
        device_id=device_id,
        timeout=60,
    )
    if ret == 0 and out.strip():
        return parse_find_stat_tree(base, out)

    ret2, out2, err2 = run_adb(["shell", f"ls -laR {quoted_slash}"], device_id=device_id, timeout=60)
    if ret2 != 0 or not out2.strip():
        reason = err2.strip() or "порожня відповідь ADB"
        raise RuntimeError(f"Не вдалося отримати повний список файлів у «{base}»: {reason}")
    return parse_ls_lar_tree(base, out2)


def ensure_phone_dirs(remote_dirs, device_id: str, max_cmd_chars: int = 5000):
    """Створює список папок на телефоні пакетами через mkdir -p"""
    unique_dirs = []
    seen = set()
    for d in remote_dirs:
        norm_d = d.rstrip("/") or "/"
        if norm_d not in seen:
            seen.add(norm_d)
            unique_dirs.append(norm_d)

    chunk = []
    chunk_len = 0
    for d in unique_dirs:
        quoted = adb_quote(d)
        if chunk and chunk_len + len(quoted) + 1 > max_cmd_chars:
            ret, out, err = run_adb(["shell", "mkdir -p " + " ".join(chunk)], device_id=device_id, timeout=30)
            if ret != 0:
                raise RuntimeError(err.strip() or out.strip() or "Не вдалося створити папки на телефоні")
            chunk = []
            chunk_len = 0
        chunk.append(quoted)
        chunk_len += len(quoted) + 1

    if chunk:
        ret, out, err = run_adb(["shell", "mkdir -p " + " ".join(chunk)], device_id=device_id, timeout=30)
        if ret != 0:
            raise RuntimeError(err.strip() or out.strip() or "Не вдалося створити папки на телефоні")
