# LINE 官方帳號聊天機器人後端 (Python + Flask)

## 12/4 LINE 餐廳訂位系統延伸

新版訂位指令包含姓名與手機。例如 `訂位 2026-12-24 18:00 2 測試01 0900-000-001`。有桌時直接成立並回覆訂位編號。1～2 人使用 2 人桌，3～4 人使用 4 人桌。指定桌型滿座時，回覆 `候補` 即可登記。原本不含手機的 11/27 指令仍走「確認訂位」流程，並保留小桌滿時可改用大桌的規則。

| 指令 | 行為 |
| --- | --- |
| `查詢 編號` | 查自己的訂位、候補順位或保留截止時間。 |
| `查詢 手機` | 列出這支手機在同一 LINE 帳號登記的訂位或候補。 |
| `取消 編號` | 取消自己的訂位或候補。桌位釋出後檢查同桌型的候補，未送出的提醒隨訂位作廢。 |
| `確認`／`取消` | 新申請和同一電話的訂位重疊時，決定是否再訂一筆。 |
| `確認`／`放棄` | 收到候補保留時，決定是否使用這張桌。超過 10 分鐘後會自動釋出給下一位。 |

同時有多筆等待操作時，bot 會列出含編號的指令。`/reservations?date=2026-12-24` 顯示已使用桌數、已確認訂位、候補和保留狀態。公開看板隱去姓名、電話、LINE ID 及完整編號。測試模式可顯示 P01～P09 的假資料代號和模擬推播紀錄。

### 執行與測試

