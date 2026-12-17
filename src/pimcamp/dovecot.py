"""Opt-in Dovecot X-GUID identity through Himalaya's existing raw IMAP seam.

Raw-command/stdin support is sourced from Himalaya ca88bee08ad2e92127b46dc6200d1e8201885156.
No local UID snapshot or RFC Message-ID is used as durable identity. Protocol
parsing and hosted-provider continuity still require real lower-adapter evidence.
"""

import base64
from datetime import datetime, timezone
from email.utils import getaddresses, parsedate_to_datetime
import json
import re
from typing import Any

from .errors import PimcampError, unavailable
from .identity import validate_identity_evidence


NAMESPACE = "dovecot-x-guid-v1"
_PREFIX = "dovecot:"
_IMAP_MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")


def _imap_date(iso_date: str) -> str:
    year, month, day = (int(part) for part in iso_date.split("-"))
    return f"{day:02d}-{_IMAP_MONTHS[month - 1]}-{year:04d}"


def _imap_search_arg(value: str, *, use_utf8: bool) -> str:
    if not isinstance(value, str) or not value or any(c in value for c in "\r\n\0"):
        raise unavailable("The IMAP search term is invalid.")
    if value.isascii() or not use_utf8:
        return _quoted(value)
    encoded = value.encode("utf-8")
    return f"{{{len(encoded)}+}}\r\n{value}"


def _imap_search_query(criteria: dict[str, Any]) -> str:
    text_fields = [
        criteria[k] for k in ("query", "from", "to", "subject", "body") if k in criteria
    ]
    use_utf8 = any(not item.isascii() for item in text_fields)
    clauses: list[str] = []
    if use_utf8:
        clauses.append("CHARSET UTF-8")
    mapping = (
        ("query", "TEXT"),
        ("from", "FROM"),
        ("to", "TO"),
        ("subject", "SUBJECT"),
        ("body", "BODY"),
    )
    for key, keyword in mapping:
        if key in criteria:
            clauses.append(f"{keyword} {_imap_search_arg(criteria[key], use_utf8=use_utf8)}")
    if "after" in criteria:
        clauses.append(f"SENTSINCE {_imap_date(criteria['after'])}")
    if "before" in criteria:
        clauses.append(f"SENTBEFORE {_imap_date(criteria['before'])}")
    if "unread" in criteria:
        clauses.append("UNSEEN" if criteria["unread"] else "SEEN")
    return " ".join(clauses) if clauses else "ALL"


def _timestamp(value: Any) -> float | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = (
            parsedate_to_datetime(value)
            if "," in value
            else datetime.fromisoformat(value.replace("Z", "+00:00"))
        )
        if parsed.tzinfo is None:
            return None
        return parsed.astimezone(timezone.utc).timestamp()
    except (TypeError, ValueError):
        return None


def _quoted(value: str) -> str:
    # Raw stdin avoids the lower CLI's inline backslash expansion. Preserve the
    # opaque server value, including quotes/backslashes, without reinterpreting it.
    if not isinstance(value, str) or not value or any(c in value for c in "\r\n\0"):
        raise unavailable("The IMAP identity or mailbox is invalid.")
    return '"' + value.replace('\\', '\\\\').replace('"', '\\"') + '"'


def _uid(value: Any) -> str:
    if not isinstance(value, str) or not re.fullmatch(r"[1-9][0-9]*", value) or int(value) > 4294967295:
        raise unavailable("The IMAP UID is invalid.")
    return value


def _text(value: Any) -> str:
    if not isinstance(value, bytes):
        raise unavailable("The IMAP string is invalid.")
    try:
        return value.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise unavailable("The IMAP string is undecodable.") from exc


def _handle(folder: str, uid: str, guid: str) -> str:
    return _PREFIX + json.dumps([folder, uid, guid], ensure_ascii=True, separators=(",", ":"))


def decode_handle(value: str) -> tuple[str, str, str]:
    try:
        if not isinstance(value, str) or not value.startswith(_PREFIX):
            raise ValueError()
        fields = json.loads(value[len(_PREFIX):])
        if not isinstance(fields, list) or len(fields) != 3:
            raise ValueError()
        folder, uid, guid = fields
        _quoted(folder)
        _uid(uid)
        _quoted(guid)
        return folder, uid, guid
    except (ValueError, TypeError) as exc:
        raise unavailable("The resolved IMAP location is invalid.") from exc


