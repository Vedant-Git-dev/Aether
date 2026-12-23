"""Owner attribution and lifecycle at the ingest-to-worker boundary."""

from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock

import pytest
from fakes import FakePersonJudge

from aether.authz.audit import AuditLog
from aether.config import AppConfig
from aether.counters import DailyCounters, today
from aether.memory.commitments import Commitments
from aether.memory.control import MemoryControl
from aether.memory.crypto import Cipher, generate_key_b64
from aether.memory.enrich import Enricher
from aether.memory.entities import Entities
from aether.memory.events import EventStore
from aether.memory.indexes import MemoryIndex
from aether.memory.lexical import LexicalIndex
from aether.memory.mail import MAIL_KIND, MAIL_SOURCE, split_mail
from aether.proactive import Budget, ProactiveStore, ProactiveWorker
from aether.skills import FollowupsSkill

pytestmark = pytest.mark.integration
OWNER = "me@example.test"
OTHER = "someone@example.test"
PROMISE = "Count on me to deliver the prints."


@pytest.fixture
async def followups(db):
    cipher = Cipher.from_b64(generate_key_b64())
    audit = AuditLog(db)
    config = AppConfig()
    config.proactive.enabled = True
    config.proactive.skills = ["followups"]
    entities = Entities(db, cipher, audit, FakePersonJudge([]))
    await entities.mark_owner_address("email", OWNER)
    commitments = Commitments(db, cipher, audit)
    classifier = AsyncMock()
    store = ProactiveStore(db, cipher, audit)
    notes = []
    executor = AsyncMock()

    async def notify(note):
        notes.append(note)

    def boot(*, connected=None, index=None, waiting=None):
        events = EventStore(db, cipher, audit, config.contacts, index=index)
        events.attach_enrichment(
            entities=entities,
            commitments=commitments,
            enricher=Enricher(classifier),
            enrichment=True,
        )
        worker = ProactiveWorker(
            store=store,
            config=config,
            events=events,
            skills=[FollowupsSkill(connected, waiting=waiting)],
            budget=Budget(DailyCounters(db), config.proactive),
            notify=notify,
            executor=executor,
        )
        return events, worker

    events, _ = boot()

    async def ingest(
        text,
        *,
        sender=OWNER,
        evidence=None,
        due="",
        scope=None,
        active=True,
        noise=False,
        labels=("SENT",),
        thread="t",
        recipient=None,
        update=None,
        when=None,
        action="deliver",
    ):
        classifier.classify.return_value = {
            "commitments": [
                {"kind": "promise", "text": evidence or text, "due": due, "action": action}
            ]
            if active
            else [],
            "noise": noise,
            "promise_update": update,
        }
        (mail,) = split_mail(
            {
                "data": {
                    "messages": [
                        {
                            "id": str(classifier.classify.await_count + 1),
                            "thread_id": thread,
                            "sender": sender,
                            "to": recipient or (OTHER if sender == OWNER else OWNER),
                            "body": text,
                            "label_ids": list(labels) if labels is not None else None,
                        }
                    ]
                }
            }
        )
        result = await events.ingest(
            source=MAIL_SOURCE,
            kind=MAIL_KIND,
            payload=mail.payload,
            meta={"scope": scope} if scope else None,
            occurred_at=when,
        )
        assert result.stored
        await events.update_salience(result.event_id, 8, True)
        await events.wait_idle()
        return result.event_id

    yield ingest, boot, commitments, store, notes, classifier
    executor.assert_not_awaited()


async def test_owner_promise_without_keyword_survives_restart_once(followups):
    ingest, boot, commitments, store, notes, classifier = followups
    await ingest(PROMISE)
    assert await boot()[1].cycle() == 1
    assert await boot()[1].cycle() == 0
    assert len(notes) == 1 and PROMISE in notes[0]
    assert classifier.classify.await_count == 1
    assert (await store.list())[0].status == "done"


@pytest.mark.parametrize("sender", [OTHER, "", f"{OWNER} <{OTHER}>", f"{OWNER}, {OTHER}"])
async def test_other_people_cannot_create_owner_promises_even_if_misclassified(followups, sender):
    ingest, boot, commitments, store, notes, _ = followups
    await ingest("I'll bring the prints.", sender=sender, due="tomorrow")
    assert not await commitments.list_open()
    assert await boot()[1].cycle() == 0
    assert not notes and not await store.list()


