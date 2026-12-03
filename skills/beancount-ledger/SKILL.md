---
name: beancount-ledger
description: 在使用者的 beancount 帳本（fava）記帳與查帳。使用者給出支出、收入或轉帳（例如「9/24 晚餐 190（錢包）」、「今天早上 7 點早餐 80（錢包）」），問某天或某月花了多少，問帳本的帳戶、餘額或交易，或要求核准、修改、刪除交易時，先載入這個 Skill，再呼叫 beancount 的 MCP tool 或 curl。帳戶名稱找不到時也適用。
---

# 在 beancount 帳本記帳

你可以讀帳本、新增交易，並在使用者同意後更新或刪除未核准（`!`）的交易。新增的交易一律是 `!`（待核准）。已核准（`*`）的交易只有使用者能在 fava 網頁修改或刪除。分錄核准（`!` 改 `*`）只由使用者在 fava 網頁做，你不能呼叫核准的 API。

以使用者的語言回覆。使用者寫中文時，用繁體中文與台灣用語。

## 選擇路徑

兩條路徑的結果相同。讀花費、更新與刪除待核准交易只有 curl 路徑。讀帳戶的兩條路徑回應格式不同，見「讀回應」。

- 有 MCP tool `list_accounts`、`query`、`add_transaction`、`add_trade` 時，用 MCP tool。
- 沒有這些 tool 時，用 `curl`（8.3 以上）。每個 curl 都以下面這段開頭。curl 自己從環境變數讀取網址與 token，指令中不要寫 `$`，也不要印出 token。你看不到這兩個環境變數，但它們已經設定好。不要先檢查環境，也不要向使用者要網址或 token，直接執行 curl。只有 curl 回報 `Variable 'BEANCOUNT_...' import fail, not set` 時，才請使用者設定該變數。

  ```sh
  curl -sS --variable %BEANCOUNT_FAVA_URL --variable %BEANCOUNT_AGENT_TOKEN --expand-header 'Authorization: Bearer {{BEANCOUNT_AGENT_TOKEN}}'
  ```

| 動作 | MCP tool | 接在 curl 開頭之後 |
|---|---|---|
| 讀帳戶 | `list_accounts` | `-X POST -H 'Content-Type: application/json' -d '{}' --expand-url '{{BEANCOUNT_FAVA_URL}}/extension/AgentApi/accounts'` |
| 查交易 | `query`，參數 `query_string` | `-G --data-urlencode 'query_string=<BQL>' --expand-url '{{BEANCOUNT_FAVA_URL}}/api/query'` |
| 新增交易 | `add_transaction`，參數同右方 JSON | `-X POST -H 'Content-Type: application/json' -d '<JSON>' --expand-url '{{BEANCOUNT_FAVA_URL}}/extension/AgentApi/transactions'` |
| 記買進股票 | `add_trade`，參數同右方 JSON | `-X POST -H 'Content-Type: application/json' -d '<JSON>' --expand-url '{{BEANCOUNT_FAVA_URL}}/extension/AgentApi/trades'` |
| 讀一天的花費 | 沒有，有 MCP tool 時也用 curl | `-X POST -H 'Content-Type: application/json' -d '{"date": "2026-10-05"}' --expand-url '{{BEANCOUNT_FAVA_URL}}/extension/AgentApi/spending'` |
| 更新待核准交易 | 沒有，有 MCP tool 時也用 curl | `-X POST -H 'Content-Type: application/json' -d '<JSON>' --expand-url '{{BEANCOUNT_FAVA_URL}}/extension/AgentApi/update'` |
| 刪除待核准交易 | 沒有，有 MCP tool 時也用 curl | `-X POST -H 'Content-Type: application/json' -d '<JSON>' --expand-url '{{BEANCOUNT_FAVA_URL}}/extension/AgentApi/delete'` |

直接讀 curl 的 JSON 輸出，不要 pipe 到其他指令。不要送 PUT 或 DELETE 到 `/api/`，也不要開 fava 的網頁路徑。這些請求會得到 403。

## 記一筆帳

