# agent API 參考

本文列出 guard 的規則、agent 可以呼叫的端點、欄位與回應碼。架構與部署步驟見 [agent-api.md](agent-api.md)。

下文的 `<bfile>` 是 ledger 的 URL slug，例如 `beancount`。

## 環境變數

fava container 讀取這些變數。

| 變數 | 值 | 說明 |
|---|---|---|
| `BEANCOUNT_FILE` | `/ledger/main.beancount` | ledger 主檔的絕對路徑。多個檔以 `:` 分隔。 |
| `AGENT_API_TOKEN_FILE` | `/run/secrets/agent-token` | agent token 檔的路徑。檔案讀不到或是空的時，container 停止。 |
| `CF_ACCESS_TEAM_DOMAIN` | `https://<team>.cloudflareaccess.com` | JWT 的 `iss` 必須等於這個值。公鑰從 `<值>/cdn-cgi/access/certs` 取得。 |
| `CF_ACCESS_AUD` | `<aud-tag>` | JWT 的 `aud` 必須等於這個值。 |
| `FAVA_HOST` | `0.0.0.0` | fava 監聽的位址。image 的預設值是 `0.0.0.0`，port 固定是 5000。 |
| `AGENT_API_WRITE_STATE_FILE` | `/ledger/.agent-api-write-unknown.json` | `update` 與 `delete` 的狀態檔路徑。不設定時是主檔所在目錄的 `.agent-api-write-unknown.json`。見 `update` 與 `delete` 的寫入。 |

至少要設定 `AGENT_API_TOKEN_FILE`，或同時設定兩個 `CF_ACCESS_*` 變數。只設定一個 `CF_ACCESS_*` 變數時，container 停止。

Agent 這一端讀取 `BEANCOUNT_AGENT_TOKEN`（token 的值）與 `BEANCOUNT_FAVA_URL`（例如 `http://192.168.2.11:5656/beancount`）。

## 憑證與路徑規則

guard 對每個請求依這個順序判斷。

```mermaid
flowchart TD
    Req["請求"] --> Bearer{"Authorization: Bearer<br>等於 token 檔的內容？"}
    Bearer -->|是| AgentRule{"method 與路徑<br>符合 agent 規則？"}
    Bearer -->|否| JWT{"Cf-Access-Jwt-Assertion<br>是有效的 JWT？"}
    JWT -->|是| Pass["交給 fava"]
    JWT -->|否| R401["401 Unauthorized"]
    AgentRule -->|是| Pass
    AgentRule -->|否| R403["403 Forbidden"]
```

有效的 JWT 符合這些條件。fava 不讀 `CF_Authorization` cookie。

- 簽章是 RS256，`kid` 是 team 公鑰中的一把。
- `aud` 等於 `CF_ACCESS_AUD`，`iss` 等於 `CF_ACCESS_TEAM_DOMAIN`。
- `exp` 還沒到。

| 身分 | method | 路徑 | 結果 |
|---|---|---|---|
| 瀏覽器 | 全部 | 全部 | 交給 fava |
| agent | `GET` | `/<bfile>/api/query`，`query_string` 不是唯讀查詢 | `403 Forbidden` |
| agent | `GET` | `/<bfile>/api/<endpoint>` | 交給 fava |
| agent | `POST` | `/<bfile>/extension/AgentApi/<endpoint>` | 交給 extension |
| agent | 全部 | `/<bfile>/extension/AgentApi/mcp` | 交給 extension |
| agent | 其他 | 其他 | `403 Forbidden` |

`<endpoint>` 是一段路徑，不含 `/`。401 的 header 有 `WWW-Authenticate: Bearer realm="fava"`。401 與 403 的 body 是純文字的狀態列。

唯讀查詢是去掉前後空白後以 `SELECT`、`BALANCES`、`JOURNAL` 或 `PRINT` 開頭的字串。關鍵字不分大小寫，後面不能緊接字母、數字、`_` 或 `.`。同一個請求帶多個 `query_string` 時，每個都要符合，否則 guard 回 403，請求不會交給 fava。沒有 `query_string` 時照常交給 fava，由 fava 回錯誤。瀏覽器的請求不做這項檢查。

## fava 的 GET 端點

fava 1.30.16 的 GET 端點都開放給 agent：`account_report`、`balance_sheet`、`changed`、`commodities`、`context`、`documents`、`errors`、`events`、`extract`、`help`、`imports`、`income_statement`、`journal`、`journal_page`、`ledger_data`、`narration_transaction`、`narrations`、`options`、`payee_accounts`、`payee_transaction`、`query`、`source`、`source_slice`、`statistics`、`trial_balance`。

`GET /api/source` 回傳 ledger 檔的全文，所以持有 token 的人可以讀整本帳。Skill 只用 `ledger_data` 與 `query`。

| 用途 | 請求 | 回應中要讀的欄位 |
|---|---|---|
| 讀帳戶 | `GET /<bfile>/api/ledger_data` | `data.accounts` 是帳戶全名。`data.account_details["<帳戶>"].meta["name-zh"]` 是中文別名。 |
| 查交易 | `GET /<bfile>/api/query?query_string=<BQL>` | `data.rows` 與 `data.types`。`PRINT` 的結果是 `data.contents` 文字。只接受 `SELECT`、`BALANCES`、`JOURNAL`、`PRINT`，其他敘述回 403。 |
| 查帳本錯誤 | `GET /<bfile>/api/errors` | `data` 是錯誤清單。 |

fava 的 PUT 與 DELETE 端點對 agent 回 403：`PUT` 的 `add_document`、`add_entries`、`attach_document`、`format_source`、`move`、`source`、`source_slice`、`upload_import_file`，以及 `DELETE` 的 `document`、`source_slice`。

## `POST /<bfile>/extension/AgentApi/transactions`

新增一筆交易。錢從 `source` 流到 `target`；一張收據要拆成多個費用時，改用 `targets` 列出每個帳戶與金額。body 是 JSON 物件，`Content-Type` 是 `application/json`。

### 欄位

| 欄位 | 必填 | 型別 | 規則 |
|---|---|---|---|
| `source` | 是 | string | 錢流出的帳戶。可以是帳戶全名、完整的 `name-zh`，或 `name-zh` 以 `/` 分段的最後一段。 |
| `target` | `target` 加 `amount`，與 `targets` 擇一 | string | 錢流入的帳戶。格式同 `source`。 |
| `amount` | `target` 加 `amount`，與 `targets` 擇一 | string | `[0-9]{1,15}(\.[0-9]{1,2})?`，大於 0。 |
| `targets` | `target` 加 `amount`，與 `targets` 擇一 | 物件陣列 | 1 到 20 筆，每筆是 `{"account", "amount"}`，兩個欄位都必填，不接受其他欄位。`account` 的格式同 `source`，必須是費用帳戶（根名稱等於 `option "name_expenses"`，預設 `Expenses`），`amount` 的規則同 `amount`。同一個帳戶只能出現一次。 |
| `key` | 是 | string | `[A-Za-z0-9\-_/.]+`。寫成 link `^ik-<key>`。 |
| `date` | `date` 與 `time` 擇一 | string | `YYYY-MM-DD`。 |
| `time` | `date` 與 `time` 擇一 | string | RFC 3339，要有時區，例如 `2026-09-25T07:00:00+08:00`。fava 換算成 `Asia/Taipei` 的日期，並加上 metadata `time: "07:00:00"`。 |
| `currency` | 否 | string | 預設是第一個 `operating_currency`。`source` 與每個 `target` 都必須接受這個幣別。 |
| `narration` | 否 | string | 說明，例如品名。預設是空字串。不能有 Unicode 類別 `Cc`、`Cs`、`Zl`、`Zp` 的字元。 |
| `payee` | 否 | string | 交易對象，例如店家或代墊人。規則同 `narration`。空字串等於沒有 payee。 |
| `tags` | 否 | string 陣列 | 每個 tag 只能用 `[A-Za-z0-9\-_/.]`，不含 `#`。重複的 tag 只寫一次。beancount 不接受中文 tag。 |
| `meta` | 否 | 物件，值是 string | 交易的 metadata，例如 `{"note": "還代墊"}`。key 是 `[a-z][a-zA-Z0-9\-_]*`。`time`、`filename`、`lineno` 是保留的 key。值的規則同 `narration`。 |
| `dry_run` | 否 | boolean | `true` 時回傳交易文字，不寫入。 |

