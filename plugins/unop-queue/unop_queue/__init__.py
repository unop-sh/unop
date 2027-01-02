"""Message brokers for unop. Each class is a connection, the trigger, and the event sink of its broker,
because all three get the table [plugins.<name>]. Redis, NATS, and MQTT use the standard library only."""

from .amqp import Amqp
from .kafka import Kafka
from .mqtt import Mqtt
from .nats import Nats
from .redis import Redis

__all__ = ["Amqp", "Kafka", "Mqtt", "Nats", "Redis"]
