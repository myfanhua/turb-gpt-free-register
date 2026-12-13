"""用 SUB JSON 的邮箱名单导出本地凭据，不导入或覆盖 JSON 中的 Token。"""
from core import db


MAX_ACCOUNTS = 5000
MAX_JSON_BYTES = 10 * 1024 * 1024


def _extract_entries(payload: dict) -> tuple[list[str], list[int], list[dict]]:
    accounts = payload.get("accounts") if isinstance(payload, dict) else None
    if not isinstance(accounts, list) or not accounts:
        raise ValueError("SUB JSON 必须包含非空 accounts 数组")
    if len(accounts) > MAX_ACCOUNTS:
        raise ValueError(f"单次最多匹配 {MAX_ACCOUNTS} 个账号")
    emails, invalid, duplicates, seen = [], [], [], {}
    for index, account in enumerate(accounts, 1):
        credentials = account.get("credentials") if isinstance(account, dict) else None
        email = credentials.get("email") if isinstance(credentials, dict) else None
        if not isinstance(email, str):
            invalid.append(index)
            continue
        email = email.strip().lower()
        if (email.count("@") != 1 or not all(email.split("@"))
                or any(character.isspace() for character in email)):
            invalid.append(index)
            continue
        if email not in seen:
            emails.append(email)
            seen[email] = index
        else:
            duplicates.append({"email": email, "index": index, "first_index": seen[email]})
    return emails, invalid, duplicates


def extract_emails(payload: dict) -> tuple[list[str], list[int]]:
    emails, invalid, _ = _extract_entries(payload)
    return emails, invalid


def export_accounts(payload: dict) -> dict:
    emails, invalid, duplicates = _extract_entries(payload)
    rows = {str(row["email"]).lower(): row for row in db.get_account_export_rows(emails)}
    lines, missing, incomplete = [], [], []
    for email in emails:
        row = rows.get(email)
        if row is None:
            missing.append(email)
            continue
        password = db._extract_registration_password(row)
        totp = str(row.get("totp_secret") or "").strip()
        parts = [str(row["email"]).strip(), password, totp]
        fields = [name for name, value in (("密码", password), ("2FA", totp)) if not value]
        if row.get("email_source") == "generic_api":
            # 不根据当前全局邮箱配置猜接码地址，避免把其他服务的 URL 导出给旧账号。
            url = str(row.get("code_url") or "").strip()
            if not url:
                material = str(row.get("original_email_line") or "").split("----", 1)
                if len(material) == 2 and material[0].strip().lower() == email:
                    url = material[1].strip()
            url = db._normalize_generic_api_code_url(url)
            parts.append(url)
            if not url:
                fields.append("接码 URL")
        if any("\n" in part or "\r" in part for part in parts):
            raise ValueError("本地账号字段含换行，无法按每账号一行导出")
        for name, value in zip(("邮箱", "密码", "2FA", "接码 URL"), parts):
            if "----" in value:
                raise ValueError(f"账号 {email} 的{name}含分隔符 ----，无法按指定格式导出")
        lines.append("----".join(parts))
        if fields:
            incomplete.append({"email": email, "fields": fields})
    return {"lines": lines, "exported_count": len(lines), "matched_count": len(rows),
            "input_count": len(payload["accounts"]), "unique_count": len(emails),
            "duplicate_count": len(duplicates), "duplicates": duplicates,
            "missing": missing, "invalid": invalid, "incomplete": incomplete}