def mailbox_display_name(value: str, *, utf8: bool = False) -> str:
    """Decode rev1 modified UTF-7 for display only; keep selectors byte-exact."""
    if utf8 or not value.isascii():
        return value
    def decode(match):
        encoded = match.group(1)
        if not encoded:
            return "&"
        try:
            raw = base64.b64decode(encoded.replace(",", "/") + "=" * (-len(encoded) % 4), validate=True)
            return raw.decode("utf-16-be")
        except (ValueError, UnicodeError):
            return match.group(0)
    return re.sub(r"&([A-Za-z0-9+,]*)-", decode, value)


class DovecotIdentity:
    """Small normalized private ports; tests replace these, not CLI captures."""

    def __init__(self, run_json):
        self.run_json = run_json

    def list_page(self, folder: str, page: int, limit: int, deadline: float):
        uids = sorted(self.search(folder, None, deadline), key=int, reverse=True)
        start = (page - 1) * limit
        selected = uids[start:start + limit]
        if not selected:
            return [], False
        # Structured envelopes decode each field without exposing raw literal
        # framing. Bracket that separate call with native identity/generation
        # checks so a reused UID cannot bind an old summary to different mail.
        before = self.fetch_many({folder: selected}, None, deadline)[folder]
        summaries = self.envelopes(folder, selected, deadline)
        after = self.fetch_many({folder: selected}, None, deadline)[folder]
        if before["generation"] != after["generation"]:
            raise PimcampError("conflict", "The mailbox generation changed during listing.")
        records = []
        for uid in selected:
            first = before["messages"].get(uid)
            last = after["messages"].get(uid)
            if first is None or last is None or uid not in summaries:
                continue
            if first["guid"] != last["guid"]:
                raise PimcampError("conflict", "The message changed during listing.")
            guid = last["guid"]
            records.append({
                "adapter_id": _handle(folder, uid, guid), **summaries[uid],
                "identity_evidence": {
                    "namespace": NAMESPACE, "key": guid, "continuity": "native",
                    "backend": "dovecot", "folder": folder, "generation": None,
                },
            })
        return records, start + limit < len(uids)

    def search_page(
        self,
        folder: str | None,
        criteria: dict[str, Any],
        sort: str,
        page: int,
        limit: int,
        deadline: float,
    ):
        target_folders = [folder] if folder is not None else self.folders(deadline)
        imap_query = _imap_search_query(criteria)
        candidates = self.search_many(target_folders, None, deadline, query=imap_query)
        matched = {box: uids for box, uids in candidates.items() if uids}
        if not matched:
            return [], False
        reverse = sort != "date_asc"
        start = (page - 1) * limit
        if len(matched) == 1:
            only_folder, uids = next(iter(matched.items()))
            ordered = sorted(uids, key=int, reverse=reverse)
            selected = ordered[start:start + limit]
            if not selected:
                return [], False
            before = self.fetch_many({only_folder: selected}, None, deadline)[only_folder]
            summaries = self.envelopes(only_folder, selected, deadline)
            after = self.fetch_many({only_folder: selected}, None, deadline)[only_folder]
            if before["generation"] != after["generation"]:
                raise PimcampError("conflict", "The mailbox generation changed during search.")
            records = []
            for uid in selected:
                first = before["messages"].get(uid)
                last = after["messages"].get(uid)
                if first is None or last is None or uid not in summaries:
                    continue
                if first["guid"] != last["guid"]:
                    raise PimcampError("conflict", "The message changed during search.")
                guid = last["guid"]
                records.append({
                    "adapter_id": _handle(only_folder, uid, guid),
                    "folder": only_folder,
                    **summaries[uid],
                    "identity_evidence": {
                        "namespace": NAMESPACE, "key": guid, "continuity": "native",
                        "backend": "dovecot", "folder": only_folder, "generation": None,
                    },
                })
            return records, start + limit < len(ordered)

        before_all = self.fetch_many(matched, None, deadline)
        summaries_all = {
            box: self.envelopes(box, uids, deadline) for box, uids in matched.items()
        }
        after_all = self.fetch_many(matched, None, deadline)
        dated: list[tuple[float, str, int, dict[str, Any]]] = []
        undated: list[tuple[str, int, dict[str, Any]]] = []
        for box, uids in matched.items():
            before = before_all[box]
            after = after_all[box]
            if before["generation"] != after["generation"]:
                raise PimcampError("conflict", "The mailbox generation changed during search.")
            summaries = summaries_all[box]
            for uid in uids:
                first = before["messages"].get(uid)
                last = after["messages"].get(uid)
                if first is None or last is None or uid not in summaries:
                    continue
                if first["guid"] != last["guid"]:
                    raise PimcampError("conflict", "The message changed during search.")
                guid = last["guid"]
                record = {
                    "adapter_id": _handle(box, uid, guid),
                    "folder": box,
                    **summaries[uid],
                    "identity_evidence": {
                        "namespace": NAMESPACE, "key": guid, "continuity": "native",
                        "backend": "dovecot", "folder": box, "generation": None,
                    },
                }
                ts = _timestamp(summaries[uid].get("received_at"))
                if ts is None:
                    undated.append((box, int(uid), record))
                else:
                    dated.append((ts, box, int(uid), record))
        dated.sort(key=lambda item: (item[0], item[1], item[2]), reverse=reverse)
        undated.sort(key=lambda item: (item[0], item[1]))
        all_records = [item[3] for item in dated] + [item[2] for item in undated]
        return all_records[start:start + limit], start + limit < len(all_records)

    def resolve(self, value: Any, deadline: float) -> dict[str, Any]:
        evidence = validate_identity_evidence(value)
        if evidence is None or any(evidence[k] != v for k, v in {
            "namespace": NAMESPACE, "continuity": "native", "backend": "dovecot",
            "generation": None,
        }.items()):
            raise PimcampError("unsupported", "The Dovecot identity context is unsupported.")
        guid = evidence["key"]
        _quoted(guid)
        matches = []
        # LIST, not LSUB: unsubscribed folders also count. Do not suppress a
        # failed EXAMINE/SEARCH or pick one occurrence of a copied GUID.
        candidates = self.search_many(self.folders(deadline), guid, deadline)
        current = self.fetch_many({folder: uids for folder, uids in candidates.items() if uids}, None, deadline)
        for folder, uids in candidates.items():
            for uid in uids:
                item = current[folder]["messages"].get(uid)
                if item is None or item["guid"] != guid:
                    raise PimcampError("conflict", "The message changed during identity lookup.")
                matches.append({"adapter_id": _handle(folder, uid, guid)})
        return {"matches": matches}

    def read(self, folder: str, uid: str, guid: str, deadline: float) -> bytes:
        item = self.fetch(folder, uid, "body", deadline)
        if item is None:
            raise PimcampError("not_found", "The resolved message no longer exists.")
        if item["guid"] != guid:
            raise PimcampError("conflict", "The resolved message identity changed.")
        return item["body"]

    def move(self, handle: str, source: str, destination: str, deadline: float):
        folder, uid, guid = decode_handle(handle)
        _quoted(source)
        _quoted(destination)
        # Re-resolve account-wide: a retried request may already be at its
        # destination, and the originally observed UID may have been reused.
        resolved = self.resolve({
            "namespace": NAMESPACE, "key": guid, "continuity": "native",
            "backend": "dovecot", "folder": folder, "generation": None,
        }, deadline)["matches"]
        if len(resolved) != 1:
            raise PimcampError("conflict", "The message location is not unique.")
        folder, uid, current_guid = decode_handle(resolved[0]["adapter_id"])
        if folder == destination:
            return {"status": "moved"}
        if folder != source:
            raise PimcampError("conflict", "The message is no longer in the selected source folder.")
        # SEARCHRES binds MOVE to a native identity in the SAME fresh session.
        # Never send the observed UID to MOVE: UIDVALIDITY may have changed.
        # Failed SELECT/SEARCH leaves no saved results in this fresh connection.
        commands = [
            "SELECT " + _quoted(folder),
            "UID SEARCH RETURN (SAVE) UID " + _uid(uid) + " X-GUID " + _quoted(current_guid),
            "UID MOVE $ " + _quoted(destination),
        ]
        self._command_groups(commands, deadline, mutation=True)
        try:
            after = self.resolve({
                "namespace": NAMESPACE, "key": guid, "continuity": "native",
                "backend": "dovecot", "folder": destination, "generation": None,
            }, deadline)["matches"]
        except PimcampError as exc:
            raise PimcampError("outcome_unknown", "The IMAP move outcome is unknown.") from exc
        if len(after) != 1 or decode_handle(after[0]["adapter_id"])[0] != destination:
            raise PimcampError("outcome_unknown", "The IMAP move outcome is unknown.")
        return {"status": "moved"}

    def folder_entries(self, deadline: float):
        # Each raw invocation is a fresh session; no ENABLE is issued. Rev1
        # mailbox names therefore use modified UTF-7 unless UTF8=ONLY applies.
        rows = self._commands(["CAPABILITY", 'LIST "" "*"'], deadline)
        capabilities = {value.upper() for row in rows
                        if len(row) >= 2 and row[1] == b"CAPABILITY"
                        for value in row[2:] if isinstance(value, bytes)}
        utf8 = b"UTF8=ONLY" in capabilities
        return [{"folder": name, "name": mailbox_display_name(name, utf8=utf8)}
                for name in self._folder_names(rows)]

    def folders(self, deadline: float) -> list[str]:
        rows = self._commands(['LIST "" "*"'], deadline)
        return self._folder_names(rows)

    @staticmethod
    def _folder_names(rows):
        folders = []
        for row in rows:
            if len(row) >= 2 and row[1] == b"LIST":
                if len(row) != 5 or not isinstance(row[2], list):
                    raise unavailable("The IMAP folder list is invalid.")
                flags = [_text(flag).lower() for flag in row[2]]
                if "\\noselect" in flags or "\\nonexistent" in flags:
                    continue
                folder = _text(row[4])
                _quoted(folder)
                if folder in folders:
                    raise unavailable("The IMAP folder list contains duplicate entries.")
                folders.append(folder)
        if not folders:
            raise unavailable("No selectable IMAP folders were established.")
        return folders

    def search(self, folder: str, guid: str | None, deadline: float) -> list[str]:
        return self.search_many([folder], guid, deadline)[folder]

    def search_many(
        self,
        folders: list[str],
        guid: str | None,
        deadline: float,
        *,
        query: str | None = None,
    ):
        search_expr = query if query is not None else ("ALL" if guid is None else "X-GUID " + _quoted(guid))
        commands = []
        for folder in folders:
            commands.extend(["EXAMINE " + _quoted(folder), "UID SEARCH " + search_expr])
        groups = self._command_groups(commands, deadline)
        result = {}
        for index, folder in enumerate(folders):
            searches = [row for row in groups[2 * index + 1] if len(row) >= 2 and row[1] == b"SEARCH"]
            if len(searches) != 1:
                raise unavailable("The IMAP search was incomplete.")
            uids = [_uid(_text(value)) for value in searches[0][2:]]
            if len(uids) != len(set(uids)):
                raise unavailable("The IMAP search contains duplicate UIDs.")
            result[folder] = uids
        return result

    def fetch(self, folder: str, uid: str, body: str | None, deadline: float):
        return self.fetch_many({folder: [uid]}, body, deadline)[folder]["messages"].get(uid)

    def fetch_many(self, requests: dict[str, list[str]], body: str | None, deadline: float):
        if not requests:
            return {}
        fields = "UID X-GUID"
        if body == "body":
            fields += " BODY.PEEK[]"
        commands = []
        for folder, uids in requests.items():
            if not uids:
                raise unavailable("An empty IMAP fetch was requested.")
            commands.extend(["EXAMINE " + _quoted(folder),
                             "UID FETCH " + ",".join(_uid(uid) for uid in uids) + " (" + fields + ")"])
        groups = self._command_groups(commands, deadline)
        result = {}
        for index, (folder, uids) in enumerate(requests.items()):
            generations = [row[2] for row in groups[2 * index]
                           if len(row) == 3 and row[1] == b"UIDVALIDITY"]
            if len(generations) != 1:
                raise unavailable("The IMAP mailbox generation is missing.")
            result[folder] = {"generation": _uid(_text(generations[0])),
                              "messages": _fetch_records(groups[2 * index + 1], uids, body)}
        return result

    def envelopes(self, folder: str, uids: list[str], deadline: float):
        # Himalaya ca88bee src/imap/fetch.rs serializes structured fields after
        # parsing wire literals. Lossy field text cannot shift IMAP framing here.
        output = self.run_json(["imap", "fetch", ",".join(_uid(uid) for uid in uids),
                                "--mailbox", folder, "--envelope", "--flags"], None, deadline)
        if not isinstance(output, dict) or set(output) != {"messages"} or not isinstance(output["messages"], list):
            raise unavailable("Himalaya returned invalid IMAP envelope results.")
        result = {}
        for item in output["messages"]:
            if not isinstance(item, dict) or type(item.get("uid")) is not int:
                raise unavailable("Himalaya returned invalid IMAP envelope metadata.")
            uid = _uid(str(item["uid"]))
            envelope, flags = item.get("envelope"), item.get("flags")
            if uid not in uids or uid in result or not isinstance(envelope, dict):
                raise unavailable("Himalaya returned unexpected IMAP envelope identity.")
            if not isinstance(flags, list) or any(not isinstance(flag, str) for flag in flags):
                raise unavailable("Himalaya returned invalid IMAP envelope flags.")
            sender, subject, date = envelope.get("from"), envelope.get("subject"), envelope.get("date")
            if (not isinstance(sender, list) or any(not isinstance(value, str) for value in sender)
                    or subject is not None and not isinstance(subject, str)
                    or date is not None and not isinstance(date, str)):
                raise unavailable("Himalaya returned invalid IMAP envelope fields.")
            result[uid] = {"from": [{"name": name or None, "address": address}
                                    for name, address in getaddresses(sender) if address],
                           "subject": subject or "", "received_at": date,
                           "unread": "\\seen" not in [flag.lower() for flag in flags]}
        return result

    def _commands(self, commands: list[str], deadline: float) -> list[list]:
        return [row for group in self._command_groups(commands, deadline) for row in group]

    def _command_groups(self, commands: list[str], deadline: float, *, mutation: bool = False) -> list[list[list]]:
        tags = [f"pc{i}" for i in range(len(commands))]
        raw = "".join(f"{tag} {command}\r\n" for tag, command in zip(tags, commands))
        output = self.run_json(["imap", "raw"], raw.encode("utf-8"), deadline,
                               **({"mutation": True, "folder_move": True} if mutation else {}))
        if not isinstance(output, dict) or set(output) != {"message"} or not isinstance(output["message"], str):
            if mutation:
                raise PimcampError("outcome_unknown", "The IMAP move outcome is unknown.")
            raise unavailable("Himalaya returned invalid raw IMAP output.")
        try:
            return parse_response(output["message"].encode("utf-8"), tags, grouped=True)
        except PimcampError as exc:
            if mutation:
                raise PimcampError("outcome_unknown", "The IMAP move outcome is unknown.") from exc
            raise


