"""XからApexの最新情報を取ってきて投稿する。

- X_BEARER_TOKEN があれば X API v2 で公式アカウントの新しいポストを転載する
  (X APIは有料プランが必要。無料枠は読み取り回数がほぼ無いので注意)
- 無ければ Gemini の Google検索で毎日12時に「Apexの最新情報まとめ」を投稿する
- 無料でAPIキー不要のYouTube RSSで、Apex公式の新着動画を30分ごとに確認してすぐ転載する
  (Redditの公開RSSも試したが、2026年11月時点でキー無しでは404になり使えなかった)
- REDDIT_CLIENT_ID / REDDIT_CLIENT_SECRET があれば Reddit公式APIで、
  r/apexlegends の今日の人気投稿を毎日18時に上位3件紹介する
投稿先は APEX_NEWS_CHANNEL_ID (既存のEAニュースと同じチャンネル)。
"""
import asyncio
import datetime
import json
import logging
import os
import xml.etree.ElementTree as ET

import aiohttp
import discord
from discord.ext import commands, tasks
from google.genai import types

import server_settings as ss
from config import APEX_NEWS_CHANNEL_ID, JST, gemini_client, GEMINI_TEXT_MODEL

log = logging.getLogger(__name__)

X_BEARER_TOKEN = os.getenv("X_BEARER_TOKEN")
X_ACCOUNTS = [a.strip().lstrip("@") for a in os.getenv("APEX_X_ACCOUNTS", "PlayApex,ApexLegends_JP").split(",") if a.strip()]
X_POLL_MINUTES = int(os.getenv("APEX_X_POLL_MINUTES", "60"))
STATE_FILE = ss.DATA_DIR / "apex_x_state.json"
X_API = "https://api.x.com/2"

# Apex Legends 公式YouTube。カンマ区切りで他のチャンネルIDも足せる
YOUTUBE_CHANNELS = [c.strip() for c in os.getenv("APEX_YOUTUBE_CHANNELS", "UC0ZV6M2THA81QT9hrVWJG3A").split(",") if c.strip()]
YOUTUBE_POLL_MINUTES = int(os.getenv("APEX_YOUTUBE_POLL_MINUTES", "30"))
RSS_USER_AGENT = "python:apex-discord-feed:v1.0"
ATOM = {"a": "http://www.w3.org/2005/Atom", "yt": "http://www.youtube.com/xml/schemas/2015",
        "media": "http://search.yahoo.com/mrss/"}
SEEN_KEEP = 200

# Reddit公式API。reddit.com/prefs/apps で「script」アプリを作って得た値を入れる
REDDIT_CLIENT_ID = os.getenv("REDDIT_CLIENT_ID")
REDDIT_CLIENT_SECRET = os.getenv("REDDIT_CLIENT_SECRET")
REDDIT_SUBREDDIT = os.getenv("APEX_REDDIT_SUBREDDIT", "apexlegends")
REDDIT_TOP_COUNT = 3
MEDAL = ["🥇", "🥈", "🥉"]

DIGEST_PROMPT = """今日は{today}です。Google検索で、Apex Legendsの直近24時間({yesterday}〜{today})に出た最新情報だけを調べてください。
特に公式X(@PlayApex, @ApexLegends_JP)のポスト、パッチノート、イベント、コラボ、サーバー障害、ランクやメタの変化を優先してください。
日本語で、Discordに投稿する短い箇条書き(最大5個、各1〜2文、先頭に絵文字)にまとめてください。
古い情報や推測は書かないでください。直近24時間に目立った情報が無ければ「なし」とだけ答えてください。「以下は〜です」などの前置きや締めの文は書かず、箇条書きだけを出力してください。"""


def _load_state() -> dict:
    if STATE_FILE.exists():
        try:
            return json.loads(STATE_FILE.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            pass
    return {}


def _save_state(state: dict):
    STATE_FILE.write_text(json.dumps(state), encoding="utf-8")


async def fetch_feed(url: str) -> ET.Element | None:
    """Atomフィードを取ってくる。429なら指示どおり待って1回だけやり直す。"""
    headers = {"User-Agent": RSS_USER_AGENT}
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=20), headers=headers) as session:
        for attempt in range(2):
            async with session.get(url) as resp:
                if resp.status == 429 and attempt == 0:
                    wait = float(resp.headers.get("x-ratelimit-reset") or resp.headers.get("Retry-After") or 60)
                    await asyncio.sleep(min(wait, 120) + 1)
                    continue
                if resp.status != 200:
                    log.warning("RSSの取得に失敗しました %s -> %s", url, resp.status)
                    return None
                body = await resp.read()
            try:
                return ET.fromstring(body)
            except ET.ParseError:
                log.warning("RSSを解析できませんでした %s", url)
                return None
    return None


