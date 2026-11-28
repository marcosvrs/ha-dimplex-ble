"""Values requested from the heater, shown before it confirms them.

A write takes 5-10 s (connect, pair, write), so the integration shows the
requested value at once (optimistic UI). Each key keeps the request and what
the heater last reported: a poll that finishes before the write still shows
the request, and a failed write shows the report again.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator, Mapping
from typing import Any


class Requested[K]:
    """Requests not yet settled, by key (a snapshot field or a setting)."""

    def __init__(self) -> None:
        # key -> (token of the newest request, its value, the heater's report)
        self._items: dict[K, tuple[object, Any, Any]] = {}

    def __iter__(self) -> Iterator[K]:
        return iter(list(self._items))

    def request(
        self, values: Mapping[K, Any], reported: Callable[[K], Any]
    ) -> dict[K, object]:
        """Show ``values``; return the tokens that settle them.

        ``reported(key)`` is what the heater holds. Under a newer request the
        older request's report is kept, since its value isn't the heater's yet.
        """
        tokens: dict[K, object] = {}
        for key, value in values.items():
            item = self._items.get(key)
            tokens[key] = token = object()
            self._items[key] = (
                token,
                value,
                item[2] if item is not None else reported(key),
            )
        return tokens

    def report(self, key: K, value: Any) -> Any:
        """Record a value read from the heater; return the value to show."""
        if key not in self._items:
            return value
        token, shown, _ = self._items[key]
        self._items[key] = (token, shown, value)
        return shown

    def settle(
        self, tokens: Mapping[K, object], values: Mapping[K, Any], *, kept: bool
    ) -> dict[K, Any]:
        """End the requests behind ``tokens``; return the values to show again.

        A written value stays shown until the next poll reads it back, and a
        newer request stays shown (a write that succeeded under it becomes the
        report). A failed request shows the heater's report again.
        """
        shown: dict[K, Any] = {}
        for key, token in tokens.items():
            newest, value, reported = self._items[key]
            if newest is not token:
                if kept:
                    self._items[key] = (newest, value, values[key])
                continue
            del self._items[key]
            if not kept:
                shown[key] = reported
        return shown
