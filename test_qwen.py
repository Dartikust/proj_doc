import os
import requests
BASE_URL = "https://deepcode.ci.nsu.ru/".rstrip("/")
API_KEY = os.environ["OPENWEBUI_API_KEY"]

response = requests.post(
    f"{BASE_URL}/api/chat/completions",
    headers={
        "Authorization": f"Bearer {API_KEY}",
        "Content-Type": "application/json",
    },
    json={
        "model": "Qwen3.8-27B",
        "messages": [
            {
                "role": "user",
                "content": (
                    "Верни JSON с полями number и amount. "
                    "Текст: договор КС-2024/674-П на сумму "
                    "680250 рублей."
                ),
            }
        ],
        "temperature": 0,
    },
    timeout=180,
)

print("HTTP:", response.status_code)
print(response.text)
response.raise_for_status()
