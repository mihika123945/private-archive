from app.integrations.llm.base import PlaceholderLLMProvider


class OpenAIProvider(PlaceholderLLMProvider):
    def __init__(self, configured: bool = False) -> None:
        super().__init__("OpenAI", configured)