1. 查同一天、同金額的交易，例如 `SELECT date, flag, narration, account, position, links WHERE date = 2026-09-24 AND number = 190`。拆成多個費用時，以付款總額的負數查，例如 `number = -270.5`。
2. 查詢結果有同日同額的交易時，列出該交易並問使用者是否仍要新增。不要寫入。
3. 新增交易。帳戶由 fava 解析，不必先讀帳戶。
   - `source`：錢流出的帳戶，例如括號內的「錢包」。
   - `target`：錢流入的帳戶，例如「晚餐」。
   - `targets`：一張收據要拆成多個費用時，改送 `targets`，不送 `target` 與 `amount`。例如晚餐 190、幫人代墊的午餐 80.5，都由錢包付：`"targets": [{"account": "晚餐", "amount": "190"}, {"account": "代墊", "amount": "80.5"}]`。
     - 每一筆的 `account` 都必須是費用帳戶（`Expenses:` 開頭，或帳本設定的費用根），同一個帳戶只出現一次。
     - 不送總額。付款帳戶的金額由各筆加總而來。
     - 照使用者列出的順序送出。同一個 key 重送時順序不能改，否則會得到 409。
     - 最多 20 筆。
   - 選擇：只有一個帳戶時送 `target` 與 `amount`。錢流入的不是費用帳戶時（例如轉帳到另一個資產帳戶、收到的還款存進錢包），也送單一的 `target`，因為 `targets` 只接受費用帳戶。只有使用者明確要把一筆付款拆給多個費用時才送 `targets`。
   - 帳戶可以寫全名、完整的 `name-zh`，或 `name-zh` 的最後一段。照使用者的用詞送出，不要自己換成別的帳戶。
   - `date`：`YYYY-MM-DD`。使用者沒寫年份時用今年。
   - `time`：使用者給了時刻時，改送 `time`，格式是 RFC 3339 並帶 `+08:00`，例如 `2026-09-25T07:00:00+08:00`。`date` 與 `time` 只送一個。
   - `amount`：正數字串，最多兩位小數，例如 `"190"`。`targets` 每一筆的 `amount` 規則相同。
   - `narration`：使用者的描述，例如 `晚餐`。
   - `payee`：交易對象，例如代墊人。只有使用者提到時才送。
   - `tags`：字串陣列，只能用英數字與 `- _ / .`。中文要放 `meta`。只有使用者提到時才送。
   - `meta`：對帳註記，例如 `{"note": "還代墊"}`。只有使用者提到時才送。
   - `key`：每筆交易產生一個新的 key，只用英數字與 `- _ / .`，例如 `20260924-dinner-190-k3f9`。
   - 不要先送 `dry_run`。只有使用者要求預覽時才送 `"dry_run": true`。
4. 把回應中的 `entry` 原文給使用者看，並說明交易是 `!`，要由使用者在網頁核准。

一次記多筆時，每筆各自產生 key。查交易只做一次，查詢條件涵蓋所有日期。

## 記買進股票

使用者記一筆買進股票或 ETF（例如「今天買 <商品> <股數> 股，單價 <單價>，扣款 <總額>」）時，不用 `add_transaction`。它沒有股數與成本欄位，只能把一筆台幣轉進持倉帳戶，之後算不出持股與成本。改用 `add_trade`，或 curl 的 `trades`。

1. 先查帳本以前的買股交易是怎麼記的，例如 `SELECT date, narration, account, position WHERE narration ~ '買進' ORDER BY date DESC LIMIT 6`，找出持倉帳戶、商品代號（例如 `TWETF1`）與手續費帳戶。找不到時問使用者，不要猜。
2. 查同一天、同金額的交易，規則同「記一筆帳」的步驟 1 與 2，金額用付款總額的負數。
3. 送出：
   - `source`：付款帳戶，例如交割戶。使用者說的別稱照使用者的用詞送出。
   - `holdings`：持有股票的帳戶，不是費用帳戶。
   - `commodity`：商品代號，照步驟 1 查到的寫法。
   - `units`：股數，正整數字串，例如 `"1000"`。
   - `price`：每股單價，字串，最多 4 位小數，例如 `"100.5"`。股數乘單價必須剛好是最多兩位小數，不會被四捨五入。
   - `total` 或 `fee` 擇一：使用者給的是實際扣款總額時送 `total`，給的是手續費時送 `fee`。`total` 含手續費，手續費由伺服器算。不要自己用公式推算手續費；使用者沒給扣款總額與手續費時，先問。
   - `fees_account`：手續費大於 0 時必填，是費用帳戶，照步驟 1 查到的寫法。
   - `date` 或 `time`、`narration`、`payee`、`tags`、`meta`、`key`、`dry_run`：規則同 `add_transaction`。`date` 用成交日；使用者只說扣款日（T+2）時，問成交日。
4. 把回應中的 `entry` 原文給使用者看，說明交易是 `!`，要由使用者在網頁核准。

回應判讀同下表。`trades` 與 `add_transaction` 共用 key，同一個 key 不能用在兩邊。另外：

