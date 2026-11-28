"""新規メンバー対応と、コミュニティを盛り上げる定期イベント。

- 参加時: 自動ロール付与、歓迎メッセージ、新しいアカウントや大量参加(レイド)の警戒
- 毎日21時: 今日のお題を投稿
- 毎週日曜21時: 週間おしゃべりランキングを発表してリセット
"""
import asyncio
import datetime
import json
import logging
import random
import time
from collections import Counter, defaultdict, deque

import discord
from discord.ext import commands, tasks

import server_settings as ss
from config import gemini_client, GEMINI_TEXT_MODEL, JST

log = logging.getLogger(__name__)

ACTIVITY_FILE = ss.DATA_DIR / "activity.json"
RAID_WINDOW_SECONDS = 60
RAID_JOIN_COUNT = 5

WELCOME_FALLBACK = [
    "{m} いらっしゃい！とりあえず自己紹介してくれたら嬉しいで",
    "{m} が来た！ようこそ〜、ゆっくりしてってな",
    "{m} 参加ありがとう！Apexやる人はいつでも募集かけてな",
]
TOPIC_FALLBACK = [
    "今まで一番キャリーされたと思う試合の話して",
    "Apexで一番使いたくないレジェンドとその理由は？",
    "最近ハマってる食べ物ある？",
    "宝くじで3億当たったら最初に何する？",
    "人生で一番やらかした失敗談を教えて",
    "今のメンバーでチーム組むなら誰と誰？理由もつけて",
    "最近見たおもろい動画貼って",
]
MEDALS = ["🥇", "🥈", "🥉", "4️⃣", "5️⃣"]


async def _gemini_text(prompt: str) -> str | None:
    if not gemini_client:
        return None
    try:
        resp = await gemini_client.aio.models.generate_content(model=GEMINI_TEXT_MODEL, contents=prompt)
        text = (resp.text or "").strip()
        return text or None
    except Exception:
        log.exception("Geminiでの文章生成に失敗しました")
        return None


