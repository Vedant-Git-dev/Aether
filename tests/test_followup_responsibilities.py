"""Owner attribution and lifecycle at the ingest-to-worker boundary."""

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

    def boot(*, connected=None, index=None):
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
            skills=[FollowupsSkill(connected)],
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
    ):
        classifier.classify.return_value = {
            "commitments": [{"kind": "promise", "text": evidence or text, "due": due}]
            if active
            else [],
            "noise": noise,
        }
        (mail,) = split_mail(
            {
                "data": {
                    "messages": [
                        {
                            "id": str(classifier.classify.await_count + 1),
                            "thread_id": "t",
                            "sender": sender,
                            "to": OTHER if sender == OWNER else OWNER,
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
