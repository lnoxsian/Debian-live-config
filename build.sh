#!/usr/bin/env bash
set -euo pipefail

ORIG_PWD="$(pwd)"
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$SCRIPT_DIR"

LOG_DIR="${SCRIPT_DIR}/logs"
CONTAINER_NAME="${CONTAINER_NAME:-distboxdeb}"
ACTION="build"
DIST="stable"
DIST_EXPLICIT=false
CLEAN_PURGE=false
ACTION_SET=false
OUTPUT_ISO=""
MIRROR="http://deb.debian.org/debian/"
SECURITY_MIRROR="http://security.debian.org/"
USE_DOCKER=false
BOOTSTRAP=false
FORWARD_ARGS=()

usage() {
	cat <<EOF
Usage: $(basename "$0") [COMMAND] [VERSION] [OPTIONS]

Commands:
  build             Configure and build the Debian Live ISO (default)
  clean             Clean live-build working directories (chroot, binary, .build)
  rebuild           Run clean followed by build

Versions (for build / rebuild):
  oldstable         Debian Oldstable (old-stable also accepted)
  stable            Debian Stable
  testing           Debian Testing
  unstable          Debian Unstable
  sid               Debian Sid (alias for unstable)
  <codename>        Debian release codename (e.g. bullseye, bookworm, trixie, forky)

Options:
  -d, --dist VER    Specify Debian version or codename
  -m, --mirror URL  Use a custom Debian archive mirror (default: http://deb.debian.org/debian/)
  --security-mirror URL
                    Use a custom Debian security mirror (default: http://security.debian.org/)
  -o, --output FILE Output .iso file path (default: live-image-amd64.hybrid.iso)
  --docker          Run the command inside the Docker Compose builder container
  --bootstrap       Install required build dependencies via apt-get
  --purge, --all    With 'clean' or 'rebuild', also remove cached packages
  -h, --help        Show this help message

Examples:
  ./build.sh --bootstrap
  ./build.sh build stable
  ./build.sh build oldstable
  ./build.sh build bookworm
  ./build.sh build trixie -m https://ftp.us.debian.org/debian/
  ./build.sh build trixie -o debian-trixie-xfce.iso
  ./build.sh build trixie --docker
  ./build.sh build sid
  ./build.sh --dist unstable rebuild
  ./build.sh clean
  ./build.sh clean --purge
EOF
}

normalize_dist() {
	case "$1" in
		old-stable) echo "oldstable" ;;
		*) echo "$1" ;;
	esac
}

validate_dist() {
	case "$1" in
		oldstable|stable|testing|unstable|sid|bullseye|bookworm|trixie|forky|duke) return 0 ;;
		*)
			if [[ "$DIST_EXPLICIT" == true && "$1" =~ ^[a-z][a-z0-9-]*$ ]]; then
				return 0
			fi
			echo "Error: Invalid version '$1'. Expected oldstable, stable, testing, unstable, sid, or a Debian codename (e.g. bookworm, trixie)." >&2
			exit 1
			;;
	esac
}

