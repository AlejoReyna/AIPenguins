"""Connect four reserve guests only while the original disco scene is active."""
import asyncio
import copy
import logging
import time

from bots import __main__ as entrypoint
from bots import party
from bots.manager import BotManager

RESERVE_GUESTS = frozenset(spec["username"] for spec in party.GUESTS[:-1])
logger = logging.getLogger("bots.party")


class OnDemandParty(party.PartyCoordinator):
    def __init__(self, manager, reserve):
        super().__init__(manager, clock=time.monotonic, rng=manager.rng)
        self.reserve = reserve

    async def _run_scene(self, scene):
        stop = asyncio.Event()
        tasks = []
        scene_manager = copy.copy(self.manager)
        scene_manager.sessions = [*self.manager.sessions, *self.reserve]
        scene.manager = scene_manager
        try:
            if not self._current_scene(scene) or not scene._publish({"status": "arriving"}):
                return
            tasks = [
                asyncio.create_task(self.manager._run_session(session, stop),
                                    name=f"party-guest-{session.bot.username}")
                for session in self.reserve
            ]
            deadline = self.clock() + 12
            while scene.missing_guests() and self.clock() < deadline:
                if not self._current_scene(scene):
                    return
                await asyncio.sleep(0.2)
            if self._current_scene(scene):
                await scene.run()
        except Exception:
            logger.exception("Party scene %s failed", scene.scene_id)
            if self._current_scene(scene):
                scene._publish({"status": "failed", "failed_reason": "error"})
        finally:
            stop.set()
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            await asyncio.gather(*(session.close() for session in self.reserve),
                                 return_exceptions=True)
            if self._scene is scene:
                self._scene = None
                self._task = None

    def _current_scene(self, scene):
        state = self.party_signal.read() or {}
        return (state.get("scene_id") == scene.scene_id
                and state.get("status") in ("requested", "arriving", "ready", "dancing"))


class PublicBotManager(BotManager):
    def __init__(self, config, registry):
        super().__init__(config, registry)
        regular = [s for s in self.sessions if s.bot.username not in RESERVE_GUESTS]
        reserve = [s for s in self.sessions if s.bot.username in RESERVE_GUESTS]
        if len(regular) != 14 or {s.bot.username for s in reserve} != RESERVE_GUESTS:
            raise RuntimeError("Expected 14 regular bots and four reserve party guests")
        self.sessions = regular
        if self.party is not None:
            self.party = OnDemandParty(self, reserve)


if __name__ == "__main__":
    entrypoint.BotManager = PublicBotManager
    entrypoint.main()
