import pytest

from forge.integrations.contract import IntegrationFailure
from forge.integrations.endpoints import check_endpoint


def public(host, port):
    return ["140.82.112.3"]


@pytest.mark.parametrize(
    "url",
    ["http://example.com", "https://user:pw@example.com", "ftp://example.com", "https://", "https://10.0.0.1/x",
     "https://169.254.169.254/latest", "https://[::1]/", "http://localhost:1", "https://[::ffff:127.0.0.1]/",
     "https://0.0.0.0/", "https://example.com:99999/", "file:///c:/x"],
)  # fmt: skip
def test_refused(url):
    with pytest.raises(IntegrationFailure):
        check_endpoint(url, resolve=public)


def test_a_public_name_that_points_inside_is_refused():
    with pytest.raises(IntegrationFailure, match="private"):
        check_endpoint("https://innocent.example", resolve=lambda h, p: ["140.82.112.3", "192.168.1.4"])


def test_allowed():
    assert check_endpoint("https://api.github.com/x", resolve=public)
    assert check_endpoint("http://127.0.0.1:8000/mcp", allow_local=True)
