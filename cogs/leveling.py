"""
cogs/leveling.py — XP-based leveling system with automatic role assignment.

Rules:
  - Each message earns 15–25 XP with a 60-second cooldown per user
  - Levels are defined by XP thresholds (100 * level^2)
  - Admins map levels to roles via _addlevelrole
  - Only one level role is held at a time — old role removed on level up
  - No pings on level up or role assignment
  - If a user has a level role higher than their earned level (manually assigned),
    they still earn XP but the bot won't touch their roles until they catch up
"""
import random
import time
import discord
from discord import app_commands
from discord.ext import commands
from db import get_db
from permissions import bot_permission_check, has_bot_permission


HELP_PAGE = {
    "title": "🤖 Bot Commands",
    "subtitle": "📖 Leveling",
    "fields": [
        ("_rank [user]",               "🌐 Show your (or another user's) level and XP."),
        ("_leaderboard",               "🌐 Top 10 users by XP."),
        ("/levelrole add level role",  "🔑 Assign a role at a level."),
        ("/levelrole remove level",    "🔑 Remove the role at a level."),
        ("/levelrole list",            "🌐 List all level to role mappings."),
        ("_setxp @user N",             "🔒 Manually set a user's XP."),
        ("_resetxp @user",             "🔒 Reset a user's XP to 0."),
    ],
}

XP_MIN     = 15
XP_MAX     = 25
XP_COOLDOWN = 60  # seconds


def xp_for_level(level: int) -> int:
    """Total XP required to reach this level."""
    return 100 * (level ** 2)


def level_from_xp(xp: int) -> int:
    """Current level based on total XP."""
    level = 0
    while xp >= xp_for_level(level + 1):
        level += 1
    return level


# ─────────────────────────────────────────────
#  DB helpers
# ─────────────────────────────────────────────
async def setup_leveling_db():
    conn = await get_db()
    await conn.execute("""
        CREATE TABLE IF NOT EXISTS user_xp (
            guild_id  BIGINT NOT NULL,
            user_id   BIGINT NOT NULL,
            xp        INT    NOT NULL DEFAULT 0,
            username  TEXT,
            PRIMARY KEY (guild_id, user_id)
        )
    """)
    await conn.execute("""
        ALTER TABLE user_xp ADD COLUMN IF NOT EXISTS username TEXT
    """)
    await conn.execute("""
        CREATE TABLE IF NOT EXISTS level_roles (
            guild_id  BIGINT NOT NULL,
            level     INT    NOT NULL,
            role_id   BIGINT NOT NULL,
            PRIMARY KEY (guild_id, level)
        )
    """)
    await conn.close()


async def db_get_xp(guild_id: int, user_id: int) -> int:
    conn = await get_db()
    row = await conn.fetchrow(
        "SELECT xp FROM user_xp WHERE guild_id = $1 AND user_id = $2",
        guild_id, user_id
    )
    await conn.close()
    return row["xp"] if row else 0


async def db_add_xp(guild_id: int, user_id: int, amount: int, username: str = None) -> int:
    """Add XP and return new total."""
    conn = await get_db()
    row = await conn.fetchrow("""
        INSERT INTO user_xp (guild_id, user_id, xp, username)
        VALUES ($1, $2, $3, $4)
        ON CONFLICT (guild_id, user_id) DO UPDATE
            SET xp = user_xp.xp + $3,
                username = COALESCE($4, user_xp.username)
        RETURNING xp
    """, guild_id, user_id, amount, username)
    await conn.close()
    return row["xp"]


async def db_set_xp(guild_id: int, user_id: int, amount: int):
    conn = await get_db()
    await conn.execute("""
        INSERT INTO user_xp (guild_id, user_id, xp)
        VALUES ($1, $2, $3)
        ON CONFLICT (guild_id, user_id) DO UPDATE SET xp = $3
    """, guild_id, user_id, amount)
    await conn.close()


async def db_get_leaderboard(guild_id: int, limit: int = 100):
    conn = await get_db()
    rows = await conn.fetch(
        "SELECT user_id, xp, username FROM user_xp WHERE guild_id = $1 ORDER BY xp DESC LIMIT $2",
        guild_id, limit
    )
    await conn.close()
    return rows


async def db_get_all_level_roles(guild_id: int):
    conn = await get_db()
    rows = await conn.fetch(
        "SELECT level, role_id FROM level_roles WHERE guild_id = $1 ORDER BY level",
        guild_id
    )
    await conn.close()
    return rows