@pytest.mark.parametrize(
    "text,kwargs",
    [
        ("I'll bring it only if the board agrees.", {"active": False}),
        ("She wrote: I'll bring it.", {"active": False}),
        ("I'll never share it.", {"active": False}),
        ("I'll bring it. That is done now.", {"active": False}),
        ("I'll bring it.", {"evidence": "I will pay for it."}),
        ("I'll bring it.", {"scope": "private"}),
        ("> I'll bring it.", {"evidence": "I'll bring it."}),
        ("Thank you.\n> I'll bring it.", {"evidence": "I'll bring it."}),
        ("I'll bring it.", {"noise": True}),
    ],
)
async def test_no_fallback_to_event_words(followups, text, kwargs):
    ingest, boot, commitments, store, notes, _ = followups
    await ingest(text, **kwargs)
    assert not await commitments.list_open()
    assert await boot()[1].cycle() == 0 and not notes


async def test_dated_owner_promise_stays_with_the_reminder_path(followups):
    ingest, boot, commitments, store, notes, _ = followups
    await ingest("I'll deliver the prints tomorrow.", due="tomorrow")
    (item,) = await commitments.list_open()
    assert item.due_at is not None
    assert await boot()[1].cycle() == 0 and not notes


@pytest.mark.parametrize("status", ["done", "cancelled"])
async def test_closed_after_claim_does_not_run_when_recovered(followups, status):
    ingest, boot, commitments, store, notes, _ = followups
    await ingest("I'll deliver the prints.")
    events, _ = boot()
    (opp,) = await FollowupsSkill().detect(None, events, None)
    task = await store.claim(
        skill=opp.skill, key=opp.key, label=opp.label, opportunity=opp.detail, day=today()
    )
    (item,) = await commitments.list_open()
    assert await commitments.resolve(item.id, status)
    await boot()[1].cycle()
    assert (await store.get(task.id)).status == "failed"
    assert not notes and not await FollowupsSkill().revalidate(opp, None, events)


async def test_legacy_unbound_reply_is_not_dispatched_on_recovery(followups):
    ingest, boot, commitments, store, notes, _ = followups
    event_id = await ingest("I'll bring it.")
    await store.claim(
        skill="followups",
        key=f"followup:{event_id}",
        label="legacy",
        opportunity={
            "event_id": event_id,
            "promise": "I'll bring it.",
            "address": OTHER,
            "source": "gmail",
        },
        day=today(),
    )
    await boot()[1].cycle()
    assert not notes


async def test_available_source_checked_at_detection_and_before_delivery(followups):
    ingest, boot, _, store, notes, _ = followups
    await ingest(PROMISE)
    live = []
    _, worker = boot(connected=lambda: live)
    assert await worker.cycle() == 0
    live.append(MAIL_SOURCE)
    finish = store.finish

    async def disconnect(*args, **kwargs):
        await finish(*args, **kwargs)
        live.clear()

    store.finish = disconnect
    assert await worker.cycle() == 1
    assert not notes


async def test_quiet_time_does_not_queue_a_stale_copy(followups):
    ingest, boot, commitments, store, notes, _ = followups
    await ingest(PROMISE)
    _, worker = boot()
    worker._config.agent.quiet_hours = "00:00-00:00"
    assert await worker.cycle() == 0
    assert not await store.list()
    (item,) = await commitments.list_open()
    await commitments.resolve(item.id)
    worker._config.agent.quiet_hours = None
    assert await worker.cycle() == 0 and not notes


async def test_independent_promises_and_duplicate_extractions(followups):
    ingest, boot, commitments, store, notes, classifier = followups
    other = "The inventory review is my responsibility."
    classifier.classify.side_effect = [
        {"commitments": [{"kind": "promise", "text": text} for text in (PROMISE, PROMISE, other)]}
    ]
    await ingest(f"{PROMISE} {other}")
    assert len(await commitments.list_open()) == 2
    assert await boot()[1].cycle() == 2
    assert len(notes) == 2 and all(any(text in note for note in notes) for text in (PROMISE, other))
    assert await boot()[1].cycle() == 0


