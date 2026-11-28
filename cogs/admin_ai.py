"""管理者がBotにメンションして日本語で指示すると、Geminiの関数呼び出しでサーバーを操作する。

例: 「@Bot 雑談用のテキストチャンネル作って」「@Bot たなかを10分タイムアウトして」
キック・BAN・チャンネル削除・メッセージ一括削除は、指示した本人がボタンで確定するまで実行しない。
指示した人より上のロールの人には操作できない (サーバーオーナーは除く)。
"""
import datetime
import logging
import re
import time

import discord
from discord.ext import commands
from google.genai import types

import server_settings as ss
from cogs.moderation import parse_setting
from config import gemini_client, GEMINI_ADMIN_MODEL

log = logging.getLogger(__name__)

MAX_STEPS = 8
HISTORY_TURNS = 6
HISTORY_TTL_SECONDS = 600
CONFIRM_TIMEOUT_SECONDS = 120
DANGEROUS = {"delete_channel", "kick_member", "ban_member", "purge_messages"}

SYSTEM_PROMPT = """あなたはDiscordサーバー「{guild}」の管理を任されたBotです。管理者の日本語の指示を、用意された関数でサーバー操作に変えてください。
- サーバー操作は必ず関数を呼んで行ってください。関数を呼ばずに「やった」「しといた」と報告するのは厳禁です。過去の会話で操作していても、新しい指示では毎回関数を呼んでください。
- チャンネルとロールのIDは下の一覧から選んでください。メンバーのIDは find_member で調べてください。IDを推測で作ってはいけません。管理者にIDを聞かずに自分で調べてください。
- 対象が複数考えられて特定できないときは、操作せずに候補を挙げて聞き返してください。
- キック・BAN・チャンネル削除・メッセージ一括削除は、関数を呼ぶと管理者の確認待ちになります。
- 操作が終わったら、何をしたかを関西弁で短く報告してください。サーバー管理と関係ない雑談には普通に短く返事してください。
指示した管理者: {author}
指示が送られたチャンネル: {here} (「このチャンネル」「ここ」はこのチャンネルのこと)

【チャンネル一覧】(ID: 種類 名前 / カテゴリ)
{channels}

【ロール一覧】(ID: 名前。上ほど強い)
{roles}"""


def _server_overview(guild: discord.Guild) -> tuple[str, str]:
    channels = "\n".join(
        f"{c.id}: {c.type} {c.name}" + (f" / {c.category.name}" if c.category else "")
        for c in guild.channels[:150])
    roles = "\n".join(f"{r.id}: {r.name}" for r in reversed(guild.roles) if not r.is_default())
    return channels or "(なし)", roles or "(なし)"


def _fn(name: str, description: str, props: dict | None = None, required: list[str] | None = None):
    return types.FunctionDeclaration(
        name=name, description=description,
        parameters_json_schema={"type": "object", "properties": props or {}, "required": required or []},
    )


