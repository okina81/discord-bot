"""サーバーごとの管理設定と、管理系Cogで共有する小物。

設定は DATA_DIR/server_settings.json に保存する。Railway等の再デプロイで消える環境では
DATA_DIR に永続ボリュームのパスを指定する。
"""
import copy
import json
import logging
import os
from pathlib import Path

import discord

log = logging.getLogger(__name__)

DATA_DIR = Path(os.getenv("DATA_DIR", Path(__file__).parent / "data"))
DATA_DIR.mkdir(parents=True, exist_ok=True)
SETTINGS_FILE = DATA_DIR / "server_settings.json"

DEFAULTS = {
    "log_channel_id": None,       # 監査ログ・処分ログの送信先
    "welcome_channel_id": None,   # 参加時の歓迎メッセージ (未設定ならシステムチャンネル)
    "event_channel_id": None,     # 毎日のお題・週間ランキング (未設定なら歓迎チャンネル)
    "auto_role_id": None,         # 参加時に自動で付けるロール
    "automod": True,              # 連投・大量メンション・招待リンク・NGワードの自動対策
    "ai_mod": True,               # Geminiによる発言監視
    "ng_words": [],
    "new_account_days": 7,        # これより新しいアカウントの参加を警戒する
    "exempt_channel_ids": [],     # 自動対策をしないチャンネル
}

# 設定コマンド・AI操作から変更できるキーと型
EDITABLE = {
    "log_channel_id": "channel",
    "welcome_channel_id": "channel",
    "event_channel_id": "channel",
    "auto_role_id": "role",
    "automod": "bool",
    "ai_mod": "bool",
    "new_account_days": "int",
}

_cache: dict[str, dict] = {}


def _load():
    global _cache
    if SETTINGS_FILE.exists():
        try:
            _cache = json.loads(SETTINGS_FILE.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            log.exception("server_settings.json を読めなかったので初期値で起動します")
            _cache = {}


def _save():
    tmp = SETTINGS_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(_cache, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(SETTINGS_FILE)


def get(guild_id: int) -> dict:
    stored = _cache.get(str(guild_id), {})
    merged = copy.deepcopy(DEFAULTS)
    merged.update(stored)
    return merged


def set_value(guild_id: int, key: str, value):
    _cache.setdefault(str(guild_id), {})[key] = value
    _save()


def add_ng_word(guild_id: int, word: str) -> bool:
    words = get(guild_id)["ng_words"]
    if word in words:
        return False
    set_value(guild_id, "ng_words", words + [word])
    return True


def remove_ng_word(guild_id: int, word: str) -> bool:
    words = get(guild_id)["ng_words"]
    if word not in words:
        return False
    set_value(guild_id, "ng_words", [w for w in words if w != word])
    return True


_load()


# ---- 共有ヘルパー ----

def is_staff(member: discord.abc.User) -> bool:
    """モデレーション対象外にする人 (管理者・メッセージ管理権限持ち)。"""
    if not isinstance(member, discord.Member):
        return False
    perms = member.guild_permissions
    return perms.administrator or perms.manage_guild or perms.manage_messages


def is_admin(member: discord.abc.User) -> bool:
    """AIにサーバー操作を指示できる人。"""
    if not isinstance(member, discord.Member):
        return False
    perms = member.guild_permissions
    return perms.administrator or perms.manage_guild


def is_admin_instruction(message: discord.Message, bot_user) -> bool:
    """管理者がBotにメンションして指示を出しているか (メンション以外に本文があるか)。"""
    if bot_user is None or bot_user not in message.mentions or not is_admin(message.author):
        return False
    text = message.content.replace(f"<@{bot_user.id}>", "").replace(f"<@!{bot_user.id}>", "")
    return bool(text.strip())


def log_channel(guild: discord.Guild) -> discord.TextChannel | None:
    cid = get(guild.id)["log_channel_id"]
    ch = guild.get_channel(cid) if cid else None
    return ch if isinstance(ch, discord.TextChannel) else None


async def send_log(guild: discord.Guild, embed: discord.Embed):
    ch = log_channel(guild)
    if ch is None:
        return
    try:
        await ch.send(embed=embed, allowed_mentions=discord.AllowedMentions.none())
    except discord.HTTPException:
        log.warning("ログチャンネルへの送信に失敗しました guild=%s", guild.id)


def welcome_channel(guild: discord.Guild) -> discord.TextChannel | None:
    cid = get(guild.id)["welcome_channel_id"]
    ch = guild.get_channel(cid) if cid else None
    if isinstance(ch, discord.TextChannel):
        return ch
    return guild.system_channel


def event_channel(guild: discord.Guild) -> discord.TextChannel | None:
    cid = get(guild.id)["event_channel_id"]
    ch = guild.get_channel(cid) if cid else None
    if isinstance(ch, discord.TextChannel):
        return ch
    return welcome_channel(guild)


# Botが処分で消したメッセージ。監査ログで「削除」を二重に記録しないために使う
bot_deleted_ids: set[int] = set()


def mark_bot_deleted(message_id: int):
    bot_deleted_ids.add(message_id)
    if len(bot_deleted_ids) > 5000:
        bot_deleted_ids.clear()
