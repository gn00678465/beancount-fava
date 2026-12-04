from __future__ import annotations

import datetime
from decimal import Decimal
from pathlib import Path
from zoneinfo import ZoneInfo

import fava.core  # noqa: F401  # fava.beans.str raises a circular ImportError unless fava.core loads first
import pytest
from beancount import loader
from beancount.core.data import Close, Open, Transaction
from fava.beans import create
from fava.beans.funcs import hash_entry
from fava.beans.str import to_string

from beancount_agent_api.core import (
    Accounts,
    AddRequest,
    ApproveItem,
    EntryFields,
    Located,
    Locator,
    Refusal,
    Rejection,
    Target,
    TradeRequest,
    build_entry,
    build_trade,
    build_transaction,
    delete_entry_lines,
    flag_offset,
    identical_pending,
    locate,
    open_accounts,
    parse_accounts_request,
    parse_add_request,
    parse_approve_request,
    parse_delete_request,
    parse_spending_request,
    parse_trade_request,
    parse_update_body,
    parse_update_request,
    replace_entry_lines,
    spending,
)

LEDGER = Path(__file__).resolve().parent / "fixtures" / "agent-ledger" / "main.beancount"
TZ = ZoneInfo("Asia/Taipei")
TODAY = datetime.date(2026, 9, 30)
DINNER = {"date": "2026-09-24", "source": "錢包", "target": "晚餐", "amount": "190", "key": "d1"}


@pytest.fixture(scope="module")
def accounts() -> Accounts:
    entries, errors, options = loader.load_file(str(LEDGER))
    assert errors == []
    return Accounts.from_directives(
        [entry for entry in entries if isinstance(entry, Open)],
        [entry for entry in entries if isinstance(entry, Close)],
        options["operating_currency"],
        options["name_expenses"],
    )


def parse(accounts: Accounts, **changes: object) -> AddRequest | Rejection:
    raw = {**DINNER, **changes}
    return parse_add_request({k: v for k, v in raw.items() if v is not None}, accounts, TZ, TODAY)


def code(result: AddRequest | Rejection) -> tuple[str, str]:
    assert isinstance(result, Rejection), result
    return result.field, result.code


def test_dinner_resolves_aliases(accounts: Accounts) -> None:
    assert parse(accounts) == AddRequest(
        date=datetime.date(2026, 9, 24),
        time=None,
        source="Assets:TW:Cash",
        targets=(Target("Expenses:Food:Dinner", Decimal(190)),),
        currency="TWD",
        narration="",
        payee=None,
        tags=frozenset(),
        meta=(),
        key="d1",
        dry_run=False,
    )


@pytest.mark.parametrize(
    ("source", "target", "expected"),
    [
        ("錢包", "晚餐", ("Assets:TW:Cash", "Expenses:Food:Dinner")),
        ("Assets:TW:Cash", "食物/晚餐", ("Assets:TW:Cash", "Expenses:Food:Dinner")),
        ("錢包", "Expenses:Food:Dinner", ("Assets:TW:Cash", "Expenses:Food:Dinner")),
        (
            "Equity:Opening-Balances",
            "食物/午餐",
            ("Equity:Opening-Balances", "Expenses:Food:Lunch"),
        ),
        ("錢包", "公務/午餐", ("Assets:TW:Cash", "Expenses:Work:Lunch")),
    ],
)
def test_account_aliases(
    accounts: Accounts, source: str, target: str, expected: tuple[str, str]
) -> None:
    result = parse(accounts, source=source, target=target)
    assert isinstance(result, AddRequest), result
    assert (result.source, result.targets[0].account) == expected


def test_shared_last_segment_lists_every_candidate(accounts: Accounts) -> None:
    assert parse(accounts, target="午餐") == Rejection(
        "target",
        "ambiguous_account",
        "'午餐' matches more than one account; send one of the candidates.",
        ("Expenses:Food:Lunch", "Expenses:Work:Lunch"),
    )


@pytest.mark.parametrize(
    ("changes", "expected"),
    [
        ({"source": "悠遊卡"}, ("source", "account_closed")),
        ({"source": "悠遊卡", "date": "2026-06-30"}, None),
        ({"date": "2025-12-31"}, ("source", "account_not_open")),
        ({"date": "2026-01-01"}, None),
        ({"source": "Assets:錢包"}, ("source", "invalid_account_name")),
        ({"target": "Expenses:Food:Snack"}, ("target", "unknown_account")),
        ({"target": "錢包"}, ("target", "same_account")),
        ({"currency": "USD"}, ("currency", "currency_not_allowed")),
        ({"currency": "twd"}, ("currency", "invalid_currency")),
    ],
)
def test_account_rules(
    accounts: Accounts, changes: dict[str, str], expected: tuple[str, str] | None
) -> None:
    result = parse(accounts, **changes)
    if expected is None:
        assert isinstance(result, AddRequest), result
    else:
        assert code(result) == expected


def test_closed_account_message(accounts: Accounts) -> None:
    assert parse(accounts, source="悠遊卡") == Rejection(
        "source", "account_closed", "Assets:TW:EasyCard was closed on 2026-06-30."
    )
    assert parse(accounts, currency="USD") == Rejection(
        "currency", "currency_not_allowed", "Assets:TW:Cash accepts only TWD."
    )


def test_invalid_account_name_opened_in_the_ledger() -> None:
    accounts = Accounts.from_directives(
        [
            Open({"name-zh": "零錢"}, datetime.date(2026, 1, 1), "Assets:Cash:錢包", None, None),
            Open({}, datetime.date(2026, 1, 1), "Expenses:Food", None, None),
        ],
        [],
        ["TWD"],
        "Expenses",
    )
    assert parse(accounts, source="零錢", target="Expenses:Food") == Rejection(
        "source", "invalid_account_name", "Assets:Cash:錢包 is not a valid account name."
    )


