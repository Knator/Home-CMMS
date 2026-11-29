"""How a notification reaches a person.

Each channel knows whether it is set up, what address a person has on it, and
how to deliver one message. Email is the only one today; the shape is there so
ntfy, Pushover, Discord or a Home Assistant webhook can be added the way Uptime
Kuma adds providers — a class here, a card on the Settings page — without the
reminder code that decides *what* to send changing at all.
"""
from app import mail


class ChannelError(Exception):
    """A delivery that failed, with a message fit to show an admin."""


class Channel:
    key = None
    label = None

    def is_configured(self):
        raise NotImplementedError

    def address_for(self, user):
        """Where this person is reached on this channel, or None."""
        raise NotImplementedError

    def send(self, address, subject, body):
        raise NotImplementedError


class EmailChannel(Channel):
    key = 'email'
    label = 'Email'

    def is_configured(self):
        return mail.MailConfig.from_settings().is_configured

    def address_for(self, user):
        return (user.email or '').strip() or None

    def send(self, address, subject, body):
        try:
            mail.send_mail(address, subject, body)
        except mail.MailError as failure:
            raise ChannelError(str(failure)) from failure


CHANNELS = {channel.key: channel for channel in (EmailChannel(),)}


def configured_channels():
    return [channel for channel in CHANNELS.values() if channel.is_configured()]
