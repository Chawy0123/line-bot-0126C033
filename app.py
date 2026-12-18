# -*- coding: utf-8 -*-
import os
import hmac
import re
import sqlite3
import sys
from threading import Thread
from time import sleep
from datetime import date, timedelta
from flask import Flask, request, abort, render_template
from dotenv import load_dotenv
from meeting import MeetingServiceError, summarize_meeting
from reservations import BookingStore, TABLES, booking_reply
# ==========================================
# 1. 載入環境變數
# ==========================================
# 在本機（Local）環境開發時，會自動讀取同目錄下的 .env 檔案
# 在 Render 雲端環境部署時，則會直接讀取 Render 後台設定的 Environment Variables
load_dotenv()
# 從 line-bot-sdk 套件中匯入所需工具
# - LineBotApi: 用來發送訊息、呼叫 LINE Messaging API 的各項功能
# - WebhookHandler: 用來接收、驗證並處理由 LINE 傳送過來的 Webhook 事件
from linebot import LineBotApi, WebhookHandler
from linebot.exceptions import InvalidSignatureError, LineBotApiError
from linebot.models import MessageEvent, TextMessage, TextSendMessage
# ==========================================
# 2. 初始化 Flask 伺服器與 LINE Bot 設定
# ==========================================
app = Flask(__name__)
# 從環境變數讀取 LINE 密鑰
LINE_CHANNEL_SECRET = os.getenv('LINE_CHANNEL_SECRET')
LINE_CHANNEL_ACCESS_TOKEN = os.getenv('LINE_CHANNEL_ACCESS_TOKEN')
# 安全性防護檢查：如果沒有正確讀取到金鑰，印出錯誤訊息並停止運行
if not LINE_CHANNEL_SECRET or not LINE_CHANNEL_ACCESS_TOKEN:
    print("【錯誤】請確認您已在 .env 檔案中設定 LINE_CHANNEL_SECRET 與 LINE_CHANNEL_ACCESS_TOKEN！", file=sys.stderr)
    LINE_CHANNEL_SECRET = LINE_CHANNEL_SECRET or ""
    LINE_CHANNEL_ACCESS_TOKEN = LINE_CHANNEL_ACCESS_TOKEN or ""
# 實例化 LINE API 物件與 Webhook 處理器
line_bot_api = LineBotApi(LINE_CHANNEL_ACCESS_TOKEN)
handler = WebhookHandler(LINE_CHANNEL_SECRET)
SIMULATION = os.getenv("BOOKING_SIMULATION") == "1"
SIMULATION_USER = os.getenv("BOOKING_SIMULATION_USER_ID")
SIMULATION_PUSH = os.getenv("BOOKING_SIMULATION_PUSH") == "1"
SIMULATION_PAIR_CODE = os.getenv("BOOKING_SIMULATION_PAIR_CODE", "")
booking_store = BookingStore(
    os.getenv("BOOKING_DB_PATH") or "data-reservations.sqlite3",
    phone_secret=LINE_CHANNEL_SECRET.encode(),
)
simulation_store = BookingStore(
    os.getenv("BOOKING_SIMULATION_DB_PATH") or "data-reservations-simulation.sqlite3",
    simulation=True, phone_secret=LINE_CHANNEL_SECRET.encode(),
) if SIMULATION and (SIMULATION_USER or SIMULATION_PAIR_CODE) else None
# ==========================================
# 3. 建立網頁伺服器路由 (Routes)
# ==========================================
# (A) 首頁路由 (GET /)
# 用於瀏覽器直接開啟或 Render 平台的心跳檢測 (Health Check)
@app.route("/", methods=['GET'])
def index():
    return "LINE Bot 伺服器運作中！", 200, {"X-Meeting-Assistant": "1"}


@app.get("/reservations")
def reservation_dashboard():
    simulation = request.args.get("simulation") == "1"
    store = simulation_store if simulation else booking_store
    if store is None:
        abort(404)
    now = store.now()
    try:
        day = date.fromisoformat(request.args.get("date", now.date().isoformat()))
    except ValueError:
        abort(400, "請輸入有效日期（YYYY-MM-DD）。")
    bookings, slots, held, waiting, notices = store.dashboard(day.isoformat())
    return render_template(
        "reservations.html",
        day=day.isoformat(),
        previous=(day - timedelta(days=1)).isoformat() if day > date.min else None,
        following=(day + timedelta(days=1)).isoformat() if day < date.max else None,
        today=now.date().isoformat(),
        small_total=len(TABLES[2]), large_total=len(TABLES[4]),
        bookings=bookings, slots=slots, held=held, waiting=waiting, notices=notices,
        simulated_time=now.strftime("%Y-%m-%d %H:%M") if store.simulation else None,
        simulation=simulation,
    ), 200, {"Cache-Control": "no-store"}
