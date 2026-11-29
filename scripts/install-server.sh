#!/usr/bin/env bash
set -Eeuo pipefail
umask 022

repo=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)
expected_remote=https://github.com/RearmostP/HomeServerDev.git
roleforge_version=0.2.1
roleforge_release=https://github.com/RearmostP/RoleForge/releases/download/v${roleforge_version}
service=home-gallery

die() { printf 'Error: %s\n' "$*" >&2; exit 1; }
step() { printf '\n%s\n' "$*"; }

normalize_repository_remote() {
    local remote=${1%.git}
    case "$remote" in
        https://github.com/RearmostP/HomeServerDev|https://github.com/rearmostp/homeserverdev|\
        git@github.com:RearmostP/HomeServerDev|git@github.com:rearmostp/homeserverdev|\
        ssh://git@github.com/RearmostP/HomeServerDev|ssh://git@github.com/rearmostp/homeserverdev)
            printf '%s\n' "$expected_remote"
            ;;
        *)
            return 1
            ;;
    esac
}

[[ $EUID -ne 0 ]] || die "Run this as a regular user with sudo access."
[[ -t 0 ]] || die "Run from an interactive terminal for server configuration."
[[ -r /etc/os-release ]] || die "Could not detect Debian."
source /etc/os-release
[[ ${ID:-} == debian && ${VERSION_CODENAME:-} =~ ^[a-z]+$ ]] || die "This installer requires Debian."
[[ -f "$repo/server/main.py" && -f "$repo/clients/browser/package-lock.json" ]] ||
    die "Run the installer from the project checkout."
checkout_owner=$(id -un)
[[ $repo != *$'\n'* && $checkout_owner != *$'\n'* ]] ||
    die "The checkout path and owner must not contain newlines."
checkout_remote=$(git -C "$repo" remote get-url origin 2>/dev/null) ||
    die "The checkout must have an origin remote for HomeServerDev."
[[ $(normalize_repository_remote "$checkout_remote") == "$expected_remote" ]] ||
    die "The checkout origin is not the expected HomeServerDev repository."
checkout_branch=$(git -C "$repo" branch --show-current)
[[ -n $checkout_branch ]] || die "The checkout must be on a branch."
checkout_upstream=$(git -C "$repo" rev-parse --abbrev-ref --symbolic-full-name '@{upstream}' 2>/dev/null) ||
    die "The checkout branch must have a configured upstream."
[[ $checkout_upstream == "origin/$checkout_branch" ]] ||
    die "The checkout branch upstream must be origin/$checkout_branch."

case "$(dpkg --print-architecture)" in
    amd64)
        node_arch=x64
        roleforge_wheel="roleforge-${roleforge_version}-cp310-abi3-manylinux_2_34_x86_64.whl"
        ;;
    arm64)
        node_arch=arm64
        roleforge_wheel="roleforge-${roleforge_version}-cp310-abi3-manylinux_2_34_aarch64.whl"
        ;;
    *) die "This installer supports amd64 and arm64." ;;
esac
command -v sudo >/dev/null || die "Install sudo and give your account sudo access."
sudo -v

# Determine installation root from the documented layout: <root>/code/HomeServerDev
# The repo is at <root>/code/HomeServerDev, so root is repo/../..
root=$(cd -- "$repo/../.." && pwd)
[[ $root != / && $root != "$HOME" ]] || die "Installation root appears to be a system or home directory. Choose a dedicated directory (e.g., ~/my-server)."
[[ $root != *$'\n'* ]] || die "The installation root path must not contain newlines."

code_dir="$root/code"
releases_dir="$code_dir/releases"
storage_dir="$root/storage"
config_dir="$storage_dir/config"
state_dir="$storage_dir/state"
data_dir="$storage_dir/data"
dependencies_dir="$root/dependencies"
python_deps_dir="$dependencies_dir/python"
node_deps_dir="$dependencies_dir/node"
frontend_deps_dir="$dependencies_dir/frontend"

