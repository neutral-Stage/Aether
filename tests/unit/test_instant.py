"""The instant command grammar: what is a command, and what must go to the model."""
import pytest

from aether.core.instant import REPEAT_WINDOW_S, Instant, LastScroll, chord_refused, match
from aether.effectors import input as kbd

B = "com.google.Chrome"
N = "com.apple.Notes"

def one(text, **kw):
    m = match(text, front_bundle=kw.pop("front", N), **kw)
    return None if m is None else (m.actions, m.at_pointer)

def test_scroll_forms():
    assert one("scroll down") == ((("scroll", {"direction": "down", "amount": 10}),), True)
    assert one("Scroll up a bit.")[0][0][1] == {"direction": "up", "amount": 3}
    assert one("scroll down 3")[0][0][1]["amount"] == 15
    assert one("page down")[0][0][1]["amount"] == 30
    assert len(one("scroll down 2 pages")[0]) == 2
    assert one("scroll to the top")[0] == (("press_key", {"key": "up", "modifiers": ["cmd"]}),)

def test_keys_everywhere():
    assert one("undo")[0] == (("press_key", {"key": "z", "modifiers": ["cmd"]}),)
    assert one("select all")[0][0][1] == {"key": "a", "modifiers": ["cmd"]}
    assert one("zoom in")[0][0][1] == {"key": "=", "modifiers": ["cmd"]}
    assert one("next tab")[0][0][1] == {"key": "tab", "modifiers": ["ctrl"]}
    assert one("press command t")[0][0][1] == {"key": "t", "modifiers": ["cmd"]}
    assert one("press escape")[0][0][1] == {"key": "escape", "modifiers": []}

def test_browser_only_commands():
    assert one("go back", front=B)[0][0][1] == {"key": "[", "modifiers": ["cmd"]}
    assert one("reload", front=B) and one("new tab", front=B) and one("find", front=B)
    for t in ["go back", "reload", "new tab", "find", "go forward"]:
        assert one(t, front=N) is None

def test_click_and_type():
    assert one("click") == ((("click", {"button": "left", "double": False}),), True)
    assert one("double click")[0][0][1]["double"] is True
    assert one("right click")[0][0][1]["button"] == "right"
    assert one("type hello world")[0] == (("type_text", {"text": "hello world"}),)
    assert one('type "a reply to Anna"')[0][0][1]["text"] == "a reply to Anna"

def test_tasky_phrases_do_not_match():
    for t in ["type a reply to Anna", "type hello and send it", "scroll down and click the first link",
              "press the red button", "click the send button", "undo that last change please now ok",
              "type what is the weather?", "open the settings and turn on dark mode", "", "scroll"]:
        assert one(t) is None, t
    assert one("type " + "x" * 81) is None and one("scroll down " + "please " * 12) is None

def test_refused_chords():
    for t in ["press command q", "press command w", "press command shift w", "press command delete",
              "press command return", "press command enter", "press command shift d",
              "press command option escape", "press control command q"]:
        assert one(t) is None, t
    assert chord_refused("backspace", ["option"]) and not chord_refused("return", [])

def test_live_source_refuses_click_return_and_type():
    for t in ["click", "double click", "right click", "press return", "press enter", "type hello",
              "press control c", "press control d", "press control z", "press control l",
              "press control r", "press control h", "press control k", "press control 5",
              "press control shift c", "press option x", "press option shift 4",
              "press control option i"]:
        assert one(t, source="live") is None, t
        assert one(t, source="run"), t
    assert one("scroll down", source="live") and one("press escape", source="live")
    assert one("press command t", source="live") and one("next tab", source="live")
    assert one("press return", source="run")

def test_not_when_aether_is_in_front():
    assert one("scroll down", front="dev.aether.macos") is None
    assert one("scroll down", front=None)            # unknown front app: allowed

def test_again_and_a_little_more():
    last = LastScroll("down", 10, at=100.0)
    assert one("again", last=last, now=110.0)[0][0][1] == {"direction": "down", "amount": 10}
    assert one("a little more", last=last, now=110.0)[0][0][1]["amount"] == 5
    assert one("again", last=last, now=116.0) is None and one("again") is None

def test_polite_words_are_stripped():
    assert one("hey Aether, scroll down please") and one("can you undo")


# ── every row of the design's table ─────────────────────────────────────


