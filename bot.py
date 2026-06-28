# ============================================================================
# TeamBot — Discord Team Drafter
# ============================================================================
#
# Required packages (install via pip):
#   pip install discord.py python-dotenv
#
# Required .env file in the same directory:
#   DISCORD_TOKEN=your_bot_token_here
#   GUILD_ID=your_test_guild_id_here
#
# Bot Permissions Required:
#   - Send Messages
#   - Use Slash Commands
#   - Read Message History
#   - Connect (to read voice channel members)
#
# Intents Required (enable in Discord Developer Portal):
#   - Server Members Intent (Privileged)
#   - Message Content Intent (optional, not strictly needed)
#
# Commands:
#   /maketeam n   — Draft all VC members (minus omitted) into n teams.
#   /omit member  — Add a user to your personal omit list.
#   /include member — Remove a user from your personal omit list.
#   /omit-list    — View your current omit list.
#   /omit-clear   — Clear your entire omit list.
#
# ============================================================================

import json
import os
import random
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, List, Set, Tuple

import discord
from discord import app_commands
from dotenv import load_dotenv

# ---------------------------------------------------------------------------
# Environment Setup
# ---------------------------------------------------------------------------
load_dotenv()

DISCORD_TOKEN: str = os.getenv("DISCORD_TOKEN", "")
GUILD_ID: str = os.getenv("GUILD_ID", "")

if not DISCORD_TOKEN:
    raise RuntimeError(
        "Missing DISCORD_TOKEN in your .env file. "
        "Please create a .env file with DISCORD_TOKEN set."
    )

# If GUILD_ID is set, sync commands to that guild instantly (for testing).
# If omitted, sync globally (works in every server, takes up to 1 hour).
TEST_GUILD = discord.Object(id=int(GUILD_ID)) if GUILD_ID else None


# ============================================================================
# Per-Invoker Omit Lists (In-Memory)
# ============================================================================
#
# Structure:  { (guild_id, invoker_user_id): {omitted_user_id, ...} }
#
# Each user maintains their own omit list per guild.  When *they* run
# /maketeam, only *their* omit list is applied.  This prevents trolling
# (someone else can't omit your teammates).
#
# The lists persist for the bot's lifetime and are only cleared when the
# invoker explicitly runs /omit-clear or removes individuals with /include.
# ============================================================================

omit_lists: Dict[Tuple[int, int], Set[int]] = {}


# ============================================================================
# Usage Logging (JSON Lines)
# ============================================================================
#
# Every slash-command invocation is appended to  usage_log.jsonl  as a single
# JSON object per line.  Run  view_stats.py  to see analytics.
# ============================================================================

_LOG_PATH = Path(__file__).parent / "usage_log.jsonl"


def log_command(
    interaction: discord.Interaction,
    command_name: str,
    targets: List[int] | None = None,
) -> None:
    """Append one JSON line to the usage log file.

    *targets* is an optional list of user IDs that were acted upon
    (e.g. drafted players in /maketeam, or the omitted member in /omit).
    """
    entry = {
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "command": command_name,
        "user_id": interaction.user.id,
        "guild_id": interaction.guild_id,
        "guild_name": interaction.guild.name if interaction.guild else None,
        "guild_member_count": (
            sum(1 for m in interaction.guild.members if not m.bot)
            if interaction.guild else None
        ),
    }
    if targets:
        entry["targets"] = targets
    with open(_LOG_PATH, "a", encoding="utf-8") as f:
        f.write(json.dumps(entry) + "\n")


def _get_omit_key(interaction: discord.Interaction) -> Tuple[int, int]:
    """Return the composite key (guild_id, user_id) for the omit dict."""
    guild_id = interaction.guild_id or 0
    return (guild_id, interaction.user.id)


# ============================================================================
# Team Division Logic (pure function — no Discord dependencies)
# ============================================================================


