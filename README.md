# Discord 防炸群與伺服器安全 Bot

使用 Python、discord.py、uv 與 python-dotenv。此 Bot 對 Discord API 可觀測的事件提供輔助防護，不保證能完整偵測或阻止所有攻擊。

## 專案結構

```text
bot.py                  啟動程式、Intent、Cog 自動載入
cogs/setup.py           入群初始化與 External Apps 設定按鈕
cogs/panel.py           /panel 指令與面板互動元件
cogs/spam.py            使用者訊息頻率與相似內容偵測
cogs/external_apps.py   可觀察到的外部 User-installed App 互動防護
cogs/bot_raid.py        Bot 訊息洪水、Audit Log 威脅評估、限制與復原協調
cogs/backup.py          /backup 備份面板
cogs/clean.py           /clean 清理指定 Bot 建立的頻道
core/messages.py        文字正規化、相似度與分批清理
core/risk.py            跨事件、按操作者隔離的動態風險評估
core/incidents.py       跨防禦 Cog 的事件彙整與單一事件報告
core/notifications.py   共用告警投遞
core/recovery.py        可續跑的證據清理與復原工作日誌
core/settings.py        每個伺服器獨立的 JSON 設定
core/backups.py         頻道、身分組及 Permission Overwrites 本地備份／還原
core/texts.py           JSON 文案讀取器
core/ui.py              共用 Embed、Owner 檢查與確認操作
core/policy.py          白名單與 Bot Raid 處置判斷
locales/zh_TW.json      繁體中文介面文案
```

新增功能時，在 `cogs/` 新增 Python 模組，並提供 `async def setup(bot)`、呼叫 `await bot.add_cog(...)`。Bot 啟動時會自動載入此資料夾內所有 Python Cog。新增或修改 Discord 顯示文字時，請在 `locales/zh_TW.json` 增加欄位並用 `bot.texts.get("區段.欄位")` 讀取。Slash command 名稱與描述在註冊時載入 JSON；修改後重啟會同步更新。

防禦事件依訊息 Spam、外部 App 互動及伺服器 Bot／Audit Log 拆成不同 Cog。風險評分、事件總表與復原服務放在 `core/` 共用，避免每個 Cog 重複計分或重複執行處置。

JSON 文案採 UTF-8 格式。編輯時保留雙引號、逗號與 `{name}` 這類格式欄位；無效 JSON 會讓 Bot 在啟動時停止並顯示解析錯誤。

## Discord API 能力與限制

### Bot Raid 處置

在私密初始化頻道完成啟用後，使用伺服器擁有者帳號開啟 `/panel`。選單自動儲存，按鈕標示點擊後的動作。面板會提示缺少的伺服器權限和日誌頻道權限，實際執行仍受頻道覆寫及身分組階級限制。

| 選項 | 稽核事件與 Bot 訊息洪水達門檻後的行為 |
| --- | --- |
| 只告警 | 彙整事件，不踢出、封鎖、清理或還原。 |
| 踢出惡意 Bot | 嘗試踢出，失敗時記錄結果，不升級為封鎖。 |
| 封鎖惡意 Bot | 僅封鎖來源 Bot。 |
| 封鎖 Bot 與邀請者（預設） | 即時事件成功封鎖 Bot 後，從最近 100 筆 Bot 加入紀錄確認邀請者。找不到紀錄、邀請者是擁有者或在白名單內時會略過邀請者。 |

停用 Bot Raid 會停止此模組的新事件處置。重啟時會重新檢查目前設定，停用、只告警或豁免來源的未完成工作會結案。已送出的 Discord 操作無法撤回。只有即時事件會查核邀請者，復原日誌只續跑來源處置與清理。

### 偵測與復原

| 防護 | 觸發條件 | 處置 |
| --- | --- | --- |
| 防洗版 | 8 秒內 Low 至少 7 則中 6 則相似、Medium 5 則中 4 則、High 4 則中 3 則 | 清理相似訊息，並行執行面板所選處置。一般成員只因發言快不會受罰。 |
| 外部 App | 同伺服器、觸發者及 App 在 10 秒內達 5 則，或至少 3 則跨 3 個頻道 | 除只告警與白名單外，批次刪除並立即啟動懲處。60 秒內抑制同一處置的重複請求，仍清理達門檻的新訊息。 |
| Webhook | 防洗版門檻，或同一 Webhook 8 秒內達 15 則或 3 則實際大量提及 | 清理訊息，僅嘗試移除可確認屬於本伺服器的 Incoming Webhook。高流量通知整合可先將 Webhook ID 加入白名單。 |
| 新 Bot | 收到 bot_add 稽核事件，讀取實際成員權限，具有 Administrator 或至少兩項高風險權限 | 預設通知。可在 `/panel` 點選「高權限改踢出」。停用 Bot Raid、只告警、信任與白名單設定優先，不因授權範圍處罰邀請者。 |