@pytest.mark.parametrize("text,direction,amount", [
    ("scroll up", "up", 10),
    ("scroll down a little", "down", 3),
    ("scroll down a little bit", "down", 3),
    ("scroll down half a page", "down", 15),
    ("scroll up a page", "up", 30),
    ("page up", "up", 30),
    ("scroll down 1", "down", 5),
    ("scroll down 10", "down", 50),
    ("scroll down 500", "down", 50),
    ("Scroll down, please!", "down", 10),
])
def test_scroll_amounts(text, direction, amount):
    assert one(text) == (
        (("scroll", {"direction": direction, "amount": amount}),), True)


def test_pages_are_separate_scrolls_capped_at_five():
    page = ("scroll", {"direction": "down", "amount": 30})
    assert one("scroll down 3 pages")[0] == (page,) * 3
    assert one("scroll down two pages")[0] == (page,) * 2
    assert one("scroll down 40 pages")[0] == (page,) * 5


def test_scroll_to_the_bottom():
    assert one("scroll to the bottom") == (
        (("press_key", {"key": "down", "modifiers": ["cmd"]}),), False)


@pytest.mark.parametrize("text,key,mods", [
    ("previous tab", "tab", ["ctrl", "shift"]),
    ("zoom out", "-", ["cmd"]),
    ("redo", "z", ["cmd", "shift"]),
    ("copy", "c", ["cmd"]),
    ("paste", "v", ["cmd"]),
])
def test_other_keys_everywhere(text, key, mods):
    assert one(text) == ((("press_key", {"key": key, "modifiers": mods}),), False)


@pytest.mark.parametrize("text,key", [
    ("new tab", "t"), ("go back", "["), ("go forward", "]"),
    ("reload", "r"), ("refresh", "r"), ("find", "f"),
])
def test_browser_keys(text, key):
    assert one(text, front=B)[0] == (("press_key", {"key": key, "modifiers": ["cmd"]}),)
    assert one(text, front="com.apple.Safari")
    assert one(text, front=None) is None


@pytest.mark.parametrize("text,key,mods", [
    ("press cmd+shift+t", "t", ["cmd", "shift"]),
    ("press shift plus command plus t", "t", ["cmd", "shift"]),
    ("press control option left", "left", ["ctrl", "option"]),
    ("press alt down arrow", "down", ["option"]),
    ("press ctrl 5", "5", ["ctrl"]),
    ("Press Command T.", "t", ["cmd"]),
    ("press tab", "tab", []),
    ("press space", "space", []),
    ("press enter", "return", []),
])
def test_spoken_chords(text, key, mods):
    assert one(text) == ((("press_key", {"key": key, "modifiers": mods}),), False)


@pytest.mark.parametrize("key,mods", [
    ("q", ["cmd"]), ("w", ["command"]), ("w", ["shift", "cmd"]), ("w", ["option", "cmd"]),
    ("delete", ["cmd"]), ("backspace", ["shift"]), ("forward_delete", ["ctrl"]),
    ("escape", ["alt", "cmd"]), ("esc", ["cmd", "option", "shift"]),
    ("q", ["cmd", "ctrl"]), ("q", ["shift", "cmd"]), ("q", ["cmd", "option", "shift"]),
    ("return", ["cmd"]), ("enter", ["cmd", "shift"]), ("d", ["shift", "cmd"]),
    ("Q", ["CMD"]),
])
def test_chord_refused_in_any_modifier_order(key, mods):
    assert chord_refused(key, mods)
    assert chord_refused(key, list(reversed(mods)))


@pytest.mark.parametrize("key,mods", [
    ("q", []), ("w", ["ctrl"]), ("t", ["cmd"]), ("d", ["cmd"]), ("escape", ["cmd"]),
    ("delete", []), ("return", ["shift"]),
])
def test_chords_that_are_not_refused(key, mods):
    assert not chord_refused(key, mods)


@pytest.mark.parametrize("text", [
    "press", "press delete", "press backspace", "press command", "press command plus",
    "press the escape key", "press t and w", "press command t twice", "press f5",
    "press command q please", "press w command", "press shift command option q",
])
def test_unrecognized_or_refused_press_does_not_match(text):
    assert one(text) is None


# ── near misses ─────────────────────────────────────────────────────────


