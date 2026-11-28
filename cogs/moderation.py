"""荒らし・スパム対策とAIによる発言監視。違反は段階的に自動処分する。

処分の段階 (24時間以内の違反回数で決まる):
  1回目: 削除 + 警告
  2回目: 削除 + タイムアウト10分
  3回目: 削除 + タイムアウト1時間
  4回目以降: 削除 + タイムアウト1日 + 管理者に要確認として通知
キック・BANは自動では行わない (管理者がAI操作か手動で行う)。
"""
import asyncio
import datetime
import json
import logging
import re
import time
from collections import defaultdict, deque

import discord
from discord.ext import commands
from google.genai import types

import server_settings as ss
from config import gemini_client, GEMINI_TEXT_MODEL

log = logging.getLogger(__name__)

SPAM_WINDOW_SECONDS = 6
SPAM_MAX_MESSAGES = 6
DUPLICATE_WINDOW_SECONDS = 30
DUPLICATE_MAX = 3
MAX_MENTIONS = 5
STRIKE_WINDOW_SECONDS = 24 * 3600
INVITE_RE = re.compile(r"(discord\.gg/|discord(?:app)?\.com/invite/)\S+", re.IGNORECASE)

# 段階ごとのタイムアウト時間 (None は警告のみ)
LADDER = [None, datetime.timedelta(minutes=10), datetime.timedelta(hours=1), datetime.timedelta(days=1)]

AI_MIN_CHARS = 4
AI_MAX_CHECKS_PER_MINUTE = 30  # 1サーバーあたり。超えた分は監視を見送ってAPI費用を抑える
AI_CONTEXT_MESSAGES = 5

AI_PROMPT = """あなたは日本語の身内Discordサーバーのモデレーターです。
メンバーは仲の良い友人同士で、下ネタ・軽い悪口・「だぼが」「ブス」などのいじり合いは日常的な冗談なので違反にしないでください。
次のような、本当に問題のある発言だけを違反と判定してください。
- 特定の人への執拗で深刻な誹謗中傷、自殺や自傷の強要
- 殺害予告・暴力の脅迫
- 人種・出身・障害・性的指向などへの差別的な攻撃
- 住所・電話番号・本名などの個人情報の晒し
- 未成年に関わる性的な内容
- 詐欺・フィッシング・アカウント乗っ取りの誘導、怪しい無料配布リンク

判定する発言の前に、同じチャンネルの直前の会話を文脈として付けます。判定するのは「対象の発言」だけです。
severity は 1=軽度(注意で十分) 2=中度 3=重大(脅迫・個人情報・未成年・詐欺) で付けてください。
reason は処分されたメンバーに見せる短い日本語の理由です。"""

AI_SCHEMA = {
    "type": "object",
    "properties": {
        "violation": {"type": "boolean"},
        "category": {"type": "string"},
        "severity": {"type": "integer", "minimum": 1, "maximum": 3},
        "reason": {"type": "string"},
    },
    "required": ["violation", "category", "severity", "reason"],
}


