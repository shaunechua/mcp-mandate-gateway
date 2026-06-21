import asyncio
import base64
import json

import httpx


CARD_API_URL = "https://card.straitsx.ai/sandbox/cardapi/issue_card"

REQUEST_BODY = {
    "amount_sgd": 5,
    "cardholder_name": "Shaune Chua",
}


def decode_base64_json(encoded_value: str) -> dict:
    # Base64 values sometimes omit padding.
    padding = "=" * (-len(encoded_value) % 4)
    decoded_bytes = base64.b64decode(encoded_value + padding)
    return json.loads(decoded_bytes.decode("utf-8"))


async def main() -> None:
    async with httpx.AsyncClient(timeout=30) as client:
        response = await client.post(
            CARD_API_URL,
            json=REQUEST_BODY,
        )

    print("HTTP status:", response.status_code)

    if response.status_code != 402:
        print("Response:", response.text)
        raise RuntimeError("Expected HTTP 402 Payment Required")

    encoded_requirement = response.headers.get("PAYMENT-REQUIRED")

    if not encoded_requirement:
        print("Response headers:")
        for name, value in response.headers.items():
            print(f"{name}: {value}")

        print("Response body:", response.text)
        raise RuntimeError("PAYMENT-REQUIRED header is missing")

    payment_requirement = decode_base64_json(encoded_requirement)

    print("Decoded PAYMENT-REQUIRED:")
    print(json.dumps(payment_requirement, indent=2))


if __name__ == "__main__":
    asyncio.run(main())