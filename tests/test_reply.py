"""The placeholder that becomes the answer."""

import asyncio

import pytest
from aiogram.exceptions import TelegramBadRequest, TelegramNetworkError
from aiogram.methods import EditMessageMedia
from aiogram.types import InputMediaPhoto
from fakes import FakeMessage, FakeTextReply

from src.storage.database import Database
from src.storage.pending import PendingReplies
from src.telegram import reply as reply_module
from src.telegram.reply import Reply


def run(coro):
    return asyncio.run(coro)


def bad_request(text: str) -> TelegramBadRequest:
    return TelegramBadRequest(method=EditMessageMedia(media=InputMediaPhoto(media="x")),
                              message=text)


def no_answer() -> TelegramNetworkError:
    return TelegramNetworkError(method=EditMessageMedia(media=InputMediaPhoto(media="x")),
                                message="Request timeout error")


@pytest.fixture
def pending(tmp_path):
    return PendingReplies(Database.local(tmp_path / "p.db"))


def test_waiting_text_says_where_the_link_stands():
    assert reply_module.waiting_text(None) == reply_module.LOADING_TEXT
    assert reply_module.waiting_text(0) == reply_module.NEXT_UP_TEXT
    assert reply_module.waiting_text(3) == "⏳ queued, 3 ahead"


class TestHolding:
    def test_posts_once_then_edits(self, pending):
        message = FakeMessage()
        answer = Reply(message, pending)

        async def go():
            await answer.hold("⏳ queued, 1 ahead")
            await answer.hold("⏳ loading…")

        run(go())
        assert message.placeholders == [["⏳ queued, 1 ahead", "⏳ loading…"]]

    def test_the_same_text_is_not_edited_again(self, pending):
        """Telegram refuses an edit that changes nothing."""
        message = FakeMessage()
        answer = Reply(message, pending)

        async def go():
            await answer.hold("⏳ loading…")
            await answer.hold("⏳ loading…")

        run(go())
        assert message.placeholders == [["⏳ loading…"]]

    def test_the_placeholder_is_remembered_until_answered(self, pending):
        message = FakeMessage()
        answer = Reply(message, pending)
        run(answer.hold("⏳ loading…"))
        assert pending.take_all() == [(message.chat.id, message.texts[0].message_id)]

    def test_a_placeholder_that_cannot_be_posted_is_not_fatal(self, pending):
        class Refusing(FakeMessage):
            async def reply(self, text, **kwargs):
                raise RuntimeError("Too Many Requests")

        message = Refusing()
        answer = Reply(message, pending)

        async def go():
            await answer.hold("⏳ loading…")
            await answer.video("file")

        run(go())
        assert message.videos == ["file"], "answered as an ordinary reply"
        assert pending.take_all() == []


class TestAnswering:
    def answered(self, pending, answer_with):
        message = FakeMessage()
        answer = Reply(message, pending)

        async def go():
            await answer.hold("⏳ loading…")
            await answer_with(answer)

        run(go())
        return message

    def test_a_video_replaces_the_placeholder(self, pending):
        message = self.answered(pending, lambda answer: answer.video("v", width=720))
        assert message.videos == ["v"]
        assert message.replies == [], "nothing but the video left on screen"
        assert pending.take_all() == []

    def test_a_photo_replaces_the_placeholder(self, pending):
        message = self.answered(pending, lambda answer: answer.photo("p"))
        assert message.photos == ["p"] and message.replies == []

    def test_an_error_replaces_the_placeholder(self, pending):
        message = self.answered(pending, lambda answer: answer.text("⚠️ nope"))
        assert message.placeholders == [["⏳ loading…", "⚠️ nope"]]
        assert pending.take_all() == []

    def test_an_album_is_sent_fresh_and_the_placeholder_deleted(self, pending):
        """Telegram cannot turn one message into a media group."""
        message = self.answered(pending, lambda answer: answer.album(["a", "b"]))
        assert message.albums == [["a", "b"]]
        assert message.texts[0].deleted
        assert pending.take_all() == []

    def test_without_a_placeholder_it_is_an_ordinary_reply(self, pending):
        message = FakeMessage()
        run(Reply(message, pending).video("v"))
        assert message.videos == ["v"] and message.texts == []