class Moderation(commands.Cog):
    def __init__(self, bot):
        self.bot = bot
        self.recent: dict[tuple[int, int], deque] = defaultdict(deque)   # (guild,user) -> (time, content, message)
        self.strikes: dict[tuple[int, int], list[float]] = defaultdict(list)
        self.ai_calls: dict[int, deque] = defaultdict(deque)
        self.ai_sem = asyncio.Semaphore(3)

    # ---- 違反回数 ----

    def strike_count(self, guild_id: int, user_id: int) -> int:
        now = time.time()
        hits = [t for t in self.strikes[(guild_id, user_id)] if now - t < STRIKE_WINDOW_SECONDS]
        self.strikes[(guild_id, user_id)] = hits
        return len(hits)

    def add_strikes(self, guild_id: int, user_id: int, n: int) -> int:
        now = time.time()
        self.strikes[(guild_id, user_id)].extend([now] * n)
        return self.strike_count(guild_id, user_id)

    def pardon(self, guild_id: int, user_id: int):
        self.strikes.pop((guild_id, user_id), None)

    # ---- 処分 ----

    async def punish(self, message: discord.Message, kind: str, reason: str,
                     severity: int = 1, extra_messages: list[discord.Message] | None = None):
        member = message.author
        guild = message.guild
        # 重大な違反は一気に3段階目 (1時間) まで進める
        count = self.add_strikes(guild.id, member.id, 3 if severity >= 3 else 1)
        step = min(count, len(LADDER)) - 1
        timeout = LADDER[step]

        to_delete = [message] + (extra_messages or [])
        deleted = 0
        for m in to_delete:
            ss.mark_bot_deleted(m.id)
            try:
                await m.delete()
                deleted += 1
            except discord.NotFound:
                deleted += 1
            except discord.HTTPException:
                pass

        timed_out = False
        if timeout and isinstance(member, discord.Member):
            try:
                await member.timeout(timeout, reason=f"[自動] {kind}: {reason}")
                timed_out = True
            except discord.HTTPException:
                log.warning("タイムアウトできませんでした (権限かロール順位を確認) user=%s", member.id)

        if timed_out:
            notice = f"⚠️ {member.mention} {reason}\n違反{count}回目のため **{_fmt_td(timeout)}** のタイムアウトです。"
        else:
            notice = f"⚠️ {member.mention} {reason}\n（24時間以内の違反{count}回目。繰り返すとタイムアウトになります）"
        try:
            await message.channel.send(notice, delete_after=20,
                                       allowed_mentions=discord.AllowedMentions(users=[member]))
        except discord.HTTPException:
            pass

        needs_review = count >= len(LADDER) or severity >= 3
        embed = discord.Embed(
            title=("🚨 要確認: " if needs_review else "🛡️ 自動処分: ") + kind,
            color=discord.Color.red() if needs_review else discord.Color.orange(),
            timestamp=discord.utils.utcnow(),
        )
        embed.add_field(name="メンバー", value=f"{member.mention} (`{member.id}`)", inline=True)
        embed.add_field(name="チャンネル", value=message.channel.mention, inline=True)
        embed.add_field(name="違反回数(24h)", value=str(count), inline=True)
        embed.add_field(name="理由", value=reason[:1000], inline=False)
        embed.add_field(name="発言", value=(message.content or "(本文なし)")[:1000], inline=False)
        action = f"削除{deleted}件"
        action += f" / タイムアウト{_fmt_td(timeout)}" if timed_out else (" / タイムアウト失敗(権限不足)" if timeout else " / 警告")
        embed.add_field(name="対応", value=action, inline=False)
        if needs_review:
            embed.set_footer(text="キックやBANが必要かどうか管理者が判断してください")
        await ss.send_log(guild, embed)

    # ---- ルールベースの検知 ----

    def _check_rules(self, message: discord.Message, cfg: dict):
        """(種類, 理由, 一緒に消すメッセージ) を返す。違反なしなら None。"""
        content = message.content
        lowered = content.lower()

        for word in cfg["ng_words"]:
            if word and word.lower() in lowered:
                return "NGワード", "NGワードが含まれていたので削除しました。", []

        if INVITE_RE.search(content):
            return "招待リンク", "他サーバーの招待リンクの投稿は禁止です。", []

        mentioned = {u.id for u in message.mentions if not u.bot}
        if len(mentioned) >= MAX_MENTIONS:
            return "大量メンション", f"一度に{len(mentioned)}人へのメンションは荒らしとみなします。", []

        key = (message.guild.id, message.author.id)
        now = time.monotonic()
        q = self.recent[key]
        q.append((now, content, message))
        while q and now - q[0][0] > DUPLICATE_WINDOW_SECONDS:
            q.popleft()

        burst = [m for t, _, m in q if now - t <= SPAM_WINDOW_SECONDS]
        if len(burst) >= SPAM_MAX_MESSAGES:
            q.clear()
            return "連投", "短時間の連投はやめてください。", [m for m in burst if m.id != message.id]

        if content.strip():
            same = [m for _, c, m in q if c == content]
            if len(same) >= DUPLICATE_MAX:
                q.clear()
                return "同じ内容の連投", "同じ内容を何度も送るのはやめてください。", [m for m in same if m.id != message.id]
        return None

    # ---- AI監視 ----

    def _ai_budget_ok(self, guild_id: int) -> bool:
        now = time.monotonic()
        q = self.ai_calls[guild_id]
        while q and now - q[0] > 60:
            q.popleft()
        if len(q) >= AI_MAX_CHECKS_PER_MINUTE:
            return False
        q.append(now)
        return True

    def _context(self, message: discord.Message) -> str:
        msgs = [m for m in self.bot.cached_messages
                if m.channel.id == message.channel.id and m.id < message.id and m.content]
        lines = [f"{m.author.display_name}: {m.content[:200]}" for m in msgs[-AI_CONTEXT_MESSAGES:]]
        return "\n".join(lines) or "(なし)"

    async def ai_judge(self, message: discord.Message) -> dict | None:
        if not gemini_client:
            return None
        prompt = (f"{AI_PROMPT}\n\n【直前の会話】\n{self._context(message)}\n\n"
                  f"【対象の発言】\n{message.author.display_name}: {message.content[:1500]}")
        async with self.ai_sem:
            try:
                resp = await gemini_client.aio.models.generate_content(
                    model=GEMINI_TEXT_MODEL,
                    contents=prompt,
                    config=types.GenerateContentConfig(
                        response_mime_type="application/json",
                        response_json_schema=AI_SCHEMA,
                        temperature=0,
                    ),
                )
                return json.loads(resp.text)
            except Exception:
                log.exception("AI発言監視に失敗しました")
                return None

    async def _ai_check(self, message: discord.Message):
        result = await self.ai_judge(message)
        if not result or not result.get("violation"):
            return
        severity = int(result.get("severity") or 1)
        reason = result.get("reason") or "サーバーのルールに反する発言です。"
        if severity <= 1:
            # 軽度は削除せず、ログに残すだけ
            embed = discord.Embed(title="👀 AI監視: 軽度の注意", color=discord.Color.light_grey(),
                                  timestamp=discord.utils.utcnow(),
                                  description=f"[発言へ移動]({message.jump_url})")
            embed.add_field(name="メンバー", value=message.author.mention, inline=True)
            embed.add_field(name="分類", value=result.get("category", "-"), inline=True)
            embed.add_field(name="理由", value=reason[:1000], inline=False)
            embed.add_field(name="発言", value=message.content[:1000], inline=False)
            await ss.send_log(message.guild, embed)
            return
        await self.punish(message, f"AI監視 ({result.get('category', '不適切な発言')})", reason, severity)

    # ---- イベント ----

    @commands.Cog.listener()
    async def on_message(self, message: discord.Message):
        if message.author.bot or message.guild is None or ss.is_staff(message.author):
            return
        cfg = ss.get(message.guild.id)
        if message.channel.id in cfg["exempt_channel_ids"]:
            return
        if cfg["automod"]:
            hit = self._check_rules(message, cfg)
            if hit:
                kind, reason, extra = hit
                await self.punish(message, kind, reason, extra_messages=extra)
                return
        if (cfg["ai_mod"] and len(message.content.strip()) >= AI_MIN_CHARS
                and self._ai_budget_ok(message.guild.id)):
            asyncio.create_task(self._ai_check(message))

    # ---- 管理者コマンド ----

    @commands.group(name="mod", invoke_without_command=True)
    @commands.guild_only()
    @commands.has_guild_permissions(manage_guild=True)
    async def mod(self, ctx):
        cfg = ss.get(ctx.guild.id)
        embed = discord.Embed(title="🛡️ サーバー管理設定", color=discord.Color.blurple())
        for key, kind in ss.EDITABLE.items():
            value = cfg[key]
            if value and kind == "channel":
                value = f"<#{value}>"
            elif value and kind == "role":
                value = f"<@&{value}>"
            embed.add_field(name=key, value=str(value) if value is not None else "未設定", inline=True)
        embed.add_field(name="ng_words", value=", ".join(cfg["ng_words"]) or "なし", inline=False)
        embed.add_field(name="exempt_channel_ids",
                        value=" ".join(f"<#{c}>" for c in cfg["exempt_channel_ids"]) or "なし", inline=False)
        embed.set_footer(text="!mod set <項目> <値> / !mod ng add|remove <語> / !mod exempt #ch / "
                              "!mod strikes @人 / !mod pardon @人")
        await ctx.send(embed=embed)

    @mod.command(name="set")
    async def mod_set(self, ctx, key: str, *, value: str):
        try:
            parsed = parse_setting(ctx.guild, key, value)
        except ValueError as e:
            await ctx.send(f"❌ {e}")
            return
        ss.set_value(ctx.guild.id, key, parsed)
        await ctx.send(f"✅ `{key}` を `{value}` にしたよ")

    @mod.command(name="ng")
    async def mod_ng(self, ctx, action: str, *, word: str = ""):
        if action == "list":
            await ctx.send("NGワード: " + (", ".join(ss.get(ctx.guild.id)["ng_words"]) or "なし"))
        elif action == "add" and word:
            ok = ss.add_ng_word(ctx.guild.id, word)
            await ctx.send("✅ 追加したよ" if ok else "もう登録されてるよ")
        elif action == "remove" and word:
            ok = ss.remove_ng_word(ctx.guild.id, word)
            await ctx.send("✅ 消したよ" if ok else "その語は登録されてないよ")
        else:
            await ctx.send("使い方: `!mod ng add <語>` / `!mod ng remove <語>` / `!mod ng list`")

    @mod.command(name="exempt")
    async def mod_exempt(self, ctx, channel: discord.TextChannel):
        ids = ss.get(ctx.guild.id)["exempt_channel_ids"]
        if channel.id in ids:
            ids = [c for c in ids if c != channel.id]
            msg = f"✅ {channel.mention} の自動対策を再開したよ"
        else:
            ids = ids + [channel.id]
            msg = f"✅ {channel.mention} は自動対策の対象外にしたよ"
        ss.set_value(ctx.guild.id, "exempt_channel_ids", ids)
        await ctx.send(msg)

    @mod.command(name="strikes")
    async def mod_strikes(self, ctx, member: discord.Member):
        await ctx.send(f"{member.display_name} の24時間以内の違反: {self.strike_count(ctx.guild.id, member.id)}回")

    @mod.command(name="pardon")
    async def mod_pardon(self, ctx, member: discord.Member):
        self.pardon(ctx.guild.id, member.id)
        if member.is_timed_out():
            try:
                await member.timeout(None, reason=f"{ctx.author} が恩赦")
            except discord.HTTPException:
                pass
        await ctx.send(f"✅ {member.display_name} の違反回数をリセットしたよ")

    async def cog_command_error(self, ctx, error):
        if isinstance(error, (commands.MissingPermissions, commands.CheckFailure)):
            await ctx.send("❌ サーバー管理の権限がある人だけ使えるよ")
        elif isinstance(error, (commands.BadArgument, commands.MissingRequiredArgument)):
            await ctx.send(f"❌ {error}")
        else:
            raise error


