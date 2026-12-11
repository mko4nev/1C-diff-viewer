"""Generate a standalone review of one Git commit against its parent."""

import argparse
import base64
import io
import json
import re
import subprocess
import zipfile
from collections import defaultdict
from difflib import SequenceMatcher
from html import escape
from itertools import zip_longest
from pathlib import Path

from compare_methods import SCROLLBAR_SCRIPT, SCROLLBAR_STYLE, highlight, scrollbar_controls


START = re.compile(r"^\s*(?:Процедура|Функция)\s+(\w+)\s*\(", re.I)
END = re.compile(r"^\s*Конец(?:Процедуры|Функции)\b", re.I)
INDEX = re.compile(rb"^index ([a-f0-9]+)\.\.([a-f0-9]+)", re.M)
HUNK = re.compile(rb"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@", re.M)
OBJECT_GROUPS = {
    "Catalogs": ("Справочники", "Справочник"),
    "CommonCommands": ("Общие команды", "ОбщаяКоманда"),
    "CommonForms": ("Общие формы", "ОбщаяФорма"),
    "CommonModules": ("Общие модули", "ОбщийМодуль"),
    "CommonPictures": ("Общие картинки", "ОбщаяКартинка"),
    "Configuration": ("Конфигурация", ""),
    "DataProcessors": ("Обработки", "Обработка"),
    "Documents": ("Документы", "Документ"),
    "Enums": ("Перечисления", "Перечисление"),
    "InformationRegisters": ("Регистры сведений", "РегистрСведений"),
    "Subsystems": ("Подсистемы", "Подсистема"),
}
IMAGE_TYPES = {
    ".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg",
    ".gif": "image/gif", ".svg": "image/svg+xml",
}


def read_blobs(git, hashes):
    ordered = sorted({sha for sha in hashes if sha.strip("0")})
    if not ordered:
        return {}
    stream = io.BytesIO(git("cat-file", "--batch", input=("\n".join(ordered) + "\n").encode()))
    blobs = {}
    for sha in ordered:
        actual, kind, size = stream.readline().decode().split()
        if actual != sha or kind != "blob":
            raise ValueError(f"Ожидался Git blob {sha}")
        blobs[sha] = stream.read(int(size))
        if stream.read(1) != b"\n":
            raise ValueError(f"Повреждён вывод cat-file для {sha}")
    return blobs


def read_changes(git, parent, commit):
    records = git("diff", "--raw", "-z", "--no-abbrev", "--no-renames", parent, commit).split(b"\0")
    return [
        (path.decode(), *metadata.decode().split()[2:5])
        for metadata, path in zip(records[::2], records[1::2])
    ]


def hunk_ranges(git, parent, commit):
    patch = git(
        "diff", "--no-ext-diff", "--no-textconv", "--no-renames", "--no-color",
        "--full-index", "--ignore-cr-at-eol", "--unified=0", parent, commit,
    )
    ranges = {}
    for file_patch in re.split(rb"^diff --git ", patch, flags=re.M)[1:]:
        index = INDEX.search(file_patch)
        if not index:
            continue
        pairs = []
        for match in HUNK.finditer(file_patch):
            old_line, old_count, new_line, new_count = match.groups()
            counts = (int(old_count or b"1"), int(new_count or b"1"))
            starts = (int(old_line) - bool(counts[0]), int(new_line) - bool(counts[1]))
            pairs.append((starts[0], counts[0], starts[1], counts[1]))
        ranges[index[1].decode(), index[2].decode()] = pairs
    return ranges


def source_text(blob):
    if b"\0" in blob:
        return None
    try:
        return blob.decode("utf-8-sig")
    except UnicodeDecodeError:
        return None


def eol_summary(blob):
    crlf = blob.count(b"\r\n")
    lf = blob.count(b"\n") - crlf
    parts = [f"{name}: {count}" for name, count in (("CRLF", crlf), ("LF", lf)) if count]
    return ", ".join(parts) or "без переводов строк"