其他規則：

- 不接受上表以外的欄位。`links` 不開放，`^ik-<key>` 是唯一的 link。
- 日期不能晚於 `Asia/Taipei` 的今天加 366 天。
- 帳戶在該日期必須是開啟的。開帳日不能晚於該日期。帳戶有關帳日時，關帳日不能早於該日期。
- `source` 與 `target`（或 `targets` 中的任何帳戶）不能是同一個帳戶。
- `targets` 中的帳戶以別名解析後不能重複，例如「晚餐」與 `Expenses:Food:Dinner` 算同一個。
- `targets` 只接受費用帳戶，所以拆分的每一筆都會出現在 `POST spending`。要記到其他帳戶（例如轉帳到資產帳戶）時，用單一的 `target`，它不限帳戶種類。

### 寫入的交易

交易一律是 `!` flag。`target` 是正數，`source` 是負數。用 `targets` 時，費用 posting 依請求的順序排列，最後是 `source`，金額是所有 `targets` 的加總取負號；不另外傳總額。tag 依字母排序。metadata 依 key 排序，包含 `time`。

以測試用的 ledger 為例，「錢包」是 `Assets:TW:Cash`，「晚餐」是 `Expenses:Food:Dinner`。

請求：

```json
{
  "date": "2026-09-24",
  "source": "錢包",
  "target": "晚餐",
  "amount": "190",
  "payee": "小明",
  "narration": "手機",
  "tags": ["reimburse", "family"],
  "meta": {"via": "line-pay", "note": "還代墊"},
  "key": "r1"
}
```

寫入的交易：

```beancount
2026-09-24 ! "小明" "手機" #family #reimburse ^ik-r1
  note: "還代墊"
  via: "line-pay"
  Expenses:Food:Dinner                                  190 TWD
  Assets:TW:Cash                                       -190 TWD
```

以 `"tags": ["family", "reimburse", "family"]` 與 `"meta": {"note": "還代墊", "via": "line-pay"}` 重送同一個 key，回 200 與同一筆交易。只送 `"tags": ["reimburse"]` 則回 409。

拆成多個費用的請求，「公務/午餐」是 `Expenses:Work:Lunch`：

```json
{
  "date": "2026-09-24",
  "source": "錢包",
  "targets": [
    {"account": "晚餐", "amount": "190"},
    {"account": "公務/午餐", "amount": "80.5"}
  ],
  "narration": "收據",
  "key": "s1"
}
```

寫入的交易：

```beancount
2026-09-24 ! "收據" ^ik-s1
  Expenses:Food:Dinner                                  190 TWD
  Expenses:Work:Lunch                                  80.5 TWD
  Assets:TW:Cash                                     -270.5 TWD
```

### 處理順序與冪等

```mermaid
flowchart TD
    Start["POST transactions"] --> Lock{"10 秒內取得寫入鎖？"}
    Lock -->|否| R503["503 busy"]
    Lock -->|是| Reload["重新載入 ledger"]
    Reload --> Parse{"欄位與帳戶有效？"}
    Parse -->|否| R422["422 與 error.code"]
    Parse -->|是| Exists{"ledger 已有 ^ik-&lt;key&gt;？"}
    Exists -->|有，交易文字相同| R200["200 created: false"]
    Exists -->|有，交易文字不同| R409["409 key_conflict"]
    Exists -->|沒有| Dry{"dry_run？"}
    Dry -->|是| R200D["200 dry_run: true"]
    Dry -->|否| Write["寫入 default-file"] --> R201["201 created: true"]
```

比較交易文字時不比較 flag，所以已核准成 `*` 的交易也算相同。tag 與 metadata 已排序，所以重送時欄位的順序不影響結果。`targets` 不排序：以同一個 key 重送時，`targets` 的順序不同就是不同的交易，回 409。

使用者在 fava 核准時如果同時修改了交易（例如 narration、tag 或 metadata），之後以同一個 key 重送會得到 409。

fava 寫入前不檢查整本帳。201 的 `errors` 是寫入前後 fava 的錯誤數量，兩者不同時要檢查帳本。

### 回應

| 狀態 | body | 意思 |
|---|---|---|
| 201 | `{"created": true, "link", "entry", "errors": {"before", "after"}}` | 已寫入。`entry` 是交易文字。 |
| 200 | `{"created": false, "link", "entry"}` | 同一個 key 已有相同的交易，沒有寫入。 |
| 200 | `{"created": false, "dry_run": true, "link", "entry"}` | 預覽，沒有寫入。 |
| 409 | `{"error": {...}, "entry"}` | `code` 是 `key_conflict`。這個 key 已用在另一筆交易。`entry` 是既有交易的文字。 |
| 422 | `{"error": {...}}` | 請求不符合規則。`code` 見下表。 |
| 503 | `{"error": {...}}` | `code` 是 `busy`。另一筆寫入還沒完成。以同一個 key 重送。 |
| 401 | `401 Unauthorized` | 沒有憑證或憑證無效。 |
| 403 | `403 Forbidden` | 這個身分不能用這個 method 或路徑。 |

`error` 物件一律有 `field`、`code`、`message`、`candidates` 四個欄位。`candidates` 只在 `ambiguous_account` 時有內容。`message` 說明怎麼修正。