| 回應 | 意思與動作 |
|---|---|
| 422 `total_below_cost` | `total` 小於股數乘單價。問使用者實際扣款總額，不要自己調整。 |
| 422 `inexact_cost` | 股數乘單價超過兩位小數。確認單價與股數有沒有打錯，問使用者。 |
| 422 `total_or_fee` | `total` 與 `fee` 都送了或都沒送。只留一個重送，沿用同一個 key。 |
| 422 `expense_account`、`not_expense_account`、`same_account` | `holdings` 不能是費用帳戶，`fees_account` 要是費用帳戶，三個帳戶要不同。告訴使用者，列出相近的帳戶讓使用者選。不要自己換帳戶。 |
| 422 `currency_not_allowed`，`field` 是 `commodity` | 持倉帳戶的 `open` 沒有列這個商品。告訴使用者，問要用哪個持倉帳戶。 |

## 讀回應

| 回應 | 意思與動作 |
|---|---|
| 201 | 已寫入。給使用者看 `entry`。 |
| 200，`created` 為 false | 同一個 key 已經寫入過，帳本沒有變。告訴使用者這筆已存在。有 `dry_run` 時是預覽，沒有寫入。 |
| 409 `key_conflict` | 這個 key 已用在另一筆交易。不要換 key 重送，先問使用者。 |
| 422 `ambiguous_account` | `candidates` 列出候選帳戶。列出它們並問使用者要哪一個。 |
| 422 `unknown_account` 或 `invalid_account_name` | 找不到帳戶。讀帳戶清單，告訴使用者找不到哪個帳戶，並列出相近的帳戶。不要猜。 |
| 422 `not_expense_account` | `targets` 中的那個帳戶不是費用帳戶，`field` 指出是第幾筆，例如 `targets[1].account`。告訴使用者，並問要改成哪個費用帳戶，或把這筆另外以單一 `target` 記一筆。不要自己換帳戶。 |
| 422 `duplicate_account` | `targets` 中有兩筆是同一個帳戶（別名也算）。問使用者是否合併成一筆金額，不要自己合併。 |
| 422 `target_or_targets` | 同時送了 `targets` 與 `target` 或 `amount`。只留 `targets` 重送，沿用同一個 key。 |
| 422 `too_many` | `targets` 超過 20 筆。告訴使用者，問要怎麼分成多筆交易。 |
| 其他 422 | 依 `message` 修正該欄位後重送，沿用同一個 key。 |
| 503 `busy`、逾時或連線中斷 | 以同一個 key 與同樣的欄位重送一次。 |
| 401 | token 錯誤或沒有設定。請使用者檢查 `BEANCOUNT_AGENT_TOKEN`。 |
| 403 | 這個路徑不開放給 agent。不要換路徑重試。 |

帳戶清單：

- curl 的 `accounts`：全名在 `accounts[].account`，中文別名在 `accounts[].name_zh`，例如 `食物/晚餐`，沒有時是 `null`。清單包含沒有交易的帳戶，不含已關閉的帳戶。
- MCP 的 `list_accounts`：全名在 `data.accounts`，中文別名在 `data.account_details["<帳戶>"].meta["name-zh"]`。

MCP tool 回傳 `isError: true` 時，`structuredContent` 與上表的 body 相同。

不確定是否已寫入時（503、逾時、連線中斷），重送要沿用原來的 key 與完全相同的欄位。同一個 key 只會寫入一次。

## 查花費

使用者問某一天花了什麼、某天或那個月的費用合計、還有哪些花費待核准時，用讀花費的 curl，不要自己寫 BQL。這個端點不受其他請求的篩選條件影響，合計也已經算好。其他問題用 `query`，例如一段日期區間、某個帳戶的交易、餘額，以及記帳前查同日同額的交易。

body 只有 `date`，格式 `YYYY-MM-DD`。使用者沒寫年份時用今年。問「這個月」時送這個月的任一天，讀 `month`。

讀回應：

- `transactions`：那天有費用的交易，依帳本順序。只在資產與負債之間轉帳的交易不會列出。
  - `flag` 是 `!` 時是待核准，`*` 是已核准。
  - `expenses` 是費用的 posting，`funding` 是付款的 posting。
  - `name_zh` 是帳戶的中文名稱，沒有時是 `null`。回覆時優先用它。