class TestEditFailures:
    def held(self, pending, edit_error):
        class Stubborn(FakeTextReply):
            async def edit_media(self, media, **kwargs):
                raise edit_error

        class Message(FakeMessage):
            async def reply(self, text, **kwargs):
                placeholder = Stubborn(self, text)
                self.texts.append(placeholder)
                return placeholder

        message = Message()
        answer = Reply(message, pending)
        run(answer.hold("⏳ loading…"))
        return message, answer

    def test_a_deleted_placeholder_means_replying_afresh(self, pending):
        message, answer = self.held(pending, bad_request("Bad Request: message to edit not found"))
        run(answer.video("v"))
        assert message.videos == ["v"]
        assert pending.take_all() == []

    def test_an_unfetchable_url_is_raised_and_the_placeholder_kept(self, pending):
        """The caller uploads the file instead, into the same placeholder."""
        message, answer = self.held(pending, bad_request("failed to get HTTP URL content"))
        with pytest.raises(TelegramBadRequest):
            run(answer.video("https://cdn/x.mp4"))
        assert message.videos == []
        assert len(pending.take_all()) == 1


class TestSlowTelegram:
    """No answer in time does not mean the edit was not made."""

    def held(self, pending, *outcomes):
        """Each edit takes the next outcome: an error to raise, or None to work."""
        remaining = list(outcomes)

        class Slow(FakeTextReply):
            async def edit_media(self, media, **kwargs):
                if error := remaining.pop(0):
                    raise error
                return await super().edit_media(media, **kwargs)

            async def edit_text(self, text, **kwargs):
                if error := remaining.pop(0):
                    raise error
                return await super().edit_text(text, **kwargs)

        class Message(FakeMessage):
            async def reply(self, text, **kwargs):
                placeholder = Slow(self, text)
                self.texts.append(placeholder)
                return placeholder

        message = Message()
        answer = Reply(message, pending)
        run(answer.hold("⏳ loading…"))
        return message, answer

    def test_the_edit_is_repeated_once(self, pending):
        message, answer = self.held(pending, no_answer(), None)
        run(answer.video("v"))
        assert message.videos == ["v"] and message.replies == []
        assert pending.take_all() == []

    def test_a_first_edit_that_was_made_after_all_is_not_sent_again(self, pending):
        message, answer = self.held(
            pending, no_answer(), bad_request("Bad Request: message is not modified"))
        run(answer.video("v"))
        assert message.videos == [], "no second copy as a fresh reply"
        assert pending.take_all() == []

    def test_two_silences_are_raised(self, pending):
        message, answer = self.held(pending, no_answer(), no_answer())
        with pytest.raises(TelegramNetworkError):
            run(answer.video("v"))
        assert message.videos == []

    def test_an_error_does_not_follow_media_that_arrived(self, pending):
        message, answer = self.held(
            pending, bad_request("Bad Request: there is no text in the message to edit"))
        run(answer.text("⚠️ nope"))
        assert len(message.texts) == 1, "no error posted beside the video"
        assert pending.take_all() == []

    def test_a_fresh_reply_is_never_repeated(self, pending):
        """It may have arrived: a second one would be a duplicate."""
        calls = []

        class Message(FakeMessage):
            async def reply_media_group(self, media, **kwargs):
                calls.append(media)
                raise no_answer()

        with pytest.raises(TelegramNetworkError):
            run(Reply(Message(), pending).album(["a", "b"]))
        assert len(calls) == 1


class TestClosing:
    def test_an_unanswered_placeholder_is_deleted(self, pending):
        message = FakeMessage()
        answer = Reply(message, pending)

        async def go():
            await answer.hold("⏳ loading…")
            await answer.close()

        run(go())
        assert message.texts[0].deleted
        assert pending.take_all() == []

    def test_an_answered_one_is_left_alone(self, pending):
        message = FakeMessage()
        answer = Reply(message, pending)

        async def go():
            await answer.hold("⏳ loading…")
            await answer.text("⚠️ nope")
            await answer.close()

        run(go())
        assert message.replies == ["⚠️ nope"]


class TestAfterARestart:
    class Bot:
        def __init__(self, fail_for=()):
            self.edits = []
            self.fail_for = fail_for

        async def edit_message_text(self, text, chat_id, message_id):
            if message_id in self.fail_for:
                raise bad_request("message to edit not found")
            self.edits.append((chat_id, message_id, text))

    def test_each_leftover_is_told_its_link_was_dropped(self, pending):
        pending.add(-100, 1)
        pending.add(5, 2)
        bot = self.Bot()
        assert run(reply_module.abandon_leftovers(bot, pending)) == 2
        assert sorted(bot.edits) == [(-100, 1, reply_module.RESTARTED_TEXT),
                                     (5, 2, reply_module.RESTARTED_TEXT)]
        assert pending.take_all() == [], "told once, not on every start"

    def test_one_that_cannot_be_edited_does_not_stop_the_rest(self, pending):
        pending.add(-100, 1)
        pending.add(-100, 2)
        bot = self.Bot(fail_for={1})
        run(reply_module.abandon_leftovers(bot, pending))
        assert bot.edits == [(-100, 2, reply_module.RESTARTED_TEXT)]