| 422 的 `code` | `field` | 原因 |
|---|---|---|
| `invalid_body` | 空字串 | body 不是 JSON 物件。 |
| `unknown_field` | 該欄位，例如 `targets[0].note` | 不接受的欄位。 |
| `invalid_type` | 該欄位，例如 `targets[0]`、`targets[1].amount` | 型別錯誤。`dry_run` 要是 boolean，`tags` 要是 string 陣列，`meta` 要是值為 string 的物件，`targets` 要是物件陣列，其他要是 string。 |
| `missing` | 該欄位，例如 `target`、`targets[0].amount` | 缺少必填欄位、`targets` 是空陣列，或 ledger 沒有 `operating_currency` 且請求沒有 `currency`。`target`、`amount` 與 `targets` 都沒送時，`field` 是 `target`。 |
| `target_or_targets` | `target` 或 `amount` | 同時送了 `targets` 與 `target` 或 `amount`。 |
| `too_many` | `targets` | 超過 20 筆。 |
| `invalid_key` | `key` | key 有不允許的字元。 |
| `date_or_time` | `date` | `date` 與 `time` 都有或都沒有。 |
| `invalid_date` | `date` | 不是 `YYYY-MM-DD` 或不是有效日期。 |
| `invalid_time` | `time` | 不是帶時區的 RFC 3339。 |
| `date_out_of_range` | `date` 或 `time` | 日期晚於今天加 366 天。 |
| `invalid_amount` | `amount` 或 `targets[<n>].amount` | 格式錯誤、超過兩位小數或不大於 0。 |
| `invalid_currency` | `currency` | 不是幣別代碼。 |
| `invalid_narration` | `narration` | 有換行或控制字元。 |
| `invalid_payee` | `payee` | 有換行或控制字元。 |
| `invalid_tag` | `tags` | tag 是空字串，或有 `[A-Za-z0-9\-_/.]` 以外的字元。 |
| `invalid_meta_key` | `meta` | key 不符合 `[a-z][a-zA-Z0-9\-_]*`。 |
| `reserved_meta_key` | `meta` | key 是 `time`、`filename` 或 `lineno`。 |
| `invalid_meta_value` | `meta` | 值有換行或控制字元。 |
| `invalid_account_name` | `source`、`target` 或 `targets[<n>].account` | 不是別名，也不是有效的帳戶名稱。 |
| `unknown_account` | `source`、`target` 或 `targets[<n>].account` | 帳戶名稱有效，但 ledger 沒有開這個帳戶。 |
| `ambiguous_account` | `source`、`target` 或 `targets[<n>].account` | 別名符合多個帳戶，`candidates` 列出它們。 |
| `account_not_open` | `source`、`target` 或 `targets[<n>].account` | 日期早於開帳日。 |
| `account_closed` | `source`、`target` 或 `targets[<n>].account` | 日期晚於關帳日。 |
| `same_account` | `target` 或 `targets[<n>].account` | 與 `source` 是同一個帳戶。 |
| `duplicate_account` | `targets[<n>].account` | 這個帳戶已在前面的 `targets` 出現過。 |
| `not_expense_account` | `targets[<n>].account` | 帳戶的根名稱不是 `option "name_expenses"`。 |
| `currency_not_allowed` | `currency` | 帳戶不接受這個幣別。 |

## `POST /<bfile>/extension/AgentApi/trades`

新增一筆買進股票的交易。股票以成本記進 `holdings`，手續費記進 `fees_account`，`source` 付出股款加手續費。一般的轉帳與費用用 `transactions`，它沒有股數與成本。body 是 JSON 物件，`Content-Type` 是 `application/json`。

### 欄位

| 欄位 | 必填 | 型別 | 規則 |
|---|---|---|---|
| `source` | 是 | string | 付款的帳戶，例如交割戶。格式同 `transactions` 的 `source`。 |
| `holdings` | 是 | string | 持有股票的帳戶。格式同 `source`。不能在 `option "name_expenses"` 的根底下。帳戶的 `open` 有列出幣別時，`commodity` 必須在其中；沒有列出時不限制。 |
| `commodity` | 是 | string | 股票的商品代號，例如 `TWETF1`。格式同 beancount 的幣別代碼（大寫英數字，可含 `'._-`），不能與 `currency` 相同。 |
| `units` | 是 | string | 股數。`[1-9][0-9]{0,11}`，正整數。 |
| `price` | 是 | string | 每股單價。`[0-9]{1,9}(\.[0-9]{1,4})?`，大於 0。 |
| `total` | `total` 與 `fee` 擇一 | string | `source` 實際付出的總額，含手續費。`[0-9]{1,15}(\.[0-9]{1,2})?`，不能小於股款。手續費是 `total` 減去股款。 |
| `fee` | `total` 與 `fee` 擇一 | string | 只有手續費。格式同 `total`，可以是 `"0"`。`source` 付出股款加 `fee`。 |
| `fees_account` | 手續費大於 0 時必填 | string | 記手續費的費用帳戶。格式同 `source`，根名稱必須等於 `option "name_expenses"`。手續費是 0 時可以不送，送了仍會檢查。 |
| `key` | 是 | string | 規則同 `transactions`。與 `transactions` 共用同一組 `^ik-<key>` link，所以同一個 key 不能一邊記一般交易、一邊記買進。 |
| `date` | `date` 與 `time` 擇一 | string | 成交日，`YYYY-MM-DD`。規則同 `transactions`。 |
| `time` | `date` 與 `time` 擇一 | string | 規則同 `transactions`。 |
| `currency` | 否 | string | 成本、手續費與付款的幣別。預設是第一個 `operating_currency`。`source` 必須接受這個幣別；有手續費時 `fees_account` 也要。 |
| `narration`、`payee`、`tags`、`meta`、`dry_run` | 否 | | 規則同 `transactions`。 |

其他規則：

- 不接受上表以外的欄位。
- 股數乘單價必須剛好是最多兩位小數，且整數部分最多 15 位。不會四捨五入，否則成本與付款會差一個零頭，交易就不平衡。
- `source`、`holdings` 與（有送時）`fees_account` 必須是三個不同的帳戶，別名解析後也算。
- 帳戶在成交日必須是開啟的，規則同 `transactions`。

### 寫入的交易

交易一律是 `!` flag。第一條是 `holdings`，股數加成本 `{單價 幣別, 成交日}`。手續費大於 0 時第二條是 `fees_account`。最後一條是 `source`，金額是股款加手續費取負號。成本日期是成交日，所以經核准與重新載入後，交易文字不變。三條相加為零。tag 與 metadata 的排序同 `transactions`。

請求（測試用的虛構帳戶；「交割戶」是 `Assets:Broker:Settlement` 的 `name-zh` 最後一段）：

```json
{
  "date": "2026-09-24",
  "source": "交割戶",
  "holdings": "Assets:Broker:Holdings",
  "commodity": "TWETF1",
  "units": "1000",
  "price": "100.5",
  "total": "100643",
  "fees_account": "Expenses:Investing:Fees",
  "key": "t1"
}
```

寫入的交易：

```beancount
2026-09-24 ! ^ik-t1
  Assets:Broker:Holdings                               1000 TWETF1 {100.5 TWD, 2026-09-24}
  Expenses:Investing:Fees                               143 TWD
  Assets:Broker:Settlement                          -100643 TWD
```

改送 `"fee": "143"` 而不送 `total`，寫入同一筆交易，以同一個 key 重送也回 200。`"fee": "0"` 時不寫手續費那條，`source` 付 `-100500 TWD`。

### 處理順序與回應

處理順序、冪等與回應的狀態碼都和 `transactions` 相同：同一個 key 與相同的交易文字回 200 `created: false`，不同的交易回 409 `key_conflict`，`dry_run` 回預覽，另一筆寫入未完成回 503 `busy`。201 的 `errors` 是寫入前後 fava 的錯誤數量。

422 的 `code`，`transactions` 已列的（`invalid_body`、`unknown_field`、`invalid_type`、`missing`、`invalid_key`、`date_or_time`、`invalid_date`、`invalid_time`、`date_out_of_range`、`invalid_currency`、`invalid_narration`、`invalid_payee`、`invalid_tag`、`invalid_meta_key`、`reserved_meta_key`、`invalid_meta_value`、`invalid_account_name`、`unknown_account`、`ambiguous_account`、`account_not_open`、`account_closed`、`same_account`、`not_expense_account`、`currency_not_allowed`）意思相同，另有：

