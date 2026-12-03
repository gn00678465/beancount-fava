from __future__ import annotations

import builtins
import datetime
import http.client
import json
import os
import shutil
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Self

import fava.core as fava_core
import pytest
from cheroot.wsgi import Server
from conftest import AGENT_TOKEN, REPO, docker, ledger_volume_of, running_fava
from fava.application import create_app
from fava.core import FavaLedger
from fava.core.file import FileModule
from fava.core.query_shell import QueryShell

from beancount_agent_api import extension
from beancount_agent_api.core import FIELDS, TRADE_FIELDS
from beancount_agent_api.guard import guard, load_credentials

AGENT_LEDGER = REPO / "tests" / "fixtures" / "agent-ledger"
TXNS = AGENT_LEDGER / "txns" / "2026.beancount"
DINNER = {"date": "2026-09-24", "source": "錢包", "target": "晚餐", "amount": "190", "key": "d1"}
DINNER_ENTRY = (
    "2026-09-24 ! ^ik-d1\n"
    "  Expenses:Food:Dinner                                  190 TWD\n"
    "  Assets:TW:Cash                                       -190 TWD\n"
)
MCP = "/extension/AgentApi/mcp"
VERSION = "2026-07-28"
META = {
    "io.modelcontextprotocol/protocolVersion": VERSION,
    "io.modelcontextprotocol/clientCapabilities": {},
}
SERVER_META = {
    "io.modelcontextprotocol/serverInfo": {"name": "beancount-agent-api", "version": "0"}
}
BALANCES = "SELECT account, sum(position) GROUP BY account"


