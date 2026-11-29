import sys
from types import SimpleNamespace

import pytest

from maestro_worker_python import health


def _initialized_torch(cuda_version="12.4", sm_count=30):
    return SimpleNamespace(
        version=SimpleNamespace(cuda=cuda_version),
        cuda=SimpleNamespace(
            is_initialized=lambda: True,
            current_device=lambda: 0,
            get_device_properties=lambda _device: SimpleNamespace(multi_processor_count=sm_count),
        ),
    )


@pytest.fixture
def nvml_host(monkeypatch):
    lifecycle = []
    monkeypatch.setattr(health.pynvml, "nvmlInit", lambda: lifecycle.append("init"))
    monkeypatch.setattr(health.pynvml, "nvmlShutdown", lambda: lifecycle.append("shutdown"))
    monkeypatch.setattr(health.pynvml, "nvmlSystemGetDriverVersion", lambda: "610.12")
    monkeypatch.setattr(health.pynvml, "nvmlSystemGetCudaDriverVersion_v2", lambda: 13030)
    monkeypatch.setattr(health.pynvml, "nvmlDeviceGetCount", lambda: 0)
    monkeypatch.setattr(health.pynvml, "nvmlDeviceIsMigDeviceHandle", lambda _device: False)
    monkeypatch.setattr(health.pynvml, "nvmlDeviceGetUUID", lambda device: device)
    monkeypatch.setattr(
        health,
        "_run_nvidia_smi",
        lambda *_args: pytest.fail("nvidia-smi fallback should not run"),
    )
    monkeypatch.delenv("CUDA_MPS_ACTIVE_THREAD_PERCENTAGE", raising=False)
    monkeypatch.delenv("CUDA_MPS_PINNED_DEVICE_MEM_LIMIT", raising=False)
    monkeypatch.setattr(health.settings, "worker_name", None)
    monkeypatch.setattr(health.settings, "worker_version", None)
    monkeypatch.delitem(sys.modules, "torch", raising=False)
    return lifecycle


def test_collect_health_metadata_reports_nvml_gpu_and_visible_mig(monkeypatch, nvml_host):
    def mig_device(_device, index):
        if index in {0, 2}:
            return f"mig-{index}"
        raise health.pynvml.NVMLError(health.pynvml.NVML_ERROR_NOT_FOUND)

    monkeypatch.setattr(health.pynvml, "nvmlDeviceGetCount", lambda: 1)
    monkeypatch.setattr(health.pynvml, "nvmlDeviceGetHandleByIndex", lambda _index: "gpu-0")
    monkeypatch.setattr(health.pynvml, "nvmlDeviceGetName", lambda _device: "NVIDIA H100")
    monkeypatch.setattr(
        health.pynvml,
        "nvmlDeviceGetCudaComputeCapability",
        lambda _device: (9, 0),
    )
    monkeypatch.setattr(health.pynvml, "nvmlDeviceGetMaxMigDeviceCount", lambda _device: 3)
    monkeypatch.setattr(health.pynvml, "nvmlDeviceGetMigDeviceHandleByIndex", mig_device)
    monkeypatch.setattr(
        health.pynvml,
        "nvmlDeviceGetAttributes",
        lambda device: {
            "mig-0": SimpleNamespace(
                gpuInstanceSliceCount=1,
                computeInstanceSliceCount=1,
                memorySizeMB=10240,
            ),
            "mig-2": SimpleNamespace(
                gpuInstanceSliceCount=3,
                computeInstanceSliceCount=1,
                memorySizeMB=40960,
            ),
        }[device],
    )
    monkeypatch.setattr(health.settings, "worker_name", "separator-a")
    monkeypatch.setattr(health.settings, "worker_version", "git-abc123")
    monkeypatch.setitem(sys.modules, "torch", SimpleNamespace(version=SimpleNamespace(cuda="12.4")))

    assert health.collect_health_metadata() == {
        "worker": {"name": "separator-a", "version": "git-abc123"},
        "hardware": {
            "nvidia_driver_version": "610.12",
            "cuda": {
                "driver_supported_version": "13.3",
                "torch_build_version": "12.4",
            },
            "gpus": [{"model": "NVIDIA H100", "sm_version": "sm_90"}],
            "partitioning": {
                "method": "mig",
                "visible_partition_count": 2,
                "visible_partitions": [
                    {
                        "gpu_instance_slice_count": 1,
                        "compute_instance_slice_count": 1,
                        "memory_size_mb": 10240,
                    },
                    {
                        "gpu_instance_slice_count": 3,
                        "compute_instance_slice_count": 1,
                        "memory_size_mb": 40960,
                    },
                ],
            },
        },
    }
    assert nvml_host == ["init", "shutdown"]