def _fetch_records(rows: list[list], uids: list[str], body: str | None):
    found = {}
    for row in rows:
        if len(row) < 3 or row[2] != b"FETCH":
            continue
        if len(row) != 4 or not isinstance(row[3], list) or len(row[3]) % 2:
            raise unavailable("The IMAP fetch is invalid.")
        pairs = row[3]
        if any(not isinstance(key, bytes) for key in pairs[::2]):
            raise unavailable("The IMAP fetch attributes are invalid.")
        attrs = dict(zip(pairs[::2], pairs[1::2]))
        if len(attrs) * 2 != len(pairs):
            raise unavailable("The IMAP fetch has duplicate attributes.")
        if b"X-GUID" not in attrs and b"BODY[]" not in attrs:
            if b"FLAGS" in attrs and set(attrs).issubset({b"UID", b"FLAGS"}):
                continue
            raise unavailable("The IMAP fetch omitted native identity.")
        uid = _uid(_text(attrs.get(b"UID")))
        if uid not in uids or uid in found:
            raise unavailable("The IMAP fetch returned unexpected UIDs.")
        guid = _text(attrs.get(b"X-GUID"))
        _quoted(guid)
        raw = attrs.get(b"BODY[]") if body is not None else None
        if body is not None and not isinstance(raw, bytes):
            raise unavailable("The IMAP fetch omitted message data.")
        found[uid] = {"guid": guid, "body": raw}
    return found