def rpc(method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
    return {
        "jsonrpc": "2.0",
        "id": 1,
        "method": method,
        "params": {"_meta": META, **(params or {})},
    }


def call(name: str, arguments: dict[str, Any]) -> dict[str, Any]:
    return rpc("tools/call", {"name": name, "arguments": arguments})


def mcp_headers(body: dict[str, Any]) -> dict[str, str]:
    headers = {"MCP-Protocol-Version": VERSION, "Mcp-Method": body["method"]}
    if body["method"] == "tools/call":
        headers["Mcp-Name"] = body["params"]["name"]
    return headers


@dataclass(frozen=True)
class Fava:
    container: str
    port: int

    def request(
        self, method: str, path: str, body: object = None, headers: dict[str, str] | None = None
    ) -> tuple[int, Any]:
        request = urllib.request.Request(
            f"http://127.0.0.1:{self.port}/agent{path}",
            data=None if body is None else json.dumps(body).encode(),
            headers={
                "Authorization": f"Bearer {AGENT_TOKEN}",
                "Content-Type": "application/json",
                **(headers or {}),
            },
            method=method,
        )
        try:
            with urllib.request.urlopen(request, timeout=30) as response:
                return response.status, json.loads(response.read())
        except urllib.error.HTTPError as error:
            return error.code, json.loads(error.read())

    def add(self, body: object) -> tuple[int, Any]:
        return self.request("POST", "/extension/AgentApi/transactions", body)

    def mcp(self, method: str, params: dict[str, Any] | None = None) -> tuple[int, Any]:
        body = rpc(method, params)
        return self.request("POST", MCP, body, mcp_headers(body))

    def txns(self) -> str:
        result = docker("exec", self.container, "cat", "/ledger/txns/2026.beancount", check=True)
        return result.stdout


@pytest.fixture
def fava(image: str, tmp_path: Path) -> Iterator[Fava]:
    with (
        ledger_volume_of(image, AGENT_LEDGER) as volume,
        running_fava(image, volume, "/ledger/main.beancount", tmp_path) as (container, port),
    ):
        yield Fava(container, port)


def test_extension_loads_from_the_installed_package(fava: Fava) -> None:
    status, body = fava.request("GET", "/api/errors")
    assert (status, body["data"]) == (200, [])


def test_add_appends_once_per_key(fava: Fava) -> None:
    original = TXNS.read_text(encoding="utf-8")

    assert fava.add(DINNER) == (
        201,
        {
            "created": True,
            "link": "ik-d1",
            "entry": DINNER_ENTRY,
            "errors": {"before": 0, "after": 0},
        },
    )
    assert fava.txns() == original + "\n" + DINNER_ENTRY

    assert fava.add(DINNER) == (200, {"created": False, "link": "ik-d1", "entry": DINNER_ENTRY})
    assert fava.txns() == original + "\n" + DINNER_ENTRY


def test_dry_run_shows_the_entry_without_writing(fava: Fava) -> None:
    original = TXNS.read_text(encoding="utf-8")

    assert fava.add({**DINNER, "dry_run": True}) == (
        200,
        {"created": False, "dry_run": True, "link": "ik-d1", "entry": DINNER_ENTRY},
    )
    assert fava.txns() == original

    status, body = fava.add(DINNER)
    assert (status, body["entry"]) == (201, DINNER_ENTRY)


def test_time_is_written_as_local_metadata(fava: Fava) -> None:
    breakfast = {
        "time": "2026-09-24T23:00:00Z",
        "source": "錢包",
        "target": "食物/晚餐",
        "amount": "80",
        "narration": "早餐",
        "key": "b1",
    }
    status, _ = fava.add(breakfast)
    assert status == 201
    assert fava.txns().endswith(
        '\n2026-09-25 ! "早餐" ^ik-b1\n'
        '  time: "07:00:00"\n'
        "  Expenses:Food:Dinner                                   80 TWD\n"
        "  Assets:TW:Cash                                        -80 TWD\n"
    )


def test_rejection_lists_candidates(fava: Fava) -> None:
    original = TXNS.read_text(encoding="utf-8")
    assert fava.add({**DINNER, "target": "午餐"}) == (
        422,
        {
            "error": {
                "field": "target",
                "code": "ambiguous_account",
                "message": "'午餐' matches more than one account; send one of the candidates.",
                "candidates": ["Expenses:Food:Lunch", "Expenses:Work:Lunch"],
            }
        },
    )
    assert fava.add({**DINNER, "postings": []})[1]["error"]["code"] == "unknown_field"
    assert fava.txns() == original


def test_concurrent_same_key_writes_once(fava: Fava) -> None:
    body = {**DINNER, "key": "c1"}
    statuses: list[int] = []
    barrier = threading.Barrier(5)

    def send() -> None:
        barrier.wait()
        statuses.append(fava.add(body)[0])

    threads = [threading.Thread(target=send) for _ in range(5)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert sorted(statuses) == [200, 200, 200, 200, 201]
    assert fava.txns().count("^ik-c1") == 1


def test_mcp_over_http(fava: Fava) -> None:
    original = TXNS.read_text(encoding="utf-8")

    status, body = fava.mcp("server/discover")
    assert (status, body["result"]["supportedVersions"]) == (200, ["2026-07-28"])

    status, body = fava.mcp("tools/list")
    names = [tool["name"] for tool in body["result"]["tools"]]
    assert (status, names) == (200, ["list_accounts", "query", "add_transaction", "add_trade"])

    status, body = fava.mcp("tools/call", {"name": "add_transaction", "arguments": DINNER})
    assert (status, body["result"]["isError"]) == (200, False)
    assert body["result"]["structuredContent"]["entry"] == DINNER_ENTRY
    assert fava.txns() == original + "\n" + DINNER_ENTRY


def test_agent_reads_spending_and_approves_only_by_post(fava: Fava) -> None:
    path = "/extension/AgentApi/spending"
    status, body = fava.request("POST", path, {"date": "2026-09-20"})
    assert (status, [txn["narration"] for txn in body["transactions"]]) == (200, ["dinner"])

    assert fava.add(DINNER)[0] == 201
    [dinner] = fava.request("POST", path, {"date": "2026-09-24"})[1]["transactions"]
    status, body = fava.request(
        "POST", "/extension/AgentApi/approve", {"items": [{"id": dinner["id"], "key": "d1"}]}
    )
    assert (status, body["results"][0]["result"]) == (200, "approved")
    assert fava.txns().endswith(DINNER_ENTRY.replace(" ! ", " * "))

    for endpoint in ("spending", "approve"):
        request = urllib.request.Request(
            f"http://127.0.0.1:{fava.port}/agent/extension/AgentApi/{endpoint}",
            headers={"Authorization": f"Bearer {AGENT_TOKEN}"},
        )
        with pytest.raises(urllib.error.HTTPError) as error:
            urllib.request.urlopen(request, timeout=30)
        assert error.value.code == 403


@dataclass(frozen=True)
class InProcess:
    app: Any
    txns: Path

    def add(self, body: object) -> tuple[int, Any]:
        # Flask's json= sorts object keys; a real client keeps its own key order.
        response = self.app.test_client().post(
            "/agent/extension/AgentApi/transactions",
            data=json.dumps(body),
            content_type="application/json",
        )
        return response.status_code, response.get_json()

    def trade(self, body: object) -> tuple[int, Any]:
        response = self.app.test_client().post(
            "/agent/extension/AgentApi/trades",
            data=json.dumps(body),
            content_type="application/json",
        )
        return response.status_code, response.get_json()

    def get(self, path: str, **query: str) -> Any:
        return self.app.test_client().get(f"/agent{path}", query_string=query)

    def mcp(self, body: Any, headers: dict[str, str] | None = None, method: str = "POST") -> Any:
        data = body if isinstance(body, str) else json.dumps(body)
        return self.app.test_client().open(
            f"/agent{MCP}",
            method=method,
            data=data,
            content_type="application/json",
            headers=mcp_headers(body) if headers is None else headers,
        )

    def result(self, body: dict[str, Any]) -> Any:
        response = self.mcp(body)
        assert response.status_code == 200
        return response.get_json()["result"]


@pytest.fixture
def in_process(tmp_path: Path) -> InProcess:
    shutil.copytree(AGENT_LEDGER, tmp_path / "ledger")
    app = create_app([str(tmp_path / "ledger" / "main.beancount")], poll_watcher=True)
    return InProcess(app, tmp_path / "ledger" / "txns" / "2026.beancount")


BROKER_OPENS = """
2026-01-01 open Assets:Broker:Settlement TWD
  name-zh: "券商/交割戶"
2026-01-01 open Assets:Broker:Holdings
2026-01-01 open Expenses:Investing:Fees TWD
"""
BUY = {
    "date": "2026-09-24",
    "source": "交割戶",
    "holdings": "Assets:Broker:Holdings",
    "commodity": "TWETF1",
    "units": "1000",
    "price": "100.5",
    "total": "100643",
    "fees_account": "Expenses:Investing:Fees",
    "key": "t1",
}
BUY_ENTRY = (
    "2026-09-24 ! ^ik-t1\n"
    "  Assets:Broker:Holdings                               1000 TWETF1 {100.5 TWD, 2026-09-24}\n"
    "  Expenses:Investing:Fees                               143 TWD\n"
    "  Assets:Broker:Settlement                          -100643 TWD\n"
)


@pytest.fixture
def broker(tmp_path: Path) -> InProcess:
    shutil.copytree(AGENT_LEDGER, tmp_path / "ledger")
    with (tmp_path / "ledger" / "main.beancount").open("a", encoding="utf-8") as ledger:
        ledger.write(BROKER_OPENS)
    app = create_app([str(tmp_path / "ledger" / "main.beancount")], poll_watcher=True)
    return InProcess(app, tmp_path / "ledger" / "txns" / "2026.beancount")


def test_trade_appends_once_per_key(broker: InProcess) -> None:
    original = broker.txns.read_text(encoding="utf-8")

    assert broker.trade(BUY) == (
        201,
        {
            "created": True,
            "link": "ik-t1",
            "entry": BUY_ENTRY,
            "errors": {"before": 0, "after": 0},
        },
    )
    assert broker.txns.read_text(encoding="utf-8") == original + "\n" + BUY_ENTRY

    # The retry meets the entry as the loader booked it, and still prints the same text.
    assert broker.trade(BUY) == (200, {"created": False, "link": "ik-t1", "entry": BUY_ENTRY})
    # The fee form of the same trade is the same transaction.
    fee_form = {k: v for k, v in BUY.items() if k != "total"} | {"fee": "143"}
    assert broker.trade(fee_form)[0] == 200
    assert broker.txns.read_text(encoding="utf-8") == original + "\n" + BUY_ENTRY


def test_trade_balances_in_the_ledger(broker: InProcess) -> None:
    assert broker.trade(BUY)[0] == 201
    status, body = broker.trade({**BUY, "key": "t2", "date": "2026-09-25"})
    assert (status, body["errors"]) == (201, {"before": 0, "after": 0})
    rows = broker.get(
        "/api/query",
        query_string="SELECT account, sum(position) WHERE account ~ 'Broker' GROUP BY account",
    ).get_json()["data"]["rows"]
    assert {row[0] for row in rows} == {"Assets:Broker:Holdings", "Assets:Broker:Settlement"}


def test_trade_without_a_fee_writes_two_postings(broker: InProcess) -> None:
    body = {k: v for k, v in BUY.items() if k not in ("total", "fees_account")} | {"fee": "0"}
    status, result = broker.trade(body)
    assert status == 201
    assert result["entry"] == (
        "2026-09-24 ! ^ik-t1\n"
        "  Assets:Broker:Holdings                               1000 TWETF1 {100.5 TWD, 2026-09-24}\n"
        "  Assets:Broker:Settlement                          -100500 TWD\n"
    )


def test_trade_dry_run_shows_the_entry_without_writing(broker: InProcess) -> None:
    original = broker.txns.read_text(encoding="utf-8")

    assert broker.trade({**BUY, "dry_run": True}) == (
        200,
        {"created": False, "dry_run": True, "link": "ik-t1", "entry": BUY_ENTRY},
    )
    assert broker.txns.read_text(encoding="utf-8") == original


def test_trade_key_reused_for_another_trade(broker: InProcess) -> None:
    assert broker.trade(BUY)[0] == 201
    status, body = broker.trade({**BUY, "units": "900", "total": "90593"})
    assert (status, body["error"]["code"], body["entry"]) == (409, "key_conflict", BUY_ENTRY)
    assert broker.txns.read_text(encoding="utf-8").count("^ik-t1") == 1


def test_trade_and_add_share_the_key(broker: InProcess) -> None:
    assert broker.trade(BUY)[0] == 201
    status, body = broker.add({**DINNER, "key": "t1"})
    assert (status, body["error"]["code"]) == (409, "key_conflict")


@pytest.mark.parametrize(
    ("changes", "field", "code"),
    [
        ({"units": "1000.5"}, "units", "invalid_units"),
        ({"price": "29.555", "units": "1", "total": "30"}, "price", "inexact_cost"),
        ({"total": "100499"}, "total", "total_below_cost"),
        ({"fee": "143"}, "total", "total_or_fee"),
        ({"fees_account": "Assets:Broker:Holdings"}, "fees_account", "not_expense_account"),
        ({"holdings": "Expenses:Investing:Fees"}, "holdings", "expense_account"),
        ({"holdings": "Assets:Broker:Settlement"}, "holdings", "same_account"),
        ({"source": "Assets:Broker:Nowhere"}, "source", "unknown_account"),
        ({"target": "晚餐"}, "target", "unknown_field"),
    ],
)
def test_trade_rejections_write_nothing(
    broker: InProcess, changes: dict[str, str], field: str, code: str
) -> None:
    original = broker.txns.read_text(encoding="utf-8")

    status, body = broker.trade({**BUY, **changes})
    assert (status, body["error"]["field"], body["error"]["code"]) == (422, field, code)
    assert broker.txns.read_text(encoding="utf-8") == original


def test_trade_rejects_a_body_that_is_not_an_object(broker: InProcess) -> None:
    status, body = broker.trade([BUY])
    assert (status, body["error"]["code"]) == (422, "invalid_body")


def test_mcp_tools_list_has_add_trade(broker: InProcess) -> None:
    tools = {tool["name"]: tool for tool in broker.result(rpc("tools/list"))["tools"]}
    schema = tools["add_trade"]["inputSchema"]
    assert set(schema["properties"]) == set(TRADE_FIELDS)
    assert schema["required"] == ["source", "holdings", "commodity", "units", "price", "key"]
    assert schema["additionalProperties"] is False


def test_mcp_add_trade_writes_the_entry(broker: InProcess) -> None:
    result = broker.result(call("add_trade", BUY))
    assert result["isError"] is False
    assert result["structuredContent"] == {
        "created": True,
        "link": "ik-t1",
        "entry": BUY_ENTRY,
        "errors": {"before": 0, "after": 0},
    }
    assert broker.trade(BUY) == (200, {"created": False, "link": "ik-t1", "entry": BUY_ENTRY})


def test_mcp_add_trade_rejection_is_a_tool_error(broker: InProcess) -> None:
    result = broker.result(call("add_trade", {**BUY, "total": "1"}))
    assert result["isError"] is True
    assert result["structuredContent"]["error"]["code"] == "total_below_cost"


def test_retry_before_the_reload_lands(in_process: InProcess, monkeypatch: Any) -> None:
    # Another request thread has claimed every reload and is still loading.
    monkeypatch.setattr(FavaLedger, "changed", lambda _: False)

    assert in_process.add(DINNER)[0] == 201
    assert in_process.add(DINNER) == (
        200,
        {"created": False, "link": "ik-d1", "entry": DINNER_ENTRY},
    )
    assert in_process.txns.read_text(encoding="utf-8").count("^ik-d1") == 1


def test_key_reused_for_another_transaction(in_process: InProcess) -> None:
    assert in_process.add(DINNER)[0] == 201
    status, body = in_process.add({**DINNER, "amount": "200"})
    assert (status, body["error"]["code"], body["entry"]) == (409, "key_conflict", DINNER_ENTRY)
    assert in_process.txns.read_text(encoding="utf-8").count("^ik-d1") == 1


def test_retry_after_the_entry_was_approved(in_process: InProcess) -> None:
    assert in_process.add(DINNER)[0] == 201
    text = in_process.txns.read_text(encoding="utf-8")
    in_process.txns.write_text(text.replace("2026-09-24 ! ^ik-d1", "2026-09-24 * ^ik-d1"))

    status, body = in_process.add(DINNER)
    assert (status, body["entry"]) == (200, DINNER_ENTRY.replace(" ! ", " * "))


REPAID = {
    **DINNER,
    "narration": "手機",
    "payee": "小明",
    "tags": ["reimburse", "family"],
    "meta": {"via": "line-pay", "note": "還代墊"},
    "key": "r1",
}
REPAID_ENTRY = (
    '2026-09-24 ! "小明" "手機" #family #reimburse ^ik-r1\n'
    '  note: "還代墊"\n'
    '  via: "line-pay"\n'
    "  Expenses:Food:Dinner                                  190 TWD\n"
    "  Assets:TW:Cash                                       -190 TWD\n"
)


def test_payee_tags_and_meta_retry_in_any_order(in_process: InProcess) -> None:
    original = in_process.txns.read_text(encoding="utf-8")
    assert in_process.add(REPAID) == (
        201,
        {
            "created": True,
            "link": "ik-r1",
            "entry": REPAID_ENTRY,
            "errors": {"before": 0, "after": 0},
        },
    )
    assert in_process.txns.read_text(encoding="utf-8") == original + "\n" + REPAID_ENTRY

    # A new app has only the file, so the retry compares against the parsed entry.
    ledger = in_process.txns.parent.parent / "main.beancount"
    restarted = InProcess(create_app([str(ledger)], poll_watcher=True), in_process.txns)
    reordered = {
        **REPAID,
        "tags": ["family", "reimburse", "family"],
        "meta": {"note": "還代墊", "via": "line-pay"},
    }
    assert restarted.add(reordered) == (
        200,
        {"created": False, "link": "ik-r1", "entry": REPAID_ENTRY},
    )

    status, body = restarted.add({**REPAID, "tags": ["reimburse"]})
    assert (status, body["error"]["code"], body["entry"]) == (409, "key_conflict", REPAID_ENTRY)
    assert in_process.txns.read_text(encoding="utf-8").count("^ik-r1") == 1


def test_meta_and_time_share_one_order(in_process: InProcess) -> None:
    timed = {k: v for k, v in REPAID.items() if k != "date"}
    status, body = in_process.add(
        {**timed, "time": "2026-09-24T23:00:00Z", "tags": [], "key": "r2"}
    )
    assert (status, body["entry"]) == (
        201,
        (
            '2026-09-25 ! "小明" "手機" ^ik-r2\n'
            '  note: "還代墊"\n'
            '  time: "07:00:00"\n'
            '  via: "line-pay"\n'
            "  Expenses:Food:Dinner                                  190 TWD\n"
            "  Assets:TW:Cash                                       -190 TWD\n"
        ),
    )


def test_link_on_a_note_is_not_a_transaction(in_process: InProcess) -> None:
    with in_process.txns.open("a", encoding="utf-8") as txns:
        txns.write('\n2026-09-01 note Assets:TW:Cash "wallet" ^ik-d1\n')

    assert in_process.add(DINNER)[0] == 201


def test_mcp_discover(in_process: InProcess) -> None:
    assert in_process.result(rpc("server/discover")) == {
        "supportedVersions": ["2026-07-28"],
        "capabilities": {"tools": {}},
        "ttlMs": 3600000,
        "cacheScope": "private",
        "resultType": "complete",
        "_meta": SERVER_META,
    }


def test_mcp_tools_list(in_process: InProcess) -> None:
    result = in_process.result(rpc("tools/list"))
    tools = {tool["name"]: tool for tool in result["tools"]}
    assert list(tools) == ["list_accounts", "query", "add_transaction", "add_trade"]
    assert (result["resultType"], result["ttlMs"], result["cacheScope"]) == (
        "complete",
        3600000,
        "private",
    )
    assert result["_meta"] == SERVER_META
    assert tools["add_transaction"]["inputSchema"]["required"] == ["source", "key"]
    assert tools["query"]["inputSchema"]["required"] == ["query_string"]


def test_mcp_list_accounts_matches_rest(in_process: InProcess) -> None:
    rest = in_process.get("/api/ledger_data")
    result = in_process.result(call("list_accounts", {}))
    assert result["isError"] is False
    assert result["structuredContent"] == rest.get_json()
    assert result["content"] == [{"type": "text", "text": rest.get_data(as_text=True)}]
    assert result["structuredContent"]["data"]["account_details"]["Assets:TW:Cash"]["meta"] == {
        "filename": str(in_process.txns.parent.parent / "main.beancount"),
        "lineno": 11,
        "name-zh": "錢包",
    }


def test_mcp_query_matches_rest(in_process: InProcess) -> None:
    rest = in_process.get("/api/query", query_string=BALANCES)
    result = in_process.result(call("query", {"query_string": BALANCES}))
    assert result["isError"] is False
    assert result["structuredContent"] == rest.get_json()
    assert result["content"] == [{"type": "text", "text": rest.get_data(as_text=True)}]
    assert result["structuredContent"]["data"]["rows"][0] == ["Assets:TW:Cash", {"TWD": 4850}]

    result = in_process.result(call("query", {"query_string": "SELEC"}))
    assert (result["isError"], result["structuredContent"]) == (True, {"error": QUERY_REJECTED})
    assert json.loads(result["content"][0]["text"]) == result["structuredContent"]

    result = in_process.result(call("query", {"query_string": "SELECT FROM"}))
    assert (result["isError"], result["structuredContent"]) == (
        True,
        {"error": "Query parse error: syntax error."},
    )

    result = in_process.result(call("query", {}))
    assert (result["isError"], result["structuredContent"]) == (
        True,
        {"error": "Send 'query_string' as a string."},
    )


QUERY_REJECTED = "Only SELECT, BALANCES, JOURNAL, and PRINT queries are allowed."


class ShellSpy:
    """Counts queries that reach fava's query shell and opens of one path."""

    def __init__(self, monkeypatch: Any, path: Path) -> None:
        self.queries: list[str] = []
        self.opens = 0
        execute = QueryShell.execute_query_serialised
        real_open = builtins.open

        def spy_execute(shell: QueryShell, entries: Any, query: str) -> Any:
            self.queries.append(query)
            return execute(shell, entries, query)

        def spy_open(file: Any, *args: Any, **kwargs: Any) -> Any:
            if str(file) == str(path):
                self.opens += 1
            return real_open(file, *args, **kwargs)

        monkeypatch.setattr(QueryShell, "execute_query_serialised", spy_execute)
        monkeypatch.setattr(builtins, "open", spy_open)


@pytest.mark.parametrize(
    "arguments",
    [{}, {"query_string": None}, {"query_string": ["SELECT"]}, {"query_string": {"q": "SELECT"}}],
)
def test_mcp_query_checks_the_type_before_the_statement(
    in_process: InProcess, arguments: dict[str, Any]
) -> None:
    result = in_process.result(call("query", arguments))
    assert (result["isError"], result["structuredContent"]) == (
        True,
        {"error": "Send 'query_string' as a string."},
    )


def test_mcp_query_runs_only_read_only_statements(
    in_process: InProcess, tmp_path: Path, monkeypatch: Any
) -> None:
    target = tmp_path / "target.beancount"
    target.write_text("; untouched\n", encoding="utf-8")
    spy = ShellSpy(monkeypatch, target)
    for query in (
        ".help",
        f".help {target}",
        f"　.help {target}",
        f"\u0085.help {target}",
        "CREATE TABLE t (x int)",
        f"RUN {target}",
        "?",
        f"!cat {target}",
        "/* x */ .help",
        "-- x\n.help",
        "",
        "SELECT_x",
        "ſelect 1",
    ):
        result = in_process.result(call("query", {"query_string": query}))
        assert (result["isError"], result["structuredContent"]) == (
            True,
            {"error": QUERY_REJECTED},
        ), query
    assert (spy.queries, spy.opens) == ([], 0)
    assert target.read_text(encoding="utf-8") == "; untouched\n"
    assert sorted(path.name for path in tmp_path.iterdir()) == ["ledger", "target.beancount"]

    result = in_process.result(call("query", {"query_string": "BALANCES"}))
    assert result["isError"] is False
    assert result["structuredContent"]["data"]["rows"][0] == ["Assets:TW:Cash", {"TWD": 4850}]


@pytest.mark.parametrize(
    ("query", "kind"),
    [
        (BALANCES, "table"),
        ("BALANCES", "table"),
        ("　 select\naccount", "table"),
        ("JOURNAL 'Assets:TW:Cash'", "table"),
        ("PRINT", "string"),
    ],
)
def test_query_keywords_keep_their_result_shape(
    in_process: InProcess, query: str, kind: str
) -> None:
    rest = in_process.get("/api/query", query_string=query)
    result = in_process.result(call("query", {"query_string": query}))
    assert (rest.status_code, result["isError"]) == (200, False)
    data = rest.get_json()["data"]
    assert result["structuredContent"]["data"] == data
    assert data["t"] == kind
    if kind == "table":
        assert data["rows"]
    else:
        assert isinstance(data["contents"], str)


# Request targets go out unnormalized, as a client would send them to cheroot. A reverse
# proxy that normalizes the path before fava sees it is not covered here.
QUERY_HTTP_CASES = [
    ("GET", "/agent/api/query?query_string=.help", 403),
    ("GET", "/agent/api/query?query_string=%E3%80%80.help", 403),
    ("GET", "/agent/api/query?query_string=%C2%85.help", 403),
    ("GET", "/agent/api/query?query_string=%0D.help", 403),
    ("GET", "/agent/api/query?query_string=%00.help", 403),
    ("GET", "/agent/api/query?query_string=CREATE%20TABLE%20t%20(x%20int)", 403),
    ("GET", "/agent/api/query/?query_string=.help", 403),
    ("GET", "/agent/api/%71uery?query_string=.help", 403),
    ("GET", "/agent/x/../api/query?query_string=.help", 403),
    ("GET", "/agent/api/%71uery", 400),
    ("GET", "/agent/api/%2571uery?query_string=.help", 404),
    ("GET", "/agent/api/QUERY?query_string=.help", 404),
    ("GET", "/agent//api/query?query_string=.help", 403),
    ("HEAD", "/agent/api/query?query_string=.help", 403),
    ("OPTIONS", "/agent/api/query?query_string=.help", 403),
    ("POST", "/agent/api/query?query_string=.help", 403),
    ("GET", "/agent/api/query?query_string=SELECT%201&query_string=.help", 403),
    ("GET", "/agent/api/query?query_string=.help&query_string=SELECT%201", 403),
    ("GET", "/agent/api/query?query_string=%FF", 403),
    ("GET", "/agent/api/query?query_string=SELECT%20%FF", 500),
    ("GET", "/agent/api/query?query_string=BALANCES", 200),
]


def raw_request(port: int, method: str, target: str, token: str) -> tuple[int, bytes]:
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=30)
    try:
        connection.putrequest(method, target, skip_accept_encoding=True)
        connection.putheader("Authorization", f"Bearer {token}")
        connection.endheaders()
        response = connection.getresponse()
        return response.status, response.read()
    finally:
        connection.close()


@pytest.fixture
def guarded_port(tmp_path: Path) -> Iterator[int]:
    shutil.copytree(AGENT_LEDGER, tmp_path / "ledger")
    token = tmp_path / "agent-token"
    token.write_text(f"{AGENT_TOKEN}\n")
    app = create_app([str(tmp_path / "ledger" / "main.beancount")], poll_watcher=True)
    app.wsgi_app = guard(app.wsgi_app, load_credentials({"AGENT_API_TOKEN_FILE": str(token)}))
    server = Server(("127.0.0.1", 0), app)
    server.prepare()
    threading.Thread(target=server.serve, daemon=True).start()
    yield server.bind_addr[1]
    server.stop()


@pytest.mark.parametrize(("method", "target", "status"), QUERY_HTTP_CASES)
def test_guarded_query_over_http(
    guarded_port: int, tmp_path: Path, monkeypatch: Any, method: str, target: str, status: int
) -> None:
    spy = ShellSpy(monkeypatch, tmp_path / "target.beancount")
    code, body = raw_request(guarded_port, method, target, AGENT_TOKEN)
    assert code == status
    if status == 403:
        assert body in (b"403 Forbidden", b"")
        assert spy.queries == []
    assert spy.opens == 0


def test_guarded_query_does_not_open_a_named_path(
    guarded_port: int, tmp_path: Path, monkeypatch: Any
) -> None:
    target = tmp_path / "target.beancount"
    target.write_text("; untouched\n", encoding="utf-8")
    spy = ShellSpy(monkeypatch, target)
    for query in (f".help {target}", f"\n.help {target}", f"RUN {target}", f"!cat {target}"):
        url = f"/agent/api/query?query_string={urllib.parse.quote(query)}"
        assert raw_request(guarded_port, "GET", url, AGENT_TOKEN) == (403, b"403 Forbidden")
    assert (spy.queries, spy.opens) == ([], 0)
    assert target.read_text(encoding="utf-8") == "; untouched\n"

    status, body = raw_request(
        guarded_port, "GET", "/agent/api/query?query_string=BALANCES", AGENT_TOKEN
    )
    assert (status, json.loads(body)["data"]["t"]) == (200, "table")


def test_guarded_query_in_the_image(fava: Fava) -> None:
    original = fava.txns()
    for method, target, status in QUERY_HTTP_CASES:
        assert raw_request(fava.port, method, target, AGENT_TOKEN)[0] == status, (method, target)
    assert fava.txns() == original

    status, body = fava.request("GET", "/api/query?query_string=BALANCES")
    assert (status, body["data"]["rows"][0]) == (200, ["Assets:TW:Cash", {"TWD": 4850}])


def test_mcp_add_transaction_writes_the_entry(in_process: InProcess) -> None:
    original = in_process.txns.read_text(encoding="utf-8")

    result = in_process.result(call("add_transaction", DINNER))
    assert result["isError"] is False
    assert result["structuredContent"] == {
        "created": True,
        "link": "ik-d1",
        "entry": DINNER_ENTRY,
        "errors": {"before": 0, "after": 0},
    }
    assert json.loads(result["content"][0]["text"]) == result["structuredContent"]
    assert in_process.txns.read_text(encoding="utf-8") == original + "\n" + DINNER_ENTRY


def test_mcp_add_transaction_with_payee_tags_meta(in_process: InProcess) -> None:
    result = in_process.result(call("add_transaction", REPAID))
    assert (result["isError"], result["structuredContent"]) == (
        False,
        {
            "created": True,
            "link": "ik-r1",
            "entry": REPAID_ENTRY,
            "errors": {"before": 0, "after": 0},
        },
    )


def test_mcp_schema_says_targets_are_expense_accounts(in_process: InProcess) -> None:
    tools = {tool["name"]: tool for tool in in_process.result(rpc("tools/list"))["tools"]}
    targets = tools["add_transaction"]["inputSchema"]["properties"]["targets"]
    assert "name_expenses" in targets["description"]
    assert "name_expenses" in targets["items"]["properties"]["account"]["description"]


def test_mcp_schema_lists_every_request_field(in_process: InProcess) -> None:
    tools = {tool["name"]: tool for tool in in_process.result(rpc("tools/list"))["tools"]}
    assert set(tools["add_transaction"]["inputSchema"]["properties"]) == set(FIELDS)


def test_mcp_rejection_is_a_tool_error(in_process: InProcess) -> None:
    original = in_process.txns.read_text(encoding="utf-8")
    ambiguous = {**DINNER, "target": "午餐"}

    result = in_process.result(call("add_transaction", ambiguous))
    assert result["isError"] is True
    assert result["structuredContent"] == {
        "error": {
            "field": "target",
            "code": "ambiguous_account",
            "message": "'午餐' matches more than one account; send one of the candidates.",
            "candidates": ["Expenses:Food:Lunch", "Expenses:Work:Lunch"],
        }
    }
    assert result["structuredContent"] == in_process.add(ambiguous)[1]
    assert json.loads(result["content"][0]["text"]) == result["structuredContent"]
    assert in_process.txns.read_text(encoding="utf-8") == original


def test_mcp_shares_the_key_with_rest(in_process: InProcess) -> None:
    shared = {**DINNER, "key": "shared"}
    assert in_process.add(shared)[0] == 201

    result = in_process.result(call("add_transaction", shared))
    assert result["structuredContent"]["created"] is False
    assert in_process.txns.read_text(encoding="utf-8").count("^ik-shared") == 1


SPLIT = {
    "date": "2026-09-24",
    "source": "錢包",
    "targets": [{"account": "晚餐", "amount": "190"}, {"account": "公務/午餐", "amount": "80.5"}],
    "narration": "收據",
    "key": "s1",
}
SPLIT_ENTRY = (
    '2026-09-24 ! "收據" ^ik-s1\n'
    "  Expenses:Food:Dinner                                  190 TWD\n"
    "  Expenses:Work:Lunch                                  80.5 TWD\n"
    "  Assets:TW:Cash                                     -270.5 TWD\n"
)


def test_split_dry_run_lists_every_posting(in_process: InProcess) -> None:
    original = in_process.txns.read_text(encoding="utf-8")
    assert in_process.add({**SPLIT, "dry_run": True}) == (
        200,
        {"created": False, "dry_run": True, "link": "ik-s1", "entry": SPLIT_ENTRY},
    )
    assert in_process.txns.read_text(encoding="utf-8") == original


def test_split_retry_keeps_the_posting_order(in_process: InProcess) -> None:
    original = in_process.txns.read_text(encoding="utf-8")
    assert in_process.add(SPLIT) == (
        201,
        {
            "created": True,
            "link": "ik-s1",
            "entry": SPLIT_ENTRY,
            "errors": {"before": 0, "after": 0},
        },
    )
    assert in_process.add(SPLIT) == (200, {"created": False, "link": "ik-s1", "entry": SPLIT_ENTRY})

    reordered = {**SPLIT, "targets": SPLIT["targets"][::-1]}
    status, body = in_process.add(reordered)
    assert (status, body["error"]["code"], body["entry"]) == (409, "key_conflict", SPLIT_ENTRY)
    assert in_process.txns.read_text(encoding="utf-8") == original + "\n" + SPLIT_ENTRY


def ledger_copy(tmp_path: Path, name: str) -> InProcess:
    shutil.copytree(AGENT_LEDGER, tmp_path / name)
    app = create_app([str(tmp_path / name / "main.beancount")], poll_watcher=True)
    return InProcess(app, tmp_path / name / "txns" / "2026.beancount")


@pytest.mark.parametrize(
    "body",
    [
        SPLIT,
        {**SPLIT, "dry_run": True},
        DINNER,
        {
            **SPLIT,
            "targets": [*SPLIT["targets"], {"account": "Expenses:Food:Dinner", "amount": "1"}],
        },
        {**SPLIT, "target": "晚餐"},
        {**SPLIT, "targets": []},
    ],
    ids=["split", "split dry run", "single target", "duplicate account", "both forms", "empty"],
)
def test_mcp_and_rest_return_the_same_body(tmp_path: Path, body: dict[str, Any]) -> None:
    # Each side writes to its own copy, so both see the same ledger before the request.
    rest, mcp = ledger_copy(tmp_path, "rest"), ledger_copy(tmp_path, "mcp")
    status, rest_body = rest.add(body)
    result = mcp.result(call("add_transaction", body))
    assert result["structuredContent"] == rest_body
    assert result["isError"] is (status >= 400)
    assert rest.txns.read_bytes() == mcp.txns.read_bytes()


def test_spending_reads_back_every_target_of_a_split(spending_app: SpendingApp) -> None:
    split = {
        "date": "2026-10-05",
        "source": "錢包",
        "targets": [
            {"account": "晚餐", "amount": "120"},
            {"account": "日用/雜貨", "amount": "35.5"},
        ],
        "key": "split",
    }
    response = spending_app.app.test_client().post(
        "/spending/extension/AgentApi/transactions",
        data=json.dumps(split),
        content_type="application/json",
    )
    assert response.status_code == 201

    txn = next(t for t in spending_app.day("2026-10-05")["transactions"] if t["key"] == "split")
    assert (txn["expenses"], txn["funding"]) == (
        [
            {
                "account": "Expenses:Food:Dinner",
                "name_zh": "食物/晚餐",
                "number": "120",
                "currency": "TWD",
            },
            {
                "account": "Expenses:Daily:Groceries",
                "name_zh": "日用/雜貨",
                "number": "35.5",
                "currency": "TWD",
            },
        ],
        [{"account": "Assets:TW:Cash", "name_zh": "錢包", "number": "-155.5", "currency": "TWD"}],
    )


def test_split_targets_follow_the_ledger_expenses_root(tmp_path: Path) -> None:
    ledger = tmp_path / "main.beancount"
    ledger.write_text(
        'option "title" "Costs"\n'
        'option "operating_currency" "TWD"\n'
        'option "name_expenses" "Costs"\n'
        'option "name_income" "CostsBack"\n'
        '2020-01-01 custom "fava-extension" "beancount_agent_api"\n'
        "2026-01-01 open Assets:Cash TWD\n"
        "2026-01-01 open Costs:Food TWD\n"
        "2026-01-01 open Costs:Gift TWD\n"
        "2026-01-01 open CostsBack:Refund TWD\n",
        encoding="utf-8",
    )
    app = create_app([str(ledger)], poll_watcher=True)

    def add(body: dict[str, Any]) -> tuple[int, Any]:
        response = app.test_client().post(
            "/costs/extension/AgentApi/transactions",
            data=json.dumps(body),
            content_type="application/json",
        )
        return response.status_code, response.get_json()

    split = {"date": "2026-10-05", "source": "Assets:Cash", "key": "c1"}
    # CostsBack shares the text prefix but is another root.
    status, body = add(
        {**split, "targets": [_target("Costs:Food", "100"), _target("CostsBack:Refund", "20")]}
    )
    assert (status, body["error"]["field"], body["error"]["code"]) == (
        422,
        "targets[1].account",
        "not_expense_account",
    )
    assert "Costs" in body["error"]["message"]
    single = {**split, "target": "CostsBack:Refund", "amount": "20", "dry_run": True}
    assert add(single)[0] == 200

    assert (
        add({**split, "targets": [_target("Costs:Food", "100"), _target("Costs:Gift", "20")]})[0]
        == 201
    )
    spent = (
        app.test_client()
        .post(
            "/costs/extension/AgentApi/spending",
            data=json.dumps({"date": "2026-10-05"}),
            content_type="application/json",
        )
        .get_json()
    )
    assert [e["account"] for e in spent["transactions"][0]["expenses"]] == [
        "Costs:Food",
        "Costs:Gift",
    ]


def _target(account: str, amount: str) -> dict[str, str]:
    return {"account": account, "amount": amount}


def test_mcp_names_the_supported_version_for_legacy_clients(in_process: InProcess) -> None:
    response = in_process.mcp(rpc("initialize"))
    assert (response.status_code, response.get_json()) == (
        404,
        {
            "jsonrpc": "2.0",
            "id": 1,
            "error": {
                "code": -32601,
                "message": "Method not found: initialize. This server speaks MCP 2026-07-28 only.",
            },
        },
    )


def test_mcp_decodes_the_base64_name_sentinel(in_process: InProcess) -> None:
    body = call("list_accounts", {})
    headers = {**mcp_headers(body), "Mcp-Name": "=?base64?bGlzdF9hY2NvdW50cw==?="}
    response = in_process.mcp(body, headers)
    assert (response.status_code, response.get_json()["result"]["isError"]) == (200, False)


LIST_HEADERS = {"MCP-Protocol-Version": VERSION, "Mcp-Method": "tools/list"}
LEGACY_META = {**META, "io.modelcontextprotocol/protocolVersion": "2025-11-25"}
LADDER_CASES = [
    ("POST", rpc("tools/list"), {"Mcp-Method": "tools/list"}, 400, -32020, None),
    ("POST", rpc("tools/list"), {**LIST_HEADERS, "Mcp-Method": "tools/call"}, 400, -32020, None),
    (
        "POST",
        call("query", {"query_string": BALANCES}),
        {**LIST_HEADERS, "Mcp-Method": "tools/call", "Mcp-Name": "list_accounts"},
        400,
        -32020,
        None,
    ),
    (
        "POST",
        {**rpc("tools/list"), "params": {"_meta": LEGACY_META}},
        {**LIST_HEADERS, "MCP-Protocol-Version": "2025-11-25"},
        400,
        -32022,
        {"supported": ["2026-07-28"], "requested": "2025-11-25"},
    ),
    ("POST", {**rpc("tools/list"), "params": {}}, None, 400, -32602, None),
    ("POST", rpc("initialize"), None, 404, -32601, None),
    ("POST", rpc("resources/list"), None, 404, -32601, None),
    ("POST", [rpc("tools/list")], LIST_HEADERS, 400, -32600, None),
    ("POST", "{not json", LIST_HEADERS, 400, -32700, None),
    pytest.param("POST", "[" * 1000000, LIST_HEADERS, 400, -32700, None, id="deep-nesting"),
    ("POST", call("nope", {}), None, 400, -32602, None),
    ("POST", {"jsonrpc": "2.0", "method": "notifications/initialized"}, {}, 202, None, None),
    ("GET", rpc("tools/list"), None, 405, None, None),
    ("DELETE", rpc("tools/list"), None, 405, None, None),
    ("POST", rpc("tools/list"), {**LIST_HEADERS, "Origin": "http://evil"}, 403, -32600, None),
]


@pytest.mark.parametrize(("method", "body", "headers", "status", "code", "data"), LADDER_CASES)
def test_mcp_error_ladder(
    in_process: InProcess,
    method: str,
    body: Any,
    headers: dict[str, str] | None,
    status: int,
    code: int | None,
    data: Any,
) -> None:
    response = in_process.mcp(body, headers, method)
    assert response.status_code == status
    if code is None:
        assert response.get_data() == b""
    else:
        error = response.get_json()["error"]
        assert (error["code"], error.get("data")) == (code, data)
    if status == 405:
        assert response.headers["Allow"] == "POST"


def test_mcp_malformed_mcp_name_is_a_header_mismatch(in_process: InProcess) -> None:
    body = rpc("tools/call", {"arguments": {}})
    headers = {**LIST_HEADERS, "Mcp-Method": "tools/call"}
    for name in ("=?base64?!!?=", "=?base64?bGlzdF9hY2NvdW50cx==?=", "é"):
        response = in_process.mcp(body, {**headers, "Mcp-Name": name})
        assert (response.status_code, response.get_json()["error"]["code"]) == (400, -32020)


def test_mcp_error_echoes_a_readable_id(in_process: InProcess) -> None:
    response = in_process.mcp({**rpc("tools/list"), "id": 7, "params": None}, LIST_HEADERS)
    assert (response.status_code, response.get_json()["id"]) == (400, 7)


def test_mcp_echoes_a_lone_surrogate_id(in_process: InProcess) -> None:
    response = in_process.mcp(json.dumps({**rpc("tools/list"), "id": "\ud800"}), LIST_HEADERS)
    assert (response.status_code, response.get_json()["id"]) == (200, "\ud800")


def test_mcp_log_names_only_known_methods(in_process: InProcess, capsys: Any) -> None:
    forged = "tools/list\nmcp tools/call add_transaction 200"
    in_process.mcp({**rpc("tools/list"), "method": forged}, LIST_HEADERS)
    in_process.mcp({"jsonrpc": "2.0", "method": forged}, {})
    in_process.result(rpc("tools/list"))
    assert capsys.readouterr().err == "mcp - - 404 -32601\nmcp - - 202\nmcp tools/list - 200\n"


SPENDING_LEDGER = REPO / "tests" / "fixtures" / "spending-ledger"
SPENDING = "/spending/extension/AgentApi/spending"
WEB_123 = {
    "date": "2026-10-05",
    "flag": "!",
    "payee": "全聯",
    "narration": "採買與晚餐",
    "key": "web-123",
    "expenses": [
        {
            "account": "Expenses:Daily:Groceries",
            "name_zh": "日用/雜貨",
            "number": "300",
            "currency": "TWD",
        },
        {
            "account": "Expenses:Food:Dinner",
            "name_zh": "食物/晚餐",
            "number": "150",
            "currency": "TWD",
        },
    ],
    "funding": [
        {
            "account": "Liabilities:Card:Cathay",
            "name_zh": "國泰卡",
            "number": "-450",
            "currency": "TWD",
        }
    ],
}
REFUND = {
    "date": "2026-10-05",
    "flag": "*",
    "payee": "全聯",
    "narration": "退貨",
    "key": None,
    "expenses": [
        {
            "account": "Expenses:Daily:Groceries",
            "name_zh": "日用/雜貨",
            "number": "-50",
            "currency": "TWD",
        }
    ],
    "funding": [
        {
            "account": "Liabilities:Card:Cathay",
            "name_zh": "國泰卡",
            "number": "50",
            "currency": "TWD",
        }
    ],
}
HOTEL = {
    "date": "2026-10-05",
    "flag": "!",
    "payee": "Hotel",
    "narration": "訂金",
    "key": None,
    "expenses": [
        {"account": "Expenses:Travel", "name_zh": None, "number": "10.50", "currency": "USD"}
    ],
    "funding": [
        {
            "account": "Liabilities:Card:Cathay",
            "name_zh": "國泰卡",
            "number": "-337.050",
            "currency": "TWD",
        }
    ],
}
OCTOBER = {
    "month": "2026-10",
    "total": [{"currency": "TWD", "number": "680"}, {"currency": "USD", "number": "30.50"}],
    "pending": [{"currency": "TWD", "number": "450"}, {"currency": "USD", "number": "10.50"}],
}


@dataclass(frozen=True)
class SpendingApp:
    app: Any
    txns: Path

    def read(self, body: object) -> tuple[int, Any]:
        response = self.app.test_client().post(
            SPENDING, data=json.dumps(body), content_type="application/json"
        )
        return response.status_code, response.get_json()

    def day(self, date: str) -> Any:
        status, body = self.read({"date": date})
        assert status == 200, body
        return body

    def without_ids(self, date: str) -> Any:
        body = self.day(date)
        for txn in body["transactions"]:
            assert txn.pop("id")
        return body


@pytest.fixture
def spending_app(tmp_path: Path) -> SpendingApp:
    shutil.copytree(SPENDING_LEDGER, tmp_path / "ledger")
    app = create_app([str(tmp_path / "ledger" / "main.beancount")], poll_watcher=True)
    return SpendingApp(app, tmp_path / "ledger" / "txns.beancount")


class Background:
    """Runs one work on a daemon thread.

    A ThreadPoolExecutor joins its threads on exit and at interpreter shutdown, so a stuck
    work would hang the run past any result() timeout. A daemon thread holds up neither.

    Every passing path joins its works, so a work that outlives its test means that test has
    already failed. If the work resumes later, it runs through the class patches of later
    tests, so failures after the first one in such a run can be consequences of it.
    """

    def __init__(self, work: Callable[[], Any]) -> None:
        self._outcome: tuple[bool, Any] | None = None
        self._thread = threading.Thread(target=self._run, args=(work,), daemon=True)
        self._thread.start()

    def _run(self, work: Callable[[], Any]) -> None:
        try:
            self._outcome = (True, work())
        except BaseException as error:  # noqa: BLE001  # re-raised in result()
            self._outcome = (False, error)

    def result(self, deadline: float) -> Any:
        self._thread.join(max(0.0, deadline - time.monotonic()))
        if self._thread.is_alive() or self._outcome is None:
            pytest.fail("a background work did not finish before the deadline")
        ok, value = self._outcome
        if not ok:
            raise value
        return value


def run_together(*works: Callable[[], Any], timeout: float) -> list[Any]:
    started = [Background(work) for work in works]
    deadline = time.monotonic() + timeout
    return [work.result(deadline) for work in started]


def test_spending_lists_the_day_and_sums_the_month(spending_app: SpendingApp) -> None:
    # The cash withdrawal on 2026-10-05 has no expense posting, so it is not listed.
    assert spending_app.without_ids("2026-10-05") == {
        "date": "2026-10-05",
        "transactions": [WEB_123, REFUND, HOTEL],
        "month": OCTOBER,
        "ledger_errors": 0,
    }
    assert spending_app.without_ids("2026-10-31") == {
        "date": "2026-10-31",
        "transactions": [
            {
                "date": "2026-10-31",
                "flag": "*",
                "payee": None,
                "narration": "月底晚餐",
                "key": None,
                "expenses": [
                    {
                        "account": "Expenses:Food:Dinner",
                        "name_zh": "食物/晚餐",
                        "number": "200",
                        "currency": "TWD",
                    }
                ],
                "funding": [
                    {
                        "account": "Assets:TW:Cash",
                        "name_zh": "錢包",
                        "number": "-200",
                        "currency": "TWD",
                    }
                ],
            }
        ],
        "month": OCTOBER,
        "ledger_errors": 0,
    }
    september = spending_app.without_ids("2026-09-30")
    assert [txn["narration"] for txn in september["transactions"]] == ["月底宵夜"]
    assert september["month"] == {
        "month": "2026-09",
        "total": [{"currency": "TWD", "number": "100"}],
        "pending": [],
    }
    november = spending_app.without_ids("2026-11-02")
    assert (november["transactions"], november["month"]["total"]) == (
        [],
        [{"currency": "TWD", "number": "999"}],
    )


def test_spending_id_names_the_entry_in_fava(spending_app: SpendingApp) -> None:
    ids = [txn["id"] for txn in spending_app.day("2026-10-05")["transactions"]]
    first_lines = []
    for id_ in ids:
        response = spending_app.app.test_client().get(
            "/spending/api/source_slice", query_string={"entry_hash": id_}
        )
        first_lines.append(response.get_json()["data"]["slice"].splitlines()[0])
    assert first_lines == [
        '2026-10-05 ! "全聯" "採買與晚餐" ^ik-web-123',
        '2026-10-05 * "全聯" "退貨"',
        '2026-10-05 ! "Hotel" "訂金"',
    ]


@pytest.mark.parametrize(
    ("body", "field", "code"),
    [
        ({"date": "2026-10-01 OR TRUE"}, "date", "invalid_date"),
        ({"date": "20261001"}, "date", "invalid_date"),
        ({"date": "2026-02-30"}, "date", "invalid_date"),
        ({"date": "9999-12-15"}, "date", "invalid_date"),
        ({"date": 20261001}, "date", "invalid_date"),
        ({"date": "2026-10-01", "to": "2026-10-31"}, "to", "unknown_field"),
        ({}, "date", "missing"),
        (["2026-10-01"], "", "invalid_body"),
    ],
)
def test_spending_rejections(
    spending_app: SpendingApp, body: object, field: str, code: str
) -> None:
    status, response = spending_app.read(body)
    assert (status, response["error"]["field"], response["error"]["code"]) == (422, field, code)


def test_spending_sees_an_approval_in_fava(spending_app: SpendingApp) -> None:
    client = spending_app.app.test_client()
    id_ = spending_app.day("2026-10-05")["transactions"][0]["id"]
    source = client.get("/spending/api/source_slice", query_string={"entry_hash": id_})
    data = source.get_json()["data"]
    approved = client.put(
        "/spending/api/source_slice",
        json={
            "entry_hash": id_,
            "source": data["slice"].replace(" ! ", " * ", 1),
            "sha256sum": data["sha256sum"],
        },
    )
    assert approved.status_code == 200

    body = spending_app.without_ids("2026-10-05")
    assert body["transactions"][0] == {**WEB_123, "flag": "*"}
    assert body["month"]["pending"] == [{"currency": "USD", "number": "10.50"}]


def test_spending_sees_a_write_through_the_api(spending_app: SpendingApp) -> None:
    response = spending_app.app.test_client().post(
        "/spending/extension/AgentApi/transactions",
        data=json.dumps(
            {"date": "2026-10-05", "source": "錢包", "target": "晚餐", "amount": "70", "key": "k"}
        ),
        content_type="application/json",
    )
    assert response.status_code == 201

    body = spending_app.without_ids("2026-10-05")
    assert [txn["key"] for txn in body["transactions"]] == ["web-123", None, None, "k"]
    assert body["month"]["pending"][0] == {"currency": "TWD", "number": "520"}


def test_spending_sees_an_edit_to_the_file(spending_app: SpendingApp) -> None:
    assert spending_app.day("2026-10-06")["transactions"] == []
    with spending_app.txns.open("a", encoding="utf-8") as txns:
        txns.write('\n2026-10-06 * "咖啡"\n  Expenses:Food:Dinner  60 TWD\n  Assets:TW:Cash\n')

    body = spending_app.day("2026-10-06")
    assert [txn["narration"] for txn in body["transactions"]] == ["咖啡"]
    assert body["month"]["total"][0] == {"currency": "TWD", "number": "740"}

    with spending_app.txns.open("a", encoding="utf-8") as txns:
        txns.write("\n2026-10-07 * broken\n")
    ledger_errors = spending_app.day("2026-10-06")["ledger_errors"]
    # fava's /api/errors does not reload, so it reads what the request above loaded.
    errors = spending_app.app.test_client().get("/spending/api/errors").get_json()["data"]
    assert ledger_errors == len(errors) > 0


def test_spending_uses_the_ledger_root_for_expenses(tmp_path: Path) -> None:
    ledger = tmp_path / "main.beancount"
    ledger.write_text(
        'option "title" "Spending"\n'
        'option "operating_currency" "TWD"\n'
        'option "name_expenses" "Costs"\n'
        'option "name_income" "CostsBack"\n'
        '2020-01-01 custom "fava-extension" "beancount_agent_api"\n'
        "2026-01-01 open Assets:Cash TWD\n"
        "2026-01-01 open Costs:Food TWD\n"
        "2026-01-01 open CostsBack:Refund TWD\n"
        '2026-10-05 ! "午餐"\n  Costs:Food  100 TWD\n  Assets:Cash\n'
        '2026-10-05 * "退款"\n  CostsBack:Refund  -30 TWD\n  Assets:Cash\n',
        encoding="utf-8",
    )
    app = SpendingApp(create_app([str(ledger)], poll_watcher=True), ledger)
    # CostsBack shares the text prefix but is another root, so the refund is not listed.
    body = app.without_ids("2026-10-05")
    hundred = [{"currency": "TWD", "number": "100"}]
    assert body == {
        "date": "2026-10-05",
        "transactions": [
            {
                "date": "2026-10-05",
                "flag": "!",
                "payee": None,
                "narration": "午餐",
                "key": None,
                "expenses": [
                    {"account": "Costs:Food", "name_zh": None, "number": "100", "currency": "TWD"}
                ],
                "funding": [
                    {"account": "Assets:Cash", "name_zh": None, "number": "-100", "currency": "TWD"}
                ],
            }
        ],
        "month": {"month": "2026-10", "total": hundred, "pending": hundred},
        "ledger_errors": 0,
    }


def test_spending_during_another_reload_is_old_until_the_next_read(
    spending_app: SpendingApp, monkeypatch: Any
) -> None:
    assert spending_app.day("2026-10-06")["month"]["total"][0]["number"] == "680"
    with spending_app.txns.open("a", encoding="utf-8") as txns:
        txns.write('\n2026-10-06 * "咖啡"\n  Expenses:Food:Dinner  60 TWD\n  Assets:TW:Cash\n')

    # Hold another request inside load_file, after fava's watcher has handed it the change.
    loading, release = threading.Event(), threading.Event()
    load = fava_core.load_uncached

    def held_load(*args: Any, **kwargs: Any) -> Any:
        loading.set()
        assert release.wait(30)
        return load(*args, **kwargs)

    monkeypatch.setattr(fava_core, "load_uncached", held_load)
    other = Background(lambda: spending_app.app.test_client().get("/spending/income_statement/"))
    try:
        assert loading.wait(30)
        during = spending_app.day("2026-10-06")
    finally:
        release.set()
    assert other.result(time.monotonic() + 30).status_code == 200

    assert (during["transactions"], during["month"]["total"][0]["number"]) == ([], "680")
    after = spending_app.day("2026-10-06")
    assert (
        [txn["narration"] for txn in after["transactions"]],
        after["month"]["total"][0]["number"],
    ) == (["咖啡"], "740")


def test_spending_relies_on_fava_to_reload(spending_app: SpendingApp, monkeypatch: Any) -> None:
    spending_app.day("2026-10-05")
    calls = []
    changed = FavaLedger.changed

    def counted(ledger: FavaLedger) -> bool:
        calls.append(ledger)
        return changed(ledger)

    monkeypatch.setattr(FavaLedger, "changed", counted)
    spending_app.day("2026-10-05")
    # One call is fava's before_request; a second would mean the endpoint reloads by itself.
    assert len(calls) == 1


def test_spending_ignores_filters_of_concurrent_queries(spending_app: SpendingApp) -> None:
    query = {"query_string": "SELECT date WHERE date = 2026-10-05"}
    expected = spending_app.day("2026-10-05")
    client = spending_app.app.test_client()
    rows = client.get("/spending/api/query", query_string=query).json["data"]["rows"]
    rounds = 200
    barrier = threading.Barrier(3, timeout=30)

    def filtered_query() -> tuple[int, int]:
        client = spending_app.app.test_client()
        barrier.wait()
        for _ in range(rounds):
            client.get("/spending/api/query", query_string={**query, "time": "2019"})
        return rounds, 0

    def unfiltered_query() -> tuple[int, int]:
        # The control: fava's own query endpoint reads the other request's filter.
        client = spending_app.app.test_client()
        barrier.wait()
        done = wrong = 0
        for _ in range(rounds):
            if client.get("/spending/api/query", query_string=query).json["data"]["rows"] != rows:
                wrong += 1
            done += 1
        return done, wrong

    def read_spending() -> tuple[int, int]:
        barrier.wait()
        done = wrong = 0
        for _ in range(rounds):
            if spending_app.read({"date": "2026-10-05"}) != (200, expected):
                wrong += 1
            done += 1
        return done, wrong

    (_, _), (query_done, query_wrong), (spending_done, spending_wrong) = run_together(
        filtered_query, unfiltered_query, read_spending, timeout=120
    )

    assert (query_done, spending_done) == (rounds, rounds)
    assert spending_wrong == 0
    assert query_wrong > 0


APPROVE = "/spending/extension/AgentApi/approve"


def approve(app: SpendingApp, body: object) -> tuple[int, Any]:
    response = app.app.test_client().post(
        APPROVE, data=json.dumps(body), content_type="application/json"
    )
    return response.status_code, response.get_json()


def pending_ids(app: SpendingApp, *dates: str) -> dict[str, str]:
    """Narration to id of each listed transaction on the dates."""
    return {txn["narration"]: txn["id"] for date in dates for txn in app.day(date)["transactions"]}


def test_approve_changes_only_the_flag(spending_app: SpendingApp) -> None:
    ids = pending_ids(spending_app, "2026-10-05", "2026-08-10", "2026-08-11")
    before = spending_app.txns.read_bytes()
    names = ["採買與晚餐", "代墊午餐", "停車"]
    keys = ["web-123", "lunch", None]

    status, body = approve(
        spending_app, {"items": [{"id": ids[name], "key": key} for name, key in zip(names, keys)]}
    )

    after = ids | pending_ids(spending_app, "2026-10-05", "2026-08-10", "2026-08-11")
    assert (status, body) == (
        200,
        {
            "results": [
                {"id": ids[name], "key": key, "result": "approved", "new_id": after[name]}
                for name, key in zip(names, keys)
            ],
            "ledger_errors": 0,
            "reload_error": None,
        },
    )
    # A split entry with payee, one with metadata and tags, and one without payee.
    expected = before
    for header in (
        '2026-10-05 ! "全聯" "採買與晚餐" ^ik-web-123',
        '2026-08-10 ! "小明" "代墊午餐" #reimburse ^ik-lunch',
        '2026-08-11 ! "停車"',
    ):
        encoded = header.encode()
        assert expected.count(encoded) == 1
        expected = expected.replace(encoded, encoded.replace(b" ! ", b" * ", 1))
    assert spending_app.txns.read_bytes() == expected
    assert spending_app.day("2026-08-11")["transactions"][0]["flag"] == "*"


def test_approve_retry_with_the_old_id(spending_app: SpendingApp) -> None:
    old = pending_ids(spending_app, "2026-10-05")["採買與晚餐"]
    assert approve(spending_app, {"items": [{"id": old, "key": "web-123"}]})[0] == 200
    approved = spending_app.txns.read_bytes()

    status, body = approve(spending_app, {"items": [{"id": old, "key": "web-123"}, {"id": old}]})
    assert (status, body["results"]) == (
        200,
        [
            {"id": old, "key": "web-123", "result": "already"},
            {"id": old, "key": None, "result": "stale"},
        ],
    )
    assert spending_app.txns.read_bytes() == approved


def test_approve_outcomes(spending_app: SpendingApp) -> None:
    ids = pending_ids(spending_app, "2026-10-05", "2026-08-12")
    before = spending_app.txns.read_bytes()
    items = [
        {"id": ids["退貨"]},
        {"id": ids["待查"], "key": "odd"},
        {"id": "0" * 32, "key": "missing"},
        # The key names a pending entry, but the id is not the version the user saw.
        {"id": "0" * 32, "key": "web-123"},
        {"id": "0" * 32, "key": "odd"},
    ]
    status, body = approve(spending_app, {"items": items})
    assert (status, [result["result"] for result in body["results"]]) == (
        200,
        ["already", "not_pending", "not_found", "stale", "not_pending"],
    )
    assert spending_app.txns.read_bytes() == before


def test_approve_twice_in_one_request(spending_app: SpendingApp) -> None:
    id_ = pending_ids(spending_app, "2026-10-05")["採買與晚餐"]
    status, body = approve(
        spending_app, {"items": [{"id": id_, "key": "web-123"}, {"id": id_, "key": "web-123"}]}
    )
    assert (status, [result["result"] for result in body["results"]]) == (
        200,
        ["approved", "already"],
    )
    assert spending_app.txns.read_text(encoding="utf-8").count('2026-10-05 * "全聯"') == 2


def during_another_reload(app: SpendingApp, monkeypatch: Any, action: Callable[[], Any]) -> Any:
    """Run action while another request is held inside load_file.

    fava's watcher has already handed that request the change, so action sees the ledger and
    line numbers from before the change.
    """
    loading, release = threading.Event(), threading.Event()
    load = fava_core.load_uncached

    def held_load(*args: Any, **kwargs: Any) -> Any:
        # Only the other request's load is held; a reload after a write passes through.
        if not loading.is_set():
            loading.set()
            assert release.wait(30)
        return load(*args, **kwargs)

    monkeypatch.setattr(fava_core, "load_uncached", held_load)
    other = Background(lambda: app.app.test_client().get("/spending/income_statement/"))
    try:
        assert loading.wait(30)
        outcome = action()
    finally:
        release.set()
    assert other.result(time.monotonic() + 30).status_code == 200
    return outcome


def test_approve_during_another_reload_never_edits_another_entry(
    spending_app: SpendingApp, monkeypatch: Any
) -> None:
    ids = pending_ids(spending_app, "2026-10-05", "2026-08-10")
    text = spending_app.txns.read_text(encoding="utf-8")
    header = '2026-10-05 ! "全聯" "採買與晚餐"'
    inserted = '2026-10-05 ! "插入"\n  Expenses:Food:Dinner  10 TWD\n  Assets:TW:Cash\n\n'
    moved = text.replace(header, inserted + header)
    spending_app.txns.write_text(moved, encoding="utf-8")

    # The first old line number now points at the inserted pending entry.
    items = [{"id": ids["採買與晚餐"]}, {"id": ids["代墊午餐"]}]
    status, body = during_another_reload(
        spending_app, monkeypatch, lambda: approve(spending_app, {"items": items})
    )
    assert (status, [result["result"] for result in body["results"]]) == (200, ["stale", "stale"])
    assert spending_app.txns.read_text(encoding="utf-8") == moved

    ids = pending_ids(spending_app, "2026-10-05", "2026-08-10")
    items = [{"id": ids["採買與晚餐"]}, {"id": ids["代墊午餐"]}]
    status, body = approve(spending_app, {"items": items})
    assert [result["result"] for result in body["results"]] == ["approved", "approved"]
    assert spending_app.txns.read_text(encoding="utf-8") == moved.replace(
        '2026-10-05 ! "全聯"', '2026-10-05 * "全聯"'
    ).replace('2026-08-10 ! "小明"', '2026-08-10 * "小明"')


def test_approve_during_another_reload_after_the_file_shrank(
    spending_app: SpendingApp, monkeypatch: Any
) -> None:
    ids = pending_ids(spending_app, "2026-10-05", "2026-08-10")
    shrunk = spending_app.txns.read_text(encoding="utf-8").split("\n\n")[0] + "\n"
    spending_app.txns.write_text(shrunk, encoding="utf-8")

    # The old line numbers now point past the end of the file.
    items = [{"id": ids["採買與晚餐"]}, {"id": ids["代墊午餐"]}]
    status, body = during_another_reload(
        spending_app, monkeypatch, lambda: approve(spending_app, {"items": items})
    )
    assert (status, [result["result"] for result in body["results"]]) == (200, ["stale", "stale"])
    assert spending_app.txns.read_text(encoding="utf-8") == shrunk


def edit_after_load(monkeypatch: Any, edit: Callable[[], None]) -> None:
    """Run edit once, right after approve's own load of the ledger."""
    load = extension.load_uncached
    edits = [edit]

    def load_then_edit(*args: Any, **kwargs: Any) -> Any:
        loaded = load(*args, **kwargs)
        while edits:
            edits.pop()()
        return loaded

    monkeypatch.setattr(extension, "load_uncached", load_then_edit)


@pytest.mark.parametrize(
    ("name", "old", "new"),
    [
        ("代墊午餐", '  note: "還代墊"', '  note: "另一筆"'),
        ("代墊午餐", "#reimburse ^ik-lunch", "^ik-lunch"),
        ("訂金", "10.50 USD @ 32.1 TWD", "10.50 USD @ 40 TWD"),
    ],
)
@pytest.mark.parametrize("when", ["during another reload", "during approve"])
def test_approve_refuses_a_changed_version(
    spending_app: SpendingApp, monkeypatch: Any, name: str, old: str, new: str, when: str
) -> None:
    id_ = pending_ids(spending_app, "2026-10-05", "2026-08-10")[name]
    changed = spending_app.txns.read_text(encoding="utf-8").replace(old, new)
    assert changed != spending_app.txns.read_text(encoding="utf-8")

    def edit() -> None:
        spending_app.txns.write_text(changed, encoding="utf-8")

    def send() -> Any:
        return approve(spending_app, {"items": [{"id": id_}]})

    if when == "during another reload":
        # fava's ledger still has the old version at the same line.
        edit()
        status, body = during_another_reload(spending_app, monkeypatch, send)
    else:
        edit_after_load(monkeypatch, edit)
        status, body = send()
    assert (status, body["results"][0]["result"]) == (200, "stale")
    assert spending_app.txns.read_text(encoding="utf-8") == changed


def test_approve_refuses_a_similar_entry_at_the_old_line(
    spending_app: SpendingApp, monkeypatch: Any
) -> None:
    id_ = pending_ids(spending_app, "2026-10-05")["採買與晚餐"]
    text = spending_app.txns.read_text(encoding="utf-8")
    header = '2026-10-05 ! "全聯" "採買與晚餐" ^ik-web-123\n'
    body_lines = text.split(header, 1)[1].split("\n\n", 1)[0]
    # The same entry without the link, inserted where the original started.
    twin = '2026-10-05 ! "全聯" "採買與晚餐"\n' + body_lines + "\n\n"
    moved = text.replace(header, twin + header)
    spending_app.txns.write_text(moved, encoding="utf-8")

    # fava's ledger still points the id at the old line, where the twin now starts.
    status, body = during_another_reload(
        spending_app, monkeypatch, lambda: approve(spending_app, {"items": [{"id": id_}]})
    )
    assert (status, body["results"][0]["result"]) == (200, "stale")
    assert spending_app.txns.read_text(encoding="utf-8") == moved


def test_approve_keeps_an_append_made_after_its_load(
    spending_app: SpendingApp, monkeypatch: Any
) -> None:
    id_ = pending_ids(spending_app, "2026-10-05")["採買與晚餐"]
    appended = "; written by an editor\n"

    def append() -> None:
        with spending_app.txns.open("a", encoding="utf-8") as txns:
            txns.write(appended)

    edit_after_load(monkeypatch, append)
    status, body = approve(spending_app, {"items": [{"id": id_}]})
    assert (status, body["results"][0]["result"]) == (200, "approved")
    text = spending_app.txns.read_text(encoding="utf-8")
    assert text.endswith(appended)
    assert '2026-10-05 * "全聯" "採買與晚餐" ^ik-web-123' in text


@pytest.mark.parametrize(
    "header",
    ['2026-10-05\t!\t"Tab"', '2026-10-05  !  "Spaces"  ; note', '2026-10-05 ! "Plain"'],
)
@pytest.mark.parametrize("newline", ["\n", "\r\n"])
@pytest.mark.parametrize("final_newline", [True, False])
def test_approve_changes_one_byte_in_any_layout(
    tmp_path: Path, header: str, newline: str, final_newline: bool
) -> None:
    ledger = tmp_path / "main.beancount"
    lines = [
        'option "title" "Spending"',
        'option "operating_currency" "TWD"',
        'option "name_expenses" "Costs"',
        '2020-01-01 custom "fava-extension" "beancount_agent_api"',
        "2026-01-01 open Assets:Cash TWD",
        "2026-01-01 open Costs:Food TWD",
        "",
        header,
        "  Costs:Food  100 TWD",
        "  Assets:Cash",
    ]
    data = newline.join(lines).encode() + (newline.encode() if final_newline else b"")
    ledger.write_bytes(data)
    app = SpendingApp(create_app([str(ledger)], poll_watcher=True), ledger)
    [txn] = app.day("2026-10-05")["transactions"]
    assert app.day("2026-10-05")["ledger_errors"] == 0

    status, body = approve(app, {"items": [{"id": txn["id"]}]})
    assert (status, body["results"][0]["result"]) == (200, "approved")
    flag = data.index(b"!")
    assert ledger.read_bytes() == data[:flag] + b"*" + data[flag + 1 :]
    assert app.day("2026-10-05")["transactions"][0]["id"] == body["results"][0]["new_id"]


def test_approve_refuses_a_version_that_came_and_went_during_its_load(
    spending_app: SpendingApp, monkeypatch: Any
) -> None:
    version_a = spending_app.txns.read_bytes()
    version_b = version_a.replace('note: "還代墊"'.encode(), 'note: "另一筆"'.encode())
    spending_app.txns.write_bytes(version_b)
    id_b = pending_ids(spending_app, "2026-08-10")["代墊午餐"]
    spending_app.txns.write_bytes(version_a)

    # Before and after the load the file holds A, but the load itself parses B.
    load = extension.load_uncached
    swaps = [None]

    def load_b(*args: Any, **kwargs: Any) -> Any:
        if not swaps:
            return load(*args, **kwargs)
        swaps.pop()
        spending_app.txns.write_bytes(version_b)
        try:
            return load(*args, **kwargs)
        finally:
            spending_app.txns.write_bytes(version_a)

    monkeypatch.setattr(extension, "load_uncached", load_b)
    status, body = approve(spending_app, {"items": [{"id": id_b}]})
    assert (status, body["results"][0]["result"]) == (200, "stale")
    assert spending_app.txns.read_bytes() == version_a


def test_approve_refuses_a_change_after_its_load(
    spending_app: SpendingApp, monkeypatch: Any
) -> None:
    id_ = pending_ids(spending_app, "2026-10-05")["採買與晚餐"]
    appended = b"; written by an editor\n"
    expected = spending_app.txns.read_bytes() + appended
    find = extension.flag_offset

    def append_then_find(data: bytes, lineno: int) -> int | None:
        # Between approve's load and its last check of the file.
        with spending_app.txns.open("ab") as txns:
            txns.write(appended)
        return find(data, lineno)

    monkeypatch.setattr(extension, "flag_offset", append_then_find)
    status, body = approve(spending_app, {"items": [{"id": id_}]})
    assert (status, body["results"][0]["result"]) == (200, "stale")
    assert spending_app.txns.read_bytes() == expected


def test_approve_waits_for_a_save_in_fava(spending_app: SpendingApp, monkeypatch: Any) -> None:
    id_ = pending_ids(spending_app, "2026-10-05")["採買與晚餐"]
    client = spending_app.app.test_client()
    path = str(spending_app.txns)
    source = client.get("/spending/api/source", query_string={"file_path": path}).json["data"]
    saved = source["source"] + "\n; saved in fava\n"

    # Hold fava's save after it has read the file under its lock.
    holding, release, waiting = threading.Event(), threading.Event(), threading.Event()
    get_source = FileModule.get_source

    def held_get_source(module: FileModule, file_path: Path) -> Any:
        result = get_source(module, file_path)
        if threading.current_thread().name == "fava save":
            holding.set()
            assert release.wait(30)
        return result

    class WatchedLock:
        def __init__(self, lock: Any) -> None:
            self.lock = lock

        def __enter__(self) -> None:
            if threading.current_thread().name == "approve":
                waiting.set()
            self.lock.acquire()

        def __exit__(self, *exc: object) -> None:
            self.lock.release()

    monkeypatch.setattr(FileModule, "get_source", held_get_source)
    ledger = spending_app.app.config["LEDGERS"].ledgers[0]
    ledger.file._lock = WatchedLock(ledger.file._lock)

    def save() -> Any:
        threading.current_thread().name = "fava save"
        body = {"file_path": path, "source": saved, "sha256sum": source["sha256sum"]}
        return client.put("/spending/api/source", json=body).status_code

    def approve_by_name() -> Any:
        threading.current_thread().name = "approve"
        return approve(spending_app, {"items": [{"id": id_}]})

    fava_save = Background(save)
    try:
        assert holding.wait(30)
        approving = Background(approve_by_name)
        # The approval reaches fava's lock while fava's save still holds it.
        assert waiting.wait(30)
    finally:
        release.set()
    deadline = time.monotonic() + 30
    assert fava_save.result(deadline) == 200
    status, body = approving.result(deadline)

    # fava's save wrote first, so the approval sees a changed file and writes nothing.
    assert (status, body["results"][0]["result"]) == (200, "stale")
    assert spending_app.txns.read_text(encoding="utf-8") == saved


def test_approve_does_not_need_the_watcher_notice(
    spending_app: SpendingApp, monkeypatch: Any
) -> None:
    id_ = pending_ids(spending_app, "2026-10-05")["採買與晚餐"]
    watcher = spending_app.app.config["LEDGERS"].ledgers[0].watcher

    def refuse(_watcher: object, path: Path) -> None:
        raise PermissionError(13, "Permission denied", str(path))

    monkeypatch.setattr(type(watcher), "notify", refuse)
    status, body = approve(spending_app, {"items": [{"id": id_}]})
    assert (status, body["results"][0]["result"]) == (200, "approved")
    assert body["results"][0]["new_id"] == pending_ids(spending_app, "2026-10-05")["採買與晚餐"]


class HookedFile:
    """A file whose write runs a hook first."""

    def __init__(self, file: Any, before_write: Callable[[], None]) -> None:
        self._file = file
        self._before_write = before_write

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *exc: object) -> None:
        self._file.close()

    def read(self) -> bytes:
        return self._file.read()

    def seek(self, offset: int) -> int:
        return self._file.seek(offset)

    def write(self, data: bytes) -> int:
        self._before_write()
        return self._file.write(data)


