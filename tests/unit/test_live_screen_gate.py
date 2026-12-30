"""The gate on frames Live attaches by itself."""
from __future__ import annotations

from PIL import Image

from aether.live.screen_gate import changed, frame_allowed, signature
from aether.screen_memory.privacy import AETHER_BUNDLE, WindowState


def st(**kw):
    base = dict(app="Notes", bundle_id="com.apple.Notes", window_title="Trip", secure_focus=False)
    return WindowState(**{**base, **kw})


def chrome(**kw):
    return st(app="Google Chrome", bundle_id="com.google.Chrome", **kw)


def never(state, allowed):
    raise AssertionError("check must not be called")


def test_blocks_sensitive_fronts():
    assert frame_allowed(st()) == (True, "ok")
    assert frame_allowed(st(secure_focus=True)) == (False, "password field")
    assert frame_allowed(st(bundle_id="com.1password.1password"))[1] == "password manager"
    assert frame_allowed(chrome(window_title="x"),
                         check=lambda s, a: (True, "asked"))[1] == "private window"
    assert frame_allowed(st(window_title="Sign in - Example Bank")) == (False, "sensitive page")


def test_private_title_is_blocked_without_asking_the_browser():
    assert frame_allowed(chrome(window_title="News (Private)"),
                         check=never) == (False, "private window")


def test_browser_check_gets_the_front_bundle():
    seen = []

    def check(state, allowed):
        seen.append((state, allowed))
        return False, "mode"

    s = chrome(window_title="Weather")
    assert frame_allowed(s, check=check) == (True, "ok")
    assert seen == [(s, {"com.google.Chrome"})]


def test_non_browsers_are_not_checked():
    assert frame_allowed(st(), check=never) == (True, "ok")


def test_safari_is_allowed_when_private_cannot_be_told():
    s = st(app="Safari", bundle_id="com.apple.Safari", window_title="Apple")
    assert frame_allowed(s, check=lambda s, a: (None, "not allowed"))[0]


def test_a_failing_browser_check_is_allowed():
    def check(state, allowed):
        raise OSError("osascript missing")

    assert frame_allowed(chrome(window_title="Weather"), check=check) == (True, "ok")


def test_unknown_front_is_allowed():      # no app name: still the user's screen
    assert frame_allowed(st(app=None, bundle_id=None, window_title=None), check=never)[0]


def test_aether_itself_is_allowed():
    assert frame_allowed(st(app="Aether", bundle_id=AETHER_BUNDLE, window_title="Aether"))[0]


def png(tmp_path, name, gray, size=(64, 48)):
    path = tmp_path / name
    Image.new("RGB", size, (gray, gray, gray)).save(path)
    return str(path)


def test_changed(tmp_path):
    dark = signature(png(tmp_path, "dark.png", 40))
    same = signature(png(tmp_path, "same.png", 40))
    near = signature(png(tmp_path, "near.png", 41))
    light = signature(png(tmp_path, "light.png", 200))

    assert len(dark) == 32 * 32
    assert not changed(dark, same)
    assert not changed(dark, near)
    assert changed(dark, light)
    assert changed(light, dark)
    assert changed(None, dark)


def test_changed_uses_the_threshold():
    a = bytes([100] * 1024)
    assert not changed(a, bytes([106] * 1024))
    assert changed(a, bytes([107] * 1024))
    assert changed(a, bytes([101] * 1024), threshold=0.5)


def test_signature_writes_nothing(tmp_path):
    path = png(tmp_path, "one.png", 10)
    before = sorted(p.name for p in tmp_path.iterdir())
    signature(path)
    assert sorted(p.name for p in tmp_path.iterdir()) == before
