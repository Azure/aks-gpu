#!/usr/bin/env bash
set -euox pipefail

source /etc/os-release
source /opt/gpu/config.sh

workdir="$(mktemp -d)"
pushd "$workdir" || exit

NVIDIA_DRIVER_ARCH=$TARGETARCH
if [ $TARGETARCH = "arm64" ]; then
    NVIDIA_DRIVER_ARCH="aarch64"
elif [ $TARGETARCH = "amd64" ]; then
    NVIDIA_DRIVER_ARCH="x86_64"
fi

NVIDIA_FM_ARCH=$TARGETARCH
if [ $TARGETARCH = "arm64" ]; then
    # NVIDIA uses the name "SBSA" for ARM64 platforms for the fabric manager. See https://en.wikipedia.org/wiki/Server_Base_System_Architecture
    NVIDIA_FM_ARCH="sbsa"
elif [ $TARGETARCH = "amd64" ]; then
    NVIDIA_FM_ARCH="x86_64"
fi

if [[ "${DRIVER_KIND}" == "cuda" ]]; then
    RUNFILE="NVIDIA-Linux-${NVIDIA_DRIVER_ARCH}-${DRIVER_VERSION}"
    curl -fsSLO https://us.download.nvidia.com/tesla/${DRIVER_VERSION}/${RUNFILE}.run 
elif [[ "${DRIVER_KIND}" == "grid" ]]; then
    RUNFILE="NVIDIA-Linux-${NVIDIA_DRIVER_ARCH}-${DRIVER_VERSION}-grid-azure"
    curl -fsSLO "${DRIVER_URL}"
else
    echo "Invalid driver kind: ${DRIVER_KIND}"
    exit 1
fi

# download nvidia drivers, move to permanent cache
mv ${RUNFILE}.run /opt/gpu/${RUNFILE}.run
pushd /opt/gpu
# extract runfile, takes some time, so do ahead of time
sh /opt/gpu/${RUNFILE}.run -x
rm /opt/gpu/${RUNFILE}.run
popd

install_fabric_manager () {
    curl -fsSLO https://developer.download.nvidia.com/compute/nvidia-driver/redist/fabricmanager/linux-${NVIDIA_FM_ARCH}/fabricmanager-linux-${NVIDIA_FM_ARCH}-${DRIVER_VERSION}-archive.tar.xz
    tar -xvf fabricmanager-linux-${NVIDIA_FM_ARCH}-${DRIVER_VERSION}-archive.tar.xz
    mv fabricmanager-linux-${NVIDIA_FM_ARCH}-${DRIVER_VERSION}-archive /opt/gpu/fabricmanager-linux-${NVIDIA_FM_ARCH}-${DRIVER_VERSION}
    mv /opt/gpu/fm_run_package_installer.sh /opt/gpu/fabricmanager-linux-${NVIDIA_FM_ARCH}-${DRIVER_VERSION}/sbin/fm_run_package_installer.sh
}

