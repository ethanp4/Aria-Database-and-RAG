from django.apps import AppConfig


class ChatbotConfig(AppConfig):
    name = 'chatbot'

    def ready(self):
        # ARIA_LLM_PROVIDER=azure needs a safe endpoint and a key before anything is served
        from .providers import check_azure_config
        check_azure_config()
