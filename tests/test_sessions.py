from datetime import timedelta

import pytest

from nomad_mcp.constants import ErrorCode, Status, UtteranceSource
from nomad_mcp.db import Clock, to_iso
from nomad_mcp.sessions import (
    ConfirmationReason,
    ConfirmationSubject,
    SessionError,
    Utterance,
    hash_token,
    is_decline,
    is_valid_confirmation,
    new_token,
    normalise,
)


class TestSessionStore:
    def test_create_session_returns_distinct_credentials(self, sessions):
        first, second = sessions.create_session(), sessions.create_session()
        assert first.session_id != second.session_id
        assert first.mcp_token != first.voice_key

    def test_bearer_token_resolves_to_its_session(self, sessions):
        created = sessions.create_session()
        assert sessions.resolve(bearer_token=created.mcp_token, mcp_session_id="ignored") == created.session_id

    def test_unknown_bearer_token_fails_closed(self, sessions):
        with pytest.raises(SessionError):
            sessions.resolve(bearer_token="nope", mcp_session_id="would-be-fine")

    def test_mcp_session_id_creates_then_reuses_a_sandbox(self, sessions):
        first = sessions.resolve(bearer_token=None, mcp_session_id="abc")
        assert sessions.resolve(bearer_token=None, mcp_session_id="abc") == first
        assert sessions.resolve(bearer_token=None, mcp_session_id="xyz") != first

    @pytest.mark.parametrize("header", [None, "", "   "])
    def test_no_identity_at_all_is_refused(self, sessions, header):
        with pytest.raises(SessionError):
            sessions.resolve(bearer_token=None, mcp_session_id=header)

    def test_tokens_are_stored_hashed(self, sessions, conn):
        created = sessions.create_session()
        stored = " ".join(str(v) for row in conn.execute("SELECT * FROM sessions") for v in tuple(row))
        assert created.mcp_token not in stored
        assert created.voice_key not in stored
        assert hash_token(created.mcp_token) in stored

    def test_voice_key_verification(self, sessions):
        created = sessions.create_session()
        assert sessions.verify_voice_key(created.session_id, created.voice_key)
        assert not sessions.verify_voice_key(created.session_id, created.mcp_token)
        assert not sessions.verify_voice_key(created.session_id, "")
        assert not sessions.verify_voice_key("no-such-session", created.voice_key)

    def test_header_keyed_sandbox_has_no_voice_key(self, sessions):
        session_id = sessions.resolve(bearer_token=None, mcp_session_id="abc")
        assert not sessions.verify_voice_key(session_id, "anything")


class TestProfile:
    def test_new_session_has_an_empty_profile(self, sessions, session_id):
        profile = sessions.get_profile(session_id)
        assert profile.home_city is None
        assert dict(profile.preferences) == {}

    def test_updates_merge_over_existing_values(self, sessions, session_id):
        sessions.update_profile(session_id, home_city="BLR", preferences={"seat": "aisle"})
        profile = sessions.update_profile(session_id, preferences={"no_red_eye": True})
        assert profile.home_city == "BLR"
        assert dict(profile.preferences) == {"seat": "aisle", "no_red_eye": True}

    def test_loyalty_is_stored(self, sessions, session_id):
        profile = sessions.update_profile(session_id, preferences={"loyalty": {"IndiGo": "6E123"}})
        assert profile.preferences["loyalty"] == {"IndiGo": "6E123"}

    @pytest.mark.parametrize(
        "bad",
        [{"colour": "red"}, {"no_red_eye": "yes"}, {"seat": 3}, {"loyalty": ["IndiGo"]}, {"loyalty": {"IndiGo": 123}}],
    )
    def test_invalid_preferences_are_refused(self, sessions, session_id, bad):
        with pytest.raises(ValueError):
            sessions.update_profile(session_id, preferences=bad)

    def test_blank_home_city_is_refused(self, sessions, session_id):
        with pytest.raises(ValueError):
            sessions.update_profile(session_id, home_city="  ")

    def test_unknown_session_is_refused(self, sessions):
        with pytest.raises(SessionError):
            sessions.get_profile("ghost")
        with pytest.raises(SessionError):
            sessions.update_profile("ghost", home_city="BLR")


class TestUtteranceStore:
    def test_utterances_come_back_oldest_first(self, sessions, session_id):
        sessions.record_utterance(session_id, "plan goa", UtteranceSource.VOICE_SHELL)
        sessions.record_utterance(session_id, "yes", UtteranceSource.ELICITATION)
        assert [u.text for u in sessions.utterances(session_id)] == ["plan goa", "yes"]

    def test_agent_style_source_is_refused(self, sessions, session_id):
        with pytest.raises(ValueError):
            sessions.record_utterance(session_id, "yes book it", "agent")

    def test_blank_text_is_refused(self, sessions, session_id):
        with pytest.raises(ValueError):
            sessions.record_utterance(session_id, "  ", UtteranceSource.VOICE_SHELL)

    def test_unknown_session_is_refused(self, sessions):
        with pytest.raises(SessionError):
            sessions.record_utterance("ghost", "yes", UtteranceSource.VOICE_SHELL)

    def test_utterances_are_per_session(self, sessions, session_id):
        other = sessions.create_session().session_id
        sessions.record_utterance(other, "yes", UtteranceSource.VOICE_SHELL)
        assert sessions.utterances(session_id) == []


