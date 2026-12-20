import discord
from discord import app_commands
from discord.ext import commands

from core.models import ServerSettings
from core.settings import settings


class GuildConfigCog(commands.Cog, name="Server Config"):
    def __init__(self, bot):
        self.bot = bot

    config_group = app_commands.Group(
        name="config",
        description="Configure server-specific bot behavior",
        default_permissions=discord.Permissions(administrator=True),
        guild_only=True,
    )

    @config_group.command(
        name="spawn_channel",
        description="Set the channel where cards will natively spawn",
    )
    @app_commands.checks.has_permissions(administrator=True)
    async def spawn_channel(
        self, interaction: discord.Interaction, channel: discord.TextChannel
    ):
        if interaction.guild_id and await self.bot.is_guild_blacklisted(interaction.guild_id):
            invite = (getattr(settings, "discord_invite", "") or "").strip()
            appeal = f"Appeal in our support server: {invite}" if invite else "Appeal in our support server."
            await interaction.response.send_message(
                f"This server is **blacklisted** from using this bot.\n{appeal}",
                ephemeral=True,
            )
            return

        await interaction.response.defer(ephemeral=True)

        settings_obj, _ = await ServerSettings.objects.aget_or_create(
            guild_id=interaction.guild_id
        )
        settings_obj.spawn_channel_id = channel.id
        await settings_obj.asave()

        # Update spawning cache
        spawning_cog = self.bot.get_cog("Spawning")
        if spawning_cog:
            spawning_cog.enabled_guilds.add(interaction.guild_id)

        await interaction.followup.send(
            f"✅ Spawn channel set to {channel.mention}. Cards will start appearing naturally as members chat!"
        )

    @config_group.command(
        name="log_channel", description="Set the admin logging channel for this server"
    )
    @app_commands.checks.has_permissions(administrator=True)
    async def log_channel(
        self, interaction: discord.Interaction, channel: discord.TextChannel
    ):
        await interaction.response.defer(ephemeral=True)

        settings, _ = await ServerSettings.objects.aget_or_create(
            guild_id=interaction.guild_id
        )
        settings.command_log_channel_id = channel.id
        await settings.asave()

        await interaction.followup.send(
            f"✅ Logging channel successfully set to {channel.mention}."
        )


async def setup(bot):
    await bot.add_cog(GuildConfigCog(bot))
