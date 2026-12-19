# chemicloud 技能（化學雲／職安署 GHS 查詢＋廠商快報整合）

給 AI 代理用的技能資料夾（含 `SKILL.md`）。查環境部「化學雲」與職安署 GHS 網站，產出圖卡、SDS 重點卡、
廠商快報整合（應變摘要＋危害物質總表＋配置圖）。資料僅供勤務參考，勿外傳。

## 內容
```
chemicloud/
  SKILL.md                      代理使用說明
  README.md                     本檔（安裝）
  requirements.txt
  fonts/NotoSansTC-VF.ttf       圖卡用中文字型（SIL OFL 1.1，見 fonts/OFL.txt）
  scripts/                      chemicloud_query.py（CLI）與共用模組
```
不含任何帳密、登入 session 或快取。

## 安裝
1. Python 3.10 以上。建議用 venv：
   ```
   python3 -m venv ~/chemicloud-venv
   ~/chemicloud-venv/bin/pip install -r requirements.txt
   ```
2. 帳密（每個使用者用**自己的**帳號），兩種給法擇一：
   - 環境變數（例如代理平台的密鑰設定）：`CHEMICLOUD_ACCOUNT`、`CHEMICLOUD_PASSWORD`、`CHEMICLOUD_ID_NO`、
     `GHS_ACCOUNT`、`GHS_PASSWORD`。密鑰設定每個網站只有兩欄時，身分證字號接在化學雲帳號後面、中間空一格
     （`CHEMICLOUD_ACCOUNT="abc123 A123456789"`），不用另設 `CHEMICLOUD_ID_NO`。
   - 檔案：用 `setup` 從標準輸入建立（權限 600，不用手動複製範本）：
     ```
     ~/chemicloud-venv/bin/python scripts/chemicloud_query.py setup <<'EOF'
     化學雲帳號=abc123 A123456789
     化學雲密碼=...
     GHS帳號=...
     GHS密碼=...
     EOF
     ```
     產生 `~/.config/chemicloud/chemicloud_cred.json`（`account`／`password`／`id_no`）、`ghs_cred.json`、`config.json`。
   - GHS 帳號是職安署 GHS 網站「一般帳號登入」用的（可免費註冊）。
   - `config.json`：`default_city` 預設查詢縣市；`report_tag`／`report_prefix` 是快報在化學雲網站上的分類與名稱前綴。
3. 自我檢查：
   ```
   ~/chemicloud-venv/bin/python scripts/chemicloud_query.py doctor
   ```

## 檔案位置（可用環境變數改）
| 用途 | 預設 | 環境變數 |
|---|---|---|
| 帳密、config | `~/.config/chemicloud/`（環境變數優先） | `CHEMICLOUD_CONFIG_DIR` |
| GHS 快取（SDS，30 天） | `~/.cache/chemicloud/ghs_cache/` | `CHEMICLOUD_GHS_CACHE` |
| 登入 session、冷卻狀態 | `~/.cache/chemicloud_session.json`、`~/.cache/ghs_session.json` | — |
| 圖卡字型 | 同包 `fonts/NotoSansTC-VF.ttf` | `CHEMICLOUD_FONT` |

## 注意
- 化學雲「廠商快報」只能產製帳號轄區內、有運作量申報的廠商。
- 職安署 GHS 網站查太快會封鎖 IP 約 2～4 小時；程式已節流，被拒絕連線時會暫停 5 分鐘，不要硬查。
- 境外主機的 IP 可能連不上政府網站；`doctor` 會提示改用台灣的網路。
- 登入失敗會進入冷卻（化學雲 10 分鐘、GHS 30 分鐘），冷卻中不會再送登入，避免帳號被鎖。