async def test_quiet_then_active_reconsiders_a_live_promise(followups):
    ingest, boot, _, _, notes, _ = followups
    await ingest(PROMISE)
    _, worker = boot()
    worker._config.agent.quiet_hours = "00:00-00:00"
    assert await worker.cycle() == 0
    worker._config.agent.quiet_hours = None
    assert await worker.cycle() == 1 and len(notes) == 1


async def test_owner_lookup_failure_does_not_drop_other_extractions(followups, monkeypatch):
    ingest, boot, commitments, _, notes, classifier = followups
    classifier.classify.side_effect = [
        {
            "commitments": [
                {"kind": "promise", "text": PROMISE},
                {"kind": "request", "text": "Please return the book."},
            ]
        }
    ]
    monkeypatch.setattr(
        Entities, "is_owner_address", AsyncMock(side_effect=RuntimeError("temporarily unavailable"))
    )
    await ingest(PROMISE + " Please return the book.")
    (item,) = await commitments.list_open()
    assert item.kind == "request" and item.text == "Please return the book."
    assert await boot()[1].cycle() == 0 and not notes


@pytest.mark.parametrize("labels", [["INBOX", "UNREAD"], ["DRAFT"], ["SENT", "DRAFT"], [], None])
async def test_owner_header_alone_cannot_override_mail_direction(followups, labels):
    ingest, boot, commitments, _, notes, _ = followups
    await ingest(PROMISE, labels=labels)
    assert not await commitments.list_open()
    assert await boot()[1].cycle() == 0 and not notes


async def test_forget_before_delivery_suppresses_the_note_and_future_retries(
    db, followups, monkeypatch
):
    ingest, boot, commitments, store, notes, _ = followups
    await ingest(PROMISE, labels=["SENT"])
    (item,) = await commitments.list_open()
    events, worker = boot()
    control = MemoryControl(
        pool=db,
        cipher=events._cipher,
        audit=events._audit,
        events=events,
        index=MemoryIndex(),
        lexical=LexicalIndex(),
        commitments=commitments,
    )
    finish = store.finish

    async def forget(*args, **kwargs):
        await finish(*args, **kwargs)
        assert (await control.forget_commitment(item.id)).found

    monkeypatch.setattr(store, "finish", forget)
    assert await worker.cycle() == 1
    assert not await commitments.list_open()
    assert await boot()[1].cycle() == 0 and not notes


async def test_duplicate_reading_with_and_without_a_date_never_prompts_twice(followups):
    ingest, boot, commitments, _, notes, classifier = followups
    classifier.classify.side_effect = [
        {
            "commitments": [
                {"kind": "promise", "text": PROMISE, "due": due} for due in ("", "tomorrow")
            ]
        }
    ]
    await ingest(PROMISE + " The deadline is tomorrow.")
    (item,) = await commitments.list_open()
    assert item.due_at
    assert await boot()[1].cycle() == 0 and not notes


@pytest.mark.parametrize(
    "body",
    [
        "She wrote: ‘I’ll send the files.’",
        'The note said "After lunch I’ll send the files."',
        "I copied this: 'I’ll send the files.'",
        "A colleague added «I’ll send the files.»",
    ],
)
async def test_misclassified_inline_quotation_is_not_a_personal_promise(followups, body):
    ingest, boot, commitments, _, notes, _ = followups
    await ingest(body, evidence="I’ll send the files")
    assert not await commitments.list_open()
    assert await boot()[1].cycle() == 0 and not notes


async def test_unquoted_promise_after_a_quotation_stays_eligible(followups):
    ingest, boot, _, _, notes, _ = followups
    await ingest("They said “We’ll wait.” I’ll send the files.", evidence="I’ll send the files")
    assert await boot()[1].cycle() == 1
    assert len(notes) == 1 and "I’ll send the files" in notes[0]


