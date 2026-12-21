"""The fade animation behind the row highlight."""
# ruff: noqa: F401, F811
import gc
import weakref

from PyQt6.QtCore import QObject
from test_rts_toggle import app

from audiorecorder.ui.widgets import fade


class Owner(QObject):
    def __init__(self):
        super().__init__()
        self.strengths = []

    def apply(self, strength=None):
        self.strengths.append(strength)


def test_a_fade_keeps_no_reference_cycle_with_its_owner(app):
    # In a cycle the owner is left to the garbage collector, which clears the slot while Qt
    # still ticks the animation; the next tick then crashes the process.
    owner = Owner()
    fade(owner, owner.apply)
    gone = weakref.ref(owner)
    gc.disable()
    try:
        del owner
        assert gone() is None
    finally:
        gc.enable()


def test_a_fade_eases_out_and_ends_without_a_strength(app):
    owner = Owner()
    animation = fade(owner, owner.apply)
    animation.setCurrentTime(600)
    animation.setCurrentTime(1200)
    assert 0 < owner.strengths[0] < 1
    assert owner.strengths[-1] is None