async def db_add_level_role(guild_id: int, level: int, role_id: int):
    conn = await get_db()
    await conn.execute("""
        INSERT INTO level_roles (guild_id, level, role_id)
        VALUES ($1, $2, $3)
        ON CONFLICT (guild_id, level) DO UPDATE SET role_id = $3
    """, guild_id, level, role_id)
    await conn.close()


async def db_remove_level_role(guild_id: int, level: int):
    conn = await get_db()
    result = await conn.execute(
        "DELETE FROM level_roles WHERE guild_id = $1 AND level = $2",
        guild_id, level
    )
    await conn.close()
    return result


# ─────────────────────────────────────────────
#  Cog
# ─────────────────────────────────────────────
class LevelingCog(commands.Cog, name="Leveling"):

    def __init__(self, bot: commands.Bot):
        self.bot = bot
        # Cooldown tracker: { (guild_id, user_id): last_xp_timestamp }
        self._cooldowns: dict[tuple, float] = {}
        # Level roles cache: { guild_id: { level: role_id } }
        self._level_roles: dict[int, dict[int, int]] = {}
        # XP cache: { (guild_id, user_id): xp }
        self._xp_cache: dict[tuple, int] = {}
        # Username cache: { (guild_id, user_id): username }
        self._username_cache: dict[tuple, str] = {}

    async def cog_load(self):
        await setup_leveling_db()
        await self._reload_level_roles()
        await self._load_xp_cache()

    async def _load_xp_cache(self):
        """Load all XP data into memory on startup."""
        conn = await get_db()
        rows = await conn.fetch("SELECT guild_id, user_id, xp, username FROM user_xp")
        await conn.close()
        self._xp_cache.clear()
        self._username_cache.clear()
        for row in rows:
            key = (row["guild_id"], row["user_id"])
            self._xp_cache[key] = row["xp"]
            if row["username"]:
                self._username_cache[key] = row["username"]
        print(f"📊  Loaded {len(self._xp_cache)} XP records into cache")

    async def _reload_level_roles(self):
        """Load level roles for every guild from the DB.
        Must not rely on bot.guilds: cog_load runs before the bot connects,
        so that list is empty at this point.
        """
        conn = await get_db()
        rows = await conn.fetch("SELECT guild_id, level, role_id FROM level_roles")
        await conn.close()
        self._level_roles.clear()
        for row in rows:
            self._level_roles.setdefault(row["guild_id"], {})[row["level"]] = row["role_id"]
        print(f"🔑  Loaded level roles for {len(self._level_roles)} guild(s)")

    def _get_level_roles(self, guild_id: int) -> dict[int, int]:
        return self._level_roles.get(guild_id, {})

    async def _sync_level_role(self, member: discord.Member, level: int):
        """Make sure the member holds the correct level role for their level.
        Returns the role if it was newly assigned, else None.
        Skips members who hold a level role above their earned level (manually given).
        """
        level_roles = self._get_level_roles(member.guild.id)
        if not level_roles:
            return None

        member_role_ids = {r.id for r in member.roles}

        held_levels = [lvl for lvl, rid in level_roles.items() if rid in member_role_ids]
        highest_held = max(held_levels) if held_levels else 0
        if highest_held > level:
            # A higher level role was given manually: drop any lower level roles
            lower = [
                member.guild.get_role(rid)
                for lvl, rid in level_roles.items()
                if lvl < highest_held and rid in member_role_ids
            ]
            lower = [r for r in lower if r]
            if lower:
                try:
                    await member.remove_roles(*lower, reason="Higher level role present")
                except (discord.Forbidden, discord.HTTPException) as e:
                    print(f"⚠️  Could not remove lower level roles from {member}: {e}")
            return None

        eligible = {lvl: rid for lvl, rid in level_roles.items() if lvl <= level}
        if not eligible:
            return None

        target_role_id = eligible[max(eligible)]
        target_role = member.guild.get_role(target_role_id)
        if not target_role:
            print(f"⚠️  Level role {target_role_id} no longer exists in {member.guild.name}")
            return None

        roles_to_remove = [
            member.guild.get_role(rid)
            for rid in level_roles.values()
            if rid in member_role_ids and rid != target_role_id
        ]
        roles_to_remove = [r for r in roles_to_remove if r]

        already_has = target_role_id in member_role_ids
        if already_has and not roles_to_remove:
            return None  # nothing to change

        try:
            if roles_to_remove:
                await member.remove_roles(*roles_to_remove, reason="Level roles: removing old level role")
            if not already_has:
                await member.add_roles(target_role, reason=f"Reached level {level}")
        except discord.Forbidden:
            print(
                f"⚠️  Cannot assign {target_role.name} to {member}: bot needs Manage Roles "
                f"and its role must be ABOVE the level roles in Server Settings > Roles"
            )
            return None
        except discord.HTTPException as e:
            print(f"⚠️  Role update failed for {member}: {e}")
            return None

        return None if already_has else target_role

    async def _handle_level_up(self, member: discord.Member, old_level: int, new_level: int, channel: discord.TextChannel = None):
        """Announce the level up in the channel the user last messaged in."""
        if channel:
            await channel.send(
                f"{member.display_name} reached level {new_level}!",
                allowed_mentions=discord.AllowedMentions.none()
            )

    @commands.Cog.listener()
    async def on_member_update(self, before: discord.Member, after: discord.Member):
        """When a higher level role is added, remove the lower level roles."""
        if before.roles == after.roles:
            return
        if after.guild_permissions.administrator:
            return
        level_roles = self._get_level_roles(after.guild.id)
        if not level_roles:
            return

        role_to_level = {rid: lvl for lvl, rid in level_roles.items()}
        added_ids = {r.id for r in after.roles} - {r.id for r in before.roles}
        added_levels = [role_to_level[rid] for rid in added_ids if rid in role_to_level]
        if not added_levels:
            return

        top_added = max(added_levels)
        lower = [r for r in after.roles if role_to_level.get(r.id, top_added) < top_added]
        if not lower:
            return
        try:
            await after.remove_roles(*lower, reason="Higher level role added")
        except discord.Forbidden:
            print(f"⚠️  Cannot remove lower level roles from {after}: check Manage Roles and role order")
        except discord.HTTPException as e:
            print(f"⚠️  Failed removing lower level roles from {after}: {e}")

    async def handle_message(self, message: discord.Message):
        if not message.guild:
            return

        key = (message.guild.id, message.author.id)
        now = time.time()

        # Check cooldown
        last = self._cooldowns.get(key, 0)
        if now - last < XP_COOLDOWN:
            return

        self._cooldowns[key] = now
        xp_gain = random.randint(XP_MIN, XP_MAX)
        key = (message.guild.id, message.author.id)

        old_xp = self._xp_cache.get(key, 0)
        new_xp = old_xp + xp_gain

        # Update cache instantly
        self._xp_cache[key] = new_xp
        self._username_cache[key] = message.author.display_name

        # Update DB in background — doesn't slow down response
        self.bot.loop.create_task(
            db_add_xp(message.guild.id, message.author.id, xp_gain, message.author.display_name)
        )

        old_level = level_from_xp(old_xp)
        new_level = level_from_xp(new_xp)

        if new_level > old_level:
            await self._handle_level_up(message.author, old_level, new_level, message.channel)

        # Check roles on every XP gain so anyone already past a threshold gets caught up
        awarded = await self._sync_level_role(message.author, new_level)
        if awarded:
            await message.channel.send(
                f"{message.author.display_name} has been awarded the {awarded.name} role!",
                allowed_mentions=discord.AllowedMentions.none()
            )

    # ── Commands ──────────────────────────────

    @commands.command(name="rank")
    async def rank(self, ctx, member: discord.Member = None):
        """Show your current level and XP.
        Usage: _rank  or  _rank @user
        """
        member = member or ctx.author
        xp = self._xp_cache.get((ctx.guild.id, member.id), 0)
        level = level_from_xp(xp)
        current_threshold = xp_for_level(level)
        next_threshold = xp_for_level(level + 1)
        progress = xp - current_threshold
        needed = next_threshold - current_threshold

        # Progress bar
        filled = int((progress / needed) * 20)
        bar = "█" * filled + "░" * (20 - filled)

        embed = discord.Embed(color=discord.Color.blurple())
        embed.set_author(name=member.display_name, icon_url=member.display_avatar.url)
        embed.add_field(name="Level", value=str(level), inline=True)
        embed.add_field(name="XP", value=f"{xp:,}", inline=True)
        embed.add_field(name="Progress", value=f"`{bar}` {progress}/{needed} XP to level {level + 1}", inline=False)

        # Show current level role if any
        level_roles = self._get_level_roles(ctx.guild.id)
        eligible = {lvl: rid for lvl, rid in level_roles.items() if lvl <= level}
        if eligible:
            role = ctx.guild.get_role(eligible[max(eligible.keys())])
            if role:
                embed.add_field(name="Role", value=role.mention, inline=True)

        await ctx.send(embed=embed, allowed_mentions=discord.AllowedMentions.none())

    @commands.command(name="leaderboard")
    async def leaderboard(self, ctx):
        """Show the leaderboard with pagination."""
        rows = await db_get_leaderboard(ctx.guild.id, limit=100)
        if not rows:
            await ctx.send("No XP data yet. Start chatting!")
            return

        # Build entries list
        entries = []
        medals = ["🥇", "🥈", "🥉"]
        for i, row in enumerate(rows):
            # Prefer live display name, fall back to stored username
            member = ctx.guild.get_member(row["user_id"])
            name = member.display_name if member else (row["username"] or "Unknown User")
            level = level_from_xp(row["xp"])
            prefix = medals[i] if i < 3 else f"{i + 1}."
            entries.append(f"{prefix} **{name}** — Level {level} ({row['xp']:,} XP)")

        view = LeaderboardView(entries)
        await ctx.send(embed=view.build_embed(), view=view, allowed_mentions=discord.AllowedMentions.none())

    @commands.command(name="addlevelrole")
    @bot_permission_check()
    async def add_level_role(self, ctx, level: int, role: discord.Role):
        """Assign a role when a user reaches a level.
        Usage: _addlevelrole 5 @Role
        """
        if level < 1:
            await ctx.send("Level must be at least 1.")
            return

        await db_add_level_role(ctx.guild.id, level, role.id)
        self._level_roles.setdefault(ctx.guild.id, {})[level] = role.id

        embed = discord.Embed(title="Level Role Added", color=discord.Color.green())
        embed.add_field(name="Level", value=str(level), inline=True)
        embed.add_field(name="Role", value=role.mention, inline=True)
        embed.set_footer(text="Users who reach this level will automatically receive this role.")
        await ctx.send(embed=embed, allowed_mentions=discord.AllowedMentions.none())

    @commands.command(name="removelevelrole")
    @bot_permission_check()
    async def remove_level_role(self, ctx, level: int):
        """Remove the role assigned at a level.
        Usage: _removelevelrole 5
        """
        result = await db_remove_level_role(ctx.guild.id, level)
        if result == "DELETE 0":
            await ctx.send(f"No role assigned at level {level}.")
            return

        self._level_roles.get(ctx.guild.id, {}).pop(level, None)
        await ctx.send(f"Level role for level {level} removed.")

    @commands.command(name="listlevelroles")
    @bot_permission_check()
    async def list_level_roles(self, ctx):
        """List all level → role mappings."""
        level_roles = self._get_level_roles(ctx.guild.id)
        if not level_roles:
            await ctx.send("No level roles set. Use _addlevelrole to add one.")
            return

        embed = discord.Embed(title="Level Roles", color=discord.Color.blurple())
        for level in sorted(level_roles.keys()):
            role = ctx.guild.get_role(level_roles[level])
            rname = role.mention if role else f"Unknown role ({level_roles[level]})"
            xp_needed = xp_for_level(level)
            embed.add_field(
                name=f"Level {level}",
                value=f"{rname}\n{xp_needed:,} XP needed",
                inline=True
            )
        await ctx.send(embed=embed, allowed_mentions=discord.AllowedMentions.none())

    @commands.command(name="setxp")
    @commands.has_permissions(administrator=True)
    async def set_xp(self, ctx, member: discord.Member, amount: int):
        """Manually set a user's XP.
        Usage: _setxp @user 500
        """
        if amount < 0:
            await ctx.send("XP cannot be negative.")
            return
        await db_set_xp(ctx.guild.id, member.id, amount)
        level = level_from_xp(amount)
        await ctx.send(
            f"Set {member.display_name}'s XP to {amount:,} (Level {level}).",
            allowed_mentions=discord.AllowedMentions.none()
        )

    @commands.command(name="resetxp")
    @commands.has_permissions(administrator=True)
    async def reset_xp(self, ctx, member: discord.Member):
        """Reset a user's XP to 0.
        Usage: _resetxp @user
        """
        await db_set_xp(ctx.guild.id, member.id, 0)
        await ctx.send(
            f"Reset {member.display_name}'s XP to 0.",
            allowed_mentions=discord.AllowedMentions.none()
        )