def line_rows(before, after, hunks):
    rows = []
    old_end = new_end = 0
    for a, old_count, c, new_count in hunks:
        if before[old_end:a] != after[new_end:c]:
            raise ValueError("Нет совпадения контекста в Git diff")
        rows.extend(zip(range(old_end, a), range(new_end, c)))
        old_end, new_end = a + old_count, c + new_count
        rows.extend(align_lines(before[a:old_end], after[c:new_end], a, c))
    if before[old_end:] != after[new_end:]:
        raise ValueError("Git diff не покрывает все изменения файла")
    rows.extend(zip(range(old_end, len(before)), range(new_end, len(after))))
    return rows


def align_lines(before, after, old_start, new_start):
    matcher = SequenceMatcher(
        None, [line.lstrip(" \t") for line in before], [line.lstrip(" \t") for line in after],
        autojunk=False,
    )
    for _, a, b, c, d in matcher.get_opcodes():
        yield from zip_longest(range(old_start + a, old_start + b), range(new_start + c, new_start + d))


def method_owners(lines):
    owners = [None] * len(lines)
    start = name = None
    for index, line in enumerate(lines):
        match = START.match(line)
        if match:
            start, name = index, match[1]
            while start and lines[start - 1].lstrip().startswith("&"):
                start -= 1
        elif start is not None and END.match(line):
            owners[start:index + 1] = [(start, index, name)] * (index + 1 - start)
            start = name = None
    return owners


def row_cell(lines, index, other, bsl, side):
    if index is None:
        return None
    text = lines[index]
    cls = ""
    margin = ""
    if text != other:
        if other is not None and text.lstrip(" \t") == other.lstrip(" \t"):
            prefix = len(text) - len(text.lstrip(" \t"))
            margin = f'<span class="indent">{escape(text[:prefix])}</span>'
            text = text[prefix:]
        else:
            cls = side
    return [index + 1, cls, margin + (highlight(text) if bsl else escape(text))]


def section_data(name, rows, before, after, bsl):
    cells = []
    for left, right in rows:
        old = before[left] if left is not None else None
        new = after[right] if right is not None else None
        cells.append([row_cell(before, left, new, bsl, "removed"), row_cell(after, right, old, bsl, "added")])
    return {"name": name, "rows": cells}


def fragment_sections(rows, before, after, bsl):
    """Build contextual blocks without crossing method boundaries."""
    intervals = []
    for index, (left, right) in enumerate(rows):
        if left is None and right is None:
            continue
        old = before[left] if left is not None else None
        new = after[right] if right is not None else None
        if old == new:
            continue
        has_text_change = bool((old or "").strip() or (new or "").strip())
        start = end = index
        while start > max(0, index - 3) and rows[start - 1] != (None, None):
            start -= 1
        while end < min(len(rows) - 1, index + 3) and rows[end + 1] != (None, None):
            end += 1
        if intervals and start <= intervals[-1][1]:
            intervals[-1][1] = max(end, intervals[-1][1])
            intervals[-1][2] |= has_text_change
        else:
            intervals.append([start, end, has_text_change])
    label = "Код вне методов" if bsl else "Изменённый фрагмент"
    return [
        (start, section_data(label, rows[start:end + 1], before, after, bsl))
        for start, end, has_text_change in intervals if has_text_change or not bsl
    ]


def hide_moved_fragments(rows, before, after):
    """Use unique matching lines to locate moved portions of outside-method code."""
    changed = [{}, {}]
    indices = [defaultdict(list), defaultdict(list)]
    for left, right in rows:
        old = before[left].rstrip() if left is not None else None
        new = after[right].rstrip() if right is not None else None
        if old == new:
            continue
        for side, (line, text) in enumerate(((left, old), (right, new))):
            if line is not None:
                changed[side][line] = text
                if text:
                    indices[side][text].append(line)

    matches = [{}, {}]
    for text, old_lines in indices[0].items():
        new_lines = indices[1].get(text, [])
        if len(old_lines) != 1 or len(new_lines) != 1:
            continue
        old, new = old_lines[0], new_lines[0]
        if old != new and text.lstrip().casefold().startswith(("#конец", "//@")):
            continue
        matches[0][old], matches[1][new] = new, old

    for start_old, start_new in list(matches[0].items()):
        for step in (-1, 1):
            old, new = start_old + step, start_new + step
            while old in changed[0] and new in changed[1] and changed[0][old] == changed[1][new]:
                if old in matches[0] or new in matches[1]:
                    break
                matches[0][old], matches[1][new] = new, old
                old, new = old + step, new + step

    for index, (left, right) in enumerate(rows):
        rows[index] = (None if left in matches[0] else left, None if right in matches[1] else right)