def hook_approve_io(
    monkeypatch: Any,
    *,
    before_write: Callable[[], None] | None = None,
    before_read_back: Callable[[], None] | None = None,
) -> None:
    """Run hooks inside approve's write: after its last check, and before it reads back."""
    real_open = open

    def hooked_open(path: Any, mode: str = "r", *args: Any, **kwargs: Any) -> Any:
        if mode == "rb" and before_read_back is not None:
            before_read_back()
        file = real_open(path, mode, *args, **kwargs)
        if mode == "r+b" and before_write is not None:
            return HookedFile(file, before_write)
        return file

    monkeypatch.setattr(extension, "open", hooked_open, raising=False)


def test_approve_reports_a_failed_write_and_goes_on(
    spending_app: SpendingApp, monkeypatch: Any
) -> None:
    ids = pending_ids(spending_app, "2026-10-05", "2026-08-10")
    before = spending_app.txns.read_bytes()
    failures = [OSError(5, "Input/output error")]

    def fail_once() -> None:
        if failures:
            raise failures.pop()

    hook_approve_io(monkeypatch, before_write=fail_once)
    items = [{"id": ids["採買與晚餐"]}, {"id": ids["代墊午餐"]}]
    status, body = approve(spending_app, {"items": items})

    first, second = body["results"]
    offset = before.index('2026-10-05 ! "全聯"'.encode()) + len("2026-10-05 ")
    assert (status, first["result"], second["result"]) == (200, "error", "approved")
    assert f"{spending_app.txns} at byte {offset}" in first["message"]
    assert "Input/output error" in first["message"]
    assert "new_id" not in first
    assert second["new_id"] == pending_ids(spending_app, "2026-08-10")["代墊午餐"]
    assert spending_app.txns.read_text(encoding="utf-8") == before.decode().replace(
        '2026-08-10 ! "小明"', '2026-08-10 * "小明"'
    )