def parse_setting(guild: discord.Guild, key: str, value):
    """設定値の文字列(またはAIからの値)を保存用の値に変換する。"""
    kind = ss.EDITABLE.get(key)
    if kind is None:
        raise ValueError(f"変更できる項目は {', '.join(ss.EDITABLE)} だよ")
    text = str(value).strip()
    if text.lower() in ("none", "null", "off_channel", "なし", "解除", ""):
        if kind in ("channel", "role"):
            return None
    if kind == "bool":
        if text.lower() in ("on", "true", "1", "yes", "有効", "オン"):
            return True
        if text.lower() in ("off", "false", "0", "no", "無効", "オフ"):
            return False
        raise ValueError("on か off で指定してね")
    if kind == "int":
        try:
            return int(text)
        except ValueError:
            raise ValueError("数字で指定してね") from None
    digits = re.sub(r"\D", "", text)
    if not digits:
        raise ValueError("チャンネルかロールをメンションかIDで指定してね")
    obj_id = int(digits)
    if kind == "channel" and not isinstance(guild.get_channel(obj_id), discord.TextChannel):
        raise ValueError("そのテキストチャンネルが見つからないよ")
    if kind == "role" and guild.get_role(obj_id) is None:
        raise ValueError("そのロールが見つからないよ")
    return obj_id


def _fmt_td(td: datetime.timedelta | None) -> str:
    if td is None:
        return "なし"
    secs = int(td.total_seconds())
    if secs >= 86400:
        return f"{secs // 86400}日"
    if secs >= 3600:
        return f"{secs // 3600}時間"
    return f"{secs // 60}分"


async def setup(bot):
    await bot.add_cog(Moderation(bot))
