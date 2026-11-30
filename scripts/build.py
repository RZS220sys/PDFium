# wgodot-changes::file
import argparse
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import tarfile
import time
import zipfile


ROOT = Path(__file__).resolve().parent.parent
SOURCE = ROOT / "source"
CACHE = ROOT / ".local-build"
WORKSPACE = CACHE / "workspace"
PDFIUM = WORKSPACE / "pdfium"
DEPOT = CACHE / "depot_tools"
UPSTREAM = json.loads((ROOT / "upstream.json").read_text(encoding="utf-8"))
TARGETS = ("windows-x64", "android-arm64")


def digest(data):
    return hashlib.sha256(data).hexdigest()


def archive_tree_digest(archive):
    # Gitiles timestamps every archive at request time. Verify its source tree,
    # including executable bits and symlink destinations, instead of tar metadata.
    entries = []
    for entry in sorted(archive.getmembers(), key=lambda item: item.name):
        if entry.isdir():
            continue
        if entry.isfile():
            payload = digest(archive.extractfile(entry).read())
            kind = "file"
        elif entry.issym():
            payload = entry.linkname
            kind = "symlink"
        else:
            raise RuntimeError(f"Unexpected source archive entry: {entry.name}")
        entries.append([entry.name, kind, entry.mode & 0o111, payload])
    return digest(json.dumps(entries, separators=(",", ":")).encode())


def write_changed(path, data):
    if path.is_file() and path.read_bytes() == data:
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)


def run(command, cwd=ROOT, capture=False):
    command = [str(part) for part in command]
    print("+ " + subprocess.list2cmdline(command), flush=True)
    # Windows command scripts need cmd.exe; arguments are fixed build paths.
    if os.name == "nt" and command[0].endswith(".bat"):
        command = [os.environ["COMSPEC"], "/d", "/c", *command]
    result = subprocess.run(command, cwd=cwd, check=True, text=True,
                            stdout=subprocess.PIPE if capture else None)
    return result.stdout


def gclient_config(target):
    solution = {
        "name": "pdfium",
        # The vendored tree is authoritative. gclient only manages its DEPS.
        "url": None,
        "managed": False,
        "deps_file": "DEPS",
        "custom_vars": {"checkout_configuration": "minimal"},
        "custom_hooks": [{"name": "test_fonts"}],
    }
    target_os = ["android"] if target == "android-arm64" else ["win"]
    return f"solutions = [{solution!r}]\ntarget_os = {target_os!r}\n"


def dependency_key(target):
    inputs = (SOURCE / "DEPS").read_bytes()
    inputs += UPSTREAM["depot_tools_revision"].encode()
    inputs += UPSTREAM["depot_tools_tree_sha256"].encode()
    inputs += gclient_config(target).encode()
    return digest(inputs)


def source_entries():
    # Git already stores identities for committed/staged files. Do not read and
    # hash the whole source tree again just to decide which inputs changed.
    entries = {}
    tracked = run(["git", "ls-files", "--stage", "-z", "--", "source"], capture=True)
    for record in tracked.split("\0"):
        if not record:
            continue
        metadata, path = record.split("\t", 1)
        mode, identity, stage = metadata.split()
        if stage != "0":
            raise RuntimeError(f"Resolve the source conflict before building: {path}")
        entries[path.removeprefix("source/")] = f"{mode}:{identity}"
    changed = run(["git", "diff", "--name-only", "-z", "--", "source"], capture=True)
    untracked = run(["git", "ls-files", "--others", "--exclude-standard", "-z", "--", "source"], capture=True)
    for path in (changed + untracked).split("\0"):
        if not path:
            continue
        relative = path.removeprefix("source/")
        local = ROOT / path
        if not local.is_file():
            entries.pop(relative, None)
            continue
        info = local.stat()
        entries[relative] = f"worktree:{info.st_mtime_ns}:{info.st_size}"
    return entries


