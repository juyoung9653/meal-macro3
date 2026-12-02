"""Read an older Windows credential only when the operator requests it."""

SERVICE_NAME = "BundangMealSQLiteV2/JusoSearch"


def read_legacy_juso_key() -> str | None:
    try:
        import win32cred
        record = win32cred.CredRead(SERVICE_NAME, win32cred.CRED_TYPE_GENERIC)
        value = record["CredentialBlob"]
        return (value.decode("utf-16-le") if isinstance(value, bytes) else value).strip() or None
    except Exception as error:
        if getattr(error, "winerror", None) == 1168:
            return None
        raise RuntimeError("이 PC에 저장된 이전 주소 API 키를 읽지 못했습니다. 승인키를 직접 입력해주세요.") from None