| 422 的 `code` | `field` | 原因 |
|---|---|---|
| `total_or_fee` | `total` | `total` 與 `fee` 都有或都沒有。 |
| `invalid_commodity` | `commodity` | 不是商品代號，或與 `currency` 相同。 |
| `invalid_units` | `units` | 不是最多 12 位的正整數。 |
| `invalid_price` | `price` | 格式錯誤、超過 4 位小數、整數超過 9 位或不大於 0。 |
| `inexact_cost` | `price` | 股數乘單價超過兩位小數或超過 15 位整數。 |
| `invalid_amount` | `total` 或 `fee` | 格式錯誤、超過兩位小數，或加總超過 15 位整數。 |
| `total_below_cost` | `total` | `total` 小於股數乘單價。 |
| `expense_account` | `holdings` | 持倉帳戶在費用帳戶的根底下。 |

`missing` 的 `field` 另可能是 `holdings`、`commodity`、`units`、`price` 或 `fees_account`（手續費大於 0 卻沒送）。`same_account` 的 `field` 是 `holdings` 或 `fees_account`。`currency_not_allowed` 的 `field` 是 `commodity`（持倉帳戶有列出幣別，但不含這個商品）或 `currency`。`not_expense_account` 的 `field` 是 `fees_account`。

## `POST /<bfile>/extension/AgentApi/spending`

讀一天的交易與那天所在月份的費用合計，包含待核准（`!`）與已核准（`*`）的交易。這個端點只讀不寫。body 是 JSON 物件，`Content-Type` 是 `application/json`。

| 欄位 | 必填 | 型別 | 規則 |
|---|---|---|---|
| `date` | 是 | string | `YYYY-MM-DD`。不接受其他欄位。 |

請求 `{"date": "2026-10-05"}` 的回應如下，`transactions` 只列出第一筆：

```json
{
  "date": "2026-10-05",
  "transactions": [
    {
      "id": "0f9bf9862a2867de7a7034abe8b01cd3",
      "date": "2026-10-05", "flag": "!",
      "payee": "全聯", "narration": "採買與晚餐",
      "key": "web-123",
      "expenses": [
        {"account": "Expenses:Daily:Groceries", "name_zh": "日用/雜貨", "number": "300", "currency": "TWD"},
        {"account": "Expenses:Food:Dinner", "name_zh": "食物/晚餐", "number": "150", "currency": "TWD"}
      ],
      "funding": [
        {"account": "Liabilities:Card:Cathay", "name_zh": "國泰卡", "number": "-450", "currency": "TWD"}
      ]
    }
  ],
  "month": {
    "month": "2026-10",
    "total":   [{"currency": "TWD", "number": "680"}, {"currency": "USD", "number": "30.50"}],
    "pending": [{"currency": "TWD", "number": "450"}, {"currency": "USD", "number": "10.50"}]
  },
  "ledger_errors": 0
}
```

| 欄位 | 說明 |
|---|---|
| `transactions` | 那天有費用 posting 的交易，依帳本順序。只在資產與負債之間轉帳的交易不列出。費用帳戶是根名稱等於 `option "name_expenses"`（預設 `Expenses`）的帳戶。 |
| `id` | fava 的 entry hash，可以傳給 `GET /<bfile>/api/source_slice?entry_hash=<id>`。只代表這個版本：交易的任何文字改變（包含核准時 flag 從 `!` 改成 `*`），或交易所在的檔名或行號改變（例如同一檔案中它前面多了一行）後，`id` 也會改變。跨次對應同一筆交易用 `key`。 |
| `payee` | 沒有 payee 時是 `null`。 |
| `key` | link `^ik-<key>` 去掉 `ik-` 的部分。沒有這種 link 時是 `null`。交易有多個 `^ik-` link 時（例如在 fava 手動加上），取去掉 `ik-` 後依字母排序最前的一個，其他的不回傳。所以 `key` 不一定是當初新增這筆交易時送出的 key，也不代表交易全部的 link。`POST transactions` 只寫入一個 `^ik-` link。 |
| `expenses` | 費用 posting，依帳本順序。 |
| `funding` | 其餘 posting，依帳本順序。 |
| `name_zh` | 帳戶 `open` 的 `name-zh` metadata。沒有時是 `null`。 |
| `number` | Decimal 字串，不用指數表示，例如 `"-337.050"`。以 posting 的單位幣別計，有 `@` 價格也不換算。 |
| `month.total` | 當月每種幣別的費用淨額，包含所有 flag。退款以負數抵減。依幣別字母排序。 |
| `month.pending` | 同 `total`，但只算 `!` 的交易。 |
| `ledger_errors` | fava 的帳本錯誤數量。帳本有語法錯誤時，出錯的交易不會出現在回應中，所以 `ledger_errors` 大於 0 時合計可能不完整。 |

fava 在處理 extension 的請求之前會檢查 ledger 檔有沒有改變，改了就重新載入。所以從 fava 網頁核准、經由 `POST transactions` 寫入、或直接改檔之後，不必先呼叫 `/api/changed`。

這個端點會檢查變更，但不等其他請求的重載完成。另一個請求正在重新載入時，這次讀取回 200 與重新載入前的資料；重新載入完成後，下一次讀取會是新資料。fava 先記下「這次變更已有人處理」，再載入檔案，兩步之間沒有鎖，所以同時進來的請求不會再載入一次。daemon 與網頁要靠下一次讀取更新，例如寫入或核准後重新讀取，或定期重新讀取。

這個端點不經過 fava 的 BQL shell，所以不受其他請求的篩選條件影響。

| 狀態 | 意思 |
|---|---|
| 200 | 回傳上面的 body。 |
| 422 | 請求不符合規則。`error` 的格式同 `POST transactions`，`code` 見下表。 |
| 403 | agent 用 `POST` 以外的 method。 |

| 422 的 `code` | `field` | 原因 |
|---|---|---|
| `invalid_body` | 空字串 | body 不是 JSON 物件。 |
| `unknown_field` | 該欄位 | 有 `date` 以外的欄位。 |
| `missing` | `date` | 缺少 `date`。 |
| `invalid_date` | `date` | 不是 `YYYY-MM-DD` 格式的有效日期，或那個月的下一個月超出日期範圍（`9999-12`）。 |

## `POST /<bfile>/extension/AgentApi/approve`

把待核准（`!`）的交易核准成 `*`。只改交易首行的 flag 這一個字元，金額、帳戶、日期、payee、narration、metadata 與縮排都不變。沒有 `^ik-` link 的交易（例如在 fava 或編輯器手寫的）也可以核准。body 是 JSON 物件，`Content-Type` 是 `application/json`。

這個端點只給 tars 的 daemon 在使用者按下核准時呼叫。MCP 沒有對應的 tool。

| 欄位 | 必填 | 型別 | 規則 |
|---|---|---|---|
| `items` | 是 | 陣列 | 最多 50 筆。不接受其他欄位。 |
| `items[].id` | 是 | string | `POST spending` 回應中那筆交易的 `id`，代表使用者看到的版本。 |
| `items[].key` | 否 | string 或 `null` | 那筆交易的 `key`。`id` 已找不到時，改用 `^ik-<key>` 找那筆交易，讓重送有相同結果。 |

