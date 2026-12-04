"""
Joining a live class inside the LMS.

The call page (/call/<kind>/<id> in the frontend) does three things, and each is one function
here:

  open_session  "Let me in." The same rules as the join buttons decide - the class room's
                timetable windows, a session's clock, a tuition class's student and teacher
                - and only then is the person put on the ACS room's list with their role and
                handed a calling token. A bookmarked link is therefore no way round a rule.
  connected     "I am in." Logged as the join (so the office's board and the attendance view
                reflect who was really in the call), and, for the teacher of a session set to
                record, the recording starts.
  left          "I have left." Logged as the leave; the teacher's recording stops.

Three kinds of thing can be joined, matching the links stored on them:

  class     a school class's standing room      (class_rooms.room_link)
  meeting   a scheduled session with its own room (live_meetings.meeting_link)
  tuition   a one-to-one tuition class          (tuition_sessions.meeting_link)
  exam      a live-invigilated exam             (exams with `live_invigilation`)
"""

import logging
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

from fastapi import HTTPException

from app.core import acs
from app.core.config import settings
from app.core.enums import UserRole
from app.core.firebase import firestore_meetings, firestore_tuition_sessions, firestore_users
from app.services import class_rooms, live_classes
from app.services import recordings

logger = logging.getLogger("calls")

HOST_ROLES = (UserRole.ADMIN, UserRole.TEACHER, UserRole.CLASS_TEACHER)


@dataclass
class CallTarget:
    """One joinable thing, resolved and cleared for one person."""
    kind: str
    entity_id: str
    title: str
    subtitle: str | None
    room_id: str
    is_host: bool
    # Set when this person's connecting should start a recording, and what to file it under.
    records: bool = False
    class_id: int | None = None
    meeting_id: int | None = None
    # What a recording of this call is filed under in the class library.
    subject_id: int | None = None
    # When a recording this person starts belongs to a period that is over (class rooms only).
    records_until: datetime | None = None
    ends_at: datetime | None = None
    extra: dict = field(default_factory=dict)


def _utc_naive(moment: datetime | None) -> datetime | None:
    if moment is None:
        return None
    return moment.astimezone(timezone.utc).replace(tzinfo=None) if moment.tzinfo else moment


def _parse(value) -> datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    return _utc_naive(parsed)


def _require_enabled() -> None:
    if not acs.is_enabled():
        raise HTTPException(
            status_code=503,
            detail="Live classes are not set up on this server. "
                   + " ".join(acs.configuration_problems()),
        )


def _room_for(collection, document: dict, valid_until: datetime | None) -> str:
    """
    The ACS room of a session or tuition class, made on first need and extended while it is
    still wanted. Stored as `acs_room_id` / `acs_room_valid_until` on the document.
    """
    room_id = document.get("acs_room_id")
    until = _parse(document.get("acs_room_valid_until"))
    wanted_until = max(
        _utc_naive(valid_until) or datetime.utcnow(),
        datetime.utcnow() + timedelta(hours=6),
    )
    if room_id and until and until >= wanted_until:
        return room_id
    if room_id:
        try:
            new_until = acs.extend_room(room_id, wanted_until + timedelta(days=1))
            collection.add_document(str(document["id"]), {"acs_room_valid_until": _utc_naive(new_until).isoformat()})
            return room_id
        except acs.AcsError as exc:
            logger.info("Room %s could not be extended (%s); making a new one.", room_id, exc)
    room = acs.create_room(wanted_until + timedelta(days=1))
    collection.add_document(str(document["id"]), {
        "acs_room_id": room["room_id"],
        "acs_room_valid_until": _utc_naive(room["valid_until"]).isoformat(),
    })
    document["acs_room_id"] = room["room_id"]
    return room["room_id"]


# ---------------------------------------------------------------------------------------
# Resolving and clearing each kind
# ---------------------------------------------------------------------------------------

# A teacher who stays in the room through a break into their own next period keeps one
# recording; the timetable's breaks are 15 and 45 minutes.
RECORDING_BRIDGE_MINUTES = 60