def parse_youtube(root: ET.Element) -> list[dict]:
    videos = []
    for entry in root.findall("a:entry", ATOM):
        vid = entry.findtext("yt:videoId", namespaces=ATOM)
        if not vid:
            continue
        videos.append({"id": vid, "title": entry.findtext("a:title", "", ATOM),
                       "author": entry.findtext("a:author/a:name", "", ATOM)})
    return videos


class RedditClient:
    """アプリ専用トークン (client_credentials) で読み取りだけするReddit APIクライアント。"""

    def __init__(self, client_id: str, client_secret: str):
        self.auth = aiohttp.BasicAuth(client_id, client_secret)
        self.token: str | None = None
        self.expires_at = 0.0

    async def _refresh(self, session: aiohttp.ClientSession):
        async with session.post("https://www.reddit.com/api/v1/access_token", auth=self.auth,
                                data={"grant_type": "client_credentials"}) as resp:
            if resp.status != 200:
                raise RuntimeError(f"Redditのトークン取得に失敗しました: {resp.status} {(await resp.text())[:200]}")
            data = await resp.json()
        self.token = data["access_token"]
        self.expires_at = asyncio.get_running_loop().time() + int(data.get("expires_in", 3600)) - 60

    async def top_today(self, subreddit: str, limit: int = 15) -> list[dict]:
        headers = {"User-Agent": RSS_USER_AGENT}
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=20), headers=headers) as session:
            for attempt in range(2):
                if not self.token or asyncio.get_running_loop().time() >= self.expires_at:
                    await self._refresh(session)
                async with session.get(f"https://oauth.reddit.com/r/{subreddit}/top",
                                       params={"t": "day", "limit": str(limit), "raw_json": "1"},
                                       headers={"Authorization": f"bearer {self.token}"}) as resp:
                    if resp.status == 401 and attempt == 0:
                        self.token = None  # トークン切れ。取り直して1回だけやり直す
                        continue
                    if resp.status != 200:
                        raise RuntimeError(f"Reddit APIエラー: {resp.status} {(await resp.text())[:200]}")
                    data = await resp.json()
                return parse_reddit_listing(data)
        return []


def parse_reddit_listing(data: dict) -> list[dict]:
    posts = []
    for child in data.get("data", {}).get("children", []):
        d = child.get("data", {})
        if not d.get("id") or d.get("stickied") or d.get("over_18"):
            continue
        posts.append({"id": d["id"], "title": d.get("title", ""), "score": d.get("score", 0),
                      "comments": d.get("num_comments", 0), "flair": d.get("link_flair_text") or "",
                      "url": "https://www.reddit.com" + d.get("permalink", "")})
    return posts


def _remember(state: dict, key: str, ids: list[str]):
    seen = state.get(key, [])
    seen = [i for i in seen if i not in ids] + ids
    state[key] = seen[-SEEN_KEEP:]


