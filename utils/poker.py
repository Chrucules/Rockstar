"""Pure Texas Hold'em ranking and side-pot calculations."""
from collections import Counter
from itertools import combinations
import secrets

def shuffled_deck():
    cards=list(range(52))
    secrets.SystemRandom().shuffle(cards)
    return cards

def rank_five(cards):
    if len(cards)!=5 or len(set(cards))!=5 or any(not 0<=c<52 for c in cards):
        raise ValueError("Expected five distinct cards")
    ranks=[c%13+2 for c in cards]
    counts=Counter(ranks)
    groups=sorted(((n,r) for r,n in counts.items()),reverse=True)
    ordered=sorted(ranks,reverse=True)
    unique=sorted(counts)
    straight=5 if unique==[2,3,4,5,14] else max(unique) if len(unique)==5 and max(unique)-min(unique)==4 else 0
    flush=len({c//13 for c in cards})==1
    if flush and straight:
        return (8,straight)
    if groups[0][0]==4:
        return (7,groups[0][1],groups[1][1])
    if groups[0][0]==3 and groups[1][0]==2:
        return (6,groups[0][1],groups[1][1])
    if flush:
        return (5,*ordered)
    if straight:
        return (4,straight)
    if groups[0][0]==3:
        return (3,groups[0][1],*sorted((r for r,n in counts.items() if n==1),reverse=True))
    pairs=sorted((r for r,n in counts.items() if n==2),reverse=True)
    singles=sorted((r for r,n in counts.items() if n==1),reverse=True)
    if len(pairs)==2:
        return (2,*pairs,*singles)
    if pairs:
        return (1,*pairs,*singles)
    return (0,*ordered)

def best_hand(cards):
    if not 5<=len(cards)<=7 or len(set(cards))!=len(cards):
        raise ValueError("Expected five to seven distinct cards")
    return max(rank_five(hand) for hand in combinations(cards,5))

def distribute_pots(contributions, rankings, seat_order):
    """Rankings excludes folded players; seat_order starts left of dealer."""
    if any(type(v) is not int or v<0 for v in contributions.values()):
        raise ValueError("Invalid contributions")
    if len(seat_order)!=len(set(seat_order)) or set(seat_order)!=set(contributions):
        raise ValueError("Invalid seat order")
    if not set(rankings)<=set(contributions):
        raise ValueError("Unknown player")
    payouts={p:0 for p in contributions}
    previous=0
    for level in sorted(set(contributions.values())-{0}):
        contributors=[p for p,v in contributions.items() if v>=level]
        pot=(level-previous)*len(contributors)
        previous=level
        if len(contributors)==1:
            payouts[contributors[0]]+=pot
            continue
        eligible=[p for p in contributors if p in rankings]
        if not eligible:
            raise ValueError("Pot has no eligible winner")
        best=max(rankings[p] for p in eligible)
        winners=[p for p in seat_order if p in eligible and rankings[p]==best]
        share,remainder=divmod(pot,len(winners))
        for i,p in enumerate(winners):
            payouts[p]+=share+int(i<remainder)
    if sum(payouts.values())!=sum(contributions.values()):
        raise ValueError("Side-pot conservation check failed")
    return payouts



def validate_chips(state,buyin):
    """Assert no chip creation/loss while a hand is in play."""
    players=set(state["players"])
    if len(players)!=len(state["players"]) or any(set(state[k])!=players for k in ("stacks","bets","contributions")):
        raise ValueError("Invalid poker player state")
    for p in players:
        stack,bet,contributed=(state[k][p] for k in ("stacks","bets","contributions"))
        if any(type(n) is not int or n<0 for n in (stack,bet,contributed)) or bet>contributed or stack+contributed!=buyin:
            raise ValueError("Poker chip conservation check failed")