請求：

```json
{"items": [{"id": "d362d2af421e7328385e5f90dc63e49a", "key": "web-123"}, {"id": "77aa0000000000000000000000000000"}]}
```

回應：

```json
{"results": [
  {"id": "d362d2af421e7328385e5f90dc63e49a", "key": "web-123", "result": "approved", "new_id": "b529ca49a1c3aab4a1cb65c3b7c0225a"},
  {"id": "77aa0000000000000000000000000000", "key": null, "result": "stale"}
], "ledger_errors": 0, "reload_error": null}
```

`results` 的順序與請求相同，每筆帶回請求的 `id` 與 `key`。一筆失敗不影響其他筆。

| `result` | 意思 |
|---|---|
| `approved` | 已從 `!` 改成 `*`，並已讀回確認。`new_id` 是核准後的 `id`，取自寫入後再載入一次的帳本，所以 plugin 依 flag 改變的資料也算在內。那次載入對不上這次寫入的內容時（例如檔案在寫入後又被改過），`new_id` 是 `null`，重新讀取 `POST spending` 取得 `id`。 |
| `already` | 那筆交易已是 `*`：以 `id` 找到的交易已是 `*`，或 `id` 找不到但以 `key` 找到的交易已是 `*`。 |
| `stale` | 帳本上沒有使用者看到的那個版本，沒有寫入。可能是 `id` 找不到又沒有 `key`、以 `key` 找到的交易仍是 `!` 但內容或位置已改變，或檔案在核准讀取之後、寫入之前被改過。重新讀取 `POST spending`，再讓使用者決定。 |
| `not_found` | `id` 找不到，以 `key` 也找不到交易。 |
| `not_pending` | 找到了，但 flag 不是 `!` 也不是 `*`。 |
| `error` | 結果未知：寫入或讀回時發生 I/O 錯誤，或讀回的內容不是預期的內容。那筆可能已核准，也可能沒有。`message` 寫出檔案與位元組位置。重新讀取 `POST spending`，並在 fava 檢查那個檔案。 |

`error` 的 `message` 範例：

```text
/ledger/txns.beancount at byte 1234 did not read back as approved: another program wrote the file while the flag was written. That byte may now be a stray * in the other program's text, and it is not restored; check the file in fava.
```

讀回不符表示另一個程式剛好在寫入的瞬間存了檔。若它是原地存檔，`*` 會寫進它的新內容中同一個位元組位置，取代原本的字元。這個位元組不會自動復原，要在 fava 打開那個檔案，檢查那個位置。

### 處理順序

```mermaid
flowchart TD
    Start["POST approve"] --> Valid{"body 有效？"}
    Valid -->|否| R422["422 與 error.code"]
    Valid -->|是| Lock{"10 秒內取得寫入鎖？"}
    Lock -->|否| R503["503 busy"]
    Lock -->|是| Load{"載入帳本，載入前後<br>檔案都沒有改變？"}
    Load -->|試 3 次都不同| R503
    Load -->|讀不到檔案，<br>或宣告的檔案不存在| Unreadable["503 ledger_unreadable"]
    Load -->|是| Each["依序處理每一筆"]
    Each --> ById{"以 id 找到？"}
    ById -->|否，沒有 key| Stale["stale"]
    ById -->|否，有 key| ByKey{"以 ^ik-&lt;key&gt; 找到？"}
    ByKey -->|否| NotFound["not_found"]
    ByKey -->|是，flag 是 !| Stale
    ByKey -->|是，其他 flag| Flag
    ById -->|是| Flag{"flag？"}
    Flag -->|*| Already["already"]
    Flag -->|! 以外| NotPending["not_pending"]
    Flag -->|!| Same{"檔案仍與<br>載入時相同？"}
    Same -->|否| Stale
    Same -->|是| Write["把 flag 那一個位元組<br>改成 *"]
    Write --> Back{"讀回是預期的內容？"}
    Back -->|是| Approved["approved"]
    Back -->|否，或 I/O 錯誤| Error["error"]
    Approved --> NewId["全部處理完後再載入一次，<br>取得 new_id"]
```

核准不使用 fava 記憶體中的帳本，因為另一個請求正在重新載入時，那份帳本可能還是舊的（見 `POST spending`）。核准在寫入鎖內自己載入一次帳本，並在載入前後各讀一次所有檔案的位元組，以及 inode、大小、mtime 與 ctime。兩次全部相同，這次載入的交易才對應到磁碟上的內容；否則重試，最多 3 次。

只比位元組不夠。檔案可能在載入期間被改掉又改回原樣，前後讀到的位元組相同，載入的卻是中間那個版本。每次寫入都會更新 ctime，所以加上 stat 的比對就能發現這種情況，前提是檔案系統的時間戳記分辨得出這兩次寫入。本機 Linux 7.2 的 tmpfs 與 btrfs 實測 2000 次都分辨得出；Unraid 的 shfs 與 SMB 掛載沒有實測。

`id` 是 fava 的 entry hash，涵蓋交易的全部內容，包含 metadata、tag、link、cost、price、檔名與行號。只有使用者看到的那個版本會符合。內容改過，或同一位置換成了另一筆相似的交易，都回 `stale`。

寫入時只改 flag 那一個位元組。檔案的其他位元組都不變，包括換行字元（LF 或 CRLF）與檔尾有沒有換行。檔案的 inode、擁有者與權限也不變。寫入後再以路徑讀回整個檔案，確認只有那一個位元組改變。全部處理完後，核准自己再載入一次帳本，取得每一筆核准後的 `new_id`，再重新載入 fava 的 ledger。所以有寫入的請求會完整載入帳本三次：核准前一次、取得 `new_id` 一次、fava 重新載入一次。帳本越大越久，這段時間其他新增與核准要等寫入鎖。

### 與其他寫入者的同步

| 寫入者 | 保證 |
|---|---|
| 同一個 fava process 內的寫入：`POST approve`、`POST transactions`、fava 網頁的編輯與存檔 | 彼此不會覆蓋。前兩者共用 API 的寫入鎖，寫入時另外持有 fava 自己的檔案鎖。 |
| 外部編輯器在核准讀取檔案之前存的內容 | 都會保留。核准發現檔案與載入時不同，就回 `stale`，不寫入。 |
| 外部編輯器在核准載入期間改檔，又改回原樣 | 回 `stale`，不寫入。前提是檔案系統的時間戳記分辨得出這兩次寫入，見上文。 |
| 外部編輯器剛好在核准寫入的瞬間存檔 | 核准可能把 `*` 寫到錯的位置，或核准遺失。這種情況回 `error`，不回 `approved`。網頁要重新讀取，並請使用者在 fava 檢查那個檔案。 |

外部編輯器不使用任何鎖，所以沒有方法完全排除最後一種情況。不要在核准的同時，用外部編輯器編輯同一個檔案。

### 回應