FLAG_META_PLUGIN = """
from beancount.core.data import Transaction

__plugins__ = ["flag_meta"]


def flag_meta(entries, options_map):
    return [
        e._replace(meta={**e.meta, "review-status": e.flag}) if isinstance(e, Transaction) else e
        for e in entries
    ], []
"""


def test_approve_takes_new_id_from_a_load_with_plugins(tmp_path: Path, monkeypatch: Any) -> None:
    # The plugin copies the flag into the metadata, so the approved entry is more than the old
    # entry with a new flag.
    (tmp_path / "plugins").mkdir()
    (tmp_path / "plugins" / "flag_meta_plugin.py").write_text(FLAG_META_PLUGIN)
    monkeypatch.syspath_prepend(str(tmp_path / "plugins"))
    shutil.copytree(SPENDING_LEDGER, tmp_path / "ledger")
    main = tmp_path / "ledger" / "main.beancount"
    main.write_text('plugin "flag_meta_plugin"\n' + main.read_text(encoding="utf-8"))
    app = SpendingApp(
        create_app([str(main)], poll_watcher=True), tmp_path / "ledger" / "txns.beancount"
    )

    id_ = pending_ids(app, "2026-10-05")["採買與晚餐"]
    status, body = approve(app, {"items": [{"id": id_}]})
    assert (status, body["results"][0]["result"]) == (200, "approved")
    assert body["results"][0]["new_id"] == pending_ids(app, "2026-10-05")["採買與晚餐"]
    assert app.day("2026-10-05")["ledger_errors"] == 0


