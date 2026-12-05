"""pages.py: the HTML. Every value that came from a person goes through `esc`."""
import html

NAME = "@NAME@"


def esc(s):
    return html.escape(str(s), quote=True)


def layout(title, body):
    return (f'<!doctype html>\n<html lang="en">\n<head>\n<meta charset="utf-8">\n'
            f'<meta name="viewport" content="width=device-width, initial-scale=1">\n<title>{esc(title)}</title>\n'
            f'<link rel="stylesheet" href="/static/style.css">\n</head>\n<body>\n<main>\n{body}\n</main>\n</body>\n</html>\n')


def home():
    return layout(NAME, f"<h1>{esc(NAME)}</h1>\n<p>@DESCRIPTION@</p>\n<p class=\"muted\">It works. The next ticket makes it do something.</p>")


def not_found(path):
    return layout("Not found", f"<h1>Not found</h1>\n<p>Nothing at <code>{esc(path)}</code>.</p>")