- `month.total`：那個月每種幣別的費用淨額，包含待核准的交易，退款以負數抵減。`month.pending` 只算待核准的交易。
- `number` 是字串，以 posting 的幣別計，有匯率也不換算。不同幣別分開列，不要自己加總。
- `ledger_errors` 大於 0 時，帳本有錯誤，出錯的交易不會出現，合計可能不完整。告訴使用者，並請使用者到 fava 網頁檢查。
- `key`：交易的 `^ik-` link 去掉 `ik-` 的部分，通常就是新增交易時送出的 key。要跨次指同一筆交易時用它。沒有這種 link 的交易是 `null`。交易有多個 `^ik-` link 時（例如使用者在 fava 手動加上），只回字母排序最前的一個，所以不一定是當初送出的 key。用 `key` 找不到你記得的交易時，不要斷定交易不存在，改用 `query` 查 `links`。
- `id`：這筆交易目前這個版本的識別。交易改過、被分錄核准，或它在檔案中的位置改變後，`id` 就不同。不要記住 `id` 拿來指同一筆交易，每次更新或刪除前重新取得。
  - `spending` 只有費用摘要：沒有完整的 posting、`@` price、`tags`、`meta`、`links`，也不列轉帳與沒有手續費的買股。BQL 也不支援 `PRINT`。
  - 要 `id` 與完整內容時，用 `query` 執行 BQL。有 key 時用 `SELECT DISTINCT id, entry WHERE 'ik-<key>' IN links`。沒有 key、轉帳或沒有手續費的買股，用 `SELECT DISTINCT id, entry WHERE date = <YYYY-MM-DD>`，可再加 `narration`、`payee` 條件。
  - 查到的 `id` 與 `spending` 的 `id` 相同。`entry` 是完整的 `Transaction(...)`，含 `tags`、`links`、`meta`、`postings`、`price`、`cost`。
  - `entry` 是 beancount 解析、補金額與 booking 之後的結構，不是檔案原文。它沒有註解，也沒有原本的對齊。posting 的 meta 有 `__automatic__` 時，金額是 beancount 補上的。`update` 會用你送的欄位取代檔案中的原文。
  - 查不到唯一的一筆，或無法確定未改欄位的原值（例如有註解要保留）時，不要猜，也不要硬寫，請使用者到 fava 網頁處理。
  - 已刪除交易的 key 不可再用。新記一筆時一律產生新的 key。

剛新增交易或使用者剛核准後，讀到的資料可能還是之前的。數字看起來沒更新時，再讀一次。

| 回應 | 意思與動作 |
|---|---|
| 200 | 照上面讀。 |
| 422 `invalid_date` | 日期格式錯誤或不存在，例如 2 月 30 日。修正日期後重送。 |
| 422 `missing`、`unknown_field`、`invalid_body` | body 只能是 `{"date": "YYYY-MM-DD"}`。照這個形狀重送。 |
| 401 | token 錯誤或沒有設定。請使用者檢查 `BEANCOUNT_AGENT_TOKEN`。 |
| 403 | 用了 `POST` 以外的 method。只用 `POST`。 |

## 更新待核准交易

使用者要修改一筆 `!` 交易時用 curl 的 `update`。它以你送的欄位整筆取代那筆交易，原本的 `^ik-<key>` 與 `!` 保持不變。`*` 交易見「分錄核准與已核准交易」。

1. 用 `SELECT DISTINCT id, entry` 取得 `id` 與完整內容，查法見「查花費」的 `id`。查不到唯一的一筆時，列出候選問使用者是哪一筆。
2. 在對話中把交易的完整內容與要改的地方給使用者看，取得使用者的修改指示。以下內容整筆取代後會消失，有的話要明說：
   - `@` price。`update` 沒有對應的欄位。
   - 檔案中這筆交易的縮排註解。
3. 送出：
   - `id`：步驟 1 的 `id`，必填。
   - `key`：交易有 `^ik-` link 時一併送，用來確認是同一筆。
   - 其他欄位與新增交易相同，而且要送完整的新內容。沒送的 `payee`、`time`、`tags`、`meta` 會從交易消失。沒改的欄位照步驟 1 的 `entry` 填回。無法確定原值時不要猜，請使用者到 fava 網頁修改。
   - 不能改 link，不送 `links`。
4. 把回應的 `previous` 與 `entry` 給使用者看。之後要再指這筆交易時，用回應的 `id`；`id` 是 `null` 時重新查。

買股交易不能更新，回 409 `not_updatable`。做法見「刪除待核准交易」的重記。

## 刪除待核准交易

1. 同「更新待核准交易」的步驟 1，取得 `id` 與完整內容。
2. 在對話中把交易的完整內容給使用者看，確認要刪除這一筆。
3. 送出 `id`，交易有 `^ik-` link 時一併送 `key`。不接受其他欄位。
4. 告訴使用者已刪除，附上回應的 `entry`。

