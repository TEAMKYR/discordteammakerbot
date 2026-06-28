# ============================================================================
# view_stats.py — TeamBot Usage Analytics Viewer
# ============================================================================
#
# Run this script to see bot usage statistics from the JSON log.
#
#   python view_stats.py              — show all stats
#   python view_stats.py --recent 20  — show the 20 most recent invocations
#
# No extra dependencies required (stdlib only).
# ============================================================================

import json
import sys
from collections import Counter
from pathlib import Path

LOG_PATH = Path(__file__).parent / "usage_log.jsonl"


def load_entries() -> list[dict]:
    """Read all JSON-line entries from the log file."""
    if not LOG_PATH.exists():
        print(f"⚠  No log file found at {LOG_PATH}")
        print("   The log is created automatically once someone uses a bot command.")
        sys.exit(0)

    entries: list[dict] = []
    with open(LOG_PATH, "r", encoding="utf-8") as f:
        for line_num, line in enumerate(f, start=1):
            line = line.strip()
            if not line:
                continue
            try:
                entries.append(json.loads(line))
            except json.JSONDecodeError:
                print(f"⚠  Skipping malformed line {line_num}")
    return entries


def print_divider(title: str) -> None:
    print(f"\n{'=' * 50}")
    print(f"  {title}")
    print(f"{'=' * 50}")


def show_overview(entries: list[dict]) -> None:
    print_divider("📊  OVERVIEW")

    # Total Call Count — every command invocation ever logged.
    print(f"  Total call count: {len(entries)}")

    if entries:
        first = entries[0].get("timestamp", "?")
        last = entries[-1].get("timestamp", "?")
        print(f"  First logged:  {first}")
        print(f"  Latest logged: {last}")

    # Total User Count — sum of all members in every guild that uses
    # the bot.  We take the most recent guild_member_count per guild
    # from the log entries.
    latest_member_count: dict[int, int] = {}
    for e in entries:
        gid = e.get("guild_id")
        count = e.get("guild_member_count")
        if gid is not None and count is not None:
            latest_member_count[gid] = count  # last seen wins
    total_users = sum(latest_member_count.values())
    print(f"  Total user count (all guild members): {total_users}")
    if latest_member_count:
        print(f"    across {len(latest_member_count)} guild(s)")

    # Total Applicants — unique user IDs that appeared as targets
    # in /maketeam drafts or /omit commands.
    applicant_ids: set[int] = set()
    for e in entries:
        if e.get("command") in ("maketeam", "omit"):
            for tid in e.get("targets", []):
                applicant_ids.add(tid)
    print(f"  Total applicants (drafted / omitted): {len(applicant_ids)}")


def show_command_breakdown(entries: list[dict]) -> None:
    print_divider("📋  COMMANDS BREAKDOWN")
    counts = Counter(e.get("command", "unknown") for e in entries)
    if not counts:
        print("  No data yet.")
        return

    max_name_len = max(len(name) for name in counts)
    for cmd, cnt in counts.most_common():
        bar = "█" * min(cnt, 40)
        print(f"  /{cmd:<{max_name_len}}  {cnt:>5}  {bar}")


def show_top_guilds(entries: list[dict], limit: int = 10) -> None:
    print_divider(f"🏆  TOP {limit} GUILDS")
    guild_counts: Counter = Counter()
    guild_names: dict[int, str] = {}

    for e in entries:
        gid = e.get("guild_id")
        if gid is not None:
            guild_counts[gid] += 1
            # Keep the most recent name for each guild
            gname = e.get("guild_name")
            if gname:
                guild_names[gid] = gname

    if not guild_counts:
        print("  No guild data yet.")
        return

    for rank, (gid, cnt) in enumerate(guild_counts.most_common(limit), start=1):
        name = guild_names.get(gid, "Unknown")
        print(f"  {rank:>2}. {name:<30}  {cnt:>5} calls   (ID: {gid})")





def show_recent(entries: list[dict], count: int = 10) -> None:
    print_divider(f"🕐  {count} MOST RECENT INVOCATIONS")
    recent = entries[-count:]
    for e in reversed(recent):
        ts = e.get("timestamp", "?")[:19].replace("T", " ")
        cmd = e.get("command", "?")
        user = e.get("user_name", "?")
        guild = e.get("guild_name", "?")
        print(f"  {ts}   /{cmd:<12}  by {user:<25}  in {guild}")


def main() -> None:
    entries = load_entries()

    # Parse --recent N flag
    recent_count = 10
    if "--recent" in sys.argv:
        idx = sys.argv.index("--recent")
        if idx + 1 < len(sys.argv):
            try:
                recent_count = int(sys.argv[idx + 1])
            except ValueError:
                pass

    show_overview(entries)
    show_command_breakdown(entries)
    show_top_guilds(entries)
    show_recent(entries, recent_count)

    print(f"\n{'─' * 50}")
    print(f"  Log file: {LOG_PATH}")
    print(f"{'─' * 50}\n")


if __name__ == "__main__":
    main()
