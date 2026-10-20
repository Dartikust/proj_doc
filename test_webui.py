import os
import requests
BASE_URL = "https://deepcode.ci.nsu.ru/".rstrip("/")
API_KEY = os.getenv("OPENWEBUI_API_KEY")

response = requests.get(
    f"{BASE_URL}/api/models",
    headers={"Authorization": f"Bearer {API_KEY}"},
    timeout=30,
)

print("HTTP:", response.status_code)
print(response.text)