class LeaderboardView(discord.ui.View):
    PAGE_SIZE = 10

    def __init__(self, entries: list[str]):
        super().__init__(timeout=120)
        self.entries = entries
        self.page = 0
        self.total_pages = max(1, (len(entries) + self.PAGE_SIZE - 1) // self.PAGE_SIZE)
        self._update_buttons()

    def _update_buttons(self):
        self.prev_button.disabled = self.page == 0
        self.next_button.disabled = self.page >= self.total_pages - 1

    def build_embed(self) -> discord.Embed:
        start = self.page * self.PAGE_SIZE
        chunk = self.entries[start:start + self.PAGE_SIZE]
        embed = discord.Embed(
            title="Leaderboard",
            description="\n".join(chunk),
            color=discord.Color.gold(),
        )
        embed.set_footer(text=f"Page {self.page + 1}/{self.total_pages}  |  {len(self.entries)} users total")
        return embed

    @discord.ui.button(label="Previous", style=discord.ButtonStyle.gray)
    async def prev_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        self.page -= 1
        self._update_buttons()
        await interaction.response.edit_message(embed=self.build_embed(), view=self)

    @discord.ui.button(label="Next", style=discord.ButtonStyle.gray)
    async def next_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        self.page += 1
        self._update_buttons()
        await interaction.response.edit_message(embed=self.build_embed(), view=self)



# ─────────────────────────────────────────────
#  Slash commands for level roles
# ─────────────────────────────────────────────
levelrole = app_commands.Group(name="levelrole", description="Manage automatic level roles.")


async def _check_perm(interaction: discord.Interaction) -> bool:
    if not isinstance(interaction.user, discord.Member):
        return False
    if await has_bot_permission(interaction.user):
        return True
    await interaction.response.send_message(
        "🚫  You don't have permission to use this command.", ephemeral=True
    )
    return False


@levelrole.command(name="add", description="Assign a role when a user reaches a level.")
@app_commands.describe(level="The level to assign the role at", role="The role to assign")
async def levelrole_add(interaction: discord.Interaction, level: int, role: discord.Role):
    if not await _check_perm(interaction):
        return
    if level < 1:
        await interaction.response.send_message("Level must be at least 1.", ephemeral=True)
        return
    await db_add_level_role(interaction.guild.id, level, role.id)
    cog = interaction.client.get_cog("Leveling")
    if cog:
        cog._level_roles.setdefault(interaction.guild.id, {})[level] = role.id
    embed = discord.Embed(title="Level Role Added", color=discord.Color.green())
    embed.add_field(name="Level", value=str(level), inline=True)
    embed.add_field(name="Role", value=role.mention, inline=True)
    embed.add_field(name="XP needed", value=f"{xp_for_level(level):,}", inline=True)
    embed.set_footer(text="Users who reach this level will automatically receive this role.")
    await interaction.response.send_message(embed=embed, allowed_mentions=discord.AllowedMentions.none())


@levelrole.command(name="remove", description="Remove the role assigned at a level.")
@app_commands.describe(level="The level to remove the role from")
async def levelrole_remove(interaction: discord.Interaction, level: int):
    if not await _check_perm(interaction):
        return
    result = await db_remove_level_role(interaction.guild.id, level)
    cog = interaction.client.get_cog("Leveling")
    if cog:
        cog._level_roles.get(interaction.guild.id, {}).pop(level, None)
    if result == "DELETE 0":
        await interaction.response.send_message(f"No role assigned at level {level}.", ephemeral=True)
        return
    await interaction.response.send_message(f"Level role for level {level} removed.")


@levelrole.command(name="list", description="List all level → role mappings.")
async def levelrole_list(interaction: discord.Interaction):
    cog = interaction.client.get_cog("Leveling")
    level_roles = cog._get_level_roles(interaction.guild.id) if cog else {}
    if not level_roles:
        await interaction.response.send_message("No level roles set. Use /levelrole add to add one.", ephemeral=True)
        return
    embed = discord.Embed(title="Level Roles", color=discord.Color.blurple())
    for level in sorted(level_roles.keys()):
        role = interaction.guild.get_role(level_roles[level])
        rname = role.mention if role else f"Unknown role ({level_roles[level]})"
        embed.add_field(
            name=f"Level {level}",
            value=f"{rname}\n{xp_for_level(level):,} XP needed",
            inline=True
        )
    await interaction.response.send_message(embed=embed, allowed_mentions=discord.AllowedMentions.none())


async def setup(bot: commands.Bot):
    await bot.add_cog(LevelingCog(bot))
    bot.tree.add_command(levelrole)
