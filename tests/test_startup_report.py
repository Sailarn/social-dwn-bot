"""The startup log: what is missing, and how long the session has left."""

import pytest

from src import startup_report
from src.core.config import Config


@pytest.fixture
def expiring_in(monkeypatch):
    def apply(days):
        monkeypatch.setattr(startup_report.cookies, "days_until_expiry", lambda path: days)
    return apply


WITH_COOKIES = Config(bot_token="x", cookies_file="cookies.txt", cookie_warn_days=14)


class TestCookies:
    def test_no_file_means_nothing_to_warn_about(self):
        assert startup_report.report_cookies(Config(bot_token="x")) is None

    @pytest.mark.parametrize(("days", "warned"), [(None, None), (60, None), (14, 14), (-1, -1)])
    def test_only_a_session_close_to_expiry_is_returned(self, expiring_in, days, warned):
        expiring_in(days)
        assert startup_report.report_cookies(WITH_COOKIES) == warned


class TestAccess:
    def test_an_open_bot_without_admins_says_both(self, caplog):
        startup_report.warn_about_access(Config(bot_token="x"))
        assert "open to everyone" in caplog.text
        assert "ADMIN_USER_IDS is empty" in caplog.text

    def test_a_restricted_bot_with_an_admin_is_quiet(self, caplog):
        startup_report.warn_about_access(Config(
            bot_token="x", allowed_user_ids=frozenset({1}), admin_user_ids=frozenset({1})))
        assert caplog.text == ""


def test_the_yt_dlp_version_is_logged(caplog):
    """A stale yt-dlp is the first suspect when a site stops working."""
    with caplog.at_level("INFO"):
        startup_report.log_settings(Config(bot_token="x"))
    assert startup_report.yt_dlp.version.__version__ in caplog.text
