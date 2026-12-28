from langchain_openai import ChatOpenAI

DEFAULT_MODEL = "gpt-6.3-astra"


def chat_model() -> ChatOpenAI:
    return ChatOpenAI(model=DEFAULT_MODEL, output_version="responses/v1")
