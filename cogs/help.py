"""Command catalog generated from the actual loaded Discord cogs."""
import discord
from discord.ext import commands
from config import EMBED_COLOR, FOOTER_TEXT, OWNER_ID

CATEGORIES = (
    ("Moderation", ("Moderation",),"🛡️"),
    ("Utility", ("Utility","Welcome","Help"),"🛠️"),
    ("Economy", ("Economy","EconomyExtras","RewardsExtra","Achievements"),"💰"),
    ("Casino", ("Casino","Blackjack","Mines","Poker","Jackpot","RPSDuel","CoinflipDuel","CasinoControls"),"🎲"),
    ("Assets", ("Businesses","Stocks","Shop","Cosmetics"),"💎"),
    ("Entertainment", ("Entertainment","FunGames"),"🎮"),
    ("Giveaways", ("Giveaways",),"🎉"),
    ("Owner", ("Owner","Eval","EconomyAdmin"),"👑"),
)
PAGE_SIZE=9

def flatten(command):
    if isinstance(command,discord.app_commands.Group):
        for child in command.commands:
            yield from flatten(child)
    else:
        yield command

def catalog(bot,owner):
    grouped={}
    mapped=set()
    for category,names,emoji in CATEGORIES:
        mapped.update(names)
        if category=="Owner" and not owner:
            continue
        lines=[]
        for name in names:
            cog=bot.get_cog(name)
            if cog:
                for entry in cog.get_app_commands():
                    for c in flatten(entry):
                        lines.append((c.qualified_name,c.description))
        if lines:
            grouped[category]=(emoji,sorted(lines))
    other=[]
    for name,cog in bot.cogs.items():
        if name not in mapped:
            # No separate legacy music category. Disabled cogs are not listed.
            for entry in cog.get_app_commands():
                for c in flatten(entry):
                    other.append((c.qualified_name,c.description))
    if other:
        grouped["Other"]=("⭐",sorted(other))
    return grouped

class HelpView(discord.ui.View):
    def __init__(self,user_id,categories):
        super().__init__(timeout=180)
        self.user_id=user_id
        self.categories=categories
        self.category=next(iter(categories))
        self.page=0
        self.message=None
        self.menu=discord.ui.Select(placeholder="Choose a command category",
            options=[discord.SelectOption(label=k,value=k,emoji=emoji,description=f"{len(entries)} commands",
                                          default=k==self.category) for k,(emoji,entries) in categories.items()])
        self.menu.callback=self.choose
        self.add_item(self.menu)
        self.previous=discord.ui.Button(label="Previous",style=discord.ButtonStyle.secondary)
        self.next=discord.ui.Button(label="Next",style=discord.ButtonStyle.secondary)
        self.previous.callback=self.prev_page
        self.next.callback=self.next_page
        self.add_item(self.previous)
        self.add_item(self.next)

    async def interaction_check(self,i):
        if i.user.id!=self.user_id:
            await i.response.send_message("Open your own /help menu to navigate.",ephemeral=True)
            return False
        return True

    def render(self):
        emoji,entries=self.categories[self.category]
        page_count=max(1,(len(entries)+PAGE_SIZE-1)//PAGE_SIZE)
        self.page=max(0,min(page_count-1,self.page))
        for option in self.menu.options:
            option.default=option.value==self.category
        self.previous.disabled=self.page==0
        self.next.disabled=self.page+1==page_count
        body="\n\n".join(f"**/{name}**\n{description}" for name,description in entries[self.page*PAGE_SIZE:(self.page+1)*PAGE_SIZE])
        card=discord.Embed(title=f"⭐ Rockstar · {emoji} {self.category}",description=body,color=EMBED_COLOR)
        section={"Moderation":"Security","Assets":"Marketplace","Owner":"Security"}.get(self.category,self.category)
        card.set_footer(text=f"⭐ Rockstar {section}\n{FOOTER_TEXT} · Page {self.page+1}/{page_count} · {len(entries)} commands")
        return card

    async def choose(self,i):
        self.category=self.menu.values[0]
        self.page=0
        await i.response.edit_message(embed=self.render(),view=self)

    async def prev_page(self,i):
        self.page-=1
        await i.response.edit_message(embed=self.render(),view=self)

    async def next_page(self,i):
        self.page+=1
        await i.response.edit_message(embed=self.render(),view=self)

    async def on_timeout(self):
        for child in self.children:
            child.disabled=True
        if self.message:
            try:
                await self.message.edit(view=self)
            except discord.HTTPException:
                pass

class Help(commands.Cog):
    def __init__(self,bot):
        self.bot=bot

    @discord.app_commands.command(name="help",description="Browse Rockstar's commands by category")
    async def help(self,interaction:discord.Interaction):
        categories=catalog(self.bot,interaction.user.id==OWNER_ID)
        if not categories:
            await interaction.response.send_message("No commands are available yet.",ephemeral=True)
            return
        view=HelpView(interaction.user.id,categories)
        await interaction.response.send_message(embed=view.render(),view=view)
        view.message=await interaction.original_response()

async def setup(bot):
    await bot.add_cog(Help(bot))