class _Reader:
    """Only the IMAP data grammar needed by LIST/SEARCH/FETCH; literal-aware."""

    def __init__(self, raw: bytes):
        self.raw = raw
        self.pos = 0

    def value(self):
        raw = self.raw
        if self.pos >= len(raw):
            raise ValueError()
        char = raw[self.pos:self.pos + 1]
        self.pos += 1
        if char == b"(":
            values = []
            while True:
                while raw[self.pos:self.pos + 1] == b" ":
                    self.pos += 1
                if raw[self.pos:self.pos + 1] == b")":
                    self.pos += 1
                    return values
                values.append(self.value())
        if char == b'"':
            value = bytearray()
            while self.pos < len(raw):
                char = raw[self.pos:self.pos + 1]
                self.pos += 1
                if char == b'"':
                    return bytes(value)
                if char == b"\\":
                    char = raw[self.pos:self.pos + 1]
                    self.pos += 1
                    if char not in (b"\\", b'"'):
                        raise ValueError()
                if char in (b"\r", b"\n", b"\0"):
                    raise ValueError()
                value.extend(char)
            raise ValueError()
        if char == b"{":
            end = raw.index(b"}\r\n", self.pos)
            length = raw[self.pos:end]
            if not length.isdigit():
                raise ValueError()
            self.pos = end + 3
            end = self.pos + int(length)
            if end > len(raw):
                raise ValueError()
            value = raw[self.pos:end]
            self.pos = end
            return value
        start = self.pos - 1
        while self.pos < len(raw) and raw[self.pos:self.pos + 1] not in (b" ", b"(", b")", b"\r", b"\n"):
            self.pos += 1
        value = raw[start:self.pos]
        if not value or char in (b")", b"\r", b"\n", b" "):
            raise ValueError()
        return None if value.upper() == b"NIL" else value


