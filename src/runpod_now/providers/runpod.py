"""RunPod GraphQL API provider implementation."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from typing import Any

import httpx

from runpod_now.models import CloudType, GpuOffer, PodInfo, PortMapping
from runpod_now.providers.base import PodLaunchSpec

RUNPOD_GRAPHQL_ENDPOINT = "https://api.runpod.io/graphql"

# CUDA 12.8 ships with NVIDIA driver 570. Older drivers lack Vulkan features that current DXVK/VKD3D need.
MODERN_DRIVER_CUDA_VERSIONS = ["12.8", "12.9", *(f"13.{minor}" for minor in range(10))]
_CUDA_FILTER = "allowedCudaVersions: [" + ", ".join(f'"{v}"' for v in MODERN_DRIVER_CUDA_VERSIONS) + "]"

QUERY_GPU_TYPES = """
query GpuTypes {
  gpuTypes {
    id
    displayName
    memoryInGb
    communityPrice
    securePrice
    communityCloud
    secureCloud
    commLowest: lowestPrice(input: { gpuCount: 1, secureCloud: false, supportPublicIp: true, CUDA_FILTER }) {
      uninterruptablePrice
      stockStatus
    }
    secLowest: lowestPrice(input: { gpuCount: 1, secureCloud: true, supportPublicIp: true, CUDA_FILTER }) {
      uninterruptablePrice
      stockStatus
    }
  }
}
""".replace("CUDA_FILTER", _CUDA_FILTER)

MUTATION_DEPLOY_POD = """
mutation DeployPod($input: PodFindAndDeployOnDemandInput!) {
  podFindAndDeployOnDemand(input: $input) {
    id
    name
    desiredStatus
    lastStatusChange
    costPerHr
    machine {
      gpuDisplayName
      dataCenterId
      supportPublicIp
    }
    runtime {
      uptimeInSeconds
      ports {
        ip
        isIpPublic
        privatePort
        publicPort
        type
      }
    }
  }
}
"""

QUERY_GET_POD = """
query GetPod($input: PodFilter!) {
  pod(input: $input) {
    id
    name
    desiredStatus
    lastStatusChange
    costPerHr
    machine {
      gpuDisplayName
      dataCenterId
      supportPublicIp
    }
    runtime {
      uptimeInSeconds
      ports {
        ip
        isIpPublic
        privatePort
        publicPort
        type
      }
    }
  }
}
"""

QUERY_LIST_PODS = """
query ListPods {
  myself {
    pods {
      id
      name
      desiredStatus
      lastStatusChange
      costPerHr
      machine {
        gpuDisplayName
        dataCenterId
        supportPublicIp
      }
      runtime {
        uptimeInSeconds
        ports {
          ip
          isIpPublic
          privatePort
          publicPort
          type
        }
      }
    }
  }
}
"""

QUERY_ACCOUNT_BALANCE = """
query AccountBalance {
  myself {
    id
    clientBalance
    currentSpendPerHr
  }
}
"""

QUERY_MYSELF = """
query VerifyAccount {
  myself {
    id
    clientBalance
  }
}
"""

MUTATION_TERMINATE_POD = """
mutation TerminatePod($input: PodTerminateInput!) {
  podTerminate(input: $input)
}
"""


class RunPodApiError(RuntimeError):
    """Raised when RunPod GraphQL API returns an error."""


STOCK_PRIORITY = {
    "high": 0,
    "medium": 1,
    "low": 2,
}

NON_GAMING_GPU_MARKERS = (
    "mig",
    "a100",
    "h100",
    "h200",
    "b200",
    "b100",
    "mi300",
    "mi250",
    "gh200",
    "v100",  # legacy driver branch; Vulkan hangs on the RunPod hosts that still offer it
)


def is_gaming_compatible_gpu(offer: GpuOffer) -> bool:
    """Exclude compute-only / MIG GPU slices that lack NVENC video encoding."""
    combined = f"{offer.display_name} {offer.gpu_id}".lower()
    return not any(marker in combined for marker in NON_GAMING_GPU_MARKERS)


def preference_rank(offer: GpuOffer, preferences: list[str]) -> int:
    disp = offer.display_name.lower()
    gid = offer.gpu_id.lower()
    for idx, raw_pref in enumerate(preferences):
        pref = raw_pref.lower()
        if disp == pref or gid == pref:
            return idx
    for idx, raw_pref in enumerate(preferences):
        pref = raw_pref.lower()
        if disp and (disp in pref or pref in disp):
            return idx
        if gid and (gid in pref or pref in gid):
            return idx
    return len(preferences)


def rank_eligible_gpus_from_offers(
    offers: list[GpuOffer],
    *,
    preferences: list[str],
    max_hourly_price_usd: float,
    min_vram_gb: int,
    cloud_type: CloudType = CloudType.COMMUNITY,
) -> list[GpuOffer]:
    """Return available gaming-compatible GPUs matching constraints, ordered by preference, stock, and price."""
    eligible: list[GpuOffer] = []
    for offer in offers:
        price = offer.price_for(cloud_type)
        if not offer.available or price is None or price <= 0:
            continue
        if not is_gaming_compatible_gpu(offer):
            continue
        if offer.vram_gb < min_vram_gb:
            continue
        if price > max_hourly_price_usd:
            continue
        eligible.append(offer)

    def rank_key(o: GpuOffer) -> tuple[int, int, float]:
        p_idx = preference_rank(o, preferences)
        stock_rank = STOCK_PRIORITY.get((o.stock_status or "").strip().lower(), 3)
        return (p_idx, stock_rank, o.price_for(cloud_type) or 999.0)

    eligible.sort(key=rank_key)
    return eligible


def select_best_gpu_from_offers(
    offers: list[GpuOffer],
    *,
    preferences: list[str],
    max_hourly_price_usd: float,
    min_vram_gb: int,
    cloud_type: CloudType = CloudType.COMMUNITY,
    gpu_override: str | None = None,
) -> GpuOffer:
    """Select the highest-priority available GPU within price and VRAM constraints."""
    if gpu_override:
        needle = gpu_override.strip().lower()
        for offer in offers:
            if needle in (offer.gpu_id.lower(), offer.display_name.lower()):
                return offer
        for offer in offers:
            if needle in offer.display_name.lower() or needle in offer.gpu_id.lower():
                return offer
        raise ValueError(f"Requested GPU not found in RunPod catalog: {gpu_override}")

    eligible = rank_eligible_gpus_from_offers(
        offers,
        preferences=preferences,
        max_hourly_price_usd=max_hourly_price_usd,
        min_vram_gb=min_vram_gb,
        cloud_type=cloud_type,
    )

    if not eligible:
        raise RuntimeError(
            f"No available {cloud_type.value} GPUs found with VRAM >= {min_vram_gb}GB and price <= ${max_hourly_price_usd:.2f}/hr"
        )

    return eligible[0]


class RunPodProvider:
    """RunPod GraphQL client supporting ephemeral disk gaming pods."""

    def __init__(
        self,
        api_key: str,
        *,
        endpoint: str = RUNPOD_GRAPHQL_ENDPOINT,
        http_client: httpx.Client | None = None,
    ) -> None:
        if not api_key:
            raise ValueError("RunPod API key is required (set RUNPOD_API_KEY or provider.api_key in config.yaml)")
        self.api_key = api_key
        self.endpoint = endpoint
        self._client = http_client or httpx.Client(timeout=30.0)
        self._owns_client = http_client is None

    def close(self) -> None:
        if self._owns_client:
            self._client.close()

    def _scrub(self, text: str) -> str:
        return text.replace(self.api_key, "***") if self.api_key else text

    def _graphql(self, query: str, variables: dict[str, Any] | None = None) -> dict[str, Any]:
        headers = {
            "Authorization": f"Bearer {self.api_key}",
            "Content-Type": "application/json",
        }
        try:
            resp = self._client.post(
                self.endpoint,
                headers=headers,
                json={"query": query, "variables": variables or {}},
            )
            resp.raise_for_status()
        except httpx.HTTPError as exc:
            raise RunPodApiError(f"RunPod HTTP error: {self._scrub(str(exc))}") from None
        body = resp.json()
        if body.get("errors"):
            msgs = "; ".join(err.get("message", str(err)) for err in body["errors"])
            raise RunPodApiError(f"RunPod API error: {self._scrub(msgs)}")
        return body.get("data") or {}

    @staticmethod
    def _parse_pod(raw: dict[str, Any]) -> PodInfo:
        machine = raw.get("machine") or {}
        runtime = raw.get("runtime") or {}
        raw_ports = runtime.get("ports") or []

        ports: list[PortMapping] = []
        public_ip: str | None = None
        ssh_port: int | None = None

        for p in raw_ports:
            if not p.get("isIpPublic") or not p.get("ip") or not p.get("publicPort"):
                continue
            mapping = PortMapping(
                private_port=int(p["privatePort"]),
                public_port=int(p["publicPort"]),
                ip=str(p["ip"]),
                protocol=str(p.get("type") or "tcp").lower(),
            )
            ports.append(mapping)
            if public_ip is None:
                public_ip = mapping.ip
            if mapping.private_port == 22 and mapping.protocol == "tcp":
                ssh_port = mapping.public_port
                public_ip = mapping.ip

        raw_uptime = runtime.get("uptimeInSeconds")
        raw_support_pub = machine.get("supportPublicIp")

        return PodInfo(
            pod_id=str(raw["id"]),
            name=str(raw.get("name") or ""),
            provider="runpod",
            status=str(raw.get("desiredStatus") or "UNKNOWN"),
            gpu_name=str(machine.get("gpuDisplayName") or ""),
            hourly_price_usd=float(raw.get("costPerHr") or 0.0),
            datacenter_id=machine.get("dataCenterId"),
            public_ip=public_ip,
            ssh_port=ssh_port,
            last_status_change=str(raw["lastStatusChange"]) if raw.get("lastStatusChange") else None,
            uptime_seconds=int(raw_uptime) if raw_uptime is not None else None,
            supports_public_ip=bool(raw_support_pub) if raw_support_pub is not None else None,
            ports=ports,
        )

    def list_gpu_offers(self, cloud_type: CloudType = CloudType.COMMUNITY) -> list[GpuOffer]:
        data = self._graphql(QUERY_GPU_TYPES)
        offers: list[GpuOffer] = []
        for item in data.get("gpuTypes") or []:
            has_live_stock = "commLowest" in item or "secLowest" in item
            if has_live_stock:
                comm_lp = item.get("commLowest") or {}
                sec_lp = item.get("secLowest") or {}
                active_lp = comm_lp if cloud_type == CloudType.COMMUNITY else sec_lp
                raw_stock = active_lp.get("stockStatus")
                stock_status = str(raw_stock) if raw_stock else None
                is_avail = bool(stock_status)

                comm_raw = (
                    comm_lp["uninterruptablePrice"]
                    if comm_lp.get("uninterruptablePrice") is not None
                    else item.get("communityPrice")
                )
                sec_raw = (
                    sec_lp["uninterruptablePrice"]
                    if sec_lp.get("uninterruptablePrice") is not None
                    else item.get("securePrice")
                )
            else:
                stock_status = None
                is_avail = (
                    bool(item.get("communityCloud"))
                    if cloud_type == CloudType.COMMUNITY
                    else bool(item.get("secureCloud"))
                )
                comm_raw = item.get("communityPrice")
                sec_raw = item.get("securePrice")

            offers.append(
                GpuOffer(
                    gpu_id=str(item["id"]),
                    display_name=str(item.get("displayName") or item["id"]),
                    vram_gb=int(item.get("memoryInGb") or 0),
                    community_price_usd=float(comm_raw) if comm_raw is not None else None,
                    secure_price_usd=float(sec_raw) if sec_raw is not None else None,
                    available=is_avail,
                    stock_status=stock_status,
                )
            )
        return offers

    def list_regional_offers(self, countries: list[str]) -> list[tuple[GpuOffer, CloudType]]:
        """Return GPUs in stock in `countries` for both clouds, each with its countries in the given order.

        Community machines belong to no data center, so a country filter is the only way to find near ones.
        """
        # RunPod answers 500 when one request asks for too many combinations.
        chunks = [
            (cloud, countries[i : i + 6]) for cloud in CloudType for i in range(0, len(countries), 6)
        ]

        def fetch(chunk: tuple[CloudType, list[str]]) -> list[dict[str, Any]]:
            cloud, codes = chunk
            fields = " ".join(
                f'{code}: lowestPrice(input: {{ gpuCount: 1, secureCloud: {str(cloud == CloudType.SECURE).lower()}, '
                f'supportPublicIp: true, countryCode: "{code}", {_CUDA_FILTER} }}) '
                "{ uninterruptablePrice stockStatus }"
                for code in codes
            )
            try:
                data = self._graphql(f"query RegionalStock {{ gpuTypes {{ id displayName memoryInGb {fields} }} }}")
            except RunPodApiError:
                return []
            return data.get("gpuTypes") or []

        found: dict[tuple[str, CloudType], GpuOffer] = {}
        with ThreadPoolExecutor(max_workers=5) as pool:
            for (cloud, codes), items in zip(chunks, pool.map(fetch, chunks)):
                for item in items:
                    for code in codes:
                        stock = item.get(code) or {}
                        price = stock.get("uninterruptablePrice")
                        if not stock.get("stockStatus") or not price:
                            continue
                        offer = found.setdefault(
                            (str(item["id"]), cloud),
                            GpuOffer(
                                gpu_id=str(item["id"]),
                                display_name=str(item.get("displayName") or item["id"]),
                                vram_gb=int(item.get("memoryInGb") or 0),
                                stock_status=str(stock["stockStatus"]),
                            ),
                        )
                        offer.country_codes.append(code)
                        field = "secure_price_usd" if cloud == CloudType.SECURE else "community_price_usd"
                        setattr(offer, field, max(float(price), getattr(offer, field) or 0.0))
        return [(offer, cloud) for (_, cloud), offer in found.items()]

    def get_account_balance(self) -> dict[str, Any]:
        """Fetch live RunPod account balance and active hourly burn rate."""
        data = self._graphql(QUERY_ACCOUNT_BALANCE)
        myself = data.get("myself") or {}
        raw_balance = myself.get("clientBalance")
        raw_spend = myself.get("currentSpendPerHr")
        return {
            "account_id": str(myself.get("id") or ""),
            "balance_usd": float(raw_balance) if raw_balance is not None else None,
            "current_spend_per_hr": float(raw_spend) if raw_spend is not None else 0.0,
        }

    def verify_credentials(self, cloud_type: CloudType = CloudType.COMMUNITY) -> dict[str, Any]:
        """Verify API key validity and return account balance plus GPU availability summary."""
        data = self._graphql(QUERY_MYSELF)
        myself = data.get("myself") or {}
        offers = self.list_gpu_offers(cloud_type=cloud_type)
        avail_count = sum(1 for o in offers if o.available)
        raw_balance = myself.get("clientBalance")
        return {
            "account_id": str(myself.get("id") or ""),
            "balance_usd": float(raw_balance) if raw_balance is not None else None,
            "available_gpus": avail_count,
            "total_gpus": len(offers),
        }

    def select_best_gpu(
        self,
        *,
        preferences: list[str],
        max_hourly_price_usd: float,
        min_vram_gb: int,
        cloud_type: CloudType = CloudType.COMMUNITY,
        gpu_override: str | None = None,
    ) -> GpuOffer:
        """Select the highest-priority available GPU within price and VRAM constraints."""
        offers = self.list_gpu_offers(cloud_type=cloud_type)
        return select_best_gpu_from_offers(
            offers,
            preferences=preferences,
            max_hourly_price_usd=max_hourly_price_usd,
            min_vram_gb=min_vram_gb,
            cloud_type=cloud_type,
            gpu_override=gpu_override,
        )

    def create_pod(self, spec: PodLaunchSpec) -> PodInfo:
        env_list = [{"key": k, "value": str(v)} for k, v in spec.env.items()]
        pod_input: dict[str, Any] = {
            "cloudType": spec.cloud_type.value,
            "gpuCount": 1,
            "volumeInGb": spec.ephemeral_volume_gb,
            "containerDiskInGb": spec.container_disk_gb,
            "gpuTypeId": spec.gpu_id,
            "name": spec.name,
            "imageName": spec.docker_image,
            "ports": spec.ports,
            "volumeMountPath": "/workspace",
            "supportPublicIp": True,
            "startSsh": True,
            "env": env_list,
        }
        if spec.datacenter_id:
            pod_input["dataCenterId"] = spec.datacenter_id
        if spec.country_code:
            pod_input["countryCode"] = spec.country_code
        pod_input["allowedCudaVersions"] = MODERN_DRIVER_CUDA_VERSIONS
        if spec.terminate_after_minutes:
            deadline = datetime.now(timezone.utc) + timedelta(minutes=spec.terminate_after_minutes)
            pod_input["terminateAfter"] = deadline.strftime("%Y-%m-%dT%H:%M:%SZ")
        if spec.network_volume_id:
            pod_input["networkVolumeId"] = spec.network_volume_id

        data = self._graphql(MUTATION_DEPLOY_POD, {"input": pod_input})
        raw_pod = data.get("podFindAndDeployOnDemand")
        if not raw_pod:
            raise RunPodApiError("RunPod did not return pod details after deploy")
        return self._parse_pod(raw_pod)

    def get_pod(self, pod_id: str) -> PodInfo | None:
        data = self._graphql(QUERY_GET_POD, {"input": {"podId": pod_id}})
        raw = data.get("pod")
        if not raw:
            return None
        return self._parse_pod(raw)

    def list_pods(self) -> list[PodInfo]:
        data = self._graphql(QUERY_LIST_PODS)
        pods = (data.get("myself") or {}).get("pods") or []
        return [self._parse_pod(p) for p in pods]

    def terminate_pod(self, pod_id: str) -> bool:
        self._graphql(MUTATION_TERMINATE_POD, {"input": {"podId": pod_id}})
        return True
