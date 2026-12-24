"""Closed request and public-value validation."""

from datetime import date, datetime
from pathlib import PurePath
import re
import uuid
from typing import Any

from . import CAPABILITIES, CONTRACT_VERSION, V2_CAPABILITIES, V2_CONTRACT_VERSION
from .errors import invalid


_OPERATIONS = {
    "list": ({"limit"}, {"cursor"}),
    "read": ({"message_ref"}, set()),
    "compose": ({"to", "cc", "bcc", "subject", "body_text"}, {"attachments"}),
    "reply": ({"message_ref", "body_text"}, {"attachments"}),
    "send": ({"composition", "mutation_id"}, set()),
    "junk": ({"message_ref", "mutation_id"}, set()),
    "subscribe_new_mail": (set(), set()),
}

_V2_OPERATIONS = {
    "accounts": (set(), set()),
    "account_info": ({"account_id"}, set()),
    "list_account": ({"account_id", "limit"}, {"cursor", "folder"}),
    "search_account": (
        {"account_id", "limit"},
        {"folder", "cursor", "query", "from", "to", "subject", "body", "after", "before", "unread", "sort"},
    ),
    "list_folders": ({"account_id"}, set()),
    "read_account": ({"account_id", "source_ref"}, set()),
    "move_account": ({"account_id", "source_ref", "source_folder", "destination_folder"}, set()),
    "issue_link": ({"account_id", "source_ref"}, set()),
}


def _object(value: Any, required: set[str], optional: set[str] = set()) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise invalid()
    keys = set(value)
    if not required.issubset(keys) or not keys.issubset(required | optional):
        raise invalid()
    return value


def _string(value: Any) -> str:
    if not isinstance(value, str):
        raise invalid()
    return value


def _nonempty_string(value: Any) -> str:
    text = _string(value)
    if not text:
        raise invalid()
    return text


def _search_text(value: Any) -> str:
    text = _nonempty_string(value)
    if any(char in text for char in "\r\n\0"):
        raise invalid("A search value contains a forbidden control character.")
    return text


def _iso_date(value: Any) -> str:
    text = _nonempty_string(value)
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", text) is None:
        raise invalid("A search date must use YYYY-MM-DD.")
    try:
        date.fromisoformat(text)
    except ValueError as exc:
        raise invalid("A search date must use YYYY-MM-DD.") from exc
    return text


def _nullable_string(value: Any) -> str | None:
    if value is not None and not isinstance(value, str):
        raise invalid()
    return value


def _address(value: Any) -> dict[str, str | None]:
    item = _object(value, {"name", "address"})
    name = _nullable_string(item["name"])
    address = _string(item["address"])
    if name is not None and ("\r" in name or "\n" in name):
        raise invalid("An address name contains a forbidden line break.")
    if address.count("@") != 1:
        raise invalid("An address is not sendable.")
    local, domain = address.split("@")
    if not local or not domain:
        raise invalid("An address is not sendable.")
    if any(ord(char) <= 32 or ord(char) == 127 for char in address):
        raise invalid("An address is not sendable.")
    return {"name": name, "address": address}


def _addresses(value: Any) -> list[dict[str, str | None]]:
    if not isinstance(value, list):
        raise invalid()
    return [_address(item) for item in value]


def _subject(value: Any) -> str:
    subject = _string(value)
    if "\r" in subject or "\n" in subject:
        raise invalid("The subject contains a forbidden line break.")
    return subject


def _attachment(value: Any) -> dict[str, str]:
    item = _object(value, {"path"}, {"filename"})
    path = _nonempty_string(item["path"])
    filename = (
        _nonempty_string(item["filename"]) if "filename" in item else PurePath(path).name
    )
    return {"path": path, "filename": filename}


def _attachments(value: Any) -> list[dict[str, str]]:
    if not isinstance(value, list):
        raise invalid()
    return [_attachment(item) for item in value]


def _composition(value: Any) -> dict[str, Any]:
    item = _object(
        value,
        {"kind", "to", "cc", "bcc", "subject", "body_text", "reply_to_message_ref"},
        {"attachments"},
    )
    kind = _string(item["kind"])
    if kind not in {"new", "reply"}:
        raise invalid()
    to = _addresses(item["to"])
    cc = _addresses(item["cc"])
    bcc = _addresses(item["bcc"])
    if not to and not cc and not bcc:
        raise invalid("A composition needs at least one recipient.")
    reply_ref = _nullable_string(item["reply_to_message_ref"])
    if (kind == "new" and reply_ref is not None) or (kind == "reply" and reply_ref is None):
        raise invalid()
    composition = {
        "kind": kind,
        "to": to,
        "cc": cc,
        "bcc": bcc,
        "subject": _subject(item["subject"]),
        "body_text": _string(item["body_text"]),
        "reply_to_message_ref": reply_ref,
    }
    if "attachments" in item:
        composition["attachments"] = _attachments(item["attachments"])
    return composition


