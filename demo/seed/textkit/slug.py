import re


def slugify(text):
    """A URL slug for a title: lower case, words joined by single hyphens."""
    text = text.lower()
    text = re.sub(r"[^a-z0-9]+", "-", text)
    return text.strip("-")