def test_collect_health_metadata_detects_directly_visible_mig_device(monkeypatch, nvml_host):
    monkeypatch.setattr(health.pynvml, "nvmlDeviceGetCount", lambda: 1)
    monkeypatch.setattr(health.pynvml, "nvmlDeviceGetHandleByIndex", lambda _index: "mig-0")
    monkeypatch.setattr(health.pynvml, "nvmlDeviceIsMigDeviceHandle", lambda _device: True)
    monkeypatch.setattr(health.pynvml, "nvmlDeviceGetName", lambda _device: "NVIDIA H100 MIG")
    monkeypatch.setattr(
        health.pynvml,
        "nvmlDeviceGetCudaComputeCapability",
        lambda _device: (9, 0),
    )
    monkeypatch.setattr(
        health.pynvml,
        "nvmlDeviceGetMaxMigDeviceCount",
        lambda _device: pytest.fail("a MIG handle must not be treated as a parent"),
    )
    monkeypatch.setattr(
        health.pynvml,
        "nvmlDeviceGetAttributes",
        lambda _device: SimpleNamespace(
            gpuInstanceSliceCount=3,
            computeInstanceSliceCount=1,
            memorySizeMB=40960,
        ),
    )

    metadata = health.collect_health_metadata()

    assert metadata["hardware"]["partitioning"] == {
        "method": "mig",
        "visible_partition_count": 1,
        "visible_partitions": [
            {
                "gpu_instance_slice_count": 3,
                "compute_instance_slice_count": 1,
                "memory_size_mb": 40960,
            }
        ],
    }
    assert nvml_host == ["init", "shutdown"]


def test_collect_health_metadata_keeps_mig_detection_when_attributes_fail(monkeypatch, nvml_host):
    def attributes(_device):
        raise health.pynvml.NVMLError(health.pynvml.NVML_ERROR_NOT_SUPPORTED)

    monkeypatch.setattr(health.pynvml, "nvmlDeviceGetCount", lambda: 1)
    monkeypatch.setattr(health.pynvml, "nvmlDeviceGetHandleByIndex", lambda _index: "mig-0")
    monkeypatch.setattr(health.pynvml, "nvmlDeviceIsMigDeviceHandle", lambda _device: True)
    monkeypatch.setattr(health.pynvml, "nvmlDeviceGetName", lambda _device: None)
    monkeypatch.setattr(
        health.pynvml,
        "nvmlDeviceGetCudaComputeCapability",
        lambda _device: (9, 0),
    )
    monkeypatch.setattr(health.pynvml, "nvmlDeviceGetAttributes", attributes)

    metadata = health.collect_health_metadata()

    assert metadata["hardware"]["partitioning"] == {
        "method": "mig",
        "visible_partition_count": 1,
        "visible_partitions": [
            {
                "gpu_instance_slice_count": None,
                "compute_instance_slice_count": None,
                "memory_size_mb": None,
            }
        ],
    }
    assert nvml_host == ["init", "shutdown"]


@pytest.mark.parametrize("label", ["CUDA Version", "CUDA UMD Version"])
def test_collect_health_metadata_falls_back_for_cuda_driver_version(monkeypatch, nvml_host, label):
    def cuda_driver_version():
        raise health.pynvml.NVMLError(health.pynvml.NVML_ERROR_FUNCTION_NOT_FOUND)

    monkeypatch.setattr(health.pynvml, "nvmlSystemGetCudaDriverVersion_v2", cuda_driver_version)
    monkeypatch.setattr(
        health,
        "_run_nvidia_smi",
        lambda *args: f"{label} : 13.3\n" if args == ("-q",) else None,
    )

    metadata = health.collect_health_metadata()

    assert metadata["hardware"]["nvidia_driver_version"] == "610.12"
    assert metadata["hardware"]["cuda"] == {
        "driver_supported_version": "13.3",
        "torch_build_version": None,
    }
    assert nvml_host == ["init", "shutdown"]


