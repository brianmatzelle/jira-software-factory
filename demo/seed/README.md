# textkit

A few small text helpers, in plain Python with no dependencies.

- `textkit/slug.py`: `slugify(text)` turns a title into a URL slug.
- `textkit/wrap.py`: `wrap(text, width)` wraps a paragraph to a line width.

## Tests

```sh
python3 -m unittest discover -s tests -v
```

Every change needs a test. Keep the package free of third-party dependencies.