- 高風險權限包括管理伺服器、身分組、頻道、Webhook、封鎖、踢出及大量提及。檢查的是加入當時的有效權限，無法得知邀請連結要求但未授予的權限。請在啟用自動踢出前先豁免合法管理 Bot。
- 相似度門檻依 Low、Medium、High 分別為 92%、82%、70%。先統一全半形、大小寫與空白並移除不可見格式字元。短於 5 字要求完全相同，較長內容採序列或相鄰字元對比對。空白訊息不互相匹配，附件僅以檔名及大小輔助判斷。需啟用 Message Content Intent。
- 外部 App 依 Discord 提供的使用者安裝互動資料辨識，無法保證涵蓋所有回覆。清理按頻道分組，每批最多 100 則，每個清理器最多並行 5 個請求，仍受 Discord 速率限制。
- 觸發 Bot Raid 自動處置時，依稽核證據並行刪除近期由來源 Bot 建立的頻道，保留初始化及指定日誌頻道。若來源身分組同級或更高，仍可嘗試清理 Bot 有權管理的資源。缺少管理頻道或管理訊息權限時，需伺服器擁有者介入。清理無法保證阻止對方持續新建頻道。
- **處罰可設定：** `/panel` 可設定三類處罰與日誌頻道。預設 Spam 刪除訊息並 timeout 10 分鐘、無權炸群 Kick Interaction 觸發者、有權炸群 ban Bot 與邀請者。Spam 可選警告／timeout／kick／ban；無權炸群可選告警／kick 觸發者／ban 觸發者／ban 可識別 App ID；有權炸群可選告警／kick Bot／ban Bot／ban Bot 與邀請者。日誌預設送到私密初始化頻道，也能選擇其他文字頻道；選取時會檢查 Bot 的讀取、發送及 Embed 權限。每個伺服器各自保存選擇。ban Bot 與邀請者依賴 `bot_add` Audit Log；舊紀錄不存在、權限不足或 inviter 是 Guild Owner 時，邀請者封鎖可能無法完成。
- 核心防禦以每個 Guild／操作者的 8 秒行為關聯評分；刪除頻道與身分組另以 60 秒視窗累計，達 3 次即進入攻擊處置，人類操作者不需要同時執行三種事件。Bot 在 2 秒內建立至少 3 個頻道會達到緊急門檻；Bot 刪除未記錄為自己建立的頻道則立即套用面板策略。Bot 訊息在 5 秒內達 30 則，或達 15 則並伴隨跨 3 個頻道、重複內容或大量提及時，會進入攻擊處置。Guild Owner 與 `data/guilds.json` 中 `trusted_user_ids`／`trusted_role_ids` 指定的操作者只告警、不進入自動清理／復原，降低正常管理造成的誤判。
- 除只告警外，達門檻後會嘗試限制來源。對已確認的 Bot 套用所選處置，對達到人類風險門檻的非豁免成員則嘗試移除可管理的危險身分組。信任身分組判定依賴可用的成員資料。
- 清理僅針對有證據的來源與資源。刪除或修改結構時才嘗試還原日誌頻道及快照，最後在各文字與語音頻道最近 500 則訊息中清理來源訊息。只有建立事件或訊息洪水時會略過結構還原。
- Bot 建立的頻道記錄於 `bot_created_channels`，啟用與啟動時從近期 Audit Log 回填。缺少建立紀錄時會視為非自有頻道。建議先使用只告警確認正常自動化操作的影響。
- 已啟用伺服器每天保存一次本地結構快照，保留最近 12 個歷史版本。復原日誌在 `data/recovery/<guild_id>_<actor_id>.json` 記錄各步驟、失敗與 Audit Log 證據；步驟成功後才標記完成，重啟後會從未完成步驟續跑。建立的角色／頻道 ID 對照會逐項落盤，避免復原中斷後重複建立。防禦報告會送至已選日誌頻道、已記錄的初始化頻道，若頻道不可用則嘗試私訊 Server Owner。
- 快照涵蓋伺服器名稱、圖示（成功讀取時）、部分可恢復伺服器設定、頻道結構及覆寫、角色權限。Discord 刪除的訊息與資源 ID 無法復活；角色成員指派、Thread 歷史、表情貼圖與無法讀取的圖示也無法由目前快照完整還原。權限階級、缺少權限或 API 失敗會留在復原日誌及結果回報中。
- Discord API rate limits 由 discord.py 的 HTTP handler 管理；External Apps 批次設定逐頻道執行並短暫間隔。大伺服器可能需要較久。

## 安裝與啟動

