"""Llama Guard verdict parsing. No dependencies, so scripts/test_moderation.py can import it without the stack."""


def parse_verdict(content: str | None) -> list[str]:
    """Violated hazard codes, [] when safe. Anything unrecognized raises, so the caller fails closed."""
    words = (content or "").split()
    if words == ["safe"]:
        return []
    if words and words[0] == "unsafe":
        return sorted({c for c in ",".join(words[1:]).split(",") if c}) or ["unspecified"]
    raise ValueError("unrecognized moderation verdict")
