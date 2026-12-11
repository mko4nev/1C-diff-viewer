"""Build a standalone, side-by-side HTML review from two source excerpts."""

import argparse
import re
import sys
from difflib import SequenceMatcher
from html import escape
from pathlib import Path


KEYWORDS = set("""
    процедура конецпроцедуры функция конецфункции экспорт перем знач
    если тогда иначе иначеесли конецесли для каждого из по пока цикл конеццикла
    прервать продолжить возврат попытка исключение конецпопытки вызватьисключение
    новый и или не истина ложь неопределено null перейти выполнить
""".split())
BUILTINS = set("""
    начатьтранзакцию зафиксироватьтранзакцию отменитьтранзакцию
    транзакцияактивна нстр стршаблон информацияобошибке описаниеошибки
    тип типзнч значениезаполнено формат
""".split())
QUOTED_TEXT = r'(?:[^"]|"")*(?:"|$)'
TOKENS = re.compile(r'//.*|"' + QUOTED_TEXT + r'|[^\W\d]\w*')
CONTINUED_STRING = re.compile(r'^\s*\|' + QUOTED_TEXT)

SCROLLBAR_STYLE = """
.scroll-dock { display: grid; grid-template-columns: repeat(var(--scroll-columns), minmax(0, 1fr)); background: #f0f0f0; }
.scroll-dock > label { display: block; min-width: 0; padding: 0 8px; }
.scroll-dock > label + label { border-left: 3px solid #9aa4b0; }
.horizontal-scroll { --thumb-height: 3px; appearance: none; display: block; width: 100%; height: 18px; margin: 0; background: transparent; }
.scroll-dock label:hover .horizontal-scroll, .horizontal-scroll:focus-visible, .horizontal-scroll:active { --thumb-height: 8px; }
.horizontal-scroll::-webkit-slider-runnable-track { height: 18px; }
.horizontal-scroll::-webkit-slider-thumb { appearance: none; width: var(--thumb-width, 40%); height: var(--thumb-height); margin-top: calc((18px - var(--thumb-height)) / 2); border-radius: 5px; background: #858585; transition: height 120ms, margin-top 120ms; }
.horizontal-scroll::-moz-range-thumb { width: var(--thumb-width, 40%); height: var(--thumb-height); border: 0; border-radius: 5px; background: #858585; transition: height 120ms; }
.horizontal-scroll:disabled { visibility: hidden; }
"""

SCROLLBAR_SCRIPT = """
function connectHorizontalScroll(code, dock) {
  const bars = [...dock.querySelectorAll(".horizontal-scroll")];
  function set(value) {
    for (const bar of bars) bar.value = value;
    code.style.setProperty("--code-offset", -value + "px");
  }
  function measure() {
    let overflow = 0;
    let fraction = 1;
    for (const window of code.querySelectorAll(".code-window")) {
      const width = window.firstElementChild.offsetWidth;
      overflow = Math.max(overflow, width - window.clientWidth);
      if (width) fraction = Math.min(fraction, window.clientWidth / width);
    }
    const offset = Math.min(bars[0].valueAsNumber, overflow);
    for (const bar of bars) {
      bar.max = overflow;
      bar.disabled = overflow === 0;
      bar.style.setProperty("--thumb-width", Math.max(24, bar.clientWidth * fraction) + "px");
    }
    set(offset);
  }
  for (const bar of bars) bar.addEventListener("input", () => set(bar.valueAsNumber));
  return {measure, set};
}
"""


def scrollbar_controls(two_columns):
    labels = (
        ("Прокрутить обе версии из левой панели", "Прокрутить обе версии из правой панели")
        if two_columns else ("Горизонтальная прокрутка кода",)
    )
    controls = "\n".join(
        '<label><input class="horizontal-scroll" type="range" min="0" max="0" value="0" '
        f'aria-label="{label}"></label>'
        for label in labels
    )
    return f'<div class="scroll-dock" style="--scroll-columns: {len(labels)}">\n{controls}\n</div>'


def highlight(line):
    parts = []
    offset = 0
    continuation = CONTINUED_STRING.match(line)
    if continuation:
        offset = continuation.end()
        margin = len(line) - len(line.lstrip())
        parts.append(escape(line[:margin]))
        parts.append(f'<span class="string">{escape(line[margin:offset])}</span>')
    for match in TOKENS.finditer(line, offset):
        parts.append(escape(line[offset:match.start()]))
        token = match.group()
        word = token.casefold()
        kind = ""
        if token.startswith("//"):
            kind = "comment"
        elif token.startswith('"'):
            kind = "string"
        elif word in KEYWORDS:
            kind = "keyword"
        elif word in BUILTINS:
            kind = "builtin"
        parts.append(f'<span class="{kind}">{escape(token)}</span>' if kind else escape(token))
        offset = match.end()
    parts.append(escape(line[offset:]))
    return "".join(parts)


