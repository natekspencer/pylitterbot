"""Feeder-Robot."""

from __future__ import annotations

import logging
import sys
from copy import deepcopy
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from typing import TYPE_CHECKING, Any, Callable, ClassVar, Iterator, TypeVar, cast
from uuid import uuid4
from zoneinfo import ZoneInfo

import aiohttp

from ..enums import FeederRobotCommand
from ..exceptions import InvalidCommandException
from ..transport import WebSocketMonitor, WebSocketProtocol
from ..utils import decode, to_timestamp, utcnow
from . import Robot
from .models import FEEDER_ROBOT_MODEL

if sys.version_info >= (3, 13):
    from warnings import deprecated
else:
    from typing_extensions import deprecated

if TYPE_CHECKING:
    from ..account import Account

_T = TypeVar("_T")

_LOGGER = logging.getLogger(__name__)

FEEDER_ENDPOINT = "https://cognito.hasura.iothings.site/v1/graphql"
COMMAND_ENDPOINT = (
    "https://42nk7qrhdg.execute-api.us-east-1.amazonaws.com/prod/command/feeder"
)
COMMAND_ENDPOINT_KEY = decode(
    "dzJ0UEZiamxQMTNHVW1iOGRNalVMNUIyWXlQVkQzcEo3RXk2Zno4dg=="
)
# Same API-Gateway stage as COMMAND_ENDPOINT; feeding-schedule CRUD is REST (not GraphQL).
SCHEDULE_ENDPOINT = (
    "https://42nk7qrhdg.execute-api.us-east-1.amazonaws.com/prod/feeder/schedule"
)

# Sentinel value the API uses for a meal that is not skipped.
NO_SKIP = "0000-01-01T00:00:00.000"

FOOD_LEVEL_MAP = {9: 100, 8: 70, 7: 60, 6: 50, 5: 40, 4: 30, 3: 20, 2: 10, 1: 5, 0: 0}
MEAL_INSERT_SIZE_CUPS_MAP = {0: 1 / 4, 1: 1 / 8}
MEAL_INSERT_SIZE_CUPS_REVERSE_MAP = {v: k for k, v in MEAL_INSERT_SIZE_CUPS_MAP.items()}

WEEKDAY_MAP = {
    "Mon": 0,
    "Tue": 1,
    "Wed": 2,
    "Thu": 3,
    "Fri": 4,
    "Sat": 5,
    "Sun": 6,
}

# Look-ahead for a meal's next occurrences: one week finds the next occurrence and
# a second week finds the one after a skipped occurrence.
_UPCOMING_DAYS = 14


@dataclass(frozen=True)
class ScheduledFeeding:
    """A single dated feeding from a Feeder-Robot's active schedule."""

    meal_id: str
    meal_number: int
    name: str
    time: datetime
    """Aware datetime in the robot's timezone."""
    portions: int
    paused: bool
    skipped: bool
    """`True` if this occurrence is the meal's skipped occurrence."""
    skippable: bool
    """`True` if :meth:`FeederRobot.skip_meal` can skip this occurrence: the meal's next one, today."""


