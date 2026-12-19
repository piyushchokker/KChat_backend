"""Vector store abstraction placeholders."""


class VectorStore:
    """Placeholder vector store interface."""

    def __init__(self) -> None:
        self._initialized = False

    def initialize(self) -> None:
        """Initialize the vector store connection or client."""
        self._initialized = True

    def is_ready(self) -> bool:
        """Return whether the store is initialized."""
        return self._initialized
