"""Pure game rules. All mini-games are free and award no RC."""
from collections import Counter

def board_winner(board, streak):
    """Rectangular board of 0 (empty), 1 and 2."""
    rows,cols=len(board),len(board[0])
    for r in range(rows):
        for c in range(cols):
            player=board[r][c]
            if not player:
                continue
            for dr,dc in ((0,1),(1,0),(1,1),(1,-1)):
                end_r,end_c=r+(streak-1)*dr,c+(streak-1)*dc
                if 0<=end_r<rows and 0<=end_c<cols and all(board[r+j*dr][c+j*dc]==player for j in range(streak)):
                    return player
    return 0

def place(board,column,player,gravity=False):
    if player not in (1,2):
        raise ValueError("Invalid player")
    rows,cols=len(board),len(board[0])
    if gravity:
        if not 0<=column<cols:
            raise ValueError("Invalid column")
        for r in range(rows-1,-1,-1):
            if not board[r][column]:
                board[r][column]=player
                return
    else:
        if not 0<=column<rows*cols:
            raise ValueError("Invalid square")
        r,c=divmod(column,cols)
        if not board[r][c]:
            board[r][c]=player
            return
    raise ValueError("That move is unavailable")

def wordle_marks(answer,guess):
    if len(answer)!=5 or len(guess)!=5:
        raise ValueError("Five letters required")
    marks=[0]*5
    remaining=Counter()
    for i,(a,g) in enumerate(zip(answer,guess)):
        if a==g:
            marks[i]=2
        else:
            remaining[a]+=1
    for i,g in enumerate(guess):
        if marks[i]==0 and remaining[g]:
            marks[i]=1
            remaining[g]-=1
    return marks

WORDS=("apple","brave","charm","dance","eagle","flame","grape","honey",
       "ivory","jelly","kneel","lemon","maple","night","ocean","piano",
       "queen","river","stone","tiger","unity","vivid","whale","zebra",
       "bloom","crown","drift","ember","frost","globe","light","pearl")
HANGMAN_WORDS=WORDS+("guitar","galaxy","planet","diamond","lantern","rainbow",
                     "thunder","rooster","mountain","keyboard","volcano")
TRIVIA=(
    ("Which planet is known as the Red Planet?","Mars",("Venus","Jupiter","Saturn")),
    ("How many sides does a hexagon have?","6",("5","7","8")),
    ("What is the chemical symbol for gold?","Au",("Ag","Fe","Cu")),
    ("Which ocean is the largest?","Pacific",("Atlantic","Indian","Arctic")),
    ("What is the capital of Japan?","Tokyo",("Kyoto","Osaka","Seoul")),
    ("What number is 12 multiplied by 12?","144",("124","132","156")),
    ("What instrument normally has 88 keys?","Piano",("Trumpet","Violin","Flute")),
    ("Which animal is a marsupial?","Kangaroo",("Elephant","Penguin","Dolphin")),
    ("Which gas is most abundant in Earth's atmosphere?","Nitrogen",("Oxygen","Carbon dioxide","Helium")),
    ("How many pieces does each player start with in standard chess?","16",("12","20","24")),
    ("What is the largest planet in our solar system?","Jupiter",("Mars","Neptune","Earth")),
    ("Which shape has exactly three sides?","Triangle",("Square","Pentagon","Circle")),
)
