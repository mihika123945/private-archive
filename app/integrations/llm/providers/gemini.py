from app.integrations.llm.base import PlaceholderLLMProvider


class GeminiProvider(PlaceholderLLMProvider):
    def __init__(self, configured: bool = False) -> None:
        super().__init__("Google Gemini", configured)
