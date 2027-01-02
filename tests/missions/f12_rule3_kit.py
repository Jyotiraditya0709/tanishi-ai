"""Shared bits for the F12 rule-3 strengthening tests: a temp Core State, a PRAGMA-lying connection, fast fakes.

Nothing here starts a process, sleeps or touches the real ~/.tanishi.
"""
import sqlite3
import typing


class Pragmas:
    """A connection whose PRAGMA reads answer what the test says (`answers`: pragma name -> value); all else is real."""

    def __init__(self, conn, answers):
        self._conn, self.answers, self.closed = conn, dict(answers), False

    def execute(self, sql, *args):
        text = sql.strip().lower()
        if text.startswith("pragma ") and "=" not in text and text[7:] in self.answers:
            return self._conn.execute("SELECT ?", (self.answers[text[7:]],))
        return self._conn.execute(sql, *args)

    def close(self):
        self.closed = True
        self._conn.close()

    def __getattr__(self, name):
        return getattr(self._conn, name)


def resolve_all(module):
    """typing.get_type_hints of the module, every function, every class and every method defined in it."""
    out = {"<module>": typing.get_type_hints(module)}
    for name, obj in vars(module).items():
        if getattr(obj, "__module__", None) != module.__name__:
            continue
        if isinstance(obj, type):
            out[name] = typing.get_type_hints(obj)
            for mname, member in vars(obj).items():
                fn = member.__func__ if isinstance(member, (staticmethod, classmethod)) else member
                if callable(fn) and getattr(fn, "__module__", None) == module.__name__:
                    out[f"{name}.{mname}"] = typing.get_type_hints(fn)
        elif callable(obj):
            out[name] = typing.get_type_hints(obj)
    return out


def rows(path, sql, *args):
    c = sqlite3.connect(path)
    c.row_factory = sqlite3.Row
    try:
        return c.execute(sql, args).fetchall()
    finally:
        c.close()
