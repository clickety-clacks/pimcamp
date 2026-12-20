"""Display-only incoming addresses, separate from sendable reply addresses."""

from typing import Any

from .errors import PimcampError, unavailable
from .schema import validate_public_address


def _require_address_shape(value: Any) -> None:
    if (
        not isinstance(value, dict) or set(value) != {"name", "address"}
        or value["name"] is not None and not isinstance(value["name"], str)
        or not isinstance(value["address"], str)
    ):
        raise unavailable("The operations adapter returned invalid incoming address metadata.")


def v1_addresses(values: list[Any]) -> list[dict[str, str | None]]:
    addresses = []
    for value in values:
        _require_address_shape(value)
        try:
            addresses.append(validate_public_address(value))
        except PimcampError:
            # The v1 address shape has no representation for display-only addresses.
            continue
    return addresses


def display_address(value: Any) -> dict[str, Any]:
    _require_address_shape(value)
    result = {
        key: None if text is None else _display_text(text)
        for key, text in value.items()
    }
    try:
        validate_public_address(value)
        sendable = result == value
    except PimcampError:
        sendable = False
    if not sendable:
        # Never promote sanitized display text into an outgoing address.
        result["sendable"] = False
    return result


def reply_addresses(values: list[dict[str, Any]]) -> list[dict[str, str | None]]:
    try:
        return [validate_public_address(value) for value in values]
    except PimcampError as exc:
        raise PimcampError("invalid_request", "The source reply recipient is not sendable.") from exc


def _display_text(value: str) -> str:
    return "".join(" " if ord(char) < 32 or ord(char) == 127 else char for char in value)
