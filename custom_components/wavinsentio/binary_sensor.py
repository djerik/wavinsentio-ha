"""Binary sensor platform for Wavin Sentio room notifications and heating state."""

from dataclasses import dataclass

from homeassistant.components.binary_sensor import (
    BinarySensorDeviceClass,
    BinarySensorEntity,
    BinarySensorEntityDescription,
)
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.update_coordinator import CoordinatorEntity
from wavinsentio.wavinsentio import Room

from . import WavinSentioDataCoordinator
from .const import CONF_DEVICE_NAME, DOMAIN


@dataclass(frozen=True, kw_only=True)
class WavinSentioNotificationDescription(BinarySensorEntityDescription):
    """Describes a binary sensor that is on while a room reports a notification."""

    notification_key: str


NOTIFICATIONS = (
    WavinSentioNotificationDescription(
        key="low_battery",
        notification_key="KEY_ROOM_PERIPHERAL_LOW_BATTERY",
        device_class=BinarySensorDeviceClass.BATTERY,
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    WavinSentioNotificationDescription(
        key="peripheral_lost",
        translation_key="peripheral_lost",
        notification_key="KEY_ROOM_PERIPHERAL_LOST",
        device_class=BinarySensorDeviceClass.PROBLEM,
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    WavinSentioNotificationDescription(
        key="frost_protection",
        translation_key="frost_protection",
        notification_key="KEY_ROOM_FROST_PROTECTION_ACTIVE",
        icon="mdi:snowflake-alert",
    ),
)


async def async_setup_entry(hass: HomeAssistant, entry, async_add_entities):
    """Set up the notification and heating binary sensors for every room."""
    dataservice = hass.data[DOMAIN].get("coordinator" + entry.data[CONF_DEVICE_NAME])
    entities: list[BinarySensorEntity] = [
        WavinSentioRoomNotificationSensor(dataservice, room, description)
        for room in dataservice.get_rooms()
        for description in NOTIFICATIONS
    ]
    entities.extend(
        WavinSentioRoomHeatingSensor(dataservice, room)
        for room in dataservice.get_rooms()
    )
    async_add_entities(entities)


class WavinSentioRoomNotificationSensor(CoordinatorEntity, BinarySensorEntity):
    """Binary sensor that is on while the room reports the notification."""

    entity_description: WavinSentioNotificationDescription
    _attr_has_entity_name = True

    def __init__(
        self,
        dataservice: WavinSentioDataCoordinator,
        room: Room,
        description: WavinSentioNotificationDescription,
    ) -> None:
        """Initialize the binary sensor."""
        super().__init__(dataservice)
        self.entity_description = description
        self._dataservice = dataservice
        self._room_id = room.id
        self._room_name = room.titlePersonalized
        self._attr_unique_id = f"{dataservice.device_name}-{room.id}-{description.key}"

    def _notification(self):
        """Return the matching notification of the room, or None."""
        room = self._dataservice.get_room(self._room_id)
        if room is None:
            return None
        for notification in room.notifications:
            if notification.key == self.entity_description.notification_key:
                return notification
        return None

    @property
    def is_on(self) -> bool:
        """Return true while the room reports the notification."""
        return self._notification() is not None

    @property
    def extra_state_attributes(self):
        """Return when the notification was raised."""
        notification = self._notification()
        if notification is None:
            return {}
        return {"since": notification.timestamp}

    @property
    def device_info(self):
        """Return device information, shared with the room's other entities."""
        return {
            "identifiers": {(DOMAIN, self._room_id)},
            "name": self._room_name,
            "manufacturer": "Wavin",
            "model": "Sentio",
        }


class WavinSentioRoomHeatingSensor(CoordinatorEntity, BinarySensorEntity):
    """Binary sensor that is on while the room is being heated."""

    _attr_device_class = BinarySensorDeviceClass.HEAT
    _attr_has_entity_name = True
    _attr_translation_key = "heating"

    def __init__(self, dataservice: WavinSentioDataCoordinator, room: Room) -> None:
        """Initialize the binary sensor."""
        super().__init__(dataservice)
        self._dataservice = dataservice
        self._room_id = room.id
        self._room_name = room.titlePersonalized
        self._attr_unique_id = f"{dataservice.device_name}-{room.id}-heating"

    @property
    def is_on(self) -> bool | None:
        """Return true while the room is being heated."""
        room = self._dataservice.get_room(self._room_id)
        if room is None or room.temperatureState is None:
            return None
        return room.temperatureState == "TEMPERATURE_STATE_HEATING"

    @property
    def device_info(self):
        """Return device information, shared with the room's other entities."""
        return {
            "identifiers": {(DOMAIN, self._room_id)},
            "name": self._room_name,
            "manufacturer": "Wavin",
            "model": "Sentio",
        }
