"""Synthetic dependency fingerprints shared by sealed candidate snapshot tests."""


def snapshot_dependency_rows(hash_chars: str = "abcde") -> list[dict]:
    return [
        {"kind": kind, "relpath": None, "sha256": char * 64}
        for kind, char in zip(
            ("required_data", "portfolio", "ledger", "fx", "earnings_rv"), hash_chars, strict=True,
        )
    ]
