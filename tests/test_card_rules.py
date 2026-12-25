"""Rule and conservation regressions for the existing fictional card games."""
import unittest
from cogs.blackjack import score,settle_return,hand_display,card_labels
from utils.poker import rank_five,best_hand,distribute_pots,validate_chips

class CardRuleTests(unittest.TestCase):
    def test_blackjack_aces_and_naturals(self):
        self.assertEqual(score([1,1,9]),21)
        self.assertEqual(score([1,6,10]),17)
        self.assertEqual(score([13,12]),20)
        self.assertEqual(settle_return([1,13],[10,7],[],100),250)
        self.assertEqual(settle_return([1,13],[1,10],[],100),100)
        self.assertEqual(settle_return([7,7,7],[1,10],[],100),0)

    def test_blackjack_display_ranks_and_numeric_totals(self):
        self.assertEqual(card_labels([1,2,10,11,12,13]),"A · 2 · 10 · J · Q · K")
        active=hand_display([1,1,9],[10,13])
        self.assertIn("**Your total: 21**",active)
        self.assertIn("**Dealer cards:** 10 · ?",active)
        self.assertIn("**Dealer visible total: 10**",active)
        self.assertNotIn("K",active)
        self.assertNotIn("20",active)
        final=hand_display([10,6,8],[10,13],reveal=True)
        self.assertIn("**Your total: 24**",final)
        self.assertIn("**Dealer cards:** 10 · K",final)
        self.assertIn("**Dealer total: 20**",final)
        self.assertNotIn("?",final)

    def test_blackjack_dealer_hits_sixteen_stands_soft_seventeen(self):
        dealer=[10,6]
        self.assertEqual(settle_return([10,8],dealer,[5],100),0)
        self.assertEqual(dealer,[10,6,5])
        dealer=[1,6]
        self.assertEqual(settle_return([10,8],dealer,[4],100),200)
        self.assertEqual(dealer,[1,6])
        self.assertEqual(settle_return([10,10,5],[10,6],[],100),0)

    def test_poker_hand_rankings_and_wheel(self):
        # Card encoding: rank = card % 13 + 2; suit = card // 13.
        royal=rank_five([8,9,10,11,12])
        quads=rank_five([12,25,38,51,11])
        house=rank_five([12,25,38,11,24])
        flush=rank_five([0,2,4,7,11])
        straight=rank_five([0,14,28,42,12])
        three=rank_five([12,25,38,0,1])
        two_pair=rank_five([12,25,11,24,0])
        pair=rank_five([12,25,11,8,0])
        high=rank_five([12,24,36,3,19])
        self.assertEqual([r[0] for r in (royal,quads,house,flush,straight,three,two_pair,pair,high)],list(reversed(range(9))))
        self.assertEqual(straight,(4,5))
        self.assertEqual(best_hand([8,9,10,11,12,0,1]),royal)

    def test_poker_side_pot_and_odd_credit_distribution(self):
        self.assertEqual(distribute_pots({"a":100,"b":200,"c":200},
            {"a":(8,14),"b":(2,10),"c":(1,8)},["b","c","a"]),
            {"a":300,"b":200,"c":0})
        self.assertEqual(distribute_pots({"a":3,"b":3,"c":3},
            {"a":(1,4),"b":(1,4)},["b","c","a"]),{"a":4,"b":5,"c":0})
        self.assertEqual(distribute_pots({"a":100,"b":150,"c":200},
            {"b":(2,8),"c":(1,9)},["a","b","c"]),{"a":0,"b":400,"c":50})

    def test_poker_conservation_rejects_corrupted_chips(self):
        state={"players":["1","2"],"stacks":{"1":98,"2":99},
               "bets":{"1":2,"2":1},"contributions":{"1":2,"2":1}}
        validate_chips(state,100)
        state["stacks"]["1"]+=1
        with self.assertRaisesRegex(ValueError,"conservation"):
            validate_chips(state,100)