# (B) Webhook 路由 (POST /webhook)
# LINE 官方帳號收到使用者訊息時，會將訊息以 POST 請求發送到這個路徑
@app.route("/webhook", methods=['POST'])
def callback():
    # 取得 LINE 傳來的簽章驗證標頭 (X-Line-Signature)
    # 此簽章用來確保請求真的是來自 LINE 伺服器
    signature = request.headers.get('X-Line-Signature')
    if not signature:
        app.logger.warning("缺少 X-Line-Signature 標頭。")
        abort(400)
    # 取得請求的內容本文 (Body)，格式為 JSON 字串
    body = request.get_data(as_text=True)
    # 驗證簽章並處理事件
    try:
        handler.handle(body, signature)
    except InvalidSignatureError:
        app.logger.error("【簽章驗證失敗】請檢查您的 LINE_CHANNEL_SECRET 是否填寫正確！")
        abort(400)
    except Exception as e:
        app.logger.error("Webhook 處理失敗：%s", type(e).__name__)
        abort(500)
    # 回傳 HTTP Status 200 OK 給 LINE 伺服器
    return 'OK', 200
# ==========================================
# 4. 關鍵字分類回覆設定
# ==========================================
# 每個分類包含：
#   - "keywords": 觸發這個分類的關鍵字列表（只要訊息中包含其中一個就觸發）
#   - "reply"   : 符合時要回覆的固定文字
#
# 【比對順序很重要】：程式會從上到下依序比對，
# 第一個符合的分類就會被採用，後面的不再繼續比對。
# 因此請把「比較精確、優先度高」的分類放在前面。
RESPONSE_CATEGORIES = [
    # --------------------------------------------------
    # 分類 1：身分相關問題
    # --------------------------------------------------
    {
        "keywords": [
            "你是誰", "你叫什麼", "你的名字", "介紹你自己",
            "你的身分", "你是哪位", "學號", "你是誰的機器人",
            "你是什麼", "你叫啥"
        ],
        "reply": "我是邱家育的機器人，學號是0126C033。"
    },
    # --------------------------------------------------
    # 分類 2：海大 / 國立臺灣海洋大學 附近美食
    # --------------------------------------------------
    {
        "keywords": [
            "海大", "海洋大學", "基隆路", "正濱", "八斗子"
        ],
        "reply": (
            "🍜 海大附近美食推薦：\n"
            "1. 海大旁的滷肉飯 - 超平價美味！\n"
            "2. 正濱漁港彩色屋旁的海鮮餐廳 - 新鮮現撈\n"
            "3. 八斗子漁港附近的海產粥\n"
            "4. 校門口前的鹹酥雞攤\n"
            "5. 基隆廟口夜市（搭公車約15分鐘）\n\n"
            "💡 推薦直接搜尋 Google Maps「海大美食」獲取最新資訊！"
        )
    },
    # --------------------------------------------------
    # 分類 3：基隆景點
    # --------------------------------------------------
    {
        "keywords": [
            "基隆景點", "基隆好玩", "基隆旅遊", "基隆去哪",
            "基隆有什麼", "基隆推薦"
        ],
        "reply": (
            "🗺️ 基隆必去景點推薦：\n"
            "1. 正濱漁港 - IG 熱門彩色屋拍照點\n"
            "2. 和平島公園 - 奇岩地質景觀與海景\n"
            "3. 基隆廟口夜市 - 必吃天婦羅、鼎邊銼\n"
            "4. 八斗子漁港 - 看漁船、吃海鮮\n"
            "5. 獅球嶺砲台 - 歷史古蹟登高望遠\n"
            "6. 情人湖 - 幽靜湖景散步好去處\n\n"
            "🚌 大部分景點都可搭公車或 Uber 前往，交通方便！"
        )
    },
    # --------------------------------------------------
    # 分類 4：基隆美食（廟口夜市）
    # --------------------------------------------------
    {
        "keywords": [
            "基隆吃", "基隆美食", "廟口", "基隆夜市", "基隆好吃"
        ],
        "reply": (
            "🍽️ 基隆美食推薦：\n"
            "1. 廟口夜市天婦羅（一號攤）- 必吃經典！\n"
            "2. 廟口鼎邊銼 - 基隆獨有小吃\n"
            "3. 泡泡冰 - 基隆特色刨冰甜點\n"
            "4. 連珍糕餅店奶凍捲 - 排隊名物\n"
            "5. 孝三路大腸圈 - 在地人最愛早餐\n\n"
            "📍 廟口夜市地址：基隆市仁愛區仁三路 27 巷，每天傍晚開始熱鬧！"
        )
    },
    # --------------------------------------------------
    # 分類 5：台中景點 / 一中街
    # --------------------------------------------------
    {
        "keywords": [
            "台中景點", "台中旅遊", "台中好玩", "台中有什麼",
            "一中街", "逢甲", "審計新村", "台中推薦"
        ],
        "reply": (
            "🌆 台中熱門景點推薦：\n"
            "1. 一中街商圈 - 年輕人逛街、美食天堂\n"
            "2. 逢甲夜市 - 台灣最大夜市之一\n"
            "3. 審計新村 - 文青風老舊宿舍改造\n"
            "4. 宮原眼科 - 必買冰淇淋與伴手禮\n"
            "5. 彩虹眷村 - 繽紛彩繪超好拍\n"
            "6. 秋紅谷廣場 - 免費入場湖畔公園\n\n"
            "🚄 從台北搭高鐵約 50 分鐘，非常適合一日遊！"
        )
    },
    # --------------------------------------------------
    # 分類 6：吃什麼 / 餐廳推薦（通用）
    # --------------------------------------------------
    {
        "keywords": [
            "吃什麼", "推薦餐廳", "好吃", "美食推薦",
            "今天吃", "晚餐吃", "午餐吃", "早餐吃",
            "幫我推薦", "哪裡吃"
        ],
        "reply": (
            "😋 不知道吃什麼嗎？試試這些方法：\n"
            "1. 隨機輪盤法 - 去 Google 搜尋「附近餐廳」讓地圖幫你選！\n"
            "2. 方便原則 - 走出去，第一間看順眼的就進去吃！\n"
            "3. 心情法 - 今天想吃辣、鹹、甜、還是清淡？\n\n"
            "💡 你也可以告訴我你在哪個地區（例如：海大附近、基隆），\n"
            "我可以給你更具體的美食推薦喔！"
        )
    },
    # --------------------------------------------------
    # 分類 7：打招呼 / 問候
    # --------------------------------------------------
    {
        "keywords": [
            "你好", "哈囉", "嗨", "hi", "hello", "早安",
            "午安", "晚安", "안녕", "こんにちは"
        ],
        "reply": (
            "👋 你好！我是邱家育的機器人！\n\n"
            "你可以問我：\n"
            "• 海大附近有什麼好吃的？\n"
            "• 基隆有什麼景點？\n"
            "• 台中一中街附近好玩的地方\n"
            "• 你是誰？\n\n"
            "有什麼我可以幫你的嗎？😊"
        )
    },
    # --------------------------------------------------
    # 分類 8：天氣相關
    # --------------------------------------------------
    {
        "keywords": [
            "天氣", "下雨", "會不會下雨", "帶傘", "氣溫", "颱風"
        ],
        "reply": (
            "🌤️ 關於天氣，我目前無法即時查詢喔！\n\n"
            "建議你查看以下管道取得準確資訊：\n"
            "• 中央氣象署 App：weather.gov.tw\n"
            "• Google 直接搜尋「今天基隆天氣」\n"
            "• 或問問 Siri / Google 助理！"
        )
    },
    # --------------------------------------------------
    # 分類 9：感謝 / 讚美
    # --------------------------------------------------
    {
        "keywords": [
            "謝謝", "感謝", "讚", "棒", "厲害", "太好了", "感恩", "thank"
        ],
        "reply": "不客氣！😊 有任何問題都可以繼續問我，我會盡力幫你！"
    },
]
# ==========================================
# 5. LINE 訊息事件處理邏輯 (Message Handler)
# ==========================================
MEETING_COMMAND = re.compile(r"^整理會議(?:[：:]|\s+|$)")


