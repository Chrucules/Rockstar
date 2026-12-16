"""Free, interactive chat games with owner-scoped controls and no wagers."""
import asyncio
import logging
import secrets

import discord
from utils.embeds import branded_embed
from discord import app_commands
from discord.ext import commands

from utils.fun_games import board_winner, place, wordle_marks, WORDS, HANGMAN_WORDS, TRIVIA

log=logging.getLogger(__name__)
RNG=secrets.SystemRandom()
COLOR=0xFFD700
SCHEMA="""CREATE TABLE IF NOT EXISTS rc_fun_results (
    guild_id BIGINT NOT NULL,game_id BIGINT NOT NULL,user_id BIGINT NOT NULL,
    game TEXT NOT NULL,outcome TEXT NOT NULL CHECK(outcome IN ('win','loss','draw')),
    score INTEGER NOT NULL DEFAULT 0,max_score INTEGER NOT NULL DEFAULT 0,
    completed_at TIMESTAMPTZ NOT NULL DEFAULT now(),PRIMARY KEY(guild_id,game_id,user_id)
); CREATE INDEX IF NOT EXISTS rc_fun_results_user ON rc_fun_results(guild_id,user_id,game);"""

def embed(title,body):
    return branded_embed(section="Entertainment", title="⭐ "+title,description=body,color=COLOR)

class GameView(discord.ui.View):
    def __init__(self,cog,i,game,players):
        super().__init__(timeout=180)
        self.cog=cog
        self.guild=i.guild_id
        self.game_id=i.id
        self.game=game
        self.players=players
        self.lock=asyncio.Lock()
        self.finished=False
        self.message=None

    async def interaction_check(self,i):
        if i.user.id not in self.players:
            await i.response.send_message("This isn't your game.",ephemeral=True)
            return False
        return True

    def close(self):
        self.finished=True
        for child in self.children:
            child.disabled=True
        self.stop()

    async def on_timeout(self):
        async with self.lock:
            if self.finished:
                return
            self.close()
            if self.message:
                try:
                    await self.message.edit(content="Game expired. Start a new one to play again.",view=self,allowed_mentions=discord.AllowedMentions.none())
                except discord.HTTPException:
                    pass

    async def publish(self,i,title,body):
        await i.response.send_message(embed=embed(title,body),view=self,allowed_mentions=discord.AllowedMentions.none())
        self.message=await i.original_response()

    async def finish(self,i,title,body,outcomes):
        self.close()
        await i.response.edit_message(embed=embed(title,body),view=self,allowed_mentions=discord.AllowedMentions.none())
        await self.cog.record(self.guild,self.game_id,self.game,outcomes)