def test_collect_health_metadata_keeps_partial_nvml_results(monkeypatch, nvml_host):
    def driver_version():
        raise health.pynvml.NVMLError(health.pynvml.NVML_ERROR_UNKNOWN)

    def model(_device):
        raise health.pynvml.NVMLError(health.pynvml.NVML_ERROR_UNKNOWN)

    def mig_count(_device):
        raise health.pynvml.NVMLError(health.pynvml.NVML_ERROR_NOT_SUPPORTED)

    monkeypatch.setattr(health.pynvml, "nvmlSystemGetDriverVersion", driver_version)
    monkeypatch.setattr(health.pynvml, "nvmlDeviceGetCount", lambda: 1)
    monkeypatch.setattr(health.pynvml, "nvmlDeviceGetHandleByIndex", lambda _index: "gpu-0")
    monkeypatch.setattr(health.pynvml, "nvmlDeviceGetName", model)
    monkeypatch.setattr(
        health.pynvml,
        "nvmlDeviceGetCudaComputeCapability",
        lambda _device: (8, 9),
    )
    monkeypatch.setattr(health.pynvml, "nvmlDeviceGetMaxMigDeviceCount", mig_count)

    metadata = health.collect_health_metadata()

    assert metadata["hardware"]["nvidia_driver_version"] is None
    assert metadata["hardware"]["cuda"]["driver_supported_version"] == "13.3"
    assert metadata["hardware"]["gpus"] == [{"model": None, "sm_version": "sm_89"}]
    assert metadata["hardware"]["partitioning"] is None
    assert nvml_host == ["init", "shutdown"]


def test_collect_health_metadata_degrades_without_nvidia(monkeypatch, nvml_host):
    def init():
        raise health.pynvml.NVMLError(health.pynvml.NVML_ERROR_LIBRARY_NOT_FOUND)

    monkeypatch.setattr(health.pynvml, "nvmlInit", init)
    monkeypatch.setattr(health, "_run_nvidia_smi", lambda *_args: None)
    assert health.collect_health_metadata() == {
        "worker": {"name": None, "version": None},
        "hardware": {
            "nvidia_driver_version": None,
            "cuda": {
                "driver_supported_version": None,
                "torch_build_version": None,
            },
            "gpus": [],
            "partitioning": None,
        },
    }
    assert nvml_host == []


def test_collect_health_metadata_reports_configured_mps_limits(monkeypatch, nvml_host):
    monkeypatch.setenv("CUDA_MPS_ACTIVE_THREAD_PERCENTAGE", "50")
    monkeypatch.setenv("CUDA_MPS_PINNED_DEVICE_MEM_LIMIT", "0=11517M")
    monkeypatch.setitem(sys.modules, "torch", _initialized_torch())

    metadata = health.collect_health_metadata()

    assert metadata["hardware"]["partitioning"] == {
        "method": "mps",
        "configured_active_thread_percentage": 50,
        "configured_pinned_device_memory_limit": "0=11517M",
        "observed_sm_count": 30,
        "partition_count": None,
    }
    assert nvml_host == ["init", "shutdown"]


def test_collect_health_metadata_detects_mps_from_memory_limit(monkeypatch, nvml_host):
    monkeypatch.setenv("CUDA_MPS_ACTIVE_THREAD_PERCENTAGE", "invalid")
    monkeypatch.setenv("CUDA_MPS_PINNED_DEVICE_MEM_LIMIT", "0=11517M")
    monkeypatch.setitem(
        sys.modules,
        "torch",
        SimpleNamespace(
            cuda=SimpleNamespace(
                is_initialized=lambda: False,
                current_device=lambda: pytest.fail("health must not initialize CUDA"),
            )
        ),
    )

    metadata = health.collect_health_metadata()

    assert metadata["hardware"]["partitioning"] == {
        "method": "mps",
        "configured_active_thread_percentage": None,
        "configured_pinned_device_memory_limit": "0=11517M",
        "observed_sm_count": None,
        "partition_count": None,
    }
    assert nvml_host == ["init", "shutdown"]


