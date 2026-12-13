"""原始条数必须能由导出、未找到、重复和无效条目完整对账。"""
import unittest
from unittest.mock import patch
from core import sub_json_export as export


def payload(emails):
    return {'accounts':[{'credentials':{'email':email}} for email in emails]}


class SubExportCountTests(unittest.TestCase):
    def test_638_items_623_unique_plus_15_duplicates_are_explicit(self):
        emails=[f'u{i}@example.test' for i in range(623)]
        data=payload(emails+[email.upper() for email in emails[:15]])
        rows=[dict(email=email,registration_password='fake',totp_secret='fake') for email in emails]
        with patch.object(export.db,'get_account_export_rows',return_value=rows) as lookup:
            result=export.export_accounts(data)
        self.assertEqual(len(result['lines']),623)
        self.assertEqual(result['input_count'],638)
        self.assertEqual(result['unique_count'],623)
        self.assertEqual(result['duplicate_count'],15)
        self.assertEqual(result['duplicates'][0],dict(email='u0@example.test',index=624,first_index=1))
        self.assertEqual(result['duplicates'][-1],dict(email='u14@example.test',index=638,first_index=15))
        self.assertEqual(len(lookup.call_args.args[0]),623)
        self.assertEqual(result['input_count'],len(result['lines'])+len(result['missing'])+len(result['invalid'])+result['duplicate_count'])

    def test_mixed_invalid_missing_duplicate_and_incomplete_counts_are_disjoint(self):
        data=payload([' A@example.test ','a@example.test','missing@example.test','MISSING@example.test',None,'bad'])
        with patch.object(export.db,'get_account_export_rows',return_value=[dict(email='a@example.test')]):
            result=export.export_accounts(data)
        self.assertEqual(result['input_count'],6)
        self.assertEqual(result['unique_count'],2)
        self.assertEqual(result['duplicate_count'],2)
        self.assertEqual(result['invalid'],[5,6])
        self.assertEqual(result['missing'],['missing@example.test'])
        self.assertEqual(len(result['incomplete']),1)
        self.assertEqual(len(result['lines']),1)
        self.assertEqual(export.extract_emails(data),(['a@example.test','missing@example.test'],[5,6]))