def source_cell(lines, index, start, change):
    if index is None:
        return '<td class="empty"></td>'
    marker = {"removed": "−", "added": "+"}.get(change, "")
    line = lines[index]
    indent = ""
    if change == "indent":
        margin = len(line) - len(line.lstrip(" \t"))
        if margin:
            indent = f'<span class="indent">{escape(line[:margin])}</span>'
            line = line[margin:]
        change = ""
    return (
        f'<td class="{change}"><div class="line">'
        f'<span class="number">{start + index}</span>'
        f'<span class="marker">{marker}</span>'
        f'<div class="code-window"><code>{indent}{highlight(line)}</code></div></div></td>'
    )


def write_comparison(before, after, output, *, title, before_start=1, after_start=1):
    left = before.splitlines()
    right = after.splitlines()
    # Align statements across indentation changes while still showing the original text.
    matcher = SequenceMatcher(
        None, [line.lstrip() for line in left], [line.lstrip() for line in right],
        autojunk=False,
    )
    rows = []
    for kind, a, b, c, d in matcher.get_opcodes():
        for offset in range(max(b - a, d - c)):
            old_index = a + offset if a + offset < b else None
            new_index = c + offset if c + offset < d else None
            old_change = "removed"
            new_change = "added"
            if kind == "equal":
                old_change = new_change = (
                    "" if left[old_index] == right[new_index] else "indent"
                )
            old_cell = source_cell(left, old_index, before_start, old_change)
            new_cell = source_cell(right, new_index, after_start, new_change)
            rows.append(f"<tr>{old_cell}{new_cell}</tr>")

    write_source_page(rows, output, title=title, column_titles=("Текущий метод", "Предложенный вариант"))


def write_module(source, output, *, title, start=1, target_line=None):
    lines = source.splitlines()
    if target_line is not None and not start <= target_line < start + len(lines):
        raise ValueError(f"Строки {target_line} нет в модуле.")
    rows = [
        f'<tr id="L{start + index}">{source_cell(lines, index, start, "")}</tr>'
        for index in range(len(lines))
    ]
    write_source_page(rows, output, title=title, column_titles=(), adjustable_font=False, target_line=target_line)


