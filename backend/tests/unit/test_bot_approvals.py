"""2b: согласования кнопками — «Разрешить/Запретить» из экрана и из уведомления."""

import uuid

from swarmdeck.bot.access import BotSettings, Incoming
from swarmdeck.bot.app import BotApp
from swarmdeck.bot.backend import BackendError
from swarmdeck.testing.telegram import KEY, OWNER_CHAT, OWNER_USER

A1, A2 = uuid.UUID(int=21), uuid.UUID(int=22)


def approval(approval_id=A1, revision="5", kind="patch_accept", status="pending"):
    return {
        "approval_id": str(approval_id), "revision": revision, "owner_id": str(uuid.uuid4()),
        "action_kind": kind, "target_ref": {"type": "patch", "id": str(uuid.UUID(int=99))},
        "target_revision": "1", "payload_hash": "h", "expires_at": "2026-11-09T12:00:00+00:00",
        "status": status, "consumed_by_operation_id": None, "created_at": "2026-11-09T11:45:00+00:00",
    }


class Backend:
    def __init__(self, items=None, fail=None):
        self.items = items if items is not None else [approval()]
        self.fail = fail
        self.decisions = []

    async def approvals(self, status, limit):
        return [a for a in self.items if a["status"] == status][:limit]

    async def approval_decide(self, approval_id, *, decision, revision, command_id):
        if self.fail:
            raise self.fail
        self.decisions.append((approval_id, decision, revision))
        for item in self.items:
            if item["approval_id"] == str(approval_id):
                item["status"] = "approved" if decision == "approve" else "rejected"
        return {"approval_id": str(approval_id), "status": "approved"}


def bot(backend):
    return BotApp(BotSettings(OWNER_USER, OWNER_CHAT), KEY, backend)


def buttons(reply):
    return {b.text: b.callback_data for row in reply.rows for b in row}


async def press(app, data, update_id=1):
    return await app.handle(Incoming(update_id, "callback_query", OWNER_CHAT, "private", OWNER_USER), data=data)


async def test_the_screen_shows_kind_target_and_two_buttons():
    screen = await bot(Backend()).approvals_screen(OWNER_CHAT)
    assert "Ожидают согласия" in screen.text
    assert "принять патч" in screen.text and "до 11-09 12:00" in screen.text
    labels = set(buttons(screen))
    assert any(label.startswith("✅ Разрешить") for label in labels)
    assert any(label.startswith("🚫 Запретить") for label in labels)


async def test_approve_and_reject_send_the_revision_from_the_card():
    backend = Backend(items=[approval(A1), approval(A2, revision="7", kind="deploy")])
    app = bot(backend)
    screen = await app.approvals_screen(OWNER_CHAT)
    pressed = buttons(screen)

    approved = await press(app, next(data for label, data in pressed.items() if label.startswith("✅ Разрешить") and A1.hex[-4:] in label))
    assert backend.decisions[0] == (A1, "approve", "5")
    assert "Разрешено." in approved.text

    screen = await app.approvals_screen(OWNER_CHAT)
    rejected = await press(app, next(data for label, data in buttons(screen).items() if label.startswith("🚫 Запретить") and A2.hex[-4:] in label), update_id=2)
    assert backend.decisions[1] == (A2, "reject", "7")
    assert "Отказано." in rejected.text


async def test_notification_buttons_work_without_an_active_screen():
    """Кнопки под уведомлением идут с menu=0 и не зависят от текущего экрана."""
    backend = Backend()
    app = bot(backend)
    rows = app.approval_rows(OWNER_CHAT, approval())
    pressed = {b.text: b.callback_data for row in rows for b in row}
    app.active_menu[OWNER_CHAT] = 999  # владелец давно ушёл в другое меню

    reply = await press(app, next(data for label, data in pressed.items() if label.startswith("✅ Разрешить")))
    assert backend.decisions == [(A1, "approve", "5")]
    assert "Ожидают согласия" in reply.text


async def test_a_stale_decision_refreshes_the_screen():
    backend = Backend(fail=BackendError("stale_revision", 409))
    app = bot(backend)
    screen = await app.approvals_screen(OWNER_CHAT)
    reply = await press(app, next(data for label, data in buttons(screen).items() if label.startswith("✅ Разрешить")))
    assert "Ожидают согласия" in reply.text
    assert any(label.startswith("✅ Разрешить") for label in buttons(reply))
    assert backend.decisions == []


async def test_double_press_does_not_decide_twice():
    backend = Backend()
    app = bot(backend)
    screen = await app.approvals_screen(OWNER_CHAT)
    data = next(data for label, data in buttons(screen).items() if label.startswith("✅ Разрешить"))
    await press(app, data, update_id=1)
    await press(app, data, update_id=2)
    assert len(backend.decisions) == 1  # _MUTATING: повтор того же callback_id не исполняется
