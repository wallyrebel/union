import pytest

from rss_to_wp.source_content import outside_warning_county


@pytest.mark.parametrize(("text", "outside"), [
    ("Tornado Warning for Rankin and Simpson County in MS until 10:00am CST.", True),
    ("Tornado Warning for Madison and Yazoo Counties in MS until 1:30 a.m. CST.", True),
    ("Tornado Warning for Union and Lee counties in MS until 9pm CDT", False),
    ("Flash Flood Warning for Lee, Pontotoc, and Union Counties in Mississippi until 3:05 PM CDT.", False),
    ("Severe storms are possible across northern Mississippi on Sunday.", False),
    ("Tornado Warning for Rankin County in MS until 10am CST. New Albany crews are assisting.", False),
])
def test_mema_county_bulletins(text, outside):
    assert outside_warning_county(text, "Union") is outside
