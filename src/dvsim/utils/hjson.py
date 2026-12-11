# Copyright lowRISC contributors (OpenTitan project).
# Licensed under the Apache License, Version 2.0, see LICENSE for details.
# SPDX-License-Identifier: Apache-2.0

"""Utility functions for hjson."""

import sys
from collections.abc import Mapping
from pathlib import Path

from hjson import loads

from dvsim.logging import log


def _object_from_pairs(pairs: list[tuple[str, object]]) -> dict[str, object]:
    """Build an hjson object from its key-value pairs, rejecting a repeated key.

    Hjson keeps the last value of a repeated key, so the earlier values would be
    dropped with no message.
    """
    obj: dict[str, object] = {}
    for key, value in pairs:
        if key in obj:
            name = dict(pairs).get("name")
            where = "one object" if name is None else f'the object named "{name}"'
            msg = f'Key "{key}" appears more than once in {where}.'
            raise ValueError(msg)
        obj[key] = value
    return obj


def decode_hjson(s: str) -> Mapping[str, object]:
    """Decode data as HJSON, rejecting a key repeated in one object."""
    return loads(s=s, use_decimal=True, object_pairs_hook=_object_from_pairs)


def parse_hjson(hjson_file: Path | str) -> Mapping:
    """Parse hjson and return a dict."""
    log.debug("Parsing %s", hjson_file)

    try:
        return decode_hjson(s=Path(hjson_file).read_text())

    except Exception as e:
        log.fatal(
            'Failed to parse "%s" possibly due to bad path or syntax error.\n%s',
            hjson_file,
            e,
        )
        sys.exit(1)
