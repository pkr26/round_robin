"""HTTP framing contract for the supported static prototype server.

This uses actual loopback HTTP responses and fixture bytes only.
"""

from functools import partial
from http.client import HTTPConnection
from threading import Thread

import pytest

from scripts.serve_prototype import PreviewHandler, PreviewServer


ROOT_PAGE = b"<!doctype html><title>Sample workspace</title>"
SAMPLE_PAGE = b"<!doctype html><title>Nested sample workspace</title>"
LIVE_PAGE = b"<!doctype html><title>Live workspace</title>"
DESIGN_PAGE = b"<!doctype html><title>Design workspace</title>"
STYLESHEET = b"body { color: black; }"


@pytest.fixture(scope="module")
def static_preview(tmp_path_factory):
    output = tmp_path_factory.mktemp("security-5-static-output")
    (output / "index.html").write_bytes(ROOT_PAGE)
    (output / "live.html").write_bytes(LIVE_PAGE)
    (output / "design.html").write_bytes(DESIGN_PAGE)
    (output / "sample.html").write_bytes(SAMPLE_PAGE)
    (output / "sample").mkdir()
    (output / "sample" / "index.html").write_bytes(SAMPLE_PAGE)
    (output / "assets").mkdir()
    (output / "assets" / "workspace.css").write_bytes(STYLESHEET)

    with pytest.MonkeyPatch.context() as patch:
        # HTTPServer resolves its owned loopback listener during construction.
        patch.setenv("ROUND_ROBIN_TEST_ALLOW_LOOPBACK", "1")
        server = PreviewServer(
            ("127.0.0.1", 0), partial(PreviewHandler, directory=str(output))
        )
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield server.server_address
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=5)
            assert not thread.is_alive(), "Preview server did not shut down"


def assert_framing_is_denied(headers):
    """Assert the browser contract without prescribing any unrelated CSP."""
    def policy_denies_all_frames(policy):
        for directive in policy.split(";"):
            tokens = directive.lower().split()
            if tokens and tokens[0] == "frame-ancestors":
                # Browsers use the first occurrence of a directive in a policy.
                return tokens[1:] == ["'none'"]
        return False

    csp_values = [
        value for name, value in headers if name.lower() == "content-security-policy"
    ]
    assert any(
        policy_denies_all_frames(policy)
        for value in csp_values
        for policy in value.split(",")
    ), f"Missing frame-ancestors 'none': {headers!r}"
    frame_options = [
        value.strip().lower()
        for name, value in headers
        if name.lower() == "x-frame-options"
    ]
    assert frame_options and all(value == "deny" for value in frame_options), (
        f"Expected X-Frame-Options: DENY: {headers!r}"
    )


@pytest.mark.parametrize("method", ["GET", "HEAD"])
@pytest.mark.parametrize(
    "path,get_status,head_statuses,expected_body",
    [
        ("/", 200, {200}, ROOT_PAGE),
        ("/index.html", 200, {200}, ROOT_PAGE),
        ("/?sample=1", 200, {200}, ROOT_PAGE),
        ("/sample", 301, {301}, None),
        ("/sample/", 200, {200}, SAMPLE_PAGE),
        ("/sample/index.html", 200, {200}, SAMPLE_PAGE),
        ("/sample.html", 200, {200}, SAMPLE_PAGE),
        ("/live", 200, {200, 404}, LIVE_PAGE),
        ("/live?fixture=1", 200, {200, 404}, LIVE_PAGE),
        ("/live.html", 200, {200}, LIVE_PAGE),
        ("/live/", 404, {404}, None),
        ("/design", 200, {200, 404}, DESIGN_PAGE),
        ("/design.html", 200, {200}, DESIGN_PAGE),
        ("/design/", 404, {404}, None),
        ("/assets/workspace.css", 200, {200}, STYLESHEET),
        ("/missing", 404, {404}, None),
        ("/missing.html", 404, {404}, None),
        ("/missing/", 404, {404}, None),
        ("/assets/missing.css", 404, {404}, None),
    ],
)
def test_static_responses_deny_framing(
    static_preview, method, path, get_status, head_statuses, expected_body
):
    connection = HTTPConnection(*static_preview, timeout=5)
    try:
        connection.request(method, path)
        response = connection.getresponse()
        headers = response.getheaders()
        body = response.read()
    finally:
        connection.close()

    # Alias resolution for HEAD may return the static file or an ordinary 404;
    # both responses must carry the same anti-framing contract.
    expected_statuses = {get_status} if method == "GET" else head_statuses
    assert response.status in expected_statuses
    assert_framing_is_denied(headers)
    if method == "HEAD":
        assert body == b""
    elif expected_body is not None:
        assert body == expected_body
    if response.status == 301:
        assert dict((key.lower(), value) for key, value in headers)["location"] == "/sample/"