def test_approve_leaves_new_id_null_when_the_file_changed_after_the_write(
    spending_app: SpendingApp, monkeypatch: Any
) -> None:
    id_ = pending_ids(spending_app, "2026-10-05")["採買與晚餐"]
    load_files = extension.AgentApi._load_files
    loads = []

    def edit_before_the_second_load(self: Any) -> Any:
        loads.append(None)
        if len(loads) == 2:
            with spending_app.txns.open("ab") as txns:
                txns.write(b"; written by an editor\n")
        return load_files(self)

    monkeypatch.setattr(extension.AgentApi, "_load_files", edit_before_the_second_load)
    status, body = approve(spending_app, {"items": [{"id": id_}]})
    assert (status, body["results"][0]["result"]) == (200, "approved")
    assert body["results"][0]["new_id"] is None
    assert spending_app.txns.read_bytes().endswith(b"; written by an editor\n")


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads files without read permission")
def test_approve_processes_nothing_when_a_file_cannot_be_read(
    spending_app: SpendingApp, monkeypatch: Any
) -> None:
    id_ = pending_ids(spending_app, "2026-10-05")["採買與晚餐"]
    before = spending_app.txns.read_bytes()
    parse = extension.parse_approve_request

    def parse_then_lock_out(raw: object) -> Any:
        # After fava's own reload for this request, before approve reads the files.
        spending_app.txns.chmod(0)
        return parse(raw)

    monkeypatch.setattr(extension, "parse_approve_request", parse_then_lock_out)
    try:
        status, body = approve(spending_app, {"items": [{"id": id_}]})
    finally:
        spending_app.txns.chmod(0o644)
    assert (status, body["error"]["code"]) == (503, "ledger_unreadable")
    assert str(spending_app.txns) in body["error"]["message"]
    assert "no item was processed" in body["error"]["message"]
    assert spending_app.txns.read_bytes() == before


