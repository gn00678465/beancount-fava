from __future__ import annotations

import datetime
import errno
import json
import logging
import os
import re
import threading
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any
from zoneinfo import ZoneInfo

from beancount.core.data import Close, Directive, Open, Transaction, entry_sortkey
from beancount.loader import LoadError
from beancount.parser import booking, parser
from fava.beans.funcs import hash_entry
from fava.beans.load import load_uncached
from fava.core.file import find_insert_position
from fava.ext import FavaExtensionBase, extension_endpoint
from flask import Response, jsonify, request

from beancount_agent_api import mcp
from beancount_agent_api.core import (
    STALE,
    Accounts,
    AddRequest,
    ApproveItem,
    Located,
    Locator,
    Refusal,
    Rejection,
    TradeRequest,
    build_entry,
    build_trade,
    build_transaction,
    delete_entry_lines,
    flag_offset,
    identical_pending,
    ik_keys,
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

if TYPE_CHECKING:
    from fava.core import FavaLedger

log = logging.getLogger(__name__)

TZ = ZoneInfo("Asia/Taipei")
LOCK_TIMEOUT = 10
LOAD_ATTEMPTS = 3
# beancount's loader reports a missing main file or include as an error and loads the rest.
MISSING_FILE_RE = re.compile(r'File (glob )?".*" (does not exist|does not match any files)')

# Lists the update and delete writes whose outcome is unknown; see _write_entry_file.
STATE_FILE = ".agent-api-write-unknown.json"
STATE_FILE_ENV = "AGENT_API_WRITE_STATE_FILE"

# fava's FileModule lock covers only the file write. The link lookup and the insert must share
# one critical section, or two requests with the same key both miss the link and both write.
_write_lock = threading.Lock()


class AgentApi(FavaExtensionBase):
    def __init__(self, ledger: FavaLedger, config: str | None = None) -> None:
        super().__init__(ledger, config)
        # Any request thread can claim the reload that makes a write visible. Until that
        # thread finishes loading, the ledger lacks the new link, so a retry must also find
        # the entries this process wrote here, and must not find what it replaced.
        self._written: dict[str, Transaction | _Replaced] = {}
        # Writes of unknown outcome that the state file failed to keep. Only this process
        # still refuses writes to their files and keys, and a restart forgets them.
        self._lost: list[dict[str, Any]] = []

    @extension_endpoint("transactions", ["POST"])
    def transactions(self) -> Response:
        return self.add(request.get_json(silent=True))

    @extension_endpoint("trades", ["POST"])
    def trades(self) -> Response:
        return self.add_trade(request.get_json(silent=True))

    @extension_endpoint("spending", ["POST"])
    def spending_endpoint(self) -> Response:
        # fava reloads the ledger before every request outside its json_api blueprint, so this
        # read sees writes from fava, this API, and editors without calling ledger.changed().
        date = parse_spending_request(request.get_json(silent=True))
        if isinstance(date, Rejection):
            return _error(date, 422)
        ledger = self.ledger
        # Not fava's query shell: it keeps one connection per ledger, and a filtered query in
        # another request swaps the entries under this one.
        body = spending(
            ledger.all_entries_by_type.Transaction,
            ledger.all_entries_by_type.Open,
            ledger.options["name_expenses"],
            date,
        )
        return _json({**body, "ledger_errors": len(ledger.errors)}, 200)

    @extension_endpoint("approve", ["POST"])
    def approve_endpoint(self) -> Response:
        items = parse_approve_request(request.get_json(silent=True))
        if isinstance(items, Rejection):
            return _error(items, 422)
        if not _write_lock.acquire(timeout=LOCK_TIMEOUT):
            busy = Rejection("", "busy", "Another write is still running; retry the request.")
            return _error(busy, 503)
        try:
            return self._approve(items)
        finally:
            _write_lock.release()

    def _approve(self, items: list[ApproveItem]) -> Response:
        ledger = self.ledger
        loaded = self._snapshot("no item was processed")
        if isinstance(loaded, Response):
            return loaded
        entries, files = loaded
        # The id hashes the whole entry, metadata and position included, so only the version
        # the user saw matches. Approvals in this request replace their entries here, so a
        # repeated id or key then sees the approved entry.
        current = {hash_entry(e): e for e in entries if isinstance(e, Transaction)}
        results = []
        approved_at: dict[int, tuple[str, int]] = {}
        for item in items:
            result: dict[str, object] = {"id": item.id, "key": item.key}
            entry = current.get(item.id)
            if entry is None and item.key is not None:
                link = f"ik-{item.key}"
                entry = next((txn for txn in current.values() if link in txn.links), None)
                if entry is None:
                    result["result"] = "not_found"
                elif entry.flag == "!":
                    # The key names a pending entry, but not the version the user saw.
                    result["result"] = "stale"
                    entry = None
            if entry is None:
                result.setdefault("result", "stale")
            elif entry.flag == "*":
                result["result"] = "already"
            elif entry.flag != "!":
                result["result"] = "not_pending"
            else:
                outcome, message = self._write_flag(entry, files)
                if outcome == "approved":
                    approved = entry._replace(flag="*")
                    del current[item.id]
                    current[hash_entry(approved)] = approved
                    result.update(result="approved", new_id=None)
                    approved_at[len(results)] = (entry.meta["filename"], entry.meta["lineno"])
                else:
                    result["result"] = outcome
                    if message is not None:
                        result["message"] = message
            results.append(result)
        if approved_at:
            new_ids = self._ids_at(files, set(approved_at.values()))
            for index, place in approved_at.items():
                results[index]["new_id"] = new_ids.get(place)
        reload_error = None
        if any(result["result"] in ("approved", "error") for result in results):
            reload_error = self._reload()
        ledger_errors = None if reload_error else len(ledger.errors)
        body = {"results": results, "ledger_errors": ledger_errors, "reload_error": reload_error}
        return _json(body, 200)

    def _reload(self) -> str | None:
        try:
            self.ledger.changed()
        except OSError as error:
            # fava's watcher may have marked the change as seen before the load failed.
            return (
                f"fava could not reload the ledger ({error}); fava may show the ledger "
                "from before this request until a ledger file changes again or fava "
                "restarts."
            )
        return None

    def _snapshot(self, nothing_done: str) -> tuple[list[Directive], dict[str, bytes]] | Response:
        try:
            loaded = self._load_files()
        except OSError as error:
            unreadable = Rejection(
                "",
                "ledger_unreadable",
                f"A ledger file could not be read ({error}); {nothing_done}.",
            )
            return _error(unreadable, 503)
        if loaded is None:
            busy = Rejection("", "busy", "The ledger files kept changing; retry the request.")
            return _error(busy, 503)
        return loaded

    def _ids_at(
        self, written: dict[str, bytes], places: set[tuple[str, int]]
    ) -> dict[tuple[str, int], str]:
        """The id of the entry at each place, from a load of the files as this request wrote them.

        A plugin can derive data from the entry, so the id comes from a real load, not from
        the entry this request built. A place is left out when its file no longer holds
        what this request wrote, or when it does not hold exactly one transaction.
        """
        try:
            loaded = self._load_files()
        except OSError:
            return {}
        if loaded is None:
            return {}
        entries, files = loaded
        same = {path for path, data in files.items() if written.get(path) == data}
        found: dict[tuple[str, int], list[Transaction]] = {}
        for entry in entries:
            if isinstance(entry, Transaction):
                place = (entry.meta["filename"], entry.meta["lineno"])
                if place in places and place[0] in same:
                    found.setdefault(place, []).append(entry)
        return {place: hash_entry(txns[0]) for place, txns in found.items() if len(txns) == 1}

    def _load_files(self) -> tuple[list[Directive], dict[str, bytes]] | None:
        """Load the ledger from its files, with the bytes that load parsed.

        fava's own ledger can lag the files while another request reloads it, so approve
        loads by itself. Equal bytes alone do not tie the entries to them: a file can change
        and change back during the load. Any write moves the file's ctime, so an unchanged
        inode, size, mtime, and ctime as well rule that out, as far as the file system's
        timestamps resolve two writes.

        Raises OSError when a file cannot be read, or when the ledger still declares a file
        that does not exist. A file whose include was removed is simply no longer loaded.
        """
        paths = list(self.ledger.options["include"])
        for _ in range(LOAD_ATTEMPTS):
            before = _read_files(paths)
            entries, errors, options = load_uncached(
                self.ledger.beancount_file_path, is_encrypted=False
            )
            missing = [
                error.message
                for error in errors
                if isinstance(error, LoadError) and MISSING_FILE_RE.fullmatch(error.message)
            ]
            if missing:
                # The loaded entries lack a whole file, so no id or key lookup can be trusted.
                raise FileNotFoundError(errno.ENOENT, "; ".join(missing))
            paths = list(options["include"])
            after = _read_files(paths)
            if before is not None and before == after:
                return entries, {path: data for path, (data, _) in after.items()}
        return None

    def _write_flag(self, entry: Transaction, files: dict[str, bytes]) -> tuple[str, str | None]:
        """Change the entry's `!` to `*` in place, and nothing else in its file.

        Returns the item's result and, for "error", a message. An editor that saves between
        the last check and the write is not locked out; reading the file back catches it.
        """
        path, lineno = entry.meta["filename"], entry.meta["lineno"]
        data = files[path]
        offset = flag_offset(data, lineno)
        if offset is None:
            return "stale", None
        approved = data[:offset] + b"*" + data[offset + 1 :]
        where = f"{path} at byte {offset}"
        unknown = "the entry may or may not be approved; reload and check it in fava"
        # fava writes whole files under this lock; holding it keeps a fava edit from writing
        # back a copy read before this change.
        with self.ledger.file._lock:
            try:
                with open(path, "r+b") as file:
                    if file.read() != data:
                        return "stale", None
                    file.seek(offset)
                    file.write(b"*")
            except FileNotFoundError:
                return "stale", None
            except OSError as error:
                _notify(self.ledger, path)
                return "error", f"Writing * to {where} failed ({error}); {unknown}."
            _notify(self.ledger, path)
            try:
                with open(path, "rb") as file:
                    written = file.read()
            except OSError as error:
                return "error", f"Reading {where} back failed ({error}); {unknown}."
        if written != approved:
            return "error", (
                f"{where} did not read back as approved: another program wrote the file while "
                "the flag was written. That byte may now be a stray * in the other program's "
                "text, and it is not restored; check the file in fava."
            )
        files[path] = approved
        return "approved", None

    @extension_endpoint("update", ["POST"])
    def update_endpoint(self) -> Response:
        raw = request.get_json(silent=True)
        locator = parse_update_body(raw)
        if isinstance(locator, Rejection):
            return _error(locator, 422)
        assert isinstance(raw, dict)
        return self._locked(lambda: self._update(raw, locator))

    @extension_endpoint("delete", ["POST"])
    def delete_endpoint(self) -> Response:
        locator = parse_delete_request(request.get_json(silent=True))
        if isinstance(locator, Rejection):
            return _error(locator, 422)
        return self._locked(lambda: self._delete(locator))

    @extension_endpoint("accounts", ["POST"])
    def accounts_endpoint(self) -> Response:
        # Like spending, this reads the ledger that fava reloads before every request.
        rejection = parse_accounts_request(request.get_json(silent=True))
        if rejection is not None:
            return _error(rejection, 422)
        ledger = self.ledger
        accounts = open_accounts(
            ledger.all_entries_by_type.Open, ledger.all_entries_by_type.Close, _today()
        )
        return _json({"accounts": accounts, "ledger_errors": len(ledger.errors)}, 200)

    def _locked(self, work: Callable[[], Response]) -> Response:
        if not _write_lock.acquire(timeout=LOCK_TIMEOUT):
            busy = Rejection("", "busy", "Another write is still running; retry the request.")
            return _error(busy, 503)
        try:
            return work()
        finally:
            _write_lock.release()

    def _update(self, raw: dict[str, Any], locator: Locator) -> Response:
        if (blocked := self._unknown({locator.key}, set(), {locator.id})) is not None:
            return blocked
        loaded = self._snapshot("nothing was changed")
        if isinstance(loaded, Response):
            return loaded
        entries, files = loaded
        accounts = Accounts.from_directives(
            [entry for entry in entries if isinstance(entry, Open)],
            [entry for entry in entries if isinstance(entry, Close)],
            self.ledger.options["operating_currency"],
            self.ledger.options["name_expenses"],
        )
        fields = parse_update_request(raw, accounts, TZ, _today())
        if isinstance(fields, Rejection):
            return _error(fields, 422)
        found = self._target(entries, files, locator, "update")
        if isinstance(found, Response):
            return found
        target = found.entry
        if any(posting.cost is not None for posting in target.postings):
            trade = Rejection(
                "id",
                "not_updatable",
                "update does not change a trade. Remove it with delete, then record it again "
                "with trades; these are two steps, and the delete stays done if trades fails.",
            )
            return self._refuse(Refusal(409, trade, target))
        new = build_entry(fields, target.links)
        previous, text = self._render(target), self._render(new)
        id_ = hash_entry(target)
        body: dict[str, object] = {
            "previous_id": id_,
            "id": id_,
            "key": _first_key(target),
            "previous": previous,
            "entry": text,
        }
        dry_run = raw.get("dry_run", False)
        # A retry of an update that already landed finds the entry by key, with the new text.
        if text == previous or (dry_run and not found.stale):
            unchanged = {"updated": False, **body, **({"dry_run": True} if dry_run else {})}
            return self._done(unchanged, reload_error=None)
        if found.stale:
            return self._refuse(Refusal(409, STALE, target))
        path, lineno = target.meta["filename"], target.meta["lineno"]
        written = replace_entry_lines(files[path], lineno, text)
        if written is None:
            return self._refuse(Refusal(409, STALE, target))
        if (failed := self._write_entry_file("update", target, files, written)) is not None:
            return failed
        self._record(target, new)
        body["id"] = self._ids_at({path: written}, {(path, lineno)}).get((path, lineno))
        return self._done({"updated": True, **body}, reload_error=self._reload())

    def _delete(self, locator: Locator) -> Response:
        if (blocked := self._unknown({locator.key}, set(), {locator.id})) is not None:
            return blocked
        loaded = self._snapshot("nothing was changed")
        if isinstance(loaded, Response):
            return loaded
        entries, files = loaded
        found = self._target(entries, files, locator, "delete")
        if isinstance(found, Response):
            return found
        target = found.entry
        if found.stale:
            return self._refuse(Refusal(409, STALE, target))
        written = delete_entry_lines(files[target.meta["filename"]], target.meta["lineno"])
        if written is None:
            return self._refuse(Refusal(409, STALE, target))
        if (failed := self._write_entry_file("delete", target, files, written)) is not None:
            return failed
        self._record(target, None)
        body = {
            "deleted": True,
            "id": hash_entry(target),
            "key": _first_key(target),
            "entry": self._render(target),
        }
        return self._done(body, reload_error=self._reload())

    def _done(self, body: dict[str, object], reload_error: str | None) -> Response:
        ledger_errors = None if reload_error else len(self.ledger.errors)
        return _json({**body, "ledger_errors": ledger_errors, "reload_error": reload_error}, 200)

    def _target(
        self, entries: list[Directive], files: dict[str, bytes], locator: Locator, op: str
    ) -> Located | Response:
        """The pending entry the locator names, if this request may change its file text."""
        transactions = [entry for entry in entries if isinstance(entry, Transaction)]
        found = locate(transactions, locator)
        if isinstance(found, Refusal):
            return self._refuse(found)
        target = found.entry
        blocked = self._unknown(set(ik_keys(target)), {target.meta["filename"]}, set())
        if blocked is not None:
            return blocked
        if target.flag == "*":
            approved = Rejection(
                "id",
                "approved",
                "The user approved this entry; only the user changes or deletes it, in fava.",
            )
            return self._refuse(Refusal(409, approved, target))
        if target.flag != "!":
            other = Rejection("id", "not_pending", f"The entry's flag is {target.flag}, not !.")
            return self._refuse(Refusal(409, other, target))
        if not self._is_file_text(target, transactions, files):
            generated = Rejection(
                "id",
                "not_editable",
                "A plugin made or changed this entry, so its file text is not what the ledger "
                "shows; ask the user to change it in fava.",
            )
            return self._refuse(Refusal(409, generated, target))
        # Without a link, the id hashes the entry's line, and deleting one of two identical
        # entries moves the other onto that line, where a retry would delete it too.
        if op == "delete" and not ik_keys(target) and identical_pending(transactions, target) > 1:
            twins = Rejection(
                "id",
                "ambiguous_entry",
                "The ledger has more than one identical pending entry without a key; ask the "
                "user to delete it in fava.",
            )
            return self._refuse(Refusal(409, twins, target))
        return found

    def _is_file_text(
        self, target: Transaction, transactions: list[Transaction], files: dict[str, bytes]
    ) -> bool:
        """Whether the target is exactly the transaction its file has at its place.

        The check loads the same bytes without plugins, keeping beancount's own booking, so
        an amount beancount fills in or a booked cost still matches, but a plugin's copy or
        change does not.
        """
        place = (target.meta["filename"], target.meta["lineno"])
        if place[0] not in files:
            return False
        if sum(1 for txn in transactions if _place(txn) == place) != 1:
            return False
        plain = [txn for txn in self._without_plugins(files) if _place(txn) == place]
        return plain == [target]

    def _without_plugins(self, files: dict[str, bytes]) -> list[Transaction]:
        main = os.path.normpath(self.ledger.beancount_file_path)
        entries: list[Directive] = []
        options = None
        for path, data in files.items():
            try:
                text = data.decode()
            except UnicodeDecodeError:
                return []
            parsed, _, file_options = parser.parse_string(text, report_filename=path)
            entries.extend(parsed)
            if path == main:
                options = file_options
        if options is None:
            return []
        entries.sort(key=entry_sortkey)
        booked, _ = booking.book(entries, options)
        return [entry for entry in booked if isinstance(entry, Transaction)]

    def _write_entry_file(
        self, op: str, target: Transaction, files: dict[str, bytes], written: bytes
    ) -> Response | None:
        """Replace the target's file with `written`, or return why it was not done.

        The state file records the write before the ledger file changes and loses the record
        only after the file reads back as written. A crash or failure in between leaves the
        record, and every later write to that file or key is refused until the owner checks
        the ledger and deletes the record: no reload or restart can tell how far it got.
        A record the state file fails to keep blocks those writes only until a restart.
        """
        path, lineno = target.meta["filename"], target.meta["lineno"]
        data = files[path]
        if flag_offset(data, lineno) is None:
            return self._refuse(Refusal(409, STALE, target))
        state = self._state_path()
        intent = {
            "op": op,
            "key": _first_key(target),
            "target_file": path,
            "id": hash_entry(target),
            "at": datetime.datetime.now(TZ).isoformat(timespec="seconds"),
        }
        # fava writes whole files under this lock; holding it keeps a fava edit from writing
        # back a copy read before this change. Editors outside fava do not take it, so an
        # editor that saves after the last check below can still lose its save or this one.
        with self.ledger.file._lock:
            try:
                now = self._load_files()
            except OSError as error:
                unreadable = Rejection(
                    "",
                    "ledger_unreadable",
                    f"A ledger file could not be read ({error}); nothing was changed.",
                )
                return _error(unreadable, 503)
            if now is None or now[1] != files or target not in now[0]:
                return self._refuse(Refusal(409, STALE, target))
            try:
                _add_pending(state, intent)
            except (OSError, ValueError) as error:
                failed = (
                    f"Recording the write in {state} failed ({error}); the ledger is unchanged."
                )
                if _lists(state, intent):
                    failed += (
                        f" {state} may still list this write; until the owner deletes that "
                        f"item, no write to {path} or this key runs."
                    )
                return _error(Rejection("", "write_error", failed), 500)

            def unknown(what: str) -> Response:
                return self._unknown_write(state, intent, path, op, what)

            try:
                replaced = _replace_file(path, data, written)
            except OSError as error:
                _notify(self.ledger, path)
                return unknown(f"Writing {path} failed ({error})")
            if not replaced:
                try:
                    _remove_pending(state, intent)
                except (OSError, ValueError) as error:
                    return unknown(f"Clearing {state} failed ({error})")
                return self._refuse(Refusal(409, STALE, target))
            _notify(self.ledger, path)
            try:
                back = Path(path).read_bytes()
            except OSError as error:
                return unknown(f"Reading {path} back failed ({error})")
            if back != written:
                return unknown(f"Another program wrote {path} while this write ran")
            try:
                _remove_pending(state, intent)
            except (OSError, ValueError) as error:
                return unknown(f"{path} was written, but clearing {state} failed ({error})")
        return None

    def _unknown_write(
        self, state: Path, intent: dict[str, Any], path: str, op: str, what: str
    ) -> Response:
        """A 500 for a write of unknown outcome; it says the record is kept only if it is."""
        if _lists(state, intent):
            record = (
                f"{state} keeps a record of this write, and no write to {path} or this key "
                "runs until the owner checks the file in fava, fixes it, and deletes that record."
            )
        else:
            self._lost.append(intent)
            log.error("%s does not list a write of unknown outcome: %s", state, intent)
            record = (
                f"Keeping a record of this write in {state} also failed. No write to {path} or "
                "this key runs until fava restarts, and none is refused after that, so the "
                "owner must check the file in fava and fix it first."
            )
        message = f"{what}; the entry may or may not be {op}d. {record} Do not retry."
        return _error(Rejection("", "write_error", message), 500)

    def _record(self, target: Transaction, new: Transaction | None) -> None:
        replaced = _Replaced(hash_entry(target), new)
        for key in ik_keys(target):
            self._written[f"ik-{key}"] = replaced

    def _state_path(self) -> Path:
        override = os.environ.get(STATE_FILE_ENV)
        if override:
            return Path(override)
        return Path(self.ledger.beancount_file_path).parent / STATE_FILE

    def _unknown(self, keys: set[str | None], files: set[str], ids: set[str]) -> Response | None:
        """A refusal when the state file lists an unfinished write to a key, file, or id."""
        state = self._state_path()
        lost = _matching(self._lost, keys, files, ids)
        if lost:
            unrecorded = Rejection(
                "",
                "write_state_unknown",
                f"An earlier write may have left a ledger file partly changed, and {state} "
                "failed to record it. Ask the owner to check the ledger in fava, fix it, and "
                "restart fava. Until then this file and key take no writes.",
            )
            return _error(unrecorded, 409, pending=lost)
        try:
            items = _read_pending(state)
        except (OSError, ValueError) as error:
            unreadable = Rejection(
                "",
                "write_state_unknown",
                f"{state} cannot be read ({error}). It lists writes whose outcome is unknown; "
                "ask the owner to check the ledger in fava, fix it, and delete that file.",
            )
            return _error(unreadable, 409)
        hits = _matching(items, keys, files, ids)
        if not hits:
            return None
        unknown = Rejection(
            "",
            "write_state_unknown",
            f"An earlier write may have left a ledger file partly changed; {state} lists it. "
            "Ask the owner to check the ledger in fava, fix it, and delete that file or the "
            "item in it. Until then this file and key take no writes.",
        )
        return _error(unknown, 409, pending=hits)

    def _refuse(self, refusal: Refusal) -> Response:
        if refusal.entry is None:
            return _error(refusal.rejection, refusal.status)
        target = refusal.entry
        return _error(
            refusal.rejection, refusal.status, id=hash_entry(target), entry=self._render(target)
        )

    @extension_endpoint("mcp", ["GET", "POST", "PUT", "DELETE"])
    def mcp_endpoint(self) -> Response:
        return mcp.handle(self)

    def add(self, raw: object) -> Response:
        return self._locked_write(raw, parse_add_request, build_transaction)

    def add_trade(self, raw: object) -> Response:
        return self._locked_write(raw, parse_trade_request, build_trade)

    def _locked_write(
        self,
        raw: object,
        parse: Callable[
            [object, Accounts, datetime.tzinfo, datetime.date],
            AddRequest | TradeRequest | Rejection,
        ],
        build: Callable[[Any], Transaction],
    ) -> Response:
        if not _write_lock.acquire(timeout=LOCK_TIMEOUT):
            busy = Rejection("", "busy", "Another write is still running; retry with the same key.")
            return _error(busy, 503)
        try:
            return self._write(raw, parse, build)
        finally:
            _write_lock.release()

    def _write(
        self,
        raw: object,
        parse: Callable[
            [object, Accounts, datetime.tzinfo, datetime.date],
            AddRequest | TradeRequest | Rejection,
        ],
        build: Callable[[Any], Transaction],
    ) -> Response:
        ledger = self.ledger
        ledger.changed()
        accounts = Accounts.from_directives(
            ledger.all_entries_by_type.Open,
            ledger.all_entries_by_type.Close,
            ledger.options["operating_currency"],
            ledger.options["name_expenses"],
        )
        req = parse(raw, accounts, TZ, _today())
        if isinstance(req, Rejection):
            return _error(req, 422)
        txn = build(req)
        text = self._render(txn)
        path, _ = find_insert_position(
            txn,
            ledger.fava_options.insert_entry,
            ledger.fava_options.default_file or ledger.beancount_file_path,
        )
        if (blocked := self._unknown({req.key}, {os.path.normpath(path)}, set())) is not None:
            return blocked
        existing = self._existing(req.link)
        if existing is not None:
            # Approving the entry in fava changes only its flag; a retry still matches it.
            if self._render(existing._replace(flag=txn.flag)) != text:
                conflict = Rejection(
                    "key", "key_conflict", f"{req.link} already marks a different transaction."
                )
                return _error(conflict, 409, entry=self._render(existing))
            return _json({"created": False, "link": req.link, "entry": self._render(existing)}, 200)
        if req.dry_run:
            return _json({"created": False, "dry_run": True, "link": req.link, "entry": text}, 200)
        before = len(ledger.errors)
        ledger.file.insert_entries([txn])
        self._written[req.link] = txn
        ledger.changed()
        errors = {"before": before, "after": len(ledger.errors)}
        return _json({"created": True, "link": req.link, "entry": text, "errors": errors}, 201)

    def _existing(self, link: str) -> Transaction | None:
        txns = self.ledger.all_entries_by_type.Transaction
        loaded = next((txn for txn in txns if link in txn.links), None)
        written = self._written.get(link)
        if isinstance(written, _Replaced):
            # Until fava reloads, its ledger still has the version update or delete replaced.
            if loaded is None or hash_entry(loaded) == written.previous_id:
                return written.entry
            return loaded
        return loaded if loaded is not None else written

    def _render(self, entry: Directive) -> str:
        # fava.beans.str imports fava.core, which imports fava.beans.str back; importing it at
        # module load, before anything has imported fava.core, raises a circular ImportError.
        from fava.beans.str import to_string

        options = self.ledger.fava_options
        return to_string(entry, options.currency_column, options.indent)


@dataclass(frozen=True)
class _Replaced:
    """What this process wrote over an entry: its new version, or None for a delete."""

    previous_id: str
    entry: Transaction | None


def _today() -> datetime.date:
    return datetime.datetime.now(TZ).date()


def _first_key(entry: Transaction) -> str | None:
    keys = ik_keys(entry)
    return keys[0] if keys else None


def _place(entry: Directive) -> tuple[object, object]:
    return entry.meta.get("filename"), entry.meta.get("lineno")


def _matching(
    items: list[dict[str, Any]], keys: set[str | None], files: set[str], ids: set[str]
) -> list[dict[str, Any]]:
    return [
        item
        for item in items
        if (item.get("key") is not None and item.get("key") in keys)
        or item.get("target_file") in files
        or item.get("id") in ids
    ]


def _replace_file(path: str, old: bytes, new: bytes) -> bool:
    """Write new over the file if it still holds old; False when it does not."""
    try:
        with open(path, "r+b") as file:
            if file.read() != old:
                return False
            file.seek(0)
            file.write(new)
            file.truncate()
            file.flush()
            os.fsync(file.fileno())
    except FileNotFoundError:
        return False
    return True


def _read_pending(path: Path) -> list[dict[str, Any]]:
    try:
        data = json.loads(path.read_bytes())
    except FileNotFoundError:
        return []
    items = data.get("pending") if isinstance(data, dict) else None
    if not isinstance(items, list) or not all(isinstance(item, dict) for item in items):
        raise ValueError(f'{path} does not hold {{"pending": [...]}}')
    return items


def _lists(path: Path, item: dict[str, Any]) -> bool:
    try:
        return item in _read_pending(path)
    except (OSError, ValueError):
        return False


def _add_pending(path: Path, item: dict[str, Any]) -> None:
    _change_pending(path, _read_pending(path), item, add=True)


def _remove_pending(path: Path, item: dict[str, Any]) -> None:
    _change_pending(path, _read_pending(path), item, add=False)


def _change_pending(
    path: Path, items: list[dict[str, Any]], item: dict[str, Any], *, add: bool
) -> None:
    """Add or remove one item durably; on failure, put the old items back and raise.

    The unlink or rename can succeed before the directory fsync fails. Left as is, the file
    would lose a write of unknown outcome or keep one that never started. The put-back skips
    the directory fsync that just failed; callers check the file to learn what it holds.
    """
    if add:
        changed = [*items, item]
    else:
        changed = list(items)
        changed.remove(item)
    try:
        _save_pending(path, changed)
    except OSError:
        try:
            if items:
                _write_pending(path, items)
            else:
                path.unlink(missing_ok=True)
        except OSError as error:
            log.error("cannot put back %s: %s", path, error)
        raise


def _save_pending(path: Path, items: Sequence[dict[str, Any]]) -> None:
    """Replace the state file atomically and durably; no items removes it."""
    if items:
        _write_pending(path, items)
    else:
        path.unlink(missing_ok=True)
    _fsync_dir(path.parent)


def _write_pending(path: Path, items: Sequence[dict[str, Any]]) -> None:
    temporary = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    try:
        with temporary.open("wb") as file:
            file.write(json.dumps({"pending": list(items)}, ensure_ascii=False, indent=2).encode())
            file.flush()
            os.fsync(file.fileno())
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def _fsync_dir(path: Path) -> None:
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _notify(ledger: FavaLedger, path: str) -> None:
    # fava's watcher also finds the write by itself; the notice only records it at once.
    try:
        ledger.watcher.notify(Path(path))
    except OSError as error:
        log.warning("cannot notify fava's watcher of %s: %s", path, error)


def _read_files(paths: list[str]) -> dict[str, tuple[bytes, tuple[int, ...]]] | None:
    """Each file's bytes and the stat fields that change on any write to it."""
    files = {}
    try:
        for path in paths:
            with Path(path).open("rb") as file:
                stat = os.fstat(file.fileno())
                stamp = (stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns)
                files[path] = (file.read(), stamp)
    except FileNotFoundError:
        return None
    return files


def _error(rejection: Rejection, status: int, **extra: object) -> Response:
    error = {
        "field": rejection.field,
        "code": rejection.code,
        "message": rejection.message,
        "candidates": list(rejection.candidates),
    }
    return _json({"error": error, **extra}, status)


def _json(body: dict[str, object], status: int) -> Response:
    response = jsonify(body)
    response.status_code = status
    return response