@pytest.mark.parametrize(
    "amount",
    ["190.5.1", "1 @ 2", "-5", "0.001", "0", "0.00", "１９０", "190\n", "1e3", "", "1" * 16],
)
def test_bad_amounts(accounts: Accounts, amount: str) -> None:
    assert code(parse(accounts, amount=amount)) == ("amount", "invalid_amount")


@pytest.mark.parametrize(
    ("amount", "expected"),
    [("190", "190"), ("0.5", "0.5"), ("12.34", "12.34"), ("9" * 15 + ".99", "9" * 15 + ".99")],
)
def test_good_amounts(accounts: Accounts, amount: str, expected: str) -> None:
    result = parse(accounts, amount=amount)
    assert isinstance(result, AddRequest), result
    assert result.targets[0].amount == Decimal(expected)


def test_amount_must_be_a_string(accounts: Accounts) -> None:
    assert code(parse(accounts, amount=190)) == ("amount", "invalid_type")


@pytest.mark.parametrize(
    ("time", "date", "local"),
    [
        ("2026-09-25T07:00:00+08:00", datetime.date(2026, 9, 25), "07:00:00"),
        ("2026-09-24T23:30:00Z", datetime.date(2026, 9, 25), "07:30:00"),
        ("2026-09-24T15:59:59.9-00:00", datetime.date(2026, 9, 24), "23:59:59"),
    ],
)
def test_time_converts_to_the_ledger_day(
    accounts: Accounts, time: str, date: datetime.date, local: str
) -> None:
    result = parse(accounts, date=None, time=time)
    assert isinstance(result, AddRequest), result
    assert (result.date, result.time) == (date, local)


@pytest.mark.parametrize(
    "time",
    [
        "2026-09-25T07:00:00",
        "2026-09-25 07:00:00+08:00",
        "2026-09-25T25:00:00Z",
        "9999-12-31T23:00:00Z",
        "",
    ],
)
def test_bad_times(accounts: Accounts, time: str) -> None:
    assert code(parse(accounts, date=None, time=time)) == ("time", "invalid_time")


@pytest.mark.parametrize("date", ["2026-9-24", "2026-09-31", "20260924", "2026-09-24T00:00:00"])
def test_bad_dates(accounts: Accounts, date: str) -> None:
    assert code(parse(accounts, date=date)) == ("date", "invalid_date")


def test_date_and_time_are_exclusive(accounts: Accounts) -> None:
    assert code(parse(accounts, time="2026-09-24T07:00:00+08:00")) == ("date", "date_or_time")
    assert code(parse(accounts, date=None)) == ("date", "date_or_time")


@pytest.mark.parametrize("key", ["a b", "a\n", "a^b", "", "é"])
def test_bad_keys(accounts: Accounts, key: str) -> None:
    assert code(parse(accounts, key=key)) == ("key", "invalid_key")


def test_key_charset(accounts: Accounts) -> None:
    result = parse(accounts, key="a/b.c-d_e")
    assert isinstance(result, AddRequest), result
    assert result.link == "ik-a/b.c-d_e"


@pytest.mark.parametrize("field", ["postings", "price", "cost", "flag", "links"])
def test_client_cannot_send_entry_syntax(accounts: Accounts, field: str) -> None:
    assert code(parse(accounts, **{field: "x"})) == (field, "unknown_field")


@pytest.mark.parametrize("narration", ["dinner\n", "a\rb", "tab\there", "a\ud800b", "a b", "\x00"])
def test_narration_rejects_line_breaks(accounts: Accounts, narration: str) -> None:
    assert code(parse(accounts, narration=narration)) == ("narration", "invalid_narration")


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ([], ("", "invalid_body")),
        (None, ("", "invalid_body")),
        ({**DINNER, "dry_run": "true"}, ("dry_run", "invalid_type")),
        ({k: v for k, v in DINNER.items() if k != "key"}, ("key", "missing")),
    ],
)
def test_body_shape(accounts: Accounts, raw: object, expected: tuple[str, str]) -> None:
    assert code(parse_add_request(raw, accounts, TZ, TODAY)) == expected


def test_render_dinner(accounts: Accounts) -> None:
    result = parse(accounts)
    assert isinstance(result, AddRequest), result
    assert to_string(build_transaction(result), 61, 2) == (
        "2026-09-24 ! ^ik-d1\n"
        "  Expenses:Food:Dinner                                  190 TWD\n"
        "  Assets:TW:Cash                                       -190 TWD\n"
    )


SPLIT = {
    "date": "2026-09-24",
    "source": "錢包",
    "targets": [
        {"account": "晚餐", "amount": "190"},
        {"account": "公務/午餐", "amount": "80.5"},
    ],
    "key": "s1",
}


def parse_split(accounts: Accounts, **changes: object) -> AddRequest | Rejection:
    raw = {**SPLIT, **changes}
    return parse_add_request({k: v for k, v in raw.items() if v is not None}, accounts, TZ, TODAY)


def test_render_split_keeps_the_request_order(accounts: Accounts) -> None:
    result = parse_split(accounts)
    assert isinstance(result, AddRequest), result
    assert result.targets == (
        Target("Expenses:Food:Dinner", Decimal(190)),
        Target("Expenses:Work:Lunch", Decimal("80.5")),
    )
    assert to_string(build_transaction(result), 61, 2) == (
        "2026-09-24 ! ^ik-s1\n"
        "  Expenses:Food:Dinner                                  190 TWD\n"
        "  Expenses:Work:Lunch                                  80.5 TWD\n"
        "  Assets:TW:Cash                                     -270.5 TWD\n"
    )