@pytest.mark.parametrize("text", [
    "scroll down now and then stop", "can you scroll down to the comments",
    "i said scroll down", "don't scroll down", "scroll downstairs", "scroll left",
    "scroll down 0", "scroll down 0 pages", "scroll down -3", "scroll down 3.5",
    "next tab please and close it", "open a new tab and search cats", "undo send",
    "copy the link", "paste it into the reply", "select all the unread mail",
    "double click the file", "click here", "find my keys", "go back to sleep",
    "zoom in on the chart", "scroll down. click.", "again and again", "refresh my memory",
])
def test_near_misses_go_to_the_model(text):
    assert one(text, front=B, last=LastScroll("down", 10, at=0.0), now=1.0) is None


# ── type ────────────────────────────────────────────────────────────────


def typed(text, **kw):
    m = one(text, **kw)
    return None if m is None else m[0][0][1]["text"]


@pytest.mark.parametrize("text,expected", [
    ("Type Hello World.", "Hello World"),
    ("hey Aether, type hello", "hello"),
    ("type \u201chello, world?\u201d", "hello, world?"),
    ('type "see you now" please', "see you now"),
    ('type "hi".', "hi"),
    ("type " + "x" * 80, "x" * 80),
    ('type "' + "y" * 80 + '"', "y" * 80),
])
def test_type_text(text, expected):
    assert typed(text) == expected


@pytest.mark.parametrize("text", [
    "type an email", "type the address", "type my password", "type hello, world",
    "type hello then wait", "type notes for Bob", "type it with care", "type a",
    "type me something nice", "type in my name", "type that", "type this again",
    "type out what I said", "type hello in the search box", "type your name",
    # the tail would be silently lost from the typed text
    "type see you now", "type hello please", "type thank you",
    'type "a" and "b"', 'type "hello" in the box', 'type ""', 'type "   "',
    'type "' + "y" * 81 + '"', "type hello\x1b", "type", "please type",
    # a second command in the same breath (a pause becomes a full stop)
    "Type hello. Press enter.", "Type hello. Click send.", "type hello press return",
    "Type hello. Send it.", "type hello! bye", "type hello; bye", "type note: bye",
    "type hello hit return", "type hello click ok", "type press", "type hello Enter",
    "type hello return.", "type hello send", "type hello send it",
    # words that point at something rather than dictate it
    "type his name", "type her address", "type its title", "type some text",
    "type something", "type everything",
])
def test_type_that_reads_like_a_task_does_not_match(text):
    assert one(text) is None


@pytest.mark.parametrize("text", [
    "Type hello. Press enter.", "type hello press return", "type see you at 5 p.m. ok",
])
def test_quoted_text_stays_literal(text):
    inner = text[5:]
    assert typed(f'type "{inner}"') == inner


def test_words_that_only_contain_a_command_word_still_type():
    assert typed("type depression hits sender") == "depression hits sender"


def test_final_punctuation_is_dropped_from_unquoted_text():
    # speech-to-text ends an utterance with a full stop that was not dictated
    assert typed("type 5 p.m.") == "5 p.m"


def test_typed_text_never_carries_a_newline():
    assert typed("type hello\nworld") == "hello world"


# ── gates ───────────────────────────────────────────────────────────────


@pytest.mark.parametrize("text", [
    "press shift return", "press control enter", "press return", "type \"hi\"",
    "please click", "double-click", "right-click",
])
def test_live_is_stricter(text):
    assert one(text, source="live") is None
    assert one(text, source="run") is not None


@pytest.mark.parametrize("text", ["press space", "press shift space", "press command space"])
def test_space_is_not_instant_in_live(text):
    # space presses a focused button, so a stray voice could send
    assert one(text, source="live") is None
    assert one(text, source="run")[0][0][1]["key"] == "space"


@pytest.mark.parametrize("text,key,mods", [
    ("press Command-T", "t", ["cmd"]),
    ("press command-shift-t", "t", ["cmd", "shift"]),
    ("press cmd-t", "t", ["cmd"]),
    ("press control-option-left", "left", ["ctrl", "option"]),
])
def test_hyphenated_chords(text, key, mods):
    assert one(text) == ((("press_key", {"key": key, "modifiers": mods}),), False)


