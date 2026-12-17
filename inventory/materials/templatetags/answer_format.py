"""Shows the assistant's answer: plain text, with Markdown tables drawn as real tables. Everything is escaped."""

import re

from django import template
from django.utils.html import escape, format_html, format_html_join
from django.utils.safestring import mark_safe

register = template.Library()

SEPARATOR = re.compile(r'^\|(\s*:?-+:?\s*\|)+$')


def _cells(line):
    return [cell.strip().replace('\\|', '|') for cell in re.split(r'(?<!\\)\|', line.strip()[1:-1])]


def _is_row(line):
    line = line.strip()
    return len(line) > 1 and line.startswith('|') and line.endswith('|')


@register.filter
def answer_html(text):
    lines, out, plain, i = str(text).split('\n'), [], [], 0

    def flush():
        joined = '\n'.join(plain).strip('\n')
        if joined:
            out.append(format_html('<div class="text">{}</div>', joined))
        plain.clear()

    while i < len(lines):
        if _is_row(lines[i]) and i + 1 < len(lines) and SEPARATOR.match(lines[i + 1].strip()):
            flush()
            head = format_html_join('', '<th>{}</th>', ((c,) for c in _cells(lines[i])))
            i += 2
            rows = []
            while i < len(lines) and _is_row(lines[i]):
                rows.append(format_html('<tr>{}</tr>', format_html_join('', '<td>{}</td>', ((c,) for c in _cells(lines[i])))))
                i += 1
            out.append(format_html('<div class="table-wrap"><table><thead><tr>{}</tr></thead><tbody>{}</tbody></table></div>',
                                   head, mark_safe(''.join(rows))))
        else:
            plain.append(lines[i])
            i += 1
    flush()
    return mark_safe(''.join(out)) if out else escape(text)
