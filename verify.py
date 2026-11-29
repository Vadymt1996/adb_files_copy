"""Звірка вмісту за md5 і видалення лише підтверджених копій."""
import hashlib
import os
import stat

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
            except InterruptedError:
                raise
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


def is_link_or_junction(path):
    """True для symlink і junction. islink() junction не бачить; неясність вважається посиланням."""
    try:
        st = os.lstat(path)
    except OSError:
        return True
    junction_tag = getattr(stat, "IO_REPARSE_TAG_MOUNT_POINT", None)
    return stat.S_ISLNK(st.st_mode) or (
        junction_tag is not None and getattr(st, "st_reparse_tag", 0) == junction_tag
    )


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
            except InterruptedError:
                raise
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
                except InterruptedError:
                    raise
                except OSError:
                    pass
        try:
            os.rmdir(root)
        except InterruptedError:
            raise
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
