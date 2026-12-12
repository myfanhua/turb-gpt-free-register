# -*- coding: utf-8 -*-
import unittest

from core.db import _account_line
from webui.app import _account_secret_value


class AccountCopyLineTests(unittest.TestCase):
    def setUp(self):
        self.row = {
            "email": "user@example.test",
            "original_email_line": "user@example.test----mail-password----mail-api",
            "password": "mail-password",
            "access_token": "ACCESS_TOKEN_MUST_NOT_BE_COPIED",
            "extra_json": '{"registration_password": "gpt-password"}',
            "totp_secret": "TOTPSECRET",
        }

    def test_preserves_material_password_and_totp_without_access_token(self):
        self.assertEqual(
            _account_line(self.row),
            "user@example.test----mail-password----mail-api----gpt-password----TOTPSECRET",
        )

    def test_missing_totp_does_not_leave_token_placeholder(self):
        self.row["totp_secret"] = ""
        self.assertEqual(
            _account_line(self.row),
            "user@example.test----mail-password----mail-api----gpt-password",
        )

    def test_minimal_row_keeps_unset_password_without_empty_token_field(self):
        self.assertEqual(_account_line({"email": "user@example.test"}),
                         "user@example.test----未设置")

    def test_material_email_password_is_still_inserted(self):
        self.row["original_email_line"] = "user@example.test----https://mail.example/code"
        self.assertEqual(
            _account_line(self.row),
            "user@example.test----mail-password----https://mail.example/code----gpt-password----TOTPSECRET",
        )

    def test_copy_secret_rebuilds_stale_line_without_access_token(self):
        self.row["copy_line"] = "stale----ACCESS_TOKEN_MUST_NOT_BE_COPIED"
        self.assertEqual(_account_secret_value(self.row, "copy_line"), _account_line(self.row))
        self.assertNotIn(self.row["access_token"], _account_secret_value(self.row, "copy_line"))

    def test_separate_token_copy_and_stored_token_are_unchanged(self):
        before = dict(self.row)
        _account_line(self.row)
        self.assertEqual(_account_secret_value(self.row, "access_token"),
                         "ACCESS_TOKEN_MUST_NOT_BE_COPIED")
        self.assertEqual(self.row, before)


if __name__ == "__main__":
    unittest.main()