def target(account: str, amount: object = "10") -> dict[str, object]:
    return {"account": account, "amount": amount}


@pytest.mark.parametrize(
    ("changes", "expected"),
    [
        ({"target": "晚餐"}, ("target", "target_or_targets")),
        ({"amount": "190"}, ("amount", "target_or_targets")),
        ({"targets": None}, ("target", "missing")),
        ({"targets": None, "target": "晚餐"}, ("amount", "missing")),
        ({"targets": "晚餐"}, ("targets", "invalid_type")),
        ({"targets": []}, ("targets", "missing")),
        ({"targets": [target(f"a{i}") for i in range(21)]}, ("targets", "too_many")),
        ({"targets": ["晚餐"]}, ("targets[0]", "invalid_type")),
        ({"targets": [{**target("晚餐"), "note": "x"}]}, ("targets[0].note", "unknown_field")),
        ({"targets": [target("晚餐"), {"account": "午餐"}]}, ("targets[1].amount", "missing")),
        ({"targets": [{"amount": "1"}]}, ("targets[0].account", "missing")),
        ({"targets": [target("晚餐", 10)]}, ("targets[0].amount", "invalid_type")),
        (
            {"targets": [target("晚餐"), target("公務/午餐", "0")]},
            ("targets[1].amount", "invalid_amount"),
        ),
        (
            {"targets": [target("晚餐"), target("Expenses:Food:Snack")]},
            ("targets[1].account", "unknown_account"),
        ),
        (
            {"targets": [target("晚餐"), target("錢包")]},
            ("targets[1].account", "not_expense_account"),
        ),
        (
            {"targets": [target("晚餐"), target("Equity:Opening-Balances")]},
            ("targets[1].account", "not_expense_account"),
        ),
        (
            {"source": "晚餐", "targets": [target("公務/午餐"), target("Expenses:Food:Dinner")]},
            ("targets[1].account", "same_account"),
        ),
        (
            {"targets": [target("晚餐"), target("Expenses:Food:Dinner")]},
            ("targets[1].account", "duplicate_account"),
        ),
        ({"currency": "USD"}, ("currency", "currency_not_allowed")),
    ],
)
def test_split_rejections(
    accounts: Accounts, changes: dict[str, object], expected: tuple[str, str]
) -> None:
    assert code(parse_split(accounts, **changes)) == expected


def test_single_target_may_be_any_account(accounts: Accounts) -> None:
    result = parse(accounts, target="Equity:Opening-Balances")
    assert isinstance(result, AddRequest), result
    assert result.targets == (Target("Equity:Opening-Balances", Decimal(190)),)


def test_twenty_targets_are_accepted(accounts: Accounts) -> None:
    targets = [target("晚餐"), *(target(f"Expenses:Food:Dinner{i}") for i in range(19))]
    result = parse_split(accounts, targets=targets)
    # The 20 items pass the count check and reach account resolution.
    assert code(result) == ("targets[1].account", "unknown_account")


def test_render_with_time_and_narration(accounts: Accounts) -> None:
    result = parse(
        accounts,
        date=None,
        time="2026-09-25T07:00:00+08:00",
        amount="80.5",
        narration='早餐 "蛋餅"',
        key="b1",
    )
    assert isinstance(result, AddRequest), result
    assert to_string(build_transaction(result), 61, 2) == (
        '2026-09-25 ! "早餐 \\"蛋餅\\"" ^ik-b1\n'
        '  time: "07:00:00"\n'
        "  Expenses:Food:Dinner                                 80.5 TWD\n"
        "  Assets:TW:Cash                                      -80.5 TWD\n"
    )


@pytest.mark.parametrize(
    ("changes", "expected"),
    [
        ({"date": "2027-10-02"}, ("date", "date_out_of_range")),
        ({"date": "9999-12-31"}, ("date", "date_out_of_range")),
        ({"date": None, "time": "2027-10-01T16:00:00Z"}, ("time", "date_out_of_range")),
    ],
)
def test_dates_more_than_366_days_ahead(
    accounts: Accounts, changes: dict[str, str | None], expected: tuple[str, str]
) -> None:
    assert code(parse(accounts, **changes)) == expected


def test_last_accepted_date(accounts: Accounts) -> None:
    result = parse(accounts, date="2027-10-01")
    assert isinstance(result, AddRequest), result
    assert result.date == datetime.date(2027, 10, 1)


@pytest.mark.parametrize(
    ("changes", "expected"),
    [
        ({"payee": 1}, Rejection("payee", "invalid_type", "Send 'payee' as a JSON string.")),
        (
            {"tags": "reimburse"},
            Rejection("tags", "invalid_type", "Send 'tags' as a JSON array of strings."),
        ),
        (
            {"tags": ["reimburse", 1]},
            Rejection("tags", "invalid_type", "Send 'tags' as a JSON array of strings."),
        ),
        (
            {"meta": [["note", "還代墊"]]},
            Rejection("meta", "invalid_type", "Send 'meta' as a JSON object with string values."),
        ),
        (
            {"meta": {"amount": 190}},
            Rejection("meta", "invalid_type", "Send 'meta' as a JSON object with string values."),
        ),
        (
            {"payee": "小明\n"},
            Rejection(
                "payee",
                "invalid_payee",
                "Remove line breaks and control characters from 'payee'.",
            ),
        ),
        (
            {"tags": ["ok", "還代墊"]},
            Rejection(
                "tags",
                "invalid_tag",
                "Tag '還代墊' may use only ASCII letters, digits, and - _ / .; "
                "put other text in 'meta'.",
            ),
        ),
        (
            {"meta": {"Note": "還代墊"}},
            Rejection(
                "meta",
                "invalid_meta_key",
                "Meta key 'Note' must start with a lowercase ASCII letter, "
                "followed by ASCII letters, digits, - or _.",
            ),
        ),
        (
            {"meta": {"time": "07:00:00"}},
            Rejection("meta", "reserved_meta_key", "Remove 'time' from 'meta'; the API sets it."),
        ),
        (
            {"meta": {"note": "還\t代墊"}},
            Rejection(
                "meta",
                "invalid_meta_value",
                "Remove line breaks and control characters from meta 'note'.",
            ),
        ),
    ],
)
def test_payee_tags_meta_rejections(
    accounts: Accounts, changes: dict[str, object], expected: Rejection
) -> None:
    assert parse(accounts, **changes) == expected