class ApexFeed(commands.Cog):
    def __init__(self, bot):
        self.bot = bot
        self.state = _load_state()  # {"users": {name: id}, "since": {name: tweet_id}}
        self.reddit = RedditClient(REDDIT_CLIENT_ID, REDDIT_CLIENT_SECRET) if REDDIT_CLIENT_ID and REDDIT_CLIENT_SECRET else None
        if not APEX_NEWS_CHANNEL_ID:
            return
        if YOUTUBE_CHANNELS:
            self.poll_youtube.change_interval(minutes=YOUTUBE_POLL_MINUTES)
            self.poll_youtube.start()
        if self.reddit:
            self.daily_reddit.start()
        if X_BEARER_TOKEN:
            self.poll_x.change_interval(minutes=X_POLL_MINUTES)
            self.poll_x.start()
        elif gemini_client:
            self.daily_digest.start()

    def cog_unload(self):
        self.poll_x.cancel()
        self.daily_digest.cancel()
        self.poll_youtube.cancel()
        self.daily_reddit.cancel()

    def _channel(self) -> discord.abc.Messageable | None:
        return self.bot.get_channel(APEX_NEWS_CHANNEL_ID)

    # ---- YouTube RSS ----

    async def fetch_new_videos(self) -> list[dict]:
        new: list[dict] = []
        for cid in YOUTUBE_CHANNELS:
            root = await fetch_feed(f"https://www.youtube.com/feeds/videos.xml?channel_id={cid}")
            if root is None:
                continue
            videos = parse_youtube(root)
            key = f"yt_seen:{cid}"
            first_run = key not in self.state
            seen = set(self.state.get(key, []))
            if not first_run:  # 初回は既存動画を大量に流さず、基準点だけ覚える
                new += [v for v in reversed(videos) if v["id"] not in seen]
            _remember(self.state, key, [v["id"] for v in reversed(videos)])
        _save_state(self.state)
        return new

    @tasks.loop(minutes=30)
    async def poll_youtube(self):
        channel = self._channel()
        if channel is None:
            return
        try:
            videos = await self.fetch_new_videos()
        except Exception:
            log.exception("YouTubeの取得に失敗しました")
            return
        for v in videos:
            # 動画リンクはDiscordがサムネイル付きで展開する
            await channel.send(f"🎬 **{v['author']}** の新着動画\nhttps://www.youtube.com/watch?v={v['id']}")

    @poll_youtube.before_loop
    async def before_poll_youtube(self):
        await self.bot.wait_until_ready()

    # ---- Reddit公式API ----

    async def build_reddit_embed(self) -> discord.Embed | None:
        posts = await self.reddit.top_today(REDDIT_SUBREDDIT)
        seen = set(self.state.get("reddit_seen", []))
        posts = [p for p in posts if p["id"] not in seen][:REDDIT_TOP_COUNT]
        if not posts:
            return None
        _remember(self.state, "reddit_seen", [p["id"] for p in posts])
        _save_state(self.state)
        lines = []
        for i, p in enumerate(posts):
            flair = f"`{p['flair'][:20]}` " if p["flair"] else ""
            lines.append(f"{MEDAL[i]} {flair}[{p['title'][:150]}]({p['url']})\n　⬆️ {p['score']:,}　💬 {p['comments']:,}")
        embed = discord.Embed(title=f"🔥 今日のr/{REDDIT_SUBREDDIT}人気投稿", description="\n\n".join(lines),
                              color=discord.Color.orange(), timestamp=discord.utils.utcnow())
        embed.set_footer(text="Redditの24時間の上位投稿 (英語)")
        return embed

    @tasks.loop(time=datetime.time(hour=18, minute=0, tzinfo=JST))
    async def daily_reddit(self):
        channel = self._channel()
        if channel is None:
            return
        try:
            embed = await self.build_reddit_embed()
        except Exception:
            log.exception("Redditの取得に失敗しました")
            return
        if embed:
            await channel.send(embed=embed)

    @daily_reddit.before_loop
    async def before_daily_reddit(self):
        await self.bot.wait_until_ready()

    @commands.command(name="reddit")
    async def reddit_cmd(self, ctx):
        """今日のRedditの人気投稿を今すぐ出す (紹介済みのものは除く)。"""
        if not self.reddit:
            await ctx.send("❌ REDDIT_CLIENT_ID と REDDIT_CLIENT_SECRET が設定されていないよ！")
            return
        async with ctx.typing():
            try:
                embed = await self.build_reddit_embed()
            except Exception as e:
                await ctx.send(f"❌ 取得に失敗したよ: {e}")
                return
        await ctx.send(embed=embed or discord.Embed(description="新しく紹介できる人気投稿は無かったよ"))

    # ---- X API ----

    async def _x_get(self, session: aiohttp.ClientSession, path: str, params: dict | None = None) -> dict | None:
        headers = {"Authorization": f"Bearer {X_BEARER_TOKEN}"}
        async with session.get(f"{X_API}{path}", headers=headers, params=params) as resp:
            if resp.status != 200:
                log.warning("X API %s -> %s %s", path, resp.status, (await resp.text())[:200])
                return None
            return await resp.json()

    async def fetch_new_posts(self) -> list[str]:
        users = self.state.setdefault("users", {})
        since = self.state.setdefault("since", {})
        urls: list[str] = []
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=20)) as session:
            for name in X_ACCOUNTS:
                if name not in users:
                    data = await self._x_get(session, f"/users/by/username/{name}")
                    if not data or "data" not in data:
                        continue
                    users[name] = data["data"]["id"]
                params = {"max_results": "5", "exclude": "retweets,replies"}
                first_run = name not in since
                if not first_run:
                    params["since_id"] = since[name]
                data = await self._x_get(session, f"/users/{users[name]}/tweets", params)
                if not data:
                    continue
                if data.get("meta", {}).get("newest_id"):
                    since[name] = data["meta"]["newest_id"]
                if first_run:
                    continue  # 初回は既存ポストを大量に流さず、基準点だけ覚える
                for tweet in reversed(data.get("data", [])):
                    urls.append(f"https://x.com/{name}/status/{tweet['id']}")
        _save_state(self.state)
        return urls

    @tasks.loop(minutes=60)
    async def poll_x(self):
        channel = self._channel()
        if channel is None:
            return
        try:
            urls = await self.fetch_new_posts()
        except Exception:
            log.exception("Xの取得に失敗しました")
            return
        for url in urls:
            # Discordがリンクを自動で展開する。fxtwitter経由にすると画像付きで見やすい
            await channel.send(f"📡 Apex公式の新着ポスト\n{url.replace('https://x.com', 'https://fxtwitter.com')}")

    @poll_x.before_loop
    async def before_poll_x(self):
        await self.bot.wait_until_ready()

    # ---- Gemini検索まとめ ----

    async def build_digest(self) -> discord.Embed | None:
        if not gemini_client:
            return None
        now = datetime.datetime.now(JST)
        resp = await gemini_client.aio.models.generate_content(
            model=GEMINI_TEXT_MODEL,
            contents=DIGEST_PROMPT.format(today=f"{now:%Y年%m月%d日}", yesterday=f"{now - datetime.timedelta(days=1):%m月%d日}"),
            config=types.GenerateContentConfig(tools=[types.Tool(google_search=types.GoogleSearch())]),
        )
        text = (resp.text or "").strip()
        if not text or text.strip("。 ") == "なし":
            return None
        embed = discord.Embed(title="📡 Apex最新情報まとめ", description=text[:3500],
                              color=discord.Color.dark_red(), timestamp=discord.utils.utcnow())
        sources = []
        meta = resp.candidates[0].grounding_metadata if resp.candidates else None
        for chunk in (meta.grounding_chunks or []) if meta else []:
            if chunk.web and chunk.web.uri and len(sources) < 5:
                sources.append(f"[{(chunk.web.title or '出典')[:40]}]({chunk.web.uri})")
        if sources:
            embed.add_field(name="出典", value="\n".join(sources), inline=False)
        embed.set_footer(text="※ AIがWeb検索でまとめた情報です。正確な内容は公式をご確認ください")
        return embed

    @tasks.loop(time=datetime.time(hour=12, minute=0, tzinfo=JST))
    async def daily_digest(self):
        channel = self._channel()
        if channel is None:
            return
        try:
            embed = await self.build_digest()
        except Exception:
            log.exception("Apex最新情報まとめの生成に失敗しました")
            return
        if embed:
            await channel.send(embed=embed)

    @daily_digest.before_loop
    async def before_daily_digest(self):
        await self.bot.wait_until_ready()

    @commands.command(name="apexnews")
    async def apexnews(self, ctx):
        """今すぐApexの最新情報まとめを出す。"""
        if not gemini_client:
            await ctx.send("❌ GEMINI_API_KEY が設定されていないよ！")
            return
        async with ctx.typing():
            try:
                embed = await self.build_digest()
            except Exception as e:
                await ctx.send(f"❌ 取得に失敗したよ: {e}")
                return
        await ctx.send(embed=embed or discord.Embed(description="直近24時間で目立ったApexの情報は無かったよ"))


async def setup(bot):
    await bot.add_cog(ApexFeed(bot))
