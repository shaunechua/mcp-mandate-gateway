"""Minimal x402 facilitator service for Avalanche Fuji."""

from __future__ import annotations

import os
from typing import Any

from fastapi import FastAPI
from x402 import x402Facilitator
from x402.mechanisms.evm import FacilitatorWeb3Signer
from x402.mechanisms.evm.exact import register_exact_evm_facilitator


FUJI_NETWORK = "eip155:43113"
FUJI_RPC_URL = "https://api.avax-test.network/ext/bc/C/rpc"


def create_app(
    *,
    facilitator_private_key: str,
    rpc_url: str = FUJI_RPC_URL,
) -> FastAPI:
    """Create a Fuji-only facilitator without performing a transaction."""
    signer = FacilitatorWeb3Signer(
        private_key=facilitator_private_key,
        rpc_url=rpc_url,
    )
    facilitator = x402Facilitator()
    register_exact_evm_facilitator(
        facilitator,
        signer,
        networks=FUJI_NETWORK,
        eip6492_allowed_factories=[],
    )

    app = FastAPI(title="Mandate Gateway Facilitator", version="0.1.0")
    app.state.facilitator = facilitator

    @app.get("/health")
    async def health() -> dict[str, str]:
        return {"status": "ok", "network": FUJI_NETWORK}

    @app.get("/supported")
    async def supported() -> Any:
        return facilitator.get_supported()

    return app


def create_app_from_env() -> FastAPI:
    """Create the service from validated environment configuration."""
    private_key = os.getenv("FACILITATOR_PRIVATE_KEY")
    if not private_key:
        raise RuntimeError("FACILITATOR_PRIVATE_KEY is required")

    return create_app(
        facilitator_private_key=private_key,
        rpc_url=os.getenv("FUJI_RPC_URL", FUJI_RPC_URL),
    )


app = create_app_from_env() if os.getenv("FACILITATOR_PRIVATE_KEY") else None