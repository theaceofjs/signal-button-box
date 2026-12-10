#!/bin/sh
# Install the pinned signal-cli release and its arm64 native library; setup.sh
# calls this helper. Direct usage on the Pi: ./scripts/install/signal-cli.sh
#
# The official release bundles libsignal only for x86-64 Linux, macOS and
# Windows. On arm64, libsignal falls back to System.loadLibrary("signal_jni"),
# so the matching community build (exquo/signal-libs-build) is installed next
# to the jars and the wrapper puts that directory on java.library.path.
set -eu

VERSION="0.14.10"
SHA256="706a57d9faae7525cf732936efdabf210146e3c83f9e8ae7e4e62f5946121c33"
LIBSIGNAL_VERSION="0.106.1"
LIBSIGNAL_SHA256="993a8ff27d4320864f336fe891320bfc3ce39c513a957a3d81b3cd9e426d190e"
PREFIX="/opt/signal-cli-$VERSION"
WRAPPER="/usr/local/bin/signal-cli"
ARCHIVE="signal-cli-$VERSION.tar.gz"
LIB_ARCHIVE="libsignal_jni.so-v$LIBSIGNAL_VERSION-aarch64-unknown-linux-gnu.tar.gz"
URL="https://github.com/AsamK/signal-cli/releases/download/v$VERSION/$ARCHIVE"
LIB_URL="https://github.com/exquo/signal-libs-build/releases/download/libsignal_v$LIBSIGNAL_VERSION/$LIB_ARCHIVE"

case "$(uname -s):$(uname -m)" in
  Linux:aarch64) ;;
  *)
    echo "signal-cli installation requires Linux arm64." >&2
    exit 1
    ;;
esac

validate() {
  # JVM warnings go to stderr; only stdout carries the version line.
  if ! version_output=$("$WRAPPER" --version); then
    echo "signal-cli did not start; see the error above." >&2
    exit 1
  fi
  if [ "$version_output" != "signal-cli $VERSION" ]; then
    echo "Unexpected signal-cli version: $version_output" >&2
    exit 1
  fi
}

write_wrapper() {
  wrapper_tmp=$(mktemp)
  cat >"$wrapper_tmp" <<EOF
#!/bin/sh
# Installed by Button Box. Keeps the JVM small and loads the arm64 libsignal.
JAVA_OPTS="\${JAVA_OPTS:--Xmx256m} --enable-native-access=ALL-UNNAMED -Djava.library.path=$PREFIX/lib"
export JAVA_OPTS
exec $PREFIX/bin/signal-cli "\$@"
EOF
  sudo install -o root -g root -m 0755 "$wrapper_tmp" "$WRAPPER"
  rm -f "$wrapper_tmp"
}

if ! java -version 2>&1 | grep -q 'version "25'; then
  echo "signal-cli $VERSION needs Java 25 (openjdk-25-jre-headless)." >&2
  exit 1
fi

if [ -x "$PREFIX/bin/signal-cli" ] && [ -f "$PREFIX/lib/libsignal_jni.so" ]; then
  write_wrapper
  validate
  echo "signal-cli $VERSION"
  exit 0
fi

TMP_DIR=$(mktemp -d)
trap 'rm -rf "$TMP_DIR"' EXIT

curl -fL "$URL" -o "$TMP_DIR/$ARCHIVE"
printf '%s  %s\n' "$SHA256" "$TMP_DIR/$ARCHIVE" | sha256sum -c -
curl -fL "$LIB_URL" -o "$TMP_DIR/$LIB_ARCHIVE"
printf '%s  %s\n' "$LIBSIGNAL_SHA256" "$TMP_DIR/$LIB_ARCHIVE" | sha256sum -c -

tar -xzf "$TMP_DIR/$ARCHIVE" -C "$TMP_DIR"
tar -xzf "$TMP_DIR/$LIB_ARCHIVE" -C "$TMP_DIR" libsignal_jni.so
if [ ! -f "$TMP_DIR/signal-cli-$VERSION/lib/libsignal-client-$LIBSIGNAL_VERSION.jar" ]; then
  echo "signal-cli $VERSION does not use libsignal $LIBSIGNAL_VERSION; update the pin." >&2
  exit 1
fi

sudo rm -rf "$PREFIX.tmp"
sudo cp -R "$TMP_DIR/signal-cli-$VERSION" "$PREFIX.tmp"
sudo install -o root -g root -m 0644 "$TMP_DIR/libsignal_jni.so" "$PREFIX.tmp/lib/libsignal_jni.so"
sudo chown -R root:root "$PREFIX.tmp"
sudo rm -rf "$PREFIX"
sudo mv "$PREFIX.tmp" "$PREFIX"
write_wrapper
validate
echo "signal-cli $VERSION"