def test_cached_health_refreshes_torch_metadata_without_reprobing_host(monkeypatch, nvml_host):
    health._get_host_metadata.cache_clear()
    monkeypatch.setenv("CUDA_MPS_ACTIVE_THREAD_PERCENTAGE", "50")

    first = health.get_health_metadata()
    monkeypatch.setitem(sys.modules, "torch", _initialized_torch("12.6", 30))
    second = health.get_health_metadata()

    assert first["hardware"]["cuda"]["torch_build_version"] is None
    assert first["hardware"]["partitioning"]["observed_sm_count"] is None
    assert second["hardware"]["cuda"]["torch_build_version"] == "12.6"
    assert second["hardware"]["partitioning"]["observed_sm_count"] == 30
    assert nvml_host == ["init", "shutdown"]
    health._get_host_metadata.cache_clear()


def _gpus(monkeypatch, *gpus: tuple[str, tuple[int, int]]):
    """Make NVML report one device per (model, compute capability), with no MIG children."""
    monkeypatch.setattr(health.pynvml, "nvmlDeviceGetCount", lambda: len(gpus))
    monkeypatch.setattr(health.pynvml, "nvmlDeviceGetHandleByIndex", lambda index: index)
    monkeypatch.setattr(health.pynvml, "nvmlDeviceGetName", lambda index: gpus[index][0])
    monkeypatch.setattr(health.pynvml, "nvmlDeviceGetCudaComputeCapability", lambda index: gpus[index][1])
    monkeypatch.setattr(health.pynvml, "nvmlDeviceGetMaxMigDeviceCount", lambda _index: 0)


def test_runtime_identity_flattens_an_mps_client(monkeypatch, nvml_host):
    _gpus(monkeypatch, ("NVIDIA L4", (8, 9)))
    monkeypatch.setenv("CUDA_MPS_ACTIVE_THREAD_PERCENTAGE", "25")
    monkeypatch.setenv("CUDA_MPS_PINNED_DEVICE_MEM_LIMIT", "0=5000M")
    monkeypatch.setitem(sys.modules, "torch", _initialized_torch(sm_count=15))

    assert health._runtime_identity(health.collect_health_metadata()) == {
        "gpu_model": "NVIDIA L4",
        "gpu_sm_version": "sm_89",
        "gpu_partitioning": "mps",
        "gpu_mps_active_thread_percentage": 25,
        "gpu_mps_pinned_mem_limit": "0=5000M",
        "gpu_mps_observed_sm_count": 15,
        "gpu_mig_slice_count": None,
    }


def test_runtime_identity_reports_the_size_of_the_one_visible_mig_partition(monkeypatch, nvml_host):
    _gpus(monkeypatch, ("NVIDIA H100 MIG 3g.40gb", (9, 0)))
    monkeypatch.setattr(health.pynvml, "nvmlDeviceIsMigDeviceHandle", lambda _device: True)
    monkeypatch.setattr(
        health.pynvml,
        "nvmlDeviceGetAttributes",
        lambda _device: SimpleNamespace(gpuInstanceSliceCount=3, computeInstanceSliceCount=3, memorySizeMB=40192),
    )

    identity = health._runtime_identity(health.collect_health_metadata())

    assert identity["gpu_partitioning"] == "mig"
    assert identity["gpu_mig_slice_count"] == 3


def test_runtime_identity_joins_distinct_models_of_several_gpus(monkeypatch, nvml_host):
    _gpus(monkeypatch, ("NVIDIA L4", (8, 9)), ("NVIDIA L4", (8, 9)), ("NVIDIA A100", (8, 0)))

    identity = health._runtime_identity(health.collect_health_metadata())

    assert identity["gpu_model"] == "NVIDIA L4, NVIDIA A100"
    assert identity["gpu_sm_version"] == "sm_89, sm_80"


def test_runtime_identity_of_a_cpu_host_keeps_every_key_unknown(monkeypatch, nvml_host):
    identity = health._runtime_identity(health.collect_health_metadata())

    assert set(identity.values()) == {None}


def test_runtime_identity_keys_fit_sentrys_tag_key_limit(monkeypatch, nvml_host):
    identity = health._runtime_identity(health.collect_health_metadata())

    assert max(len(key) for key in identity) <= 32