OTHER_FILE_ENTRY = (
    '\n2026-10-05 ! "主檔" "主檔中的待核准"\n  Expenses:Food:Dinner  2 TWD\n  Assets:TW:Cash\n'
)


def with_entry_in_main(app: SpendingApp) -> tuple[Path, list[dict[str, str]]]:
    """Adds a pending entry to main.beancount; returns it and an item for each file."""
    main = app.txns.with_name("main.beancount")
    with main.open("a", encoding="utf-8") as file:
        file.write(OTHER_FILE_ENTRY)
    ids = pending_ids(app, "2026-10-05")
    return main, [{"id": ids["採買與晚餐"], "key": "web-123"}, {"id": ids["主檔中的待核准"]}]


def delete_after_fava_reload(
    monkeypatch: Any, path: Path, edit: Callable[[], None] = lambda: None
) -> None:
    parse = extension.parse_approve_request

    def parse_then_delete(raw: object) -> Any:
        # After fava's own reload for this request, before approve reads the files.
        edit()
        path.unlink()
        return parse(raw)

    monkeypatch.setattr(extension, "parse_approve_request", parse_then_delete)


@pytest.mark.parametrize("missing", ["main", "include"])
def test_approve_processes_nothing_when_a_declared_file_is_missing(
    spending_app: SpendingApp, monkeypatch: Any, missing: str
) -> None:
    main, items = with_entry_in_main(spending_app)
    gone, kept = (main, spending_app.txns) if missing == "main" else (spending_app.txns, main)
    before = kept.read_bytes()

    delete_after_fava_reload(monkeypatch, gone)
    status, body = approve(spending_app, {"items": items})

    assert (status, body["error"]["code"]) == (503, "ledger_unreadable")
    assert gone.name in body["error"]["message"]
    assert kept.read_bytes() == before


def test_approve_loads_a_ledger_whose_include_was_removed(
    spending_app: SpendingApp, monkeypatch: Any
) -> None:
    main, items = with_entry_in_main(spending_app)

    def drop_include() -> None:
        main.write_text(
            main.read_text(encoding="utf-8").replace('include "txns.beancount"', ""),
            encoding="utf-8",
        )

    delete_after_fava_reload(monkeypatch, spending_app.txns, drop_include)
    status, body = approve(spending_app, {"items": items})

    assert (status, [item["result"] for item in body["results"]]) == (
        200,
        ["not_found", "approved"],
    )
    assert '2026-10-05 * "主檔" "主檔中的待核准"' in main.read_text(encoding="utf-8")


def test_approve_loads_a_ledger_with_other_load_errors(spending_app: SpendingApp) -> None:
    main = spending_app.txns.with_name("main.beancount")
    with main.open("a", encoding="utf-8") as file:
        file.write('\nplugin "no_such_plugin_for_tests"\n')
    id_ = pending_ids(spending_app, "2026-10-05")["採買與晚餐"]
    status, body = approve(spending_app, {"items": [{"id": id_}]})
    assert (status, body["results"][0]["result"], body["ledger_errors"]) == (200, "approved", 1)


def test_approve_reports_a_failed_reload(spending_app: SpendingApp, monkeypatch: Any) -> None:
    id_ = pending_ids(spending_app, "2026-10-05")["採買與晚餐"]
    approve_ = extension.AgentApi._approve
    changed = FavaLedger.changed
    inside = []

    def tracked_approve(self: Any, items: Any) -> Any:
        inside.append(None)
        try:
            return approve_(self, items)
        finally:
            inside.clear()

    def changed_failing_in_approve(ledger: FavaLedger) -> bool:
        if inside:
            raise OSError(5, "Input/output error")
        return changed(ledger)

    monkeypatch.setattr(extension.AgentApi, "_approve", tracked_approve)
    monkeypatch.setattr(FavaLedger, "changed", changed_failing_in_approve)
    status, body = approve(spending_app, {"items": [{"id": id_}]})

    assert (status, body["results"][0]["result"]) == (200, "approved")
    assert body["ledger_errors"] is None
    assert "Input/output error" in body["reload_error"]
    assert body["results"][0]["new_id"] == pending_ids(spending_app, "2026-10-05")["採買與晚餐"]


def test_approve_reports_a_failed_read_back(spending_app: SpendingApp, monkeypatch: Any) -> None:
    id_ = pending_ids(spending_app, "2026-10-05")["採買與晚餐"]

    def fail() -> None:
        raise OSError(5, "Input/output error")

    hook_approve_io(monkeypatch, before_read_back=fail)
    status, body = approve(spending_app, {"items": [{"id": id_}]})
    assert (status, body["results"][0]["result"]) == (200, "error")
    assert "Reading" in body["results"][0]["message"]
    assert "may or may not be approved" in body["results"][0]["message"]


@pytest.mark.parametrize("save", ["in place", "by rename"])
def test_approve_reports_an_editor_saving_during_the_write(
    spending_app: SpendingApp, monkeypatch: Any, save: str
) -> None:
    id_ = pending_ids(spending_app, "2026-10-05")["採買與晚餐"]
    original = spending_app.txns.read_bytes()
    edited = b"; added on top\n" + original

    def editor_saves() -> None:
        if save == "in place":
            spending_app.txns.write_bytes(edited)
        else:
            replacement = spending_app.txns.with_name("editor.tmp")
            replacement.write_bytes(edited)
            replacement.replace(spending_app.txns)

    hook_approve_io(monkeypatch, before_write=editor_saves)
    status, body = approve(spending_app, {"items": [{"id": id_}]})

    [result] = body["results"]
    offset = original.index(b"!")
    assert (status, result["result"]) == (200, "error")
    assert f"{spending_app.txns} at byte {offset}" in result["message"]
    assert "not restored" in result["message"]
    written = spending_app.txns.read_bytes()
    if save == "in place":
        # The documented risk: the byte lands at the same offset in the editor's text.
        assert written == edited[:offset] + b"*" + edited[offset + 1 :]
    else:
        # The write went to the replaced file, so the approval is lost.
        assert written == edited


def test_approve_and_add_concurrently(spending_app: SpendingApp) -> None:
    ids = pending_ids(spending_app, "2026-10-05", "2026-08-10", "2026-08-11")
    pending = [ids[name] for name in ("採買與晚餐", "訂金", "代墊午餐", "停車")]
    barrier = threading.Barrier(2, timeout=30)

    def add() -> list[int]:
        client = spending_app.app.test_client()
        barrier.wait()
        statuses = []
        for n in range(20):
            body = {"date": "2026-10-06", "source": "錢包", "target": "晚餐", "amount": "5"}
            response = client.post(
                "/spending/extension/AgentApi/transactions",
                data=json.dumps({**body, "key": f"c{n}"}),
                content_type="application/json",
            )
            statuses.append(response.status_code)
        return statuses

    def approve_each() -> list[str]:
        barrier.wait()
        results = []
        for id_ in pending:
            status, body = approve(spending_app, {"items": [{"id": id_}]})
            assert status == 200
            results.append(body["results"][0]["result"])
        return results

    statuses, results = run_together(add, approve_each, timeout=120)

    text = spending_app.txns.read_text(encoding="utf-8")
    assert (statuses, results) == ([201] * 20, ["approved"] * 4)
    assert all(text.count(f"^ik-c{n}\n") == 1 for n in range(20))
    flags = [
        txn["flag"]
        for date in ("2026-10-05", "2026-08-10", "2026-08-11")
        for txn in spending_app.day(date)["transactions"]
    ]
    assert flags == ["*"] * 5
    assert len(spending_app.day("2026-10-06")["transactions"]) == 20


@pytest.mark.parametrize(
    ("body", "field", "code"),
    [
        (["x"], "", "invalid_body"),
        ({"items": [], "all": True}, "all", "unknown_field"),
        ({}, "items", "missing"),
        ({"items": {"id": "x"}}, "items", "invalid_type"),
        ({"items": ["x"]}, "items[0]", "invalid_type"),
        ({"items": [{"id": "x"}, {"key": "k"}]}, "items[1].id", "missing"),
        ({"items": [{"id": 1}]}, "items[0].id", "invalid_type"),
        ({"items": [{"id": "x", "key": 1}]}, "items[0].key", "invalid_type"),
        ({"items": [{"id": "x", "flag": "*"}]}, "items[0].flag", "unknown_field"),
        ({"items": [{"id": "x"}] * 51}, "items", "too_many"),
    ],
)
def test_approve_rejections(spending_app: SpendingApp, body: object, field: str, code: str) -> None:
    before = spending_app.txns.read_bytes()
    status, response = approve(spending_app, body)
    assert (status, response["error"]["field"], response["error"]["code"]) == (422, field, code)
    assert spending_app.txns.read_bytes() == before


def test_approve_accepts_fifty_items(spending_app: SpendingApp) -> None:
    status, body = approve(spending_app, {"items": [{"id": "x"}] * 50})
    assert (status, len(body["results"])) == (200, 50)


UPDATE = "/spending/extension/AgentApi/update"
DELETE = "/spending/extension/AgentApi/delete"
ACCOUNTS = "/spending/extension/AgentApi/accounts"
STATE = ".agent-api-write-unknown.json"
GROCERIES_HEADER = '2026-10-05 ! "全聯" "採買與晚餐" ^ik-web-123'
GROCERIES = {
    "key": "web-123",
    "date": "2026-10-05",
    "source": "國泰卡",
    "targets": [{"account": "雜貨", "amount": "280"}, {"account": "晚餐", "amount": "150"}],
    "payee": "全聯",
    "narration": "採買",
}
NEW_GROCERIES = (
    '2026-10-05 ! "全聯" "採買" ^ik-web-123\n'
    "  Expenses:Daily:Groceries                              280 TWD\n"
    "  Expenses:Food:Dinner                                  150 TWD\n"
    "  Liabilities:Card:Cathay                              -430 TWD\n"
)
# The fields of the entry 採買與晚餐 as the ledger has them.
SAME_GROCERIES = {
    **GROCERIES,
    "targets": [{"account": "雜貨", "amount": "300"}, {"account": "晚餐", "amount": "150"}],
    "narration": "採買與晚餐",
}
SMALL = {"date": "2026-10-05", "source": "國泰卡", "target": "雜貨", "amount": "1"}


def post(app: SpendingApp, path: str, body: object) -> tuple[int, Any]:
    response = app.app.test_client().post(
        path, data=json.dumps(body), content_type="application/json"
    )
    return response.status_code, response.get_json()


def update(app: SpendingApp, body: object) -> tuple[int, Any]:
    return post(app, UPDATE, body)


def delete(app: SpendingApp, body: object) -> tuple[int, Any]:
    return post(app, DELETE, body)


def add(app: SpendingApp, body: object) -> tuple[int, Any]:
    return post(app, "/spending/extension/AgentApi/transactions", body)


def restarted(app: SpendingApp) -> SpendingApp:
    main = app.txns.with_name("main.beancount")
    return SpendingApp(create_app([str(main)], poll_watcher=True), app.txns)


def entry_text(text: str, header: str) -> str:
    """The lines of the entry that starts with header, without the blank line after it."""
    start = text.index(header)
    end = text.find("\n\n", start)
    return text[start : len(text) if end == -1 else end + 1]


def state_file(app: SpendingApp) -> Path:
    return app.txns.parent / STATE


def code_of(response: tuple[int, Any]) -> tuple[int, str]:
    status, body = response
    return status, body["error"]["code"]


def test_update_replaces_the_entry_in_place(spending_app: SpendingApp) -> None:
    id_ = pending_ids(spending_app, "2026-10-05")["採買與晚餐"]
    before = spending_app.txns.read_text(encoding="utf-8")
    old = entry_text(before, GROCERIES_HEADER)

    status, body = update(spending_app, {**GROCERIES, "id": id_})

    new_id = pending_ids(spending_app, "2026-10-05")["採買"]
    assert (status, body) == (
        200,
        {
            "updated": True,
            "previous_id": id_,
            "id": new_id,
            "key": "web-123",
            "previous": old,
            "entry": NEW_GROCERIES,
            "ledger_errors": 0,
            "reload_error": None,
        },
    )
    after = spending_app.txns.read_text(encoding="utf-8")
    assert after == before.replace(old, NEW_GROCERIES)
    assert after.split("\n").index(NEW_GROCERIES.split("\n")[0]) == before.split("\n").index(
        GROCERIES_HEADER
    )
    assert not state_file(spending_app).exists()

    unchanged = {
        "updated": False,
        "previous_id": new_id,
        "id": new_id,
        "key": "web-123",
        "previous": NEW_GROCERIES,
        "entry": NEW_GROCERIES,
        "ledger_errors": 0,
        "reload_error": None,
    }
    assert update(spending_app, {**GROCERIES, "id": new_id}) == (200, unchanged)
    # The old id finds the entry by its key, and it already has the requested text.
    assert update(spending_app, {**GROCERIES, "id": id_}) == (200, unchanged)
    assert spending_app.txns.read_text(encoding="utf-8") == after


def test_update_keeps_an_entry_without_links_without_links(spending_app: SpendingApp) -> None:
    id_ = pending_ids(spending_app, "2026-08-11")["停車"]
    before = spending_app.txns.read_text(encoding="utf-8")
    body = {"date": "2026-08-11", "source": "錢包", "target": "雜貨", "amount": "45"}

    status, response = update(spending_app, {**body, "id": id_, "narration": "停車費"})

    assert (status, response["updated"], response["key"]) == (200, True, None)
    assert response["entry"] == (
        '2026-08-11 ! "停車費"\n'
        "  Expenses:Daily:Groceries                               45 TWD\n"
        "  Assets:TW:Cash                                        -45 TWD\n"
    )
    old = entry_text(before, '2026-08-11 ! "停車"')
    assert spending_app.txns.read_text(encoding="utf-8") == before.replace(old, response["entry"])
    assert spending_app.day("2026-08-11")["transactions"][0]["id"] == response["id"]


def test_update_keeps_every_link_of_the_entry(spending_app: SpendingApp) -> None:
    with spending_app.txns.open("a", encoding="utf-8") as txns:
        txns.write('\n2026-10-06 ! "多個 link" ^ik-multi ^receipt-7\n')
        txns.write("  Expenses:Food:Dinner  5 TWD\n  Assets:TW:Cash\n")
    id_ = pending_ids(spending_app, "2026-10-06")["多個 link"]
    body = {"date": "2026-10-06", "source": "錢包", "target": "晚餐", "amount": "6"}

    status, response = update(
        spending_app, {**body, "narration": "改過", "id": id_, "key": "multi"}
    )

    assert (status, response["key"]) == (200, "multi")
    assert response["entry"].startswith('2026-10-06 ! "改過" ^ik-multi ^receipt-7\n')
    assert '2026-10-06 ! "改過" ^ik-multi ^receipt-7\n' in spending_app.txns.read_text("utf-8")


def test_update_dry_run_writes_nothing(spending_app: SpendingApp) -> None:
    id_ = pending_ids(spending_app, "2026-10-05")["採買與晚餐"]
    before = spending_app.txns.read_bytes()
    old = entry_text(before.decode(), GROCERIES_HEADER)
    shown = {
        "updated": False,
        "dry_run": True,
        "previous_id": id_,
        "id": id_,
        "key": "web-123",
        "previous": old,
        "ledger_errors": 0,
        "reload_error": None,
    }

    assert update(spending_app, {**GROCERIES, "id": id_, "dry_run": True}) == (
        200,
        {**shown, "entry": NEW_GROCERIES},
    )
    assert update(spending_app, {**SAME_GROCERIES, "id": id_, "dry_run": True}) == (
        200,
        {**shown, "entry": old},
    )
    assert spending_app.txns.read_bytes() == before


def test_update_retry_after_a_later_update_is_stale(spending_app: SpendingApp) -> None:
    id_a = pending_ids(spending_app, "2026-10-05")["採買與晚餐"]
    to_b = {**GROCERIES, "id": id_a}
    status, b = update(spending_app, to_b)
    assert status == 200
    status, c = update(spending_app, {**GROCERIES, "narration": "第三版", "id": b["id"]})
    assert status == 200
    after_c = spending_app.txns.read_bytes()

    for body in (to_b, {**to_b, "dry_run": True}):
        status, response = update(spending_app, body)
        assert (status, response["error"]["code"]) == (409, "stale")
        assert (response["id"], response["entry"]) == (c["id"], c["entry"])
    assert spending_app.txns.read_bytes() == after_c