async def test_recent_promise_in_production_index_is_bound_to_its_event(followups):
    _, boot, commitments, _, notes, classifier = followups
    events, worker = boot(index=MemoryIndex(), connected=lambda: [MAIL_SOURCE])
    classifier.classify.return_value = {"commitments": [{"kind": "promise", "text": PROMISE}]}
    (mail,) = split_mail(
        {
            "data": {
                "messages": [
                    {
                        "id": "native",
                        "sender": OWNER,
                        "to": OTHER,
                        "body": PROMISE,
                        "label_ids": ["SENT"],
                    }
                ]
            }
        }
    )
    result = await events.ingest(
        source=MAIL_SOURCE, kind=MAIL_KIND, payload=mail.payload, meta={"promise_ids": [12345]}
    )
    await events.update_salience(result.event_id, 8, True)
    await events.wait_idle()
    (item,) = await commitments.list_open()
    (event,) = await events.recent_memorable()
    assert event.meta["promise_ids"] == [item.id]
    assert await worker.cycle() == 1 and len(notes) == 1
    assert await worker.cycle() == 0


@pytest.mark.parametrize("due", ["", "tomorrow"])
async def test_owner_completion_stops_future_notices_and_keeps_the_source(db, followups, due):
    from test_api_routes import _app, _client

    from aether.proactive.path import ProactivePath

    ingest, boot, commitments, _, notes, _ = followups
    event_id = await ingest(PROMISE, due=due)
    (item,) = await commitments.list_open()
    events, worker = boot()
    control = MemoryControl(
        pool=db,
        cipher=events._cipher,
        audit=events._audit,
        events=events,
        index=MemoryIndex(),
        lexical=LexicalIndex(),
        commitments=commitments,
    )
    path = ProactivePath(config=worker._config, commitments=commitments)
    if due:
        assert await path.tick(item.due_at)
    else:
        assert await FollowupsSkill().detect(None, events, None)
    url = f"/api/memory/commitments/{item.id}/complete"
    auth = {"x-aether-token": "secret"}
    async with _client(_app(None, memory_control=control)) as client:
        assert (await client.post(url)).status_code == 401
        assert (await commitments.get(item.id)).status == "open"
        response = await client.post(url, headers=auth)
        assert response.status_code == 200 and response.json()["completed"]
        assert response.headers["cache-control"] == "no-store"
        assert (await client.post(url, headers=auth)).status_code == 409
        assert not (await client.get("/api/memory/claims", headers=auth)).json()["claims"]
    assert (await commitments.get(item.id)).status == "done"
    assert (await events.get(event_id)).payload["body"] == PROMISE
    assert not await path.tick(item.due_at)
    assert await boot()[1].cycle() == 0 and not notes


async def test_stale_completion_cannot_overwrite_cancellation(followups):
    ingest, _, commitments, _, _, _ = followups
    await ingest(PROMISE)
    (item,) = await commitments.list_open()
    assert await commitments.resolve(item.id, "cancelled")
    assert not await commitments.resolve(item.id)
    assert (await commitments.get(item.id)).status == "cancelled"


async def test_promise_closed_during_notification_reservation_is_not_sent(followups, monkeypatch):
    ingest, boot, commitments, _, notes, _ = followups
    await ingest(PROMISE)
    (item,) = await commitments.list_open()
    _, worker = boot()
    reserve = worker._budget.reserve_notice

    async def close(day):
        reserved = await reserve(day)
        assert await commitments.resolve(item.id)
        return reserved

    monkeypatch.setattr(worker._budget, "reserve_notice", close)
    assert await worker.cycle() == 1
    assert not notes


async def test_casing_variation_keeps_original_words_and_one_deadline(followups):
    ingest, boot, commitments, _, notes, classifier = followups
    classifier.classify.side_effect = [
        {
            "commitments": [
                {"kind": "promise", "text": "deliver the prints"},
                {"kind": "promise", "text": "Deliver the prints", "due": "tomorrow"},
            ]
        }
    ]
    await ingest("I will deliver the prints tomorrow.")
    (item,) = await commitments.list_open()
    assert item.text == "deliver the prints" and item.due_at is not None
    assert await boot()[1].cycle() == 0 and not notes


@pytest.mark.parametrize(
    "body, evidence",
    [
        ("I will unpack the order.", "pack the order"),
        ("I will collect the artwork.", "collect the art"),
        ("They said: ‘deliver the prints’", "Deliver the prints"),
    ],
)
async def test_substrings_inside_words_or_quotations_are_not_evidence(followups, body, evidence):
    ingest, boot, commitments, _, notes, _ = followups
    await ingest(body, evidence=evidence)
    assert not await commitments.list_open()
    assert await boot()[1].cycle() == 0 and not notes


