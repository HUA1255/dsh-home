"""保留托管和客户端共用的平台匹配样例。"""

import json
from pathlib import Path

import pytest

from home_service import links

FIXTURE = json.loads((Path(__file__).parent / "fixtures/link_platforms.json").read_text(encoding="utf-8"))


def test_platforms_match_the_shared_list():
    assert links.public() == {"platforms": FIXTURE["platforms"]}


@pytest.mark.parametrize("url, key", FIXTURE["samples"])
def test_shared_samples_match(url, key):
    platform = links.match(url)
    assert (platform.key if platform else None) == key