@pytest.mark.parametrize("call", [update, delete])
def test_entries_that_are_not_pending_are_refused(spending_app: SpendingApp, call: Any) -> None:
    ids = pending_ids(spending_app, "2026-10-05", "2026-08-12")
    fields = SMALL if call is update else {}
    before = spending_app.txns.read_bytes()

    status, body = call(spending_app, {**fields, "id": ids["退貨"]})
    assert (status, body["error"]["code"], body["id"]) == (409, "approved", ids["退貨"])
    assert body["entry"].startswith('2026-10-05 * "全聯" "退貨"\n')
    status, body = call(spending_app, {**fields, "id": ids["待查"], "key": "odd"})
    assert (status, body["error"]["code"], body["id"]) == (409, "not_pending", ids["待查"])
    assert spending_app.txns.read_bytes() == before

    # After the user approves it in fava, the id the agent saw is old and the key finds `*`.
    old = ids["採買與晚餐"]
    assert approve(spending_app, {"items": [{"id": old}]})[0] == 200
    approved = spending_app.txns.read_bytes()
    status, body = call(spending_app, {**fields, "id": old, "key": "web-123"})
    assert (status, body["error"]["code"]) == (409, "approved")
    assert body["entry"].startswith('2026-10-05 * "全聯" "採買與晚餐"')
    assert spending_app.txns.read_bytes() == approved


@pytest.mark.parametrize("call", [update, delete])
def test_locating_refusals(spending_app: SpendingApp, call: Any) -> None:
    ids = pending_ids(spending_app, "2026-10-05", "2026-08-10")
    fields = SMALL if call is update else {}
    gone = "0" * 32
    before = spending_app.txns.read_bytes()

    assert code_of(call(spending_app, {**fields, "key": "web-123"})) == (422, "missing")
    assert call(spending_app, {**fields, "id": ""})[1]["error"]["field"] == "id"
    status, body = call(spending_app, {**fields, "id": ids["採買與晚餐"], "key": "lunch"})
    assert (status, body["error"]["code"], body["id"]) == (409, "key_mismatch", ids["採買與晚餐"])
    assert code_of(call(spending_app, {**fields, "id": gone, "key": "nope"})) == (404, "not_found")
    status, body = call(spending_app, {**fields, "id": gone})
    assert (status, body["error"]["code"], "entry" in body) == (409, "stale", False)
    assert spending_app.txns.read_bytes() == before

    with spending_app.txns.open("a", encoding="utf-8") as txns:
        txns.write('\n2026-10-06 ! "同一個 link"  ^ik-lunch\n  Expenses:Food:Dinner  1 TWD\n')
        txns.write("  Assets:TW:Cash\n")
    shared = spending_app.txns.read_bytes()
    ids = pending_ids(spending_app, "2026-08-10")
    for body in ({"id": ids["代墊午餐"]}, {"id": ids["代墊午餐"], "key": "lunch"}):
        status, response = call(spending_app, {**fields, **body})
        assert (status, response["error"]["code"]) == (409, "ambiguous_key")
        assert response["id"] == ids["代墊午餐"]
    assert spending_app.txns.read_bytes() == shared


def test_update_rejects_what_add_rejects(spending_app: SpendingApp) -> None:
    id_ = pending_ids(spending_app, "2026-10-05")["採買與晚餐"]
    before = spending_app.txns.read_bytes()
    for change in (
        {"targets": [{"account": "錢包", "amount": "1"}]},
        {"targets": [{"account": "Expenses:Nope", "amount": "1"}]},
        {"date": "2026-02-30"},
        {"tags": ["bad tag"]},
    ):
        body = {**GROCERIES, **change}
        added = add(spending_app, {**body, "key": "new"})
        assert added[0] == 422
        assert update(spending_app, {**body, "id": id_}) == added
    assert update(spending_app, {**GROCERIES, "id": id_, "links": []})[1]["error"]["code"] == (
        "unknown_field"
    )
    assert spending_app.txns.read_bytes() == before


def test_update_drops_the_price_of_an_entry(spending_app: SpendingApp) -> None:
    # 訂金 has a price, and its card posting has no amount for beancount to fill in.
    id_ = pending_ids(spending_app, "2026-10-05")["訂金"]
    body = {"date": "2026-10-05", "source": "國泰卡", "target": "晚餐", "amount": "337"}
    status, response = update(spending_app, {**body, "payee": "Hotel", "id": id_})
    assert (status, response["updated"]) == (200, True)
    assert "@" in response["previous"]
    assert "@" not in response["entry"]
    assert spending_app.day("2026-10-05")["ledger_errors"] == 0


def test_delete_takes_an_entry_with_a_price(spending_app: SpendingApp) -> None:
    id_ = pending_ids(spending_app, "2026-10-05")["訂金"]
    before = spending_app.txns.read_text(encoding="utf-8")
    status, body = delete(spending_app, {"id": id_})
    assert (status, body["deleted"]) == (200, True)
    # The response shows the entry as beancount loaded it, with the amount it filled in.
    assert body["entry"].endswith(
        "  Liabilities:Card:Cathay                          -337.050 TWD\n"
    )
    old = entry_text(before, '2026-10-05 ! "Hotel" "訂金"')
    assert spending_app.txns.read_text(encoding="utf-8") == before.replace(old + "\n", "")


@pytest.fixture
def broker_spending(tmp_path: Path) -> SpendingApp:
    shutil.copytree(SPENDING_LEDGER, tmp_path / "ledger")
    with (tmp_path / "ledger" / "main.beancount").open("a", encoding="utf-8") as ledger:
        ledger.write(BROKER_OPENS)
    app = create_app([str(tmp_path / "ledger" / "main.beancount")], poll_watcher=True)
    return SpendingApp(app, tmp_path / "ledger" / "txns.beancount")


def test_a_trade_is_deleted_but_not_updated(broker_spending: SpendingApp) -> None:
    app = broker_spending
    assert post(app, "/spending/extension/AgentApi/trades", BUY)[0] == 201
    id_ = app.day("2026-09-24")["transactions"][0]["id"]
    before = app.txns.read_bytes()

    body = {"date": "2026-09-24", "source": "交割戶", "target": "Expenses:Investing:Fees"}
    status, response = update(app, {**body, "amount": "1", "id": id_, "key": "t1"})
    assert (status, response["error"]["code"]) == (409, "not_updatable")
    assert "delete" in response["error"]["message"]
    assert "trades" in response["error"]["message"]
    assert app.txns.read_bytes() == before

    status, response = delete(app, {"id": id_, "key": "t1"})
    assert (status, response["entry"]) == (200, BUY_ENTRY)
    assert "^ik-t1" not in app.txns.read_text(encoding="utf-8")
    assert app.day("2026-09-24")["ledger_errors"] == 0


DUPLICATE_PLUGIN = """
from beancount.core.data import Transaction

__plugins__ = ["duplicate_parking"]


def duplicate_parking(entries, options_map):
    copies = [
        e._replace(narration="複製的停車")
        for e in entries
        if isinstance(e, Transaction) and e.narration == "停車"
    ]
    return entries + copies, []
"""


@pytest.mark.parametrize(
    ("module", "source", "names"),
    [
        ("duplicate_parking_plugin", DUPLICATE_PLUGIN, ["停車", "複製的停車"]),
        ("flag_meta_plugin", FLAG_META_PLUGIN, ["停車"]),
    ],
)
def test_entries_a_plugin_made_or_changed_are_not_editable(
    tmp_path: Path, monkeypatch: Any, module: str, source: str, names: list[str]
) -> None:
    (tmp_path / "plugins").mkdir()
    (tmp_path / "plugins" / f"{module}.py").write_text(source)
    monkeypatch.syspath_prepend(str(tmp_path / "plugins"))
    shutil.copytree(SPENDING_LEDGER, tmp_path / "ledger")
    main = tmp_path / "ledger" / "main.beancount"
    main.write_text(f'plugin "{module}"\n' + main.read_text(encoding="utf-8"))
    app = SpendingApp(
        create_app([str(main)], poll_watcher=True), tmp_path / "ledger" / "txns.beancount"
    )
    ids = pending_ids(app, "2026-08-11")
    assert sorted(ids) == sorted(names)
    before = app.txns.read_bytes()
    body = {"date": "2026-08-11", "source": "錢包", "target": "雜貨", "amount": "1"}

    for name in names:
        assert code_of(update(app, {**body, "id": ids[name]})) == (409, "not_editable")
        assert code_of(delete(app, {"id": ids[name]})) == (409, "not_editable")
    assert app.txns.read_bytes() == before


def test_delete_removes_the_entry_and_one_blank_line(spending_app: SpendingApp) -> None:
    id_ = pending_ids(spending_app, "2026-10-05")["採買與晚餐"]
    before = spending_app.txns.read_text(encoding="utf-8")
    old = entry_text(before, GROCERIES_HEADER)
    body = {"id": id_, "key": "web-123"}

    assert delete(spending_app, body) == (
        200,
        {
            "deleted": True,
            "id": id_,
            "key": "web-123",
            "entry": old,
            "ledger_errors": 0,
            "reload_error": None,
        },
    )
    assert spending_app.txns.read_text(encoding="utf-8") == before.replace(old + "\n", "")
    assert not state_file(spending_app).exists()

    assert code_of(delete(spending_app, body)) == (404, "not_found")
    assert code_of(delete(restarted(spending_app), body)) == (404, "not_found")

    # A new entry with the same key is another version: the old id never deletes it.
    new = {"date": "2026-10-06", "source": "錢包", "target": "晚餐", "amount": "1"}
    assert add(spending_app, {**new, "key": "web-123"})[0] == 201
    recreated = spending_app.txns.read_bytes()
    for app in (spending_app, restarted(spending_app)):
        status, response = delete(app, body)
        assert (status, response["error"]["code"]) == (409, "stale")
        assert response["entry"].startswith("2026-10-06 ! ^ik-web-123\n")
    assert spending_app.txns.read_bytes() == recreated


def test_delete_retry_by_id_alone_is_stale(spending_app: SpendingApp) -> None:
    id_ = pending_ids(spending_app, "2026-08-11")["停車"]
    status, body = delete(spending_app, {"id": id_})
    assert (status, body["key"]) == (200, None)
    deleted = spending_app.txns.read_bytes()
    assert code_of(delete(spending_app, {"id": id_})) == (409, "stale")
    assert code_of(delete(restarted(spending_app), {"id": id_})) == (409, "stale")
    assert spending_app.txns.read_bytes() == deleted


def test_delete_refuses_identical_entries_without_a_key(spending_app: SpendingApp) -> None:
    twin = '\n2026-10-07 ! "重複"\n  Expenses:Food:Dinner  5 TWD\n  Assets:TW:Cash\n'
    with spending_app.txns.open("a", encoding="utf-8") as txns:
        txns.write(twin * 2)
    before = spending_app.txns.read_bytes()
    ids = [txn["id"] for txn in spending_app.day("2026-10-07")["transactions"]]
    assert len(set(ids)) == 2

    for app in (spending_app, restarted(spending_app)):
        for id_ in ids:
            status, body = delete(app, {"id": id_})
            assert (status, body["error"]["code"], body["id"]) == (409, "ambiguous_entry", id_)
            assert body["entry"].startswith('2026-10-07 ! "重複"\n')
    assert spending_app.txns.read_bytes() == before


def test_delete_an_entry_in_the_main_file(spending_app: SpendingApp) -> None:
    main, _ = with_entry_in_main(spending_app)
    before_main, before_txns = main.read_text(encoding="utf-8"), spending_app.txns.read_bytes()
    id_ = pending_ids(spending_app, "2026-10-05")["主檔中的待核准"]
    assert delete(spending_app, {"id": id_})[0] == 200
    assert main.read_text(encoding="utf-8") == before_main.replace(OTHER_FILE_ENTRY, "\n")
    assert spending_app.txns.read_bytes() == before_txns


LAYOUT = (
    '2026-10-06 ! "前一筆"\n  Expenses:Food:Dinner  1 TWD\n  Assets:TW:Cash\n'
    "\n"
    '2026-10-06 ! "目標" ^ik-layout\n'
    "  ; 縮排註解屬於這筆交易\n"
    "  Expenses:Food:Dinner  2 TWD\n"
    "  Assets:TW:Cash\n"
    "\n"
    "\n"
    "; 未縮排的註解\n"
    '2026-10-06 ! "最後一筆"\n  Expenses:Food:Dinner  3 TWD\n  Assets:TW:Cash\n'
)


@pytest.mark.parametrize("target", ["目標", "最後一筆"])
@pytest.mark.parametrize("call", [update, delete])
@pytest.mark.parametrize("newline", ["\n", "\r\n"])
@pytest.mark.parametrize("final_newline", [True, False])
def test_edits_keep_the_file_layout(
    spending_app: SpendingApp, target: str, call: Any, newline: str, final_newline: bool
) -> None:
    text = LAYOUT if final_newline else LAYOUT.removesuffix("\n")
    spending_app.txns.write_bytes(text.replace("\n", newline).encode())
    id_ = pending_ids(spending_app, "2026-10-06")[target]
    old = entry_text(text, f'2026-10-06 ! "{target}"')
    body = {"date": "2026-10-06", "source": "錢包", "target": "晚餐", "amount": "9"}

    if call is update:
        status, response = update(spending_app, {**body, "narration": "改過", "id": id_})
        new = response["entry"] if old.endswith("\n") else response["entry"].removesuffix("\n")
        expected = text.replace(old, new)
    else:
        status, response = delete(spending_app, {"id": id_})
        expected = text.replace(old + "\n", "") if target == "目標" else text.replace(old, "")
    assert status == 200, response
    assert spending_app.txns.read_bytes() == expected.replace("\n", newline).encode()
    assert spending_app.day("2026-10-06")["ledger_errors"] == 0


class Crash(BaseException):
    """The process stops between two steps, as when its container is killed."""


def io_error(*_: object) -> None:
    raise OSError(5, "Input/output error")


def test_a_failed_intent_leaves_the_ledger_alone(
    spending_app: SpendingApp, monkeypatch: Any
) -> None:
    id_ = pending_ids(spending_app, "2026-10-05")["採買與晚餐"]
    before = spending_app.txns.read_bytes()

    def disk_full(*_: object) -> None:
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(extension, "_save_pending", disk_full)
    for call, body in (
        (update, {**GROCERIES, "id": id_}),
        (delete, {"id": id_, "key": "web-123"}),
    ):
        status, response = call(spending_app, body)
        assert (status, response["error"]["code"]) == (500, "write_error")
        assert "No space left on device" in response["error"]["message"]
    assert spending_app.txns.read_bytes() == before
    assert not state_file(spending_app).exists()


def assert_locked(app: SpendingApp, id_: str) -> None:
    for status, body in (
        delete(app, {"id": id_, "key": "web-123"}),
        update(app, {**GROCERIES, "id": id_}),
        # Another entry in the same file.
        delete(app, {"id": pending_ids(app, "2026-08-11")["停車"]}),
        # The same key, and a new key that goes to the same file.
        add(app, {**SMALL, "key": "web-123"}),
        add(app, {**SMALL, "key": "brand-new"}),
    ):
        assert (status, body["error"]["code"]) == (409, "write_state_unknown"), body
        assert str(state_file(app)) in body["error"]["message"]


def test_a_failed_write_locks_its_key_and_file_until_the_owner_clears_it(
    spending_app: SpendingApp, monkeypatch: Any
) -> None:
    id_ = pending_ids(spending_app, "2026-10-05")["採買與晚餐"]
    before = spending_app.txns.read_bytes()
    monkeypatch.setattr(extension, "_replace_file", io_error)

    status, body = delete(spending_app, {"id": id_, "key": "web-123"})
    assert (status, body["error"]["code"]) == (500, "write_error")
    assert str(state_file(spending_app)) in body["error"]["message"]
    pending = json.loads(state_file(spending_app).read_text(encoding="utf-8"))["pending"]
    assert [(i["op"], i["key"], i["target_file"], i["id"]) for i in pending] == [
        ("delete", "web-123", str(spending_app.txns), id_)
    ]
    monkeypatch.undo()

    # Neither fava's reload before each request nor a restart clears the lock.
    assert_locked(spending_app, id_)
    assert_locked(restarted(spending_app), id_)
    assert spending_app.txns.read_bytes() == before

    state_file(spending_app).unlink()
    assert delete(spending_app, {"id": id_, "key": "web-123"})[0] == 200


