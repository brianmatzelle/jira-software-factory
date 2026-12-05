# @NAME@

@DESCRIPTION@

A small web app. The software factory serves it at its own address and deploys every merge to `main`.

## The contract

The factory relies on four things. A change that breaks one of them is not deployed; the version before it
stays up.

- `sh run` starts the app in the foreground, listening on `127.0.0.1:$PORT`.
- `GET /healthz` answers 200 once the app can serve.
- `sh test` runs the tests and exits 0 when they pass.
- **Python's standard library only.** The VM that serves the app has Python 3 and no network, so nothing can be
  installed there. The same goes for the browser side: no CDN links; put scripts and styles in `static/`.

`$DATA_DIR` is a directory that survives deploys. Everything else on the VM's disk is replaced by each one, so
anything the app must remember goes there (a JSON file, SQLite).

## Layout

    run               how the factory starts it
    test              how the factory's agents test it
    app/server.py     the HTTP server and its routes
    app/pages.py      the HTML
    static/           files served under /static/
    tests/            unittest tests; each starts the app on a spare port and asks it things

## Locally

    PORT=8080 sh run        # then http://127.0.0.1:8080
    sh test
