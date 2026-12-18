# Driver container image for AKS VHD

This repo provides steps to build a container image with all components required for 
Kubernetes Nvidia GPU integration. Run it as a privileged container in the host PID namespace.
It will enter the host mount namespace and install the nvidia drivers, container runtime, 
and associated libraries on the host, validating their functionality

## CUDA driver branches

`driver_config.yml` defines the CUDA flavors each built into their own image: `cuda` (latest
production branch), `cuda_lts` (R580 LTSB) and `cuda_lts_r620` (R620 LTSB, **arm64-only**).
`cuda_lts_r620` exists for **Vera Rubin** (`Standard_ND168isr_VR_NVL72_v7`): R580 predates Rubin
and cannot drive those GPUs. It is kept as a separate flavor so Grace-Blackwell stays on the R580
`aks-gpu-cuda-lts[-arm64]` image while VR uses `aks-gpu-cuda-lts-r620-arm64` — the same pattern as
`grid`/`grid_v20`. It is built only in the `cuda-arm64` CI jobs (NVIDIA publishes no x86_64
fabric-manager redist for R620). **Follow-up:** AgentBaker must point VR SKUs at the
`aks-gpu-cuda-lts-r620-arm64` image (this repo only publishes it).

## GRID driver branches

The GRID images intentionally track different branches from the
[Azure Linux GRID compatibility matrix](https://learn.microsoft.com/azure/virtual-machines/linux/n-series-driver-setup#supported-grid-drivers):

| Configuration | Image | Driver | Azure compatibility |
| --- | --- | --- | --- |
| `grid` | `aks-gpu-grid` | vGPU 19.6 LTS / `580.178.04` | NVadsA10_v5 |
| `grid_v20` | `aks-gpu-grid-v20` | vGPU 20.2 / `595.91.07` | NCv6 RTX PRO 6000 BSE, NCasT4_v3, NVadsA10_v5 |

AgentBaker selects the standard GRID image for its A10 GRID SKUs and the v20 image
for NCv6 RTX PRO 6000 BSE. CUDA driver selection is separate and is unchanged;
the presence of a GRID option for a SKU does not require switching its CUDA
workloads to GRID. The updater checks both upstream `Latest` and `Archive`
releases, but only updates each image within its configured driver branch.

Changing this producer does not update AKS nodes by itself. After the R580 image
is published, AgentBaker must pin its actual MCR tag and constrain Renovate for
`aks/aks-gpu-grid` to R580; existing R595 tags in that repository must not be
selected for the A10 LTS path.

Keeping the R580 option avoids forcing older applications onto R595. For example,
[Isaac Sim 5.1 pins Kit SDK 107.3.3](https://github.com/isaac-sim/IsaacSim/blob/v5.1.0/deps/kit-sdk.packman.xml),
and [upstream reports that this Kit version does not support 59x drivers](https://github.com/isaac-sim/IsaacSim/issues/794#issuecomment-5606456050).
This is not a guarantee for every application: the separate MIG/vGPU identifier
bug in that issue requires a newer Kit version, even with a supported driver.
The exact application workload still needs validation on its target SKU.

## Managed Dalec source tags

The `Dalec source tags` workflow tests pull requests. On a push to `main`, it
creates source tags for each new main-line commit and all five NVIDIA profiles:

| Config profile | Source-tag prefix |
| --- | --- |
| `cuda` | `cuda/v` |
| `cuda_lts` (R580) | `cuda-lts/v` |
| `cuda_lts_r620` (R620, ARM64 only) | `cuda-lts-r620/v` |
| `grid` | `grid/v` |
| `grid_v20` | `grid-v20/v` |

Each tag uses the exact driver version from that commit's `driver_config.yml`
and the full 40-character commit SHA. For example:

```text
cuda-lts-r620/v620.70.10-g<full-commit-sha>
```

Toolkit, script, and other changes get new source tags even when the driver
version stays the same. An R620 driver update changes only R620's version;
the other profiles keep their versions and get the new source SHA. A retry
reuses existing tags at the same commit and never moves a conflicting tag.
The R580 and R620 version checks keep their release lines separate.

Pull requests do not create tags. Tag creation does not build or publish a
managed image, or guarantee an image for every commit. Dalec controls release
selection, checks, and the numeric image `REVISION`; `VERSION` remains the
driver version. The image-tag format stays `v<driver-version>-<revision>`.

## Build
```
docker build -f Dockerfile  --build-arg DRIVER_VERSION=??? -t docker.io/alexeldeib/aks-gpu:latest .
docker push docker.io/alexeldeib/aks-gpu:latest
``` 

#### For DRIVER_VERSION, following versions are known to work :
- 470.82.01
- 510.47.03
- 515.65.01

## Run
```bash
mkdir -p /opt/{actions,gpu}
ctr image pull docker.io/alexeldeib/aks-gpu:latest
ctr run --privileged --net-host --with-ns pid:/proc/1/ns/pid --mount type=bind,src=/opt/gpu,dst=/mnt/gpu,options=rbind --mount type=bind,src=/opt/actions,dst=/mnt/actions,options=rbind -t docker.io/alexeldeib/aks-gpu:latest gpuinstall /entrypoint.sh install
```

or Docker (untested...)
```bash
docker run -it --privileged --net=host --pid=host -v /opt/gpu:/mnt/gpu -v /opt/actions:/mnt/actions --rm docker.io/alexeldeib/aks-gpu:latest install
```

Note the `--with-ns pid:/proc/1/ns/pid` and `--privileged`, as well as the bind mounts, these are key.

## AMD GPU driver image

`Dockerfile.amd` builds an image containing prebuilt `amdgpu-dkms` kernel modules
and firmware for a single kernel. Its inputs come from the `amd` section of
`driver_config.yml`:

| Key | Build arg | Description |
| --- | --- | --- |
| `drivers_version` | `DRIVERS_VERSION` | amdgpu driver release under `${repo_url}/amdgpu/` |
| `kernel_full_version` | `KERNEL_FULL_VERSION` | Exact node kernel (for example `6.8.0-1073-azure`) the modules are built for |
| `repo_url` | `REPO_URL` | AMD package repository root |
| `package_repo_url` | `PACKAGE_REPO_URL` | Optional full apt source override |
| `gpg_key_url` | `GPG_KEY_URL` | Optional apt signing key override |

The base image uses the same registry and Ubuntu version as the NVIDIA image
(`BASEIMG_REGISTRY`, `VERSION`). The image is amd64 only. Modules are placed in
`/opt/lib/modules/<kernel>/` and firmware in `/firmwareDir/updates/amdgpu`.
Because the modules only load on the exact kernel they were built for,
`kernel_full_version` must be updated whenever the node kernel changes.

```
docker build --platform linux/amd64 -f Dockerfile.amd \
  --build-arg KERNEL_FULL_VERSION=6.8.0-1073-azure \
  --build-arg DRIVERS_VERSION=31.70 \
  --build-arg REPO_URL=https://repo.radeon.com \
  -t aks-gpu-amd:latest .
```

or `just buildamd`.

## Fabric manager installation

This repo also includes an installation script for Nvidia's fabric manager component.
There is an existing installation script in the redistributed files, but in the latest
versions some of the filepaths changed and it seems broken. This is a workaround until 
an upstream fix lands. See [fabricmanager.md](./fabricmanager.md) for details.

## Contributing

This project welcomes contributions and suggestions.  Most contributions require you to agree to a
Contributor License Agreement (CLA) declaring that you have the right to, and actually do, grant us
the rights to use your contribution. For details, visit https://cla.opensource.microsoft.com.

When you submit a pull request, a CLA bot will automatically determine whether you need to provide
a CLA and decorate the PR appropriately (e.g., status check, comment). Simply follow the instructions
provided by the bot. You will only need to do this once across all repos using our CLA.

This project has adopted the [Microsoft Open Source Code of Conduct](https://opensource.microsoft.com/codeofconduct/).
For more information see the [Code of Conduct FAQ](https://opensource.microsoft.com/codeofconduct/faq/) or
contact [opencode@microsoft.com](mailto:opencode@microsoft.com) with any additional questions or comments.

## Trademarks

This project may contain trademarks or logos for projects, products, or services. Authorized use of Microsoft 
trademarks or logos is subject to and must follow 
[Microsoft's Trademark & Brand Guidelines](https://www.microsoft.com/en-us/legal/intellectualproperty/trademarks/usage/general).
Use of Microsoft trademarks or logos in modified versions of this project must not cause confusion or imply Microsoft sponsorship.
Any use of third-party trademarks or logos are subject to those third-party's policies.
