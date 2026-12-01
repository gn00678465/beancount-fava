# Beancount + Fava 映像

此專案建置 Beancount 與 Fava 的 Docker 映像，並提供 agent API。

## 本機環境與檢查

需要 Python 3.13、[uv](https://docs.astral.sh/uv/) 和 Docker。執行依賴包含 beancount、beanprice、fava 和 `pyjwt[crypto]`；版本見 [pyproject.toml](pyproject.toml) 和 [uv.lock](uv.lock)。

在專案根目錄安裝鎖定的依賴，並執行檢查：

```sh
uv sync --locked
uv run ruff check .
uv run ruff format --check .
uv run pytest
```

pytest 會建置 Docker 映像。Windows 原生 Python 缺少部分測試使用的 `os.geteuid()`；可在 Linux 或 WSL 執行測試。瀏覽器測試需要已安裝的 Chrome 或 Edge。這些命令是 CI 檢查的子集；完整清單見 [CI workflow](.github/workflows/ci.yaml)。

## 啟動映像

映像預設執行 `beancount-fava-serve`，以 `FAVA_HOST=0.0.0.0` 監聽容器的 5000 埠。`BEANCOUNT_FILE` 必須是容器內帳本的絕對路徑；多個路徑以 `:` 分隔。指定的檔案不存在或不可讀時，容器會在啟動時停止。

啟動時至少設定一種憑證：以 `AGENT_API_TOKEN_FILE` 指向可讀且非空的 token 檔，或同時設定 `CF_ACCESS_TEAM_DOMAIN` 和 `CF_ACCESS_AUD`。只設定其中一個 Cloudflare 變數會使啟動失敗。每個請求都需要憑證。

容器預設以 UID/GID `1000:1000` 執行。帳本目錄和檔案必須可由該身分寫入，才能儲存變更；token 檔也必須可讀。Linux bind mount 保留主機端擁有者。檢查帳本與 token 檔的權限，必要時調整擁有者或權限。調整前先確認對主機檔案的影響。Unraid 的 UID/GID 設定見 [Unraid 部署步驟](docs/agent-api.md#部署到-unraid)和 [Compose 範例](compose.example.yaml)。

以下 POSIX shell 範例需要 curl 8.3 以上。範例建置本機映像，並測試 agent API。Linux 範例假設主機執行 curl 的帳號 UID 為 1000，與容器預設 UID 相同。token 檔應由該帳號擁有，權限設為 400 或 600，避免其他帳號讀取。使用 `id -u` 和 `ls -l` 核對。其他身分設定及 token 建立方式見 [建立 token 檔](docs/agent-api.md#1-建立-token-檔)。先將 `LEDGER_DIR` 設為既有帳本目錄的絕對路徑，將 `TOKEN_FILE` 設為帳本目錄外的非空 token 檔絕對路徑。確認主機 curl 與容器的 UID 1000 都可讀取 token 檔。將 `main.beancount` 和 `your-slug` 換成帳本檔名及其 Fava URL slug。

```sh
LEDGER_DIR=/absolute/path/to/ledger
TOKEN_FILE=/absolute/path/to/agent-token

docker build -t beancount-fava:local .
docker run --rm -d --name beancount-fava \
  -p 127.0.0.1:5000:5000 \
  -v "$LEDGER_DIR:/ledger" \
  -v "$TOKEN_FILE:/run/secrets/agent-token:ro" \
  -e BEANCOUNT_FILE=/ledger/main.beancount \
  -e AGENT_API_TOKEN_FILE=/run/secrets/agent-token \
  beancount-fava:local
curl -fsS --retry 30 --retry-connrefused --retry-all-errors --retry-delay 1 \
  --max-time 5 --retry-max-time 40 --variable "token@$TOKEN_FILE" \
  --expand-header "Authorization: Bearer {{token:trim}}" \
  http://127.0.0.1:5000/your-slug/api/errors
docker stop beancount-fava
```

Bearer token 只能存取授權的 agent API，不能開啟 Fava 網頁。瀏覽器須使用 Cloudflare Access。設定方式見 [agent API 部署文件](docs/agent-api.md)，環境變數與權限規則見 [API 參考](docs/agent-api-reference.md)。另有 [Compose 範例](compose.example.yaml)與[匯入器文件](docs/importers.md)。