def get_reply(message: str) -> str:
    """優先處理會議指令，其餘訊息依序比對原有的關鍵字。"""
    # 前處理：去除首尾空白，並將英文字母統一轉為小寫，提升比對準確率
    text = message.strip()
    command = MEETING_COMMAND.match(text)
    if command:
        notes = text[command.end():].strip()
        if not notes:
            return "請貼上會議內容，例如：整理會議：阿明週五前交海報，場地待確認。"
        if len(notes) > 4000:
            return "會議內容超過 4,000 字，請分段貼上再整理。"
        try:
            return summarize_meeting(notes)
        except MeetingServiceError as error:
            app.logger.warning("Gemini 會議整理失敗：%s", error)
            return "AI 暫時無法整理會議，請稍後重試。"

    processed = text.lower()
    # 依序遍歷每個分類
    for category in RESPONSE_CATEGORIES:
        # 檢查此分類的每個關鍵字是否出現在訊息中
        for keyword in category["keywords"]:
            if keyword in processed:
                # 找到匹配！回傳此分類的對應回覆
                return category["reply"]
    # 所有分類都不符合，回傳預設的備用訊息
    return "我目前還在學習中，之後可以回答更多問題。😊"
# 當收到「文字訊息事件 (TextMessage)」時，LINE Bot SDK 會自動執行此函式
@handler.add(MessageEvent, message=TextMessage)
def handle_message(event):
    # 1. 取得使用者所發送的原始文字訊息內容
    user_message = event.message.text
    # 2. 處理會議指令或原有的關鍵字回覆
    user_id = getattr(event.source, "user_id", None) if event.source.type == "user" else None
    customer = (
        hmac.digest(LINE_CHANNEL_SECRET.encode(), user_id.encode(), "sha256").hex()
        if user_id else None
    )
    try:
        text = user_message.strip()
        test_account = is_test_account(user_id, customer)
        if text == "作業測試" or text.startswith("作業測試 "):
            code = text.removeprefix("作業測試").strip()
            if (customer and simulation_store is not None and not SIMULATION_USER
                    and SIMULATION_PAIR_CODE and hmac.compare_digest(code.encode(), SIMULATION_PAIR_CODE.encode())):
                test_account = simulation_store.pair_test_operator(customer)
            reply_text = (
                "已開啟作業測試。請先輸入：設定時間 2026-12-24 09:00"
                if test_account else "請輸入正確的作業測試配對碼。"
            )
        else:
            store = simulation_store if simulation_store is not None and test_account else booking_store
            if store.simulation and not test_account:
                customer = None
            reply_text = booking_reply(
                text, customer, store, recipient=user_id, clock_allowed=test_account,
            )
    except sqlite3.Error as error:
        app.logger.error("訂位資料庫處理失敗：%s", type(error).__name__)
        reply_text = "訂位系統暫時忙碌，請稍後重送原指令。"
    if reply_text is None:
        reply_text = get_reply(user_message)
    # 3. 將回覆文字封裝成 LINE Bot SDK 的 TextSendMessage 格式，並發送回 LINE 伺服器
    try:
        line_bot_api.reply_message(
            event.reply_token,  # 回覆金鑰 (Reply Token)，每個事件都有唯一金鑰且只能使用一次
            TextSendMessage(text=reply_text)
        )
    except Exception as e:
        app.logger.error("LINE 回覆失敗：%s", type(e).__name__)