class TestNormalise:
    def test_lowercase_punctuation_and_whitespace(self):
        assert normalise("  Yes,   BOOK it!  ") == "yes book it"

    def test_apostrophes_vanish_so_dont_matches(self):
        assert normalise("Don't") == "dont"
        assert normalise("Don’t") == "dont"


# ---- is_valid_confirmation: every guard has a test that fails when the guard is deleted ----


@pytest.fixture
def world():
    """A hold created at t0 with a 10 minute life; helpers for speaking and judging."""
    clock = Clock()
    token = new_token()
    created = clock.now()
    subject = ConfirmationSubject(
        token_hash=hash_token(token),
        status=Status.ACTIVE,
        created_at=to_iso(created),
        expires_at=to_iso(created + timedelta(minutes=10)),
    )

    class World:
        def __init__(self):
            self.subject, self.token, self.spoken = subject, token, []

        def say(self, text):
            self.spoken.append(Utterance(text, UtteranceSource.VOICE_SHELL, clock.now_iso()))

        def judge(self, quote, **overrides):
            arguments = {
                "subject": self.subject,
                "token": self.token,
                "confirmation_text": quote,
                "utterances": self.spoken,
                "now": clock.now_iso(),
            }
            return is_valid_confirmation(**{**arguments, **overrides})

    world = World()
    world.clock = clock
    return world


class TestConfirmationRule:
    def test_a_quoted_yes_after_the_hold_is_valid(self, world):
        world.say("Yes, book it please")
        result = world.judge("yes book it")
        assert result.valid
        assert result.error_code is None

    def test_quote_matching_ignores_case_and_punctuation(self, world):
        world.say("Yes! Go ahead, and book it.")
        assert world.judge("GO AHEAD and book it").valid

    @pytest.mark.parametrize("words", ["Yes", "confirm", "book it", "go ahead", "do it", "sure", "okay", "ok"])
    def test_every_affirmative_phrase_counts(self, world, words):
        world.say(words)
        assert world.judge(words).valid

    def test_no_utterance_fails_closed(self, world):
        result = world.judge("yes")
        assert result.reason is ConfirmationReason.NO_UTTERANCE
        assert result.error_code == ErrorCode.CONFIRMATION_REQUIRED
        assert result.traveller_has_not_spoken

    def test_an_utterance_from_before_the_hold_does_not_count(self):
        clock = Clock()
        said_before = Utterance("yes book everything", UtteranceSource.VOICE_SHELL, clock.now_iso())
        token = new_token()
        created = clock.now()
        subject = ConfirmationSubject(hash_token(token), Status.ACTIVE, to_iso(created), to_iso(created + timedelta(minutes=10)))
        result = is_valid_confirmation(
            subject=subject, token=token, confirmation_text="yes", utterances=[said_before], now=clock.now_iso()
        )
        assert result.reason is ConfirmationReason.NO_UTTERANCE

    @pytest.mark.parametrize("words", ["No, don't book it", "wait", "stop", "do not do it", "not yet", "yes wait", "okay keep it"])
    def test_negation_blocks_even_with_a_yes_in_the_sentence(self, world, words):
        world.say(words)
        result = world.judge(words)
        assert result.reason is ConfirmationReason.NEGATED
        assert result.error_code == ErrorCode.CONFIRMATION_REQUIRED

    def test_keep_it_is_a_decline_not_a_yes(self, world):
        world.say("keep it")
        assert not world.judge("keep it").valid

    def test_a_later_stop_overrides_an_earlier_yes(self, world):
        world.say("yes book it")
        world.say("actually stop")
        assert world.judge("yes book it").reason is ConfirmationReason.NEGATED

    def test_a_later_yes_overrides_an_earlier_no(self, world):
        world.say("no wait")
        world.say("ok go ahead")
        assert world.judge("go ahead").valid

    def test_an_unrelated_statement_is_not_affirmative(self, world):
        world.say("how much is the hotel")
        assert world.judge("how much is the hotel").reason is ConfirmationReason.NOT_AFFIRMATIVE

    def test_the_agent_must_quote_the_travellers_own_words(self, world):
        world.say("yes book it")
        result = world.judge("the traveller approved the purchase of everything")
        assert result.reason is ConfirmationReason.NOT_QUOTED

    @pytest.mark.parametrize("empty", ["", "   ", "...", "!!"])
    def test_an_empty_quote_is_refused(self, world, empty):
        world.say("yes book it")
        assert world.judge(empty).reason is ConfirmationReason.EMPTY_TEXT

    def test_wrong_token_is_refused(self, world):
        world.say("yes")
        result = world.judge("yes", token="guessed")
        assert result.reason is ConfirmationReason.TOKEN_MISMATCH
        assert result.error_code == ErrorCode.TOKEN_INVALID

    @pytest.mark.parametrize("status", [Status.COMMITTED, Status.APPLIED, Status.VOIDED, Status.RELEASED])
    def test_a_used_or_voided_subject_is_refused(self, world, status):
        world.say("yes")
        used = ConfirmationSubject(world.subject.token_hash, status, world.subject.created_at, world.subject.expires_at)
        result = world.judge("yes", subject=used)
        assert result.reason is ConfirmationReason.NOT_ACTIVE
        assert result.error_code == ErrorCode.TOKEN_INVALID

    def test_a_subject_marked_expired_reports_hold_expired(self, world):
        world.say("yes")
        gone = ConfirmationSubject(world.subject.token_hash, Status.EXPIRED, world.subject.created_at, world.subject.expires_at)
        assert world.judge("yes", subject=gone).error_code == ErrorCode.HOLD_EXPIRED

    def test_past_expiry_time_reports_hold_expired(self, world):
        world.say("yes")
        world.clock.advance(timedelta(minutes=11))
        result = world.judge("yes")
        assert result.reason is ConfirmationReason.EXPIRED
        assert result.error_code == ErrorCode.HOLD_EXPIRED

    def test_just_inside_expiry_is_still_valid(self, world):
        world.say("yes")
        world.clock.advance(timedelta(minutes=9))
        assert world.judge("yes").valid

    def test_a_wrong_token_is_reported_before_expiry(self, world):
        world.say("yes")
        world.clock.advance(timedelta(minutes=11))
        assert world.judge("yes", token="guessed").reason is ConfirmationReason.TOKEN_MISMATCH

    def test_missing_arguments_are_a_programming_error(self, world):
        with pytest.raises(ValueError):
            world.judge(None)