@pytest.mark.parametrize("tag", ["a:b", "a+b", "é", "a b", ""])
def test_tag_charset(accounts: Accounts, tag: str) -> None:
    assert code(parse(accounts, tags=[tag])) == ("tags", "invalid_tag")


@pytest.mark.parametrize("key", ["1a", "中", "_a", "a.b", "a:b", ""])
def test_meta_key_charset(accounts: Accounts, key: str) -> None:
    assert code(parse(accounts, meta={key: "x"})) == ("meta", "invalid_meta_key")


@pytest.mark.parametrize("key", ["time", "filename", "lineno"])
def test_reserved_meta_keys(accounts: Accounts, key: str) -> None:
    assert code(parse(accounts, meta={key: "x"})) == ("meta", "reserved_meta_key")


def test_tags_collapse_and_empty_payee_is_none(accounts: Accounts) -> None:
    result = parse(accounts, payee="", tags=["b", "a/b.c-d_e", "b"], meta={"n-1": "x"})
    assert isinstance(result, AddRequest), result
    assert (result.payee, result.tags, result.meta) == (
        None,
        frozenset({"b", "a/b.c-d_e"}),
        (("n-1", "x"),),
    )


def test_render_payee_tags_meta_in_one_order(accounts: Accounts) -> None:
    common = {
        "date": None,
        "time": "2026-09-25T07:00:00+08:00",
        "narration": "手機",
        "payee": "小明",
    }
    first = parse(
        accounts, **common, tags=["reimburse", "family"], meta={"zone": "台北", "note": "還代墊"}
    )
    second = parse(
        accounts, **common, tags=["family", "reimburse"], meta={"note": "還代墊", "zone": "台北"}
    )
    assert isinstance(first, AddRequest), first
    assert isinstance(second, AddRequest), second
    expected = (
        '2026-09-25 ! "小明" "手機" #family #reimburse ^ik-d1\n'
        '  note: "還代墊"\n'
        '  time: "07:00:00"\n'
        '  zone: "台北"\n'
        "  Expenses:Food:Dinner                                  190 TWD\n"
        "  Assets:TW:Cash                                       -190 TWD\n"
    )
    assert to_string(build_transaction(first), 61, 2) == expected
    assert to_string(build_transaction(second), 61, 2) == expected


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ({"date": "2026-10-05"}, datetime.date(2026, 10, 5)),
        ({"date": "9999-11-30"}, datetime.date(9999, 11, 30)),
        ({"date": "2026-10-05\n"}, ("date", "invalid_date")),
        ({"date": "２０２６-10-05"}, ("date", "invalid_date")),
        ({"date": None}, ("date", "invalid_date")),
        ({"date": "9999-12-01"}, ("date", "invalid_date")),
        ({"from": "2026-10-01"}, ("from", "unknown_field")),
        ("2026-10-05", ("", "invalid_body")),
        (None, ("", "invalid_body")),
    ],
)
def test_parse_spending_request(raw: object, expected: object) -> None:
    result = parse_spending_request(raw)
    assert (result if isinstance(result, datetime.date) else code(result)) == expected


def test_spending_numbers_never_use_an_exponent() -> None:
    txn = create.transaction(
        meta={},
        date=datetime.date(2026, 10, 5),
        flag="*",
        payee=None,
        narration="",
        tags=frozenset(),
        links=frozenset({"note", "ik-a"}),
        postings=[
            create.posting("Expenses:Rent", create.amount(Decimal("1E+3"), "TWD")),
            create.posting("Assets:Bank", create.amount(Decimal("-1E+3"), "TWD")),
        ],
    )
    body = spending([txn], [], "Expenses", datetime.date(2026, 10, 5))
    [listed] = body["transactions"]
    assert (listed["key"], listed["expenses"][0]["number"], listed["funding"][0]["number"]) == (
        "a",
        "1000",
        "-1000",
    )
    assert body["month"]["total"] == [{"currency": "TWD", "number": "1000"}]


def test_spending_key_is_the_first_ik_link_by_name() -> None:
    txn = create.transaction(
        meta={},
        date=datetime.date(2026, 10, 5),
        flag="!",
        payee=None,
        narration="",
        tags=frozenset(),
        links=frozenset({"ik-web-123", "ik-z", "ik-a", "a"}),
        postings=[
            create.posting("Expenses:Food", create.amount(Decimal(10), "TWD")),
            create.posting("Assets:Cash", create.amount(Decimal(-10), "TWD")),
        ],
    )
    [listed] = spending([txn], [], "Expenses", datetime.date(2026, 10, 5))["transactions"]
    assert listed["key"] == "a"