| 狀態 | body | 意思 |
|---|---|---|
| 200 | `{"results", "ledger_errors", "reload_error"}` | 每一筆的結果。`ledger_errors` 是處理完後 fava 的帳本錯誤數量。`reload_error` 平時是 `null`。處理完後 fava 重新載入失敗時，`reload_error` 是說明文字，`ledger_errors` 是 `null`；`results` 仍是實際結果，已寫入的筆照樣回 `approved`。這時 fava 可能繼續顯示這次請求之前的帳本，直到帳本檔案再次變更或 fava 重新啟動。 |
| 422 | `{"error": {...}}` | 請求不符合規則。`error` 的格式同 `POST transactions`，`code` 見下表。 |
| 503 | `{"error": {...}}` | 一筆都沒有處理。`code` 是 `busy` 時，另一筆寫入還沒完成，或載入帳本時檔案一直在改變，以同樣的 body 重送。`code` 是 `ledger_unreadable` 時，讀不到某個帳本檔案，`message` 寫出是哪個檔案或哪個 `include`；網頁可以顯示「帳本讀不到」，修好檔案後再重送。讀不到包括：沒有讀取權限、主檔不存在、主檔仍有 `include` 宣告但檔案不存在（也包括 glob 沒有對應任何檔案）。已從主檔移除 `include` 宣告的檔案不算，核准照新的帳本處理。 |

| 422 的 `code` | `field` | 原因 |
|---|---|---|
| `invalid_body` | 空字串 | body 不是 JSON 物件。 |
| `unknown_field` | 該欄位，例如 `items[0].flag` | 不接受的欄位。 |
| `missing` | `items` 或 `items[<n>].id` | 缺少必填欄位。 |
| `invalid_type` | 該欄位，例如 `items[0]` | `items` 不是陣列、項目不是物件、`id` 不是 string，或 `key` 不是 string 也不是 `null`。 |
| `too_many` | `items` | 超過 50 筆。 |

## `POST /<bfile>/extension/AgentApi/update`

以請求的欄位整筆取代一筆待核准（`!`）的一般交易。只改那筆交易在檔案中的行，其他行不變。買股交易不能更新，見 `not_updatable`。body 是 JSON 物件，`Content-Type` 是 `application/json`。MCP 沒有對應的 tool。

### 欄位

接受 `POST transactions` 的全部欄位，加上 `id`。`date`、`time`、`source`、`target`、`amount`、`targets`、`currency`、`narration`、`payee`、`tags`、`meta`、`dry_run` 的規則與 422 的 `code` 都和 `POST transactions` 相同。帳戶清單取自這次請求自己載入的帳本。

| 欄位 | 必填 | 型別 | 規則 |
|---|---|---|---|
| `id` | 是 | string | 要更新的交易的 `id`，取自 `POST spending` 或 BQL `SELECT DISTINCT id, entry`。代表使用者看到的版本。空字串視同缺少。 |
| `key` | 否 | string | 那筆交易的 `^ik-<key>`，字元規則同 `POST transactions`。用來交叉檢查，以及在 `id` 過期時判斷重送的結果。不寫進新交易。 |

新交易的內容：

- flag 固定是 `!`。
- links 與原交易相同，包含原本的 `^ik-<key>`。原交易沒有 link 時，新交易也沒有。請求不能改 link。
- `payee`、`narration`、`tags`、`meta` 與 posting 全部取自請求。原交易的 metadata、`@` price 與縮排註解不保留。
- 新交易寫在原交易的位置，首行行號不變。換行字元沿用檔案原本的 LF 或 CRLF。

### 回應

請求：

```json
{"id": "1a59d87c592ae7f575056acb123a720a", "key": "web-123", "date": "2026-10-05", "source": "國泰卡", "targets": [{"account": "雜貨", "amount": "280"}, {"account": "晚餐", "amount": "150"}], "payee": "全聯", "narration": "採買"}
```

回應：

```json
{"updated": true, "previous_id": "1a59d87c592ae7f575056acb123a720a", "id": "f1702dc6c5eb68809bc7626935de71a8", "key": "web-123", "previous": "2026-10-05 ! \"全聯\" \"採買與晚餐\" ^ik-web-123\n  Expenses:Daily:Groceries                              300 TWD\n  Expenses:Food:Dinner                                  150 TWD\n  Liabilities:Card:Cathay                              -450 TWD\n", "entry": "2026-10-05 ! \"全聯\" \"採買\" ^ik-web-123\n  Expenses:Daily:Groceries                              280 TWD\n  Expenses:Food:Dinner                                  150 TWD\n  Liabilities:Card:Cathay                              -430 TWD\n", "ledger_errors": 0, "reload_error": null}
```

| 欄位 | 意思 |
|---|---|
| `updated` | 這次有沒有寫入。 |
| `previous_id` | 找到的交易在這次請求之前的 `id`。 |
| `id` | 寫入後再載入一次帳本取得的新 `id`。那次載入對不上這次寫入的內容時是 `null`，改用 `POST spending` 或 `SELECT DISTINCT id, entry` 重查。沒有寫入時等於 `previous_id`。 |
| `key` | 交易的 `^ik-` key 中字母序最前的一個，沒有時是 `null`。 |
| `previous`、`entry` | 原交易與新交易的文字，以 fava 的格式印出。`previous` 是 beancount 載入後的內容，所以包含 beancount 補上的金額，不包含註解。 |
| `dry_run` | 只在請求帶 `dry_run: true` 時出現，值是 `true`。 |
| `ledger_errors`、`reload_error` | 語意同 `POST approve`。沒有寫入時，`reload_error` 是 `null`，`ledger_errors` 是 fava 目前的錯誤數。 |

新交易的文字與原交易相同時，回 200 `updated: false`，不寫入。以 `id` 找不到但以 `key` 找到時也一樣，所以同樣 body 的重送得到相同結果。`dry_run: true` 時回 200 `updated: false`，不寫入。

### 處理順序

```mermaid
flowchart TD
    Start["POST update"] --> Shape{"body 形狀與 id、key 有效？"}
    Shape -->|否| R422["422"]
    Shape -->|是| Lock{"10 秒內取得寫入鎖？"}
    Lock -->|否| R503["503 busy"]
    Lock -->|是| Load{"載入帳本"}
    Load -->|讀不到或一直改變| R503b["503 ledger_unreadable 或 busy"]
    Load -->|是| Fields{"交易欄位有效？"}
    Fields -->|否| R422
    Fields -->|是| Find["定位與檢查<br>（見下文「定位與檢查」）"]
    Find -->|不通過| R4xx["404 或 409"]
    Find -->|通過| Cost{"有 posting 帶 cost？"}
    Cost -->|是| NotUpdatable["409 not_updatable"]
    Cost -->|否| Same{"新文字與原文字相同？"}
    Same -->|是| Unchanged["200 updated: false"]
    Same -->|否，id 已過期| Stale["409 stale"]
    Same -->|否| Dry{"dry_run？"}
    Dry -->|是| Unchanged
    Dry -->|否| Write["寫入（見「寫入」）"]
    Write --> Updated["200 updated: true"]
```

## `POST /<bfile>/extension/AgentApi/delete`

刪除一筆待核准（`!`）的交易，一般交易與買股交易都可以。MCP 沒有對應的 tool。

| 欄位 | 必填 | 型別 | 規則 |
|---|---|---|---|
| `id` | 是 | string | 同 `POST update`。 |
| `key` | 否 | string | 同 `POST update`。 |

不接受其他欄位，也不支援 `dry_run`。

