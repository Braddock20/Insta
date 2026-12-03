"""The unofficial web client — Instagram's own GraphQL."""

from __future__ import annotations

import json

import pytest

from ibot.webapi import GRAPHQL_URL, INBOX_URL, WebError, WebGraphQL


PAGE = """
<html><head>
<script src="/static/a.js"></script>
<script src="/static/b.js"></script>
</head><body>
<script>__d("DTSGInitialData",[],{"token":"DTSG-TOKEN"});</script>
<script>__d("LSD",[],{"token":"LSD-TOKEN"});</script>
<script>__d("X-IG-App-ID",[],{"value":"936619743392459"});</script>
</body></html>
"""

BUNDLE = """
__d("PolarisCollabInviteAcceptMutation_instagramRelayOperation",[],(function(a,b,c,d,e,f){e.exports="18078920227752107"}),null);
__d("useIGDirectAcceptMessageRequestMutation_instagramRelayOperation",[],(function(a,b,c,d,e,f){e.exports="36571001125823973"}),null);
__d("PolarisProfilePostsQuery_instagramRelayOperation",[],(function(a,b,c,d,e,f){e.exports="9310670392322965"}),null);
"""


class _FakeWeb(WebGraphQL):
    """The web client with the network replaced by canned answers."""

    def __init__(self, graphql=None, **kwargs):
        super().__init__(
            cookies=[
                {"name": "sessionid", "value": "SESSION"},
                {"name": "csrftoken", "value": "CSRF"},
            ],
            **kwargs,
        )
        self.graphql = graphql if graphql is not None else {"data": {"ok": True}}
        self.calls = []

    def _request(self, url, data=None, headers=None, with_cookies=True):
        self.calls.append({"url": url, "data": data, "headers": headers or {}})
        if url == INBOX_URL:
            return 200, PAGE
        if url.endswith("/static/a.js"):
            return 200, BUNDLE
        if url == GRAPHQL_URL:
            return 200, json.dumps(self.graphql)
        return 404, ""


def _graphql_call(web):
    return [c for c in web.calls if c["url"] == GRAPHQL_URL][0]


def test_the_tokens_are_read_out_of_the_page():
    tokens = _FakeWeb().tokens()
    assert tokens["fb_dtsg"] == "DTSG-TOKEN"
    assert tokens["lsd"] == "LSD-TOKEN"
    assert tokens["app_id"] == "936619743392459"
    assert tokens["csrftoken"] == "CSRF"


def test_the_operation_ids_are_read_out_of_the_bundles():
    ids = _FakeWeb().doc_ids()
    assert ids["PolarisCollabInviteAcceptMutation"] == "18078920227752107"
    assert ids["useIGDirectAcceptMessageRequestMutation"] == "36571001125823973"


def test_the_collab_operations_are_found():
    found = _FakeWeb().collab_operations()
    assert "PolarisCollabInviteAcceptMutation" in found
    assert "useIGDirectAcceptMessageRequestMutation" in found
    # a plain profile query is not one of them
    assert "PolarisProfilePostsQuery" not in found


def test_the_call_sends_what_the_web_client_sends():
    web = _FakeWeb()
    web.call("PolarisCollabInviteAcceptMutation", {"media_id": "123"})
    call = _graphql_call(web)
    body = call["data"].decode()
    assert "doc_id=18078920227752107" in body
    assert "fb_dtsg=DTSG-TOKEN" in body
    assert "fb_api_req_friendly_name=PolarisCollabInviteAcceptMutation" in body
    assert "fb_api_caller_class=RelayModern" in body
    headers = call["headers"]
    assert headers["X-FB-Friendly-Name"] == "PolarisCollabInviteAcceptMutation"
    assert headers["X-FB-LSD"] == "LSD-TOKEN"
    assert headers["X-IG-App-ID"] == "936619743392459"
    assert headers["X-CSRFToken"] == "CSRF"


def test_an_unknown_operation_is_reported():
    with pytest.raises(WebError) as exc:
        _FakeWeb().call("NoSuchOperation", {})
    assert "not found" in str(exc.value)


def test_the_accept_uses_the_discovered_operation():
    ok, note = _FakeWeb().accept_collaboration("18078920227752107")
    assert ok
    assert "PolarisCollabInviteAcceptMutation" in note


def test_the_accept_reports_the_errors():
    web = _FakeWeb(graphql={"errors": [{"message": "that is not allowed"}]})
    ok, note = web.accept_collaboration("18078920227752107")
    assert not ok
    assert "that is not allowed" in note


def test_the_variables_are_filled():
    template = {"media_id": "{media_id}", "thread_id": "{thread_id}"}
    out = WebGraphQL.fill(template, {"media_id": "M", "thread_id": "T"})
    assert out == {"media_id": "M", "thread_id": "T"}


def test_the_doc_ids_are_cached(tmp_path):
    cache = tmp_path / "docids.json"
    first = _FakeWeb(cache_path=cache)
    first.doc_ids()
    assert cache.exists()

    second = _FakeWeb(cache_path=cache)
    assert (
        second.doc_ids()["PolarisCollabInviteAcceptMutation"] == "18078920227752107"
    )
    # the second one did not read the bundles again
    assert not [c for c in second.calls if c["url"].endswith("/static/a.js")]


def test_the_message_request_is_accepted():
    web = _FakeWeb()
    ok, note = web.accept_message_request("t42")
    assert ok
    assert "useIGDirectAcceptMessageRequestMutation" in note
    assert "thread_id" in _graphql_call(web)["data"].decode()


def test_the_cookies_come_from_the_session():
    class _Cookie:
        def __init__(self, name, value):
            self.name = name
            self.value = value

    class _Private:
        def __init__(self, cookies):
            self.session = type("S", (), {"cookies": cookies})()

    class _Client:
        def __init__(self, cookies):
            self.private = _Private([_Cookie(n, v) for n, v in cookies])

    web = WebGraphQL.from_client(
        _Client([("sessionid", "S"), ("csrftoken", "C")])
    )
    assert web.ready
    assert "sessionid=S" in web.cookie_header()