def write_source_page(rows, output, *, title, column_titles, adjustable_font=True, target_line=None):
    headers = "".join(f'<th scope="col">{escape(name)}</th>' for name in column_titles)
    column_header = f"<thead><tr>{headers}</tr></thead>" if headers else ""
    font_control = """
    <label for="code-size">Размер кода
      <input id="code-size" type="range" min="10" max="22" value="13">
      <output id="code-size-value" for="code-size">13 px</output>
    </label>""" if adjustable_font else ""
    document = """<!doctype html>
<html lang="ru">
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{title}</title>
<style>
  :root {{
    color-scheme: light;
    --code-size: 13px;
    --bg: #f0f0f0;
    --surface: #fff;
    --ink: #171717;
    --muted: #686868;
    --border: #ddd;
    --removed: #ffebee;
    --added: #e6f5e9;
    --indent: #f4f8fd;
  }}
  * {{ box-sizing: border-box; }}
  body {{ margin: 0; background: var(--bg); color: var(--ink); font: 15px system-ui, sans-serif; }}
  main {{ max-width: 1840px; margin: auto; padding: clamp(12px, 2.4vw, 36px); }}
  header {{ display: flex; align-items: center; justify-content: space-between; flex-wrap: wrap; gap: 8px 20px; margin-bottom: 12px; }}
  h1 {{ margin: 0; color: #4b4b4b; font-size: clamp(17px, 2vw, 21px); overflow-wrap: anywhere; }}
  label {{ display: inline-flex; align-items: center; gap: 8px; }}
  input[type="range"] {{ width: 104px; accent-color: #535e6b; }}
  output {{ min-width: 4ch; font-variant-numeric: tabular-nums; }}
  table {{ width: 100%; table-layout: fixed; border-spacing: 0; background: var(--surface); border: 1px solid var(--border); }}
  thead {{ position: sticky; top: 0; z-index: 1; background: #fafafa; }}
  th {{ text-align: left; padding: 8px 12px; border-bottom: 1px solid var(--border); }}
  {scrollbar_style}
  .scroll-dock {{ position: sticky; bottom: 0; z-index: 2; border: 1px solid var(--border); border-top: 0; }}
  td {{ padding: 0; vertical-align: top; }}
  td + td, th + th {{ border-left: 3px solid #9aa4b0; }}
  .line {{ display: grid; grid-template-columns: minmax(4ch, auto) 1ch minmax(0, 1fr); gap: .45em; min-height: 1.34em; padding: 0 7px 0 0; font: var(--code-size)/1.28 "Courier New", monospace; }}
  .number, .marker {{ color: var(--muted); text-align: right; user-select: none; }}
  .number {{ background: #fafafa; border-right: 1px solid #eee; padding-right: .45em; }}
  .code-window {{ overflow: clip; }}
  code {{ display: block; width: max-content; transform: translateX(var(--code-offset, 0px)); font: inherit; white-space: pre; tab-size: 4; }}
  .keyword {{ color: #7f0055; font-weight: 700; }}
  .builtin {{ color: #a00066; }}
  .string {{ color: #3200ff; }}
  .comment {{ color: #34733d; }}
  .removed {{ background: var(--removed); }}
  .added {{ background: var(--added); }}
  .indent {{ background: var(--indent); }}
  .empty {{ background: var(--bg); }}
  tr.target-line {{ background: #e7f1fc; }}
  @media (max-width: 720px) {{
    .line {{ padding-right: 3px; gap: .3em; }}
    code {{ tab-size: 2; }}
  }}
</style>
<main>
  <header>
    <h1>{title}</h1>
    {font_control}
  </header>
  <table id="comparison" aria-label="{table_label}" data-target-line="{target}">
    {column_header}
    <tbody>
{rows}
    </tbody>
  </table>
  {scrollbars}
</main>
<script>
  const size = document.getElementById("code-size");
  const sizeValue = document.getElementById("code-size-value");
{scrollbar_script}
  const comparison = document.getElementById("comparison");
  const horizontal = connectHorizontalScroll(comparison, document.querySelector(".scroll-dock"));

  function updateCodeSize() {{
    const pixels = size.value + "px";
    document.documentElement.style.setProperty("--code-size", pixels);
    sizeValue.value = size.value + " px";
    horizontal.measure();
  }}

  size?.addEventListener("input", updateCodeSize);
  new ResizeObserver(horizontal.measure).observe(comparison);
  horizontal.measure();

  let highlightedLine = null;
  function revealTargetLine() {{
    const anchor = location.hash.slice(1) || comparison.dataset.targetLine;
    const line = /^L[0-9]+$/.test(anchor) ? document.getElementById(anchor) : null;
    highlightedLine?.classList.remove("target-line");
    highlightedLine = line;
    if (!line) return;
    line.classList.add("target-line");
    line.scrollIntoView({{block: "center"}});
  }}

  window.addEventListener("hashchange", revealTargetLine);
  requestAnimationFrame(revealTargetLine);
</script>
</html>
"""
    output.write_text(document.format(
        title=escape(title), rows="\n".join(rows), column_header=column_header, font_control=font_control,
        table_label="Сравнение исходного кода" if headers else "Исходный код модуля",
        target=f"L{target_line}" if target_line is not None else "",
        scrollbars=scrollbar_controls(bool(headers)), scrollbar_style=SCROLLBAR_STYLE,
        scrollbar_script=SCROLLBAR_SCRIPT,
    ), encoding="utf-8")


def main():
    if sys.argv[1:2] == ["commit"]:
        from compare_commit import main as compare_commit
        compare_commit(sys.argv[2:])
        return
    if sys.argv[1:2] == ["view"]:
        parser = argparse.ArgumentParser(description="Просмотр модуля BSL.")
        parser.add_argument("source", type=Path)
        parser.add_argument("output", type=Path)
        parser.add_argument("--title")
        parser.add_argument("--line", type=int, help="Подсветить указанную строку при открытии")
        args = parser.parse_args(sys.argv[2:])
        try:
            write_module(
                args.source.read_text(encoding="utf-8-sig"), args.output,
                title=args.title or f"{args.source.parent.name} · {args.source.name}",
                target_line=args.line,
            )
        except ValueError as error:
            parser.error(str(error))
        return

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("before", type=Path)
    parser.add_argument("after", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("--title", default="Сравнение методов")
    parser.add_argument("--before-start", type=int, default=1)
    parser.add_argument("--after-start", type=int, default=1)
    args = parser.parse_args()
    write_comparison(
        args.before.read_text(encoding="utf-8-sig"),
        args.after.read_text(encoding="utf-8-sig"),
        args.output,
        title=args.title,
        before_start=args.before_start,
        after_start=args.after_start,
    )


if __name__ == "__main__":
    main()
