"""サーバーで起きたことをログチャンネルに記録する (!mod set log_channel_id #チャンネル で有効化)。"""
import datetime

import discord
from discord.ext import commands

import server_settings as ss


def _embed(title: str, color: discord.Color, description: str = "") -> discord.Embed:
    return discord.Embed(title=title, description=description, color=color, timestamp=discord.utils.utcnow())


def _clip(text: str | None, limit: int = 1000) -> str:
    if not text:
        return "(本文なし)"
    return text if len(text) <= limit else text[:limit] + "…"


async def _actor(guild: discord.Guild, action: discord.AuditLogAction, target_id: int) -> str | None:
    """直近の監査ログから実行者を探す。権限がなければ None。"""
    if not guild.me.guild_permissions.view_audit_log:
        return None
    try:
        since = discord.utils.utcnow() - datetime.timedelta(seconds=30)
        async for entry in guild.audit_logs(limit=5, action=action):
            if entry.created_at < since:
                break
            if getattr(entry.target, "id", None) == target_id:
                return entry.user.mention if entry.user else None
    except discord.HTTPException:
        return None
    return None


class AuditLog(commands.Cog):
    def __init__(self, bot):
        self.bot = bot

    # ---- メッセージ ----

    @commands.Cog.listener()
    async def on_message_delete(self, message: discord.Message):
        if message.guild is None or message.author.bot:
            return
        if message.id in ss.bot_deleted_ids:
            ss.bot_deleted_ids.discard(message.id)
            return
        e = _embed("🗑️ メッセージ削除", discord.Color.dark_grey())
        e.add_field(name="投稿者", value=message.author.mention, inline=True)
        e.add_field(name="チャンネル", value=message.channel.mention, inline=True)
        e.add_field(name="内容", value=_clip(message.content), inline=False)
        if message.attachments:
            e.add_field(name="添付", value="\n".join(a.filename for a in message.attachments)[:1000], inline=False)
        await ss.send_log(message.guild, e)

    @commands.Cog.listener()
    async def on_bulk_message_delete(self, messages: list[discord.Message]):
        if not messages or messages[0].guild is None:
            return
        user_msgs = [m for m in messages if m.id not in ss.bot_deleted_ids]
        if not user_msgs:
            return
        e = _embed("🗑️ メッセージ一括削除", discord.Color.dark_grey(),
                   f"{messages[0].channel.mention} で {len(messages)} 件")
        await ss.send_log(messages[0].guild, e)

    @commands.Cog.listener()
    async def on_message_edit(self, before: discord.Message, after: discord.Message):
        if after.guild is None or after.author.bot or before.content == after.content:
            return
        e = _embed("✏️ メッセージ編集", discord.Color.blue(), f"[発言へ移動]({after.jump_url})")
        e.add_field(name="投稿者", value=after.author.mention, inline=True)
        e.add_field(name="チャンネル", value=after.channel.mention, inline=True)
        e.add_field(name="編集前", value=_clip(before.content, 500), inline=False)
        e.add_field(name="編集後", value=_clip(after.content, 500), inline=False)
        await ss.send_log(after.guild, e)

    # ---- メンバー ----

    @commands.Cog.listener()
    async def on_member_join(self, member: discord.Member):
        age = discord.utils.utcnow() - member.created_at
        e = _embed("📥 参加", discord.Color.green(), f"{member.mention} `{member}`")
        e.add_field(name="アカウント作成", value=f"{discord.utils.format_dt(member.created_at, 'R')} ({age.days}日前)")
        e.set_thumbnail(url=member.display_avatar.url)
        await ss.send_log(member.guild, e)

    @commands.Cog.listener()
    async def on_member_remove(self, member: discord.Member):
        kicked_by = await _actor(member.guild, discord.AuditLogAction.kick, member.id)
        title = "👢 キック" if kicked_by else "📤 退出"
        e = _embed(title, discord.Color.orange(), f"{member.mention} `{member}`")
        if kicked_by:
            e.add_field(name="実行者", value=kicked_by)
        roles = [r.mention for r in member.roles if not r.is_default()]
        if roles:
            e.add_field(name="持っていたロール", value=" ".join(roles)[:1000], inline=False)
        await ss.send_log(member.guild, e)

    @commands.Cog.listener()
    async def on_member_ban(self, guild: discord.Guild, user: discord.User):
        e = _embed("🔨 BAN", discord.Color.red(), f"{user.mention} `{user}`")
        by = await _actor(guild, discord.AuditLogAction.ban, user.id)
        if by:
            e.add_field(name="実行者", value=by)
        await ss.send_log(guild, e)

    @commands.Cog.listener()
    async def on_member_unban(self, guild: discord.Guild, user: discord.User):
        await ss.send_log(guild, _embed("🕊️ BAN解除", discord.Color.green(), f"{user.mention} `{user}`"))

    @commands.Cog.listener()
    async def on_member_update(self, before: discord.Member, after: discord.Member):
        guild = after.guild
        if before.nick != after.nick:
            e = _embed("🏷️ ニックネーム変更", discord.Color.blue(), after.mention)
            e.add_field(name="変更前", value=before.nick or "(なし)", inline=True)
            e.add_field(name="変更後", value=after.nick or "(なし)", inline=True)
            await ss.send_log(guild, e)

        added = [r for r in after.roles if r not in before.roles]
        removed = [r for r in before.roles if r not in after.roles]
        if added or removed:
            e = _embed("🎭 ロール変更", discord.Color.purple(), after.mention)
            if added:
                e.add_field(name="追加", value=" ".join(r.mention for r in added), inline=False)
            if removed:
                e.add_field(name="削除", value=" ".join(r.mention for r in removed), inline=False)
            await ss.send_log(guild, e)

        if before.timed_out_until != after.timed_out_until:
            if after.is_timed_out():
                e = _embed("🔇 タイムアウト", discord.Color.orange(), after.mention)
                e.add_field(name="解除", value=discord.utils.format_dt(after.timed_out_until, "R"))
            else:
                e = _embed("🔊 タイムアウト解除", discord.Color.green(), after.mention)
            await ss.send_log(guild, e)

    # ---- チャンネル・ロール ----

    @commands.Cog.listener()
    async def on_guild_channel_create(self, channel: discord.abc.GuildChannel):
        await ss.send_log(channel.guild, _embed("➕ チャンネル作成", discord.Color.green(), channel.mention))

    @commands.Cog.listener()
    async def on_guild_channel_delete(self, channel: discord.abc.GuildChannel):
        e = _embed("➖ チャンネル削除", discord.Color.red(), f"#{channel.name}")
        by = await _actor(channel.guild, discord.AuditLogAction.channel_delete, channel.id)
        if by:
            e.add_field(name="実行者", value=by)
        await ss.send_log(channel.guild, e)

    @commands.Cog.listener()
    async def on_guild_channel_update(self, before, after):
        if before.name != after.name:
            e = _embed("✏️ チャンネル名変更", discord.Color.blue(), after.mention)
            e.add_field(name="変更前", value=before.name, inline=True)
            e.add_field(name="変更後", value=after.name, inline=True)
            await ss.send_log(after.guild, e)

    @commands.Cog.listener()
    async def on_guild_role_create(self, role: discord.Role):
        await ss.send_log(role.guild, _embed("➕ ロール作成", discord.Color.green(), role.mention))

    @commands.Cog.listener()
    async def on_guild_role_delete(self, role: discord.Role):
        await ss.send_log(role.guild, _embed("➖ ロール削除", discord.Color.red(), f"@{role.name}"))


async def setup(bot):
    await bot.add_cog(AuditLog(bot))