def parse_response(raw: bytes, tags: list[str], *, grouped: bool = False) -> list:
    """Check every completion (exit zero alone is insufficient for raw IMAP)."""
    reader = _Reader(raw)
    pending = {tag.encode("ascii") for tag in tags}
    rows = []
    groups = []
    try:
        while reader.pos < len(raw):
            end = raw.index(b"\r\n", reader.pos)
            line = raw[reader.pos:end]
            words = line.split(b" ", 2)
            if words[0] in pending:
                if len(words) < 2 or words[1].upper() != b"OK":
                    raise ValueError()
                # Commands depend on the selected folder. Only ordered tagged
                # boundaries establish attribution; never guess on reordering.
                if grouped and words[0] != tags[len(groups)].encode("ascii"):
                    raise ValueError()
                groups.append(rows)
                rows = []
                pending.remove(words[0])
                reader.pos = end + 2
                continue
            if len(words) < 2 or words[0] != b"*":
                raise ValueError()
            if words[1].upper() in (b"BYE", b"NO", b"BAD"):
                raise ValueError()
            if words[1].upper() in (b"OK", b"PREAUTH"):
                generation = re.fullmatch(rb"\* OK \[UIDVALIDITY ([1-9][0-9]*)\].*", line, re.IGNORECASE)
                if generation:
                    rows.append([b"*", b"UIDVALIDITY", generation[1]])
                reader.pos = end + 2
                continue
            row = []
            while raw[reader.pos:reader.pos + 2] != b"\r\n":
                if raw[reader.pos:reader.pos + 1] == b" ":
                    reader.pos += 1
                else:
                    row.append(reader.value())
            reader.pos += 2
            # Protocol names, unlike mailbox names/GUIDs/literals, ignore case.
            if len(row) > 1 and isinstance(row[1], bytes):
                row[1] = row[1].upper()
            if len(row) > 2 and isinstance(row[2], bytes):
                row[2] = row[2].upper()
            if len(row) == 4 and row[2] == b"FETCH" and isinstance(row[3], list):
                row[3][::2] = [key.upper() for key in row[3][::2]]
            rows.append(row)
        if pending:
            raise ValueError()
        if rows:
            raise ValueError()
        return groups if grouped else [row for group in groups for row in group]
    except (ValueError, TypeError, AttributeError, IndexError, RecursionError) as exc:
        raise unavailable("The IMAP response was invalid or incomplete.") from exc