def keys(target):
    # A changed runner image may contain a changed MSVC/Windows SDK toolchain.
    image = os.environ.get("ImageVersion", "local")
    prefix = f"pdfium-v1-{target}"
    dependencies = dependency_key(target)
    revision = os.environ.get("GITHUB_SHA") or run(["git", "rev-parse", "HEAD"], capture=True).strip()
    values = {
        "dependency_prefix": f"{prefix}-deps-",
        # Seed the Git-identity source index from older dependency snapshots once.
        "dependency_key": f"{prefix}-deps-{dependencies}-source-index-v2",
        "object_prefix": f"{prefix}-objects-{image}-{dependencies}-",
        "object_key": f"{prefix}-objects-{image}-{dependencies}-{revision}",
        "object_family": f"{prefix}-objects-",
    }
    output = os.environ.get("GITHUB_OUTPUT")
    if output:
        with open(output, "a", encoding="utf-8") as stream:
            for key, value in values.items():
                stream.write(f"{key}={value}\n")
    print(json.dumps(values, indent=2))


def environment():
    os.environ["PATH"] = str(DEPOT) + os.pathsep + os.environ["PATH"]
    os.environ["DEPOT_TOOLS_UPDATE"] = "0"
    os.environ["DEPOT_TOOLS_WIN_TOOLCHAIN"] = "0"
    os.environ["DEPOT_TOOLS_METRICS"] = "0"
    os.environ["PYTHONDONTWRITEBYTECODE"] = "1"


def bootstrap_depot():
    revision = UPSTREAM["depot_tools_revision"]
    marker = DEPOT / ".pinned-revision"
    if marker.is_file() and marker.read_text() == revision:
        return
    archive = CACHE / f"depot_tools-{revision}.tar.gz"
    CACHE.mkdir(parents=True, exist_ok=True)
    if not archive.is_file():
        run(["curl", "--fail", "--location", "--retry", "3", "--output", archive,
             "https://chromium.googlesource.com/chromium/tools/depot_tools/"
             f"+archive/{revision}.tar.gz"])
    with tarfile.open(archive) as package:
        actual = archive_tree_digest(package)
        if actual != UPSTREAM["depot_tools_tree_sha256"]:
            raise RuntimeError(f"Upstream depot_tools source tree hash mismatch: {actual}")
        # This directory is solely the downloaded toolchain, never the owner checkout.
        if DEPOT.exists():
            shutil.rmtree(DEPOT)
        package.extractall(DEPOT, filter="data")
    marker.write_text(revision)


def overlay_source():
    manifest = WORKSPACE / "vendored-files.json"
    previous = json.loads(manifest.read_text()) if manifest.is_file() else {}
    if isinstance(previous, list):
        previous = dict.fromkeys(previous)
    current = source_entries()
    for relative, identity in current.items():
        destination = PDFIUM / relative
        if previous.get(relative) != identity or not destination.is_file():
            write_changed(destination, (SOURCE / relative).read_bytes())
            shutil.copymode(SOURCE / relative, destination)
    # Remove only files previously copied from our own source snapshot.
    for relative in set(previous) - set(current):
        path = (PDFIUM / relative).resolve()
        if not path.is_relative_to(PDFIUM.resolve()):
            raise RuntimeError(f"Invalid cached source path: {relative}")
        path.unlink(missing_ok=True)
    write_changed(manifest, json.dumps(current).encode())


def prepare(target):
    bootstrap_depot()
    overlay_source()
    write_changed(WORKSPACE / ".gclient", gclient_config(target).encode())
    marker = WORKSPACE / ".synced-dependencies"
    wanted = dependency_key(target)
    if marker.is_file() and marker.read_text() == wanted:
        print("Reusing synchronized upstream dependencies and toolchains.")
        return
    gclient = DEPOT / ("gclient.bat" if os.name == "nt" else "gclient")
    run([gclient, "sync", "--no-history", "--jobs", "8"], cwd=WORKSPACE)
    marker.write_text(wanted)