def text_sections(before, after, hunks, bsl):
    rows = line_rows(before, after, hunks)
    if not bsl:
        return [section for _, section in fragment_sections(rows, before, after, False)]

    sides = (before, after)
    owners = [method_owners(lines) for lines in sides]
    methods = [{owner[2].casefold(): owner for owner in ranges if owner} for ranges in owners]
    positions = [{row[side]: i for i, row in enumerate(rows) if row[side] is not None} for side in (0, 1)]
    touched = set()
    for hunk in hunks:
        for side, ranges in enumerate(owners):
            start, count = hunk[side * 2:side * 2 + 2]
            touched.update(owner[2].casefold() for owner in ranges[start:start + count] if owner)
    outside = [
        tuple(index if index is not None and not owners[side][index] else None for side, index in enumerate(row))
        for row in rows
    ]
    hide_moved_fragments(outside, before, after)
    sections = fragment_sections(outside, before, after, True)
    for key in touched:
        old, new = (by_name.get(key) for by_name in methods)
        starts = (old[0] if old else 0, new[0] if new else 0)
        chunks = [lines[owner[0]:owner[1] + 1] if owner else [] for lines, owner in zip(sides, (old, new))]
        if chunks[0] == chunks[1]:
            continue
        location = positions[1][new[0]] if new else positions[0][old[0]]
        name = (new or old)[2]
        block = section_data(name, align_lines(*chunks, *starts), before, after, True)
        sections.append((location, block))
    return [section for _, section in sorted(sections, key=lambda entry: entry[0])]


def binary_details(blob, sha):
    if not sha.strip("0"):
        return None
    result = {"size": len(blob), "sha": sha, "entries": []}
    if zipfile.is_zipfile(io.BytesIO(blob)):
        with zipfile.ZipFile(io.BytesIO(blob)) as archive:
            for info in archive.infolist():
                entry = {"name": info.filename, "size": info.file_size, "crc": f"{info.CRC:08x}"}
                image_type = IMAGE_TYPES.get(Path(info.filename).suffix.lower())
                if image_type and info.file_size <= 1024 * 1024 and not info.flag_bits & 1:
                    data = base64.b64encode(archive.read(info)).decode()
                    entry["image"] = f"data:{image_type};base64,{data}"
                result["entries"].append(entry)
    return result


def object_path(path):
    parts = path.split("/")
    if len(parts) < 4 or parts[1] != "src":
        return "Другие файлы", path, path
    group, kind = OBJECT_GROUPS.get(parts[2], (parts[2], parts[2]))
    name = "Конфигурация" if parts[2] == "Configuration" else parts[3]
    return group, f"{kind}.{name}" if kind else name, "/".join(parts[4:] or parts[3:])


def picker_label(name, file, files):
    parts = file["label"].split("/")
    if len(parts) >= 3 and parts[0] == "Forms":
        form = f"{name}.{parts[1]}"
        same_form = sum(item["label"].startswith(f"Forms/{parts[1]}/") for item in files)
        if same_form == 1:
            return form
        role = {"Module.bsl": "Модуль", "Form.form": "Форма"}.get(parts[-1], parts[-1])
        return f"{form}.{role}"
    if len(parts) == 3 and parts[0] == "Templates":
        return f"{name}.Макет.{parts[1]}"
    if len(parts) == 3 and parts[0] == "Commands":
        return f"{name}.Команда.{parts[1]}"
    if len(files) == 1 or parts[-1].endswith(".mdo"):
        return name
    role = {
        "Module.bsl": "Модуль",
        "ManagerModule.bsl": "МодульМенеджера",
        "ObjectModule.bsl": "МодульОбъекта",
        "RecordSetModule.bsl": "МодульНабораЗаписей",
        "ValueManagerModule.bsl": "МодульМенеджераЗначения",
        "Picture.zip": "Изображение",
    }.get(parts[-1], file["label"].replace("/", "."))
    return f"{name}.{role}"