async def test_rule_misread_as_a_promise_does_not_hide_an_independent_task(followups):
    ingest, boot, commitments, _, notes, classifier = followups
    rule = "I always keep the originals in the archive."
    classifier.classify.side_effect = [
        {
            "commitments": [
                {"kind": "promise", "text": "Keep the originals in the archive"},
                {"kind": "promise", "text": PROMISE},
            ],
            "facts": [{"type": "rule", "subject": "user", "key": "policy", "value": rule}],
        }
    ]
    await ingest(f"{rule} {PROMISE}")
    (item,) = await commitments.list_open()
    assert item.text == PROMISE
    assert await boot()[1].cycle() == 1
    assert len(notes) == 1 and PROMISE in notes[0]


def _update(text, topic="the prints", action="deliver"):
    return {"evidence": text, "subject": topic, "action": action}


def _panel(events, commitments):
    return MemoryControl(
        pool=events._pool,
        cipher=events._cipher,
        audit=events._audit,
        events=events,
        index=events._index or MemoryIndex(),
        lexical=LexicalIndex(),
        commitments=commitments,
    )


@pytest.mark.parametrize(
    "text",
    [
        "I have delivered the prints.",
        "I cancelled delivery of the prints.",
        "Pia has taken over delivering the prints for me.",
    ],
)
async def test_later_owner_update_defers_only_optional_suggestion_until_review(followups, text):
    ingest, boot, commitments, store, notes, classifier = followups
    await ingest(PROMISE)
    later = await ingest(text, active=False, update=_update(text))
    events, worker = boot()
    assert await worker.cycle() == 0
    assert not notes and not await store.list()
    (item,) = await commitments.list_open()
    panel = _panel(events, commitments)
    (claim,) = await panel.claims()
    assert claim["update"] == {"id": later, "plain": text}
    assert classifier.classify.await_count == 2
    assert PROMISE not in classifier.classify.await_args.args[0]
    assert (await panel.forget_event(later)).found
    assert "update" not in (await panel.claims())[0]
    assert await boot()[1].cycle() == 1
    assert len(notes) == 1 and PROMISE in notes[0]
    assert await panel.complete_commitment(item.id)
    assert not await panel.claims()


@pytest.mark.parametrize(
    "change",
    [
        {"sender": OTHER},
        {"thread": "another"},
        {"thread": ""},
        {"recipient": "elsewhere@example.test"},
        {"labels": ["DRAFT"]},
        {"scope": "private"},
        {"noise": True},
        {"text": "> I delivered the prints."},
        {"text": "Someone said “I delivered the prints.”"},
        {"text": "I delivered the scans."},
        {"update": {"subject": "prints"}},
        {"update": _update("I delivered the prints.", "print")},
        {"update": _update("I delivered the prints.", "the scans")},
        {
            "text": "I delivered the scans.",
            "update": _update("I delivered the scans.", "the scans"),
        },
    ],
)
async def test_unrelated_or_unverifiable_update_cannot_hide_open_work(followups, change):
    ingest, boot, commitments, _, notes, _ = followups
    await ingest(PROMISE)
    text = "I delivered the prints."
    await ingest(**({"text": text, "active": False, "update": _update(text)} | change))
    events, worker = boot()
    assert "update" not in (await _panel(events, commitments).claims())[0]
    assert await worker.cycle() == 1 and len(notes) == 1


async def test_update_between_claim_and_notice_stops_stale_delivery(followups, monkeypatch):
    ingest, boot, commitments, _, notes, _ = followups
    await ingest(PROMISE)
    _, worker = boot()
    reserve = worker._budget.reserve_notice

    async def finish(day):
        result = await reserve(day)
        text = "I delivered the prints."
        await ingest(text, active=False, update=_update(text))
        return result

    monkeypatch.setattr(worker._budget, "reserve_notice", finish)
    assert await worker.cycle() == 1
    assert not notes and len(await commitments.list_open()) == 1


