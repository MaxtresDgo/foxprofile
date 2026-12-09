import pytest

from src.core import strings
from src.services.browser import netblock


@pytest.mark.parametrize(
    "url, platform",
    [
        ("https://www.facebook.com/checkpoint", "facebook"),
        ("https://m.facebook.com/", "facebook"),
        ("http://facebook.com/", "facebook"),
        ("https://www.messenger.com/t/1", "facebook"),
        ("https://www.instagram.com/", "instagram"),
        ("https://twitter.com/home", "x"),
        ("https://x.com/", "x"),
        ("https://facebook.com.evil.test/", None),
        ("https://evilfacebook.com/", None),
        ("https://evil.test/facebook.com", None),
        ("https://static.xx.fbcdn.net/rsrc.php", None),  # what Instagram loads
        ("about:blank", None),
        ("chrome://newtab/", None),
        ("http://[::1", None),
    ],
)
def test_platform_of(url, platform):
    assert netblock.platform_of(url) == platform


def test_the_page_says_which_network_and_why():
    with strings.request_language("es"):
        page = netblock.page_html("facebook", "videoselfie")
    assert "Facebook de este perfil está en Revisión" in page
    assert "Perfiles está revisando esta cuenta" in page
    assert "data-fox-blocked" in page
    assert "width=device-width" in page  # readable on phone profiles too
