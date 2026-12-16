import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock
from utils.fun_games import board_winner, place, wordle_marks
from cogs.fun_games import BoardView, TriviaView

class RulesTests(unittest.TestCase):
    def test_tic_tac_toe(self):
        board=[[0]*3 for _ in range(3)]
        for i in (0,4,8):
            place(board,i,1)
        self.assertEqual(board_winner(board,3),1)
        with self.assertRaises(ValueError):
            place(board,4,2)

    def test_connect_four_gravity_and_line(self):
        board=[[0]*7 for _ in range(6)]
        for c in (0,1,2,3):
            place(board,c,2,True)
        self.assertEqual(board_winner(board,4),2)
        self.assertEqual(board[-1][:4],[2]*4)
        for _ in range(5):
            place(board,0,1,True)
        with self.assertRaises(ValueError):
            place(board,0,2,True)

    def test_wordle_duplicate_letters(self):
        self.assertEqual(wordle_marks("apple","allee"),[2,1,0,0,2])
        self.assertEqual(wordle_marks("apple","apple"),[2]*5)
        self.assertEqual(wordle_marks("apple","zzzzz"),[0]*5)

class GameViewTests(unittest.IsolatedAsyncioTestCase):
    def interaction(self,user):
        return SimpleNamespace(id=100,guild_id=1,user=SimpleNamespace(id=user),
           response=SimpleNamespace(send_message=AsyncMock(),edit_message=AsyncMock()))

    async def test_challenger_cannot_accept_or_play_out_of_turn(self):
        cog=SimpleNamespace(record=AsyncMock())
        creator=self.interaction(1)
        view=BoardView(cog,creator,SimpleNamespace(id=2),False)
        self.addCleanup(view.stop)
        await view.challenge(creator,True)
        self.assertFalse(view.started)
        invitee=self.interaction(2)
        await view.challenge(invitee,True)
        self.assertTrue(view.started)
        await view.play(invitee,0)
        self.assertEqual(view.board[0][0],0)
        for user,index in [(1,0),(2,3),(1,1),(2,4),(1,2)]:
            await view.play(self.interaction(user),index)
        self.assertTrue(view.finished)
        cog.record.assert_awaited_once_with(1,100,"tictactoe",[(1,"win",0,0),(2,"loss",0,0)])

    async def test_stale_quiz_answer_is_rejected(self):
        cog=SimpleNamespace(record=AsyncMock())
        i=self.interaction(1)
        view=TriviaView(cog,i,"quiz")
        self.addCleanup(view.stop)
        await view.choose(i,view.options.index(view.questions[0][1]),0)
        self.assertEqual(view.index,1)
        self.assertEqual(view.score,1)
        await view.choose(i,0,0)
        self.assertEqual(view.index,1)
        self.assertEqual(view.score,1)
