"""Cocli adapts its secret API to the shared op-hello library."""

from typing import Any
from unittest.mock import patch

from cocli.core.secrets import OnePasswordProvider
from cocli.utils.op_utils import get_op_secret, read_op_secrets


def test_onepassword_provider_batches_two_refs_for_one_hello() -> None:
    with patch(
        "cocli.core.secrets.read_op_secrets",
        return_value=["AKIATEST", "secret"],
    ) as batch:
        values = OnePasswordProvider().get_secrets(
            "op://Private/AWS_Civilton_Main/aws_access_key_id",
            "op://Private/AWS_Civilton_Main/aws_secret_access_key",
        )
    assert values == ["AKIATEST", "secret"]
    batch.assert_called_once()


def test_read_op_secrets_delegates_batch_to_op_hello() -> None:
    refs = ("op://Private/one/key", "op://Private/two/key")
    with patch("cocli.utils.op_utils._read_op_hello", return_value=["one", "two"]) as read:
        assert read_op_secrets(*refs) == ["one", "two"]
    read.assert_called_once_with(*refs)


def test_get_op_secret_uses_shared_reader() -> None:
    with patch("cocli.utils.op_utils._read_op_hello", return_value=["value"]) as read:
        assert get_op_secret("op://Private/Item/field") == "value"
    read.assert_called_once_with("op://Private/Item/field")


def test_get_op_secret_honors_cocli_disable_op(monkeypatch: Any) -> None:
    monkeypatch.setenv("COCLI_DISABLE_OP", "1")
    with patch("cocli.utils.op_utils._read_op_hello") as read:
        assert get_op_secret("op://Private/Item/field") is None
    read.assert_not_called()
