"""Tests for RunPod GraphQL API provider (GPU ranking, ephemeral pod deploy, ports, terminate)."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

import httpx
import pytest

from runpod_now.models import CloudType
from runpod_now.providers.base import PodLaunchSpec
from runpod_now.providers.runpod import RunPodApiError, RunPodProvider


def _mock_client(handler) -> httpx.Client:
    return httpx.Client(transport=httpx.MockTransport(handler))


def test_select_best_gpu_respects_preferences_budget_and_vram() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "data": {
                    "gpuTypes": [
                        {
                            "id": "RTX 4090",
                            "displayName": "NVIDIA GeForce RTX 4090",
                            "memoryInGb": 24,
                            "communityPrice": 0.69,
                            "securePrice": 0.79,
                            "communityCloud": True,
                            "secureCloud": True,
                        },
                        {
                            "id": "RTX 4000 Ada",
                            "displayName": "NVIDIA RTX 4000 Ada Generation",
                            "memoryInGb": 20,
                            "communityPrice": 0.34,
                            "securePrice": 0.44,
                            "communityCloud": True,
                            "secureCloud": True,
                        },
                        {
                            "id": "RTX 3090",
                            "displayName": "NVIDIA GeForce RTX 3090",
                            "memoryInGb": 24,
                            "communityPrice": 0.29,
                            "securePrice": 0.46,
                            "communityCloud": True,
                            "secureCloud": True,
                        },
                    ]
                }
            },
        )

    provider = RunPodProvider("rpa_test", http_client=_mock_client(handler))
    best = provider.select_best_gpu(
        preferences=["NVIDIA RTX 4000 Ada Generation", "NVIDIA GeForce RTX 3090"],
        max_hourly_price_usd=0.50,
        min_vram_gb=16,
        cloud_type=CloudType.COMMUNITY,
    )
    # RTX 4090 exceeds $0.50; RTX 4000 Ada ranks higher than 3090 by preference
    assert best.gpu_id == "RTX 4000 Ada"


def test_create_ephemeral_pod_and_parse_ports() -> None:
    captured_input: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        captured_input.update(body["variables"]["input"])
        return httpx.Response(
            200,
            json={
                "data": {
                    "podFindAndDeployOnDemand": {
                        "id": "pod_xyz789",
                        "name": "runpod-now-test",
                        "desiredStatus": "RUNNING",
                        "costPerHr": 0.34,
                        "machine": {
                            "gpuDisplayName": "NVIDIA RTX 4000 Ada Generation",
                            "dataCenterId": "EU-RO-1",
                        },
                        "runtime": {
                            "ports": [
                                {
                                    "ip": "203.0.113.10",
                                    "isIpPublic": True,
                                    "privatePort": 22,
                                    "publicPort": 31022,
                                    "type": "tcp",
                                },
                                {
                                    "ip": "203.0.113.10",
                                    "isIpPublic": True,
                                    "privatePort": 47990,
                                    "publicPort": 31990,
                                    "type": "tcp",
                                },
                            ]
                        },
                    }
                }
            },
        )

    provider = RunPodProvider("rpa_test", http_client=_mock_client(handler))
    pod = provider.create_pod(
        PodLaunchSpec(
            name="runpod-now-test",
            gpu_id="RTX 4000 Ada",
            docker_image="ghcr.io/user/runpod-now:latest",
            ephemeral_volume_gb=120,
            network_volume_id=None,
            datacenter_id="EU-RO-1",
            env={"IDLE_TIMEOUT_MINUTES": "15"},
            terminate_after_minutes=270,
        )
    )

    assert "networkVolumeId" not in captured_input
    assert captured_input["volumeInGb"] == 120
    kill_at = datetime.strptime(captured_input["terminateAfter"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    assert timedelta(minutes=268) < kill_at - datetime.now(timezone.utc) <= timedelta(minutes=270)
    assert "47995/tcp" in captured_input["ports"]
    assert pod.pod_id == "pod_xyz789"
    assert pod.public_ip == "203.0.113.10"
    assert pod.ssh_port == 31022
    web_ui = pod.get_public_port(47990, "tcp")
    assert web_ui is not None and web_ui.public_port == 31990


def test_graphql_error_raises() -> None:
    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"errors": [{"message": "Insufficient funds"}]})

    provider = RunPodProvider("rpa_test", http_client=_mock_client(handler))
    with pytest.raises(RunPodApiError, match="Insufficient funds"):
        provider.list_pods()
