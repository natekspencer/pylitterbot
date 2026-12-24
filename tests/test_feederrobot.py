"""Test feederrobot module."""

# pylint: disable=protected-access
from copy import deepcopy
from datetime import datetime, timedelta, timezone, tzinfo
from zoneinfo import ZoneInfo

import pytest
from aiointercept import aiointercept
from freezegun.api import FrozenDateTimeFactory

from pylitterbot import Account, ScheduledFeeding
from pylitterbot.exceptions import InvalidCommandException
from pylitterbot.robot.feederrobot import (
    COMMAND_ENDPOINT,
    FEEDER_ENDPOINT,
    NO_SKIP,
    SCHEDULE_ENDPOINT,
    FeederRobot,
)
from pylitterbot.utils import utcnow

from .common import FEEDER_ROBOT_DATA

pytestmark = pytest.mark.asyncio


async def test_feeder_robot(
    mock_aiointercept: aiointercept,
    mock_account: Account,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Tests that a Feeder-Robot setup is successful and parses as expected."""
    robot = FeederRobot(data=FEEDER_ROBOT_DATA, account=mock_account)
    await robot.subscribe()
    await robot.unsubscribe()
    assert (
        str(robot)
        == "Name: Feeder-Robot, Model: Feeder-Robot, Serial: RF1C000001, id: 1"
    )
    assert robot.firmware == "1.0.0"
    assert robot.food_level == 10
    assert not robot.gravity_mode_enabled
    assert robot.is_on
    assert robot.is_online
    assert robot.last_feeding == robot.last_meal
    assert robot.meal_insert_size == 0.125
    assert robot.night_light_mode_enabled
    assert not robot.panel_lock_enabled
    with pytest.warns(DeprecationWarning, match="power_type"):
        assert robot.power_status == "AC"
    assert robot.power_type == "AC"

    utc = timezone.utc
    assert robot.get_food_dispensed_since(datetime(2022, 8, 1, tzinfo=utc)) == 0.75
    assert robot.get_food_dispensed_since(datetime(2022, 9, 1, tzinfo=utc)) == 0.5

    # simulate different power statuses
    FEEDER_ROBOT_DATA["state"]["info"]["power"] = False
    FEEDER_ROBOT_DATA["state"]["info"]["acPower"] = False
    robot._update_data(FEEDER_ROBOT_DATA)
    assert not robot.is_on
    with pytest.warns(DeprecationWarning, match="power_type"):  # type: ignore[unreachable]
        assert robot.power_status == "NC"
    assert robot.power_type == "NC"
    FEEDER_ROBOT_DATA["state"]["info"]["power"] = True
    FEEDER_ROBOT_DATA["state"]["info"]["dcPower"] = True
    robot._update_data(FEEDER_ROBOT_DATA)
    assert robot.is_on
    with pytest.warns(DeprecationWarning, match="power_type"):
        assert robot.power_status == "DC"
    assert robot.power_type == "DC"

    mock_aiointercept.clear()
    mock_aiointercept.post(
        FEEDER_ENDPOINT,
        payload={
            "data": {
                "feeder_unit_by_pk": {
                    **FEEDER_ROBOT_DATA,
                    "feeding_meal": [],
                }
            }
        },
    )
    await robot.refresh()
    assert robot.last_meal is None
    assert robot.last_feeding == robot.last_snack

    mock_aiointercept.post(
        FEEDER_ENDPOINT,
        payload={
            "data": {
                "feeder_unit_by_pk": {
                    **FEEDER_ROBOT_DATA,
                    "feeding_snack": [],
                    "feeding_meal": [],
                    "state": {
                        **(state := FEEDER_ROBOT_DATA["state"]),
                        "info": {
                            **state["info"],
                            "mealInsertSize": 2,
                        },
                    },
                }
            }
        },
    )
    await robot.refresh()
    assert robot.last_feeding is None
    assert robot.last_meal is None
    assert robot.last_snack is None
    assert robot.meal_insert_size == 0
    assert caplog.messages[-1] == 'Unknown meal insert size "2"'

    mock_aiointercept.post(COMMAND_ENDPOINT, repeat=True)
    assert await robot.give_snack()
    assert await robot.set_gravity_mode(True)
    assert robot.gravity_mode_enabled
    assert robot.next_feeding is None
    assert await robot.set_night_light(True)
    assert await robot.set_panel_lockout(True)

    mock_aiointercept.post(
        FEEDER_ENDPOINT,
        payload={
            "data": {
                "update_feeder_unit_state_by_pk": {
                    **(state := FEEDER_ROBOT_DATA["state"]),
                    "info": {
                        **state["info"],
                        "mealInsertSize": 0,
                    },
                }
            }
        },
    )
    with pytest.raises(InvalidCommandException):
        await robot.set_meal_insert_size(0)
    assert await robot.set_meal_insert_size(0.25)
    assert robot.meal_insert_size == 0.25

    new_name = "New Name"
    mock_aiointercept.post(
        FEEDER_ENDPOINT,
        payload={
            "data": {
                "update_feeder_unit_by_pk": {**FEEDER_ROBOT_DATA, "name": new_name}
            }
        },
    )
    assert await robot.set_name(new_name)
    assert robot.name == new_name

    await robot._account.disconnect()


@pytest.mark.parametrize(
    "freezer_date,expected_value",
    [
        ("2022-07-21 00:00:00-06:00", "2022-07-21T06:30:00-06:00"),
        ("2022-07-21 07:00:00-06:00", "2022-07-22T06:30:00-06:00"),
        ("2022-07-22 00:00:00-06:00", "2022-07-22T06:30:00-06:00"),
        ("2022-07-22 07:00:00-06:00", "2022-07-22T12:00:00-06:00"),
    ],
)
async def test_feeder_robot_schedule(
    freezer: FrozenDateTimeFactory,
    mock_account: Account,
    freezer_date: str,
    expected_value: str,
) -> None:
    """Tests that a Litter-Robot 4 parses sleep time as expected."""
    freezer.move_to(freezer_date)
    robot = FeederRobot(data=FEEDER_ROBOT_DATA, account=mock_account)

    assert not robot.gravity_mode_enabled

    assert (next_feeding := robot.next_feeding)
    assert next_feeding.isoformat() == expected_value

    freezer.move_to(next_feeding + timedelta(seconds=1))
    assert robot.next_feeding != next_feeding

    data = deepcopy(FEEDER_ROBOT_DATA)
    data["state"]["active_schedule"] = None
    data["state"]["updated_at"] = utcnow().isoformat()
    robot._update_data(data)
    assert robot.next_feeding is None


@pytest.mark.parametrize(
    "freezer_date,expected",
    [
        # Lunch (meal 2) is skipped on 2022-07-21 in the fixture
        ("2022-07-20 13:00:00-06:00", {1: False, 2: True, 3: False}),
        ("2022-07-21 00:00:00-06:00", {1: False, 2: True, 3: False}),
        # The skipped occurrence has passed, so the skip no longer applies
        ("2022-07-21 13:00:00-06:00", {1: False, 2: False, 3: False}),
    ],
)
async def test_feeder_robot_is_meal_skipped(
    freezer: FrozenDateTimeFactory,
    mock_account: Account,
    freezer_date: str,
    expected: dict[int, bool],
) -> None:
    """Tests that a skipped meal is reported until its occurrence passes."""
    freezer.move_to(freezer_date)
    robot = FeederRobot(data=deepcopy(FEEDER_ROBOT_DATA), account=mock_account)

    assert {n: robot.is_meal_skipped(n) for n in expected} == expected

    with pytest.raises(InvalidCommandException):
        robot.is_meal_skipped(99)

    await robot._account.disconnect()


async def test_feeder_robot_next_feeding_after_skip(
    freezer: FrozenDateTimeFactory,
    mock_account: Account,
) -> None:
    """Tests that a skip only removes one occurrence from the next feeding."""
    # Lunch is skipped on 2022-07-21; with breakfast paused it is the only meal
    freezer.move_to("2022-07-20 13:00:00-06:00")
    data = deepcopy(FEEDER_ROBOT_DATA)
    data["state"]["active_schedule"]["meals"][0]["paused"] = True
    robot = FeederRobot(data=data, account=mock_account)

    assert (next_feeding := robot.next_feeding)
    assert next_feeding.isoformat() == "2022-07-22T12:00:00-06:00"

    await robot._account.disconnect()


DENVER = ZoneInfo("America/Denver")


class _NoOffset(tzinfo):
    """A tzinfo that has no UTC offset, so its datetimes are naive."""

    def utcoffset(self, dt: datetime | None) -> None:
        """Return no offset."""
        return None

    def dst(self, dt: datetime | None) -> None:
        """Return no DST offset."""
        return None

    def tzname(self, dt: datetime | None) -> None:
        """Return no name."""
        return None


def _feedings(robot: FeederRobot, start: str, end: str) -> list[ScheduledFeeding]:
    """Return the robot's feedings between two ISO datetimes."""
    return robot.get_scheduled_feedings(
        datetime.fromisoformat(start), datetime.fromisoformat(end)
    )


async def test_feeder_robot_scheduled_feedings(
    freezer: FrozenDateTimeFactory, mock_account: Account
) -> None:
    """Tests that the schedule expands into sorted, flagged, dated feedings."""
    # Fixture: Breakfast 06:30, Lunch 12:00 (skipped 2022-07-21) and Dinner 17:30
    # (paused), daily in America/Denver. Now is Wednesday 2022-07-20 13:00.
    freezer.move_to("2022-07-20 13:00:00-06:00")
    robot = FeederRobot(data=deepcopy(FEEDER_ROBOT_DATA), account=mock_account)

    feedings = _feedings(
        robot, "2022-07-20T00:00:00-06:00", "2022-07-23T00:00:00-06:00"
    )
    assert [(f.meal_number, f.time.isoformat()) for f in feedings] == [
        (1, "2022-07-20T06:30:00-06:00"),
        (2, "2022-07-20T12:00:00-06:00"),
        (3, "2022-07-20T17:30:00-06:00"),
        (1, "2022-07-21T06:30:00-06:00"),
        (2, "2022-07-21T12:00:00-06:00"),
        (3, "2022-07-21T17:30:00-06:00"),
        (1, "2022-07-22T06:30:00-06:00"),
        (2, "2022-07-22T12:00:00-06:00"),
        (3, "2022-07-22T17:30:00-06:00"),
    ]
    assert all(f.time.tzinfo == DENVER for f in feedings)

    lunch = feedings[4]
    assert (lunch.meal_id, lunch.name, lunch.portions) == ("2", "Lunch", 3)

    # Dinner is paused on every day; only Lunch on its skip date is skipped
    assert [f.meal_number for f in feedings if f.paused] == [3, 3, 3]
    assert [f.time.isoformat() for f in feedings if f.skipped] == [
        "2022-07-21T12:00:00-06:00"
    ]

    # Only occurrences still to come today are skippable, paused or not
    assert [f.time.isoformat() for f in feedings if f.skippable] == [
        "2022-07-20T17:30:00-06:00",
    ]

    # Just after local midnight, all of the new day's meals are, skipped or not
    freezer.move_to("2022-07-21 00:00:00-06:00")
    assert [
        f.time.isoformat()
        for f in _feedings(
            robot, "2022-07-20T00:00:00-06:00", "2022-07-23T00:00:00-06:00"
        )
        if f.skippable
    ] == [
        "2022-07-21T06:30:00-06:00",
        "2022-07-21T12:00:00-06:00",
        "2022-07-21T17:30:00-06:00",
    ]
    freezer.move_to("2022-07-20 13:00:00-06:00")

    # The same window in another timezone gives the same feedings
    assert (
        _feedings(robot, "2022-07-20T06:00:00+00:00", "2022-07-23T06:00:00+00:00")
        == feedings
    )

    # The end is exclusive, the start inclusive
    assert [
        f.meal_number
        for f in _feedings(
            robot, "2022-07-21T06:30:00-06:00", "2022-07-21T12:00:00-06:00"
        )
    ] == [1]

    # Several weeks: three meals a day for 21 days
    assert (
        len(_feedings(robot, "2022-07-20T00:00:00-06:00", "2022-08-10T00:00:00-06:00"))
        == 63
    )

    assert (
        _feedings(robot, "2022-07-21T00:00:00-06:00", "2022-07-20T00:00:00-06:00") == []
    )
    with pytest.raises(ValueError):
        robot.get_scheduled_feedings(datetime(2022, 7, 20), datetime(2022, 7, 21))

    # A tzinfo without a UTC offset still makes a naive datetime
    no_offset = datetime(2022, 7, 21, tzinfo=_NoOffset())
    with pytest.raises(ValueError):
        robot.get_scheduled_feedings(datetime(2022, 7, 20, tzinfo=DENVER), no_offset)

    await robot._account.disconnect()


async def test_feeder_robot_scheduled_feedings_dst(
    freezer: FrozenDateTimeFactory, mock_account: Account
) -> None:
    """Tests that feedings keep their wall-clock time across a DST change."""
    # America/Denver falls back from MDT (-06:00) to MST (-07:00) on 2022-11-06
    freezer.move_to("2022-11-04 12:00:00-06:00")
    robot = FeederRobot(data=deepcopy(FEEDER_ROBOT_DATA), account=mock_account)

    feedings = _feedings(
        robot, "2022-11-05T00:00:00-06:00", "2022-11-08T00:00:00-07:00"
    )
    assert [f.time.isoformat() for f in feedings if f.meal_number == 1] == [
        "2022-11-05T06:30:00-06:00",
        "2022-11-06T06:30:00-07:00",
        "2022-11-07T06:30:00-07:00",
    ]
    assert len(feedings) == 9

    await robot._account.disconnect()


async def test_feeder_robot_scheduled_feedings_dst_instants(
    freezer: FrozenDateTimeFactory, mock_account: Account
) -> None:
    """Tests that bounds and ordering use real instants around DST changes."""
    freezer.move_to("2022-03-01 12:00:00-07:00")
    data = deepcopy(FEEDER_ROBOT_DATA)
    meals = data["state"]["active_schedule"]["meals"]
    meals[0].update(hour=2, minute=30)  # in the spring-forward gap on 2022-03-13
    meals[1].update(hour=3, minute=0, skip=NO_SKIP)
    robot = FeederRobot(data=data, account=mock_account)

    # 02:30 does not exist on 2022-03-13; it resolves to 09:30Z, after 03:00 MDT
    feedings = robot.get_scheduled_feedings(
        datetime(2022, 3, 13, tzinfo=DENVER), datetime(2022, 3, 13, 4, tzinfo=DENVER)
    )
    assert [f.meal_number for f in feedings] == [2, 1]

    # The 01:15 to 01:15 (second pass) hour on the fall-back night is not empty
    meals[0].update(hour=1, minute=30)
    data["state"]["updated_at"] = "changed"
    robot._update_data(data)
    feedings = robot.get_scheduled_feedings(
        datetime(2022, 11, 6, 1, 15, tzinfo=DENVER),
        datetime(2022, 11, 6, 1, 15, fold=1, tzinfo=DENVER),
    )
    assert [f.time.isoformat() for f in feedings] == ["2022-11-06T01:30:00-06:00"]

    await robot._account.disconnect()


async def test_feeder_robot_scheduled_feedings_midnight_gap(
    freezer: FrozenDateTimeFactory, mock_account: Account
) -> None:
    """Tests a meal in a DST gap that spans midnight, which moves to the next date."""
    # America/Nuuk jumps from 23:00 to 00:00 on 2025-03-29, so a Saturday 23:30
    # meal resolves to 01:30Z, which is 00:30 on 2025-03-30 locally
    freezer.move_to("2025-03-20 12:00:00+00:00")
    data = deepcopy(FEEDER_ROBOT_DATA)
    data["timezone"] = "America/Nuuk"
    meals = data["state"]["active_schedule"]["meals"]
    meals[0].update(hour=23, minute=30, days=["Sat"])
    meals[1]["paused"] = True
    robot = FeederRobot(data=data, account=mock_account)

    feedings = _feedings(
        robot, "2025-03-30T01:15:00+00:00", "2025-03-30T01:45:00+00:00"
    )
    assert [(f.meal_number, f.time.isoformat()) for f in feedings] == [
        (1, "2025-03-29T23:30:00-02:00")
    ]

    await robot._account.disconnect()


async def test_feeder_robot_scheduled_feedings_empty(mock_account: Account) -> None:
    """Tests that gravity mode or no active schedule gives no feedings."""
    start = datetime(2022, 7, 20, tzinfo=DENVER)
    end = start + timedelta(days=7)

    data = deepcopy(FEEDER_ROBOT_DATA)
    data["state"]["info"]["gravity"] = True
    robot = FeederRobot(data=data, account=mock_account)
    assert robot.gravity_mode_enabled
    assert robot.get_scheduled_feedings(start, end) == []
    assert robot.next_feeding is None

    data = deepcopy(FEEDER_ROBOT_DATA)
    data["state"]["active_schedule"] = None
    robot = FeederRobot(data=data, account=mock_account)
    assert robot.get_scheduled_feedings(start, end) == []

    await robot._account.disconnect()


async def test_feeder_robot_skip_meal_today_only(
    freezer: FrozenDateTimeFactory,
    mock_aiointercept: aiointercept,
    mock_account: Account,
) -> None:
    """Tests that a meal can only be skipped while it is still to come today."""
    robot = FeederRobot(data=deepcopy(FEEDER_ROBOT_DATA), account=mock_account)
    mock_aiointercept.post(SCHEDULE_ENDPOINT, repeat=True)

    # 18:30 in Denver is already the next day in UTC: "today" is the robot's day,
    # and every meal's next occurrence is tomorrow.
    freezer.move_to("2022-07-20 18:30:00-06:00")
    before = robot.active_schedule
    for meal_number in (1, 2, 3):
        with pytest.raises(InvalidCommandException, match="left to skip today"):
            await robot.skip_meal(meal_number)
    assert robot.active_schedule == before
    assert not mock_aiointercept.requests

    # A skip can still be cleared on any day
    assert robot.is_meal_skipped(2)
    assert await robot.skip_meal(2, skip=False)
    assert not robot.is_meal_skipped(2)

    # Dinner is still to come at 17:00
    freezer.move_to("2022-07-20 17:00:00-06:00")
    assert await robot.skip_meal(3)
    assert robot.is_meal_skipped(3)

    # A meal that does not run today cannot be skipped
    assert (schedule := robot.active_schedule) is not None
    schedule["meals"][2]["days"] = ["Thu"]
    assert await robot.set_schedule(schedule["meals"])
    with pytest.raises(InvalidCommandException, match="left to skip today"):
        await robot.skip_meal(3)

    await robot._account.disconnect()


def _skipped(robot: FeederRobot, meal_number: int, start: str, end: str) -> list[str]:
    """Return the times of a meal's skipped feedings between two ISO datetimes."""
    return [
        f.time.isoformat()
        for f in _feedings(robot, start, end)
        if f.meal_number == meal_number and f.skipped
    ]


async def test_feeder_robot_skip_meal_utc_date_behind_utc(
    freezer: FrozenDateTimeFactory,
    mock_aiointercept: aiointercept,
    mock_account: Account,
) -> None:
    """Tests that an evening skip stores the UTC date, already tomorrow's."""
    # Denver is UTC-6 in July, so the UTC date changes at 18:00 local time.
    # Dinner moves to 18:30 and is resumed.
    data = deepcopy(FEEDER_ROBOT_DATA)
    data["state"]["active_schedule"]["meals"][2].update(
        hour=18, minute=30, paused=False
    )
    robot = FeederRobot(data=data, account=mock_account)
    mock_aiointercept.post(SCHEDULE_ENDPOINT, repeat=True)
    start, end = "2022-07-20T00:00:00-06:00", "2022-07-23T00:00:00-06:00"

    freezer.move_to("2022-07-20 18:10:00-06:00")
    assert await robot.skip_meal(3)
    assert robot._find_meal(robot._active_meals(), 3)["skip"] == (
        "2022-07-21T00:00:00.000"
    )
    assert robot.is_meal_skipped(3)
    assert _skipped(robot, 3, start, end) == ["2022-07-20T18:30:00-06:00"]
    # Tonight's dinner is skipped, so the next feeding is tomorrow's breakfast
    assert (next_feeding := robot.next_feeding)
    assert next_feeding.isoformat() == "2022-07-21T06:30:00-06:00"

    # Once tonight's dinner has passed, the same UTC date could be a skip set
    # tomorrow before dinner, so tomorrow's dinner is reported as skipped
    freezer.move_to("2022-07-20 18:31:00-06:00")
    assert robot.is_meal_skipped(3)
    assert _skipped(robot, 3, start, end) == ["2022-07-21T18:30:00-06:00"]

    # After both, the skip stays on the latest dinner it could have applied to
    freezer.move_to("2022-07-22 00:00:00-06:00")
    assert not robot.is_meal_skipped(3)
    assert _skipped(robot, 3, start, end) == ["2022-07-21T18:30:00-06:00"]

    await robot._account.disconnect()


async def test_feeder_robot_skip_meal_utc_date_ahead_of_utc(
    freezer: FrozenDateTimeFactory,
    mock_aiointercept: aiointercept,
    mock_account: Account,
) -> None:
    """Tests that a morning skip ahead of UTC stores the UTC date, yesterday's."""
    # Sydney is UTC+10 in July, so before 10:00 local it is still yesterday in UTC
    data = deepcopy(FEEDER_ROBOT_DATA)
    data["timezone"] = "Australia/Sydney"
    robot = FeederRobot(data=data, account=mock_account)
    mock_aiointercept.post(SCHEDULE_ENDPOINT, repeat=True)
    start, end = "2022-07-21T00:00:00+10:00", "2022-07-23T00:00:00+10:00"

    # The meal's local date names the next day's breakfast, not today's
    freezer.move_to("2022-07-21 06:00:00+10:00")
    meals = robot._active_meals()
    meals[0]["skip"] = "2022-07-21T00:00:00.000"
    assert await robot.set_schedule(meals)
    assert not robot.is_meal_skipped(1)
    assert _skipped(robot, 1, start, end) == ["2022-07-22T06:30:00+10:00"]

    assert await robot.skip_meal(1)
    assert robot._find_meal(robot._active_meals(), 1)["skip"] == (
        "2022-07-20T00:00:00.000"
    )
    assert robot.is_meal_skipped(1)
    assert _skipped(robot, 1, start, end) == ["2022-07-21T06:30:00+10:00"]

    await robot._account.disconnect()


async def test_feeder_robot_schedule_writes(
    freezer: FrozenDateTimeFactory,
    mock_aiointercept: aiointercept,
    mock_account: Account,
) -> None:
    """Tests that the feeding schedule can be edited, skipped, paused, and cleared."""
    # Pin the clock so the computed skip date is deterministic. The fixture
    # timezone is America/Denver and meal 1 ("Breakfast") runs at 06:30 daily,
    # so the next occurrence of meal 1 from this moment is later the same day.
    freezer.move_to("2022-07-21 00:00:00-06:00")
    robot = FeederRobot(data=deepcopy(FEEDER_ROBOT_DATA), account=mock_account)
    assert robot.active_schedule is not None

    mock_aiointercept.post(SCHEDULE_ENDPOINT, repeat=True)
    mock_aiointercept.post(f"{SCHEDULE_ENDPOINT}/clear", repeat=True)

    def meal(meal_number: int) -> dict:
        assert (schedule := robot.active_schedule) is not None
        return next(m for m in schedule["meals"] if m["mealNumber"] == meal_number)

    def last_request_json(url: str) -> dict:
        """Return the body of the most recent POST to ``url``.

        Asserts the endpoint was actually called, so a write that silently
        skipped its HTTP request would fail the test.
        """
        for (_method, request_url), calls in mock_aiointercept.requests.items():
            if str(request_url) == url:
                body: dict = calls[-1].kwargs["json"]
                return body
        raise AssertionError(f"no request was made to {url}")

    # Skip the next occurrence of meal 1 -> the current UTC date, then un-skip.
    assert await robot.skip_meal(1)
    assert meal(1)["skip"] == "2022-07-21T00:00:00.000"
    assert await robot.skip_meal(1, skip=False)
    assert meal(1)["skip"] == NO_SKIP

    # Pause / resume meal 1.
    assert await robot.pause_meal(1)
    assert meal(1)["paused"] is True
    assert await robot.pause_meal(1, paused=False)
    assert meal(1)["paused"] is False

    # Edit via set_schedule (e.g. change a meal time).
    assert (schedule := robot.active_schedule) is not None
    meals = deepcopy(schedule["meals"])
    meals[0]["hour"] = 9
    assert await robot.set_schedule(meals)
    assert meal(1)["hour"] == 9

    # The outbound payload carries the edit and the activation flag, and
    # translates the read model's snake_case ``created_at`` to ``createdAt``.
    sent = last_request_json(SCHEDULE_ENDPOINT)
    assert sent["setActive"] is True
    assert sent["schedule"]["serial"] == robot.serial
    assert sent["schedule"]["createdAt"] == "2021-12-17T07:07:31.047747+00:00"
    assert "created_at" not in sent["schedule"]
    assert (
        next(m for m in sent["schedule"]["meals"] if m["mealNumber"] == 1)["hour"] == 9
    )

    # Defensive copies: neither the dict returned by ``active_schedule`` nor the
    # list passed to ``set_schedule`` aliases internal state, so mutating them
    # afterwards does not silently change the robot without a REST write.
    snapshot = robot.active_schedule
    assert snapshot is not None
    snapshot["meals"][0]["hour"] = 3
    assert meal(1)["hour"] == 9

    edited = deepcopy(snapshot["meals"])
    edited[0]["hour"] = 7
    assert await robot.set_schedule(edited)
    assert meal(1)["hour"] == 7
    edited[0]["hour"] = 11  # mutate the caller's list after the write
    assert meal(1)["hour"] == 7

    # Unknown meal number raises for both skip and pause.
    with pytest.raises(InvalidCommandException):
        await robot.skip_meal(99)
    with pytest.raises(InvalidCommandException):
        await robot.pause_meal(99)

    # Clear the schedule.
    assert await robot.clear_schedule()
    assert (schedule := robot.active_schedule) is not None
    assert schedule["meals"] == []
    assert last_request_json(f"{SCHEDULE_ENDPOINT}/clear") == {"serial": robot.serial}

    # No active schedule -> meal writes raise, clear is still a no-op success.
    data = deepcopy(FEEDER_ROBOT_DATA)
    data["state"]["active_schedule"] = None
    robot._update_data(data)
    with pytest.raises(InvalidCommandException):
        await robot.skip_meal(1)
    with pytest.raises(InvalidCommandException):
        await robot.pause_meal(1)
    with pytest.raises(InvalidCommandException):
        await robot.set_schedule([])
    assert await robot.clear_schedule()

    await robot._account.disconnect()