validate_mirror() {
	local label="$1"
	local url="$2"
	if [[ ! "$url" =~ ^https?:// && ! "$url" =~ ^ftp:// ]]; then
		echo "Error: Invalid ${label} '${url}'. Expected an http://, https://, or ftp:// URL." >&2
		exit 1
	fi
}

normalize_mirror() {
	local url="${1%/}"
	echo "${url}/"
}

run_in_env() {
	if command -v lb >/dev/null 2>&1; then
		"$@"
	elif command -v distrobox >/dev/null 2>&1; then
		distrobox enter "$CONTAINER_NAME" -- "$@"
	else
		echo "Error: Neither 'lb' nor 'distrobox' was found in PATH." >&2
		exit 1
	fi
}

while [[ $# -gt 0 ]]; do
	case "$1" in
		build|clean|rebuild)
			ACTION="$1"
			ACTION_SET=true
			FORWARD_ARGS+=("$1")
			shift
			;;
		oldstable|old-stable|stable|testing|unstable|sid|bullseye|bookworm|trixie|forky|duke)
			DIST="$(normalize_dist "$1")"
			FORWARD_ARGS+=("$1")
			shift
			;;
		-d|--dist|--version)
			if [[ $# -lt 2 ]]; then
				echo "Error: '$1' requires a version argument." >&2
				exit 1
			fi
			DIST="$(normalize_dist "$2")"
			DIST_EXPLICIT=true
			FORWARD_ARGS+=("$1" "$2")
			shift 2
			;;
		-m|--mirror)
			if [[ $# -lt 2 ]]; then
				echo "Error: '$1' requires a mirror URL." >&2
				exit 1
			fi
			MIRROR="$(normalize_mirror "$2")"
			FORWARD_ARGS+=("$1" "$2")
			shift 2
			;;
		--mirror=*)
			MIRROR="$(normalize_mirror "${1#*=}")"
			FORWARD_ARGS+=("$1")
			shift
			;;
		--security-mirror)
			if [[ $# -lt 2 ]]; then
				echo "Error: '$1' requires a security mirror URL." >&2
				exit 1
			fi
			SECURITY_MIRROR="$(normalize_mirror "$2")"
			FORWARD_ARGS+=("$1" "$2")
			shift 2
			;;
		--security-mirror=*)
			SECURITY_MIRROR="$(normalize_mirror "${1#*=}")"
			FORWARD_ARGS+=("$1")
			shift
			;;
		-o|--output)
			if [[ $# -lt 2 ]]; then
				echo "Error: '$1' requires an output file path." >&2
				exit 1
			fi
			OUTPUT_ISO="$2"
			FORWARD_ARGS+=("$1" "$2")
			shift 2
			;;
		--docker)
			USE_DOCKER=true
			shift
			;;
		--bootstrap)
			BOOTSTRAP=true
			FORWARD_ARGS+=("$1")
			shift
			;;
		--purge|--all)
			CLEAN_PURGE=true
			FORWARD_ARGS+=("$1")
			shift
			;;
		-h|--help)
			usage
			exit 0
			;;
		*)
			echo "Error: Unknown argument '$1'." >&2
			usage >&2
			exit 1
			;;
	esac
done

validate_dist "$DIST"
validate_mirror "mirror URL" "$MIRROR"
validate_mirror "security mirror URL" "$SECURITY_MIRROR"

if [[ "$USE_DOCKER" == true ]]; then
	if ! command -v docker >/dev/null 2>&1; then
		echo "Error: 'docker' was not found in PATH." >&2
		exit 1
	fi
	exec docker compose run --rm builder ./build.sh "${FORWARD_ARGS[@]}"
fi
mkdir -p "$LOG_DIR"

START_HUMAN="$(date '+%Y-%m-%d %H:%M:%S %Z')"
START_STAMP="$(date '+%Y-%m-%d_%H-%M-%S')"

BOOTSTRAP_PACKAGES=(
	bash
	ca-certificates
	curl
	debootstrap
	dosfstools
	git
	gnupg
	grub-efi-amd64-bin
	grub-pc-bin
	isolinux
	live-build
	mtools
	procps
	squashfs-tools
	sudo
	syslinux-common
	xorriso
	xz-utils
)

do_bootstrap() {
	local log_file="${LOG_DIR}/bootstrap_${START_STAMP}.log"
	local apt_prefix=()

	if ! command -v apt-get >/dev/null 2>&1; then
		echo "Error: 'apt-get' was not found in PATH. '--bootstrap' requires a Debian/Ubuntu host (or use '--docker')." >&2
		exit 1
	fi

	if [[ "${EUID}" -ne 0 ]]; then
		if ! command -v sudo >/dev/null 2>&1; then
			echo "Error: Must run as root or have 'sudo' installed to bootstrap dependencies." >&2
			exit 1
		fi
		apt_prefix=(sudo)
	fi

	echo "=== Bootstrap started at: ${START_HUMAN} ===" | tee "$log_file"
	if "${apt_prefix[@]}" apt-get update 2>&1 | tee -a "$log_file" \
		&& "${apt_prefix[@]}" env DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends "${BOOTSTRAP_PACKAGES[@]}" 2>&1 | tee -a "$log_file"; then
		echo "=== Bootstrap finished successfully at: $(date '+%Y-%m-%d %H:%M:%S %Z') ===" | tee -a "$log_file"
	else
		echo "=== Bootstrap failed at: $(date '+%Y-%m-%d %H:%M:%S %Z') ===" | tee -a "$log_file" >&2
		exit 1
	fi
}

do_clean() {
	local log_file="${LOG_DIR}/clean_${START_STAMP}.log"
	local clean_args=()
	if [[ "$CLEAN_PURGE" == true ]]; then
		clean_args+=(--purge)
	fi

	echo "=== Clean started at: ${START_HUMAN} ===" | tee "$log_file"
	if run_in_env sudo lb clean "${clean_args[@]}" 2>&1 | tee -a "$log_file"; then
		rm -f "${SCRIPT_DIR}"/wget-log*
		echo "=== Clean finished successfully at: $(date '+%Y-%m-%d %H:%M:%S %Z') ===" | tee -a "$log_file"
	else
		echo "=== Clean failed at: $(date '+%Y-%m-%d %H:%M:%S %Z') ===" | tee -a "$log_file" >&2
		exit 1
	fi
}

do_build() {
	local log_file="${LOG_DIR}/build_${DIST}_${START_STAMP}.log"

	{
		echo "=== Build started at: ${START_HUMAN} ==="
		echo "=== Target Debian version: ${DIST} ==="
		echo "=== Debian mirror: ${MIRROR} ==="
		echo "=== Debian security mirror: ${SECURITY_MIRROR} ==="
	} | tee "$log_file"

	if ! run_in_env env DIST="$DIST" MIRROR="$MIRROR" SECURITY_MIRROR="$SECURITY_MIRROR" lb config 2>&1 | tee -a "$log_file"; then
		echo "=== Config failed at: $(date '+%Y-%m-%d %H:%M:%S %Z') ===" | tee -a "$log_file" >&2
		exit 1
	fi

	if run_in_env sudo lb build 2>&1 | tee -a "$log_file"; then
		if [[ -n "$OUTPUT_ISO" ]]; then
			local target_iso="$OUTPUT_ISO"
			if [[ "$target_iso" != /* ]]; then
				target_iso="${ORIG_PWD}/${target_iso}"
			fi
			mkdir -p "$(dirname "$target_iso")"
			mv -f "${SCRIPT_DIR}/live-image-amd64.hybrid.iso" "$target_iso"
			echo "=== Output ISO saved to: ${target_iso} ===" | tee -a "$log_file"
		fi
		echo "=== Build finished successfully at: $(date '+%Y-%m-%d %H:%M:%S %Z') ===" | tee -a "$log_file"
	else
		echo "=== Build failed at: $(date '+%Y-%m-%d %H:%M:%S %Z') ===" | tee -a "$log_file" >&2
		exit 1
	fi
}

if [[ "$BOOTSTRAP" == true ]]; then
	do_bootstrap
	if [[ "$ACTION_SET" == false ]]; then
		exit 0
	fi
fi

case "$ACTION" in
	clean)
		do_clean
		;;
	build)
		do_build
		;;
	rebuild)
		do_clean
		do_build
		;;
esac