def recording_period_end(periods: list[dict], current: dict | None, user_id: int) -> datetime | None:
    """
    When a recording a teacher starts in their current period should end: that period's end,
    carried on through their own periods that follow it in this class (a break of up to
    RECORDING_BRIDGE_MINUTES between them included), and stopped by the first period that
    is someone else's. None without a current period of theirs.
    """
    if current is None:
        return None
    bridge = timedelta(minutes=RECORDING_BRIDGE_MINUTES)
    until = current["ends_at"]
    while True:
        following = [p for p in periods if p["starts_at"] >= until]
        if not following:
            return until
        starts = min(p["starts_at"] for p in following)
        if starts - until > bridge:
            return until
        # Two subjects can share a slot (a split period): theirs among them counts.
        mine = [
            p for p in following
            if p["starts_at"] == starts and (p.get("entry") or {}).get("teacher_id") == user_id
        ]
        if not mine:
            return until
        until = max(p["ends_at"] for p in mine)


def _class_target(class_id, user) -> CallTarget:
    class_room = class_rooms.require_class(class_id)
    class_rooms.assert_may_see(class_room, user)
    access = class_rooms.access_for(class_room, user)

    if not access["has_room"]:
        if access["is_host"] and access["class_room_mode"]:
            class_room, error = class_rooms.ensure_room(class_room, actor_id=user.id, actor_email=user.email)
            if not class_rooms.has_room(class_room):
                raise HTTPException(status_code=502, detail=error or "The class room could not be created.")
            access = class_rooms.access_for(class_room, user)
        else:
            raise HTTPException(status_code=409, detail=access["join_blocked_reason"])

    if class_room.get("room_provider") != class_rooms.PROVIDER_ACS:
        raise HTTPException(
            status_code=409,
            detail="This class meets at an outside link, not in the LMS. Use the class's join button.",
        )
    if not access["may_join"]:
        raise HTTPException(status_code=409, detail=access["join_blocked_reason"])

    try:
        class_room, room_id = class_rooms.ensure_acs_room(class_room)
    except acs.AcsError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc

    current = access.get("my_current_period") or access.get("current_period")
    subject = ((current or {}).get("entry") or {}).get("subject") or {}

    # A teacher's own period is recorded against their session for it, when there is one:
    # that is where students look for the video. Admins looking in are never recorded.
    meeting_id = None
    is_teacher = user.role in (UserRole.TEACHER, UserRole.CLASS_TEACHER)
    if is_teacher:
        for candidate in access.get("live_meeting_ids") or []:
            meeting = firestore_meetings.get_document(str(candidate)) or {}
            if int(meeting.get("teacher_id") or -1) == int(user.id):
                meeting_id = int(candidate)
                break
    records = bool(
        is_teacher and settings.ENABLE_AUTO_RECORDING and class_room.get("room_auto_record") is not False
        and (meeting_id is not None or access.get("my_current_period") is not None)
    )

    return CallTarget(
        kind=acs.KIND_CLASS,
        entity_id=str(class_room["id"]),
        title=access["class_name"],
        subtitle=subject.get("name"),
        room_id=room_id,
        is_host=bool(access["is_host"]),
        records=records,
        class_id=int(class_room["id"]),
        meeting_id=meeting_id,
        subject_id=((current or {}).get("entry") or {}).get("subject_id"),
        records_until=recording_period_end(
            access.get("periods_today") or [], access.get("my_current_period"), int(user.id),
        ),
        ends_at=access.get("window_closes_at"),
        extra={"class_room": class_room, "access": access},
    )


