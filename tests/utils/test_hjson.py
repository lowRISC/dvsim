# Copyright lowRISC contributors (OpenTitan project).
# Licensed under the Apache License, Version 2.0, see LICENSE for details.
# SPDX-License-Identifier: Apache-2.0

"""Test hjson utilities."""

from pathlib import Path

import pytest
from hamcrest import assert_that, equal_to

from dvsim.utils.hjson import decode_hjson, parse_hjson


def test_repeated_top_level_key() -> None:
    """A key set twice at the top level is an error naming the key."""
    with pytest.raises(ValueError, match=r'Key "run_opts" appears more than once in one object'):
        decode_hjson('{run_opts: ["+a"], build_opts: [], run_opts: ["+b"]}')


def test_repeated_key_in_root_without_braces() -> None:
    """The check also covers a root object written without braces."""
    with pytest.raises(ValueError, match=r'Key "run_opts" appears more than once'):
        decode_hjson('run_opts: ["+a"]\nrun_opts: ["+b"]\n')


def test_repeated_key_in_named_object() -> None:
    """A key repeated in a list entry names the entry."""
    with pytest.raises(ValueError, match=r'Key "run_opts" .* the object named "smoke"'):
        decode_hjson('{tests: [{name: "smoke", run_opts: ["+a"], run_opts: ["+b"]}]}')


def test_same_key_in_different_objects() -> None:
    """The same key may appear once in each of several objects."""
    data = decode_hjson(
        '{run_opts: ["+a"], tests: [{name: "t", run_opts: ["+b"]}, {run_opts: []}]}'
    )

    assert_that(
        data,
        equal_to(
            {"run_opts": ["+a"], "tests": [{"name": "t", "run_opts": ["+b"]}, {"run_opts": []}]}
        ),
    )


def test_parse_hjson_exits_on_repeated_key(tmp_path: Path) -> None:
    """parse_hjson stops the run on a repeated key, as it does on a syntax error."""
    cfg = tmp_path / "cfg.hjson"
    cfg.write_text('{run_opts: ["+a"], run_opts: ["+b"]}')

    with pytest.raises(SystemExit):
        parse_hjson(cfg)