def test_parse_approve_request() -> None:
    assert parse_approve_request(
        {"items": [{"id": "a", "key": "k"}, {"id": "b", "key": None}, {"id": "c"}]}
    ) == [ApproveItem("a", "k"), ApproveItem("b", None), ApproveItem("c", None)]
    assert parse_approve_request({"items": []}) == []


@pytest.mark.parametrize(
    ("data", "lineno", "flag_at"),
    [
        (b'2026-10-05 ! "a ! b"\n  Expenses:A  1 TWD\n', 1, 11),
        (b'2026-10-05\t!\t"a"\n', 1, 11),
        (b"2026-10-05 !  ; note\n", 1, 11),
        (b'x\r\n\r\n2026-10-05 ! "a"\r\n', 3, 16),
        (b'x\n2026-10-05 ! "a"', 2, 13),
        (b'\xef\xbb\xbf2026-10-05 ! "a"\n', 1, 14),
    ],
)
def test_flag_offset_finds_the_header_flag(data: bytes, lineno: int, flag_at: int) -> None:
    assert flag_offset(data, lineno) == flag_at
    assert data[flag_at : flag_at + 1] == b"!"


@pytest.mark.parametrize(
    ("data", "lineno"),
    [
        (b'2026-10-05 * "a ! b"\n', 1),
        (b'2026-10-05 !"a"\n', 1),
        (b'  ! "a"\n', 1),
        (b'2026-10-05 ! "a"\n', 2),
        (b'2026-10-05 ! "a"', 3),
    ],
)
def test_flag_offset_refuses_other_lines(data: bytes, lineno: int) -> None:
    assert flag_offset(data, lineno) is None


