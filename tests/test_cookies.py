"""Cookie parsing."""

from __future__ import annotations

from ibot.cookies import parse_cookie_header, parse_cookie_source, sessionid_from_cookies


def test_a_cookie_header_is_understood():
    header = "csrftoken=abc; sessionid=123%3Aabc%3A0%3Adef; mid=xyz"
    cookies = parse_cookie_header(header)
    names = {c["name"] for c in cookies}
    assert names == {"csrftoken", "sessionid", "mid"}
    assert sessionid_from_cookies(cookies) == "123:abc:0:def"


def test_a_value_with_an_equals_sign_survives():
    cookies = parse_cookie_header("sessionid=abc=def")
    assert cookies[0]["value"] == "abc=def"


def test_a_browser_export_is_understood():
    text = '[{"name": "sessionid", "value": "1%3A2", "domain": ".instagram.com"}]'
    cookies = parse_cookie_source(text)
    assert sessionid_from_cookies(cookies) == "1:2"