install_imex () {
    # nvidia-imex is the cross-node NVLink (MNNVL / ComputeDomains) coordinator for arm64
    # NVLink-rackscale GPUs (Grace-Blackwell GB200/GB300 and Vera-Rubin VR NVL72). It is NOT
    # in the driver .run or the fabric-manager redist -- it ships only as deb(s) in the CUDA
    # repo. Bundle the version-matched deb(s) into the image; they are installed at node boot
    # (see install.sh configure_nvidia_container_runtime). Resolve filenames from the repo
    # Packages index rather than hard-coding revision suffixes.
    #
    # The package layout differs by driver branch:
    #   * <= R615: a single self-contained nvidia-imex_<DRIVER_VERSION>-* deb.
    #   * R620+:   split into a branch metapackage (nvidia-imex_<branch>-*), the daemon/ctl
    #              binaries (nvidia-imex-direct_<imex-release>-*, pinned via the metapackage's
    #              Depends), and a version-pinned lib (libnvidia-imex1_<DRIVER_VERSION>-*).
    #              All three are bundled.
    # NB: every awk reads to EOF (no early `exit`) -- exiting mid-stream SIGPIPEs curl, which
    # `set -o pipefail` would turn into a build failure. Gate on a flag to keep the first match.
    local repo="https://developer.download.nvidia.com/compute/cuda/repos/ubuntu${VERSION_ID//./}/sbsa"
    local branch="${DRIVER_VERSION%%.*}"
    local packages; packages="$(curl -fsSL "${repo}/Packages")"
    local debs=()

    local legacy
    legacy="$(printf '%s\n' "${packages}" | awk -v p="nvidia-imex_${DRIVER_VERSION}-" '$1=="Filename:" && index($2,p) && !f{print $2; f=1}')"
    if [[ -n "${legacy}" ]]; then
        debs+=("${legacy}")
    else
        local meta direct_ver direct="" lib
        meta="$(printf '%s\n' "${packages}" | awk -v p="nvidia-imex_${branch}-" '$1=="Filename:" && index($2,p) && !f{print $2; f=1}')"
        # pin the exact nvidia-imex-direct version the branch metapackage requires (Depends: ... (= X)).
        # Keep only the first match via an in-awk flag (still reads to EOF -- no `| head` that would
        # SIGPIPE awk under `set -o pipefail`).
        direct_ver="$(printf '%s\n' "${packages}" | awk -v b="nvidia-imex_${branch}-" '
            BEGIN{RS="";FS="\n"}
            { ok=0; v=""
              for(i=1;i<=NF;i++){
                if($i ~ /^Filename:/ && index($i,b)) ok=1
                if($i ~ /^Depends:/ && match($i,/nvidia-imex-direct \(= [^)]+\)/)){ v=substr($i,RSTART,RLENGTH); sub(/.*= /,"",v); sub(/\).*/,"",v) }
              }
              if(ok && v && !done){print v; done=1} }')"
        # Resolve nvidia-imex-direct ONLY against the pinned version -- never an unversioned
        # prefix, which would grab an arbitrary daemon build and silently defeat the pinning.
        if [[ -n "${direct_ver}" ]]; then
            # direct_ver already carries the deb revision (e.g. 2.0.0.rel49-1); the filename is
            # nvidia-imex-direct_<version>_<arch>.deb, so anchor on the trailing '_' after it.
            direct="$(printf '%s\n' "${packages}" | awk -v p="nvidia-imex-direct_${direct_ver}_" '$1=="Filename:" && index($2,p) && !f{print $2; f=1}')"
        fi
        lib="$(printf '%s\n' "${packages}" | awk -v p="libnvidia-imex1_${DRIVER_VERSION}-" '$1=="Filename:" && index($2,p) && !f{print $2; f=1}')"
        # R620+ needs all three debs; baking a partial set yields a non-functional IMEX on the node.
        if [[ -z "${meta}" || -z "${direct}" || -z "${lib}" ]]; then
            echo "incomplete nvidia-imex set for ${DRIVER_VERSION} in ${repo} (meta='${meta}' direct_ver='${direct_ver}' direct='${direct}' lib='${lib}')"
            exit 1
        fi
        debs+=("${meta}" "${direct}" "${lib}")
    fi

    if [[ ${#debs[@]} -eq 0 ]]; then
        echo "nvidia-imex for ${DRIVER_VERSION} not found in ${repo}"
        exit 1
    fi
    local f
    for f in "${debs[@]}"; do
        curl -fsSLO "${repo}/${f#./}"
        mv "$(basename "${f}")" /opt/gpu/
    done
}

# download fabricmanager for nvlink based systems, but skip it on arm64:
# arm64 NVLink-rackscale GPUs (Grace-Blackwell GB200/GB300, Vera-Rubin VR NVL72) use IMEX,
# not a node-local FM.
if [[ "${DRIVER_KIND}" == "cuda" && "${TARGETARCH}" != "arm64" ]]; then
   install_fabric_manager
fi

# download nvidia-imex for nvlink based arm64 systems (Grace-Blackwell GB200/GB300, Vera-Rubin
# VR NVL72): these use IMEX (not a node-local fabric manager) to coordinate cross-node NVLink.
if [[ "${DRIVER_KIND}" == "cuda" && "${TARGETARCH}" == "arm64" ]]; then
   install_imex
fi


# configure nvidia apt repo to cache packages
curl -fsSLO https://nvidia.github.io/libnvidia-container/gpgkey
gpg --dearmor -o aptnvidia.gpg gpgkey
mv aptnvidia.gpg /etc/apt/trusted.gpg.d/aptnvidia.gpg
curl -fsSL https://nvidia.github.io/libnvidia-container/stable/deb/nvidia-container-toolkit.list -o /etc/apt/sources.list.d/nvidia-container-toolkit.list

apt update
chmod 644 /etc/apt/trusted.gpg.d/*

# download nvidia debian packages for nvidia-container-runtime compat
for apt_package in $NVIDIA_PACKAGES; do
    apt-get download ${apt_package}=${NVIDIA_CONTAINER_TOOLKIT_VER}*
    mv ${apt_package}_${NVIDIA_CONTAINER_TOOLKIT_VER}* /opt/gpu
done

popd || exit
rm -r "$workdir"