def _meeting_target(meeting_id, user) -> CallTarget:
    meeting = live_classes.require_meeting(meeting_id)
    live_classes.assert_may_see(meeting, user)
    if meeting.get("uses_class_room") and meeting.get("class_id") is not None:
        # A period in the class's shared room is joined through the room.
        return _class_target(meeting["class_id"], user)
    if not acs.is_call_link(meeting.get("meeting_link")):
        raise HTTPException(
            status_code=409,
            detail="This session meets at an outside link, not in the LMS. Use its join button.",
        )
    timing = live_classes.assert_may_join(meeting, user)

    ends = _parse(timing.get("scheduled_end_at")) or (
        (_parse(meeting.get("scheduled_time")) or datetime.utcnow())
        + timedelta(minutes=int(meeting.get("duration_minutes") or 60))
    )
    try:
        room_id = _room_for(firestore_meetings, meeting, ends)
    except acs.AcsError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc

    is_host = user.role in HOST_ROLES
    is_teacher = int(meeting.get("teacher_id") or -1) == int(user.id)
    subject = None
    if meeting.get("subject_id") is not None:
        from app.core.firebase import firestore_subjects

        subject = (firestore_subjects.get_document(str(meeting["subject_id"])) or {}).get("name")

    return CallTarget(
        kind=acs.KIND_MEETING,
        entity_id=str(meeting["id"]),
        title=meeting.get("title") or "Live class",
        subtitle=subject,
        room_id=room_id,
        is_host=is_host,
        records=bool(is_teacher and settings.ENABLE_AUTO_RECORDING and meeting.get("auto_record")),
        class_id=meeting.get("class_id"),
        meeting_id=int(meeting["id"]),
        subject_id=meeting.get("subject_id"),
        ends_at=ends,
        extra={"meeting": meeting},
    )


def _tuition_target(session_id, user) -> CallTarget:
    from app.services.tuition import sessions as session_service
    from app.services.tuition.common import assert_tuition_access

    session = session_service.require_session(session_id)
    if user.role != UserRole.ADMIN:
        assert_tuition_access(user)
    session_service.assert_may_view(session, user)
    session_service._assert_open(session)
    session_service.assert_student_may_enter(session, user)
    if not acs.is_call_link(session.get("meeting_link")):
        raise HTTPException(
            status_code=409,
            detail="This class meets at an outside link, not in the LMS. Use its join button.",
        )

    ends = _parse(session.get("effective_end_at")) or _parse(session.get("scheduled_end_at"))
    try:
        room_id = _room_for(firestore_tuition_sessions, session, ends)
    except acs.AcsError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc

    from app.core.firebase import firestore_subjects

    subject = (firestore_subjects.get_document(str(session.get("subject_id"))) or {}).get("name")
    is_teacher = int(session.get("teacher_id") or -1) == int(user.id)
    return CallTarget(
        kind=acs.KIND_TUITION,
        entity_id=str(session["id"]),
        title=session.get("title") or subject or "Tuition class",
        subtitle=subject,
        room_id=room_id,
        is_host=is_teacher or user.role == UserRole.ADMIN,
        ends_at=ends,
        extra={"session": session, "is_teacher": is_teacher},
    )


# How early the exam room opens before the exam does, so students can settle and switch their
# cameras on, and how early the teacher may come in to open it.
EXAM_ROOM_LEAD_MINUTES = 15
EXAM_HOST_LEAD_MINUTES = 30


def _exam_target(exam_id, user) -> CallTarget:
    """
    A live-invigilated exam's room.

    Students sit the paper inside the call with their camera on; the exam's teacher (or the
    class teacher, or an admin) watches. Students may come in from shortly before the exam
    opens until their own time to hand in has passed; the teacher a little earlier. Never
    recorded from here: a recording would be filed in the class library, which is no place
    for an exam.
    """
    from app.core.firebase import assert_owner, firestore_exams, firestore_subjects
    from app.services import exams as exam_service

    exam = exam_service.require_exam(int(exam_id))
    if not exam.get("live_invigilation"):
        raise HTTPException(status_code=404, detail="This exam is not sat in a live room.")

    now = datetime.now(timezone.utc)
    starts = exam_service.to_utc(exam.get("starts_at"))
    is_host = user.role in HOST_ROLES
    if is_host:
        assert_owner(exam, user, "exams")
        # Open until the last student's own deadline, so extra time is never cut short.
        closes = max(
            [exam_service.deadlines_for(exam, None)["closes_at"]]
            + [
                exam_service.deadlines_for(exam, int(sid))["closes_at"]
                for sid in (exam.get("time_concessions") or {})
            ]
        )
        if starts and now < starts - timedelta(minutes=EXAM_HOST_LEAD_MINUTES):
            raise HTTPException(
                status_code=409,
                detail=f"The exam room opens {EXAM_HOST_LEAD_MINUTES} minutes before the exam.",
            )
    else:
        exam_service.assert_student_may_sit(exam, user.id)
        closes = exam_service.deadlines_for(exam, user.id)["closes_at"]
        if starts and now < starts - timedelta(minutes=EXAM_ROOM_LEAD_MINUTES):
            raise HTTPException(
                status_code=409,
                detail=f"The exam room opens {EXAM_ROOM_LEAD_MINUTES} minutes before the exam.",
            )
    if closes and now > closes:
        raise HTTPException(status_code=409, detail="This exam has closed.")

    try:
        room_id = _room_for(firestore_exams, exam, closes)
    except acs.AcsError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc

    subject = (firestore_subjects.get_document(str(exam.get("subject_id"))) or {}).get("name")
    return CallTarget(
        kind=acs.KIND_EXAM,
        entity_id=str(exam["id"]),
        title=exam.get("title") or "Exam",
        subtitle=subject,
        room_id=room_id,
        is_host=is_host,
        records=False,
        class_id=exam.get("class_id"),
        subject_id=exam.get("subject_id"),
        ends_at=closes,
        extra={"exam": exam},
    )