def replace_marked_line(code, originals, replacement):
    lines = code.splitlines(keepends=True)
    matches = [index for index, line in enumerate(lines)
               if any(value in line for value in (*originals, replacement))]
    if len(matches) != 1:
        raise RuntimeError(f"Upstream override changed; review the patch for {originals!r}.")
    index = matches[0]
    line = lines[index]
    for original in originals:
        line = line.replace(original, replacement)
    if index > 0 and lines[index - 1].strip() == "# wgodot-changes::begin":
        lines[index] = line
    else:
        indent = line[:len(line) - len(line.lstrip())]
        lines[index] = (indent + "# wgodot-changes::begin\n" + line
                        + indent + "# wgodot-changes::end\n")
    return "".join(lines)


def windows_args():
    vswhere = Path(os.environ["ProgramFiles(x86)"]) / "Microsoft Visual Studio/Installer/vswhere.exe"
    installations = json.loads(run(
        [vswhere, "-latest", "-version", "[17.0,19.0)", "-products", "*",
         "-requires", "Microsoft.VisualStudio.Component.VC.Tools.x86.x64", "-format", "json"],
        capture=True,
    ))
    if not installations:
        raise RuntimeError("The Windows runner needs Visual Studio 2022 or 2026 C++ tools.")
    installation = installations[0]["installationPath"]
    studio_version = installations[0]["catalog"]["productLineVersion"]
    sdk = Path(os.environ["ProgramFiles(x86)"]) / "Windows Kits/10"
    versions = [path.name for path in (sdk / "Include").glob("10.*")
                if (path / "um/windows.h").is_file()
                and (sdk / "Lib" / path.name / "um/x64/kernel32.lib").is_file()]
    version = max(versions, key=lambda item: tuple(map(int, item.split("."))))
    os.environ["GYP_MSVS_OVERRIDE_PATH"] = installation
    os.environ["PDFIUM_WINDOWS_SDK_VERSION"] = version
    # Chromium pins its private toolchain SDK even when GN selects a public SDK.
    # Keep vcvarsall consistent with the SDK actually installed on this runner.
    setup = PDFIUM / "build/toolchain/win/setup_toolchain.py"
    original = "args.append(SDK_VERSION)"
    replacement = 'args.append(os.environ.get("PDFIUM_WINDOWS_SDK_VERSION", SDK_VERSION))'
    code = setup.read_text(encoding="utf-8")
    write_changed(setup, replace_marked_line(code, (original,), replacement).encode())
    # Use the system runtime directories, as Chromium does for local installs.
    # GN requires a string here and drops empty arguments on Windows.
    studio_config = PDFIUM / "build/config/win/visual_studio_version.gni"
    code = studio_config.read_text(encoding="utf-8")
    runtime_dirs = ";".join((Path(os.environ["SystemRoot"]) / name).as_posix()
                            for name in ("System32", "SysWOW64"))
    runtime_assignment = f"visual_studio_runtime_dirs = {json.dumps(runtime_dirs)}"
    code = replace_marked_line(code, ("visual_studio_runtime_dirs = []", 'visual_studio_runtime_dirs = ""'), runtime_assignment)
    write_changed(studio_config, code.encode())
    # Chromium's private SDK has newer NTDDI constants than the public runner.
    # Use the installed SDK's own API level instead of an undefined identifier.
    sdk_config = PDFIUM / "build/config/win/BUILD.gn"
    code = sdk_config.read_text(encoding="utf-8")
    write_changed(sdk_config, replace_marked_line(code, ("NTDDI_VERSION=NTDDI_WIN11_BR",),
                                                "NTDDI_VERSION=WDK_NTDDI_VERSION").encode())
    os.environ["SOURCE_DATE_EPOCH"] = run(["git", "show", "-s", "--format=%ct", "HEAD"], capture=True).strip()
    values = {
        "visual_studio_path": Path(installation).as_posix(),
        "visual_studio_version": studio_version,
        "windows_sdk_path": sdk.as_posix(),
        "windows_sdk_version": version,
        "wdk_path": sdk.as_posix(),
        "compute_build_timestamp": "//build_overrides/build_timestamp.py",
    }
    return "".join(f"{key} = {json.dumps(value)}\n" for key, value in values.items())