- 使用 Python 3.10 以上，執行 `python -m pip install -r requirements.txt`，再執行 `python app.py`。Render 使用既有的 `gunicorn app:app` 啟動指令，`gunicorn.conf.py` 會啟動預約排程。排程每兩秒檢查一次。服務需保持執行才能在用餐前 60 分鐘送出提醒。需跨重啟保留資料時，請將 `BOOKING_DB_PATH` 指向持久化磁碟。
- 本機跑 `python -m unittest -v`。若需重新產生逐項原始資料，執行 `python test_assignment.py --evidence 測試輸出目錄`。這會使用空白暫存資料庫和測試簽章，依序執行 T01～T19、B1、B2，將實際回覆和看板快照寫到指定目錄的 `results.json`。 [測試報告與截圖](測試報告.md)
- 若要用自己的 LINE 測試，在本機 `.env` 或 Render 的 Environment 設定 `BOOKING_SIMULATION=1`、`BOOKING_SIMULATION_USER_ID` 和獨立的 `BOOKING_SIMULATION_DB_PATH`。指定帳號的訂位指令會進入測試資料庫，測試看板位於 `/reservations?simulation=1&date=2026-12-24`。其他帳號繼續使用一般訂位。模擬時計用 `設定時間 2026-12-24 09:00` 啟動。提醒依序以 `11:00`、`17:00`、`17:30`（完整日期格式）測試，`17:41` 驗證候補逾時。看板會顯示目前模擬時間。
- 也可用 `BOOKING_SIMULATION_PAIR_CODE` 開啟手機配對，將自訂的隨機配對碼填入環境變數並留空 `BOOKING_SIMULATION_USER_ID`，在 LINE 傳送 `作業測試 配對碼`。測試資料庫會綁定第一個成功配對的帳號。測試模式只接受 P01～P09 的假姓名和手機組合。
- 模擬模式預設將推播寫進測試記錄。需要拍 LINE 手機端推播時，在測試服務設 `BOOKING_SIMULATION_PUSH=1`。使用指定假資料並集中跑一輪，設定到期時間後讓排程處理即可。正式模式的推播使用 LINE 的重試識別碼，避免已被 LINE 接受的訊息重複送出。 [LINE Messaging API 重試說明](https://developers.line.biz/en/docs/messaging-api/retrying-api-request/)
- Channel Secret、Channel Access Token、Gemini API key 由環境載入。本機的 `.env` 與 SQLite 檔案都在 `.gitignore` 的忽略範圍。

### 資料結構分析

#### 佇列

`ReservationIndexes.queues` 以「日期、入座時間、桌型」為 key，每個時段分別用一個 `deque` 管理 2 人桌和 4 人桌。每個元素存候補編號，再去 `by_code` 取姓名、人數、LINE 收件人與登記順序。登記時 `append`，真正遞補時 `popleft`。兩個端點操作都為 O(1)，順位本身要數前面仍有效的人，所以第 N 位的查詢最壞是 O(q)，q 是該隊的長度。取消候補只需要先改掉該編號的狀態，跳過失效項目時，每個失效的編號最多從隊首移除一次。`join`、`_queue_entries` 和 `_promote` 負責這些步驟。一般陣列若每次拿第一筆都得搬動剩下的資料，或每次遞補又重排登記順序，工作量會隨隊伍變長。遇到一張桌因取消而同時影響多個重疊時段時，先看各時段候補隊首，再挑最早登記且能使用該桌的人。SQLite 保留實際登記次序，重啟時照該次序重建 `deque`。

#### 最小堆積

`ReservationIndexes.jobs` 用 `heapq` 存 `(截止時間, 事件種類, 編號)`。正式成立時加入入座前 60 分鐘的提醒。排程在 `_run_due` 看堆頂，沒到時間就直接結束，檢查一次是 O(1)，省去逐筆掃描。新增或取出一筆的成本是 O(log h)，h 是堆積大小。取消在 `cancel` 和 `_release` 先更新訂位狀態，堆裡的舊項目取出時用 O(1) 的雜湊查找檢查狀態，確認失效就略過。已到期、等候送出的訊息在 `deliver` 也會再檢查一次。SQLite 保存是否已排入通知紀錄，重啟時從有效訂位和保留組出事件，再用 O(h) 的 `heapify` 重建。每筆推播的狀態另存在 SQLite，排程重試會沿用同一個重試識別碼。

#### 雜湊表

`by_code` 用編號直接找完整資料，`by_phone` 用正規化且加密雜湊後的手機作 key，value 是這支電話目前有效的「編號 → 資料」字典。這樣一支電話有多筆訂位、保留或候補時可以一起取出。編號的查找和狀態更新平均為 O(1)。查電話平均 O(1) 找到對應字典，加上 O(k) 讀取該電話的 k 筆資料。`request` 也用同一份字典檢查，先比日期，再比兩次入座時間是否相差少於 90 分鐘，因此平均為 O(1+k)。已在同一時間候補或保留的項目也算重複。`lookup` 和 `cancel` 依 LINE 帳號檢查能否讀取或操作。重複申請先記成 `duplicate`，經 `prompts` 找到等待中的申請，沒有桌號，15 分鐘內確認時才重新配桌。這樣別人也能使用尚未確認的桌位。重啟時從 SQLite 重建字典。同一行有確認狀態和桌號的舊版資料也能遷移，舊資料的電話欄仍留空。

#### 候補確認時限

`_promote` 把截止時間寫入保留資料，再加入同一座最小堆積。接近用餐時，最晚截止於入座時間。查最早到期事件為 O(1)，取出為 O(log h)。候補遞補時先移除原隊首並占住桌位，正式確認後才產生用餐提醒。若逾時或放棄，`_release` 先清除保留桌號並建立通知，接著重新查看符合條件的隊首。沒有下一位時，桌位會直接回到可訂狀態。

### 心得草稿與 AI 使用註明

這次最容易混淆的是候補保留和正式訂位。兩者都可能讓桌位暫時不能被別人使用，但只有正式訂位要加入用餐提醒。測試 T17 時，除了數提醒總量，我還要逐筆比對編號，才能確定少掉的是取消的訂位，加進來的是已確認遞補的訂位。模擬時鐘也讓我能重複檢查 17:30 到 17:41 的狀態變化。

本次由 AI 協助撰寫延伸程式、測試、報告初稿、資料結構分析與上方心得草稿，並執行本機驗證。心得草稿仍待本人依實際操作補寫。 [課程作業網頁](https://sglin7222.github.io/line_booking.html)

## 11/27 LINE 餐廳訂位系統

在原本的 LINE 聊天室輸入 `訂位` 可看到格式。輸入 `訂位 YYYY-MM-DD 12:00 4` 後，機器人會顯示日期、用餐時段與人數，並要求在 15 分鐘內傳送它給的「確認訂位」指令。成功後會顯示訂位代碼、桌型與桌號。

- 2 人桌 S01～S06、4 人桌 L01～L06。1～2 人優先使用 2 人桌，用完可使用 4 人桌。3～4 人使用 4 人桌。一筆訂位安排一張桌。
- 午餐 11:30～14:30，晚餐 17:00～20:00。每 30 分鐘開放入座，每次用餐 90 分鐘，最晚入座分別為 13:00、18:30。所有時間以台灣時間計算。
- `/reservations` 可以查看不同日期的已確認訂位與每個入座時段的桌數使用情形。

Flask 在 LINE SDK 驗證 webhook 簽章後處理訂位。確認和配桌共用 SQLite 的寫入交易，因此兩筆同時確認時不能拿到同一張重疊的桌子。同一組確認碼再次送出會回傳原訂位。訂位欄位包含日期、入座時間、人數、桌號及用於辨識確認者的 LINE 使用者雜湊。

SQLite 預設寫到 `data-reservations.sqlite3`，可透過 `BOOKING_DB_PATH` 指定位置。在 Render 免費服務，服務休眠、重啟或重新部署時，本機資料可能清除。展示請在同一次操作中完成，長期使用需要持久化資料庫或磁碟。這次訂位不使用額外的 API 金鑰。

截圖時可在第一個未來日期的 12:00 實際確認六筆 4 人訂位，再傳同時段的第七筆請求，保留客滿回覆。接著以同日 15:00 驗證營業時間檢查，再在第二個日期確認一筆 2 人訂位。最後在訂位頁分別選這兩個日期，拍下前一天 4 人桌用完、後一天出現 2 人桌的畫面。

本機驗證指令為 `python -m unittest -v`，包含已滿拒絕、時段檢查、不同日期、確認重送以及多筆同時確認的測試。

## 11/20 LINE AI 助理練習｜會議紀錄

在 LINE 貼上「整理會議：」與筆記，助理會回傳摘要、已決事項、行動項目和待確認事項。找不到負責人或期限時會標「未指定」。每則筆記獨立處理。

> 整理會議：迎新海報確定用藍色。小安週五前交初稿，小宇去問活動中心能不能借場地，期限未定。活動日期下次再決定。

Flask 收到 LINE Messaging API 的 webhook 後，先用 LINE SDK 驗證簽章。符合「整理會議」指令時，後端把筆記送到 Gemini GenerateContent API（預設 `gemini-3.5-flash-lite`），再用 LINE 的 reply token 把模型生成的文字回傳。其他訊息沿用既有關鍵字功能。

使用既有的 Render 服務時，在 **Environment** 加上 `GEMINI_API_KEY`，儲存並重新部署。LINE Channel Secret、Channel Access Token 與 `/webhook` 沿用現有設定。若在本機啟動，則將金鑰填入未追蹤的 `.env`。可以在 [Google AI Studio](https://aistudio.google.com/apikey) 建立金鑰。

執行 `python -m unittest -v` 可驗證簽章、不同輸入的模型回覆轉送、缺少金鑰處理和舊指令。這些測試替換外部 API，實際驗收時請在 LINE 傳送上方的範例，截下送出的文字與 bot 的回覆。也可再傳一段不同的筆記，檢查待辦與期限是否隨輸入改變。請用虛構筆記示範，因為助理會將指令中的筆記送給 Gemini。

參考 [LINE Webhook 簽章](https://developers.line.biz/en/docs/messaging-api/verify-webhook-signature/) 與 [Gemini GenerateContent API](https://ai.google.dev/api/generate-content)。

本專案是一個基於 **Python + Flask** 框架開發的 LINE 官方帳號 (LINE Official Account) 聊天機器人後端。本專案已完全優化，支援在本地進行測試，並能完美部署至 **Render** 雲端平台。

---

## 📂 專案結構說明

本專案結構非常簡潔，適合初學者學習與後續擴充：

```text
0126C033/
├── app.py              # Flask 核心主程式 (包含 Webhook 接收與關鍵字邏輯，附詳細註解)
├── requirements.txt    # Python 專案套件依賴清單
├── .env.example        # 環境變數設定範例檔 (不含敏感金鑰)
├── .gitignore          # Git 忽略檔案設定 (防止將敏感金鑰與快取上傳至 GitHub)
└── README.md           # 本說明文件 (提供本地與雲端部署教學)
```

---

## 🤖 機器人功能設計

此聊天機器人具備智慧關鍵字判斷邏輯：

1. **身分相關問題**：
   - 當使用者傳送包含以下關鍵字（不限於此）的訊息時：
     * `你是誰`、`你叫什麼`、`你的名字是什麼`、`介紹你自己`、`你的身分是什麼`、`你是哪位`、`你的學號是多少`、`學號`、`你是誰的機器人`
   - 機器人將固定回覆：
     > **「我是邱家育的機器人，學號是0126C033。」**

2. **一般問題**：
   - 當使用者詢問其他任何非身分相關問題時（例如：詢問美食、旅遊、日常問候），機器人會固定回覆：
     > **「我目前還在學習中，之後可以回答更多問題。」**

---

## 🛠️ 本地開發與測試步驟

若您想在自己的電腦上先執行並測試，請按照以下步驟操作：

### 第一步：安裝 Python 與套件
1. 確保您的系統已安裝 **Python 3.10+**。
2. 在本專案根目錄下打開終端機 (Terminal) 或命令提示字元 (CMD)。
3. 建立並啟用 Python 虛擬環境（選用，但建議使用）：
   ```bash
   # Windows 系統
   python -m venv venv
   .\venv\Scripts\activate

   # macOS / Linux 系統
   python3 -m venv venv
   source venv/bin/activate
   ```
4. 安裝專案所需套件：
   ```bash
   pip install -r requirements.txt
   ```

### 第二步：設定環境變數
1. 複製專案中的 `.env.example` 檔案並重新命名為 `.env`：
   ```bash
   cp .env.example .env
   ```
2. 使用文字編輯器打開 `.env` 檔案。
3. 將您從 LINE Developers Console 取得的金鑰填入，如下所示：
   ```env
   LINE_CHANNEL_SECRET=你的_Channel_Secret（從 LINE Developers 取得）
   LINE_CHANNEL_ACCESS_TOKEN=你的_Channel_Access_Token（從 LINE Developers 取得）
   ```
   > ⚠️ **重要安全性提醒**：`.env` 檔案內含敏感私鑰，已自動列於 `.gitignore` 中，**切勿將其上傳到 GitHub 公開庫**，以防止帳號被盜用！

### 第三步：啟動 Flask 伺服器
1. 在終端機執行啟動命令：
   ```bash
   python app.py
   ```
2. 當終端機顯示 `* Running on http://127.0.0.1:5000` 時，代表本地伺服器已成功啟動！
3. 您可以開啟瀏覽器造訪 `http://127.0.0.1:5000/`，如果看見 `LINE Bot 伺服器運作中！`，代表服務狀態完全正常。

---

## 🌐 LINE Developers 平台設定流程

在串接後端前，您需要先完成 LINE Developers Console 上的設定：

1. **登入平台**：進入 [LINE Developers Console](https://developers.line.biz/) 並登入您的 LINE 帳號。
2. **選擇 Provider 與 Channel**：
   - 點擊左側您的 **Provider (提供者)**。
   - 選擇您的 **Messaging API Channel (通道)**。
3. **取得 Channel Secret**：
   - 切換到 **Basic settings** 頁籤。
   - 往下拉找到 **Channel secret**，複製這串字串。
4. **取得 Channel Access Token**：
   - 切換到 **Messaging API** 頁籤。
   - 往下拉到最底部找到 **Channel access token (long-lived)**。
   - 點擊 **Issue** 產生 Token 並將其完整複製。
5. **填回金鑰**：
   - 將上述取得的兩個字串分別填入您本地專案的 `.env` 檔案中，或是部署到 Render 時的環境變數中。

---

## 🚀 部署到 Render 雲端平台

由於 LINE 的 Webhook 必須使用公開的 HTTPS 網址，因此我們需要將專案部署到網路上。**Render** 是一個提供免費託管服務的絕佳平台。

### 部署前置準備
1. 將此專案程式碼（不包含 `.env`）上傳到您的 **GitHub** 個人儲存庫 (Repository)。

### Render 部署步驟
1. 註冊並登入 [Render](https://render.com/)。
2. 在 Render Dashboard 點擊右上角的 **New +**，然後選擇 **Web Service**。
3. 連結您的 GitHub 帳號，並在清單中選擇您剛才上傳的 LINE Bot 專案儲存庫。
4. 填寫 Web Service 部署設定資訊：
   - **Name**: `line-bot-0126c033` (或您自訂的名稱)
   - **Region**: 建議選擇 `Singapore` (新加坡，離台灣較近，延遲較低)
   - **Branch**: `main` (或是您的預設開發分支)
   - **Language**: `Python`
   - **Build Command**:
     ```bash
     pip install -r requirements.txt
     ```
   - **Start Command**:
     ```bash
     gunicorn app:app
     ```
   - **Instance Type**: 選擇 `Free` (免費版)

5. **設定環境變數 (Environment Variables)**：
   - 在設定頁面中找到 **Environment** 或 **Advanced** 展開設定。
   - 點擊 **Add Environment Variable**，新增以下兩個變數：
     | Key | Value |
     | :--- | :--- |
     | `LINE_CHANNEL_SECRET` | 貼上你的 Channel Secret |
     | `LINE_CHANNEL_ACCESS_TOKEN` | 貼上你的 Channel Access Token |
   
6. 點擊 **Create Web Service** 開始部署。
7. 部署完成後，您會在頁面左上角看到您的專案專屬網址，格式如下：
   `https://你的網域.onrender.com`

---

## 🔗 設定 LINE Webhook 連結與防衝突設定

當 Render 成功部署完成後，請將網址設定回 LINE Developers：

### 1. 填寫 Webhook URL
1. 返回 **LINE Developers Console** 的 **Messaging API** 頁籤。
2. 找到 **Webhook URL** 區塊，點擊 **Edit**。
3. 填入您的部署網址加上 `/webhook` 路徑，例如：
   ```text
   https://你的網域.onrender.com/webhook
   ```
4. 點擊 **Save**。
5. 點擊 **Update** 後，點擊旁邊的 **Verify** (驗證) 按鈕。若顯示 **Success**，即代表 LINE 伺服器已成功與您的 Render 後端完成通訊！
6. ⚠️ **務必將「Use webhook」開關切換為「開啟 (On)」狀態**。

### 2. 停用 LINE 官方預設自動回覆（極重要！）
為了避免 LINE 官方帳號自帶的系統機器人與您的 Python 後端程式同時回覆，造成訊息衝突，請關閉預設功能：
1. 前往 **LINE Official Account Manager** 頁面（或在 LINE Developers 點擊 **LINE Official Account Manager** 連結）。
2. 進入您帳號的 **設定 (Settings)** -> **回應設定 (Response settings)**。
3. 進行以下調整：
   - **詳細設定** 中的 **自動回應訊息 (Auto-response messages)**：設為 **停用 (Disabled)**。
   - **詳細設定** 中的 **Webhook**：設為 **啟用 (Enabled)**。

---

## 🧪 測試 LINE Bot

一切設定完成後，您可以用手機進行測試了！

1. 在 LINE Developers Console 的 **Messaging API** 頁籤中，掃描頁面上的 **QR Code**，將您的聊天機器人加為 LINE 好友。
2. **測試身分問答**：
   - 輸入：`你是誰` 或 `你的學號是多少`
   - 預期回覆：`我是邱家育的機器人，學號是0126C033。`
3. **測試一般問題**：
   - 輸入：`基隆有什麼景點？` 或 `今天吃什麼？`
   - 預期回覆：`我目前還在學習中，之後可以回答更多問題。`
