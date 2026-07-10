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
#
# Intents Required (enable in Discord Developer Portal):
#   - Server Members Intent (Privileged)
#   - Message Content Intent (optional, not strictly needed)
#
# Commands:
#   /maketeam n          — Draft all VC members (minus omitted) into n teams.
#   /generatecaptains n  — Randomly pick n non-omitted VC members as captains.
#   /draftstart          — Start a snake draft with specified captains.
#   /pick member         — Pick a member during an active snake draft.
#   /draftstop           — Cancel/end an active snake draft.
#   /omit member         — Add a user to your personal omit list.
#   /include member      — Remove a user from your personal omit list.
#   /omit-list           — View your current omit list.
#   /omit-clear          — Clear your entire omit list.
#   /commands            — List all available commands and what they do.
#
# ============================================================================

import asyncio
import json
import os
import random
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, List, Optional, Set, Tuple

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
# Snake Draft State (In-Memory)
# ============================================================================
#
# last_captains:  { (guild_id, channel_id): [user_id, ...] }
#   Stores the most recent /generatecaptains result per channel so that
#   /draftstart can fall back to it when no captains are specified.
#
# active_drafts:  { (guild_id, channel_id): DraftSession }
#   Tracks one active snake draft per text channel.
# ============================================================================


@dataclass
class DraftSession:
    """Tracks all state for an active snake draft in a single channel."""

    guild_id: int
    channel_id: int
    invoker_id: int  # Only this user can /draftstop
    captain_ids: List[int]  # Ordered list of captain user IDs
    teams: Dict[int, List[int]] = field(default_factory=dict)
    pool: Set[int] = field(default_factory=set)  # Remaining draftable IDs
    turn_index: int = 0  # Current position in snake_order
    snake_order: List[int] = field(default_factory=list)
    timeout_task: Optional[asyncio.Task] = field(default=None, repr=False)

    def current_captain_id(self) -> int:
        """Return the user ID of the captain whose turn it is."""
        return self.snake_order[self.turn_index]


last_captains: Dict[Tuple[int, int], List[int]] = {}
active_drafts: Dict[Tuple[int, int], DraftSession] = {}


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
# /commands — List all available commands and what they do
# ============================================================================


@bot.tree.command(
    name="commands",
    description="List all available commands and what they do.",
)
async def commands(interaction: discord.Interaction) -> None:
    """
    List all of the bot's commands and their descriptions.
    """
    log_command(interaction, "commands")
    embed = discord.Embed(
        title="TeamBot Commands",
        color=discord.Color.blurple(),
        description="Here is a list of all available commands and how to use them:",
    )
    embed.add_field(
        name="`/maketeam [teams]`",
        value="Randomly draft voice-channel members into N teams (minimum 2).\n"
              "Filters out any members on your personal omit list.",
        inline=False,
    )
    embed.add_field(
        name="`/omit [member]`",
        value="Omit a user from your future `/maketeam` drafts.",
        inline=False,
    )
    embed.add_field(
        name="`/include [member]`",
        value="Remove a user from your omit list so they can be drafted again.",
        inline=False,
    )
    embed.add_field(
        name="`/omit-list`",
        value="View your current omit list for this server.",
        inline=False,
    )
    embed.add_field(
        name="`/omit-clear`",
        value="Clear your entire omit list for this server.",
        inline=False,
    )
    embed.add_field(
        name="`/generatecaptains [captains]`",
        value="Randomly draft voice-channel members as N captains (minimum 1).\n"
              "Filters out any members on your personal omit list.",
        inline=False,
    )
    embed.add_field(
        name="`/draftstart [captain1] ... [captain8]`",
        value="Start a snake draft. Specify captains as parameters, or omit them\n"
              "to use the last `/generatecaptains` result for this channel.",
        inline=False,
    )
    embed.add_field(
        name="`/pick [member]`",
        value="Pick a member during an active snake draft (only the current\n"
              "captain can use this).",
        inline=False,
    )
    embed.add_field(
        name="`/draftstop`",
        value="Cancel or end an active snake draft. Only the person who\n"
              "started the draft can use this.",
        inline=False,
    )
    embed.add_field(
        name="`/commands`",
        value="List all available commands and what they do (this command).",
        inline=False,
    )
    await interaction.response.send_message(embed=embed, ephemeral=True)


