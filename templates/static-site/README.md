# @NAME@

@DESCRIPTION@

A static site. The software factory serves it at its own address and deploys every merge to `main`.

## The contract

The factory relies on these. A change that breaks one is not deployed; the version before it stays up.

- `sh run` serves `public/` in the foreground on `127.0.0.1:$PORT` (it is `serve.py`; leave it be).
- `GET /healthz` answers 200.
- `sh test` exits 0: every page in `public/` parses, and every local link, script, stylesheet and image it names
  is a file that exists.
- **Nothing from the network.** No CDN links, no web fonts, no package manager: the VM that serves the site has
  none. Everything the pages use is a file in `public/`.

## Layout

    public/           the site; public/index.html is the front page
    serve.py          the file server the factory starts
    check.py          what `sh test` runs