async def test_only_owner_can_reject_current_update_and_rejection_survives_restart(followups):
    from test_api_routes import _app, _client

    ingest, boot, commitments, _, notes, _ = followups
    await ingest(PROMISE)
    text = "I delivered the prints."
    later = await ingest(text, active=False, update=_update(text))
    (item,) = await commitments.list_open()
    events, _ = boot(index=MemoryIndex())
    await events._index.rebuild(events._pool, events._cipher)
    control = _panel(events, commitments)
    url = f"/api/memory/commitments/{item.id}/keep/"
    auth = {"x-aether-token": "secret"}
    async with _client(_app(None, memory_control=control)) as client:
        assert (await client.post(url + str(later))).status_code == 401
        assert (await client.post(url + "0", headers=auth)).status_code == 400
        assert (await client.post(url + str(later + 1), headers=auth)).status_code == 409
        claims = await client.get("/api/memory/claims", headers=auth)
        assert claims.json()["claims"][0]["update"] == {"id": later, "plain": text}
        assert (await client.post(url + str(later), headers=auth)).json() == {"kept": True}
        assert (await client.post(url + str(later), headers=auth)).status_code == 409
        assert "update" not in (await control.claims())[0]
    assert (await events.get(later)).payload["body"] == text
    assert await boot()[1].cycle() == 1 and len(notes) == 1


async def test_ambiguous_update_does_not_select_between_similar_promises(followups):
    ingest, boot, commitments, _, notes, _ = followups
    await ingest(PROMISE)
    await ingest("I will frame the prints.")
    text = "I delivered the prints."
    await ingest(text, active=False, update=_update(text))
    events, worker = boot()
    assert all("update" not in row for row in await _panel(events, commitments).claims())
    assert await worker.cycle() == 2 and len(notes) == 2


@pytest.mark.parametrize("delta", [-1, 0, 1])
async def test_message_order_not_poll_order_and_no_guess_at_equal_times(followups, delta):
    ingest, boot, commitments, _, _, _ = followups
    now = datetime.now(UTC)
    text = "I delivered the prints."
    await ingest(text, active=False, update=_update(text), when=now + timedelta(minutes=delta))
    await ingest(PROMISE, when=now)
    events, worker = boot()
    assert ("update" in (await _panel(events, commitments).claims())[0]) == (delta > 0)
    assert await worker.cycle() == int(delta <= 0)


async def test_newer_owner_correction_invalidates_pending_update(followups):
    ingest, boot, commitments, _, notes, _ = followups
    await ingest(PROMISE)
    text = "I delivered the prints."
    later = await ingest(text, active=False, update=_update(text))
    (item,) = await commitments.list_open()
    events, worker = boot()
    panel = _panel(events, commitments)
    assert "update" in (await panel.claims())[0]
    await ingest("Correction: those were the wrong ones.", active=False)
    assert not await panel.keep_commitment(item.id, later)
    assert "update" not in (await panel.claims())[0]
    assert await worker.cycle() == 1 and len(notes) == 1


async def test_inferred_update_never_silences_a_dated_reminder(followups):
    from aether.proactive.path import ProactivePath

    ingest, boot, commitments, _, _, _ = followups
    await ingest(PROMISE + " Tomorrow.", due="tomorrow")
    text = "I delivered the prints."
    await ingest(text, active=False, update=_update(text))
    events, worker = boot()
    (item,) = await commitments.list_open()
    assert "update" not in (await _panel(events, commitments).claims())[0]
    path = ProactivePath(config=worker._config, commitments=commitments)
    assert await path.tick(item.due_at)


@pytest.mark.parametrize(
    "first,second", [("ship", "pack"), (None, "ship"), ("ship", ""), ("ship", 42)]
)
async def test_shared_subject_without_matching_action_never_hides_work(followups, first, second):
    ingest, boot, commitments, _, notes, _ = followups
    await ingest("I will ship the parcel.", action=first)
    text = "I packed the parcel."
    await ingest(text, active=False, update=_update(text, "the parcel", second))
    events, worker = boot()
    assert "update" not in (await _panel(events, commitments).claims())[0]
    assert await worker.cycle() == 1 and len(notes) == 1


async def test_waiting_notice_is_once_per_local_day_across_restarts(followups):
    _, boot, _, store, notes, _ = followups
    waiting = AsyncMock(return_value=("2026-12-23", 10))
    assert await boot(waiting=waiting)[1].cycle() == 1
    waiting.return_value = ("2026-12-23", 11)
    assert await boot(waiting=waiting)[1].cycle() == 0
    assert len(notes) == 1 and "Open Tasks" in notes[0]
    assert len(await store.list()) == 1
