#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$SCRIPT_DIR"

LOG_DIR="${SCRIPT_DIR}/logs"
CONTAINER_NAME="${CONTAINER_NAME:-distboxdeb}"
ACTION="build"
DIST="stable"
CLEAN_PURGE=false
ACTION_SET=false

usage() {
	cat <<EOF
Usage: $(basename "$0") [COMMAND] [VERSION] [OPTIONS]

Commands:
  build             Configure and build the Debian Live ISO (default)
  clean             Clean live-build working directories (chroot, binary, .build)
  rebuild           Run clean followed by build

Versions (for build / rebuild):
  stable            Debian Stable
  testing           Debian Testing
  unstable          Debian Unstable
  sid               Debian Sid (alias for unstable)

Options:
  -d, --dist VER    Specify Debian version (stable|testing|unstable|sid)
  --purge, --all    With 'clean' or 'rebuild', also remove cached packages
  -h, --help        Show this help message

Examples:
  ./build.sh build stable
  ./build.sh build testing
  ./build.sh build sid
  ./build.sh --dist unstable rebuild
  ./build.sh clean
  ./build.sh clean --purge
EOF
}

validate_dist() {
	case "$1" in
		stable|testing|unstable|sid) return 0 ;;
		*)
			echo "Error: Invalid version '$1'. Expected one of: stable, testing, unstable, sid." >&2
			exit 1
			;;
	esac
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
			shift
			;;
		stable|testing|unstable|sid)
			DIST="$1"
			shift
			;;
		-d|--dist|--version)
			if [[ $# -lt 2 ]]; then
				echo "Error: '$1' requires a version argument." >&2
				exit 1
			fi
			DIST="$2"
			shift 2
			;;
		--purge|--all)
			CLEAN_PURGE=true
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
mkdir -p "$LOG_DIR"

START_HUMAN="$(date '+%Y-%m-%d %H:%M:%S %Z')"
START_STAMP="$(date '+%Y-%m-%d_%H-%M-%S')"

do_clean() {
	local log_file="${LOG_DIR}/clean_${START_STAMP}.log"
	local clean_args=()
	if [[ "$CLEAN_PURGE" == true ]]; then
		clean_args+=(--purge)
	fi

	echo "=== Clean started at: ${START_HUMAN} ===" | tee "$log_file"
	if run_in_env sudo lb clean "${clean_args[@]}" 2>&1 | tee -a "$log_file"; then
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
	} | tee "$log_file"

	if ! run_in_env env DIST="$DIST" lb config 2>&1 | tee -a "$log_file"; then
		echo "=== Config failed at: $(date '+%Y-%m-%d %H:%M:%S %Z') ===" | tee -a "$log_file" >&2
		exit 1
	fi

	if run_in_env sudo lb build 2>&1 | tee -a "$log_file"; then
		echo "=== Build finished successfully at: $(date '+%Y-%m-%d %H:%M:%S %Z') ===" | tee -a "$log_file"
	else
		echo "=== Build failed at: $(date '+%Y-%m-%d %H:%M:%S %Z') ===" | tee -a "$log_file" >&2
		exit 1
	fi
}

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
