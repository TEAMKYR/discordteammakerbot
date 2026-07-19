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
#   - Move Members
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
#   /draft-remove member — Remove a member from an active draft.
#   /draft-include member— Add a member to an active draft pool.
#   /draft-pause         — Pause the active draft (freezes timers).
#   /draft-resume        — Resume a paused draft.
#   /omit member         — Add a user to your personal omit list.
#   /include member      — Remove a user from your personal omit list.
#   /omit-list           — View your current omit list.
#   /omit-clear          — Clear your entire omit list.
#   /commands            — List all available commands and what they do.
#   /coinflip            — Flip a coin (heads or tails).
#   /roll sides          — Roll a die with N sides (default 6).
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
    pending_bonus_picks: List[int] = field(default_factory=list)  # captain IDs queued for bonus picks
    paused: bool = False  # True while draft is paused via /draft-pause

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
              "Filters out any members on your personal omit list.\n"
              "After drafting, offers to move each team to a separate VC.",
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
        name="`/draft-remove [member]`",
        value="Remove a member from the active draft. If they were on a team,\n"
              "that captain gets a bonus pick. Requires confirmation.",
        inline=False,
    )
    embed.add_field(
        name="`/draft-include [member]`",
        value="Add a member to the active draft pool (they don't need to be\n"
              "in the voice channel). Requires confirmation.",
        inline=False,
    )
    embed.add_field(
        name="`/draft-pause`",
        value="Pause the active draft. Freezes the pick timer and blocks\n"
              "`/pick` until resumed. Only the organizer can use this.",
        inline=False,
    )
    embed.add_field(
        name="`/draft-resume`",
        value="Resume a paused draft. Restarts the pick timer from scratch\n"
              "and announces the current captain's turn.",
        inline=False,
    )
    embed.add_field(
        name="`/commands`",
        value="List all available commands and what they do (this command).",
        inline=False,
    )
    embed.add_field(
        name="`/coinflip`",
        value="Flip a coin — returns Heads or Tails.",
        inline=False,
    )
    embed.add_field(
        name="`/roll [sides]`",
        value="Roll a die with N sides (default 6). Range: 2–100.",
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

    # ------------------------------------------------------------------
    # 7. Offer to move teams to voice channels
    # ------------------------------------------------------------------
    move_teams: Dict[str, List[int]] = {}
    for i, team in enumerate(drafted_teams, start=1):
        move_teams[f"Team {i}"] = list(team)
    await _maybe_prompt_move_vcs(interaction, move_teams)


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


class ConfirmView(discord.ui.View):
    """A reusable confirmation view with ✅ Confirm and ❌ Cancel buttons.

    Only the user with `invoker_id` can interact with the buttons.
    The view times out after 30 seconds, disabling all buttons.
    """

    def __init__(self, invoker_id: int, timeout: float = 30.0) -> None:
        super().__init__(timeout=timeout)
        self.invoker_id = invoker_id
        self.confirmed: Optional[bool] = None

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        """Only allow the original invoker to click buttons."""
        if interaction.user.id != self.invoker_id:
            await interaction.response.send_message(
                "❌ Only the draft organizer can use these buttons.",
                ephemeral=True,
            )
            return False
        return True

    async def on_timeout(self) -> None:
        """Disable all buttons when the view times out."""
        for item in self.children:
            if isinstance(item, discord.ui.Button):
                item.disabled = True
        # We can't edit the message from on_timeout without storing
        # the message reference, so we just disable the items.

    @discord.ui.button(label="Confirm", style=discord.ButtonStyle.danger, emoji="✅")
    async def confirm_button(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        self.confirmed = True
        self.stop()

    @discord.ui.button(label="Cancel", style=discord.ButtonStyle.secondary, emoji="❌")
    async def cancel_button(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        self.confirmed = False
        self.stop()


# ============================================================================
# MoveVC — Move teams to voice channels after drafting
# ============================================================================
#
# After /maketeam or a draft completes, the invoker is prompted with an
# ephemeral "Move teams to VCs?" message.  If they click Yes, one ephemeral
# message per team appears with a VC dropdown, Confirm Move, and Skip button.
#
# Confirming a team moves all its members (who are still in a VC) to the
# chosen voice channel and dynamically removes that VC from the other
# teams' dropdowns.
# ============================================================================


@dataclass
class MoveVCSession:
    """Tracks shared state for one moveVCs flow across multiple teams."""

    guild: discord.Guild
    invoker_id: int
    # team label → list of member user IDs
    teams: Dict[str, List[int]]
    # All VCs in the invoker's category (candidates for selection)
    category_vcs: List[discord.VoiceChannel] = field(default_factory=list)
    # Channel IDs already confirmed for a team
    confirmed_vc_ids: Set[int] = field(default_factory=set)
    # References to all active MoveTeamViews for dynamic updates
    views: List["MoveTeamView"] = field(default_factory=list)


class MoveTeamView(discord.ui.View):
    """Per-team view with a VC dropdown, Confirm Move, and Skip button.

    Only the invoker can interact.  No timeout — persists until interacted
    with or Discord's 15-minute interaction token expires.
    """

    def __init__(
        self,
        session: MoveVCSession,
        team_label: str,
        member_ids: List[int],
    ) -> None:
        super().__init__(timeout=None)
        self.session = session
        self.team_label = team_label
        self.member_ids = member_ids
        self.resolved = False  # True once confirmed or skipped
        self.message: Optional[discord.Message] = None  # set after send

        # Build the VC dropdown.
        self.vc_select = discord.ui.Select(
            placeholder="Select a voice channel…",
            min_values=1,
            max_values=1,
            options=self._build_options(),
        )
        self.vc_select.callback = self._select_callback
        self.add_item(self.vc_select)

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    def _build_options(self) -> List[discord.SelectOption]:
        """Build dropdown options from category VCs, excluding confirmed ones."""
        options = []
        for vc in self.session.category_vcs:
            if vc.id not in self.session.confirmed_vc_ids:
                label = vc.name
                # Show current member count as description
                member_count = sum(1 for m in vc.members if not m.bot)
                desc = f"{member_count} member{'s' if member_count != 1 else ''} currently"
                options.append(
                    discord.SelectOption(
                        label=label,
                        value=str(vc.id),
                        description=desc,
                    )
                )
        # Discord requires at least one option.
        if not options:
            options.append(
                discord.SelectOption(
                    label="No channels available",
                    value="none",
                    description="All VCs in this category have been assigned.",
                )
            )
        return options

    def _build_embed(self) -> discord.Embed:
        """Build the embed for this team's move message."""
        member_mentions = "\n".join(f"• <@{uid}>" for uid in self.member_ids)
        embed = discord.Embed(
            title=f"🔀  Move {self.team_label}",
            color=discord.Color.blurple(),
            description=(
                f"Select a voice channel and click **Confirm Move** to "
                f"move these members:\n\n{member_mentions}"
            ),
        )
        embed.set_footer(
            text="⚠️ These controls expire 15 minutes after they appear (Discord limitation)."
        )
        return embed

    async def refresh_dropdown(self) -> None:
        """Rebuild dropdown options and edit the message to reflect changes."""
        if self.resolved or self.message is None:
            return
        self.vc_select.options = self._build_options()
        try:
            await self.message.edit(view=self)
        except discord.NotFound:
            pass  # Message was deleted

    # ------------------------------------------------------------------
    # Interaction guard
    # ------------------------------------------------------------------

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.session.invoker_id:
            await interaction.response.send_message(
                "❌ Only the person who created the teams can use these controls.",
                ephemeral=True,
            )
            return False
        return True

    # ------------------------------------------------------------------
    # Callbacks
    # ------------------------------------------------------------------

    async def _select_callback(self, interaction: discord.Interaction) -> None:
        """Acknowledge the dropdown selection (no-op, value read on confirm)."""
        await interaction.response.defer()

    @discord.ui.button(label="Confirm Move", style=discord.ButtonStyle.success, emoji="✅")
    async def confirm_button(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        # Read the selected VC.
        selected_values = self.vc_select.values
        if not selected_values or selected_values[0] == "none":
            await interaction.response.send_message(
                "❌ Please select a voice channel first.",
                ephemeral=True,
            )
            return

        vc_id = int(selected_values[0])

        # Double-check that this VC hasn't been claimed since the dropdown was built.
        if vc_id in self.session.confirmed_vc_ids:
            await interaction.response.send_message(
                "❌ That voice channel was already assigned to another team. "
                "Please select a different one.",
                ephemeral=True,
            )
            return

        target_vc = self.session.guild.get_channel(vc_id)
        if not isinstance(target_vc, discord.VoiceChannel):
            await interaction.response.send_message(
                "❌ Could not find that voice channel. It may have been deleted.",
                ephemeral=True,
            )
            return

        # Mark as resolved and disable controls.
        self.resolved = True
        self.session.confirmed_vc_ids.add(vc_id)
        for item in self.children:
            if isinstance(item, (discord.ui.Button, discord.ui.Select)):
                item.disabled = True

        # Move members.
        moved = 0
        for uid in self.member_ids:
            member = self.session.guild.get_member(uid)
            if member and member.voice and member.voice.channel:
                try:
                    await member.move_to(target_vc)
                    moved += 1
                except discord.Forbidden:
                    pass  # Bot lacks Move Members permission for this user
                except discord.HTTPException:
                    pass  # Network/API error, skip silently

        # Update the message to show completion.
        done_embed = discord.Embed(
            title=f"✅  {self.team_label} → {target_vc.name}",
            color=discord.Color.green(),
            description=f"Moved **{moved}** member{'s' if moved != 1 else ''} to **{target_vc.name}**.",
        )
        await interaction.response.edit_message(embed=done_embed, view=self)

        # Update sibling dropdowns.
        await _update_remaining_dropdowns(self.session)

    @discord.ui.button(label="Skip", style=discord.ButtonStyle.secondary, emoji="⏭️")
    async def skip_button(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        self.resolved = True
        for item in self.children:
            if isinstance(item, (discord.ui.Button, discord.ui.Select)):
                item.disabled = True

        skip_embed = discord.Embed(
            title=f"⏭️  {self.team_label} — Skipped",
            color=discord.Color.light_grey(),
            description="This team will not be moved.",
        )
        await interaction.response.edit_message(embed=skip_embed, view=self)


async def _update_remaining_dropdowns(session: MoveVCSession) -> None:
    """Rebuild dropdown options for all unresolved MoveTeamViews."""
    for view in session.views:
        await view.refresh_dropdown()


class MovePromptView(discord.ui.View):
    """Initial yes/no ephemeral prompt: 'Move teams to VCs?'

    Only the invoker can interact.  No timeout.
    """

    def __init__(self, session: MoveVCSession) -> None:
        super().__init__(timeout=None)
        self.session = session

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.session.invoker_id:
            await interaction.response.send_message(
                "❌ Only the person who created the teams can use these controls.",
                ephemeral=True,
            )
            return False
        return True

    @discord.ui.button(label="Yes", style=discord.ButtonStyle.success, emoji="✅")
    async def yes_button(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        # Disable the prompt buttons.
        for item in self.children:
            if isinstance(item, discord.ui.Button):
                item.disabled = True
        await interaction.response.edit_message(
            content="🔀 Sending voice channel selectors…",
            view=self,
        )
        await _start_move_flow(interaction, self.session)

    @discord.ui.button(label="No", style=discord.ButtonStyle.secondary, emoji="❌")
    async def no_button(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        for item in self.children:
            if isinstance(item, discord.ui.Button):
                item.disabled = True
        await interaction.response.edit_message(
            content="👍 No teams will be moved.",
            view=self,
        )


async def _start_move_flow(
    interaction: discord.Interaction, session: MoveVCSession
) -> None:
    """Send one ephemeral MoveTeamView per team via interaction followup."""
    for team_label, member_ids in session.teams.items():
        view = MoveTeamView(session, team_label, member_ids)
        session.views.append(view)
        embed = view._build_embed()
        msg = await interaction.followup.send(
            embed=embed,
            view=view,
            ephemeral=True,
            wait=True,
        )
        view.message = msg


async def _maybe_prompt_move_vcs(
    interaction: discord.Interaction,
    teams: Dict[str, List[int]],
) -> None:
    """If the invoker is in a VC whose category has other VCs, send the
    move-to-VCs prompt as an ephemeral followup.

    *teams* maps team labels to lists of member IDs.
    """
    guild = interaction.guild
    if guild is None:
        return

    member = guild.get_member(interaction.user.id)
    if member is None or member.voice is None or member.voice.channel is None:
        return

    invoker_vc = member.voice.channel
    category = invoker_vc.category

    if category is None:
        return

    # Gather all VCs in the same category (excluding the invoker's current VC).
    category_vcs = [
        ch for ch in category.voice_channels
        if isinstance(ch, discord.VoiceChannel) and ch.id != invoker_vc.id
    ]

    if not category_vcs:
        return  # No other VCs to move to

    session = MoveVCSession(
        guild=guild,
        invoker_id=interaction.user.id,
        teams=teams,
        category_vcs=category_vcs,
    )

    prompt_view = MovePromptView(session)
    await interaction.followup.send(
        content="🔀 **Move teams to Voice Channels?**",
        view=prompt_view,
        ephemeral=True,
    )



async def _advance_draft(
    draft: DraftSession,
    channel: discord.abc.Messageable,
    interaction: Optional[discord.Interaction] = None,
) -> None:
    """Announce the next pick and start the 60-second timeout."""
    # Cancel any existing timeout.
    if draft.timeout_task and not draft.timeout_task.done():
        draft.timeout_task.cancel()

    if not draft.pool:
        await _end_draft(draft, channel, reason="All members have been drafted!", interaction=interaction)
        return

    if draft.turn_index >= len(draft.snake_order) and not draft.pending_bonus_picks:
        await _end_draft(draft, channel, reason="All draft rounds complete!", interaction=interaction)
        return

    # ------------------------------------------------------------------
    # Process bonus picks (queued from /draft-remove)
    # ------------------------------------------------------------------
    if draft.pending_bonus_picks:
        bonus_captain_id = draft.pending_bonus_picks[0]  # peek, don't pop yet

        # Auto-pick the last remaining player for the bonus captain.
        if len(draft.pool) == 1:
            draft.pending_bonus_picks.pop(0)
            last_id = next(iter(draft.pool))
            draft.pool.discard(last_id)
            draft.teams[bonus_captain_id].append(last_id)

            await channel.send(
                f"Only one player left — <@{last_id}> has been automatically "
                f"added to <@{bonus_captain_id}>'s team! (bonus pick)"
            )
            await _advance_draft(draft, channel, interaction=interaction)
            return

        # Announce the bonus pick turn.
        draft.pending_bonus_picks.pop(0)
        pool_mentions = ", ".join(f"<@{uid}>" for uid in draft.pool)
        embed = discord.Embed(
            title="🔄  Bonus Pick!",
            color=discord.Color.red(),
            description=(
                f"<@{bonus_captain_id}>, you get a **bonus pick** because a "
                f"player was removed from your team!\n"
                f"Use `/pick member:@user` to select someone.\n\n"
                f"**Available players** ({len(draft.pool)}):\n{pool_mentions}\n\n"
                f"_You have **60 seconds** before a random pick is made for you._"
            ),
        )
        await channel.send(content=f"<@{bonus_captain_id}>", embed=embed)

        # Temporarily override the snake order so /pick sees this captain as current.
        # We insert the bonus captain at the current turn_index position.
        draft.snake_order.insert(draft.turn_index, bonus_captain_id)

        # Start the auto-pick timeout.
        draft.timeout_task = asyncio.create_task(
            _auto_pick_after_timeout(draft, channel)
        )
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
        await _advance_draft(draft, channel, interaction=interaction)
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

    # If draft was cancelled or paused during the wait, do nothing.
    key = (draft.guild_id, draft.channel_id)
    if key not in active_drafts or active_drafts[key] is not draft:
        return

    if draft.paused:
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
    interaction: Optional[discord.Interaction] = None,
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

    # ------------------------------------------------------------------
    # MoveVC prompt — offer to move teams to voice channels
    # ------------------------------------------------------------------
    # Build a team dict using captain display names as labels.
    move_teams: Dict[str, List[int]] = {}
    for captain_id in draft.captain_ids:
        roster = draft.teams.get(captain_id, [])
        # Include the captain in the move list.
        all_members = [captain_id] + list(roster)
        captain_label = f"<@{captain_id}>"
        if guild:
            captain_member = guild.get_member(captain_id)
            if captain_member:
                captain_label = captain_member.display_name
        move_teams[f"{captain_label}'s Team"] = all_members

    if interaction is not None:
        # We have a fresh interaction — send ephemeral prompt.
        await _maybe_prompt_move_vcs(interaction, move_teams)
    elif guild is not None:
        # Auto-pick timeout path — no interaction available.
        # Send a regular (non-ephemeral) channel message locked to the invoker.
        invoker_member = guild.get_member(draft.invoker_id)
        if invoker_member and invoker_member.voice and invoker_member.voice.channel:
            invoker_vc = invoker_member.voice.channel
            category = invoker_vc.category
            if category:
                category_vcs = [
                    ch for ch in category.voice_channels
                    if isinstance(ch, discord.VoiceChannel) and ch.id != invoker_vc.id
                ]
                if category_vcs:
                    session = MoveVCSession(
                        guild=guild,
                        invoker_id=draft.invoker_id,
                        teams=move_teams,
                        category_vcs=category_vcs,
                    )
                    prompt_view = MovePromptView(session)
                    await channel.send(
                        content=f"<@{draft.invoker_id}> 🔀 **Move teams to Voice Channels?**",
                        view=prompt_view,
                    )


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

    # Block picks while the draft is paused.
    if draft.paused:
        await interaction.response.send_message(
            "⏸️ The draft is currently **paused**. Wait for the organizer to "
            "run `/draft-resume` before picking.",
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
    await _advance_draft(draft, channel, interaction=interaction)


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
    await _end_draft(draft, channel, reason="Draft was stopped by the organizer.", interaction=interaction)


# ============================================================================
# /draft-pause — Pause an active draft
# ============================================================================


@bot.tree.command(
    name="draft-pause",
    description="Pause the active draft (freezes timers, blocks picks).",
)
async def draft_pause(interaction: discord.Interaction) -> None:
    """
    Pause the active draft.  Only the original /draftstart invoker can do this.
    Cancels the current pick timer and blocks /pick until resumed.
    """
    log_command(interaction, "draft-pause")
    draft_key = _get_draft_key(interaction)
    draft = active_drafts.get(draft_key)

    if draft is None:
        await interaction.response.send_message(
            "❌ No active draft in this channel.",
            ephemeral=True,
        )
        return

    if interaction.user.id != draft.invoker_id:
        await interaction.response.send_message(
            f"❌ Only <@{draft.invoker_id}> (who started the draft) can pause it.",
            ephemeral=True,
        )
        return

    if draft.paused:
        await interaction.response.send_message(
            "ℹ️ The draft is already paused. Use `/draft-resume` to continue.",
            ephemeral=True,
        )
        return

    # Pause the draft and cancel the pick timer.
    draft.paused = True
    if draft.timeout_task and not draft.timeout_task.done():
        draft.timeout_task.cancel()

    embed = discord.Embed(
        title="⏸️  Draft Paused",
        color=discord.Color.light_grey(),
        description=(
            f"<@{interaction.user.id}> has paused the draft.\n\n"
            f"All pick timers are frozen and `/pick` is disabled.\n"
            f"Use `/draft-resume` to continue the draft."
        ),
    )
    await interaction.response.send_message(embed=embed)


# ============================================================================
# /draft-resume — Resume a paused draft
# ============================================================================


@bot.tree.command(
    name="draft-resume",
    description="Resume a paused draft (restarts the pick timer).",
)
async def draft_resume(interaction: discord.Interaction) -> None:
    """
    Resume a paused draft.  Only the original /draftstart invoker can do this.
    Restarts the 60-second pick timer from scratch and re-announces the
    current captain's turn.
    """
    log_command(interaction, "draft-resume")
    draft_key = _get_draft_key(interaction)
    draft = active_drafts.get(draft_key)

    if draft is None:
        await interaction.response.send_message(
            "❌ No active draft in this channel.",
            ephemeral=True,
        )
        return

    if interaction.user.id != draft.invoker_id:
        await interaction.response.send_message(
            f"❌ Only <@{draft.invoker_id}> (who started the draft) can resume it.",
            ephemeral=True,
        )
        return

    if not draft.paused:
        await interaction.response.send_message(
            "ℹ️ The draft is not paused.",
            ephemeral=True,
        )
        return

    # Unpause the draft.
    draft.paused = False

    embed = discord.Embed(
        title="▶️  Draft Resumed",
        color=discord.Color.green(),
        description=(
            f"<@{interaction.user.id}> has resumed the draft.\n\n"
            f"The pick timer has been restarted from scratch."
        ),
    )
    await interaction.response.send_message(embed=embed)

    # Re-announce the current turn and start a fresh 60-second timer.
    channel = interaction.channel
    assert channel is not None
    await _advance_draft(draft, channel)


# ============================================================================
# /draft-remove — Remove a member from an active draft
# ============================================================================


@bot.tree.command(
    name="draft-remove",
    description="Remove a member from the active draft (organizer only).",
)
@app_commands.describe(member="The member to remove from the draft")
async def draft_remove(
    interaction: discord.Interaction, member: discord.Member
) -> None:
    """
    Remove a member from an active draft.  Only the person who started the
    draft can use this.

    Two confirmation tiers:
      - If the member is in the draft pool (not yet picked): single warning.
      - If the member is on a team: two warnings, and the captain whose team
        they were on gets a bonus pick queued after the current turn.
    """
    log_command(interaction, "draft-remove", targets=[member.id])
    draft_key = _get_draft_key(interaction)
    draft = active_drafts.get(draft_key)

    # ------------------------------------------------------------------
    # 1. Validate draft exists
    # ------------------------------------------------------------------
    if draft is None:
        await interaction.response.send_message(
            "❌ No active draft in this channel.",
            ephemeral=True,
        )
        return

    # ------------------------------------------------------------------
    # 2. Only the draft invoker can remove
    # ------------------------------------------------------------------
    if interaction.user.id != draft.invoker_id:
        await interaction.response.send_message(
            f"❌ Only <@{draft.invoker_id}> (who started the draft) can remove members.",
            ephemeral=True,
        )
        return

    # ------------------------------------------------------------------
    # 3. Find where the member is in the draft
    # ------------------------------------------------------------------
    in_pool = member.id in draft.pool

    # Check if they're on a team.
    on_team_captain_id: Optional[int] = None
    for captain_id, roster in draft.teams.items():
        if member.id in roster:
            on_team_captain_id = captain_id
            break

    is_captain = member.id in set(draft.captain_ids)

    if not in_pool and on_team_captain_id is None:
        if is_captain:
            await interaction.response.send_message(
                f"❌ **{member.display_name}** is a captain and cannot be removed.",
                ephemeral=True,
            )
        else:
            await interaction.response.send_message(
                f"❌ **{member.display_name}** is not in the draft (not in the pool "
                f"and not on any team).",
                ephemeral=True,
            )
        return

    # ------------------------------------------------------------------
    # 4A. Member is in the pool (not yet picked) — single warning
    # ------------------------------------------------------------------
    if in_pool:
        view = ConfirmView(invoker_id=interaction.user.id)
        await interaction.response.send_message(
            f"⚠️ Are you sure you want to remove **{member.display_name}** "
            f"from the draft pool?\n\n"
            f"They will be removed entirely and cannot be re-added "
            f"(use `/draft-include` to add someone new instead).",
            view=view,
            ephemeral=True,
        )
        await view.wait()

        if not view.confirmed:
            await interaction.followup.send(
                f"❌ Removal of **{member.display_name}** cancelled.",
                ephemeral=True,
            )
            return

        # Re-validate the draft is still active and member is still in pool.
        if draft_key not in active_drafts or active_drafts[draft_key] is not draft:
            await interaction.followup.send(
                "❌ The draft has ended since you started this action.",
                ephemeral=True,
            )
            return

        if member.id not in draft.pool:
            await interaction.followup.send(
                f"❌ **{member.display_name}** is no longer in the draft pool.",
                ephemeral=True,
            )
            return

        # Execute the removal.
        draft.pool.discard(member.id)

        # Recalculate snake order for the new pool size.
        remaining_picks = len(draft.pool)
        if remaining_picks > 0:
            new_order = _get_snake_order(draft.captain_ids, remaining_picks)
            # Preserve picks already made: keep turn_index, replace future order.
            draft.snake_order = (
                draft.snake_order[:draft.turn_index] + new_order
            )

        # Public announcement.
        channel = interaction.channel
        assert channel is not None
        await channel.send(
            f"🚫 **{member.display_name}** has been removed from the draft pool "
            f"by <@{interaction.user.id}>."
        )

        await interaction.followup.send(
            f"✅ **{member.display_name}** has been removed from the draft pool.",
            ephemeral=True,
        )
        return

    # ------------------------------------------------------------------
    # 4B. Member is on a team — two-tier warning
    # ------------------------------------------------------------------
    assert on_team_captain_id is not None

    # First warning.
    view1 = ConfirmView(invoker_id=interaction.user.id)
    await interaction.response.send_message(
        f"⚠️ Are you sure you want to remove **{member.display_name}** "
        f"from the draft?\n\n"
        f"They are currently on <@{on_team_captain_id}>'s team.",
        view=view1,
        ephemeral=True,
    )
    await view1.wait()

    if not view1.confirmed:
        await interaction.followup.send(
            f"❌ Removal of **{member.display_name}** cancelled.",
            ephemeral=True,
        )
        return

    # Second warning — emphasize the team impact.
    view2 = ConfirmView(invoker_id=interaction.user.id)
    await interaction.followup.send(
        f"⚠️⚠️ **Second confirmation required.**\n\n"
        f"**{member.display_name}** is on <@{on_team_captain_id}>'s team. "
        f"Removing them will:\n"
        f"• Remove them from the draft entirely\n"
        f"• Give <@{on_team_captain_id}> a **bonus pick** after the current turn\n\n"
        f"Are you **absolutely sure**?",
        view=view2,
        ephemeral=True,
    )
    await view2.wait()

    if not view2.confirmed:
        await interaction.followup.send(
            f"❌ Removal of **{member.display_name}** cancelled.",
            ephemeral=True,
        )
        return

    # Re-validate the draft is still active.
    if draft_key not in active_drafts or active_drafts[draft_key] is not draft:
        await interaction.followup.send(
            "❌ The draft has ended since you started this action.",
            ephemeral=True,
        )
        return

    # Re-check the member is still on that team.
    if member.id not in draft.teams.get(on_team_captain_id, []):
        await interaction.followup.send(
            f"❌ **{member.display_name}** is no longer on "
            f"<@{on_team_captain_id}>'s team.",
            ephemeral=True,
        )
        return

    # Execute the removal from team.
    draft.teams[on_team_captain_id].remove(member.id)

    # Queue a bonus pick for the affected captain.
    draft.pending_bonus_picks.append(on_team_captain_id)

    # Public announcement.
    channel = interaction.channel
    assert channel is not None
    await channel.send(
        f"🚫 **{member.display_name}** has been removed from "
        f"<@{on_team_captain_id}>'s team by <@{interaction.user.id}>.\n"
        f"<@{on_team_captain_id}> will get a **bonus pick** after the current turn."
    )

    await interaction.followup.send(
        f"✅ **{member.display_name}** has been removed from "
        f"<@{on_team_captain_id}>'s team.",
        ephemeral=True,
    )


# ============================================================================
# /draft-include — Add a member to an active draft
# ============================================================================


@bot.tree.command(
    name="draft-include",
    description="Add a member to the active draft pool (organizer only).",
)
@app_commands.describe(member="The member to add to the draft pool")
async def draft_include(
    interaction: discord.Interaction, member: discord.Member
) -> None:
    """
    Add a member to an active draft's pool.  Only the person who started
    the draft can use this.  The member does NOT need to be in the voice
    channel (for cases where someone is running late or can't join the call).
    """
    log_command(interaction, "draft-include", targets=[member.id])
    draft_key = _get_draft_key(interaction)
    draft = active_drafts.get(draft_key)

    # ------------------------------------------------------------------
    # 1. Validate draft exists
    # ------------------------------------------------------------------
    if draft is None:
        await interaction.response.send_message(
            "❌ No active draft in this channel.",
            ephemeral=True,
        )
        return

    # ------------------------------------------------------------------
    # 2. Only the draft invoker can include
    # ------------------------------------------------------------------
    if interaction.user.id != draft.invoker_id:
        await interaction.response.send_message(
            f"❌ Only <@{draft.invoker_id}> (who started the draft) can add members.",
            ephemeral=True,
        )
        return

    # ------------------------------------------------------------------
    # 3. Validate the member isn't already in the draft
    # ------------------------------------------------------------------
    if member.bot:
        await interaction.response.send_message(
            "🤖 Bots cannot be added to the draft.",
            ephemeral=True,
        )
        return

    if member.id in draft.pool:
        await interaction.response.send_message(
            f"ℹ️ **{member.display_name}** is already in the draft pool.",
            ephemeral=True,
        )
        return

    if member.id in set(draft.captain_ids):
        await interaction.response.send_message(
            f"ℹ️ **{member.display_name}** is already a captain in this draft.",
            ephemeral=True,
        )
        return

    for captain_id, roster in draft.teams.items():
        if member.id in roster:
            await interaction.response.send_message(
                f"ℹ️ **{member.display_name}** is already on "
                f"<@{captain_id}>'s team.",
                ephemeral=True,
            )
            return

    # ------------------------------------------------------------------
    # 4. Confirmation
    # ------------------------------------------------------------------
    view = ConfirmView(invoker_id=interaction.user.id)
    await interaction.response.send_message(
        f"Are you sure you want to add **{member.display_name}** to the "
        f"draft pool?\n\n"
        f"They will be available for any captain to pick on their turn.",
        view=view,
        ephemeral=True,
    )
    await view.wait()

    if not view.confirmed:
        await interaction.followup.send(
            f"❌ Addition of **{member.display_name}** cancelled.",
            ephemeral=True,
        )
        return

    # Re-validate the draft is still active.
    if draft_key not in active_drafts or active_drafts[draft_key] is not draft:
        await interaction.followup.send(
            "❌ The draft has ended since you started this action.",
            ephemeral=True,
        )
        return

    if member.id in draft.pool:
        await interaction.followup.send(
            f"ℹ️ **{member.display_name}** was already added to the pool.",
            ephemeral=True,
        )
        return

    # ------------------------------------------------------------------
    # 5. Execute the inclusion
    # ------------------------------------------------------------------
    draft.pool.add(member.id)

    # Recalculate snake order to account for the extra player.
    remaining_picks = len(draft.pool)
    new_order = _get_snake_order(draft.captain_ids, remaining_picks)
    draft.snake_order = (
        draft.snake_order[:draft.turn_index] + new_order
    )

    # Public announcement.
    channel = interaction.channel
    assert channel is not None
    await channel.send(
        f"➕ **{member.display_name}** has been added to the draft pool "
        f"by <@{interaction.user.id}>!"
    )

    await interaction.followup.send(
        f"✅ **{member.display_name}** has been added to the draft pool.",
        ephemeral=True,
    )


# ============================================================================
# /coinflip — Flip a coin
# ============================================================================


@bot.tree.command(
    name="coinflip",
    description="Flip a coin — Heads or Tails!",
)
async def coinflip(interaction: discord.Interaction) -> None:
    """Flip a coin and announce the result."""
    log_command(interaction, "coinflip")
    result = random.choice(["Heads", "Tails"])
    emoji = "🪙"
    face_emoji = "👑" if result == "Heads" else "🌿"

    embed = discord.Embed(
        title=f"{emoji}  Coin Flip!",
        color=discord.Color.gold(),
        description=f"{face_emoji} **{result}!**",
    )
    embed.set_footer(text=f"Flipped by {interaction.user.display_name}")
    await interaction.response.send_message(embed=embed)


# ============================================================================
# /roll — Roll a die
# ============================================================================


@bot.tree.command(
    name="roll",
    description="Roll a die with N sides (default: 6).",
)
@app_commands.describe(sides="Number of sides on the die (2–100, default 6)")
async def roll(
    interaction: discord.Interaction, sides: Optional[int] = 6
) -> None:
    """Roll a die with the specified number of sides."""
    log_command(interaction, "roll")

    if sides is None:
        sides = 6

    if sides < 2 or sides > 100:
        await interaction.response.send_message(
            "❌ Sides must be between **2** and **100**.",
            ephemeral=True,
        )
        return

    result = random.randint(1, sides)

    embed = discord.Embed(
        title="🎲  Dice Roll!",
        color=discord.Color.blue(),
        description=f"Rolling a **d{sides}**...\n\n🎯 **{result}**",
    )
    embed.set_footer(text=f"Rolled by {interaction.user.display_name}")
    await interaction.response.send_message(embed=embed)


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
