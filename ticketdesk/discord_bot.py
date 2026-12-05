"""Discord side: one private thread per ticket, in a support channel each server picks with /setup.

Needs DISCORD_TOKEN. The bot needs: Send Messages, Create Private Threads, Send Messages in Threads,
and the Message Content intent turned on in the developer portal.
"""
import discord
from discord import app_commands

from .service import TicketError, TicketService


def classify_thread_message(ticket, author_id: int, can_manage: bool) -> str | None:
    """Who wrote this message in a ticket thread: the customer, a staff member, or someone to ignore."""
    if str(author_id) == ticket["user_ref"]:
        return "user"
    return "agent" if can_manage else None


class RatingView(discord.ui.View):
    def __init__(self, service: TicketService, ticket_id: int, user_ref: str):
        super().__init__(timeout=None)
        for n in range(1, 6):
            button = discord.ui.Button(label="⭐" * n, style=discord.ButtonStyle.secondary)
            button.callback = self._make_callback(service, ticket_id, user_ref, n)
            self.add_item(button)

    @staticmethod
    def _make_callback(service, ticket_id, user_ref, stars):
        async def callback(interaction: discord.Interaction):
            try:
                service.rate(ticket_id, str(interaction.user.id), stars)
                await interaction.response.send_message("Thank you for your feedback!", ephemeral=True)
            except TicketError as exc:
                await interaction.response.send_message(str(exc), ephemeral=True)
        return callback


class DiscordNotifier:
    def __init__(self, client: "DeskClient"):
        self.client = client

    async def _thread(self, ticket):
        thread = self.client.get_channel(int(ticket["chat_ref"])) or await self.client.fetch_channel(int(ticket["chat_ref"]))
        return thread

    async def send(self, ticket, text: str) -> None:
        await (await self._thread(ticket)).send(f"**Support:** {text}")

    async def ask_rating(self, ticket) -> None:
        thread = await self._thread(ticket)
        await thread.send(f"<@{ticket['user_ref']}> Ticket #{ticket['id']} is closed. How did we do?",
                          view=RatingView(self.client.service, ticket["id"], ticket["user_ref"]))


class DeskClient(discord.Client):
    def __init__(self, service: TicketService, allowed_guilds: set[int] | None = None, router=None):
        intents = discord.Intents.default()
        intents.message_content = True
        super().__init__(intents=intents)
        self.service = service
        self.allowed = allowed_guilds or set()
        self.router = router
        self.tree = app_commands.CommandTree(self)
        self._register_commands()

    def permitted(self, guild: discord.Guild | None) -> bool:
        return guild is not None and (not self.allowed or guild.id in self.allowed)

    def workspace_key(self, guild: discord.Guild) -> str:
        return f"discord:{guild.id}"

    async def setup_hook(self):
        for guild_id in self.allowed:
            self.tree.copy_global_to(guild=discord.Object(guild_id))
            await self.tree.sync(guild=discord.Object(guild_id))
        if not self.allowed:
            await self.tree.sync()

    def _register_commands(self):
        @self.tree.command(name="setup", description="Use this channel for support tickets")
        @app_commands.checks.has_permissions(manage_guild=True)
        async def setup(interaction: discord.Interaction):
            if not self.permitted(interaction.guild):
                return await interaction.response.send_message("This server is not enabled for the ticket bot.", ephemeral=True)
            self.service.ensure_workspace(self.workspace_key(interaction.guild), "discord", interaction.guild.name, str(interaction.channel_id))
            await interaction.response.send_message("Done. Members can now open tickets here with `/ticket`.", ephemeral=True)

        @self.tree.command(name="ticket", description="Open a support ticket")
        @app_commands.describe(message="What do you need help with?")
        async def ticket(interaction: discord.Interaction, message: str):
            if not self.permitted(interaction.guild):
                return await interaction.response.send_message("This server is not enabled for the ticket bot.", ephemeral=True)
            key = self.workspace_key(interaction.guild)
            ws = self.service.conn.execute("SELECT * FROM workspaces WHERE key=?", (key,)).fetchone()
            if ws is None or not ws["support_channel"]:
                return await interaction.response.send_message("An admin has to run `/setup` in the support channel first.", ephemeral=True)
            existing = self.service.active_ticket_for(key, str(interaction.user.id))
            if existing:
                return await interaction.response.send_message(f"You already have ticket #{existing['id']}: <#{existing['chat_ref']}>", ephemeral=True)
            channel = interaction.guild.get_channel(int(ws["support_channel"]))
            if channel is None:
                return await interaction.response.send_message("The support channel no longer exists. Ask an admin to run `/setup` again.", ephemeral=True)
            await interaction.response.defer(ephemeral=True)
            thread = await channel.create_thread(name=f"ticket-{interaction.user.display_name}"[:90], type=discord.ChannelType.private_thread, invitable=False)
            await thread.add_user(interaction.user)
            ticket_row, _ = self.service.open_or_append(key, "discord", str(interaction.user.id), interaction.user.display_name, str(thread.id), message)
            await thread.edit(name=f"ticket-{ticket_row['id']}-{interaction.user.display_name}"[:90])
            await thread.send(f"Ticket #{ticket_row['id']} from {interaction.user.mention}:\n>>> {message}")
            await interaction.followup.send(f"Ticket #{ticket_row['id']} opened: {thread.mention}", ephemeral=True)

        @self.tree.command(name="close", description="Close this ticket")
        async def close(interaction: discord.Interaction):
            if not self.permitted(interaction.guild):
                return await interaction.response.send_message("This server is not enabled for the ticket bot.", ephemeral=True)
            row = self.service.ticket_by_chat(self.workspace_key(interaction.guild), str(interaction.channel_id))
            if row is None:
                return await interaction.response.send_message("This is not a ticket thread.", ephemeral=True)
            allowed = str(interaction.user.id) == row["user_ref"] or interaction.permissions.manage_messages
            if not allowed:
                return await interaction.response.send_message("Only the ticket owner or staff can close it.", ephemeral=True)
            try:
                self.service.close(row["id"])
            except TicketError as exc:
                return await interaction.response.send_message(str(exc), ephemeral=True)
            self.service.add_message(row["id"], "system", interaction.user.display_name, "Closed in Discord")
            await interaction.response.send_message(f"Ticket #{row['id']} closed.")
            await DiscordNotifier(self).ask_rating(self.service.get(row["id"]))

    async def on_message(self, message: discord.Message):
        if message.author.bot or not isinstance(message.channel, discord.Thread) or not self.permitted(message.guild):
            return
        row = self.service.ticket_by_chat(self.workspace_key(message.guild), str(message.channel.id))
        if row is None or row["status"] == "closed" and str(message.author.id) != row["user_ref"]:
            return
        kind = classify_thread_message(row, message.author.id, message.channel.permissions_for(message.author).manage_messages)
        if kind:
            self.service.add_message(row["id"], kind, message.author.display_name, message.content or "(attachment)")