def divide_into_teams(
    player_ids: List[int], num_teams: int
) -> Tuple[List[List[int]], List[int]]:
    """
    Shuffle *player_ids* in place, then split them into *num_teams*
    equally-sized groups.

    Mathematical approach:
      base_size = len(player_ids) // num_teams
      remainder = len(player_ids) % num_teams

    Each of the *num_teams* groups gets exactly *base_size* members.
    Any leftover players (the *remainder*) are returned separately as
    the "Undrafted / Remaining" list rather than being unevenly
    distributed.

    Returns:
        (teams, undrafted)
        teams     — list of *num_teams* lists, each with *base_size* IDs
        undrafted — list of 0‥(num_teams-1) leftover IDs
    """
    random.shuffle(player_ids)

    base_size: int = len(player_ids) // num_teams
    remainder: int = len(player_ids) % num_teams

    teams: List[List[int]] = []
    cursor: int = 0

    for _ in range(num_teams):
        teams.append(player_ids[cursor : cursor + base_size])
        cursor += base_size

    # Whatever's left after filling all teams evenly.
    undrafted: List[int] = player_ids[cursor:]
    assert len(undrafted) == remainder  # Sanity check

    return teams, undrafted


# ============================================================================
# Formatting Helpers
# ============================================================================


def format_teams_embed(
    teams: List[List[int]], undrafted: List[int]
) -> discord.Embed:
    """
    Build a rich Embed displaying the drafted teams and any remainders.
    Each user ID is formatted as a Discord mention: <@ID>.
    """
    embed = discord.Embed(
        title="🎮  Teams Have Been Drafted!",
        color=discord.Color.blurple(),
        description="Here are your randomised teams. Good luck!",
    )

    for i, team in enumerate(teams, start=1):
        mentions = "\n".join(f"• <@{uid}>" for uid in team)
        embed.add_field(
            name=f"🏷️ Team {i}  ({len(team)} players)",
            value=mentions or "*— empty —*",
            inline=True,  # Side-by-side when space permits
        )

    if undrafted:
        mentions = "\n".join(f"• <@{uid}>" for uid in undrafted)
        embed.add_field(
            name="🪑 Undrafted / Remaining",
            value=mentions,
            inline=False,
        )

    embed.set_footer(text="Drafted by TeamBot • /maketeam")
    return embed


# ============================================================================
# Bot Client Setup
# ============================================================================

# We need the `members` privileged intent so we can read voice-channel
# member lists accurately.
intents = discord.Intents.default()
intents.members = True


class TeamBot(discord.Client):
    """
    A minimal Client subclass whose only job is to hold the
    CommandTree and sync slash commands on startup.
    """

    def __init__(self) -> None:
        super().__init__(intents=intents)
        self.tree = app_commands.CommandTree(self)

    async def setup_hook(self) -> None:
        """
        Called once when the bot connects.
        If GUILD_ID is set, copy global commands to that guild and sync
        for instant availability (great for testing).
        If GUILD_ID is not set, sync globally so commands work in
        every server the bot is in (takes up to 1 hour to propagate).
        """
        if TEST_GUILD is not None:
            self.tree.copy_global_to(guild=TEST_GUILD)
            synced = await self.tree.sync(guild=TEST_GUILD)
            print(f"[OK] Slash commands synced to guild {GUILD_ID}")
        else:
            synced = await self.tree.sync()
            print("[OK] Slash commands synced GLOBALLY (may take up to 1 hour)")
        print(f"[OK] Synced {len(synced)} commands: {[c.name for c in synced]}")


bot = TeamBot()


# ============================================================================
# /omit — Add a user to your personal omit list
# ============================================================================


