"""One documented search transport; only approved public query strings enter it.

A search that fails records what it may have cost, as ``billing`` on the error it raises, which research/service.py
settles (budget-admission-1, tests-slice-5-3): ``"not_sent"`` when no request left this process (no credentials, a query
out of bounds, or no validated destination), ``"not_billed"`` when Brave answered with an error status, ``"billed"`` when
Brave answered 200 but its body broke the contract, and ``"unknown"`` for anything else, such as a transport failure after
the request may have been sent. Brave bills only successful requests (api-dashboard.search.brave.com/documentation/guides/
rate-limiting, read 2026-12-15: "Only successful requests are counted against your monthly quota and billed"; its pricing
page lists Search at $5.00 per 1,000 requests). A completed search costs the operator's frozen per_request_usd.
"""

from dataclasses import dataclass
import json
import os
import time
from urllib.parse import urlencode

from .fetcher import FetchRejected, FetchUnavailable, SocketPublicTransport, public_addresses, validate_target


def _failed(error: Exception, billing: str) -> Exception:
    """``error`` marked with what the failed search may have cost (the module docstring)."""
    error.billing = billing
    return error


@dataclass(frozen=True)
class SearchHit:
    title: str
    url: str


class BraveSearch:
    def __init__(self, *, transport=None, resolver=public_addresses, api_key: str | None = None):
        self.transport = transport or SocketPublicTransport()
        self.resolver = resolver
        self._key = api_key if api_key is not None else os.environ.get("BRAVE_SEARCH_API_KEY", "")

    def search(self, query: str, *, timeout: float = 5) -> list[SearchHit]:
        if not self._key or not query or len(query) > 600 or len(query.split()) > 75:
            raise _failed(FetchRejected("Search requires configured credentials and a bounded approved query"), "not_sent")
        deadline = time.monotonic() + timeout
        try:
            target = validate_target("https://api.search.brave.com/res/v1/web/search?" + urlencode({"q": query, "count": 8, "text_decorations": "false"}), self.resolver, resolution_timeout=timeout)
        except (FetchRejected, FetchUnavailable) as error:
            raise _failed(error, "not_sent")
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise _failed(FetchUnavailable('Search DNS exhausted its deadline'), "not_sent")
        response = self.transport.get(target, timeout=remaining, byte_limit=262144, private_headers={"Accept": "application/json", "X-Subscription-Token": self._key})
        if response.status != 200:
            raise _failed(FetchUnavailable("Search unavailable; no source verification is established"), "not_billed")
        if len(response.body) > 262144:
            raise _failed(FetchUnavailable("Search unavailable; no source verification is established"), "billed")
        try:
            payload = json.loads(response.body)
            results = payload.get("web", {}).get("results", [])
            if not isinstance(results, list):
                raise ValueError
            hits = []
            for result in results[:8]:
                if not isinstance(result, dict) or not isinstance(result.get("url"), str) or not isinstance(result.get("title", ""), str):
                    raise ValueError
                hits.append(SearchHit(result.get("title", "")[:500], result["url"][:2048]))
            return hits
        except (ValueError, AttributeError, TypeError) as exc:
            raise _failed(FetchUnavailable("Search response did not satisfy its bounded contract"), "billed") from exc