@pytest.mark.parametrize("text", [
    "press command-q", "press Command-Shift-W", "press command-delete", "press cmd-return",
    "press command-", "press -t", "press command--t", "press t-command",
])
def test_hyphenated_refused_or_broken_chord_does_not_match(text):
    assert one(text) is None


@pytest.mark.parametrize("text", [
    "Press 1.", "Press X.", "press shift x", "press shift 4",
    "press control m", "press ctrl-j", "press control shift m", "press command control j",
])
def test_keys_that_type_are_not_instant_in_live(text):
    assert one(text, source="live") is None
    assert one(text, source="run") is not None


@pytest.mark.parametrize("text", [
    "press command t", "press command option i", "press command control f",
    "press command shift 4", "press escape", "press tab", "press shift tab", "press up",
    "press control left", "press option down",
])
def test_chords_and_named_keys_stay_instant_in_live(text):
    assert one(text, source="live") == one(text, source="run") is not None


@pytest.mark.parametrize("source", ["run", "live"])
@pytest.mark.parametrize("text", [
    "undo?", "Paste?", "scroll down?", "next tab?!", "press command t?", "undo? please",
])
def test_a_question_is_not_a_command(text, source):
    assert one(text, source=source) is None
    assert one(text.replace("?", ""), source=source) is not None


def test_unknown_source_is_treated_as_live():
    assert one("click", source="wake") is None
    assert one("type hello", source="") is None
    assert one("scroll down", source="wake")


@pytest.mark.parametrize("text", [
    "scroll down", "new tab", "undo", "press escape", "click", "type hello", "again",
])
def test_nothing_matches_with_aether_in_front(text):
    assert one(text, front="dev.aether.macos", last=LastScroll("down", 10, 0.0), now=1.0) is None


@pytest.mark.parametrize("text", [
    "hey aether, scroll down", "Hey, Aether. Scroll down.", "okay Aether can you scroll down",
    "please, scroll down", "could you please scroll down for me, thanks",
])
def test_more_polite_forms(text):
    assert one(text)[0][0][1] == {"direction": "down", "amount": 10}


def test_length_limit_counts_the_whole_utterance():
    assert one("please " * 7 + "scroll down") is not None   # 60 characters
    assert one("please " * 8 + "scroll down") is None


def test_repeat_window_edges():
    last = LastScroll("up", 1, at=100.0)
    assert one("again", last=last, now=100.0 + REPEAT_WINDOW_S)
    assert one("again", last=last, now=99.0) is None
    assert one("a little more", last=last, now=101.0)[0][0][1] == {"direction": "up", "amount": 1}
    assert one("a little more") is None


def test_repeating_a_large_scroll_is_capped():
    last = LastScroll("down", 500, at=0.0)
    assert one("again", last=last, now=1.0)[0][0][1]["amount"] == 50
    assert one("a little more", last=last, now=1.0)[0][0][1]["amount"] == 25


# ── labels and argument names ───────────────────────────────────────────


@pytest.mark.parametrize("text,kind,label", [
    ("scroll down", "scroll", "Scrolled down"),
    ("scroll to the top", "key", "Scrolled to the top"),
    ("undo", "key", "Undid"),
    ("press command shift t", "key", "Pressed \u21e7\u2318T"),
    ("press escape", "key", "Pressed Escape"),
    ("click", "click", "Clicked"),
    ("type hello world", "type", "Typed 11 characters"),
    ("type x", "type", "Typed 1 character"),
])
def test_kind_and_label(text, kind, label):
    m = match(text, front_bundle=N)
    assert isinstance(m, Instant)
    assert (m.kind, m.label) == (kind, label)


@pytest.mark.parametrize("word", [
    "return", "enter", "escape", "esc", "tab", "space", "up", "down", "left", "right",
    "a", "z", "0", "9",
])
def test_every_key_is_one_the_keyboard_accepts(word):
    (_, args), = one(f"press {word}")[0]
    kbd.keycode_for(args["key"])


def test_every_modifier_is_one_the_keyboard_accepts():
    (_, args), = one("press cmd ctrl option shift t")[0]
    assert args["modifiers"] == ["cmd", "ctrl", "option", "shift"]
    assert kbd._modifier_flags(args["modifiers"])


def test_results_do_not_share_argument_dicts():
    first = match("undo")
    first.actions[0][1]["modifiers"].append("shift")
    assert match("undo").actions[0][1]["modifiers"] == ["cmd"]