需求：Python 3.11+、[uv](https://docs.astral.sh/uv/)。

```sh
uv sync
cp .env.example .env
```

在 `.env` 設定 `DISCORD_TOKEN`，再啟動：

```sh
uv run python bot.py
```

設定會保存在 `data/guilds.json`，依 Guild ID 分開。`.env`、虛擬環境及執行資料都已加入 `.gitignore`。不要把 Token 寫進程式或日誌；若 Token 曾外洩，請到 Developer Portal 重新產生。

若登入顯示 `401 Unauthorized`，請到 Developer Portal > Bot 複製目前的 Bot Token 覆寫 `.env` 中的 `DISCORD_TOKEN`，不要加 `Bot ` 前綴。Token 若曾重設，舊值會立即失效。

## Developer Portal 設定

1. 建立 Application 與 Bot，將 Bot Token 放入 `.env`。
2. Bot > Privileged Gateway Intents：啟用 **Message Content Intent**。此功能需 Discord 核准／保留存取資格（依 App 規模與平台政策）。程式會啟用標準 `GUILDS` 與 `GUILD_MODERATION` intents；不需要 `Guild Members` 或 `Guild Presences`。
3. OAuth2 URL Generator 選 `bot` 與 `applications.commands` scopes。建議權限：**View Channels、Send Messages、Embed Links、Manage Channels、Manage Roles、Manage Messages、Manage Server、Moderate Members、Kick Members、Ban Members、View Audit Log、Manage Webhooks**。只授予實際需要者；Manage Channels／Manage Roles 用於備份還原與清理，Manage Server 用於恢復伺服器設定，Manage Webhooks 用於清理已確認的攻擊 Webhook，Manage Messages 用於垃圾訊息清理，Ban Members 用於限制已確認的攻擊 Bot。
4. Bot 角色需高於預期處置的 Bot 角色；Discord 角色階級限制仍適用。
5. 邀請入伺服器後，Bot 會建立 `#security-owner` 私密初始化頻道並同步 `/panel`。若 Bot 缺少 `Manage Channels`，無法建立頻道；缺少 `View Audit Log` 時不會收到 Audit Log 事件。

## 指令與操作

- `/panel`：只有 Server Owner 可開啟；每個按鈕及選單再次驗證 Owner 身分。面板訊息為 ephemeral。
- `/panel` 的「編輯白名單」可輸入最多 100 個使用者、Bot 或 Webhook ID。白名單對象仍會參與事件偵測與日誌彙整，但 Spam、外部 App 洗版及 Bot Raid 不會刪訊息、禁言、踢出、封鎖或執行自動清理／復原；白名單邀請者也不會因 Bot Raid 被封鎖。待續跑的恢復工作若來源已列入白名單，會停止續跑並留下日誌。
- 初始化頻道按鈕：再次驗證 Owner，依序將各文字頻道 `@everyone` overwrite 的 `use_external_apps` 設為 deny，保留該 overwrite 的其他權限及其他角色／成員覆寫，最後回報成功與失敗數。
- Defense 設定以 Guild ID 個別持久化。
- 處罰策略、Spam 嚴格度與日誌頻道在 `/panel` 修改後立即套用；Spam timeout 預設 10 分鐘。`data/guilds.json` 保存每個 Guild 的處罰設定、日誌頻道與 Bot 邀請者 Audit Log 對照。
- 新加入伺服器時只發送一次安全初始化訊息，並把初始化訊息與頻道 ID 寫進本地設定。按下啟用按鈕後會先建立第一份結構備份，再把 `security-owner` 改名為 `logs`，最後才開啟防護。
- `/backup` 只允許 Server Owner 在已啟用伺服器使用；可更新本地備份或確認後還原。備份位於 `data/backups/<guild_id>.json`，包含頻道類型、位置、分類、主要頻道設定、角色權限，以及角色／成員 Permission Overwrites。重建物件會取得新 ID，還原時會更新 ID 對照並把日誌頻道設定指向新頻道。
- `/clean bot_id:<User ID>` 只允許 Server Owner 在已啟用伺服器使用。命令會先讀取 Audit Log 並列出符合的頻道數量，確認後刪除指定 ID 建立且目前仍存在的頻道；以最多 3 個並行刪除請求執行並回報成功／失敗數。需要 `View Audit Log` 與 `Manage Channels`。
- Discord 不提供已刪除頻道或身分組的原 ID 復活功能；還原會建立替代物件並重映射覆寫。訊息內容、Thread 歷史、成員與角色的指派關係、角色圖示不在此結構備份內；額外建立但不在備份裡的頻道／身分組不會被刪除。權限階級或 API 限制可能令部分項目還原失敗，面板會回報數量。
- 還原備份及清理頻道需在 60 秒內確認。取消或逾時會保留現況。

## 驗證與部署

在專案根目錄執行離線測試，測試以暫存資料和模擬 Discord 事件運作。

```sh
uv run python -m unittest discover -s tests -v
```

部署前請在獨立測試伺服器驗收下列項目。

1. 確認初始化頻道僅授權對象可見，啟用後檢查第一份備份。以非擁有者確認管理指令會拒絕操作。
2. 使用 `/panel` 選擇只告警，重新開啟面板並重啟服務，確認選項及日誌目的地保留。
3. 檢查身分組階級、頻道覆寫與日誌投遞。在測試資料上驗證 `/backup` 及 `/clean` 的取消、逾時與確認流程。
4. 部署時以單一執行個體使用持久化的 `data/`。更新前備份資料，限制存取權限。若設定檔無法解析，程式會停止啟動，請檢查 JSON 或從備份還原。
