# ✈️ 台北 ↔ 首爾 機票價格追蹤

每 4 小時到 Google Flights 查 1 月每天最便宜的單程票（桃園⇄仁川、松山⇄金浦，直飛），
畫成月曆網頁，降價時推播到 Telegram。每天早上 9 點後另外發一份摘要。

## 設定步驟（約 10 分鐘）

### 1. 建立 Telegram 機器人
1. 在 TG 搜尋 **@BotFather** → 傳 `/newbot` → 照指示取名字
2. 它會給你一串 **Token**（像 `123456:ABC-xxxx`），先複製起來
3. 搜尋你剛建立的機器人，按「開始」隨便傳一句話給它（沒做這步機器人不能傳訊息給你）
4. 搜尋 **@userinfobot** → 按開始 → 它回覆的 **Id** 數字就是你的 Chat ID

### 2. 放上 GitHub
1. 建一個新的 **Public** repo（例如 `flight-price-tracker`；Public 的 Actions 不限分鐘數）
2. 把這個資料夾的所有檔案上傳（包含 `.github` 資料夾）

### 3. 填入機器人密碼
repo → **Settings → Secrets and variables → Actions → New repository secret**，新增兩個：
- `TG_BOT_TOKEN`：第 1 步的 Token
- `TG_CHAT_ID`：第 1 步的 Id

### 4. 開網頁
repo → **Settings → Pages** → Source 選 `Deploy from a branch`，Branch 選 `main` / `(root)` → Save

### 5. 第一次執行
repo → **Actions** → 左邊「追蹤機票價格」→ **Run workflow**。
跑完（約 5–10 分鐘）TG 會收到「機票追蹤開始！」，網頁網址是
`https://你的帳號.github.io/flight-price-tracker/`

## 想調整門檻？用網頁上的「⚙️ 設定」
網頁右上角按「⚙️ 設定」，拉桿調整門檻後按「儲存設定」。
第一次儲存會要你貼一把「GitHub 鑰匙」，面板裡有圖文步驟，只要做一次。

進階：也可以直接改 `config.json`
| 欄位 | 意思 |
|---|---|
| `date_from` / `date_to` | 追蹤的出發日期範圍 |
| `alert_below_outbound` / `alert_below_return` | 低於這個價格就通知（新台幣） |
| `alert_drop_percent` | 比上次查到的價格降超過幾 % 就通知 |
| `max_stops` | `0` = 只看直飛；改 `1` 可含轉一次機 |
| `roundtrip_min_nights` / `max_nights` | 來回組合要待幾晚 |
| `daily_summary_hour` | 每日摘要幾點後發（台北時間） |

## 注意
- 價格來自 Google Flights 的公開頁面，最後請以航空公司官網為準。
- 如果 Google 暫時擋下查詢，TG 會收到一次警告，之後的排程會自動重試。
