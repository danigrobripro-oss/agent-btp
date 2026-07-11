import anthropic
from config import Config

client = anthropic.Anthropic(api_key=Config.ANTHROPIC_API_KEY)

def get_ai_response(user_text):
    message = client.messages.create(
        model="claude-3-5-sonnet-20241022",
        max_tokens=500,
        system="Tu es BatiSwift, expert BTP.",
        messages=[{"role": "user", "content": user_text}]
    )
    return message.content[0].text