def test_a_crash_after_the_write_keeps_the_lock_across_a_restart(
    spending_app: SpendingApp, monkeypatch: Any
) -> None:
    id_ = pending_ids(spending_app, "2026-10-05")["採買與晚餐"]
    save = extension._save_pending

    def crash_before_the_clear(path: Path, items: list[Any]) -> None:
        if not items:
            raise Crash
        save(path, items)

    monkeypatch.setattr(extension, "_save_pending", crash_before_the_clear)
    with pytest.raises(Crash):
        delete(spending_app, {"id": id_, "key": "web-123"})
    monkeypatch.undo()

    assert GROCERIES_HEADER not in spending_app.txns.read_text(encoding="utf-8")
    app = restarted(spending_app)
    assert code_of(delete(app, {"id": id_, "key": "web-123"})) == (409, "write_state_unknown")
    assert code_of(add(app, {**SAME_GROCERIES})) == (409, "write_state_unknown")


def test_a_failed_clear_is_an_error_and_keeps_the_lock(
    spending_app: SpendingApp, monkeypatch: Any
) -> None:
    id_ = pending_ids(spending_app, "2026-10-05")["採買與晚餐"]
    save = extension._save_pending

    def fail_the_clear(path: Path, items: list[Any]) -> None:
        if not items:
            io_error()
        save(path, items)

    monkeypatch.setattr(extension, "_save_pending", fail_the_clear)
    status, body = update(spending_app, {**GROCERIES, "id": id_})
    monkeypatch.undo()

    assert (status, body["error"]["code"]) == (500, "write_error")
    assert NEW_GROCERIES in spending_app.txns.read_text(encoding="utf-8")
    pending = json.loads(state_file(spending_app).read_text(encoding="utf-8"))["pending"]
    assert [(i["op"], i["key"]) for i in pending] == [("update", "web-123")]
    new_id = pending_ids(spending_app, "2026-10-05")["採買"]
    status, body = update(restarted(spending_app), {**GROCERIES, "id": new_id})
    assert (status, body["error"]["code"]) == (409, "write_state_unknown")


def fail_state_writes_after_the_ledger_write(monkeypatch: Any, *, restore: bool) -> None:
    """After the ledger file is written, the state directory's fsync fails.

    Without restore, rewriting the state file fails too, as on a disk gone read-only.
    """
    replace_file, fsync_dir = extension._replace_file, extension._fsync_dir
    write_pending = extension._write_pending
    written: list[bool] = []

    def replace(*args: Any) -> bool:
        written.append(replace_file(*args))
        return written[-1]

    def fsync(path: Path) -> None:
        if any(written):
            raise OSError("disk error")
        fsync_dir(path)

    def write(path: Path, items: Any) -> None:
        if any(written) and not restore:
            raise OSError(30, "Read-only file system")
        write_pending(path, items)

    monkeypatch.setattr(extension, "_replace_file", replace)
    monkeypatch.setattr(extension, "_fsync_dir", fsync)
    monkeypatch.setattr(extension, "_write_pending", write)


def test_a_failed_fsync_after_removing_the_state_file_keeps_the_lock(
    spending_app: SpendingApp, monkeypatch: Any
) -> None:
    id_ = pending_ids(spending_app, "2026-10-05")["採買與晚餐"]
    fail_state_writes_after_the_ledger_write(monkeypatch, restore=True)
    status, body = delete(spending_app, {"id": id_, "key": "web-123"})
    monkeypatch.undo()

    assert (status, body["error"]["code"]) == (500, "write_error")
    assert "disk error" in body["error"]["message"]
    assert GROCERIES_HEADER not in spending_app.txns.read_text(encoding="utf-8")
    pending = json.loads(state_file(spending_app).read_text(encoding="utf-8"))["pending"]
    assert [(i["op"], i["key"], i["id"]) for i in pending] == [("delete", "web-123", id_)]
    app = restarted(spending_app)
    assert code_of(delete(app, {"id": id_, "key": "web-123"})) == (409, "write_state_unknown")
    assert code_of(add(app, {**SAME_GROCERIES})) == (409, "write_state_unknown")
    assert code_of(add(app, {**SMALL, "key": "brand-new"})) == (409, "write_state_unknown")

    state_file(spending_app).unlink()
    assert add(app, {**SAME_GROCERIES})[0] == 201


def test_a_failed_fsync_after_replacing_the_state_file_keeps_every_item(
    spending_app: SpendingApp, monkeypatch: Any
) -> None:
    main, _ = with_entry_in_main(spending_app)
    ids = pending_ids(spending_app, "2026-10-05")
    replace_file = extension._replace_file

    def fail_main(path: str, old: bytes, new: bytes) -> bool:
        if path == str(main):
            io_error()
        return replace_file(path, old, new)

    monkeypatch.setattr(extension, "_replace_file", fail_main)
    assert code_of(delete(spending_app, {"id": ids["主檔中的待核准"]})) == (500, "write_error")
    monkeypatch.undo()
    fail_state_writes_after_the_ledger_write(monkeypatch, restore=True)
    status, body = update(spending_app, {**GROCERIES, "id": ids["採買與晚餐"]})
    monkeypatch.undo()

    assert (status, body["error"]["code"]) == (500, "write_error")
    assert NEW_GROCERIES in spending_app.txns.read_text(encoding="utf-8")
    pending = json.loads(state_file(spending_app).read_text(encoding="utf-8"))["pending"]
    assert [(i["target_file"], i["op"]) for i in pending] == [
        (str(main), "delete"),
        (str(spending_app.txns), "update"),
    ]
    app = restarted(spending_app)
    new_id = pending_ids(app, "2026-10-05")["採買"]
    assert code_of(update(app, {**GROCERIES, "id": new_id})) == (409, "write_state_unknown")
    assert code_of(delete(app, {"id": ids["主檔中的待核准"]})) == (409, "write_state_unknown")


def test_a_lost_state_file_locks_this_process_and_says_so(
    spending_app: SpendingApp, monkeypatch: Any
) -> None:
    id_ = pending_ids(spending_app, "2026-10-05")["採買與晚餐"]
    fail_state_writes_after_the_ledger_write(monkeypatch, restore=False)
    status, body = delete(spending_app, {"id": id_, "key": "web-123"})
    monkeypatch.undo()

    assert (status, body["error"]["code"]) == (500, "write_error")
    assert not state_file(spending_app).exists()
    assert "keeps a record" not in body["error"]["message"]
    assert "Keeping a record of this write" in body["error"]["message"]
    assert_locked(spending_app, id_)


def test_a_failed_fsync_after_recording_the_intent_leaves_no_record(
    spending_app: SpendingApp, monkeypatch: Any
) -> None:
    id_ = pending_ids(spending_app, "2026-10-05")["採買與晚餐"]
    before = spending_app.txns.read_bytes()
    monkeypatch.setattr(extension, "_fsync_dir", io_error)
    status, body = delete(spending_app, {"id": id_, "key": "web-123"})
    monkeypatch.undo()

    assert (status, body["error"]["code"]) == (500, "write_error")
    assert "the ledger is unchanged" in body["error"]["message"]
    assert spending_app.txns.read_bytes() == before
    assert not state_file(spending_app).exists()
    assert delete(spending_app, {"id": id_, "key": "web-123"})[0] == 200


def test_failed_writes_to_two_files_stay_locked(
    spending_app: SpendingApp, monkeypatch: Any
) -> None:
    main, _ = with_entry_in_main(spending_app)
    ids = pending_ids(spending_app, "2026-10-05")
    monkeypatch.setattr(extension, "_replace_file", io_error)

    assert code_of(delete(spending_app, {"id": ids["採買與晚餐"]})) == (500, "write_error")
    # Another file and another key are not locked by the first failure.
    assert code_of(delete(spending_app, {"id": ids["主檔中的待核准"]})) == (500, "write_error")
    monkeypatch.undo()

    pending = json.loads(state_file(spending_app).read_text(encoding="utf-8"))["pending"]
    assert [i["target_file"] for i in pending] == [str(spending_app.txns), str(main)]
    app = restarted(spending_app)
    for id_ in (ids["採買與晚餐"], ids["主檔中的待核准"]):
        assert code_of(delete(app, {"id": id_})) == (409, "write_state_unknown")


def test_an_unreadable_state_file_locks_every_write(spending_app: SpendingApp) -> None:
    id_ = pending_ids(spending_app, "2026-08-11")["停車"]
    state_file(spending_app).write_text("{not json", encoding="utf-8")
    assert code_of(delete(spending_app, {"id": id_})) == (409, "write_state_unknown")
    assert code_of(add(spending_app, {**SMALL, "key": "brand-new"})) == (409, "write_state_unknown")


@pytest.mark.parametrize(
    "change", ["edit the file", "same key in another file", "drop the include"]
)
@pytest.mark.parametrize("call", [update, delete])
def test_a_change_after_the_load_is_stale(
    spending_app: SpendingApp, monkeypatch: Any, change: str, call: Any
) -> None:
    id_ = pending_ids(spending_app, "2026-10-05")["採買與晚餐"]
    main = spending_app.txns.with_name("main.beancount")

    def edit() -> None:
        if change == "edit the file":
            with spending_app.txns.open("a", encoding="utf-8") as txns:
                txns.write("; written by an editor\n")
        elif change == "same key in another file":
            with main.open("a", encoding="utf-8") as file:
                file.write('\n2026-10-06 ! "另一筆" ^ik-web-123\n  Expenses:Food:Dinner  1 TWD\n')
                file.write("  Assets:TW:Cash\n")
        else:
            text = main.read_text(encoding="utf-8")
            main.write_text(text.replace('include "txns.beancount"', ""), encoding="utf-8")

    load_files = extension.AgentApi._load_files
    loads = []

    def edit_before_the_second_load(self: Any) -> Any:
        loads.append(None)
        if len(loads) == 2:
            edit()
            edited.append(spending_app.txns.read_bytes())
        return load_files(self)

    edited: list[bytes] = []
    monkeypatch.setattr(extension.AgentApi, "_load_files", edit_before_the_second_load)
    body = {**GROCERIES, "id": id_} if call is update else {"id": id_, "key": "web-123"}
    assert code_of(call(spending_app, body)) == (409, "stale")
    assert spending_app.txns.read_bytes() == edited[0]
    assert not state_file(spending_app).exists()


def test_add_before_the_reload_lands_sees_the_delete_and_the_update(
    spending_app: SpendingApp, monkeypatch: Any
) -> None:
    ids = pending_ids(spending_app, "2026-10-05", "2026-08-10")
    # Another request thread has claimed every reload and is still loading.
    monkeypatch.setattr(FavaLedger, "changed", lambda _: False)

    lunch = {"date": "2026-08-10", "source": "錢包", "target": "晚餐", "amount": "130"}
    status, body = update(spending_app, {**lunch, "id": ids["代墊午餐"], "key": "lunch"})
    assert status == 200
    old = {**lunch, "amount": "120", "payee": "小明", "narration": "代墊午餐"}
    status, response = add(
        spending_app, {**old, "tags": ["reimburse"], "meta": {"note": "還代墊"}, "key": "lunch"}
    )
    assert (status, response["error"]["code"], response["entry"]) == (
        409,
        "key_conflict",
        body["entry"],
    )

    # 代墊午餐 comes after 採買與晚餐 in the file, so the update left that entry's id alone.
    assert delete(spending_app, {"id": ids["採買與晚餐"], "key": "web-123"})[0] == 200
    status, body = add(spending_app, SAME_GROCERIES)
    assert (status, body["created"]) == (201, True)
    assert spending_app.txns.read_text(encoding="utf-8").count("^ik-web-123") == 1


def test_update_delete_and_add_run_one_at_a_time(spending_app: SpendingApp) -> None:
    ids = pending_ids(spending_app, "2026-10-05", "2026-08-11")
    barrier = threading.Barrier(3, timeout=30)

    def together(work: Callable[[], Any]) -> Callable[[], Any]:
        def run() -> Any:
            barrier.wait()
            return work()

        return run

    def adds() -> list[int]:
        return [add(spending_app, {**SMALL, "key": f"c{n}"})[0] for n in range(10)]

    updated, deleted, added = run_together(
        together(lambda: update(spending_app, {**GROCERIES, "id": ids["採買與晚餐"]})),
        together(lambda: delete(spending_app, {"id": ids["停車"]})),
        together(adds),
        timeout=120,
    )
    assert (updated[0], deleted[0], added) == (200, 200, [201] * 10)
    text = spending_app.txns.read_text(encoding="utf-8")
    assert NEW_GROCERIES in text
    assert '"停車"' not in text
    assert all(text.count(f"^ik-c{n}\n") == 1 for n in range(10))
    assert spending_app.day("2026-10-05")["ledger_errors"] == 0


ACCOUNT_OPENS = """
2026-01-01 open Assets:Old TWD
2026-10-04 close Assets:Old
2026-01-01 open Assets:Today TWD
2026-10-05 close Assets:Today
2027-01-01 open Assets:Future TWD
  name-zh: "未來"
"""


def test_accounts_lists_the_accounts_open_today_or_later(
    spending_app: SpendingApp, monkeypatch: Any
) -> None:
    with spending_app.txns.with_name("main.beancount").open("a", encoding="utf-8") as main:
        main.write(ACCOUNT_OPENS)
    monkeypatch.setattr(extension, "_today", lambda: datetime.date(2026, 10, 5))

    def account(name: str, name_zh: str | None, currencies: list[str], opened: str) -> Any:
        return {"account": name, "name_zh": name_zh, "open_date": opened, "currencies": currencies}

    assert post(spending_app, ACCOUNTS, {}) == (
        200,
        {
            "accounts": [
                account("Assets:Future", "未來", ["TWD"], "2027-01-01"),
                account("Assets:TW:Bank", "銀行", ["TWD"], "2026-01-01"),
                account("Assets:TW:Cash", "錢包", ["TWD"], "2026-01-01"),
                account("Assets:Today", None, ["TWD"], "2026-01-01"),
                account("Assets:US:Bank", None, ["USD"], "2026-01-01"),
                account("Expenses:Daily:Groceries", "日用/雜貨", ["TWD"], "2026-01-01"),
                account("Expenses:Food:Dinner", "食物/晚餐", ["TWD", "USD"], "2026-01-01"),
                account("Expenses:Travel", None, ["USD"], "2026-01-01"),
                account("Liabilities:Card:Cathay", "國泰卡", ["TWD"], "2026-01-01"),
            ],
            "ledger_errors": 0,
        },
    )


@pytest.mark.parametrize(
    ("body", "field", "code"), [([], "", "invalid_body"), ({"all": True}, "all", "unknown_field")]
)
def test_accounts_rejections(
    spending_app: SpendingApp, body: object, field: str, code: str
) -> None:
    status, response = post(spending_app, ACCOUNTS, body)
    assert (status, response["error"]["field"], response["error"]["code"]) == (422, field, code)


def query(app: SpendingApp, text: str) -> list[list[Any]]:
    body = call("query", {"query_string": text})
    response = app.app.test_client().post(
        "/spending/extension/AgentApi/mcp",
        data=json.dumps(body),
        content_type="application/json",
        headers=mcp_headers(body),
    )
    result = response.get_json()["result"]
    assert result["isError"] is False, result
    return result["structuredContent"]["data"]["rows"]


def test_select_id_and_entry_reads_every_kind_of_entry(broker_spending: SpendingApp) -> None:
    app = broker_spending
    trades = "/spending/extension/AgentApi/trades"
    no_fee = {k: v for k, v in BUY.items() if k not in ("total", "fees_account")}
    assert post(app, trades, {**no_fee, "fee": "0", "key": "t0"})[0] == 201
    assert post(app, trades, BUY)[0] == 201
    # The trade without a fee has no expense posting, so spending leaves it out.
    spent = {txn["key"]: txn["id"] for txn in app.day("2026-09-24")["transactions"]}
    assert list(spent) == ["t1"]

    [(id_, entry)] = query(app, "SELECT DISTINCT id, entry WHERE 'ik-t1' IN links")
    assert id_ == spent["t1"]
    assert "cost=Cost(number=Decimal('100.5')" in entry
    [(_, entry)] = query(app, "SELECT DISTINCT id, entry WHERE 'ik-t0' IN links")
    assert "cost=Cost(number=Decimal('100.5')" in entry

    [(id_, entry)] = query(app, "SELECT DISTINCT id, entry WHERE 'ik-lunch' IN links")
    assert "tags=frozenset({'reimburse'})" in entry
    assert "'note': '還代墊'" in entry

    rows = query(app, "SELECT DISTINCT id, entry WHERE date = 2026-10-05")
    entries = {id_: entry for id_, entry in rows}
    assert len(entries) == 4
    assert set(pending_ids(app, "2026-10-05").values()) < set(entries)
    # A transfer has no expense posting, so only the query lists it.
    assert any("narration='提款'" in entry for entry in entries.values())
    assert any("price=32.1 TWD" in entry for entry in entries.values())
