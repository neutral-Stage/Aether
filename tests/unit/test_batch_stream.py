"""The incremental reader of batch_actions arguments, and the one rule for batches."""
from __future__ import annotations

import json

import pytest

from aether.core.batch_stream import BatchItems, leading_items

CLICK = {"tool": "click", "args": {"x": 1}}
TYPE = {"tool": "type_text", "args": {"text": "a]b"}}
WAIT = {"tool": "wait"}
MALFORMED_REST = "The rest of the batch was malformed and did not run."


def _batch(*items: object) -> str:
    return json.dumps({"actions": list(items)})


def _by_char(text: str) -> tuple[list[dict], BatchItems]:
    reader = BatchItems()
    return [item for ch in text for item in reader.feed(ch)], reader


def test_batch_items_complete_one_by_one() -> None:
    reader = BatchItems()
    assert reader.feed('{"actions": [{"tool":"click","args":{"x":1}},') == [CLICK]
    assert reader.feed(' {"tool":"type_text","args":{"text":"a]b"}') == []
    assert reader.feed("}]}") == [TYPE]
    assert reader.feed("  \n") == [] and not reader.broken


@pytest.mark.parametrize("items", [
    [CLICK, TYPE, WAIT],
    [{"tool": "type_text", "args": {"text": 'a "]}," \\ é \n [{'}}, CLICK],
    [],
])
def test_batch_items_split_anywhere(items: list[dict]) -> None:
    text = json.dumps({"note": "x", "actions": items, "n": [1, {"a": "]"}], "z": -1.5e3})
    assert BatchItems().feed(text) == items
    got, reader = _by_char(text)
    assert got == items and not reader.broken


def test_batch_items_strings_with_brackets_and_escapes() -> None:
    items = [{"tool": "type_text", "args": {"text": t}}
             for t in ('}]}', 'say \\"hi\\"', '"', "\\", '\\\\"],[{')]
    assert _by_char(_batch(*items))[0] == items


def test_batch_items_reads_only_the_top_level_array() -> None:
    text = '{"meta": {"actions": [{"tool": "hover"}]}, "s": "actions", "actions": [{"tool": "wait"}]}'
    assert _by_char(text)[0] == [WAIT]


def test_batch_items_broken_json() -> None:
    reader = BatchItems()
    assert reader.feed('{"actions": [{"tool": "wait"} oops {"tool": "click"}]}') == [WAIT]
    assert reader.broken
    assert reader.feed(', {"tool": "click"}]}') == []


@pytest.mark.parametrize("text", [
    "[1]", "x", '{"actions": [,', '{"actions": [{"tool": "wait"},]', '{"a" 1', "{1",
    '{"a": 1,}', '{"actions": []} x', '{"actions": [tru]', '{"actions": [{"tool" "wait"}',
    '{"actions": [{"tool": "wait"]]'])
def test_batch_items_says_when_json_is_broken(text: str) -> None:
    assert _by_char(text)[1].broken


def test_batch_items_stop_for_good_at_the_first_malformed_item() -> None:
    reader = BatchItems()
    assert reader.feed(_batch(CLICK, {"args": {}}, WAIT)) == [CLICK]
    assert not reader.broken          # valid JSON, just not an action


@pytest.mark.parametrize("bad", [
    "click", None, 3, [], {}, {"tool": 1}, {"tool": "wait", "args": ["bad"]},
    {"tool": "wait", "args": None}])
def test_what_is_not_well_formed(bad: object) -> None:
    assert leading_items({"actions": [WAIT, bad, CLICK]}) == ([WAIT], MALFORMED_REST)


def test_leading_items_limit_and_notes() -> None:
    five = [CLICK] * 5
    assert leading_items({"actions": five}) == (five, "")
    assert leading_items({"actions": [CLICK] * 7}) == (
        five, "2 more actions were not run (at most 5 per batch).")
    assert leading_items({"actions": [CLICK] * 6}) == (
        five, "1 more action was not run (at most 5 per batch).")
    assert leading_items({"actions": [CLICK] * 3}, limit=2) == (
        [CLICK] * 2, "1 more action was not run (at most 2 per batch).")


@pytest.mark.parametrize("args", [
    {}, {"actions": []}, {"actions": "x"}, {"actions": ["bad", CLICK]}, "", "nonsense",
    '{"actions": [{"tool"'])
def test_leading_items_with_nothing_to_run_says_why(args: object) -> None:
    items, note = leading_items(args)
    assert items == [] and "non-empty list of {tool, args} objects" in note


@pytest.mark.parametrize("items", [
    [CLICK, TYPE], [CLICK] * 7, [CLICK, "bad", TYPE], [CLICK] * 6 + [None], [CLICK] * 5 + [None]])
def test_leading_items_from_dict_and_from_string(items: list) -> None:
    assert leading_items(_batch(*items)) == leading_items({"actions": items})


@pytest.mark.parametrize("cut", ['{"actions": [{"tool": "wait"}',
                                 '{"actions": [{"tool": "wait"}, {"tool": "cli',
                                 '{"actions": [{"tool": "wait"}, nope]}'])
def test_leading_items_of_cut_off_text(cut: str) -> None:
    assert leading_items(cut) == ([WAIT], MALFORMED_REST)


def test_nothing_is_missing_once_the_array_has_closed() -> None:
    assert leading_items('{"actions": [{"tool": "wait"}]') == ([WAIT], "")