刪除交易的行、它主體內的縮排註解，以及緊接在後面的至多一行空白行。前後的未縮排註解、其他空白行與下一筆指令都保留。

請求與回應：

```json
{"id": "5b12f5e3d8b9dd097d17855e2f70c2d6"}
```

```json
{"deleted": true, "id": "5b12f5e3d8b9dd097d17855e2f70c2d6", "key": null, "entry": "2026-08-11 ! \"停車\"\n  Expenses:Daily:Groceries                               40 TWD\n  Assets:TW:Cash                                        -40 TWD\n", "ledger_errors": 0, "reload_error": null}
```

`entry` 是被刪除交易的文字，格式同 `POST update` 的 `previous`。`ledger_errors` 與 `reload_error` 的語意同 `POST approve`。

處理順序：body 檢查（422）→ 寫入鎖（503）→ 載入帳本（503）→ 定位與檢查（404 或 409）→ `id` 已過期時 409 `stale` → 寫入 → 200。

刪除成功後以同一個 body 重送：

| 情況 | 結果 |
|---|---|
| 帶 `key`，帳本已沒有 `^ik-<key>` | 404 `not_found` |
| 帶 `key`，之後有人以同一個 key 記了另一筆 | 409 `stale`，因為 `id` 不同。不會刪到新的那筆。 |
| 只帶 `id` | 409 `stale` |
| 原交易沒有 key，且帳本有另一筆完全相同的 `!` 交易 | 第一次刪除就回 409 `ambiguous_entry`，不刪除。 |

`id` 涵蓋檔名與行號，所以重送的判斷不需要記住已刪除的交易，重新啟動 fava 後結果相同。例外是有人在完全相同的檔案與行號，以逐欄位相同的內容重記同一個 key：這時 `id` 也相同，API 分辨不出來。所以已刪除交易的 key 不可再用。

## `update` 與 `delete` 的定位與檢查

兩個端點不使用 fava 記憶體中的帳本，而是像 `POST approve` 一樣，在寫入鎖內自己載入一次帳本與所有檔案的位元組。

| 輸入 | 結果 |
|---|---|
| 帶 `key`，帳本有兩筆以上交易帶 `^ik-<key>` | 409 `ambiguous_key`。`id` 對得到也一樣。 |
| `id` 對到交易 `E`，請求的 `key` 不在 `E` 的 link 中 | 409 `key_mismatch` |
| `id` 對到交易 `E`，`E` 的某個 `^ik-` link 有兩筆以上交易帶著 | 409 `ambiguous_key` |
| `id` 對到交易 `E` | `E` 是目標 |
| `id` 對不到，沒有 `key` | 409 `stale` |
| `id` 對不到，沒有交易帶 `^ik-<key>` | 404 `not_found` |
| `id` 對不到，恰好一筆交易帶 `^ik-<key>` | 那筆是目標，但版本已過期。`update` 只在新文字與它相同時回 200 `updated: false`，否則 409 `stale`。`delete` 一律回 409 `stale`。 |

找到目標後依序檢查：

1. 目標的檔案或 key 在狀態檔的未完成清單中：409 `write_state_unknown`，見「寫入」。
2. flag 是 `*`：409 `approved`。已核准的交易只有使用者能在 fava 網頁修改或刪除。
3. flag 不是 `!`：409 `not_pending`。
4. 目標不是它檔案中那個位置的原文：409 `not_editable`。API 以同一份位元組再載入一次，這次不跑任何 plugin，只做 beancount 本身的補金額與 booking。那個檔名與行號必須恰好有一筆交易，而且與目標相同。這樣省略金額的交易與買股交易照常通過，plugin 複製或改寫的交易則被擋下。
5. 只有 `delete`：目標沒有 `^ik-` link，而帳本有兩筆以上除了檔名與行號外完全相同的 `!` 交易：409 `ambiguous_entry`。刪掉其中一筆，另一筆可能移到同一行，`id` 就和被刪的那筆相同，重送會再刪一筆。

找到目標後的 409 回應都附上 `"id"` 與 `"entry"`（目標目前的 `id` 與文字），讓 agent 拿給使用者看。

## `update` 與 `delete` 的寫入

寫入時持有 API 的寫入鎖與 fava 自己的檔案鎖，依序：

1. 再載入一次帳本，比對全部檔案的清單與位元組，以及目標仍在帳本中。有任何不同就回 409 `stale`，不寫入。載入之後的變更，例如另一個檔案加了同一個 key、主檔移除了 `include`、編輯器改了檔案，這次寫入都不會蓋掉。
2. 確認目標首行的 flag 仍是 `!`。
3. 把這次寫入記進狀態檔（見下文），寫入並 `fsync`。記錄失敗時回 500 `write_error`，帳本完全沒有改變。
4. 以新內容覆寫目標檔案並 `fsync`，再讀回比對。
5. 讀回符合時，從狀態檔移除這一筆記錄。清單空了就刪除狀態檔。

狀態檔預設是主檔所在目錄的 `.agent-api-write-unknown.json`，環境變數 `AGENT_API_WRITE_STATE_FILE` 可以改路徑。內容是 `{"pending": [{"op", "key", "target_file", "id", "at"}, ...]}`，每次更新都先寫暫存檔、`fsync`，再以 `os.replace` 取代並 `fsync` 目錄。正常完成的請求不留下狀態檔。

第 4、5 步失敗時（寫檔或讀回的 I/O 錯誤、讀回內容不符、清除狀態檔失敗），回 500 `write_error`，記錄留在狀態檔。process 在第 3 步之後中止時，記錄也留著。之後的 `transactions`、`trades`、`update`、`delete` 請求，只要碰到記錄中的檔案、key 或 `id`，都回 409 `write_state_unknown`。`message` 寫出狀態檔路徑，`pending` 列出相關記錄。狀態檔讀不到或格式不對時，這四個端點一律回 409 `write_state_unknown`。fava 重新載入與重新啟動都不會解除。只有擁有者在 fava 或編輯器檢查並修好那個檔案，再刪除狀態檔（或其中那一筆）才解除。API 沒有解除用的端點。

狀態檔的更新在 `os.replace` 或刪檔成功、目錄 `fsync` 卻失敗時，API 把狀態檔改回更新前的清單（不再 `fsync` 目錄），再回 500 `write_error`。所以第 3 步失敗時狀態檔不留這一筆，第 5 步失敗時留著這一筆。改回也失敗時，`message` 依狀態檔實際內容說明：第 3 步若還留著這一筆，說明它仍會阻擋寫入；第 5 步若沒有留下這一筆，說明記錄沒有留下。記錄沒有留下時，這個 process 改以記憶體中的記錄，對同一個檔案、key 或 `id` 回 409 `write_state_unknown`，直到 fava 重新啟動。重新啟動後就沒有任何記錄阻擋寫入，擁有者必須先檢查並修好那個檔案。

保證範圍同 `POST approve` 的「與其他寫入者的同步」：同一個 fava process 內的寫入彼此不會覆蓋，第 1 步之前外部編輯器存的內容都會保留。外部編輯器不使用鎖，若剛好在第 1 步比對之後、第 4 步寫入之前存檔，這兩次存檔可能有一次遺失。

`update` 或 `delete` 寫入後、fava 重新載入完成前，同一個 process 的 `transactions` 不會把刪掉或取代的舊版本當成已存在的交易。