def restore_source_times(output):
    # A fresh Actions checkout changes timestamps. Keep unchanged inputs older
    # than their cached object files, even when the dependency cache is older.
    state_path = output / "source-times.json"
    previous = json.loads(state_path.read_text()) if state_path.is_file() else {}
    current = {}
    for relative, identity in source_entries().items():
        copied = PDFIUM / relative
        old = previous.get(relative)
        modified = old[1] if old and old[0] == identity else time.time_ns()
        os.utime(copied, ns=(modified, modified))
        current[relative] = [identity, modified]
    return state_path, current


def build(target):
    output = CACHE / "output" / target
    output.mkdir(parents=True, exist_ok=True)
    state_path, state = restore_source_times(output)
    arguments = (ROOT / "config/common.gn").read_text()
    arguments += (ROOT / f"config/{target}.gn").read_text()
    if target == "windows-x64":
        arguments += windows_args()
    write_changed(output / "args.gn", arguments.encode())
    suffix = ".exe" if os.name == "nt" else ""
    gn = PDFIUM / "buildtools" / ("win" if os.name == "nt" else "linux64") / f"gn{suffix}"
    ninja = PDFIUM / "third_party/ninja" / f"ninja{suffix}"
    run([gn, "gen", output, "--fail-on-unused-args"], cwd=PDFIUM)
    try:
        run([ninja, "-C", output, "-j", str(os.cpu_count() or 2), "pdfium"], cwd=PDFIUM)
    finally:
        # Retain progress from interrupted/failed compiles as well as successes.
        write_changed(state_path, json.dumps(state).encode())


def package(target):
    output = CACHE / "output" / target
    files = []
    if target == "windows-x64":
        files += [(output / "pdfium.dll", "bin/pdfium.dll"),
                  (output / "pdfium.dll.lib", "lib/pdfium.dll.lib")]
    else:
        files.append((output / "libpdfium.so", "lib/libpdfium.so"))
    for path in (PDFIUM / "public").rglob("*.h"):
        files.append((path, "include/" + path.relative_to(PDFIUM / "public").as_posix()))
    files += [(PDFIUM / "LICENSE", "LICENSE"), (output / "args.gn", "args.gn")]
    for directory, subdirs, names in os.walk(PDFIUM / "third_party"):
        subdirs[:] = [name for name in subdirs if name not in (".git", ".cipd", "__pycache__")]
        for name in names:
            upper = name.upper()
            if upper.startswith(("LICENSE", "COPYING", "NOTICE")) or upper in ("COPYRIGHT", "FTL.TXT"):
                path = Path(directory) / name
                if path.is_file():
                    files.append((path, "licenses/" + path.relative_to(PDFIUM / "third_party").as_posix()))
    metadata = dict(UPSTREAM)
    metadata.update(target=target, repository=os.environ.get("GITHUB_REPOSITORY", "local"),
                    build_commit=os.environ.get("GITHUB_SHA", "local"),
                    run_id=os.environ.get("GITHUB_RUN_ID", "local"))
    destination = ROOT / "dist"
    destination.mkdir(exist_ok=True)
    archive = destination / f"pdfium-{target}.zip"
    with zipfile.ZipFile(archive, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=9) as bundle:
        for path, name in sorted(files, key=lambda item: item[1]):
            bundle.write(path, name)
        bundle.writestr("BUILD.json", json.dumps(metadata, indent=2) + "\n")
    checksum = digest(archive.read_bytes())
    (destination / f"{archive.name}.sha256").write_text(f"{checksum}  {archive.name}\n")
    print(f"Packaged {archive.name}: {archive.stat().st_size:,} bytes, SHA256 {checksum}")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("command", choices=("keys", "prepare", "build", "package"))
    parser.add_argument("target", choices=TARGETS)
    args = parser.parse_args()
    environment()
    commands = {"keys": keys, "prepare": prepare, "build": build, "package": package}
    commands[args.command](args.target)


if __name__ == "__main__":
    main()
