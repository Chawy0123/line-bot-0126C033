# -*- coding: utf-8 -*-
import os
import sys
from flask import Flask, request, abort
from dotenv import load_dotenv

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
from linebot.exceptions import InvalidSignatureError
from linebot.models import MessageEvent, TextMessage, TextSendMessage

# ==========================================
# 2. 初始化 Flask 伺服器與 LINE Bot 設定
# ==========================================
app = Flask(__name__)

# 從環境變數讀取 LINE 密鑰
LINE_CHANNEL_SECRET = os.getenv('LINE_CHANNEL_SECRET')
LINE_CHANNEL_ACCESS_TOKEN = os.getenv('LINE_CHANNEL_ACCESS_TOKEN')

# 安全性防護檢查：如果沒有正確讀取到金鑰，印出錯誤訊息並停止運行
# 這樣可以避免伺服器因參數缺失而發送無效的 API 請求
if not LINE_CHANNEL_SECRET or not LINE_CHANNEL_ACCESS_TOKEN:
    print("【錯誤】請確認您已在 .env 檔案中設定 LINE_CHANNEL_SECRET 與 LINE_CHANNEL_ACCESS_TOKEN！", file=sys.stderr)
    # 本地開發若缺少變數則提示，但不要強制閃退以利於部署偵錯
    # 我們在此處將它們設定為空字串，以防程式在載入時直接當掉
    LINE_CHANNEL_SECRET = LINE_CHANNEL_SECRET or ""
    LINE_CHANNEL_ACCESS_TOKEN = LINE_CHANNEL_ACCESS_TOKEN or ""

# 實例化 LINE API 物件與 Webhook 處理器
line_bot_api = LineBotApi(LINE_CHANNEL_ACCESS_TOKEN)
handler = WebhookHandler(LINE_CHANNEL_SECRET)

# ==========================================
# 3. 建立網頁伺服器路由 (Routes)
# ==========================================

# (A) 首頁路由 (GET /)
# 用於瀏覽器直接開啟或 Render 平台的心跳檢測 (Health Check)
# 當您在瀏覽器輸入 https://你的網域.onrender.com/ 時，會顯示此訊息
@app.route("/", methods=['GET'])
def index():
    return "LINE Bot 伺服器運作中！", 200

# (B) Webhook 路由 (POST /webhook)
# 這是最重要的路由！LINE 官方帳號收到使用者訊息時，會將訊息以 POST 請求發送到這個路徑
@app.route("/webhook", methods=['POST'])
def callback():
    # 取得 LINE 傳來的簽章驗證標頭 (X-Line-Signature)
    # 此簽章用來確保這個請求真的是來自 LINE 伺服器，而不是其他人惡意發送的假請求
    signature = request.headers.get('X-Line-Signature')
    if not signature:
        app.logger.warning("缺少 X-Line-Signature 標頭。")
        abort(400)

    # 取得請求的內容本文 (Body)，格式為 JSON 字串
    body = request.get_data(as_text=True)
    app.logger.info(f"收到 Webhook 事件內容: {body}")

    # 驗證簽章並處理事件
    try:
        # handler 會自動比對 signature 並解析 body 中的事件
        # 接著將事件派發給下方定義的 @handler.add 處理函式
        handler.handle(body, signature)
    except InvalidSignatureError:
        app.logger.error("【簽章驗證失敗】請檢查您的 LINE_CHANNEL_SECRET 是否填寫正確！")
        abort(400)
    except Exception as e:
        app.logger.error(f"【處理 Webhook 時發生未知錯誤】: {e}")
        abort(500)

    # 回傳 HTTP Status 200 OK 給 LINE 伺服器，告知我們已經成功接收訊息
    return 'OK', 200

# ==========================================
# 4. LINE 訊息事件處理邏輯 (Message Handler)
# ==========================================

# 當收到「文字訊息事件 (TextMessage)」時，自動執行此函式
@handler.add(MessageEvent, message=TextMessage)
def handle_message(event):
    # 1. 取得使用者所發送的原始文字訊息內容
    user_message = event.message.text
    
    # 2. 定義「身分相關問題」的關鍵字清單
    # 只要使用者的訊息中包含這些關鍵字之一，就會判定為身分問題
    identity_keywords = [
        "你是誰", 
        "你叫什麼", 
        "你的名字是什麼", 
        "介紹你自己", 
        "你的身分是什麼", 
        "你是哪位", 
        "你的學號是多少", 
        "學號", 
        "你是誰的機器人"
    ]
    
    # 3. 將使用者的文字進行前處理（去除前後空白、英文字母轉小寫），提升比對的準確性
    processed_message = user_message.strip().lower()
    
    # 4. 進行關鍵字比對
    is_identity_query = False
    for keyword in identity_keywords:
        # 如果使用者輸入的內容中包含了我們定義的關鍵字，則判定為真
        if keyword in processed_message:
            is_identity_query = True
            break
            
    # 5. 決定回覆內容
    if is_identity_query:
        # 滿足身分問題：固定回覆學號與開發者資訊
        reply_text = "我是邱家育的機器人，學號是0126C033。"
    else:
        # 一般問題：回覆預設的學習中罐頭訊息
        reply_text = "我目前還在學習中，之後可以回答更多問題。"
        
    # 6. 將回覆文字封裝成 LINE Bot SDK 的 TextSendMessage 格式，並發送回 LINE 伺服器
    try:
        line_bot_api.reply_message(
            event.reply_token, # 回覆金鑰 (Reply Token)，每個 Webhook 事件都有唯一金鑰且只能使用一次
            TextSendMessage(text=reply_text)
        )
        app.logger.info(f"成功回覆訊息。使用者輸入: '{user_message}' -> 回覆: '{reply_text}'")
    except Exception as e:
        app.logger.error(f"【發送回覆訊息失敗】: {e}")

# ==========================================
# 5. 程式啟動入口
# ==========================================
if __name__ == "__main__":
    # 本地測試時啟動 Flask 內建開發伺服器
    # 當部署到 Render 時，Render 會使用 gunicorn 啟動服務，此區塊將不會被執行
    # 讀取環境變數中的 PORT 埠口，預設為 5000
    port = int(os.environ.get('PORT', 5000))
    print(f"正在啟動本機測試伺服器，請將 Webhook 指向 http://127.0.0.1:{port}/webhook")
    app.run(host='0.0.0.0', port=port, debug=True)
