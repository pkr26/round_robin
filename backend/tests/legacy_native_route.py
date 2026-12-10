"""Explicit synthetic route harness for retained historical transaction tests.

This belongs under backend/tests, never under production source. It only permits
the old transaction algorithm after the test has replaced actual rendering with
an inert callable. Public quarantine tests must never use this helper.
"""
from round_robin.api import visual
from round_robin.visual.renderers.interface import render_interface


def permit_synthetic_native_route(monkeypatch):
    assert visual.render_interface is not render_interface, (
        "Legacy transaction tests must inject an inert renderer before bypassing quarantine"
    )
    monkeypatch.setattr(visual, "require_native_interface", lambda: None)