# ==========================================
# 6. 程式啟動入口
# ==========================================
def is_test_account(user_id, customer):
    if SIMULATION_USER:
        return bool(user_id and user_id == SIMULATION_USER)
    return bool(customer and simulation_store is not None and customer == simulation_store.test_operator())


def send_booking_notice(recipient, message, retry_key, *, simulation=False, operator=None):
    if simulation and not SIMULATION_PUSH:
        return True
    if simulation:
        recipient_key = hmac.digest(LINE_CHANNEL_SECRET.encode(), recipient.encode(), "sha256").hex()
        authorized = recipient == SIMULATION_USER if SIMULATION_USER else recipient_key == operator
        if not authorized:
            return False
    try:
        line_bot_api.push_message(
            recipient, TextSendMessage(text=message), retry_key=retry_key, timeout=3,
        )
        return True
    except LineBotApiError as error:
        if error.status_code == 409 and error.accepted_request_id:
            return True
        app.logger.warning("LINE 推播失敗（HTTP %s）", error.status_code)
    except Exception as error:
        app.logger.warning("LINE 推播失敗（%s）", type(error).__name__)
    return False


def run_booking_jobs():
    for store in (booking_store, simulation_store):
        if store is not None:
            store.tick()
            operator = store.test_operator() if store.simulation and SIMULATION_PUSH and not SIMULATION_USER else None
            store.deliver(lambda user, message, key: send_booking_notice(
                user, message, key, simulation=store.simulation, operator=operator,
            ))


def start_booking_scheduler():
    if not LINE_CHANNEL_ACCESS_TOKEN and simulation_store is None:
        return

    def poll():
        while True:
            try:
                run_booking_jobs()
            except (sqlite3.Error, ValueError) as error:
                app.logger.error("訂位排程暫時無法執行：%s", type(error).__name__)
            sleep(2)

    Thread(target=poll, name="booking-scheduler", daemon=True).start()


if __name__ == "__main__":
    # 本地測試時啟動 Flask 內建開發伺服器
    # 當部署到 Render 時，Render 會使用 gunicorn 啟動，此區塊不會被執行
    port = int(os.environ.get('PORT', 5000))
    start_booking_scheduler()
    print(f"正在啟動本機測試伺服器，請將 Webhook 指向 http://127.0.0.1:{port}/webhook")
    app.run(host='0.0.0.0', port=port)