BROKER = """
option "operating_currency" "TWD"
2026-01-01 open Assets:Broker:Settlement TWD
  name-zh: "券商/交割戶"
2026-01-01 open Assets:Broker:Holdings
2026-01-01 open Assets:Broker:Locked ETFA
2026-01-01 open Assets:Broker:UsCash USD
2026-01-01 open Expenses:Investing:Fees TWD
2026-01-01 open Expenses:Investing:UsFees USD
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


@pytest.fixture(scope="module")
def broker() -> Accounts:
    entries, errors, options = loader.load_string(BROKER)
    assert errors == []
    return Accounts.from_directives(
        [entry for entry in entries if isinstance(entry, Open)],
        [entry for entry in entries if isinstance(entry, Close)],
        options["operating_currency"],
        options["name_expenses"],
    )


def trade(broker: Accounts, **changes: object) -> TradeRequest | Rejection:
    raw = {**BUY, **changes}
    return parse_trade_request({k: v for k, v in raw.items() if v is not None}, broker, TZ, TODAY)


def trade_code(result: TradeRequest | Rejection) -> tuple[str, str]:
    assert isinstance(result, Rejection), result
    return result.field, result.code


def test_trade_derives_the_fee_from_the_total(broker: Accounts) -> None:
    assert trade(broker) == TradeRequest(
        date=datetime.date(2026, 9, 24),
        time=None,
        source="Assets:Broker:Settlement",
        holdings="Assets:Broker:Holdings",
        fees_account="Expenses:Investing:Fees",
        commodity="TWETF1",
        units=Decimal(1000),
        price=Decimal("100.5"),
        fee=Decimal(143),
        currency="TWD",
        narration="",
        payee=None,
        tags=frozenset(),
        meta=(),
        key="t1",
        dry_run=False,
    )


def test_trade_fee_form_gives_the_same_request(broker: Accounts) -> None:
    assert trade(broker, total=None, fee="143") == trade(broker)


def test_trade_entry_balances_and_keeps_the_cost(broker: Accounts) -> None:
    result = trade(broker, narration="buy", payee="Broker", tags=["etf"])
    assert isinstance(result, TradeRequest), result
    assert to_string(build_trade(result), 61, 2) == (
        '2026-09-24 ! "Broker" "buy" #etf ^ik-t1\n'
        "  Assets:Broker:Holdings                               1000 TWETF1 {100.5 TWD, 2026-09-24}\n"
        "  Expenses:Investing:Fees                               143 TWD\n"
        "  Assets:Broker:Settlement                          -100643 TWD\n"
    )
    postings = build_trade(result).postings
    cost = postings[0].units.number * postings[0].cost.number_per
    assert cost + postings[1].units.number + postings[2].units.number == 0


def test_trade_without_a_fee_has_two_postings(broker: Accounts) -> None:
    result = trade(broker, total=None, fee="0", fees_account=None)
    assert isinstance(result, TradeRequest), result
    postings = build_trade(result).postings
    assert [p.account for p in postings] == ["Assets:Broker:Holdings", "Assets:Broker:Settlement"]
    assert postings[1].units.number == -100500


def test_trade_total_equal_to_the_cost_means_no_fee(broker: Accounts) -> None:
    result = trade(broker, total="100500", fees_account=None)
    assert isinstance(result, TradeRequest), result
    assert (result.fee, len(build_trade(result).postings)) == (0, 2)


def test_trade_time_is_written_as_local_metadata(broker: Accounts) -> None:
    result = trade(broker, date=None, time="2026-09-24T01:30:00Z")
    assert isinstance(result, TradeRequest), result
    assert (result.date, result.time) == (datetime.date(2026, 9, 24), "09:30:00")
    assert dict(build_trade(result).meta) == {"time": "09:30:00"}


@pytest.mark.parametrize(
    ("changes", "expected"),
    [
        ({"holdings": None}, ("holdings", "missing")),
        ({"commodity": None}, ("commodity", "missing")),
        ({"units": None}, ("units", "missing")),
        ({"price": None}, ("price", "missing")),
        ({"total": None}, ("total", "total_or_fee")),
        ({"fee": "143"}, ("total", "total_or_fee")),
        ({"fees_account": None}, ("fees_account", "missing")),
        ({"amount": "1"}, ("amount", "unknown_field")),
        ({"units": 1000}, ("units", "invalid_type")),
        ({"commodity": "twetf1"}, ("commodity", "invalid_commodity")),
        ({"commodity": "TWD"}, ("commodity", "invalid_commodity")),
        ({"units": "0"}, ("units", "invalid_units")),
        ({"units": "1000.5"}, ("units", "invalid_units")),
        ({"units": "-5"}, ("units", "invalid_units")),
        ({"units": "1" * 13}, ("units", "invalid_units")),
        ({"price": "0"}, ("price", "invalid_price")),
        ({"price": "29.12345"}, ("price", "invalid_price")),
        ({"price": "1" * 10}, ("price", "invalid_price")),
        ({"price": "1e3"}, ("price", "invalid_price")),
        ({"units": "1", "price": "29.555", "total": "30"}, ("price", "inexact_cost")),
        ({"units": "1", "price": "0.0001", "total": "1"}, ("price", "inexact_cost")),
        ({"total": "100499"}, ("total", "total_below_cost")),
        ({"total": "100643.123"}, ("total", "invalid_amount")),
        ({"total": None, "fee": "-1"}, ("fee", "invalid_amount")),
        ({"total": None, "fee": "1" * 16}, ("fee", "invalid_amount")),
        ({"date": "2026-09-24", "time": "2026-09-24T01:30:00Z"}, ("date", "date_or_time")),
        ({"key": "a b"}, ("key", "invalid_key")),
        ({"currency": "twd"}, ("currency", "invalid_currency")),
        ({"currency": "TWETF1"}, ("commodity", "invalid_commodity")),
        ({"narration": "a\nb"}, ("narration", "invalid_narration")),
        ({"source": "Assets:Broker:Nowhere"}, ("source", "unknown_account")),
        ({"holdings": "Assets:Broker:Nowhere"}, ("holdings", "unknown_account")),
        ({"date": "2025-12-31"}, ("source", "account_not_open")),
        ({"holdings": "Expenses:Investing:Fees"}, ("holdings", "expense_account")),
        ({"fees_account": "Assets:Broker:Locked"}, ("fees_account", "not_expense_account")),
        ({"holdings": "券商/交割戶"}, ("holdings", "same_account")),
        ({"fees_account": "Assets:Broker:Holdings"}, ("fees_account", "not_expense_account")),
        ({"holdings": "Assets:Broker:Locked"}, ("commodity", "currency_not_allowed")),
        ({"source": "Assets:Broker:UsCash"}, ("currency", "currency_not_allowed")),
        ({"fees_account": "Expenses:Investing:UsFees"}, ("currency", "currency_not_allowed")),
    ],
)
def test_trade_rejections(
    broker: Accounts, changes: dict[str, object], expected: tuple[str, str]
) -> None:
    assert trade_code(trade(broker, **changes)) == expected


def test_trade_holdings_may_list_its_commodity(broker: Accounts) -> None:
    result = trade(broker, holdings="Assets:Broker:Locked", commodity="ETFA")
    assert isinstance(result, TradeRequest), result
    assert result.holdings == "Assets:Broker:Locked"


def test_trade_fee_in_another_currency_needs_that_currency(broker: Accounts) -> None:
    result = trade(
        broker,
        source="Assets:Broker:UsCash",
        fees_account="Expenses:Investing:UsFees",
        currency="USD",
        total="100600",
    )
    assert isinstance(result, TradeRequest), result
    assert result.currency == "USD"


def test_trade_unused_fees_account_needs_no_currency_match(broker: Accounts) -> None:
    result = trade(broker, fees_account="Expenses:Investing:UsFees", total="100500")
    assert isinstance(result, TradeRequest), result
    assert result.fee == 0


def test_trade_same_source_and_fees_account_is_rejected(broker: Accounts) -> None:
    assert trade_code(trade(broker, source="Expenses:Investing:Fees")) == (
        "fees_account",
        "same_account",
    )


def test_trade_ambiguous_account_lists_candidates() -> None:
    entries, errors, _ = loader.load_string(
        BROKER + '2026-01-01 open Assets:Broker:Other TWD\n  name-zh: "券商/交割戶"\n'
    )
    assert errors == []
    accounts = Accounts.from_directives(
        [entry for entry in entries if isinstance(entry, Open)], [], ["TWD"], "Expenses"
    )
    assert trade(accounts) == Rejection(
        "source",
        "ambiguous_account",
        "'交割戶' matches more than one account; send one of the candidates.",
        ("Assets:Broker:Other", "Assets:Broker:Settlement"),
    )


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ([], ("", "invalid_body")),
        ({"key": "d1"}, ("id", "missing")),
        ({"id": ""}, ("id", "missing")),
        ({"id": 1}, ("id", "invalid_type")),
        ({"id": "x", "key": "bad key"}, ("key", "invalid_key")),
        ({"id": "x", "link": "ik-d1"}, ("link", "unknown_field")),
    ],
)
def test_update_body_needs_an_id(raw: object, expected: tuple[str, str]) -> None:
    assert code(parse_update_body(raw)) == expected


def test_update_body_names_the_entry() -> None:
    assert parse_update_body({**DINNER, "id": "x"}) == Locator("x", "d1")
    assert parse_update_body({"id": "x", "narration": "晚餐"}) == Locator("x", None)


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("x", ("", "invalid_body")),
        ({}, ("id", "missing")),
        ({"key": "d1"}, ("id", "missing")),
        ({"id": "x", "dry_run": True}, ("dry_run", "unknown_field")),
        ({"id": "x", "key": None}, ("key", "invalid_type")),
    ],
)
def test_delete_rejections(raw: object, expected: tuple[str, str]) -> None:
    assert code(parse_delete_request(raw)) == expected


def test_delete_names_the_entry() -> None:
    assert parse_delete_request({"id": "x"}) == Locator("x", None)
    assert parse_delete_request({"id": "x", "key": "d1"}) == Locator("x", "d1")


def update(accounts: Accounts, **changes: object) -> EntryFields | Rejection:
    raw = {**DINNER, "id": "x", **changes}
    return parse_update_request(
        {k: v for k, v in raw.items() if v is not None}, accounts, TZ, TODAY
    )


def test_update_fields_match_the_add_fields(accounts: Accounts) -> None:
    added = parse(accounts, narration="晚餐", tags=["t"], meta={"note": "n"})
    updated = update(accounts, narration="晚餐", tags=["t"], meta={"note": "n"})
    assert isinstance(added, AddRequest), added
    assert isinstance(updated, EntryFields), updated
    assert to_string(build_entry(updated, frozenset({"ik-d1"})), 61, 2) == to_string(
        build_transaction(added), 61, 2
    )


def test_update_without_a_key_adds_no_link(accounts: Accounts) -> None:
    updated = update(accounts, key=None)
    assert isinstance(updated, EntryFields), updated
    assert build_entry(updated, frozenset()).links == frozenset()


@pytest.mark.parametrize(
    ("changes", "expected"),
    [
        ({"target": "Expenses:Nope"}, ("target", "unknown_account")),
        ({"source": None}, ("source", "missing")),
        ({"amount": "-1"}, ("amount", "invalid_amount")),
        ({"date": "2026-02-30"}, ("date", "invalid_date")),
        ({"targets": [{"account": "錢包", "amount": "1"}], "target": None, "amount": None},
         ("targets[0].account", "not_expense_account")),
        ({"targets": [], "target": None, "amount": None}, ("targets", "missing")),
        ({"source": "悠遊卡"}, ("source", "account_closed")),
    ],
)  # fmt: skip
def test_update_rejects_what_add_rejects(
    accounts: Accounts, changes: dict[str, object], expected: tuple[str, str]
) -> None:
    raw = {**DINNER, **changes}
    added = parse_add_request({k: v for k, v in raw.items() if v is not None}, accounts, TZ, TODAY)
    assert code(added) == expected
    assert code(update(accounts, **changes)) == expected


PENDING_LEDGER = """
2026-01-01 open Assets:Cash TWD
2026-01-01 open Expenses:Food TWD

