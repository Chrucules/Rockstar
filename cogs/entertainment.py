import secrets
import discord
from utils.embeds import branded_embed
from discord import app_commands
from discord.ext import commands

class Entertainment(commands.Cog):
    def __init__(self,bot):
        self.bot=bot

    async def send(self,i,title,body):
        await i.response.send_message(embed=branded_embed(section="Entertainment", title="⭐ "+title,description=body,color=0xFFD700),allowed_mentions=discord.AllowedMentions.none())

    @app_commands.command(name="8ball",description="Ask the magic eight ball")
    async def eightball(self,interaction:discord.Interaction,question:str):
        await self.send(interaction,"8 Ball",secrets.choice(["Definitely.","Probably.","Ask again later.","Unlikely.","No.","Yes."]))

    @app_commands.command(description="Get a would-you-rather question")
    async def wouldyourrather(self,interaction:discord.Interaction):
        await self.send(interaction,"Would you rather",secrets.choice(["Explore space or the deep ocean?","Fly or teleport?","Visit the past or the future?","Live by the ocean or in the mountains?"]))

    @app_commands.command(description="Get a harmless truth or dare prompt")
    @app_commands.choices(mode=[app_commands.Choice(name=x,value=x) for x in ("truth","dare")])
    async def truthordare(self,interaction:discord.Interaction,mode:app_commands.Choice[str]):
        prompts={"truth":["What is your favorite memory?","What skill would you love to learn?"],"dare":["Describe your day using three emojis.","Invent a ridiculous superhero name."]}
        await self.send(interaction,mode.value.title(),secrets.choice(prompts[mode.value]))

    @app_commands.command(description="Generate a fictional compatibility score")
    async def ship(self,interaction:discord.Interaction,first:discord.Member,second:discord.Member):
        await self.send(interaction,"Ship",f"{first.mention} + {second.mention}: **{secrets.randbelow(101)}%** (just for fun)")

    @app_commands.command(description="Guess a random number from one to ten")
    async def guessnumber(self,interaction:discord.Interaction,guess:app_commands.Range[int,1,10]):
        answer=secrets.randbelow(10)+1
        await self.send(interaction,"Guess the number",f"The number was **{answer}**. "+("Correct!" if guess==answer else "Try again!"))

async def setup(bot):
    await bot.add_cog(Entertainment(bot))
