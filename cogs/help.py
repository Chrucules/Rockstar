"""Command catalog generated from the actual loaded Discord cogs."""
import discord
from discord.ext import commands
from config import EMBED_COLOR, FOOTER_TEXT, OWNER_ID
from utils.dm_commands import DM_COMMANDS

CATEGORIES = (
    ("Moderation", ("Moderation",),"🛡️"),
    ("Economy", ("Economy","EconomyExtras","RewardsExtra","Achievements"),"💰"),
    ("Casino", ("Casino","Blackjack","Mines","Poker","Jackpot","RPSDuel","CoinflipDuel","CasinoControls"),"🎲"),
    ("Assets", ("Businesses","Stocks","Shop","Cosmetics"),"💎"),
    ("Entertainment", ("Entertainment","FunGames"),"🎮"),
    ("Utility", ("Utility","Welcome","Help"),"🛠️"),
    ("Giveaways", ("Giveaways",),"🎉"),
    ("Owner", ("Owner","Eval","EconomyAdmin"),"👑"),
)
PAGE_SIZE=9
MODULE_LABELS={"Moderation":"Security","Utility":"Utilities","Assets":"Marketplace","Owner":"Administration"}


def module_label(category):
    return MODULE_LABELS.get(category,category)


def gold(text):
    # Discord's ANSI yellow is the terminal equivalent of the gold embed accent.
    return f"\x1b[1;33m{text}\x1b[0m"


def terminal(lines):
    return "```ansi\n"+"\n".join(lines)+"\n```"

def flatten(command):
    if isinstance(command,discord.app_commands.Group):
        for child in command.commands:
            yield from flatten(child)
    else:
        yield command

def catalog(bot,owner,dm=False):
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
                    if dm and entry.name not in DM_COMMANDS:
                        continue
                    for c in flatten(entry):
                        lines.append((c.qualified_name,c.description))
        if lines:
            grouped[category]=(emoji,sorted(lines))
    other=[]
    for name,cog in bot.cogs.items():
        if name not in mapped:
            for entry in cog.get_app_commands():
                if dm and entry.name not in DM_COMMANDS:
                    continue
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
        self.category=None
        self.page=0
        self.message=None
        self.menu=discord.ui.Select(placeholder="SELECT MODULE",
            options=[discord.SelectOption(label=module_label(k),value=k,emoji=emoji,description=f"{len(entries)} commands")
                     for k,(emoji,entries) in categories.items()])
        self.menu.callback=self.choose
        self.add_item(self.menu)
        self.previous=discord.ui.Button(label="‹ PREV",style=discord.ButtonStyle.secondary)
        self.home=discord.ui.Button(label="HOME",style=discord.ButtonStyle.secondary)
        self.next=discord.ui.Button(label="NEXT ›",style=discord.ButtonStyle.secondary)
        self.previous.callback=self.prev_page
        self.home.callback=self.go_home
        self.next.callback=self.next_page
        self.add_item(self.previous)
        self.add_item(self.home)
        self.add_item(self.next)

    async def interaction_check(self,i):
        if i.user.id!=self.user_id:
            await i.response.send_message("Open your own /help menu to navigate.",ephemeral=True)
            return False
        return True

    def render(self):
        for option in self.menu.options:
            option.default=option.value==self.category
        self.home.disabled=self.category is None
        if self.category is None:
            self.previous.disabled=self.next.disabled=True
            self.page=0
            total=sum(len(entries) for _,entries in self.categories.values())
            access="OWNER" if "Owner" in self.categories else "STANDARD"
            rows=[f"{gold('STATUS')}     ONLINE",f"{gold('ACCESS')}     {access}",
                  f"{gold('COMMANDS')}   {total}",""]
            for index,(category,(_,entries)) in enumerate(self.categories.items(),1):
                rows.append(f"{gold(f'{index:02d}')}  {module_label(category).upper():<16} [{len(entries):02d}]")
            card=discord.Embed(title="⭐ ROCKSTAR // SYSTEM",description=terminal(rows)+"\nSelect a module below to browse its commands.",color=EMBED_COLOR)
            card.set_footer(text=f"{FOOTER_TEXT} • COMMAND TERMINAL")
            return card

        _,entries=self.categories[self.category]
        page_count=max(1,(len(entries)+PAGE_SIZE-1)//PAGE_SIZE)
        self.page=max(0,min(page_count-1,self.page))
        self.previous.disabled=self.page==0
        self.next.disabled=self.page+1==page_count
        label=module_label(self.category).upper()
        header=terminal([f"{gold('MODULE')}     {label}",f"{gold('PAGE')}       {self.page+1:02d}/{page_count:02d}  |  {len(entries)} COMMANDS"])
        body="\n\n".join(f"`/{name}`\n{description}" for name,description in entries[self.page*PAGE_SIZE:(self.page+1)*PAGE_SIZE])
        card=discord.Embed(title=f"⭐ ROCKSTAR // {label}",description=header+"\n"+body,color=EMBED_COLOR)
        card.set_footer(text=f"{FOOTER_TEXT} • COMMAND TERMINAL")
        return card

    async def choose(self,i):
        self.category=self.menu.values[0]
        self.page=0
        await i.response.edit_message(embed=self.render(),view=self)

    async def go_home(self,i):
        self.category=None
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
        categories=catalog(self.bot,interaction.user.id==OWNER_ID,dm=interaction.guild_id is None)
        if not categories:
            await interaction.response.send_message("No commands are available yet.",ephemeral=True)
            return
        view=HelpView(interaction.user.id,categories)
        await interaction.response.send_message(embed=view.render(),view=view)
        view.message=await interaction.original_response()

async def setup(bot):
    await bot.add_cog(Help(bot))

