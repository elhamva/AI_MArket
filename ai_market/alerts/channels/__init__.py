"""Delivery channels. Each returns a DeliveryResult; none of them raise on
provider failure - a failed send is recorded, not fatal to the run."""

from .base import Channel, DeliveryResult
from .console import ConsoleChannel
from .email import ResendChannel, SendGridChannel
from .sms import TwilioChannel
from .registry import build_channels, get_channel

__all__ = [
    "Channel",
    "ConsoleChannel",
    "DeliveryResult",
    "ResendChannel",
    "SendGridChannel",
    "TwilioChannel",
    "build_channels",
    "get_channel",
]
