from __future__ import annotations

import urllib.request
from typing import Any, NoReturn

import pytest


def _refuse_network(*_args: Any, **_kwargs: Any) -> NoReturn:
    raise AssertionError("tests must not reach the network")


@pytest.fixture(autouse=True)
def no_network(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(urllib.request, "urlopen", _refuse_network)
    monkeypatch.delenv("PUSHARY_API_KEY", raising=False)