## update 與 delete 的錯誤

| 狀態 | `code` | 意思 |
|---|---|---|
| 422 | `transactions` 的各個 `code` | 欄位不符合規則，同 `POST transactions`。缺少 `id` 或 `id` 是空字串時，`field` 是 `id`，`code` 是 `missing`。`delete` 帶了 `id`、`key` 以外的欄位時是 `unknown_field`。 |
| 404 | `not_found` | `id` 對不到，以 `key` 也找不到交易。 |
| 409 | `stale` | 帳本上沒有 `id` 那個版本，或載入後檔案又被改過。重新讀取再問使用者。 |
| 409 | `approved` | 目標已是 `*`。 |
| 409 | `not_pending` | 目標的 flag 不是 `!` 也不是 `*`。 |
| 409 | `not_editable` | 目標由 plugin 產生或改寫。 |
| 409 | `not_updatable` | `update` 的目標是買股交易。先用 `delete` 刪除，再用 `trades` 重記。兩步不是原子操作，`trades` 失敗時刪除不會復原。 |
| 409 | `key_mismatch` | `id` 對到的交易沒有 `^ik-<key>`。 |
| 409 | `ambiguous_key` | 有兩筆以上交易帶同一個 `^ik-` link。 |
| 409 | `ambiguous_entry` | 只有 `delete`：沒有 key，且帳本有完全相同的另一筆 `!` 交易。 |
| 409 | `write_state_unknown` | 先前的寫入結果不明，見「寫入」。不要重送。 |
| 500 | `write_error` | 這次寫入失敗。`message` 說明帳本有沒有可能已改變，以及狀態檔的路徑。不要重送。 |
| 503 | `busy`、`ledger_unreadable` | 沒有寫入。語意同 `POST approve`。 |

## `POST /<bfile>/extension/AgentApi/accounts`

列出今天（台北時間）仍開著的帳戶，不必讀整份 `/api/ledger_data`。唯讀。body 必須是 `{}`。

請求：`{}`。回應（節錄）：

```json
{"accounts": [
  {"account": "Assets:TW:Cash", "name_zh": "錢包", "open_date": "2026-01-01", "currencies": ["TWD"]},
  {"account": "Assets:US:Bank", "name_zh": null, "open_date": "2026-01-01", "currencies": ["USD"]},
  {"account": "Expenses:Food:Dinner", "name_zh": "食物/晚餐", "open_date": "2026-01-01", "currencies": ["TWD", "USD"]}
], "ledger_errors": 0}
```

- 資料取自 fava 在每個請求前重新載入的帳本，同 `POST spending`。
- 列出所有有 `open` 指令、且今天還沒關閉的帳戶：沒有 `close`，或 `close` 的日期是今天或之後。沒有交易的帳戶與開戶日在未來的帳戶也列出。
- 同一個帳戶有多個 `open` 時取第一個。`name_zh` 取 `name-zh` metadata，不是非空字串時為 `null`。
- `currencies` 是 `open` 指令本身列出的幣別，排序後列出；沒有列時是 `[]`。
- 依 `account` 字母序排序。

| 422 的 `code` | `field` | 原因 |
|---|---|---|
| `invalid_body` | 空字串 | body 不是 JSON 物件。 |
| `unknown_field` | 該欄位 | body 有任何欄位。 |

## MCP 端點 `/<bfile>/extension/AgentApi/mcp`

### 協定

- 只支援 MCP `2026-07-28`。每個請求獨立處理，回應一律是 JSON，沒有 SSE。
- 支援的方法：`server/discover`、`tools/list`、`tools/call`。
- notification（沒有 `id`）回 202，沒有 body。
- 其他方法（包含 `initialize`、`ping`、`resources/list`）回 HTTP 404 與 `-32601`。
- 每個請求都要有 `MCP-Protocol-Version` 與 `Mcp-Method` header。`tools/call` 另要 `Mcp-Name`。header 與 body 不符時回 400 與 `-32020`。
- `params._meta` 必須有 `io.modelcontextprotocol/protocolVersion` 與 `io.modelcontextprotocol/clientCapabilities`。缺少時回 400 與 `-32602`。
- 版本不是 `2026-07-28` 時回 400 與 `-32022`，`data.supported` 是 `["2026-07-28"]`。
- body 不是單一 JSON 物件（例如 batch 陣列）時回 400 與 `-32600`。body 不是 JSON 時回 400 與 `-32700`。
- 請求有 `Origin` header 時回 403 與 `-32600`。
- `GET`、`PUT`、`DELETE` 回 405，header 有 `Allow: POST`。
- 每個結果都有 `resultType: "complete"`。`server/discover` 與 `tools/list` 另有 `ttlMs: 3600000` 與 `cacheScope: "private"`。
- 每個請求在 container 的 stderr 寫一行 `mcp <method> <tool> <HTTP 狀態> [附註]`，例如 `mcp tools/call add_transaction 200`。

### tool

| tool | 參數 | 結果 |
|---|---|---|
| `list_accounts` | 無 | 與 `GET /<bfile>/api/ledger_data` 的 body 相同。 |
| `query` | `query_string`（BQL，必填） | 與 `GET /<bfile>/api/query` 的 body 相同，但沒有 fava 的篩選條件。只接受 `SELECT`、`BALANCES`、`JOURNAL`、`PRINT`，規則與 guard 相同，對所有呼叫者生效。其他敘述的結果是 `isError: true`，`structuredContent` 是 `{"error": "Only SELECT, BALANCES, JOURNAL, and PRINT queries are allowed."}`。 |
| `add_transaction` | 與 `POST transactions` 的欄位相同，包含 `payee`、`tags`、`meta`、`targets`。`inputSchema` 的 `required` 只有 `source` 與 `key`，`target` 加 `amount` 與 `targets` 擇一寫在說明中。 | 與 `POST transactions` 的 body 相同。 |
| `add_trade` | 與 `POST trades` 的欄位相同。`inputSchema` 的 `required` 是 `source`、`holdings`、`commodity`、`units`、`price`、`key`，`total` 與 `fee` 擇一、`date` 與 `time` 擇一寫在說明中。 | 與 `POST trades` 的 body 相同。 |

`tools/call` 的結果有三個欄位。

- `content`：一個 text，內容是 body 的 JSON 文字。
- `structuredContent`：同一個 body。
- `isError`：body 對應的 HTTP 狀態是 400 以上時為 `true`，例如 422 的驗證錯誤。MCP 的 HTTP 狀態仍是 200。

未知的 tool 回 400 與 `-32602`。

### 範例

```http
POST /beancount/extension/AgentApi/mcp HTTP/1.1
Authorization: Bearer <token>
Content-Type: application/json
MCP-Protocol-Version: 2026-07-28
Mcp-Method: tools/call
Mcp-Name: add_transaction

{"jsonrpc": "2.0", "id": 1, "method": "tools/call",
 "params": {"name": "add_transaction",
            "arguments": {"date": "2026-09-24", "source": "錢包", "target": "晚餐",
                          "amount": "190", "narration": "晚餐", "key": "20260924-dinner-190"},
            "_meta": {"io.modelcontextprotocol/protocolVersion": "2026-07-28",
                      "io.modelcontextprotocol/clientCapabilities": {}}}}
```
