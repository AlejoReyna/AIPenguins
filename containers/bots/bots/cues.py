"""Scripted cues: fixed lines a human can trigger for a recorded scene.

A cue is a stage direction, not dialogue: when a human in the cue's room says the
trigger line while every performer is in that room, each performer says its fixed
line in order through the normal room queue (typing delay, output filter, dialog
log). No model is called, so a cue costs $0 and always says the same thing.

After a cue fires the performers stay quiet towards that human for
``quiet_seconds``, so the scene's last word (the human's own reaction) does not
get an improvised answer.

``STAGED`` keeps the performers posted in the cue's room (home room override and
no wandering) while a recording is planned. ``BOTS_STAGED`` overrides it
(``user:room,user:room``; empty = nobody staged). Empty ``STAGED`` to give the
performers back their normal day.
"""
from dataclasses import dataclass
import os
import re

from . import text


@dataclass(frozen=True)
class Cue:
    name: str
    room: int
    trigger: tuple      # folded phrases; any one of them fires the cue
    lines: tuple        # (username, line) in speaking order
    quiet_seconds: float = 45.0

    def matches(self, room, message):
        if int(room) != self.room:
            return False
        folded = ' '.join(re.findall(r'[a-z0-9]+', text.fold(str(message))))
        return any(phrase in folded for phrase in self.trigger)

    @property
    def performers(self):
        return tuple(username for username, _line in self.lines)


# Final scene of the "AI penguins" short at the Dock (room 800).
DOCK_AI_PENGUINS = Cue(
    name='muelle-ai-penguins',
    room=800,
    trigger=('if you were ai penguins', 'shame if you were ai', 'si fueran pinguinos ia',
             'si fueran pinguinos de ia'),
    lines=(('salitre', 'You are absolutely right!'),
           ('mambo', "You've hit your session limit.")),
)

CUES = (DOCK_AI_PENGUINS,)

# username -> room the penguin stays in while a scene is being recorded.
STAGED = {'salitre': 800, 'mambo': 800}


def staged():
    raw = os.environ.get('BOTS_STAGED')
    if raw is None:
        return dict(STAGED)
    rooms = {}
    for item in raw.split(','):
        name, _sep, room = item.strip().partition(':')
        if name and room.strip().isdigit():
            rooms[name.strip().lower()] = int(room)
    return rooms


def staged_room(username):
    return staged().get(str(username).lower())


# Penguins who always take a "follow me" for a recorded scene: their post, schedule and
# coverage rules do not hold them back. ``BOTS_FOLLOWERS`` overrides it (``user,user``;
# empty = nobody). Empty ``FOLLOWERS`` to give them their normal day back.
FOLLOWERS = {'pacopregon'}


def is_follower(username):
    raw = os.environ.get('BOTS_FOLLOWERS')
    names = FOLLOWERS if raw is None else {n.strip().lower() for n in raw.split(',') if n.strip()}
    return str(username).lower() in names


# Where each staged penguin stands (stage pixels), so performers never share one spot.
STAGED_POINTS = {'mambo': (330, 250), 'salitre': (450, 250)}