# Initialize scratch directory early for any temporary file writes
scratch=$(mktemp -d)
trap 'rm -rf -- "$scratch"' EXIT
fetch() { curl --fail --silent --show-error --location --retry 2 --proto '=https' -o "$2" "$1"; }

# Create or verify the service user and group FIRST, before any permission setup
step "Creating service user and group"
if ! getent passwd "$service" >/dev/null; then
    sudo useradd --system --user-group --no-create-home --shell /usr/sbin/nologin "$service"
fi
service_group=$(id -gn "$service")

step "Creating directory layout under $root"
# Create directories with proper ownership for shared dependencies
# The installer user needs write access to staging areas; final locations are root-owned
sudo install -d -m 0755 "$code_dir" "$releases_dir" "$storage_dir" "$config_dir" "$state_dir" "$data_dir" "$dependencies_dir"
# Create python and frontend deps dirs owned by installer user for staging
sudo install -d -m 0755 -o "$checkout_owner" -g "$checkout_owner" "$python_deps_dir" "$frontend_deps_dir"
# Node.js deps dir is root-owned (installed via sudo)
sudo install -d -m 0755 "$node_deps_dir"
# Create cache directories owned by installer user so pip/npm can write to them
sudo install -d -m 0755 -o "$checkout_owner" -g "$checkout_owner" "$dependencies_dir/pip-cache" "$dependencies_dir/npm-cache"