def resolve(kind: str, entity_id: str, user) -> CallTarget:
    if kind == acs.KIND_CLASS:
        return _class_target(int(entity_id), user)
    if kind == acs.KIND_MEETING:
        return _meeting_target(int(entity_id), user)
    if kind == acs.KIND_TUITION:
        return _tuition_target(entity_id, user)
    if kind == acs.KIND_EXAM:
        return _exam_target(entity_id, user)
    raise HTTPException(status_code=404, detail="Unknown kind of class.")


# ---------------------------------------------------------------------------------------
# The three calls the page makes
# ---------------------------------------------------------------------------------------

def _role_for(target: CallTarget) -> str:
    """
    Teachers and the office present. Students may share their screen too - to show their
    work to the class - except in an exam room, where a student shares only camera and
    microphone.
    """
    if target.is_host:
        return acs.ROLE_PRESENTER
    if target.kind == acs.KIND_EXAM:
        return acs.ROLE_ATTENDEE
    return acs.ROLE_COLLABORATOR


DEVICE_LABEL = {"phone": "phone", "tablet": "tablet"}


def _display_name(user, target: CallTarget, device_kind: str | None) -> str:
    """
    The name on this device's tile. A teacher's phone or tablet says so - "Anitha (phone)" -
    because a teacher who joins from two devices then shows as two tiles, and the class should
    know which is which. Students and laptops keep the plain name.
    """
    name = user.full_name or user.email
    label = DEVICE_LABEL.get(device_kind or "")
    return f"{name} ({label})" if label and target.is_host else name


def open_session(kind: str, entity_id: str, user, device: str | None = None,
                 device_kind: str | None = None) -> dict:
    """
    Clears this person for the call, puts them on the room's list and hands out a token.

    `device` is the browser's own id for itself: each device joins as its own identity, so a
    teacher on a laptop and a phone at once shows the class both cameras (see acs.identity_for).
    """
    _require_enabled()
    target = resolve(kind, entity_id, user)

    profile = firestore_users.get_document(str(user.id)) or {"id": user.id}
    role = _role_for(target)
    try:
        acs_user_id = acs.identity_for(profile, device)
        # Re-sent on every join, so a student already on a room's list from before gets the
        # role as it stands now.
        acs.add_participant(target.room_id, acs_user_id, role)
        token = acs.issue_token(acs_user_id)
    except acs.AcsError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc

    entity_key = f"{target.kind}:{target.entity_id}"
    return {
        "kind": target.kind,
        "entity_id": target.entity_id,
        "title": target.title,
        "subtitle": target.subtitle,
        "room_id": target.room_id,
        "acs_user_id": acs_user_id,
        "token": token["token"],
        "expires_on": token["expires_on"],
        "display_name": _display_name(user, target, device_kind),
        "role": role,
        "is_host": target.is_host,
        "records": target.records,
        "recording_active": bool(recordings.active_for(entity_key)),
        "ends_at": target.ends_at,
    }