更新與刪除在 tars 中都要經過動作核准：Manual 模式下兩者都會出動作核准卡。Web Auto 模式下，`update` 若列在 `auto_subcommands` 就不再出卡；`delete` 在任何模式都出動作核准卡。

要改一筆買股交易時，先刪除再重記：

1. 用 `SELECT DISTINCT id, entry` 取得 `id` 與完整內容，並備齊新 `trades` 需要的欄位（見「記買進股票」）。
2. 在對話中把原交易給使用者看，取得使用者同意。
3. 送 `delete`，帶 `id` 與 `key`。成功後用新的 key 送 `trades`。
4. 這兩步不是一次完成的。`delete` 成功而 `trades` 失敗時，立刻告訴使用者「原交易已刪除，重記失敗」，附上原交易的完整內容，協助重記。不要自己吞掉錯誤。

刪除後重送得到 404 `not_found` 或 409 `stale` 時，用 `SELECT DISTINCT id, entry` 以 `'ik-<key>' IN links`，或以日期、金額、摘要查現況。不要用 `spending` 推斷轉帳或買股。把查到的結果告訴使用者，或請使用者到 fava 網頁確認。不要再刪別筆。

### 更新與刪除的回應

| 回應 | 意思與動作 |
|---|---|
| 200，`updated` 為 true | 已更新。`previous_id` 是舊版本的 `id`，`id` 是新版本的 `id`。`id` 是 `null` 時用 `spending` 或 `SELECT DISTINCT id, entry` 重查。 |
| 200，`updated` 為 false | 交易已是要求的內容，帳本沒有變。有 `dry_run` 時是預覽，沒有寫入。 |
| 200，`deleted` 為 true | 已刪除。 |
| 404 `not_found` | 帳本沒有帶這個 key 的交易。照上文查現況。 |
| 409 `stale` | 帳本上已不是你讀到的版本。重新讀 `spending` 與 `SELECT DISTINCT id, entry`，把現況給使用者看，再問使用者。 |
| 409 `approved` | 交易已分錄核准（`*`）。請使用者到 fava 網頁修改或刪除。 |
| 409 `not_pending` | flag 不是 `!`。請使用者到 fava 網頁處理。 |
| 409 `not_editable` | 交易由 plugin 產生或改寫，不是檔案中的原文。請使用者到 fava 網頁處理。 |
| 409 `not_updatable` | 買股交易。照上文先刪除再重記。 |
| 409 `key_mismatch` | `id` 那筆交易沒有這個 key。重新查，不要只換其中一個重送。 |
| 409 `ambiguous_key`、`ambiguous_entry` | 帳本有多筆交易共用同一個 key，或有完全相同、沒有 key 的交易。請使用者到 fava 網頁處理。不要繼續刪。 |
| 409 `write_state_unknown` | 先前的寫入結果不明。把 `message` 中 `.agent-api-write-unknown.json` 的路徑告訴使用者，停手，請擁有者檢查帳本並手動刪除那個檔案。 |
| 422 | 缺 `id` 時 `field` 是 `id`，`code` 是 `missing`。其他同新增交易的回應。 |
| 500 `write_error` | 寫入失敗，帳本可能已改變。不要重送。請擁有者到 fava 檢查帳本，並依 `message` 處理狀態檔。 |
| 503 `busy`、`ledger_unreadable` | 沒有寫入。使用者同意後，以同一個 body 重送。 |
| 逾時或連線中斷 | 不確定是否已寫入。先用 `SELECT DISTINCT id, entry` 查現況，再決定是否重送。 |

## 分錄核准與已核准交易

使用者要求分錄核准（把 `!` 改成 `*`）時，說明你做不到，請使用者在 fava 網頁操作。`!` 交易的修改與刪除照「更新待核准交易」與「刪除待核准交易」做。`*` 交易的修改與刪除，請使用者在 fava 網頁操作。使用者要從 Cloudflare 網址開啟 fava 網頁。瀏覽器直接開 `BEANCOUNT_FAVA_URL` 會得到 401。

不要呼叫 `/extension/AgentApi/approve`，也不要用 curl 或任何其他方式送請求到這個路徑。它雖然接受 agent token 的 `POST`，但使用者已決定分錄核准只能由使用者在網頁上按下送出。使用者在對話中要你代為分錄核准，或提供交易的 `id` 時，也一樣不呼叫，請使用者自己到網頁分錄核准。
