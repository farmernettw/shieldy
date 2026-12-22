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
core/risk.py            跨事件、按操作者隔離的動態風險評估
core/incidents.py       跨防禦 Cog 的事件彙整與單一事件報告
core/notifications.py   共用告警投遞
core/recovery.py        可續跑的證據清理與復原工作日誌
core/settings.py        每個伺服器獨立的 JSON 設定
core/backups.py         頻道、身分組及 Permission Overwrites 本地備份／還原
core/texts.py           JSON 文案讀取器
core/ui.py              共用 Embed 與 Owner 檢查
locales/zh_TW.json      所有使用者可見文案
```

新增功能時，在 `cogs/` 新增 Python 模組，並提供 `async def setup(bot)`、呼叫 `await bot.add_cog(...)`。Bot 啟動時會自動載入此資料夾內所有 Python Cog。新增或修改 Discord 顯示文字時，請在 `locales/zh_TW.json` 增加欄位並用 `bot.texts.get("區段.欄位")` 讀取。Slash command 名稱與描述在註冊時載入 JSON；修改後重啟會同步更新。

防禦事件依訊息 Spam、外部 App 互動及伺服器 Bot／Audit Log 拆成不同 Cog。風險評分、事件總表與復原服務放在 `core/` 共用，避免每個 Cog 重複計分或重複執行處置。

JSON 文案採 UTF-8 格式。編輯時保留雙引號、逗號與 `{name}` 這類格式欄位；無效 JSON 會讓 Bot 在啟動時停止並顯示解析錯誤。

## Discord API 能力與限制

- **有權炸群 Bot：** 有 `VIEW_AUDIT_LOG` 時監聽 Audit Log Entry Create，依操作者與頻率告警。程式只會對短時間大量刪頻道、刪身分組、建頻道或建 Webhook 的可疑 Bot 執行面板選定處置；人類管理操作只告警，不自動處分。已刪除的頻道不能透過 API 還原，伺服器名稱／頭像也沒有可用的歷史快照復原機制。Audit Log attribution 受 Discord 傳遞與權限限制，需管理員複核。
- **無權炸群／User-installed Apps：** 使用者安裝的 App 可在使用者授權範圍內於伺服器執行命令，並可能產生公開互動回覆；App 的 Bot 不需是該伺服器成員。可觀察到的 Interaction metadata 含觸發者 user ID。本專案只處理 metadata 判定為 user installation 的互動回覆，同一 App 在 10 秒視窗達 5 次，或達 3 次且涉及 3 個頻道時才套用處罰；一般單次 Slash Command 不會直接被處分。達門檻時會嘗試刪除該 App 在偵測視窗中的所有訊息，並按設定處理觸發者；訊息刪除結果會彙整回報。無法保證涵蓋所有外部 App。
- **Spam：** 需要 Message Content privileged intent 才能比較訊息文字。依伺服器與來源分開計算頻率、完全重複及長訊息相似度。Low／Medium／High 可調；一般使用者預設禁言 10 分鐘，重複洗版的 Webhook 會刪除訊息並嘗試移除 Webhook。程式碼區塊不會特別解析，建議先在測試伺服器調整門檻。
- **處罰可設定：** `/panel` 可設定三類處罰與日誌頻道。預設 Spam 刪除訊息並 timeout 10 分鐘、無權炸群 Kick Interaction 觸發者、有權炸群 ban Bot 與邀請者。Spam 可選警告／timeout／kick／ban；無權炸群可選告警／kick 觸發者／ban 觸發者／ban 可識別 App ID；有權炸群可選告警／kick Bot／ban Bot／ban Bot 與邀請者。日誌預設送到私密初始化頻道，也能選擇其他文字頻道；選取時會檢查 Bot 的讀取、發送及 Embed 權限。每個伺服器各自保存選擇。ban Bot 與邀請者依賴 `bot_add` Audit Log；舊紀錄不存在、權限不足或 inviter 是 Guild Owner 時，邀請者封鎖可能無法完成。
- 有權炸群達門檻時，預設策略會先直接 Ban 可疑 Bot ID，再查找並 Ban 邀請者；處置結果之後才寫入日誌頻道。Bot 身分只依 Audit Log actor、已快取成員及 Bot 邀請者紀錄判定，不在緊急路徑呼叫 Member Fetch，避免額外 REST 延遲與 429。
- 核心防禦以每個 Guild／操作者的 8 秒行為關聯評分；刪除頻道與身分組另以 60 秒視窗累計，達 3 次即進入攻擊處置，人類操作者不需要同時執行三種事件。Bot 在 2 秒內建立至少 3 個頻道會達到緊急門檻；Bot 刪除未記錄為自己建立的頻道則立即進入封鎖流程。Bot 訊息在 5 秒內達 30 則，或達 15 則並伴隨跨 3 個頻道、重複內容或大量提及時，會進入攻擊處置。Guild Owner 與 `data/guilds.json` 中 `trusted_user_ids`／`trusted_role_ids` 指定的操作者只告警、不進入自動清理／復原，降低正常管理造成的誤判。
- 進入自動防禦後，Bot 會先封鎖已確認的攻擊 Bot；若來源為人類且有可操作的危險角色，會移除可管理的管理權限角色。接著依 Audit Log 證據清除攻擊者建立的頻道、角色與 Webhook，並刪除保留頻道中由該來源發送的最近 500 則訊息，再套用最近一份結構快照。未確認由該來源建立的資源不會因為名稱可疑而刪除。
- 確認攻擊後先直接 Ban 已知 Bot ID，不先呼叫可能被 429 限制的 Member Fetch；下一步先刪除 Audit Log 已確認的垃圾頻道／身分組，再恢復 `#logs`，最後才套用整份備份。Channel Create Gateway 若漏接，會以每伺服器串行、批次 Audit Log 查詢補做來源歸因。
- Bot 建立頻道的來源對照寫入每個伺服器的 `bot_created_channels` 設定；只有 Audit Log 可確認為同一 Bot 建立的頻道才視為該 Bot 自有。未記錄的頻道會按非自有頻道處理，因此首次觀測前已存在的 Bot 建立頻道也可能觸發快速封鎖。
- 啟用時及 Bot 重新連線後，會從近期 Audit Log 回填仍存在的 Bot 建立頻道。Bot 刪除非自己建立的頻道時，會先嘗試 Ban，再寫入設定、整理報告或啟動復原；懲處白名單仍優先，白名單來源只記錄而不封鎖。
- 已啟用伺服器每天保存一次本地結構快照，保留最近 12 個日版本。復原日誌在 `data/recovery/<guild_id>.json` 記錄各步驟、失敗與 Audit Log 證據；步驟成功後才標記完成，重啟後會從未完成步驟續跑。建立的角色／頻道 ID 對照會逐項落盤，避免復原中斷後重複建立。防禦報告會送至已選日誌頻道、還原的 `#logs`，若頻道不可用則嘗試私訊 Server Owner。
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
- `/panel` 的「編輯白名單」可輸入最多 100 個使用者或 Bot ID。白名單對象仍會參與事件偵測與日誌彙整，但 Spam、外部 App 洗版及 Bot Raid 不會刪訊息、禁言、踢出、封鎖或執行自動清理／復原；白名單邀請者也不會因 Bot Raid 被封鎖。待續跑的恢復工作若來源已列入白名單，會停止續跑並留下日誌。
- 初始化頻道按鈕：再次驗證 Owner，依序將各文字頻道 `@everyone` overwrite 的 `use_external_apps` 設為 deny，保留該 overwrite 的其他權限及其他角色／成員覆寫，最後回報成功與失敗數。
- Defense 設定以 Guild ID 個別持久化。
- 處罰策略、Spam 嚴格度與日誌頻道在 `/panel` 修改後立即套用；Spam timeout 預設 10 分鐘。`data/guilds.json` 保存每個 Guild 的處罰設定、日誌頻道與 Bot 邀請者 Audit Log 對照。
- 新加入伺服器時只發送一次安全初始化訊息，並把初始化訊息與頻道 ID 寫進本地設定。按下啟用按鈕後會先建立第一份結構備份，再把 `security-owner` 改名為 `logs`，最後才開啟防護。
- `/backup` 只允許 Server Owner 在已啟用伺服器使用；可更新本地備份或直接還原。備份位於 `data/backups/<guild_id>.json`，包含頻道類型、位置、分類、主要頻道設定、角色權限，以及角色／成員 Permission Overwrites。重建物件會取得新 ID，還原時會更新 ID 對照並把日誌頻道設定指向新頻道。
- `/clean bot_id:<User ID>` 只允許 Server Owner 在已啟用伺服器使用。命令會先讀取 Audit Log，只刪除能確認由指定 Bot 建立且目前仍存在的頻道；以最多 3 個並行刪除請求執行並回報成功／失敗數。需要 `View Audit Log` 與 `Manage Channels`。
- 同一 Bot 在 2 秒內建立至少 3 個頻道時，會走緊急處置並直接 Ban Bot ID，不先查邀請者或執行其他較慢的 REST 請求。此頻率訊號仍須 Audit Log 能及時提供操作者資料；操作者無法確認為 Bot 時不會冒險封鎖未知帳號。邀請者究責可再由 `/clean` 後續清理流程以外的既有處置設定處理。
- Discord 不提供已刪除頻道或身分組的原 ID 復活功能；還原會建立替代物件並重映射覆寫。訊息內容、Thread 歷史、成員與角色的指派關係、角色圖示不在此結構備份內；額外建立但不在備份裡的頻道／身分組不會被刪除。權限階級或 API 限制可能令部分項目還原失敗，面板會回報數量。
- 偵測到炸群 Bot 刪除目前日誌頻道時，Bot 會把該事件視為緊急門檻：先依處罰設定封鎖 Bot，再從本地備份重建日誌頻道，最後將處置與還原結果寫入新日誌頻道。若備份無法套用，會嘗試建立只有 Owner 與 Bot 可見的空白 `#logs`。