ID = {"type": "string", "description": "数字のID"}
FUNCTIONS = [
    _fn("get_server_info", "サーバーのチャンネル一覧(ID・種類・カテゴリ)、ロール一覧(ID)、人数、現在の管理設定を取得する"),
    _fn("find_member", "名前やニックネームの一部からメンバーを探してIDを得る",
        {"query": {"type": "string"}}, ["query"]),
    _fn("create_text_channel", "テキストチャンネルを作る",
        {"name": {"type": "string"}, "category_id": ID, "topic": {"type": "string"}}, ["name"]),
    _fn("create_voice_channel", "ボイスチャンネルを作る",
        {"name": {"type": "string"}, "category_id": ID}, ["name"]),
    _fn("create_category", "カテゴリを作る", {"name": {"type": "string"}}, ["name"]),
    _fn("rename_channel", "チャンネル名を変える", {"channel_id": ID, "name": {"type": "string"}}, ["channel_id", "name"]),
    _fn("set_channel_topic", "テキストチャンネルのトピックを変える",
        {"channel_id": ID, "topic": {"type": "string"}}, ["channel_id", "topic"]),
    _fn("set_slowmode", "テキストチャンネルの低速モード秒数を設定する(0で解除)",
        {"channel_id": ID, "seconds": {"type": "integer"}}, ["channel_id", "seconds"]),
    _fn("delete_channel", "チャンネルを削除する(要確認)", {"channel_id": ID}, ["channel_id"]),
    _fn("send_message", "指定チャンネルにBotとしてメッセージを送る",
        {"channel_id": ID, "content": {"type": "string"}}, ["channel_id", "content"]),
    _fn("purge_messages", "チャンネルの最近のメッセージをまとめて削除する(要確認)。member_idを指定するとその人の発言だけ",
        {"channel_id": ID, "count": {"type": "integer", "description": "調べる件数(最大200)"}, "member_id": ID},
        ["channel_id", "count"]),
    _fn("timeout_member", "メンバーをタイムアウトする",
        {"member_id": ID, "minutes": {"type": "integer", "description": "1〜40320"}, "reason": {"type": "string"}},
        ["member_id", "minutes"]),
    _fn("remove_timeout", "タイムアウトを解除し、自動処分の違反回数もリセットする", {"member_id": ID}, ["member_id"]),
    _fn("kick_member", "メンバーをキックする(要確認)", {"member_id": ID, "reason": {"type": "string"}}, ["member_id"]),
    _fn("ban_member", "メンバーをBANする(要確認)",
        {"member_id": ID, "reason": {"type": "string"},
         "delete_message_days": {"type": "integer", "description": "0〜7。過去何日分の発言を消すか"}},
        ["member_id"]),
    _fn("add_role", "メンバーにロールを付ける", {"member_id": ID, "role_id": ID}, ["member_id", "role_id"]),
    _fn("remove_role", "メンバーからロールを外す", {"member_id": ID, "role_id": ID}, ["member_id", "role_id"]),
    _fn("create_role", "ロールを作る",
        {"name": {"type": "string"}, "color": {"type": "string", "description": "#RRGGBB"}}, ["name"]),
    _fn("change_nickname", "メンバーのニックネームを変える(空文字で解除)",
        {"member_id": ID, "nickname": {"type": "string"}}, ["member_id", "nickname"]),
    _fn("update_setting", "Botの管理設定を変える。key: " + ", ".join(ss.EDITABLE)
        + "。チャンネル/ロールはID、ON/OFFは on/off、解除は none",
        {"key": {"type": "string"}, "value": {"type": "string"}}, ["key", "value"]),
    _fn("edit_ng_words", "NGワードを追加・削除する",
        {"action": {"type": "string", "enum": ["add", "remove"]}, "word": {"type": "string"}}, ["action", "word"]),
]
TOOLS = [types.Tool(function_declarations=FUNCTIONS)]


class ActionError(Exception):
    pass


def _int(v) -> int:
    digits = re.sub(r"\D", "", str(v))
    if not digits:
        raise ActionError(f"IDが不正です: {v}")
    return int(digits)


class ConfirmView(discord.ui.View):
    def __init__(self, cog: "AdminAI", author: discord.Member, actions: list[tuple[str, dict, str]]):
        super().__init__(timeout=CONFIRM_TIMEOUT_SECONDS)
        self.cog = cog
        self.author = author
        self.actions = actions
        self.message: discord.Message | None = None

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.author.id:
            await interaction.response.send_message("指示した本人だけが確定できるよ", ephemeral=True)
            return False
        return True

    @discord.ui.button(label="実行する", style=discord.ButtonStyle.danger)
    async def confirm(self, interaction: discord.Interaction, button: discord.ui.Button):
        self.stop()
        await interaction.response.edit_message(content="⏳ 実行中...", view=None)
        results = []
        for name, args, summary in self.actions:
            try:
                await self.cog.execute(self.author, name, args, confirmed=True)
                results.append(f"✅ {summary}")
            except ActionError as e:
                results.append(f"❌ {summary}: {e}")
            except discord.HTTPException as e:
                results.append(f"❌ {summary}: Discordに拒否されました ({e.text or e.status})")
        await interaction.edit_original_response(content="\n".join(results))

    @discord.ui.button(label="やめる", style=discord.ButtonStyle.secondary)
    async def cancel(self, interaction: discord.Interaction, button: discord.ui.Button):
        self.stop()
        await interaction.response.edit_message(content="🙅 キャンセルしたよ", view=None)

    async def on_timeout(self):
        if self.message:
            try:
                await self.message.edit(content="⌛ 時間切れなのでキャンセルしたよ", view=None)
            except discord.HTTPException:
                pass