def validate_envelope(operation: str, value: Any) -> tuple[str | None, dict[str, Any]]:
    envelope = _object(value, {"contract_version", "input"}, {"client_credential"})
    if operation in CAPABILITIES:
        expected_version = CONTRACT_VERSION
        operations = _OPERATIONS
    elif operation in V2_CAPABILITIES:
        expected_version = V2_CONTRACT_VERSION
        operations = _V2_OPERATIONS
    else:
        raise invalid("The operation is unsupported.")
    if envelope["contract_version"] != expected_version:
        raise invalid("The contract version is unsupported.")
    credential = envelope.get("client_credential")
    if credential is not None and not isinstance(credential, str):
        raise invalid()
    required, optional = operations[operation]
    raw_input = _object(envelope["input"], required, optional)
    validator = validate_input if operation in CAPABILITIES else validate_v2_input
    return credential, validator(operation, raw_input)


def validate_v2_input(operation: str, value: dict[str, Any]) -> dict[str, Any]:
    if operation == "accounts":
        return {}
    if operation in {"account_info", "list_folders"}:
        return {"account_id": _nonempty_string(value["account_id"])}
    if operation == "list_account":
        limit = value["limit"]
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 100:
            raise invalid()
        result: dict[str, Any] = {
            "account_id": _nonempty_string(value["account_id"]),
            "limit": limit,
        }
        if "cursor" in value:
            result["cursor"] = _nonempty_string(value["cursor"])
        if "folder" in value:
            result["folder"] = _nonempty_string(value["folder"])
        return result
    if operation == "search_account":
        limit = value["limit"]
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 100:
            raise invalid()
        result = {
            "account_id": _nonempty_string(value["account_id"]),
            "limit": limit,
        }
        if "cursor" in value:
            result["cursor"] = _nonempty_string(value["cursor"])
        if "folder" in value:
            result["folder"] = _nonempty_string(value["folder"])
        for field in ("query", "from", "to", "subject", "body"):
            if field in value:
                result[field] = _search_text(value[field])
        for field in ("after", "before"):
            if field in value:
                result[field] = _iso_date(value[field])
        if "unread" in value:
            if not isinstance(value["unread"], bool):
                raise invalid()
            result["unread"] = value["unread"]
        if "sort" in value:
            sort = _string(value["sort"])
            if sort not in {"date_desc", "date_asc"}:
                raise invalid()
            result["sort"] = sort
        return result
    if operation == "move_account":
        return {key: _nonempty_string(value[key]) for key in
                ("account_id", "source_ref", "source_folder", "destination_folder")}
    if operation in {"issue_link", "read_account"}:
        return {
            "account_id": _nonempty_string(value["account_id"]),
            "source_ref": _nonempty_string(value["source_ref"]),
        }
    raise invalid("The operation is unsupported.")


def validate_browser_session(value: Any) -> dict[str, Any]:
    return _object(value, set())


def validate_browser_prepare(value: Any) -> dict[str, str]:
    item = _object(value, {"locator", "body_text"})
    return {
        "locator": _nonempty_string(item["locator"]),
        "body_text": _string(item["body_text"]),
    }


def validate_browser_submit(value: Any) -> dict[str, Any]:
    item = _object(
        value,
        {"account_id", "locator", "from", "to", "cc", "bcc", "subject", "body_text"},
    )
    recipients = {field: _addresses(item[field]) for field in ("to", "cc", "bcc")}
    if not any(recipients[field] for field in recipients):
        raise invalid("A reply needs at least one recipient.")
    return {
        "account_id": _nonempty_string(item["account_id"]),
        "locator": _nonempty_string(item["locator"]),
        "from": _address(item["from"]),
        **recipients,
        "subject": _subject(item["subject"]),
        "body_text": _string(item["body_text"]),
    }


def validate_input(operation: str, value: dict[str, Any]) -> dict[str, Any]:
    if operation == "list":
        limit = value["limit"]
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 100:
            raise invalid()
        result: dict[str, Any] = {"limit": limit}
        if "cursor" in value:
            result["cursor"] = _string(value["cursor"])
        return result
    if operation == "read":
        return {"message_ref": _string(value["message_ref"])}
    if operation == "compose":
        composition = _composition({"kind": "new", "reply_to_message_ref": None, **value})
        fields = ("to", "cc", "bcc", "subject", "body_text", "attachments")
        return {key: composition[key] for key in fields if key in composition}
    if operation == "reply":
        result = {
            "message_ref": _string(value["message_ref"]),
            "body_text": _string(value["body_text"]),
        }
        if "attachments" in value:
            result["attachments"] = _attachments(value["attachments"])
        return result
    if operation == "send":
        return {
            "composition": _composition(value["composition"]),
            "mutation_id": _uuid(value["mutation_id"]),
        }
    if operation == "junk":
        return {
            "message_ref": _string(value["message_ref"]),
            "mutation_id": _uuid(value["mutation_id"]),
        }
    if operation == "subscribe_new_mail":
        return {}
    raise invalid()


def _uuid(value: Any) -> str:
    text = _string(value)
    try:
        parsed = uuid.UUID(text)
    except ValueError as exc:
        raise invalid("The mutation ID is not a UUID.") from exc
    return str(parsed)


def validate_public_address(value: Any) -> dict[str, str | None]:
    return _address(value)


def validate_rfc3339_utc(value: Any) -> str | None:
    if value is None:
        return None
    text = _string(value)
    if not text.endswith("Z"):
        raise invalid("The adapter returned an invalid UTC time.")
    try:
        datetime.fromisoformat(text[:-1] + "+00:00")
    except ValueError as exc:
        raise invalid("The adapter returned an invalid UTC time.") from exc
    return text