class BoardView(GameView):
    def __init__(self,cog,i,opponent,gravity):
        super().__init__(cog,i,"connect4" if gravity else "tictactoe",(i.user.id,opponent.id))
        self.gravity=gravity
        self.title="Connect Four" if gravity else "Tic-Tac-Toe"
        self.board=[[0]*7 for _ in range(6)] if gravity else [[0]*3 for _ in range(3)]
        self.turn=1
        self.started=False
        for label,accept,style in (("Accept",True,discord.ButtonStyle.success),("Decline",False,discord.ButtonStyle.secondary)):
            button=discord.ui.Button(label=label,style=style)
            async def choose(j,accept=accept):
                await self.challenge(j,accept)
            button.callback=choose
            self.add_item(button)

    async def challenge(self,i,accept):
        async with self.lock:
            if self.finished or self.started or i.user.id!=self.players[1]:
                await i.response.send_message("Only the invited player can respond to the challenge.",ephemeral=True)
                return
            if not accept:
                self.close()
                await i.response.edit_message(embed=embed(self.title,"Challenge declined."),view=self)
                return
            self.started=True
            self.clear_items()
            for index in range(7 if self.gravity else 9):
                button=discord.ui.Button(label=str(index+1),style=discord.ButtonStyle.secondary,row=index//5 if self.gravity else index//3)
                async def play(j,index=index):
                    await self.play(j,index)
                button.callback=play
                self.add_item(button)
            await i.response.edit_message(embed=embed(self.title,self.body()+f"\nTurn: <@{self.players[0]}>"),view=self,allowed_mentions=discord.AllowedMentions.none())

    def body(self):
        symbols=("⚪","🔴","🟡") if self.gravity else ("⬜","❌","⭕")
        grid="\n".join("".join(symbols[cell] for cell in row) for row in self.board)
        if self.gravity:
            grid+="\n1️⃣2️⃣3️⃣4️⃣5️⃣6️⃣7️⃣"
        return grid+f"\n\n{symbols[1]} <@{self.players[0]}> · {symbols[2]} <@{self.players[1]}>"

    async def play(self,i,index):
        async with self.lock:
            if self.finished or not self.started or i.user.id!=self.players[self.turn-1]:
                await i.response.send_message("It isn't your turn.",ephemeral=True)
                return
            try:
                place(self.board,index,self.turn,self.gravity)
            except ValueError as exc:
                await i.response.send_message(str(exc),ephemeral=True)
                return
            win=board_winner(self.board,4 if self.gravity else 3)
            if win:
                outcomes=[(u,"win" if n+1==win else "loss",0,0) for n,u in enumerate(self.players)]
                await self.finish(i,self.title,self.body()+f"\n\n**<@{self.players[win-1]}> wins!**",outcomes)
                return
            if all(all(row) for row in self.board):
                await self.finish(i,self.title,self.body()+"\n\nDraw!",[(u,"draw",0,0) for u in self.players])
                return
            self.turn=3-self.turn
            for n,b in enumerate(self.children):
                b.disabled=bool(self.board[0][n]) if self.gravity else bool(self.board[n//3][n%3])
                if b.disabled and not self.gravity:
                    b.label="X" if self.board[n//3][n%3]==1 else "O"
            await i.response.edit_message(embed=embed(self.title,self.body()+f"\nTurn: <@{self.players[self.turn-1]}>"),view=self,allowed_mentions=discord.AllowedMentions.none())

class GuessModal(discord.ui.Modal):
    def __init__(self,game):
        super().__init__(title="Enter a guess")
        self.game=game
        self.guess=discord.ui.TextInput(label="Letter" if game.game=="hangman" else "Five-letter guess",
                                        min_length=1 if game.game=="hangman" else 5,
                                        max_length=1 if game.game=="hangman" else 5)
        self.add_item(self.guess)

    async def on_submit(self,i):
        await self.game.submit(i,self.guess.value.strip().lower())

class WordView(GameView):
    def __init__(self,cog,i,game):
        super().__init__(cog,i,game,(i.user.id,))
        self.answer=secrets.choice(HANGMAN_WORDS if game=="hangman" else WORDS)
        self.letters=set()
        self.guesses=[]
        button=discord.ui.Button(label="Guess",style=discord.ButtonStyle.primary)
        async def open_modal(j):
            if self.finished:
                await j.response.send_message("Game expired.",ephemeral=True)
            else:
                await j.response.send_modal(GuessModal(self))
        button.callback=open_modal
        self.add_item(button)

    def body(self):
        if self.game=="hangman":
            masked=" ".join(letter.upper() if letter in self.letters else "＿" for letter in self.answer)
            wrong=sorted(self.letters-set(self.answer))
            return f"**{masked}**\nWrong letters: {', '.join(wrong).upper() or 'None'}\nMistakes: {len(wrong)}/6"
        lines=[]
        for guess in self.guesses:
            lines.append(" ".join(guess.upper())+"\n"+"".join(("⬛","🟨","🟩")[m] for m in wordle_marks(self.answer,guess)))
        return ("\n\n".join(lines) or "Guess the hidden five-letter word.")+f"\n\nAttempts: {len(self.guesses)}/6 · Any five ASCII letters accepted."

    async def submit(self,i,guess):
        async with self.lock:
            if self.finished or i.user.id!=self.players[0]:
                await i.response.send_message("Game unavailable.",ephemeral=True)
                return
            if not guess.isascii() or not guess.isalpha() or len(guess)!=(1 if self.game=="hangman" else 5):
                await i.response.send_message("Enter the requested number of letters.",ephemeral=True)
                return
            if self.game=="hangman":
                if guess in self.letters:
                    await i.response.send_message("You already guessed that letter.",ephemeral=True)
                    return
                self.letters.add(guess)
                won=set(self.answer)<=self.letters
                lost=len(self.letters-set(self.answer))>=6
            else:
                self.guesses.append(guess)
                won=guess==self.answer
                lost=len(self.guesses)>=6
            if won or lost:
                await self.finish(i,self.game.title(),self.body()+f"\n\n{'Correct!' if won else 'Out of guesses.'} Answer: **{self.answer.upper()}**",
                                  [(self.players[0],"win" if won else "loss",0,0)])
            else:
                await i.response.edit_message(embed=embed(self.game.title(),self.body()),view=self)

class TriviaView(GameView):
    def __init__(self,cog,i,game):
        super().__init__(cog,i,game,(i.user.id,))
        self.questions=RNG.sample(TRIVIA,1 if game=="trivia" else 5)
        self.index=0
        self.score=0
        self.options=[]
        self.question_buttons()

    def question_buttons(self):
        self.clear_items()
        _,correct,wrong=self.questions[self.index]
        choices=[correct,*wrong]
        RNG.shuffle(choices)
        self.options=choices
        revision=self.index
        for n,option in enumerate(choices):
            button=discord.ui.Button(label=option,style=discord.ButtonStyle.secondary)
            async def answer(i,n=n,revision=revision):
                await self.choose(i,n,revision)
            button.callback=answer
            self.add_item(button)

    def body(self):
        return f"Question {self.index+1}/{len(self.questions)} · Score {self.score}\n\n**{self.questions[self.index][0]}**"

    async def choose(self,i,n,revision):
        async with self.lock:
            if self.finished or self.index!=revision:
                await i.response.send_message("That question has ended.",ephemeral=True)
                return
            correct=self.questions[self.index][1]
            result=f"Correct! **{correct}**" if self.options[n]==correct else f"Incorrect. Answer: **{correct}**"
            self.score+=int(self.options[n]==correct)
            self.index+=1
            if self.index==len(self.questions):
                won=self.score*2>len(self.questions)
                await self.finish(i,self.game.title(),result+f"\n\nFinal score: **{self.score}/{len(self.questions)}**",
                                  [(self.players[0],"win" if won else "loss",self.score,len(self.questions))])
                return
            self.question_buttons()
            await i.response.edit_message(embed=embed(self.game.title(),result+"\n\n"+self.body()),view=self)

class FunGames(commands.Cog):
    def __init__(self,bot):
        self.bot=bot

    async def cog_load(self):
        economy=self.bot.get_cog("Economy")
        if economy and economy.db.pool:
            async with economy.db.pool.acquire() as c,c.transaction():
                await c.execute("SELECT pg_advisory_xact_lock(748291043)")
                await c.execute(SCHEMA)

    async def record(self,g,game_id,game,outcomes):
        economy=self.bot.get_cog("Economy")
        if not economy or not economy.db.pool:
            return
        try:
            async with economy.db.pool.acquire() as c,c.transaction():
                await c.executemany("""INSERT INTO rc_fun_results(guild_id,game_id,user_id,game,outcome,score,max_score)
                    VALUES($1,$2,$3,$4,$5,$6,$7) ON CONFLICT DO NOTHING""",
                    [(g,game_id,u,game,result,score,maximum) for u,result,score,maximum in outcomes])
        except Exception:
            log.exception("Could not record free game result")

    async def board_game(self,i,member,gravity):
        if member.bot or member.id==i.user.id:
            await i.response.send_message("Choose another human player.",ephemeral=True)
            return
        view=BoardView(self,i,member,gravity)
        await view.publish(i,view.title,f"<@{member.id}>, <@{i.user.id}> challenged you. Accept or decline within three minutes.")

    @app_commands.command(description="Challenge a member to free tic-tac-toe")
    @app_commands.guild_only()
    async def tictactoe(self,interaction:discord.Interaction,member:discord.Member):
        await self.board_game(interaction,member,False)

    @app_commands.command(description="Challenge a member to free Connect Four")
    @app_commands.guild_only()
    async def connect4(self,interaction:discord.Interaction,member:discord.Member):
        await self.board_game(interaction,member,True)

    @app_commands.command(description="Guess a word letter by letter")
    @app_commands.guild_only()
    async def hangman(self,interaction:discord.Interaction):
        view=WordView(self,interaction,"hangman")
        await view.publish(interaction,"Hangman",view.body())

    @app_commands.command(description="Guess a five-letter word in six tries")
    @app_commands.guild_only()
    async def wordle(self,interaction:discord.Interaction):
        view=WordView(self,interaction,"wordle")
        await view.publish(interaction,"Wordle",view.body())

    @app_commands.command(description="Answer one random trivia question")
    @app_commands.guild_only()
    async def trivia(self,interaction:discord.Interaction):
        view=TriviaView(self,interaction,"trivia")
        await view.publish(interaction,"Trivia",view.body())

    @app_commands.command(description="Take a five-question multiple-choice quiz")
    @app_commands.guild_only()
    async def quiz(self,interaction:discord.Interaction):
        view=TriviaView(self,interaction,"quiz")
        await view.publish(interaction,"Quiz",view.body())

    @app_commands.command(description="Show an original random meme caption")
    async def meme(self,interaction:discord.Interaction):
        caption=secrets.choice(("Me: one more game.\nAlso me, three hours later: just one more.",
            "When the group chat is silent until you say you're going to sleep.",
            "My plan: be productive.\nMy brain: reorganize the entire desk instead.",
            "When the Wi-Fi returns and everyone suddenly becomes a different person."))
        await interaction.response.send_message(embed=embed("Meme",caption))

    @app_commands.command(description="View your completed free mini-game statistics")
    @app_commands.guild_only()
    async def funstats(self,interaction:discord.Interaction):
        await interaction.response.defer(ephemeral=True)
        economy=self.bot.get_cog("Economy")
        if not economy or not economy.db.pool:
            await interaction.followup.send("Statistics unavailable.",ephemeral=True)
            return
        async with economy.db.pool.acquire() as c:
            rows=await c.fetch("""SELECT game,count(*) AS played,count(*) FILTER (WHERE outcome='win') AS wins,
                count(*) FILTER (WHERE outcome='loss') AS losses,count(*) FILTER (WHERE outcome='draw') AS draws,
                sum(score) AS score,sum(max_score) AS maximum FROM rc_fun_results
                WHERE guild_id=$1 AND user_id=$2 GROUP BY game ORDER BY game""",interaction.guild_id,interaction.user.id)
        lines=[f"**{r['game'].title()}** · {r['played']} played · {r['wins']} W / {r['losses']} L / {r['draws']} D"+
               (f" · {r['score']}/{r['maximum']} answers" if r["maximum"] else "") for r in rows]
        await interaction.followup.send(embed=embed("Free game stats", "\n".join(lines) or "No completed games yet."),ephemeral=True)

async def setup(bot):
    await bot.add_cog(FunGames(bot))