2026-09-01 ! "one" ^ik-a
  Expenses:Food   10 TWD
  Assets:Cash

2026-09-02 ! "two" ^ik-b
  Expenses:Food   20 TWD
  Assets:Cash

2026-09-03 ! "twin"
  Expenses:Food   30 TWD
  Assets:Cash

2026-09-03 ! "twin"
  Expenses:Food   30 TWD
  Assets:Cash

2026-09-04 ! "dup-1" ^ik-dup
  Expenses:Food   40 TWD
  Assets:Cash

2026-09-04 ! "dup-2" ^ik-dup
  Expenses:Food   40 TWD
  Assets:Cash
"""


@pytest.fixture(scope="module")
def pending() -> dict[str, Transaction]:
    entries, errors, _ = loader.load_string(PENDING_LEDGER)
    assert errors == []
    txns = [entry for entry in entries if isinstance(entry, Transaction)]
    named = {txn.narration: txn for txn in txns}
    named["twin"], named["twin-2"] = txns[2], txns[3]
    return named


def located(pending: dict[str, Transaction], id_: str, key: str | None) -> object:
    result = locate(list(pending_entries(pending)), Locator(id_, key))
    if isinstance(result, Refusal):
        entry = result.entry.narration if result.entry is not None else None
        return result.status, result.rejection.code, entry
    return result.entry.narration, result.stale


def pending_entries(pending: dict[str, Transaction]) -> list[Transaction]:
    return sorted(
        {id(txn): txn for txn in pending.values()}.values(), key=lambda t: t.meta["lineno"]
    )


def test_locate_by_id_and_key(pending: dict[str, Transaction]) -> None:
    one, two = hash_entry(pending["one"]), hash_entry(pending["two"])
    twin = hash_entry(pending["twin"])
    assert located(pending, one, None) == ("one", False)
    assert located(pending, one, "a") == ("one", False)
    assert located(pending, twin, None) == ("twin", False)
    assert located(pending, one, "b") == (409, "key_mismatch", "one")
    assert located(pending, "0" * 32, None) == (409, "stale", None)
    assert located(pending, "0" * 32, "zzz") == (404, "not_found", None)
    # The key names a pending entry, but not the version the caller saw.
    assert located(pending, "0" * 32, "b") == ("two", True)
    assert located(pending, two, "b") == ("two", False)


def test_locate_refuses_a_shared_link(pending: dict[str, Transaction]) -> None:
    dup = hash_entry(pending["dup-1"])
    one = hash_entry(pending["one"])
    assert located(pending, dup, None) == (409, "ambiguous_key", "dup-1")
    assert located(pending, dup, "dup") == (409, "ambiguous_key", "dup-1")
    # A matching id never skips the shared link check.
    assert located(pending, one, "dup") == (409, "ambiguous_key", "one")
    assert located(pending, "0" * 32, "dup") == (409, "ambiguous_key", None)


def test_identical_pending_ignores_position(pending: dict[str, Transaction]) -> None:
    entries = pending_entries(pending)
    assert identical_pending(entries, pending["twin"]) == 2
    assert identical_pending(entries, pending["one"]) == 1
    approved = pending["twin-2"]._replace(flag="*")
    assert identical_pending([pending["twin"], approved], pending["twin"]) == 1


def test_located_is_a_value() -> None:
    entries, _, _ = loader.load_string(PENDING_LEDGER)
    txn = next(entry for entry in entries if isinstance(entry, Transaction))
    assert Located(txn, False) == Located(txn, False)


@pytest.mark.parametrize(
    ("raw", "expected"),
    [(None, ("", "invalid_body")), ([], ("", "invalid_body")), ({"x": 1}, ("x", "unknown_field"))],
)
def test_accounts_request_is_an_empty_object(raw: object, expected: tuple[str, str]) -> None:
    assert code(parse_accounts_request(raw)) == expected


def test_accounts_request_accepts_an_empty_object() -> None:
    assert parse_accounts_request({}) is None


ACCOUNTS_LEDGER = """
2026-01-01 open Assets:Cash TWD,USD
  name-zh: "錢包"
