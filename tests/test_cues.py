"""Scripted scene cues: fixed lines, fixed order, no model, and a quiet ending."""
import os
import unittest
from unittest.mock import patch

from bots import cues

from test_brain import FakeVoice, fixture
from test_director import drain, sent

CUE = cues.Cue(name='test', room=120, trigger=('if you were ai penguins',),
               lines=(('titogroove', 'You are absolutely right!'),
                      ('mambo', "You've hit your session limit.")))
LINE = "It'd be a shame if you were AI penguins... right?"


class CueTests(unittest.IsolatedAsyncioTestCase):
    async def make(self):
        provider = FakeVoice()
        manager = fixture(provider=provider)
        self.addAsyncCleanup(manager.close)
        manager.director.cues = (CUE,)
        return manager, provider, manager.director

    def test_trigger_ignores_case_punctuation_and_other_rooms(self):
        self.assertTrue(CUE.matches(120, LINE))
        self.assertTrue(CUE.matches(120, 'IF YOU WERE AI-PENGUINS'))
        self.assertFalse(CUE.matches(800, LINE))
        self.assertFalse(CUE.matches(120, 'you are penguins'))
        self.assertTrue(cues.DOCK_AI_PENGUINS.matches(800, LINE))

    async def test_cue_says_the_fixed_lines_in_order_without_the_model(self):
        manager, provider, director = await self.make()
        await director.on_chat(manager.sessions[0], 999, LINE)
        await drain(director)
        self.assertEqual(sent(manager), [('titogroove', 'You are absolutely right!'),
                                         ('mambo', "You've hit your session limit.")])
        self.assertEqual(provider.calls, [])

    async def test_the_humans_reaction_after_the_cue_gets_no_answer(self):
        manager, provider, director = await self.make()
        await director.on_chat(manager.sessions[0], 999, LINE)
        await drain(director)
        await director.on_chat(manager.sessions[0], 999, 'Lola ****')
        await drain(director)
        self.assertEqual(len(sent(manager)), 2)
        now = director.clock()
        director.clock = lambda: now + CUE.quiet_seconds + 1
        await director.on_chat(manager.sessions[0], 999, 'Lola, hola')
        await drain(director)
        self.assertEqual(sorted(name for name, _line in sent(manager)),
                         ['lolaritmo', 'mambo', 'titogroove'])

    async def test_missing_performer_falls_back_to_normal_dialogue(self):
        manager, provider, director = await self.make()
        director.cues = (cues.Cue(name='x', room=120, trigger=CUE.trigger,
                                  lines=(('salitre', 'Hola'),)),)
        await director.on_chat(manager.sessions[0], 999, 'Lola, ' + LINE)
        await drain(director)
        self.assertEqual([name for name, _line in sent(manager)], ['lolaritmo'])


class StagedTests(unittest.TestCase):
    def test_env_overrides_the_default_stage(self):
        with patch.dict(os.environ, {'BOTS_STAGED': ''}):
            self.assertIsNone(cues.staged_room('mambo'))
        with patch.dict(os.environ, {'BOTS_STAGED': 'Mambo:800, bad, salitre:x'}):
            self.assertEqual(cues.staged(), {'mambo': 800})
        env = {k: v for k, v in os.environ.items() if k != 'BOTS_STAGED'}
        with patch.dict(os.environ, env, clear=True):
            self.assertEqual(cues.staged_room('Salitre'), 800)

    def test_staged_penguin_is_homed_in_its_room_and_stays_there(self):
        with patch.dict(os.environ, {'BOTS_STAGED': 'mambo:800'}):
            manager = fixture()
            mambo = next(s for s in manager.sessions if s.bot.username == 'mambo')
            self.assertEqual(mambo.bot.room, 800)
            self.assertIn(800, manager.director.staged_rooms)
            self.assertEqual(mambo.bot.spawn, cues.STAGED_POINTS['mambo'])


if __name__ == '__main__':
    unittest.main()
