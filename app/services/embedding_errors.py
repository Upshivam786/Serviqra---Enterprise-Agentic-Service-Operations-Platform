"""Why no embeddings were made."""


class EmbeddingError(Exception):
    """No embeddings were made. Never holds a text, the key or a provider's message."""

    def __init__(self, code: str = "embedding_unavailable", *, is_temporary: bool = True) -> None:
        super().__init__(code)
        self.code = code  # stable, for logs and administrators
        self.is_temporary = is_temporary  # whether trying again can help
