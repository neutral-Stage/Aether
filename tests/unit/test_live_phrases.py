from aether.live import phrases as p


def test_yes_is_whole_utterance_only():
    for t in ["yes", "Yes.", "yeah", "yes please", "go ahead", "do it", "send it", "confirm", "okay yes"]:
        assert p.is_yes(t), t
    for t in ["I know", "yes but change the title", "yesterday", "say yes to the dress", ""]:
        assert not p.is_yes(t), t


def test_no_stop_end():
    for t in ["no", "Nope.", "don't", "cancel", "no thanks"]:
        assert p.is_no(t), t
    assert not p.is_no("I know") and not p.is_no("no problem, send it")
    for t in ["stop", "Stop it.", "stop that", "cancel that", "aether stop"]:
        assert p.is_stop(t), t
    assert not p.is_stop("don't stop the music") and not p.is_stop("stop listening")
    for t in ["that's all", "That is all.", "goodbye", "stop listening", "thanks, that's all"]:
        assert p.is_end(t), t
    assert not p.is_end("that's all I found in the file, now open it")


def test_normalize_and_fillers():
    assert p.normalize("  Hey,   AETHER!\nThat\u2019s all. ") == "hey aether that's all"
    assert p.is_stop("Hey Aether, please stop.")
    assert p.is_no("No, thank you")
    assert p.is_no("don\u2019t")
    assert p.is_end("Okay, that's all. Thank you.")


def test_fillers_alone_match_nothing():
    for t in ["okay", "please", "thank you", "hey aether", "...", ""]:
        assert not (p.is_yes(t) or p.is_no(t) or p.is_stop(t) or p.is_end(t)), t


def test_background_speech_never_approves():
    for t in ["yes I know, but", "oh yeah that was great", "no yes", "yes no", "I said do it later"]:
        assert not p.is_yes(t), t