@bot.tree.command(
    name="omit",
    description="Omit a user from your next /maketeam draft.",
)
@app_commands.describe(member="The member to omit from drafting")
async def omit(interaction: discord.Interaction, member: discord.Member) -> None:
    """
    Add a member to the invoker's personal omit list for this guild.
    The omit list persists until the user runs /include or /omit-clear.
    """
    log_command(interaction, "omit", targets=[member.id])
    # Prevent omitting bots (they're already excluded from drafts).
    if member.bot:
        await interaction.response.send_message(
            "🤖 Bots are already excluded from drafts automatically.",
            ephemeral=True,
        )
        return

    # Prevent omitting yourself.
    if member.id == interaction.user.id:
        await interaction.response.send_message(
            "🙃 You can't omit yourself! Just leave the voice channel instead.",
            ephemeral=True,
        )
        return

    key = _get_omit_key(interaction)

    # Initialize the set if this is the user's first omit.
    if key not in omit_lists:
        omit_lists[key] = set()

    # Check if already omitted.
    if member.id in omit_lists[key]:
        await interaction.response.send_message(
            f"ℹ️ **{member.display_name}** is already on your omit list.",
            ephemeral=True,
        )
        return

    omit_lists[key].add(member.id)
    await interaction.response.send_message(
        f"✅ **{member.display_name}** has been omitted from your future drafts.\n"
        f"Use `/include member:{member.display_name}` to undo, or `/omit-clear` to reset.",
        ephemeral=True,
    )


# ============================================================================
# /include — Remove a user from your personal omit list
# ============================================================================


@bot.tree.command(
    name="include",
    description="Remove a user from your omit list so they're drafted again.",
)
@app_commands.describe(member="The member to include back in drafting")
async def include(interaction: discord.Interaction, member: discord.Member) -> None:
    """
    Remove a member from the invoker's personal omit list.
    """
    log_command(interaction, "include")
    key = _get_omit_key(interaction)
    omitted = omit_lists.get(key, set())

    if member.id not in omitted:
        await interaction.response.send_message(
            f"ℹ️ **{member.display_name}** is not on your omit list.",
            ephemeral=True,
        )
        return

    omitted.discard(member.id)
    # Clean up empty sets to save memory.
    if not omitted:
        omit_lists.pop(key, None)

    await interaction.response.send_message(
        f"✅ **{member.display_name}** has been added back to your drafts.",
        ephemeral=True,
    )


# ============================================================================
# /omit-list — View your current omit list
# ============================================================================


@bot.tree.command(
    name="omit-list",
    description="View your current omit list for this server.",
)
async def omit_list(interaction: discord.Interaction) -> None:
    """
    Display the invoker's current omit list as an ephemeral message.
    Shows display names with mentions so the user knows exactly who's omitted.
    """
    log_command(interaction, "omit-list")
    key = _get_omit_key(interaction)
    omitted = omit_lists.get(key, set())

    if not omitted:
        await interaction.response.send_message(
            "📋 Your omit list is **empty** — everyone will be drafted.",
            ephemeral=True,
        )
        return

    mentions = "\n".join(f"• <@{uid}>" for uid in omitted)
    await interaction.response.send_message(
        f"📋 **Your Omit List** ({len(omitted)} members):\n{mentions}\n\n"
        f"Use `/include member:@user` to remove someone, or `/omit-clear` to reset.",
        ephemeral=True,
    )


# ============================================================================
# /omit-clear — Clear your entire omit list
# ============================================================================


@bot.tree.command(
    name="omit-clear",
    description="Clear your entire omit list for this server.",
)
async def omit_clear(interaction: discord.Interaction) -> None:
    """
    Wipe the invoker's omit list entirely.
    """
    log_command(interaction, "omit-clear")
    key = _get_omit_key(interaction)

    if key not in omit_lists or not omit_lists[key]:
        await interaction.response.send_message(
            "📋 Your omit list is already empty — nothing to clear.",
            ephemeral=True,
        )
        return

    count = len(omit_lists[key])
    del omit_lists[key]

    await interaction.response.send_message(
        f"🗑️ Cleared **{count}** member(s) from your omit list.",
        ephemeral=True,
    )


# ============================================================================
# /maketeam — Draft voice-channel members into N teams
# ============================================================================