class FeederRobot(Robot):  # pylint: disable=abstract-method
    """Data and methods for interacting with a Feeder-Robot automatic pet feeder."""

    _attr_model = "Feeder-Robot"

    VALID_MEAL_INSERT_SIZES = list(MEAL_INSERT_SIZE_CUPS_MAP.values())

    _data_id = "id"
    _data_name = "name"
    _data_serial = "serial"
    _data_setup_date = "created_at"

    _last_updated_at: str | None = None
    _next_feeding: datetime | None = None

    _ws_subscription_id: str | None = None

    def __init__(self, data: dict, account: Account) -> None:
        """Initialize a Feeder-Robot."""
        super().__init__(data, account)
        self._path = FEEDER_ENDPOINT

    def _state_info(self, key: str, default: _T | None = None) -> _T | Any:
        """Get an attribute from the data.state.info section."""
        return cast(_T, self._data["state"]["info"].get(key, default))

    @property
    def firmware(self) -> str:
        """Return the firmware version."""
        return str(self._state_info("fwVersion"))

    @property
    def food_level(self) -> int:
        """Return the food level."""
        return FOOD_LEVEL_MAP.get(self._state_info("level"), 0)

    @property
    def gravity_mode_enabled(self) -> bool:
        """Return `True` if gravity mode is enabled."""
        return bool(self._state_info("gravity"))

    @property
    def is_on(self) -> bool:
        """Return `True` if the robot is on."""
        return bool(self._state_info("power"))

    @property
    def is_onboarded(self) -> bool:
        """Return `True` if the robot is onboarded."""
        return bool(self._state_info("onBoarded"))

    @property
    def is_online(self) -> bool:
        """Return `True` if the robot is online."""
        return bool(self._state_info("online"))

    @property
    def last_feeding(self) -> dict[str, Any] | None:
        """Get the last feeding meal or snack dispensed."""
        meal = self.last_meal
        if (snack := self.last_snack) is None or (
            meal is not None and meal["timestamp"] > snack["timestamp"]
        ):
            return meal
        return snack

    @property
    def last_meal(self) -> dict[str, Any] | None:
        """Get the last meal dispensed."""
        if not (meals := self._data.get("feeding_meal")):
            return None
        return {
            "timestamp": to_timestamp(meals[0]["timestamp"]),
            "amount": meals[0]["amount"] * meals[0]["meal_total_portions"],
            "name": meals[0]["meal_name"],
        }

    @property
    def last_snack(self) -> dict[str, Any] | None:
        """Get the last snack dispensed."""
        if not (snacks := self._data.get("feeding_snack")):
            return None
        return {
            "timestamp": to_timestamp(snacks[0]["timestamp"]),
            "amount": snacks[0]["amount"],
            "name": "snack",
        }

    @property
    def meal_insert_size(self) -> float:
        """Return the meal insert size in cups."""
        meal_insert_size = self._state_info("mealInsertSize", 0)
        if not (cups := MEAL_INSERT_SIZE_CUPS_MAP.get(meal_insert_size, 0)):
            _LOGGER.error('Unknown meal insert size "%s"', meal_insert_size)
        return cups

    @property
    def next_feeding(self) -> datetime | None:
        """Return the next feeding, if any."""
        if self._next_feeding and self._next_feeding < utcnow():
            self._calculate_next_feeding()
        return self._next_feeding

    @property
    def night_light_mode_enabled(self) -> bool:
        """Return `True` if night light mode is enabled."""
        return bool(self._state_info("autoNightMode"))

    @property
    def panel_lock_enabled(self) -> bool:
        """Return `True` if the buttons on the robot are disabled."""
        return bool(self._state_info("panelLockout"))

    @property
    @deprecated("Use power_type instead")
    def power_status(self) -> str:
        """Return the power type.

        `AC` = normal/mains
        `DC` = battery backup
        `NC` = unknown, not connected or off
        """
        return self.power_type

    @property
    def power_type(self) -> str:
        """Return the power type.

        `AC` = normal/mains
        `DC` = battery backup
        `NC` = unknown, not connected or off
        """
        if bool(self._state_info("acPower")):
            return "AC"
        if bool(self._state_info("dcPower")):
            return "DC"
        return "NC"  # This *may* never happen

    @property
    def timezone(self) -> str:
        """Return the timezone."""
        return str(self._data.get("timezone"))

    @property
    def updated_at(self) -> str:
        """Return the updated at string."""
        return str(self._data["state"].get("updated_at"))

    @property
    def active_schedule(self) -> dict[str, Any] | None:
        """Return a copy of the active feeding schedule, if any.

        Shape: ``{"id", "name", "created_at", "meals": [...]}`` where each meal
        is ``{"id", "scheduleId", "mealNumber", "name", "hour", "minute", "days",
        "portions", "paused", "skip"}``. The result is a deep copy; mutating it
        does not change the robot's state -- use :meth:`set_schedule` to persist
        edits.
        """
        return deepcopy(
            cast(dict[str, Any] | None, self._data["state"].get("active_schedule"))
        )

    def get_food_dispensed_since(self, start: datetime) -> float:
        """Return the amount of food (in cups) since the given datetime."""
        feedings: list[dict] = list(self._data.get("feeding_meal") or [])
        feedings += self._data.get("feeding_snack") or []
        amount: float = sum(
            feeding["amount"] * feeding.get("meal_total_portions", 1)
            for feeding in feedings
            if cast(datetime, to_timestamp(feeding["timestamp"])) >= start
        )
        return amount

    def _calculate_next_feeding(self) -> None:
        """Calculate the next scheduled feeding, if any."""
        if (meals := self._schedule_meals()) is None:
            self._next_feeding = None
            return

        now = datetime.now(self._tz)
        next_feedings = []
        for meal in meals:
            if meal.get("paused"):
                continue
            skipped = self._skipped_occurrence(meal, now)
            if (
                feeding := next(
                    (
                        occurrence
                        for occurrence in self._upcoming_occurrences(meal, now)
                        if occurrence != skipped
                    ),
                    None,
                )
            ) is not None:
                next_feedings.append(feeding)
        self._next_feeding = min(next_feedings, default=None)

    def _update_data(
        self,
        data: dict,
        partial: bool = False,
        callback: Callable[[], Any] | None = None,
    ) -> None:
        """Save the Feeder-Robot info from a data dictionary."""

        def _callback() -> None:
            if callback:
                callback()
            if self._last_updated_at != self.updated_at:
                self._calculate_next_feeding()
                self._last_updated_at = self.updated_at

        super()._update_data(data, partial, _callback)

    async def _dispatch_command(self, command: str, value: bool) -> bool:
        """Send a command to the Feeder-Robot."""
        try:
            await self._post(
                COMMAND_ENDPOINT,
                json={
                    "command": command,
                    "id": str(uuid4()),
                    "serial": self.serial,
                    "value": 1 if value else 0,
                },
                headers={"x-api-key": COMMAND_ENDPOINT_KEY},
            )
            return True
        except InvalidCommandException as ex:
            _LOGGER.error(ex)
            return False

    async def give_snack(self) -> bool:
        """Dispense a snack."""
        return await self._dispatch_command(FeederRobotCommand.GIVE_SNACK, True)

    async def refresh(self) -> None:
        """Refresh the Feeder-Robot's data from the API."""
        data = await self._post(
            json={
                "query": f"""
                    query GetFeeder($id: Int!) {{
                        feeder_unit_by_pk(id: $id) {FEEDER_ROBOT_MODEL}
                    }}
                    """,
                "variables": {"id": self.id},
            },
        )
        self._update_data(cast(dict, data).get("data", {}).get("feeder_unit_by_pk", {}))

    async def set_meal_insert_size(self, meal_insert_size: float) -> bool:
        """Set the meal insert size."""
        if (value := MEAL_INSERT_SIZE_CUPS_REVERSE_MAP.get(meal_insert_size)) is None:
            raise InvalidCommandException(
                f"Only meal insert sizes of {list(MEAL_INSERT_SIZE_CUPS_REVERSE_MAP)} are supported."
            )

        data = await self._post(
            json={
                "query": """
                    mutation UpdateFeederState($id: Int!, $state: jsonb) {
                        update_feeder_unit_state_by_pk(pk_columns: {id: $id}, _append: {info: $state}) {
                            info
                            updated_at
                        }
                    }
                """,
                "variables": {
                    "id": self._data["state"]["id"],
                    "state": {
                        "mealInsertSize": value,
                        "historyInvalidationDate": utcnow().strftime(
                            "%Y-%m-%dT%H:%M:%S.%fZ"
                        ),
                    },
                },
            }
        )
        data = cast(dict, data)
        self._update_data(
            {
                **self._data,
                "state": {
                    **self._data["state"],
                    **data.get("data", {}).get("update_feeder_unit_state_by_pk", {}),
                },
            }
        )
        return self.meal_insert_size == meal_insert_size

    async def set_name(self, name: str) -> bool:
        """Set the name."""
        data = await self._post(
            json={
                "query": """
                    mutation UpdateFeeder($id: Int!, $name: String!) {
                        update_feeder_unit_by_pk(pk_columns: {id: $id}, _set: {name: $name}) {
                            name
                        }
                    }
                """,
                "variables": {"id": self.id, "name": name},
            }
        )
        data = cast(dict, data)
        self._update_data(
            {**self._data, **data.get("data", {}).get("update_feeder_unit_by_pk", {})}
        )
        return self.name == name

    async def set_gravity_mode(self, value: bool) -> bool:
        """Turn the gravity mode on or off."""
        if await self._dispatch_command(FeederRobotCommand.SET_GRAVITY_MODE, value):
            data = deepcopy(self._data)
            data["state"]["info"]["gravity"] = value
            data["state"]["updated_at"] = utcnow().isoformat()
            self._update_data(data)
        return self.gravity_mode_enabled == value

    async def set_night_light(self, value: bool) -> bool:
        """Turn the night light mode on or off."""
        if await self._dispatch_command(FeederRobotCommand.SET_AUTO_NIGHT_MODE, value):
            data = deepcopy(self._data)
            data["state"]["info"]["autoNightMode"] = value
            self._update_data(data)
        return self.night_light_mode_enabled == value

    async def set_panel_lockout(self, value: bool) -> bool:
        """Turn the panel lock on or off."""
        if await self._dispatch_command(FeederRobotCommand.SET_PANEL_LOCKOUT, value):
            data = deepcopy(self._data)
            data["state"]["info"]["panelLockout"] = value
            self._update_data(data)
        return self.panel_lock_enabled == value

    def _active_meals(self) -> list[dict[str, Any]]:
        """Return the active schedule's meals (already a copy), or raise."""
        schedule = self.active_schedule
        if not schedule or not schedule.get("meals"):
            raise InvalidCommandException(
                "Feeder-Robot has no active feeding schedule to update."
            )
        return cast(list[dict[str, Any]], schedule["meals"])

    @staticmethod
    def _find_meal(meals: list[dict[str, Any]], meal_number: int) -> dict[str, Any]:
        """Return the meal with the given ``mealNumber``, or raise."""
        meal = next((m for m in meals if m.get("mealNumber") == meal_number), None)
        if meal is None:
            raise InvalidCommandException(
                f"No meal with mealNumber {meal_number} in the active schedule."
            )
        return meal

    @property
    def _tz(self) -> ZoneInfo:
        """Return the robot's timezone."""
        return ZoneInfo(self.timezone)

    def _schedule_meals(self) -> list[dict[str, Any]] | None:
        """Return the active schedule's meals, or `None` if nothing is scheduled.

        Gravity mode dispenses on demand, so it has no scheduled feedings.
        """
        if self.gravity_mode_enabled:
            return None
        schedule = self._data["state"].get("active_schedule")
        if not schedule or "meals" not in schedule:
            return None
        return cast(list[dict[str, Any]], schedule["meals"])

    @staticmethod
    def _meal_occurrences(
        meal: dict[str, Any], tz: ZoneInfo, first: date, last: date
    ) -> Iterator[datetime]:
        """Yield the meal's occurrences on the dates from ``first`` to ``last``.

        This is the single source of the schedule rules: a meal occurs at its
        wall-clock ``hour``:``minute`` in the robot's timezone on each of its
        ``days``. Occurrences are yielded in order and ignore skip and paused.
        """
        weekdays = {WEEKDAY_MAP[day] for day in meal["days"]}
        meal_time = time(meal["hour"], meal["minute"])
        day = first
        while day <= last:
            if day.weekday() in weekdays:
                yield datetime.combine(day, meal_time, tzinfo=tz)
            day += timedelta(days=1)

    def _upcoming_occurrences(
        self, meal: dict[str, Any], now: datetime
    ) -> Iterator[datetime]:
        """Yield the meal's occurrences after ``now`` within the look-ahead."""
        tz = self._tz
        today = now.astimezone(tz).date()
        for occurrence in self._meal_occurrences(
            meal, tz, today, today + timedelta(days=_UPCOMING_DAYS)
        ):
            if occurrence > now:
                yield occurrence

    def _next_occurrence(
        self, meal: dict[str, Any], now: datetime | None = None
    ) -> datetime | None:
        """Return the next datetime this meal would dispense (ignores skip/paused)."""
        if now is None:
            now = datetime.now(self._tz)
        return next(self._upcoming_occurrences(meal, now), None)

    def _skippable_occurrence(
        self, meal: dict[str, Any], now: datetime | None = None
    ) -> datetime | None:
        """Return the meal's next occurrence if it is today in the robot's timezone.

        The feeder only honors a skip set on the day of the meal. A skip set the
        day before is stored, but the meal still dispenses.
        """
        tz = self._tz
        if now is None:
            now = datetime.now(tz)
        occurrence = self._next_occurrence(meal, now)
        if occurrence is None or occurrence.date() != now.astimezone(tz).date():
            return None
        return occurrence

    @staticmethod
    def _skip_date(meal: dict[str, Any]) -> date | None:
        """Return the meal's stored skip date, if one is set."""
        if not (skip := meal.get("skip")) or skip == NO_SKIP:
            return None
        return datetime.fromisoformat(skip).date()

    @staticmethod
    def _skip_window(occurrence: datetime) -> tuple[date, date]:
        """Return the first and last UTC dates a skip of ``occurrence`` can carry.

        A skip stores the UTC date at the moment it was set, and the feeder only
        honors one set on the meal's local day, before the meal. So its date is
        one of the UTC dates from local midnight that day to the meal itself.
        """
        midnight = datetime.combine(occurrence.date(), time(), tzinfo=occurrence.tzinfo)
        return (
            midnight.astimezone(timezone.utc).date(),
            occurrence.astimezone(timezone.utc).date(),
        )

    def _skipped_occurrence(
        self, meal: dict[str, Any], now: datetime
    ) -> datetime | None:
        """Return the occurrence the meal's skip applies to, if one is set.

        Near the UTC date change, two occurrences can match one skip date: one
        set just before this evening's meal carries tomorrow's UTC date, as
        does one set tomorrow before tomorrow evening's. The earliest
        occurrence still to come wins, or the latest one if all have passed.
        """
        if (skip_date := self._skip_date(meal)) is None:
            return None
        tz = self._tz
        # UTC offsets are under a day, so a matching occurrence is on the skip
        # date or a day either side of it in local time.
        first = skip_date - timedelta(days=1) if skip_date > date.min else skip_date
        last = skip_date + timedelta(days=1) if skip_date < date.max else skip_date
        candidates = [
            occurrence
            for occurrence in self._meal_occurrences(meal, tz, first, last)
            if (window := self._skip_window(occurrence))[0] <= skip_date <= window[1]
        ]
        return next(
            (occurrence for occurrence in candidates if occurrence > now),
            candidates[-1] if candidates else None,
        )

    def get_scheduled_feedings(
        self, start: datetime, end: datetime
    ) -> list[ScheduledFeeding]:
        """Return feedings from the active schedule between start and end, sorted by time.

        Covers occurrences where ``start <= time < end``. ``start`` and ``end``
        must be timezone-aware but may be in any timezone; feedings are generated
        in the robot's timezone. Bounds and ordering use the actual instant, so
        results are correct across DST changes. Paused and skipped feedings are included and
        flagged, so callers can filter them. Returns an empty list in gravity
        mode or when there is no active schedule, matching :attr:`next_feeding`.
        """
        if start.utcoffset() is None or end.utcoffset() is None:
            raise ValueError("start and end must be timezone-aware datetimes")
        # Compare as UTC instants: datetimes sharing a ZoneInfo compare by wall
        # clock, which is wrong around DST changes
        utc_start, utc_end = (
            start.astimezone(timezone.utc),
            end.astimezone(timezone.utc),
        )
        if (meals := self._schedule_meals()) is None or utc_end <= utc_start:
            return []

        tz = self._tz
        now = datetime.now(tz)
        # Pad a day each side: a meal in a DST gap that spans midnight resolves
        # to the next local date. The UTC filter below drops the extra days.
        first, last = start.astimezone(tz).date(), end.astimezone(tz).date()
        if first > date.min:
            first -= timedelta(days=1)
        if last < date.max:
            last += timedelta(days=1)

        feedings = []
        for meal in meals:
            skipped_occurrence = self._skipped_occurrence(meal, now)
            skippable_occurrence = self._skippable_occurrence(meal, now)
            for occurrence in self._meal_occurrences(meal, tz, first, last):
                if not utc_start <= occurrence.astimezone(timezone.utc) < utc_end:
                    continue
                feedings.append(
                    ScheduledFeeding(
                        meal_id=str(meal.get("id")),
                        meal_number=int(meal["mealNumber"]),
                        name=str(meal.get("name") or ""),
                        time=occurrence,
                        portions=int(meal.get("portions") or 0),
                        paused=bool(meal.get("paused")),
                        skipped=occurrence == skipped_occurrence,
                        skippable=occurrence == skippable_occurrence,
                    )
                )
        return sorted(
            feedings, key=lambda feeding: feeding.time.astimezone(timezone.utc)
        )

    def is_meal_skipped(self, meal_number: int) -> bool:
        """Return `True` if the next occurrence of the meal is skipped.

        A skip applies to a single occurrence (see :meth:`skip_meal`); once that
        occurrence has passed, the meal is no longer reported as skipped. This
        does not consider ``paused``.

        The skip only stores a UTC date. In timezones behind UTC, an evening
        skip set after the UTC date changes carries the same date as one set
        the next day, so once tonight's meal passes, tomorrow's is reported as
        skipped until the skip is cleared or replaced.
        """
        meal = self._find_meal(self._active_meals(), meal_number)
        now = datetime.now(self._tz)
        occurrence = self._next_occurrence(meal, now)
        return occurrence is not None and occurrence == self._skipped_occurrence(
            meal, now
        )

    async def set_schedule(self, meals: list[dict[str, Any]]) -> bool:
        """Replace the meals in the active feeding schedule and activate it.

        Each meal dict has the shape returned by :attr:`active_schedule` ->
        ``meals`` (``mealNumber``, ``hour``, ``minute``, ``days``, ``portions``,
        ``paused``, ``skip``, ...). Use this for adding/removing/editing meals;
        :meth:`skip_meal` and :meth:`pause_meal` are convenience wrappers.
        """
        schedule = self.active_schedule
        if not schedule:
            raise InvalidCommandException(
                "Feeder-Robot has no active feeding schedule to update."
            )
        payload = {
            "id": schedule.get("id"),
            "name": schedule.get("name"),
            "serial": self.serial,
            "createdAt": schedule.get("created_at"),
            "meals": meals,
        }
        await self._post(
            SCHEDULE_ENDPOINT,
            json={"schedule": payload, "setActive": True},
            headers={"x-api-key": COMMAND_ENDPOINT_KEY},
        )
        data = deepcopy(self._data)
        data["state"]["active_schedule"] = {**schedule, "meals": deepcopy(meals)}
        data["state"]["updated_at"] = utcnow().isoformat()
        self._update_data(data)
        active = self.active_schedule
        return active is not None and active.get("meals") == meals

    async def skip_meal(self, meal_number: int, skip: bool = True) -> bool:
        """Skip (or un-skip) today's occurrence of the meal with ``meal_number``.

        Skipping sets the meal's ``skip`` to the current UTC date at midnight
        (e.g. ``2026-02-19T00:00:00.000``), as the Whisker app does: the feeder
        expects that date, not the meal's local date. In timezones behind UTC
        it is already tomorrow's date in the evening. Passing ``skip=False``
        clears the skip at any time.

        Raises :class:`InvalidCommandException` if the meal has no occurrence
        left today, since the feeder does not honor a skip set for a later day.
        """
        meals = self._active_meals()
        meal = self._find_meal(meals, meal_number)
        if skip:
            if self._skippable_occurrence(meal) is None:
                raise InvalidCommandException(
                    f"Meal {meal_number} has no occurrence left to skip today."
                )
            meal["skip"] = utcnow().strftime("%Y-%m-%dT00:00:00.000")
        else:
            meal["skip"] = NO_SKIP
        return await self.set_schedule(meals)

    async def pause_meal(self, meal_number: int, paused: bool = True) -> bool:
        """Pause (or resume) the meal with ``meal_number`` indefinitely."""
        meals = self._active_meals()
        self._find_meal(meals, meal_number)["paused"] = paused
        return await self.set_schedule(meals)

    async def clear_schedule(self) -> bool:
        """Clear the active feeding schedule (removes all meals)."""
        await self._post(
            f"{SCHEDULE_ENDPOINT}/clear",
            json={"serial": self.serial},
            headers={"x-api-key": COMMAND_ENDPOINT_KEY},
        )
        data = deepcopy(self._data)
        if data["state"].get("active_schedule"):
            data["state"]["active_schedule"] = {
                **data["state"]["active_schedule"],
                "meals": [],
            }
        data["state"]["updated_at"] = utcnow().isoformat()
        self._update_data(data)
        active = self.active_schedule
        return active is None or active.get("meals") == []

    @staticmethod
    def parse_websocket_message(data: dict) -> dict | None:
        """Parse a wesocket message."""
        if (data_type := data["type"]) == "data":
            return cast(dict, data["payload"]["data"]["feeder_unit_by_pk"])
        if data_type == "error":
            _LOGGER.error(data)
        elif data_type not in ("connection_ack", "ka", "complete"):
            _LOGGER.debug(data)
        return None

    @classmethod
    async def fetch_for_account(cls, account: Account) -> list[dict[str, object]]:
        """Fetch robot data for account."""
        result = await account.session.post(
            FEEDER_ENDPOINT,
            json={
                "query": f"""
                    query GetFeeders {{
                        feeder_unit {FEEDER_ROBOT_MODEL}
                    }}
                """
            },
        )

        if not isinstance(result, dict):
            return []

        data = result.get("data")
        if not isinstance(data, dict):
            return []

        robots = data.get("feeder_unit")
        if isinstance(robots, list):
            return [r for r in robots if isinstance(r, dict)]

        return []

    async def _ws_config_factory(self) -> dict[str, Any]:
        """Return the WebSocket configuration."""
        auth = await self._account.get_bearer_authorization()
        return {
            "url": FEEDER_ENDPOINT,
            "headers": {"sec-websocket-protocol": "graphql-ws"},
            "connection_init": {
                "type": "connection_init",
                "payload": {"headers": {"Authorization": auth}},
            },
        }

    async def _ws_subscribe(self, ws: aiohttp.ClientWebSocketResponse) -> None:
        """Subscribe to the WebSocket for updates."""
        self._ws_subscription_id = str(uuid4())
        await ws.send_json(
            {
                "type": "start",
                "id": self._ws_subscription_id,
                "payload": {
                    "query": f"""
                        subscription GetFeeder($id: Int!) {{
                            feeder_unit_by_pk(id: $id) {FEEDER_ROBOT_MODEL}
                        }}
                    """,
                    "variables": {"id": self.id},
                },
            }
        )

    async def _ws_unsubscribe(self, ws: aiohttp.ClientWebSocketResponse) -> None:
        """Unsubscribe from WebSocket updates."""
        if self._ws_subscription_id:
            await ws.send_json({"id": self._ws_subscription_id, "type": "stop"})
            self._ws_subscription_id = None

    def _ws_message_handler(self, data: dict) -> None:
        """Handle a message from the WebSocket."""
        parsed = self.parse_websocket_message(data)
        if isinstance(parsed, dict) and str(parsed.get(self._data_id)) == self.id:
            self._update_data(parsed)

    _WS_PROTOCOL: ClassVar[WebSocketProtocol] = WebSocketProtocol(
        ws_config_factory=_ws_config_factory,
        subscribe_factory=_ws_subscribe,
        unsubscribe_factory=_ws_unsubscribe,
        message_handler=_ws_message_handler,
    )

    def _build_transport(self) -> WebSocketMonitor:
        """Build the transport."""
        return self._account.get_monitor_for(type(self), self._WS_PROTOCOL)
