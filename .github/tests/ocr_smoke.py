"""Check offline English OCR against the running release image with a disposable user."""
import io
import os

import httpx
from PIL import Image, ImageDraw, ImageFont


def main():
    image = Image.new("L", (680, 90), color=255)
    ImageDraw.Draw(image).text((12, 12), "ARKHAM LOCAL CASE", font=ImageFont.load_default(size=48), fill=0)
    encoded = io.BytesIO()
    image.save(encoded, "PNG")
    with httpx.Client(base_url="http://127.0.0.1:8100/api", timeout=45, trust_env=False) as client:
        login = client.post("/auth/jwt/login", data={
            "username": "release-admin@example.org", "password": os.environ["ARKHAM_TEST_OWNER_PASSWORD"],
        })
        login.raise_for_status()
        client.headers["Authorization"] = "Bearer " + login.json()["access_token"]
        health = client.get("/ocr/health")
        health.raise_for_status()
        assert health.json()["tesseract_available"]
        result = client.post("/ocr/upload", files={"file": ("case.png", encoded.getvalue(), "image/png")})
        result.raise_for_status()
        body = result.json()
        assert body["success"] and body["engine"] == "tesseract", body.get("error")
        assert body["text"].strip() == "ARKHAM LOCAL CASE"
    print("Passed authenticated offline OCR on a printed English fixture.")


if __name__ == "__main__":
    main()
