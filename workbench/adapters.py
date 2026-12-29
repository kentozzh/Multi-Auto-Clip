"""Dedicated worker installation points. HTTP clients and original retry loops stay native."""

from contextlib import asynccontextmanager

import httpx

from .quota import Denied


def record(ticket, response):
    try:
        u = response.json()["usage"]
        if isinstance(u, dict):
            ticket.tokens = u.get("total_tokens")
    except (KeyError, TypeError, ValueError, httpx.StreamError, RecursionError):
        pass


def registry_pool(quota):
    from auto_clip.providers.bailian import BailianBackend
    from auto_clip.providers.base import ProviderError
    from auto_clip.providers.registry import ProviderRegistry, ProviderRegistryPool

    @asynccontextmanager
    async def slot(role, remaining):
        try:
            async with quota.ahold(
                "a", "review" if role == "clip_review" else "planning", remaining
            ) as ticket:
                yield lambda response: record(ticket, response)
        except Denied as exc:
            raise ProviderError("Quota admission unavailable", stage=role) from exc

    class Registry(ProviderRegistry):
        def resolve(self, profile, role):
            backend = super().resolve(profile, role)
            if isinstance(backend, BailianBackend):
                backend.http.request_slot = slot
            return backend

    return ProviderRegistryPool(Registry)


def model(quota):
    from clipper.model import QwenModel

    class Limited(QwenModel):
        def _post(self, stage, *args, **kwargs):
            kind = (
                "review"
                if stage in ("Screening", "Review")
                else "window"
                if stage == "Story"
                else "ranking"
            )
            with quota.hold("b", kind) as ticket:
                response = super()._post(stage, *args, **kwargs)
                record(ticket, response)
                return response

    return Limited()