def build_review(git, parent, commit):
    changes = read_changes(git, parent, commit)
    blobs = read_blobs(git, (sha for _, old, new, _ in changes for sha in (old, new)))
    hunks = hunk_ranges(git, parent, commit)
    objects = {}
    for path, old_sha, new_sha, status in changes:
        before, after = (blobs.get(sha, b"") for sha in (old_sha, new_sha))
        group, name, label = object_path(path)
        files = objects.setdefault((group, name), [])
        file = {"path": path, "label": label, "status": status}
        files.append(file)
        old_text, new_text = source_text(before), source_text(after)
        if old_text is None or new_text is None:
            file["binary"] = [binary_details(before, old_sha), binary_details(after, new_sha)]
            continue
        try:
            file["sections"] = text_sections(
                old_text.splitlines(), new_text.splitlines(), hunks.get((old_sha, new_sha), []),
                path.lower().endswith(".bsl"),
            )
        except ValueError as error:
            raise ValueError(f"{path}: {error}") from error
        before_eol, after_eol = eol_summary(before), eol_summary(after)
        old_kind = (b"\r\n" in before, b"\n" in before.replace(b"\r\n", b""))
        new_kind = (b"\r\n" in after, b"\n" in after.replace(b"\r\n", b""))
        if old_sha.strip("0") and new_sha.strip("0") and old_kind != new_kind:
            file["eol"] = [before_eol, after_eol]
        if before and after and before.endswith(b"\n") != after.endswith(b"\n"):
            file["finalNewline"] = [before.endswith(b"\n"), after.endswith(b"\n")]
        if before.startswith(b"\xef\xbb\xbf") != after.startswith(b"\xef\xbb\xbf"):
            file["bom"] = [before.startswith(b"\xef\xbb\xbf"), after.startswith(b"\xef\xbb\xbf")]
    subject = git("show", "-s", "--format=%s", commit).decode().strip()
    for (_, name), files in objects.items():
        for file in files:
            file["pickerLabel"] = picker_label(name, file, files)
    return {
        "commit": commit, "parent": parent, "subject": subject, "count": len(changes),
        "objects": [{"group": group, "name": name, "files": files} for (group, name), files in objects.items()],
    }


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("repo", type=Path)
    parser.add_argument("commit")
    parser.add_argument("output", type=Path)
    parser.add_argument("--parent", help="Родитель для сравнения, по умолчанию первый")
    args = parser.parse_args(argv)
    repo = args.repo.resolve()
    git_dir = repo if (repo / "HEAD").is_file() else repo / ".git"
    if git_dir.is_file():  # Linked worktree.
        git_dir = (repo / git_dir.read_text(encoding="utf-8").strip().removeprefix("gitdir: ")).resolve()

    def git(*command, input=None):
        return subprocess.check_output(
            ["git", "-c", f"safe.directory={repo.as_posix()}", f"--git-dir={git_dir}", *command], input=input,
        )

    commit = git("rev-parse", "--verify", "--end-of-options", f"{args.commit}^{{commit}}").decode().strip()
    parent = git("rev-parse", "--verify", "--end-of-options", args.parent or f"{commit}^").decode().strip()
    review = build_review(git, parent, commit)
    template = Path(__file__).with_name("commit_view.html").read_text(encoding="utf-8")
    payload = json.dumps(review, ensure_ascii=False, separators=(",", ":")).replace("<", r"\u003c")
    template = template.replace("__SCROLLBAR_STYLE__", SCROLLBAR_STYLE)
    template = template.replace("__SCROLLBAR_SCRIPT__", SCROLLBAR_SCRIPT)
    template = template.replace("__SCROLLBAR_CONTROLS__", scrollbar_controls(two_columns=True))
    args.output.write_text(template.replace("__COMMIT_REVIEW_DATA__", payload), encoding="utf-8")
    print(f"{review['count']} files, {len(review['objects'])} objects")


if __name__ == "__main__":
    main()