# Grant the service account traversal access to the installation root using ACLs.
# This avoids changing ownership or group permissions on shared system directories.
# We apply execute-only ACLs for the 'home-gallery' user on each path component
# from the root up to (but not including) /home or /.
step "Granting service traversal access to installation root via ACLs"
if command -v setfacl >/dev/null && command -v getfacl >/dev/null; then
    current="$root"
    while [[ $current != "/" && $current != "/home" ]]; do
        # Check if ACL already exists for the service user
        if ! sudo getfacl "$current" 2>/dev/null | grep -q "^user:$service:.*x"; then
            sudo setfacl -m "u:$service:--x" "$current"
        fi
        current=$(dirname "$current")
    done
    # If root is under /home, also grant access to /home
    if [[ $root == /home/* ]]; then
        if ! sudo getfacl /home 2>/dev/null | grep -q "^user:$service:.*x"; then
            sudo setfacl -m "u:$service:--x" /home
        fi
    fi
else
    # Fallback: if ACLs are not available, require root to be in a supported location
    # that is already accessible (e.g., /opt/home-gallery, /srv/home-gallery)
    # and fail with a clear message for unsupported locations.
    case "$root" in
        /opt/*|/srv/*|/var/lib/*|/usr/local/*)
            # These are standard system locations that can be made accessible
            # via group permissions if needed, but we don't modify them here.
            ;;
        /home/*)
            die "Installation root under /home requires ACL support (setfacl/getfacl). Please install acl package or choose a root under /opt, /srv, /var/lib, or /usr/local."
            ;;
        *)
            die "Unsupported installation root: $root. Supported locations: /opt/*, /srv/*, /var/lib/*, /usr/local/*, or /home/* with ACL support."
            ;;
    esac
fi

gallery_origin=${GALLERY_ORIGIN:-}
if [[ -z $gallery_origin ]] && sudo test -s "$config_dir/gallery.env"; then
    gallery_origin=$(sudo sed -n 's/^GALLERY_ORIGIN=//p' "$config_dir/gallery.env" | head -n 1)
fi
if [[ -z $gallery_origin ]]; then
    read -r -p 'Gallery HTTPS origin (https://home-gallery.<tailnet>.ts.net): ' gallery_origin
fi
python3 - "$gallery_origin" <<'PY'
import sys
from urllib.parse import urlsplit

origin = urlsplit(sys.argv[1])
host = origin.hostname or ""
if (
    origin.scheme != "https"
    or not host
    or origin.netloc.casefold() != host.casefold()
    or origin.path
    or origin.query
    or origin.fragment
    or not host.isascii()
    or host != host.lower()
    or not host.endswith(".ts.net")
):
    raise SystemExit("GALLERY_ORIGIN must be a lowercase HTTPS .ts.net origin without a path or port.")
PY

step "Building the gallery"
sudo install -d -m 0750 -o root -g "$service_group" "$config_dir"
if ! sudo test -s "$config_dir/opaque.env" && sudo test -e "$data_dir/gallery.sqlite3"; then
    die "An existing gallery database requires its original OPAQUE setup. Restore opaque.env before rerunning."
fi
sudo install -d -m 0700 -o "$service" -g "$service_group" "$state_dir"
sudo install -d -m 0700 -o "$service" -g "$service_group" "$data_dir"

if ! sudo test -s "$config_dir/tailscale.env"; then
    read -r -s -p 'Tailscale auth key: ' tailscale_auth_key
    printf '\n'
    [[ -n $tailscale_auth_key ]] || die "A Tailscale auth key is required."
    (umask 077; printf 'TAILSCALE_AUTH_KEY=%s\n' "$tailscale_auth_key" > "$scratch/tailscale.env")
    unset tailscale_auth_key
    sudo install -o root -g "$service_group" -m 0640 "$scratch/tailscale.env" "$config_dir/tailscale.env"
fi
sudo chown root:"$service_group" "$config_dir/tailscale.env"
sudo chmod 0640 "$config_dir/tailscale.env"

# Read or initialize release counter
counter_file="$state_dir/release-counter"
if sudo test -f "$counter_file"; then
    release_counter=$(sudo cat "$counter_file")
else
    release_counter=0
fi

# Get current commit short hash
commit_short=$(git -C "$repo" rev-parse --short HEAD)
release_counter=$((release_counter + 1))
release_name=$(printf '%04d-%s' "$release_counter" "$commit_short")
release="$releases_dir/$release_name"

# Safe retry: if a release directory with this name exists from a failed attempt,
# remove it. The counter is only persisted after successful activation, so an
# existing directory with this counter value must be incomplete.
if [[ -e $release ]]; then
    # Verify it's not the active release (fresh install has no active release)
    if systemctl is-active --quiet "$service" 2>/dev/null; then
        active_working_dir=$(systemctl show --property=WorkingDirectory --value "$service" 2>/dev/null || true)
        active_release=$(dirname -- "$active_working_dir" 2>/dev/null || true)
        if [[ $active_release == "$release" ]]; then
            die "Release $release_name is already active. Cannot reinstall the same version."
        fi
    fi
    step "Removing incomplete release directory from previous failed attempt: $release_name"
    sudo rm -rf -- "$release"
fi

sudo install -d -m 0755 "$release"
sudo chown "$(id -u):$(id -g)" "$release"
# Do NOT create $release/node as a directory; it will be a symlink to shared node
mkdir -p "$release/server" "$release/clients/browser"
cp "$repo"/server/main.py "$release/server/"
cp -R "$repo"/server/gallery "$release/server/"
cp "$repo"/server/{requirements.txt,home-gallery-host-settings.rfg} "$release/server/"
cp "$repo"/clients/browser/{app.js,app.css,auth-form.js,crypto.js,index.html,opaque-server.mjs,package.json,package-lock.json} "$release/clients/browser/"

node_base=https://nodejs.org/dist/latest-v22.x
fetch "$node_base/SHASUMS256.txt" "$scratch/SHASUMS256.txt"
archive=$(awk -v arch="$node_arch" '$2 ~ ("^node-v22[.][0-9]+[.][0-9]+-linux-" arch "[.]tar[.]xz$") { print $2 }' "$scratch/SHASUMS256.txt")
[[ $archive =~ ^node-v22\.[0-9]+\.[0-9]+-linux-(x64|arm64)\.tar\.xz$ ]] || die "Could not identify the Node.js release."
fetch "$node_base/$archive" "$scratch/$archive"
(
    cd "$scratch"
    awk -v archive="$archive" '$2 == archive { print; found=1 } END { if (!found) exit 1 }' SHASUMS256.txt |
        sha256sum --check --strict --status
)
# Install Node.js to shared dependencies directory
sudo tar -xJf "$scratch/$archive" -C "$node_deps_dir" --strip-components=1
sudo chown -hR root:root "$node_deps_dir"
export PATH="$node_deps_dir/bin:$PATH"
# Symlink node into release (not a directory)
ln -s "$node_deps_dir" "$release/node"

# Prepare shared Python environment (keyed by requirements + platform + roleforge)
requirements_key=$(cat "$repo/server/requirements.txt" | sha256sum | awk '{print $1}')
python_version=$(python3 -c 'import sys; print(f"{sys.version_info.major}.{sys.version_info.minor}")')
architecture=$(dpkg --print-architecture)
python_key="${requirements_key}-python${python_version}-${architecture}-roleforge${roleforge_version}"
python_environment="$python_deps_dir/python-$python_key"
if [[ ! -f $python_environment/.home-gallery-complete ]]; then
    # Staging directory is created under python_deps_dir which is owned by installer user
    python_build=$(mktemp -d "$python_deps_dir/.python-${python_key}.XXXXXXXX")
    step "Preparing the shared Python environment for the current requirements"
    python3 -m venv "$python_build/.venv" ||
        die "Could not create the Python virtual environment."
    PIP_CACHE_DIR="$dependencies_dir/pip-cache" \
        "$python_build/.venv/bin/python" -m pip install \
        -r "$repo/server/requirements.txt" ||
        die "Could not install Python requirements."
    roleforge_url="${roleforge_release}/${roleforge_wheel}"
    if ! curl --fail --silent --show-error --location --retry 2 --proto '=https' \
        -o "$python_build/$roleforge_wheel" "$roleforge_url"; then
        die "RoleForge ${roleforge_version} Wheel asset is unavailable: $roleforge_wheel"
    fi
    PIP_CACHE_DIR="$dependencies_dir/pip-cache" \
        "$python_build/.venv/bin/python" -m pip install --no-deps "$python_build/$roleforge_wheel" ||
        die "Could not install the pinned RoleForge wheel."
    "$python_build/.venv/bin/python" -m pip check ||
        die "The Python environment has incompatible dependencies."
    printf '%s\n' "$python_key" > "$python_build/.venv/.home-gallery-complete"
    chmod -R a+rX "$python_build/.venv"
    if [[ -e $python_environment ]]; then
        mv "$python_environment" "$python_environment.incomplete.$(date +%s)"
    fi
    mv "$python_build/.venv" "$python_environment"
    rm -f -- "$python_build/$roleforge_wheel"
    rmdir "$python_build"
    # Final location should be root-owned and readable by service
    sudo chown -hR root:root "$python_environment"
fi
ln -s "$python_environment" "$release/server/.venv"

# Prepare shared frontend dependencies (keyed by lockfile + Node major + architecture)
node_major=$("$node_deps_dir/bin/node" -p 'Number(process.versions.node.split(".")[0])')
browser_dependency_key() {
    python3 - "$1/package.json" "$1/package-lock.json" <<'PY'
import hashlib
import json
import sys

with open(sys.argv[1], encoding="utf-8") as package_file:
    package = json.load(package_file)
dependencies = {
    name: package.get(name, {})
    for name in ("dependencies", "devDependencies", "optionalDependencies", "peerDependencies")
}
digest = hashlib.sha256(json.dumps(dependencies, sort_keys=True).encode())
with open(sys.argv[2], "rb") as lock_file:
    for block in iter(lambda: lock_file.read(1024 * 1024), b""):
        digest.update(block)
print(digest.hexdigest())
PY
}
browser_key=$(browser_dependency_key "$repo/clients/browser")
browser_cache="$frontend_deps_dir/browser-${browser_key}-node${node_major}-${architecture}"
if [[ ! -f $browser_cache/.complete ]]; then
    # Staging directory is created under frontend_deps_dir which is owned by installer user
    # mktemp creates 0700; widen to 0755 so the installer user can traverse during build
    browser_build=$(mktemp -d "$frontend_deps_dir/.browser-${browser_key}.XXXXXXXX")
    chmod 0755 "$browser_build"
    cp "$repo/clients/browser"/{package.json,package-lock.json} "$browser_build/"
    step "Installing browser dependencies for the current lockfiles"
    (cd "$browser_build" && npm ci --no-audit --no-fund --cache "$dependencies_dir/npm-cache") ||
        die "Could not install browser dependencies from package-lock.json."
    printf '%s\n' "$browser_key" > "$browser_build/.complete"
    if [[ -e $browser_cache ]]; then
        mv "$browser_cache" "$browser_cache.incomplete.$(date +%s)"
    fi
    mv "$browser_build" "$browser_cache"
    # Final location should be root-owned and readable by service
    sudo chown -hR root:root "$browser_cache"
fi
browser_modules="$browser_cache/node_modules"
ln -s "$browser_modules" "$release/clients/browser/node_modules"
step "Building the browser client"
(cd "$release/clients/browser" && npm run build) ||
    die "The browser client build failed."

if ! sudo test -s "$config_dir/opaque.env"; then
    # Run the OPAQUE setup snippet from the browser directory where node_modules symlink exists
    # so that Node can resolve @serenity-kit/opaque correctly.
    setup=$(cd "$release/clients/browser" && node --input-type=module <<'JS'
import * as opaque from "@serenity-kit/opaque";
await opaque.ready;
process.stdout.write(opaque.server.createSetup());
JS
)
    [[ $setup =~ ^[A-Za-z0-9_+/=-]+$ ]] || die "Could not generate the OPAQUE setup."
    (umask 077; printf 'OPAQUE_SERVER_SETUP=%s\n' "$setup" > "$scratch/opaque.env")
    sudo install -m 0600 "$scratch/opaque.env" "$config_dir/opaque.env"
fi

sudo chown -hR root:root "$release"
sudo chmod 0755 "$release"

printf 'GALLERY_ORIGIN=%s\n' "$gallery_origin" > "$scratch/gallery.env"
sudo install -m 0600 "$scratch/gallery.env" "$config_dir/gallery.env"

# Render release-specific RoleForge settings with paths under the installation root
cat > "$scratch/home-gallery-host-settings.rfg" <<RFG
@role Tailscale
env_file = "$config_dir/tailscale.env"

connect.settings {
  hostname = "home-gallery"
  auth_key = ""
  state_dir = "$state_dir/tailscale"
}

proxy.settings {
  https = true
  target = "http://127.0.0.1:8000"
  listen_port = 443
}
RFG
sudo install -m 0644 "$scratch/home-gallery-host-settings.rfg" "$release/server/home-gallery-host-settings.rfg"

cat > "$scratch/home-gallery.service" <<UNIT
[Unit]
Description=Home Gallery
After=network-online.target
Wants=network-online.target

[Service]
User=$service
Group=$service_group
WorkingDirectory=$release/server
EnvironmentFile=$config_dir/opaque.env
EnvironmentFile=$config_dir/gallery.env
Environment=GALLERY_TAILSCALE_ROLE=1
Environment=GALLERY_STORAGE_ROOT=$data_dir
Environment=PATH=$node_deps_dir/bin:/usr/local/bin:/usr/bin:/bin
ExecStart=$release/server/.venv/bin/python main.py
Restart=on-failure
UMask=0077
NoNewPrivileges=true
PrivateTmp=true
ProtectHome=read-only
ProtectSystem=strict
ReadWritePaths=$state_dir $data_dir $config_dir
# Filesystem traversal for the service account is granted via ACLs on the
# installation root and its path components (set by installer). BindReadOnlyPaths
# provides additional systemd-level read-only access to the root.
BindReadOnlyPaths=$root

[Install]
WantedBy=multi-user.target
UNIT
sudo install -m 0644 "$scratch/home-gallery.service" /etc/systemd/system/home-gallery.service
sudo systemctl daemon-reload
sudo systemctl enable "$service"
if systemctl is-active --quiet tailscaled.service || systemctl is-enabled --quiet tailscaled.service; then
    step "Stopping any previous system-wide Tailscale service"
fi
if systemctl is-active --quiet tailscaled.service; then
    sudo systemctl stop tailscaled.service
fi
if systemctl is-enabled --quiet tailscaled.service; then
    sudo systemctl disable tailscaled.service
fi
sudo systemctl restart "$service"

step "Checking the gallery"
ready=false
for _ in {1..15}; do
    if curl --noproxy '*' --silent --fail --max-time 2 http://127.0.0.1:8000/ >/dev/null; then
        ready=true
        break
    fi
    sleep 1
done
[[ $ready == true ]] || die "The service did not respond. Inspect: sudo journalctl -u home-gallery -n 50"

# Persist the release counter
printf '%d\n' "$release_counter" > "$scratch/release-counter"
sudo install -o root -g root -m 0644 "$scratch/release-counter" "$counter_file"

cat > "$scratch/update.conf" <<CONFIG
ROOT_PATH=$root
CHECKOUT_PATH=$repo
CHECKOUT_OWNER=$checkout_owner
EXPECTED_REMOTE=$expected_remote
UPSTREAM_REMOTE=origin
UPSTREAM_BRANCH=$checkout_branch
CONFIG
sudo install -o root -g root -m 0644 "$scratch/update.conf" "$config_dir/update.conf"

# Also write a small pointer file at a fixed location so the wrapper can find the config
# without relying on HOME_GALLERY_ROOT env var. The pointer is at /etc/home-gallery/root-path
# and contains the installation root. This is the only file in /etc/home-gallery/.
sudo install -d -m 0755 /etc/home-gallery
printf '%s\n' "$root" > "$scratch/root-path"
sudo install -o root -g root -m 0644 "$scratch/root-path" /etc/home-gallery/root-path

cat > "$scratch/update-version" <<'WRAPPER'
#!/usr/bin/env bash
set -Eeuo pipefail

if [[ $EUID -ne 0 ]]; then
    exec sudo -- /usr/local/bin/update-version "$@"
fi
[[ $# -eq 0 ]] || { printf 'Usage: update-version\n' >&2; exit 2; }

# The config file lives under the installation root's storage/config.
# We find the root via /etc/home-gallery/root-path (written by installer).
root_pointer=/etc/home-gallery/root-path
[[ -r $root_pointer ]] || { printf 'Missing root pointer: %s\n' "$root_pointer" >&2; exit 1; }
root=$(cat "$root_pointer")
root=$(printf '%s' "$root" | tr -d '\n\r')
[[ -n $root && -d $root ]] || { printf 'Invalid root path in %s: %s\n' "$root_pointer" "$root" >&2; exit 1; }

config="$root/storage/config/update.conf"
[[ -r $config ]] || { printf 'Missing updater configuration: %s\n' "$config" >&2; exit 1; }

# Validate that the config's ROOT_PATH matches the root pointer
config_root=$(sed -n 's/^ROOT_PATH=//p' "$config")
config_root=$(printf '%s' "$config_root" | tr -d '\n\r')
if [[ $config_root != "$root" ]]; then
    printf 'Configuration ROOT_PATH (%s) does not match root pointer (%s)\n' "$config_root" "$root" >&2
    exit 1
fi

checkout=$(sed -n 's/^CHECKOUT_PATH=//p' "$config")
[[ -n $root && -n $checkout && -f "$checkout/scripts/update-server.sh" ]] || {
    printf 'Saved HomeServerDev root, checkout, or updater is unavailable.\n' >&2
    exit 1
}
exec /bin/bash "$checkout/scripts/update-server.sh" --config "$config" --root "$root"
WRAPPER
sudo install -d -o root -g root -m 0755 /usr/local/bin
sudo install -o root -g root -m 0755 "$scratch/update-version" /usr/local/bin/update-version

printf '\nOpen the gallery from the tailnet: %s/\n' "$gallery_origin"
printf 'Routine updates: sudo update-version\n'
printf 'Service logs: sudo journalctl -u home-gallery -f\n'