# ============================================================================
# /generatecaptains — Randomly pick N VC members as captains
# ============================================================================


@bot.tree.command(
    name="generatecaptains",
    description="Randomly pick N non-omitted voice-channel members as captains.",
)
@app_commands.describe(captains="Number of captains to select (minimum 1)")
async def generatecaptains(interaction: discord.Interaction, captains: int) -> None:
    """
    Randomly select *captains* non-omitted, non-bot members from the invoker's
    current voice channel and display them in a clean embed.

    Flow:
      1. Validate captains >= 1.
      2. Check the invoking user is in a voice channel.
      3. Collect all non-bot VC members.
      4. Filter out anyone on the invoker's personal omit list.
      5. Validate enough eligible members for the requested count.
      6. Randomly sample and display results.
    """
    # ------------------------------------------------------------------
    # 1. Input validation
    # ------------------------------------------------------------------
    if captains < 1:
        await interaction.response.send_message(
            "❌ You need at least **1** captain. Usage: `/generatecaptains captains:2`",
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
    # 3. Gather all non-bot members from the voice channel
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

    eligible: List[discord.Member] = []
    skipped: List[discord.Member] = []

    for m in vc_members:
        if m.id in omitted:
            skipped.append(m)
        else:
            eligible.append(m)

    # ------------------------------------------------------------------
    # 5. Validate enough eligible members
    # ------------------------------------------------------------------
    if len(eligible) < captains:
        omit_note = ""
        if skipped:
            skipped_names = ", ".join(f"**{m.display_name}**" for m in skipped)
            omit_note = (
                f"\n\n📋 Currently omitted: {skipped_names}\n"
                f"Use `/include` to add them back or `/omit-clear` to reset."
            )
        await interaction.response.send_message(
            f"❌ Only **{len(eligible)}** eligible member(s) in "
            f"**{voice_channel.name}** (after omissions), but you requested "
            f"**{captains}** captain(s).{omit_note}",
            ephemeral=True,
        )
        return

    # ------------------------------------------------------------------
    # 6. Randomly sample and display
    # ------------------------------------------------------------------
    chosen: List[discord.Member] = random.sample(eligible, captains)
    chosen_ids = [m.id for m in chosen]
    log_command(interaction, "generatecaptains", targets=chosen_ids)

    # Store the result so /draftstart can fall back to it.
    channel_key = (interaction.guild_id or 0, interaction.channel_id or 0)
    last_captains[channel_key] = chosen_ids

    embed = discord.Embed(
        title="\ud83d\udc51  Captains Have Been Selected!",
        color=discord.Color.gold(),
        description=f"Randomly selected **{captains}** captain(s) from **{voice_channel.name}**:",
    )

    captain_lines = "\n".join(f"**{i}.** <@{m.id}>" for i, m in enumerate(chosen, start=1))
    embed.add_field(name="Captains", value=captain_lines, inline=False)

    ping_str = " ".join(f"<@{m.id}>" for m in chosen)
    await interaction.response.send_message(content=ping_str, embed=embed)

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
# Snake Draft Helpers
# ============================================================================


def _get_snake_order(captain_ids: List[int], pool_size: int) -> List[int]:
    """Generate a full snake-draft turn order.

    For captains [A, B, C] the pattern is:
      A, B, C, C, B, A, A, B, C, ...  (repeat until pool_size picks).
    """
    forward = list(captain_ids)
    backward = list(reversed(captain_ids))
    order: List[int] = []
    use_forward = True
    while len(order) < pool_size:
        segment = forward if use_forward else backward
        order.extend(segment)
        use_forward = not use_forward
    return order[:pool_size]


def _get_draft_key(interaction: discord.Interaction) -> Tuple[int, int]:
    """Return the composite key (guild_id, channel_id) for draft dicts."""
    return (interaction.guild_id or 0, interaction.channel_id or 0)


async def _advance_draft(draft: DraftSession, channel: discord.abc.Messageable) -> None:
    """Announce the next pick and start the 60-second timeout."""
    # Cancel any existing timeout.
    if draft.timeout_task and not draft.timeout_task.done():
        draft.timeout_task.cancel()

    if not draft.pool:
        await _end_draft(draft, channel, reason="All members have been drafted!")
        return

    if draft.turn_index >= len(draft.snake_order):
        await _end_draft(draft, channel, reason="All draft rounds complete!")
        return

    # Auto-pick the last remaining player instead of making a captain wait.
    if len(draft.pool) == 1:
        captain_id = draft.current_captain_id()
        last_id = next(iter(draft.pool))
        draft.pool.discard(last_id)
        draft.teams[captain_id].append(last_id)
        draft.turn_index += 1

        await channel.send(
            f"Only one player left — <@{last_id}> has been automatically "
            f"added to <@{captain_id}>'s team!"
        )
        # Recurse to handle end-of-draft (pool is now empty).
        await _advance_draft(draft, channel)
        return

    captain_id = draft.current_captain_id()
    pool_mentions = ", ".join(f"<@{uid}>" for uid in draft.pool)

    embed = discord.Embed(
        title="\u23f3  It's Your Pick!",
        color=discord.Color.orange(),
        description=(
            f"<@{captain_id}>, it's your turn to pick!\n"
            f"Use `/pick member:@user` to select someone.\n\n"
            f"**Available players** ({len(draft.pool)}):\n{pool_mentions}\n\n"
            f"_You have **60 seconds** before a random pick is made for you._"
        ),
    )
    await channel.send(content=f"<@{captain_id}>", embed=embed)

    # Start the auto-pick timeout.
    draft.timeout_task = asyncio.create_task(
        _auto_pick_after_timeout(draft, channel)
    )


async def _auto_pick_after_timeout(
    draft: DraftSession, channel: discord.abc.Messageable
) -> None:
    """Wait 60 seconds, then auto-pick a random member for the current captain."""
    await asyncio.sleep(60)

    # If draft was cancelled during the wait, do nothing.
    key = (draft.guild_id, draft.channel_id)
    if key not in active_drafts or active_drafts[key] is not draft:
        return

    if not draft.pool:
        return

    captain_id = draft.current_captain_id()
    picked_id = random.choice(list(draft.pool))

    draft.pool.discard(picked_id)
    draft.teams[captain_id].append(picked_id)
    draft.turn_index += 1

    await channel.send(
        f"\u23f0 <@{captain_id}> took too long! "
        f"**<@{picked_id}>** was auto-picked for their team."
    )

    await _advance_draft(draft, channel)


async def _end_draft(
    draft: DraftSession,
    channel: discord.abc.Messageable,
    reason: str = "Draft ended.",
) -> None:
    """Post the final summary and clean up the draft session."""
    # Cancel timeout.
    if draft.timeout_task and not draft.timeout_task.done():
        draft.timeout_task.cancel()

    # Remove from active drafts.
    key = (draft.guild_id, draft.channel_id)
    active_drafts.pop(key, None)

    # Build summary embed.
    embed = discord.Embed(
        title="\ud83c\udfc1  Draft Complete!",
        color=discord.Color.green(),
        description=reason,
    )

    # Resolve the guild so we can look up display names for field titles
    # (Discord does NOT render mentions inside embed field names).
    guild = channel.guild if hasattr(channel, "guild") else None

    for captain_id in draft.captain_ids:
        roster = draft.teams.get(captain_id, [])
        # Include the captain at the top of their team's roster.
        lines = [f"\u2022 <@{captain_id}> \ud83d\udc51"]
        lines.extend(f"\u2022 <@{uid}>" for uid in roster)
        mentions = "\n".join(lines)
        team_size = 1 + len(roster)  # captain + picks

        # Use display_name in the field name since mentions don't render there.
        captain_name = f"<@{captain_id}>"
        if guild:
            captain_member = guild.get_member(captain_id)
            if captain_member:
                captain_name = captain_member.display_name

        embed.add_field(
            name=f"\ud83d\udc51 {captain_name}'s Team ({team_size})",
            value=mentions,
            inline=True,
        )

    # Show anyone left in the pool.
    if draft.pool:
        leftover = "\n".join(f"\u2022 <@{uid}>" for uid in draft.pool)
        embed.add_field(
            name=f"\ud83e\ude91 Undrafted ({len(draft.pool)})",
            value=leftover,
            inline=False,
        )

    await channel.send(embed=embed)


# ============================================================================
# /draftstart \u2014 Start a snake draft
# ============================================================================


@bot.tree.command(
    name="draftstart",
    description="Start a snake draft with up to 8 captains.",
)
@app_commands.describe(
    captain1="Captain 1 (required unless using last /generatecaptains result)",
    captain2="Captain 2 (optional)",
    captain3="Captain 3 (optional)",
    captain4="Captain 4 (optional)",
    captain5="Captain 5 (optional)",
    captain6="Captain 6 (optional)",
    captain7="Captain 7 (optional)",
    captain8="Captain 8 (optional)",
)
async def draftstart(
    interaction: discord.Interaction,
    captain1: Optional[discord.Member] = None,
    captain2: Optional[discord.Member] = None,
    captain3: Optional[discord.Member] = None,
    captain4: Optional[discord.Member] = None,
    captain5: Optional[discord.Member] = None,
    captain6: Optional[discord.Member] = None,
    captain7: Optional[discord.Member] = None,
    captain8: Optional[discord.Member] = None,
) -> None:
    """
    Start a snake draft.  Captains can be specified explicitly, or the
    bot falls back to the last /generatecaptains result for this channel.
    """
    log_command(interaction, "draftstart")
    draft_key = _get_draft_key(interaction)

    # ------------------------------------------------------------------
    # 1. Check for an existing draft in this channel
    # ------------------------------------------------------------------
    if draft_key in active_drafts:
        await interaction.response.send_message(
            "\u274c A draft is already active in this channel. "
            "Use `/draftstop` to end it first.",
            ephemeral=True,
        )
        return

    # ------------------------------------------------------------------
    # 2. Resolve captains
    # ------------------------------------------------------------------
    provided = [c for c in [captain1, captain2, captain3, captain4,
                            captain5, captain6, captain7, captain8] if c is not None]

    if provided:
        # Validate: no bots, no duplicates.
        captain_ids: List[int] = []
        seen: Set[int] = set()
        for c in provided:
            if c.bot:
                await interaction.response.send_message(
                    f"\u274c <@{c.id}> is a bot and cannot be a captain.",
                    ephemeral=True,
                )
                return
            if c.id in seen:
                await interaction.response.send_message(
                    f"\u274c <@{c.id}> is listed as captain more than once.",
                    ephemeral=True,
                )
                return
            seen.add(c.id)
            captain_ids.append(c.id)
    else:
        # Fall back to last /generatecaptains result for this channel.
        channel_key = (interaction.guild_id or 0, interaction.channel_id or 0)
        fallback = last_captains.get(channel_key)
        if not fallback:
            await interaction.response.send_message(
                "\u274c No captains specified and no previous "
                "`/generatecaptains` result in this channel to fall back on.\n"
                "Either provide captains or run `/generatecaptains` first.",
                ephemeral=True,
            )
            return
        captain_ids = list(fallback)

    if len(captain_ids) < 2:
        await interaction.response.send_message(
            "❌ You need at least **2** captains to start a draft.\n"
            "Run `/generatecaptains captains:2` or specify captains manually.",
            ephemeral=True,
        )
        return

    # ------------------------------------------------------------------
    # 3. Voice-channel presence check
    # ------------------------------------------------------------------
    member = interaction.guild.get_member(interaction.user.id)  # type: ignore[union-attr]
    if member is None or member.voice is None or member.voice.channel is None:
        await interaction.response.send_message(
            "\ud83d\udd07 You must be in a **Voice Channel** to start a draft.",
            ephemeral=True,
        )
        return

    voice_channel = member.voice.channel

    # ------------------------------------------------------------------
    # 4. Build the draft pool (non-bot VC members, minus omitted, minus captains)
    # ------------------------------------------------------------------
    omit_key = _get_omit_key(interaction)
    omitted = omit_lists.get(omit_key, set())
    captain_set = set(captain_ids)

    pool: Set[int] = set()
    for m in voice_channel.members:
        if m.bot:
            continue
        if m.id in captain_set:
            continue
        if m.id in omitted:
            continue
        pool.add(m.id)

    if not pool:
        await interaction.response.send_message(
            "\u274c No eligible members to draft! After removing bots, "
            "captains, and omitted members, the pool is empty.",
            ephemeral=True,
        )
        return

    # ------------------------------------------------------------------
    # 5. Create the draft session
    # ------------------------------------------------------------------
    snake_order = _get_snake_order(captain_ids, len(pool))

    draft = DraftSession(
        guild_id=interaction.guild_id or 0,
        channel_id=interaction.channel_id or 0,
        invoker_id=interaction.user.id,
        captain_ids=captain_ids,
        teams={cid: [] for cid in captain_ids},
        pool=pool,
        turn_index=0,
        snake_order=snake_order,
    )
    active_drafts[draft_key] = draft

    # ------------------------------------------------------------------
    # 6. Announce and kick off the first turn
    # ------------------------------------------------------------------
    captain_list = "\n".join(
        f"**{i}.** <@{cid}>" for i, cid in enumerate(captain_ids, start=1)
    )
    embed = discord.Embed(
        title="\ud83d\udce2  Snake Draft Started!",
        color=discord.Color.purple(),
        description=(
            f"**{interaction.user.display_name}** has started a snake draft!\n\n"
            f"**Captains:**\n{captain_list}\n\n"
            f"**Draft pool:** {len(pool)} members\n"
            f"**Draft order:** Snake (1\u2192{len(captain_ids)}\u2192{len(captain_ids)}\u21921\u2192...)"
        ),
    )
    await interaction.response.send_message(embed=embed)

    # Kick off the first pick.
    channel = interaction.channel
    assert channel is not None
    await _advance_draft(draft, channel)


# ============================================================================
# /pick \u2014 Pick a member during an active draft
# ============================================================================


@bot.tree.command(
    name="pick",
    description="Pick a member during an active snake draft.",
)
@app_commands.describe(member="The member to draft to your team")
async def pick(interaction: discord.Interaction, member: discord.Member) -> None:
    """
    The current captain uses this to pick a member from the draft pool.
    """
    log_command(interaction, "pick", targets=[member.id])
    draft_key = _get_draft_key(interaction)
    draft = active_drafts.get(draft_key)

    if draft is None:
        await interaction.response.send_message(
            "\u274c No active draft in this channel. "
            "Use `/draftstart` to start one.",
            ephemeral=True,
        )
        return

    # Only the current captain can pick.
    if interaction.user.id != draft.current_captain_id():
        await interaction.response.send_message(
            f"\u274c It's not your turn! Waiting for <@{draft.current_captain_id()}>.",
            ephemeral=True,
        )
        return

    # Validate the pick.
    if member.id not in draft.pool:
        if member.id in set(draft.captain_ids):
            reason = "they are a captain"
        elif any(member.id in roster for roster in draft.teams.values()):
            reason = "they have already been drafted"
        else:
            reason = "they are not in the draft pool"
        await interaction.response.send_message(
            f"\u274c **{member.display_name}** can't be picked \u2014 {reason}.",
            ephemeral=True,
        )
        return

    # Cancel the timeout since the captain picked in time.
    if draft.timeout_task and not draft.timeout_task.done():
        draft.timeout_task.cancel()

    # Execute the pick.
    captain_id = draft.current_captain_id()
    draft.pool.discard(member.id)
    draft.teams[captain_id].append(member.id)
    draft.turn_index += 1

    await interaction.response.send_message(
        f"\u2705 <@{captain_id}> picks **<@{member.id}>**!"
    )

    # Advance to the next turn.
    channel = interaction.channel
    assert channel is not None
    await _advance_draft(draft, channel)


# ============================================================================
# /draftstop \u2014 Cancel or end an active draft
# ============================================================================


@bot.tree.command(
    name="draftstop",
    description="Cancel or end the active snake draft in this channel.",
)
async def draftstop(interaction: discord.Interaction) -> None:
    """
    End the active draft.  Only the original /draftstart invoker can do this.
    Posts a summary of teams drafted so far.
    """
    log_command(interaction, "draftstop")
    draft_key = _get_draft_key(interaction)
    draft = active_drafts.get(draft_key)

    if draft is None:
        await interaction.response.send_message(
            "\u274c No active draft in this channel.",
            ephemeral=True,
        )
        return

    if interaction.user.id != draft.invoker_id:
        await interaction.response.send_message(
            f"\u274c Only <@{draft.invoker_id}> (who started the draft) can stop it.",
            ephemeral=True,
        )
        return

    await interaction.response.send_message(
        "\ud83d\uded1 Draft has been stopped!"
    )

    channel = interaction.channel
    assert channel is not None
    await _end_draft(draft, channel, reason="Draft was stopped by the organizer.")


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
