"""Known texts with counts written by hand, through the seller's real connection to a model server, cut in every way."""

import json
import os
import subprocess
import sys
import time
from pathlib import Path

import httpx
import pytest

from peercompute.backends import BackendError, OpenAIBackend
from peercompute.protocol import units

SCRIPTS = Path(__file__).parents[1] / "scripts"
sys.path.insert(0, str(SCRIPTS))
from sample_model import SampleModel, cut, samples  # noqa: E402

ODD = [f"odd:{seed}" for seed in range(8)]
WELL = ["whole", "codepoints", "graphemes", "bytes", *ODD]


def read(sample, pieces):
    with SampleModel(sample, pieces) as model:
        return list(OpenAIBackend(model.url, "m", 10).stream("q", 99, 0, 1))


def test_the_counts_by_hand():
    """If this fails, the samples are wrong, not the product."""
    for name, s in samples().items():
        text = "".join(s["clusters"])
        assert (s["code_points"], s["utf8_bytes"], s["utf16_units"], s["graphemes"]) == (
            len(list(text)), len(text.encode()), len(text.encode("utf-16-le")) // 2, len(s["clusters"])), name
        assert SampleModel(name, "whole").usage["completion_tokens"] not in (s["code_points"], s["utf8_bytes"], s["graphemes"])


def test_the_pieces_are_what_they_say():
    clusters = samples()["mixed"]["clusters"]
    assert len(cut(clusters, "codepoints")[0]) == 19 and len(cut(clusters, "graphemes")[0]) == 14
    assert cut(clusters, "odd:5") == cut(clusters, "odd:5") != cut(clusters, "odd:6")
    broken = 0
    with SampleModel("mixed", "bytes") as model, httpx.stream("POST", model.url + "/chat/completions", json={"stream": True}, trust_env=False) as said:
        for part in said.iter_raw():
            broken += part[:1] >= b"\x80" and part[:1] < b"\xc0"  # begins in the middle of a character
    assert broken > 5


@pytest.mark.parametrize("name", samples())
def test_every_way_of_cutting_gives_the_same_count(name):
    text, count = "".join(samples()[name]["clusters"]), samples()[name]["code_points"]
    for pieces in WELL:
        got = read(name, pieces)
        assert "".join(got) == text and sum(map(units, got)) == count, pieces


@pytest.mark.parametrize("name", samples())
def test_halves_of_a_character_are_put_together(name):
    """A server that cuts UTF-16 sends half an emoji in each event. No piece may hold a half: it could not be passed on."""
    got = read(name, "halves")
    assert "".join(got) == "".join(samples()[name]["clusters"]) and sum(map(units, got)) == samples()[name]["code_points"]
    assert all(piece.encode("utf-8") for piece in got)


@pytest.mark.parametrize("name", [n for n in samples() if n != "lines"])
def test_what_is_not_utf8_is_no_answer(name):
    """Each stray byte would become a replacement character of its own, and be paid as one."""
    with pytest.raises(BackendError):
        read(name, "torn")


def test_a_half_that_stays_alone_is_no_answer():
    def backend(*pieces):
        made = OpenAIBackend("http://127.0.0.1:1/v1", "m", 5)
        body = "".join('data: {"choices":[{"delta":{"content":"%s"}}]}\r\n\r\n' % p for p in pieces) + "data: [DONE]\r\n\r\n"
        made.client = httpx.Client(transport=httpx.MockTransport(lambda _: httpx.Response(200, text=body)))
        return made.stream("q", 9, 0, 0)

    assert list(backend("a", "b\\ud83d", "\\ude42c")) == ["a", "b", "🙂c"]
    for pieces in (["ab", "\\ud83d"], ["\\ude42"], ["\\ud83d", "a"], ["\\ud83d", "\\ud83d\\ude42"], ["a\\ud83db"]):
        with pytest.raises(BackendError):
            list(backend(*pieces))


def asked(record):
    try:
        return json.loads(record.read_text(encoding="utf-8"))["pieces"]
    except OSError:  # being replaced just now
        return None


def test_as_a_program(tmp_path):
    """As the rehearsal starts it. What it wrote is for this user only."""
    record = tmp_path / "private.json"
    program = subprocess.Popen([sys.executable, str(SCRIPTS / "sample_model.py"), "--port", "0", "--sample", "flags", "--pieces", "odd:3",
                                "--repeat", "2", "--record", str(record)], stdout=subprocess.PIPE, text=True, encoding="utf-8")
    try:
        assert "no model runs" in program.stdout.readline()
        url = program.stdout.readline().strip()
        got = "".join(OpenAIBackend(url, "m", 10).stream("q", 99, 0, 1))
        assert units(got) == 22 and OpenAIBackend(url, "m", 10).generate("q", 99, 0, 1).output == got
        # It writes after the answer has gone out. Ended in the middle of that, Windows does not let anybody read the file.
        stop = time.monotonic() + 10
        while not (record.exists() and not record.with_name("private.json.new").exists() and asked(record) == [len(got.encode())]):
            assert time.monotonic() < stop, "the second answer was not written down"
            time.sleep(0.05)
    finally:
        program.terminate()
        program.wait(10)
        program.stdout.close()
    said = json.loads(record.read_text(encoding="utf-8"))
    assert said["written"] == got and said["tokens_said"] == 67
    if os.name == "posix":
        assert record.stat().st_mode & 0o777 == 0o600
