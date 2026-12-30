#!/bin/bash
# Downloads/prepares the external dependencies that are NOT versioned in the
# repository (see .gitignore): ffmpeg-android-maker and the Meta OpenXR SDK.
#
# Run it once after cloning the repo, before scripts/build.sh.
set -e

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT_DIR"

FFMPEG_MAKER_REPO="https://github.com/Javernaut/ffmpeg-android-maker.git"
FFMPEG_MAKER_COMMIT="dd72b161ae5c759fd25a5cab971a3ff710f0bdba"
META_OPENXR_SDK_DIR="sdk/meta-openxr-sdk"
META_OPENXR_SDK_URL="${META_OPENXR_SDK_URL:-}"
META_OPENXR_SDK_SHA256="${META_OPENXR_SDK_SHA256:-}"

# Validate the SDK path and all required SDK pins before cloning/checking out
# FFmpeg or making any network request.
if [ -e "$META_OPENXR_SDK_DIR" ] && {
    [ ! -d "$META_OPENXR_SDK_DIR/Samples/SampleXrFramework" ] ||
    [ ! -d "$META_OPENXR_SDK_DIR/OpenXR" ];
}; then
    echo "❌ ./sdk/meta-openxr-sdk exists but does not contain the expected structure." >&2
    echo "   Move or remove that folder before running ./scripts/setup-deps.sh again." >&2
    exit 1
fi

if [ ! -d "$META_OPENXR_SDK_DIR/Samples/SampleXrFramework" ] ||
   [ ! -d "$META_OPENXR_SDK_DIR/OpenXR" ]; then
    if [ -z "$META_OPENXR_SDK_URL" ] || [ -z "$META_OPENXR_SDK_SHA256" ]; then
        echo "❌ Meta OpenXR SDK is missing. Set META_OPENXR_SDK_URL to an immutable, versioned archive URL and META_OPENXR_SDK_SHA256 to its published SHA-256." >&2
        echo "   Mutable 'latest' URLs and unverified archives are not accepted." >&2
        exit 1
    fi
    case "$META_OPENXR_SDK_URL" in
        *latest*)
            echo "❌ META_OPENXR_SDK_URL must not use a mutable latest URL." >&2
            exit 1
            ;;
    esac
    case "$META_OPENXR_SDK_SHA256" in
        *[!0123456789abcdefABCDEF]*)
            echo "❌ META_OPENXR_SDK_SHA256 must be exactly 64 hexadecimal characters." >&2
            exit 1
            ;;
    esac
    if [ "${#META_OPENXR_SDK_SHA256}" -ne 64 ]; then
        echo "❌ META_OPENXR_SDK_SHA256 must be exactly 64 hexadecimal characters." >&2
        exit 1
    fi
    for tool in curl unzip sha256sum; do
        command -v "$tool" >/dev/null 2>&1 || {
            echo "❌ $tool not found; required for pinned Meta OpenXR SDK setup." >&2
            exit 1
        }
    done
fi

# 1. ffmpeg-android-maker.
if [ -d "ffmpeg-android-maker/.git" ]; then
    actual_ffmpeg_commit="$(git -C ffmpeg-android-maker rev-parse HEAD)"
    if [ "$actual_ffmpeg_commit" != "$FFMPEG_MAKER_COMMIT" ]; then
        echo "❌ ffmpeg-android-maker revision mismatch: expected $FFMPEG_MAKER_COMMIT, found $actual_ffmpeg_commit." >&2
        exit 1
    fi
    if [ -n "$(git -C ffmpeg-android-maker status --porcelain)" ]; then
        echo "❌ ffmpeg-android-maker has local changes; refusing to use an unverified dependency tree." >&2
        exit 1
    fi
    echo "✅ ffmpeg-android-maker pinned revision verified in ./ffmpeg-android-maker"
else
    git clone "$FFMPEG_MAKER_REPO" ffmpeg-android-maker
    git -C ffmpeg-android-maker checkout "$FFMPEG_MAKER_COMMIT"
fi

# 2. Meta OpenXR SDK.
if [ -d "$META_OPENXR_SDK_DIR/Samples/SampleXrFramework" ] &&
   [ -d "$META_OPENXR_SDK_DIR/OpenXR" ]; then
    echo "✅ Meta OpenXR SDK already present in ./sdk/meta-openxr-sdk"
else
    SDK_TMP_DIR="$(mktemp -d "${TMPDIR:-/tmp}/meta-openxr-sdk.XXXXXX")"
    trap 'rm -rf "$SDK_TMP_DIR"' EXIT
    echo "⬇️  Downloading the explicitly pinned Meta OpenXR SDK archive..."
    curl -fL --retry 3 --retry-delay 2 "$META_OPENXR_SDK_URL" -o "$SDK_TMP_DIR/meta-openxr-sdk.zip"
    printf '%s  %s\n' "$META_OPENXR_SDK_SHA256" "$SDK_TMP_DIR/meta-openxr-sdk.zip" | sha256sum --check --status || {
        echo "❌ Meta OpenXR SDK archive SHA-256 mismatch." >&2
        exit 1
    }
    unzip -q "$SDK_TMP_DIR/meta-openxr-sdk.zip" -d "$SDK_TMP_DIR/extracted"
    if [ ! -d "$SDK_TMP_DIR/extracted/Samples/SampleXrFramework" ] ||
       [ ! -d "$SDK_TMP_DIR/extracted/OpenXR" ]; then
        echo "❌ The downloaded archive does not contain the expected Meta OpenXR SDK structure." >&2
        exit 1
    fi
    mkdir -p sdk
    mv "$SDK_TMP_DIR/extracted" "$META_OPENXR_SDK_DIR"
    echo "✅ Meta OpenXR SDK installed in ./sdk/meta-openxr-sdk"
fi

echo "Done."