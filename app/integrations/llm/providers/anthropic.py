from app.integrations.llm.base import PlaceholderLLMProvider


class AnthropicProvider(PlaceholderLLMProvider):
    def __init__(self, configured: bool = False) -> None:
        super().__init__("Anthropic", configured)