class Community(commands.Cog):
    def __init__(self, bot):
        self.bot = bot
        self.joins: dict[int, deque] = defaultdict(deque)
        self.raid_alerted: dict[int, float] = {}
        self.activity: dict[str, Counter] = self._load_activity()
        self.activity_dirty = False
        self.save_activity.start()
        self.daily_event.start()

    def cog_unload(self):
        self.save_activity.cancel()
        self.daily_event.cancel()
        self._write_activity()

    # ---- 発言数の記録 ----

    def _load_activity(self) -> dict[str, Counter]:
        if ACTIVITY_FILE.exists():
            try:
                raw = json.loads(ACTIVITY_FILE.read_text(encoding="utf-8"))
                return {g: Counter(v) for g, v in raw.items()}
            except (OSError, ValueError):
                log.exception("activity.json を読めませんでした")
        return {}

    def _write_activity(self):
        ACTIVITY_FILE.write_text(json.dumps({g: dict(c) for g, c in self.activity.items()}), encoding="utf-8")
        self.activity_dirty = False

    @tasks.loop(minutes=10)
    async def save_activity(self):
        if self.activity_dirty:
            self._write_activity()

    @commands.Cog.listener()
    async def on_message(self, message: discord.Message):
        if message.author.bot or message.guild is None:
            return
        self.activity.setdefault(str(message.guild.id), Counter())[str(message.author.id)] += 1
        self.activity_dirty = True

    def ranking_embed(self, guild: discord.Guild, title: str) -> discord.Embed | None:
        counts = self.activity.get(str(guild.id))
        if not counts:
            return None
        lines = []
        for i, (uid, n) in enumerate(counts.most_common(5)):
            member = guild.get_member(int(uid))
            name = member.mention if member else f"(退出した人)"
            lines.append(f"{MEDALS[i]} {name} — {n}件")
        return discord.Embed(title=title, description="\n".join(lines), color=discord.Color.gold())

    # ---- 新規メンバー ----

    @commands.Cog.listener()
    async def on_member_join(self, member: discord.Member):
        guild = member.guild
        cfg = ss.get(guild.id)

        if await self._check_raid(guild):
            return  # レイド中は歓迎メッセージを出さない

        age_days = (discord.utils.utcnow() - member.created_at).days
        if not member.bot and age_days < cfg["new_account_days"]:
            e = discord.Embed(title="⚠️ 新しいアカウントが参加", color=discord.Color.orange(),
                              description=f"{member.mention} はアカウント作成から{age_days}日です。荒らしの捨て垢に注意してください。",
                              timestamp=discord.utils.utcnow())
            await ss.send_log(guild, e)

        role_id = cfg["auto_role_id"]
        if role_id and not member.bot:
            role = guild.get_role(role_id)
            if role:
                try:
                    await member.add_roles(role, reason="参加時の自動ロール")
                except discord.HTTPException:
                    log.warning("自動ロールを付けられませんでした (Botのロール順位を確認) role=%s", role_id)

        if member.bot:
            return
        channel = ss.welcome_channel(guild)
        if channel is None:
            return
        text = await _gemini_text(
            f"あなたはDiscordサーバー「{guild.name}」のノリの良い関西弁のBotです。"
            f"新しく参加した「{member.display_name}」さんへの歓迎メッセージを、絵文字を1〜2個使って2文以内で書いてください。"
            "名前の部分は必ず {m} と書いてください。前置きは不要です。"  # f文字列ではないので {m} はそのまま渡る
        )
        if not text or "{m}" not in text:
            text = random.choice(WELCOME_FALLBACK)
        try:
            await channel.send(text.replace("{m}", member.mention)[:1900],
                               allowed_mentions=discord.AllowedMentions(users=[member]))
        except discord.HTTPException:
            pass

    async def _check_raid(self, guild: discord.Guild) -> bool:
        now = time.monotonic()
        q = self.joins[guild.id]
        q.append(now)
        while q and now - q[0] > RAID_WINDOW_SECONDS:
            q.popleft()
        if len(q) < RAID_JOIN_COUNT:
            return False
        if now - self.raid_alerted.get(guild.id, 0) > 300:
            self.raid_alerted[guild.id] = now
            e = discord.Embed(title="🚨 大量参加を検知 (レイドの可能性)", color=discord.Color.red(),
                              description=f"{RAID_WINDOW_SECONDS}秒間に{len(q)}人が参加しました。"
                                          "必要なら招待リンクの停止やサーバーの認証レベル引き上げを検討してください。",
                              timestamp=discord.utils.utcnow())
            await ss.send_log(guild, e)
        return True

    # ---- 定期イベント ----

    async def make_topic(self, guild: discord.Guild) -> str:
        text = await _gemini_text(
            f"Discordサーバー「{guild.name}」はApex Legendsをよく遊ぶ仲良しグループです。"
            "みんなが思わず答えたくなる今日の雑談のお題を1つだけ、1文で出してください。"
            "ゲーム・食べ物・恋愛・もしも話・あるあるなどからランダムに。前置きや説明は不要です。"
        )
        return text or random.choice(TOPIC_FALLBACK)

    @tasks.loop(time=datetime.time(hour=21, minute=0, tzinfo=JST))
    async def daily_event(self):
        is_sunday = datetime.datetime.now(JST).weekday() == 6
        for guild in self.bot.guilds:
            channel = ss.event_channel(guild)
            if channel is None:
                continue
            try:
                if is_sunday:
                    embed = self.ranking_embed(guild, "🏆 今週のおしゃべりランキング")
                    if embed:
                        embed.set_footer(text="来週もいっぱい喋ってな！ランキングはリセットされます")
                        await channel.send(embed=embed)
                    self.activity.pop(str(guild.id), None)
                    self.activity_dirty = True
                topic = await self.make_topic(guild)
                await channel.send(embed=discord.Embed(title="💬 今日のお題", description=topic,
                                                       color=discord.Color.teal()))
            except discord.HTTPException:
                log.warning("定期イベントの投稿に失敗しました guild=%s", guild.id)
            await asyncio.sleep(1)
        if is_sunday:
            self._write_activity()

    @daily_event.before_loop
    async def before_daily_event(self):
        await self.bot.wait_until_ready()

    # ---- コマンド ----

    @commands.command()
    @commands.guild_only()
    async def topic(self, ctx):
        await ctx.send(embed=discord.Embed(title="💬 お題", description=await self.make_topic(ctx.guild),
                                           color=discord.Color.teal()))

    @commands.command()
    @commands.guild_only()
    async def ranking(self, ctx):
        embed = self.ranking_embed(ctx.guild, "📊 今週のおしゃべりランキング (途中経過)")
        await ctx.send(embed=embed or discord.Embed(description="まだ誰も喋ってないよ"))


async def setup(bot):
    await bot.add_cog(Community(bot))