@bot.tree.command(
    name="maketeam",
    description="Randomly draft voice-channel members into N teams.",
)
@app_commands.describe(teams="Number of teams to create (minimum 2)")
async def maketeam(interaction: discord.Interaction, teams: int) -> None:
    """
    Main entrypoint for the /maketeam command.

    Flow:
      1. Validate that n >= 2.
      2. Check the invoking user is in a voice channel.
      3. Collect all non-bot members from that channel (no cap).
      4. Filter out anyone on the invoker's personal omit list.
      5. Validate enough remaining players for n teams.
      6. Shuffle, divide, format, and post the results.
    """
    # ------------------------------------------------------------------
    # 1. Input validation
    # ------------------------------------------------------------------
    if teams < 2:
        await interaction.response.send_message(
            "❌ You need at least **2** teams. Usage: `/maketeam teams:2`",
            ephemeral=True,
        )
        return

    # ------------------------------------------------------------------
    # 2. Voice-channel presence check
    # ------------------------------------------------------------------
    member = interaction.guild.get_member(interaction.user.id)  # type: ignore[union-attr]
    if member is None or member.voice is None or member.voice.channel is None:
        await interaction.response.send_message(
            "🔇 You must be in a **Voice Channel** to use this command.",
            ephemeral=True,
        )
        return

    voice_channel = member.voice.channel

    # ------------------------------------------------------------------
    # 3. Gather ALL non-bot members from the voice channel (no 25 cap)
    # ------------------------------------------------------------------
    vc_members: List[discord.Member] = [
        m for m in voice_channel.members if not m.bot
    ]

    if len(vc_members) == 0:
        await interaction.response.send_message(
            "❌ No non-bot members found in your voice channel.",
            ephemeral=True,
        )
        return

    # ------------------------------------------------------------------
    # 4. Apply the invoker's personal omit list
    # ------------------------------------------------------------------
    key = _get_omit_key(interaction)
    omitted = omit_lists.get(key, set())

    # Separate omitted members (for reporting) from eligible ones.
    eligible: List[discord.Member] = []
    skipped: List[discord.Member] = []

    for m in vc_members:
        if m.id in omitted:
            skipped.append(m)
        else:
            eligible.append(m)

    # ------------------------------------------------------------------
    # 5. Validate enough eligible players for n teams
    # ------------------------------------------------------------------
    if len(eligible) < teams:
        omit_note = ""
        if skipped:
            skipped_names = ", ".join(f"**{m.display_name}**" for m in skipped)
            omit_note = (
                f"\n\n📋 Currently omitted: {skipped_names}\n"
                f"Use `/include` to add them back or `/omit-clear` to reset."
            )
        await interaction.response.send_message(
            f"❌ Only **{len(eligible)}** eligible members in "
            f"**{voice_channel.name}** (after omissions), but you "
            f"requested **{teams}** teams. Need at least as many players "
            f"as teams.{omit_note}",
            ephemeral=True,
        )
        return

    # ------------------------------------------------------------------
    # 6. Divide into teams and display results
    # ------------------------------------------------------------------
    eligible_ids = [m.id for m in eligible]
    drafted_teams, undrafted = divide_into_teams(eligible_ids, teams)
    embed = format_teams_embed(drafted_teams, undrafted)

    # If anyone was omitted, note it in the embed footer.
    if skipped:
        skipped_names = ", ".join(m.display_name for m in skipped)
        embed.set_footer(
            text=f"Drafted by TeamBot • Omitted: {skipped_names}"
        )

    # Build a top-level mention string so pings actually fire
    # (embeds alone don't ping).
    all_ids = [uid for team in drafted_teams for uid in team] + undrafted

    # Log with all participants (eligible + undrafted) as targets.
    log_command(interaction, "maketeam", targets=all_ids)
    ping_str = " ".join(f"<@{uid}>" for uid in all_ids)

    await interaction.response.send_message(
        content=ping_str,
        embed=embed,
    )


# ============================================================================
# Bot Startup Event
# ============================================================================


@bot.event
async def on_ready() -> None:
    """Log a confirmation message when the bot is online."""
    print(f"[OK] Logged in as {bot.user} (ID: {bot.user.id})")  # type: ignore[union-attr]
    print(f"[OK] Connected to {len(bot.guilds)} guild(s)")
    print(f"[OK] Usage log: {_LOG_PATH}")
    print("-" * 40)


# ============================================================================
# Entry Point
# ============================================================================

if __name__ == "__main__":
    bot.run(DISCORD_TOKEN)