def connected(kind: str, entity_id: str, user, server_call_id: str | None) -> dict:
    """Logs the join and, for the recording teacher, starts the recording."""
    target = resolve(kind, entity_id, user)

    if target.kind == acs.KIND_CLASS:
        class_rooms.log_join(target.extra["class_room"], user, target.extra["access"])
    elif target.kind == acs.KIND_MEETING and target.class_id is not None:
        class_rooms.log_event(
            target.class_id, class_rooms.EVENT_JOINED_SESSION, user,
            meeting_id=target.meeting_id, detail=target.title,
        )
    elif target.kind == acs.KIND_EXAM and not target.is_host:
        from app.services import exams as exam_service

        exam_service.mark_away(exam_service.get_submission(int(target.entity_id), user.id), False)
    elif target.kind == acs.KIND_TUITION:
        from app.services.tuition import sessions as session_service

        session = target.extra["session"]
        if target.extra["is_teacher"]:
            session_service.teacher_join(session, user)
        elif int(session.get("student_id") or -1) == int(user.id):
            session_service.student_join(session, user)

    started = None
    if target.records:
        started = recordings.start(
            kind=target.kind, entity_id=target.entity_id, room_id=target.room_id,
            server_call_id=server_call_id, user=user, title=target.title,
            class_id=target.class_id, meeting_id=target.meeting_id, subject_id=target.subject_id,
            period_ends_at=target.records_until,
        )
    entity_key = f"{target.kind}:{target.entity_id}"
    return {
        "ok": True,
        "recording_started": started is not None,
        "recording_active": bool(recordings.active_for(entity_key)),
    }


def left(kind: str, entity_id: str, user) -> dict:
    """Logs the leave and stops any recording this person started."""
    stopped = 0
    if kind in (acs.KIND_CLASS, acs.KIND_MEETING):
        # Resolved without the join gate: somebody may always say they have gone, even after
        # the window they came in by has closed.
        if kind == acs.KIND_CLASS:
            class_room = class_rooms.require_class(int(entity_id))
            class_rooms.assert_may_see(class_room, user)
            class_rooms.leave_room(class_room, user)
        else:
            meeting = live_classes.require_meeting(int(entity_id))
            live_classes.assert_may_see(meeting, user)
            if meeting.get("uses_class_room") and meeting.get("class_id") is not None:
                kind, entity_id = acs.KIND_CLASS, str(meeting["class_id"])
                class_room = class_rooms.require_class(int(entity_id))
                class_rooms.leave_room(class_room, user)
            elif meeting.get("class_id") is not None:
                class_rooms.log_event(
                    meeting["class_id"], class_rooms.EVENT_LEFT_ROOM, user,
                    meeting_id=meeting["id"], detail=meeting.get("title"),
                )
    if kind == acs.KIND_EXAM and user.role == UserRole.STUDENT:
        from app.services import exams as exam_service

        exam_service.mark_away(exam_service.get_submission(int(entity_id), user.id), True)
    stopped = recordings.stop_for(f"{kind}:{entity_id}", user=user)
    return {"ok": True, "recordings_stopped": stopped}


def set_recording(kind: str, entity_id: str, user, action: str, server_call_id: str | None) -> dict:
    """A host's manual record / stop button."""
    target = resolve(kind, entity_id, user)
    if not target.is_host:
        raise HTTPException(status_code=403, detail="Only the teacher can record the class.")
    if target.kind == acs.KIND_EXAM:
        raise HTTPException(status_code=409, detail="Exams are not recorded.")
    entity_key = f"{target.kind}:{target.entity_id}"
    if action == "stop":
        stopped = recordings.stop_for(entity_key, reason="Stopped by the teacher.")
        return {"ok": True, "recording_active": bool(recordings.active_for(entity_key)), "stopped": stopped}

    if not settings.ENABLE_AUTO_RECORDING:
        raise HTTPException(status_code=409, detail="Recording is switched off on this server.")
    started = recordings.start(
        kind=target.kind, entity_id=target.entity_id, room_id=target.room_id,
        server_call_id=server_call_id, user=user, title=target.title,
        class_id=target.class_id, meeting_id=target.meeting_id, subject_id=target.subject_id,
        period_ends_at=target.records_until,
    )
    if started is None and not recordings.active_for(entity_key):
        raise HTTPException(status_code=502, detail="The recording could not be started. See the server log.")
    return {"ok": True, "recording_active": True}