class AdminAI(commands.Cog):
    def __init__(self, bot):
        self.bot = bot
        self.history: dict[tuple[int, int], tuple[float, list[types.Content]]] = {}

    # ---- 権限チェック付きの取得 ----

    def _member(self, author: discord.Member, member_id, *, act: bool = True) -> discord.Member:
        guild = author.guild
        member = guild.get_member(_int(member_id))
        if member is None:
            raise ActionError("そのメンバーが見つかりません")
        if act:
            if member.id == guild.owner_id:
                raise ActionError("サーバーオーナーは操作できません")
            if member.id == self.bot.user.id:
                raise ActionError("Bot自身は操作できません")
            if author.id != guild.owner_id and member.top_role >= author.top_role:
                raise ActionError("指示した人と同じか上のロールの人は操作できません")
            if member.top_role >= guild.me.top_role:
                raise ActionError("Botのロールより上の人は操作できません (Botのロールを上げてください)")
        return member

    def _channel(self, guild: discord.Guild, channel_id) -> discord.abc.GuildChannel:
        ch = guild.get_channel(_int(channel_id))
        if ch is None:
            raise ActionError("そのチャンネルが見つかりません")
        return ch

    def _text_channel(self, guild: discord.Guild, channel_id) -> discord.TextChannel:
        ch = self._channel(guild, channel_id)
        if not isinstance(ch, discord.TextChannel):
            raise ActionError("テキストチャンネルではありません")
        return ch

    def _role(self, author: discord.Member, role_id) -> discord.Role:
        guild = author.guild
        role = guild.get_role(_int(role_id))
        if role is None:
            raise ActionError("そのロールが見つかりません")
        if role.is_default() or role.managed:
            raise ActionError("そのロールは付け外しできません")
        if author.id != guild.owner_id and role >= author.top_role:
            raise ActionError("指示した人と同じか上のロールは扱えません")
        if role >= guild.me.top_role:
            raise ActionError("Botのロールより上のロールは扱えません")
        return role

    def _category(self, guild: discord.Guild, category_id):
        if not category_id:
            return None
        ch = self._channel(guild, category_id)
        if not isinstance(ch, discord.CategoryChannel):
            raise ActionError("カテゴリではありません")
        return ch

    def describe(self, guild: discord.Guild, name: str, args: dict) -> str:
        """確認ボタンに出す説明。"""
        def mem(key):
            m = guild.get_member(_int(args.get(key, 0)) if args.get(key) else 0)
            return m.display_name if m else str(args.get(key))

        def ch(key):
            c = guild.get_channel(_int(args.get(key, 0)) if args.get(key) else 0)
            return f"#{c.name}" if c else str(args.get(key))

        if name == "delete_channel":
            return f"チャンネル {ch('channel_id')} を削除"
        if name == "kick_member":
            return f"{mem('member_id')} をキック"
        if name == "ban_member":
            return f"{mem('member_id')} をBAN"
        if name == "purge_messages":
            who = f"の {mem('member_id')} の発言" if args.get("member_id") else ""
            return f"{ch('channel_id')}{who}を直近{args.get('count')}件から削除"
        return name

    # ---- 実行 ----

    async def execute(self, author: discord.Member, name: str, args: dict, confirmed: bool = False):
        guild = author.guild
        reason = f"{author} の指示 (AI操作)"
        if name in DANGEROUS and not confirmed:
            raise ActionError("確認が必要な操作です")

        if name == "get_server_info":
            cfg = ss.get(guild.id)
            channels = [{"id": str(c.id), "name": c.name, "type": str(c.type),
                         "category": c.category.name if c.category else None} for c in guild.channels]
            roles = [{"id": str(r.id), "name": r.name} for r in reversed(guild.roles) if not r.is_default()]
            return {"name": guild.name, "member_count": guild.member_count, "channels": channels[:150],
                    "roles": roles[:100], "settings": {k: (str(v) if v is not None else None) for k, v in cfg.items()}}

        if name == "find_member":
            q = str(args.get("query", "")).lower()
            hits = [m for m in guild.members
                    if q in m.display_name.lower() or q in m.name.lower() or (m.global_name and q in m.global_name.lower())]
            return {"members": [{"id": str(m.id), "display_name": m.display_name, "username": m.name,
                                 "bot": m.bot, "top_role": m.top_role.name} for m in hits[:15]]}

        if name == "create_text_channel":
            ch = await guild.create_text_channel(str(args["name"]), category=self._category(guild, args.get("category_id")),
                                                 topic=args.get("topic") or None, reason=reason)
            return {"created": ch.mention, "id": str(ch.id)}
        if name == "create_voice_channel":
            ch = await guild.create_voice_channel(str(args["name"]), category=self._category(guild, args.get("category_id")),
                                                  reason=reason)
            return {"created": ch.name, "id": str(ch.id)}
        if name == "create_category":
            ch = await guild.create_category(str(args["name"]), reason=reason)
            return {"created": ch.name, "id": str(ch.id)}
        if name == "rename_channel":
            ch = self._channel(guild, args["channel_id"])
            await ch.edit(name=str(args["name"]), reason=reason)
            return {"ok": True}
        if name == "set_channel_topic":
            await self._text_channel(guild, args["channel_id"]).edit(topic=str(args["topic"]), reason=reason)
            return {"ok": True}
        if name == "set_slowmode":
            secs = max(0, min(21600, int(args["seconds"])))
            await self._text_channel(guild, args["channel_id"]).edit(slowmode_delay=secs, reason=reason)
            return {"slowmode_seconds": secs}
        if name == "delete_channel":
            await self._channel(guild, args["channel_id"]).delete(reason=reason)
            return {"ok": True}
        if name == "send_message":
            ch = self._text_channel(guild, args["channel_id"])
            await ch.send(str(args["content"])[:2000], allowed_mentions=discord.AllowedMentions(everyone=False, roles=False))
            return {"ok": True}
        if name == "purge_messages":
            ch = self._text_channel(guild, args["channel_id"])
            count = max(1, min(200, int(args["count"])))
            target = _int(args["member_id"]) if args.get("member_id") else None
            deleted = await ch.purge(limit=count, check=(lambda m: m.author.id == target) if target else None,
                                     reason=reason)
            for m in deleted:
                ss.mark_bot_deleted(m.id)
            return {"deleted": len(deleted)}
        if name == "timeout_member":
            member = self._member(author, args["member_id"])
            minutes = max(1, min(40320, int(args["minutes"])))
            await member.timeout(datetime.timedelta(minutes=minutes), reason=f"{reason}: {args.get('reason', '')}")
            return {"timed_out_minutes": minutes}
        if name == "remove_timeout":
            member = self._member(author, args["member_id"])
            await member.timeout(None, reason=reason)
            mod = self.bot.get_cog("Moderation")
            if mod:
                mod.pardon(guild.id, member.id)
            return {"ok": True}
        if name == "kick_member":
            member = self._member(author, args["member_id"])
            await member.kick(reason=f"{reason}: {args.get('reason', '')}")
            return {"ok": True}
        if name == "ban_member":
            member = self._member(author, args["member_id"])
            days = max(0, min(7, int(args.get("delete_message_days") or 0)))
            await member.ban(reason=f"{reason}: {args.get('reason', '')}", delete_message_seconds=days * 86400)
            return {"ok": True}
        if name in ("add_role", "remove_role"):
            member = self._member(author, args["member_id"], act=False)  # ロール側の順位チェックで十分
            role = self._role(author, args["role_id"])
            if name == "add_role":
                await member.add_roles(role, reason=reason)
            else:
                await member.remove_roles(role, reason=reason)
            return {"ok": True}
        if name == "create_role":
            color = discord.Color.default()
            if args.get("color"):
                try:
                    color = discord.Color.from_str(str(args["color"]))
                except ValueError:
                    pass
            role = await guild.create_role(name=str(args["name"]), color=color, reason=reason)
            return {"created": role.name, "id": str(role.id)}
        if name == "change_nickname":
            member = self._member(author, args["member_id"])
            await member.edit(nick=str(args["nickname"]) or None, reason=reason)
            return {"ok": True}
        if name == "update_setting":
            try:
                value = parse_setting(guild, str(args["key"]), args["value"])
            except ValueError as e:
                raise ActionError(str(e)) from None
            ss.set_value(guild.id, str(args["key"]), value)
            return {"ok": True, "value": str(value)}
        if name == "edit_ng_words":
            word = str(args["word"]).strip()
            ok = ss.add_ng_word(guild.id, word) if args["action"] == "add" else ss.remove_ng_word(guild.id, word)
            return {"changed": ok}
        raise ActionError(f"未知の操作です: {name}")

    # ---- 会話 ----

    def _get_history(self, key) -> list[types.Content]:
        entry = self.history.get(key)
        if not entry or time.monotonic() - entry[0] > HISTORY_TTL_SECONDS:
            return []
        return list(entry[1])

    def _put_history(self, key, user_text: str, reply: str):
        hist = self._get_history(key)
        hist += [types.Content(role="user", parts=[types.Part(text=user_text)]),
                 types.Content(role="model", parts=[types.Part(text=reply)])]
        self.history[key] = (time.monotonic(), hist[-HISTORY_TURNS * 2:])

    async def run(self, message: discord.Message, instruction: str):
        author: discord.Member = message.author
        key = (message.channel.id, author.id)
        contents = self._get_history(key)
        contents.append(types.Content(role="user", parts=[types.Part(text=instruction)]))
        channels, roles = _server_overview(message.guild)
        config = types.GenerateContentConfig(
            system_instruction=SYSTEM_PROMPT.format(guild=message.guild.name, author=author.display_name,
                                                    here=f"#{message.channel.name} (ID: {message.channel.id})",
                                                    channels=channels, roles=roles),
            tools=TOOLS,
            automatic_function_calling=types.AutomaticFunctionCallingConfig(disable=True),
            temperature=0.2,
        )
        pending: list[tuple[str, dict, str]] = []
        done: list[str] = []
        reply = ""
        for _ in range(MAX_STEPS):
            resp = await gemini_client.aio.models.generate_content(
                model=GEMINI_ADMIN_MODEL, contents=contents, config=config)
            calls = resp.function_calls or []
            if not calls:
                reply = (resp.text or "").strip()
                break
            contents.append(resp.candidates[0].content)
            parts = []
            for call in calls:
                args = dict(call.args or {})
                if call.name in DANGEROUS:
                    summary = self.describe(message.guild, call.name, args)
                    pending.append((call.name, args, summary))
                    result = {"status": "管理者の確認待ちに登録しました。まだ実行されていません"}
                else:
                    try:
                        result = await self.execute(author, call.name, args)
                        if call.name not in ("get_server_info", "find_member"):
                            done.append(call.name)
                    except ActionError as e:
                        result = {"error": str(e)}
                    except discord.Forbidden:
                        result = {"error": "Botに権限がありません"}
                    except discord.HTTPException as e:
                        result = {"error": f"Discordエラー: {e.text or e.status}"}
                    except (KeyError, ValueError, TypeError) as e:
                        result = {"error": f"引数が不正です: {e}"}
                log.info("AI操作 %s %s -> %s", call.name, args, str(result)[:200])
                parts.append(types.Part.from_function_response(name=call.name, response=result))
            contents.append(types.Content(role="user", parts=parts))
        else:
            reply = reply or "手順が多すぎるから途中で止めたで。もう少し具体的に指示してな"

        reply = reply or ("確認してな" if pending else "了解、やっといたで")
        # 履歴には実際に呼んだ関数も書き残す。返事の文だけ残すと、次の指示で関数を呼ばずに
        # 「やっといた」と答える癖がつくことを実APIで確認した
        record = [f"実行: {n}" for n in done] + [f"確認待ち: {s}" for _, _, s in pending]
        self._put_history(key, instruction, reply + (f"\n[{', '.join(record)}]" if record else "\n[操作なし]"))

        if done:
            e = discord.Embed(title="🤖 AI操作", color=discord.Color.blurple(), timestamp=discord.utils.utcnow(),
                              description=f"{author.mention}: {instruction[:500]}")
            e.add_field(name="実行した操作", value=", ".join(done)[:1000])
            await ss.send_log(message.guild, e)

        if pending:
            view = ConfirmView(self, author, pending)
            text = reply[:1500] + "\n\n**確認が必要な操作:**\n" + "\n".join(f"・{s}" for _, _, s in pending)
            view.message = await message.reply(text, view=view, allowed_mentions=discord.AllowedMentions.none())
        else:
            await message.reply(reply[:2000], allowed_mentions=discord.AllowedMentions.none())

    @commands.Cog.listener()
    async def on_message(self, message: discord.Message):
        if message.author.bot or message.guild is None:
            return
        if not ss.is_admin_instruction(message, self.bot.user):
            return
        if not gemini_client:
            await message.reply("❌ GEMINI_API_KEY が無いからAI操作はできへんわ")
            return
        instruction = re.sub(rf"<@!?{self.bot.user.id}>", "", message.content).strip()
        async with message.channel.typing():
            try:
                await self.run(message, instruction)
            except Exception:
                log.exception("AI操作に失敗しました")
                await message.reply("❌ AIの処理でエラーが出たわ。もう一回言うてみて")


async def setup(bot):
    await bot.add_cog(AdminAI(bot))