2026-01-01 open Expenses:Food
  name-zh: ""
2026-01-01 open Expenses:Gone TWD
2026-01-01 open Expenses:Today TWD
2026-01-01 open Expenses:Later TWD
2026-12-01 open Expenses:Future TWD
  name-zh: "未來"
2026-05-01 open Assets:Cash EUR
  name-zh: "第二次開戶"
2026-09-29 close Expenses:Gone
2026-09-30 close Expenses:Today
2027-01-01 close Expenses:Later
"""


def test_open_accounts() -> None:
    entries, _, _ = loader.load_string(ACCOUNTS_LEDGER)
    opens = [entry for entry in entries if isinstance(entry, Open)]
    closes = [entry for entry in entries if isinstance(entry, Close)]
    assert open_accounts(opens, closes, TODAY) == [
        {
            "account": "Assets:Cash",
            "name_zh": "錢包",
            "open_date": "2026-01-01",
            "currencies": ["TWD", "USD"],
        },
        {"account": "Expenses:Food", "name_zh": None, "open_date": "2026-01-01", "currencies": []},
        {
            "account": "Expenses:Future",
            "name_zh": "未來",
            "open_date": "2026-12-01",
            "currencies": ["TWD"],
        },
        {
            "account": "Expenses:Later",
            "name_zh": None,
            "open_date": "2026-01-01",
            "currencies": ["TWD"],
        },
        {
            "account": "Expenses:Today",
            "name_zh": None,
            "open_date": "2026-01-01",
            "currencies": ["TWD"],
        },
    ]


ENTRY_FILE = (
    "2026-09-01 * \"before\"\n"
    "  Expenses:Food   1 TWD\n"
    "  Assets:Cash\n"
    "\n"
    "2026-09-02 ! \"target\"\n"
    "  ; an indented comment belongs to the entry\n"
    "  Expenses:Food   2 TWD\n"
    "  Assets:Cash\n"
    "\n"
    "\n"
    "; an unindented comment after two blank lines\n"
    "2026-09-03 * \"after\"\n"
    "  Expenses:Food   3 TWD\n"
    "  Assets:Cash\n"
)  # fmt: skip
NEW_TEXT = '2026-09-02 ! "new"\n  Expenses:Food   5 TWD\n  Assets:Cash\n'


@pytest.mark.parametrize("newline", ["\n", "\r\n"])
def test_replace_entry_lines_keeps_the_layout(newline: str) -> None:
    data = ENTRY_FILE.replace("\n", newline).encode()
    expected = (
        ENTRY_FILE.replace(
            '2026-09-02 ! "target"\n  ; an indented comment belongs to the entry\n'
            "  Expenses:Food   2 TWD\n  Assets:Cash\n",
            NEW_TEXT,
        )
        .replace("\n", newline)
        .encode()
    )
    assert replace_entry_lines(data, 5, NEW_TEXT) == expected


@pytest.mark.parametrize("newline", ["\n", "\r\n"])
def test_delete_entry_lines_takes_one_blank_line(newline: str) -> None:
    data = ENTRY_FILE.replace("\n", newline).encode()
    expected = (
        ENTRY_FILE.replace(
            '2026-09-02 ! "target"\n  ; an indented comment belongs to the entry\n'
            "  Expenses:Food   2 TWD\n  Assets:Cash\n\n",
            "",
        )
        .replace("\n", newline)
        .encode()
    )
    assert delete_entry_lines(data, 5) == expected


def test_entry_lines_at_the_end_without_a_final_newline() -> None:
    data = b'2026-09-01 * "a"\n  Expenses:Food   1 TWD\n  Assets:Cash\n\n2026-09-02 ! "b"\n  X  1 TWD\n  Y'
    assert (
        delete_entry_lines(data, 5)
        == b'2026-09-01 * "a"\n  Expenses:Food   1 TWD\n  Assets:Cash\n\n'
    )
    assert replace_entry_lines(data, 5, '2026-09-02 ! "c"\n  Z\n') == (
        b'2026-09-01 * "a"\n  Expenses:Food   1 TWD\n  Assets:Cash\n\n2026-09-02 ! "c"\n  Z'
    )


def test_entry_lines_past_the_end() -> None:
    assert delete_entry_lines(b"a\n", 3) is None
    assert replace_entry_lines(b"a\n", 3, "b\n") is None
    assert delete_entry_lines(b"\xff\n", 1) is None
