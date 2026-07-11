import requests
from config import Config

def send_sms(to, text):
    url = f"{os.getenv('INFOBIP_BASE_URL')}/sms/2/text/advanced"
    headers = {"Authorization": f"App {Config.INFOBIP_API_KEY}", "Content-Type": "application/json"}
    payload = {"messages": [{"from": "BatiSwift", "destinations": [{"to": to}], "text": text}]}
    return requests.post(url, json=payload, headers=headers)
