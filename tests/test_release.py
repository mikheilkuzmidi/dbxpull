"""Tag validation has no Git or publication side effects."""

import pytest

from scripts.check_release import check_tag


def test_stable_tag():
    check_tag("v10.12.0", "10.12.0")


@pytest.mark.parametrize(
    "tag,version",
    [
        ("v1.2.4", "1.2.3"),
        ("1.2.3", "1.2.3"),
        ("v1.2", "1.2"),
        ("v1.2.3rc1", "1.2.3rc1"),
        ("v1.2.3+dev", "1.2.3+dev"),
        ("v01.2.3", "01.2.3"),
    ],
)
def test_invalid_or_mismatching_tags(tag, version):
    with pytest.raises(SystemExit, match="Expected stable tag"):
        check_tag(tag, version)
