import os
import datetime
from dotenv import load_dotenv
from google import genai as google_genai

load_dotenv()

TOKEN = os.getenv("DISCORD_TOKEN")
APEX_API_KEY = os.getenv("APEX_API_KEY")
APEX_NEWS_CHANNEL_ID = int(os.getenv("APEX_NEWS_CHANNEL_ID", "1134854694645276704"))
GEMINI_API_KEY = os.getenv("GEMINI_API_KEY")
gemini_client = google_genai.Client(api_key=GEMINI_API_KEY) if GEMINI_API_KEY else None
# 音声通話Botのクローン音声ID (tools/create_voice.py で作成)。未設定なら既定の声を使う
GEMINI_VOICE_ID = os.getenv("GEMINI_VOICE_ID")

JST = datetime.timezone(datetime.timedelta(hours=9))

TARGET_USER_IDS = [512510702129512469, 1133749381250695269]
ALLOWED_CHANNEL_IDS = [1509231531326181406]
RECRUIT_KEYWORDS = ["募集", "募", "ぼ"]
RECRUIT_CHANNEL_ID = 1134854694645276703
# 発言監視・AI管理操作・お題生成に使うテキストモデル
GEMINI_TEXT_MODEL = os.getenv("GEMINI_TEXT_MODEL", "gemini-2.5-flash-lite")
# AIによるサーバー操作は関数呼び出しの正確さが要るので、一段強いモデルを使う
GEMINI_ADMIN_MODEL = os.getenv("GEMINI_ADMIN_MODEL", "gemini-3.8-flash")