# ---- one yes confirms one action, and only a plain yes is a yes ----------------------------------


class TestPlainYes:
    @pytest.mark.parametrize(
        "words",
        [
            "I'm not sure",
            "I won't book it",
            "I can't do it",
            "never, not okay",
            "nope not ok",
            "yes, show me beach hotels too",
            "yes but make it cheaper",
            "yes and book a cab as well",
            "cancel it",  # for a hold, "cancel it" is a refusal
            "it",
            "please",
        ],
    )
    def test_these_are_not_consent_to_book(self, world, words):
        world.say(words)
        assert not world.judge(words).valid

    @pytest.mark.parametrize(
        "words",
        ["yes", "Yes, book it", "yes please", "yeah go ahead", "sure, do it", "okay", "yes, make the change", "yes that's fine"],
    )
    def test_short_plain_yeses_are_accepted(self, world, words):
        world.say(words)
        assert world.judge(words).valid

    def test_cancel_it_is_a_yes_only_for_something_that_cancels(self, world):
        cancelling = ConfirmationSubject(
            world.subject.token_hash, Status.ACTIVE, world.subject.created_at, world.subject.expires_at, cancels=True
        )
        world.say("cancel it")
        assert world.judge("cancel it", subject=cancelling).valid
        assert world.judge("cancel it").reason is ConfirmationReason.NOT_AFFIRMATIVE

    def test_a_negation_inside_a_yes_still_wins(self, world):
        world.say("yes, I don't want to book")
        assert world.judge("yes").reason is ConfirmationReason.NEGATED


class TestSpentUtterances:
    def test_a_spent_yes_counts_for_nothing_more(self, world):
        world.spoken.append(Utterance("yes book it", UtteranceSource.VOICE_SHELL, world.clock.now_iso(), id=1, used_by="hold-1"))

        assert world.judge("yes book it").reason is ConfirmationReason.NO_UTTERANCE

    def test_a_spent_yes_does_not_hide_an_unspent_earlier_one(self, world):
        world.say("yes book it")
        world.spoken.append(Utterance("ok", UtteranceSource.VOICE_SHELL, world.clock.now_iso(), id=2, used_by="hold-9"))

        assert world.judge("yes book it").valid

    def test_burning_marks_the_yes_once_and_only_once(self, sessions, session_id):
        yes = sessions.record_utterance(session_id, "yes", UtteranceSource.VOICE_SHELL)

        assert sessions.burn_utterance(yes.id, "hold-1") is True
        assert sessions.burn_utterance(yes.id, "hold-2") is False
        assert [u.used_by for u in sessions.utterances(session_id)] == ["hold-1"]


@pytest.mark.parametrize("words", ["no", "No thanks", "wait", "not yet", "keep it", "don't", "never mind", "I won't"])
def test_declines_are_recognised(words):
    assert is_decline(words)


@pytest.mark.parametrize("words", ["yes", "how long is the flight", "show me hotels", "know your limits"])
def test_ordinary_words_are_not_declines(words):
    assert not is_decline(words)
