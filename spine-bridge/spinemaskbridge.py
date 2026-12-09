#!/usr/bin/env python3
"""Constrained Chrome Native Messaging host for Spine Mask Tool.

No arbitrary file-system reads or writes, command execution, shell strings, or
network calls are accepted. All output goes to a new SpineMaskResults folder.
Native Messaging frames are unsigned 32-bit little-endian length + UTF-8 JSON.
"""
import base64
import hashlib
import fnmatch
import json
import math
import os
from pathlib import Path
import platform
import re
import shlex
import shutil
import struct
import subprocess
import sys
import tempfile
import time
import uuid

MAX_FRAME = 900_000
CHUNK = 96_000
MAX_PROJECT = 32 * 1024 * 1024
MAX_OUTPUT = 128 * 1024 * 1024
MAX_FILES = 80
KINDS = {".json", ".spine", ".skel"}
IMAGES = {".png", ".jpg", ".jpeg", ".webp"}
session = None
stage = None
binary_import = None
resize_save_stage = None


def recv():
    head = sys.stdin.buffer.read(4)
    if not head:
        return None
    if len(head) != 4:
        raise ValueError("short native message")
    length = struct.unpack("<I", head)[0]
    if length <= 0 or length > MAX_FRAME:
        raise ValueError("invalid native frame length")
    buf = sys.stdin.buffer.read(length)
    if len(buf) != length:
        raise ValueError("truncated native message")
    return json.loads(buf)


def reply(message):
    buf = json.dumps(message, separators=(",", ":")).encode("utf-8")
    if len(buf) > 950_000:
        raise ValueError("native response too large")
    sys.stdout.buffer.write(struct.pack("<I", len(buf)))
    sys.stdout.buffer.write(buf)
    sys.stdout.buffer.flush()


def spine_cli_license_input():
    """Read the optional CI license from the environment without logging it."""
    license_value = os.environ.get("SPINE_LICENSE", "").strip()
    return (license_value + "\n") if license_value else None


def editor_import_error(process):
    """Return a bounded, license-redacted diagnostic from a failed Editor CLI import."""
    streams = [str(process.stderr or "").strip(), str(process.stdout or "").strip()]
    detail = "\n".join(value for value in streams if value) or "No diagnostic was returned."
    detail = re.sub(r"\x1b\[[0-9;]*[A-Za-z]", "", detail)
    license_value = os.environ.get("SPINE_LICENSE", "").strip()
    if license_value:
        detail = detail.replace(license_value, "[redacted]")
    detail = detail[:1200].strip()
    return "Spine Editor import failed (exit " + str(process.returncode) + "): " + detail


def editor_cli():
    candidates = []
    override = os.environ.get("SPINE_MASK_EDITOR_CLI")
    if override:
        candidates.append(Path(override))
    if platform.system() == "Darwin":
        candidates += [Path("/Applications/Spine.app/Contents/MacOS/Spine"),
                       Path.home() / "Applications/Spine.app/Contents/MacOS/Spine"]
    elif platform.system() == "Windows":
        candidates += [Path(os.environ.get("ProgramFiles", "C:/Program Files")) / "Spine/Spine.com",
                       Path(os.environ.get("ProgramFiles", "C:/Program Files")) / "Spine/Spine.exe"]
    else:
        # The licensed Ubuntu CI image records its exact Spine binary path here.
        # Read the same pointer used by the native-editor round-trip workflow.
        path_file = Path(os.environ.get(
            "SPINE_MASK_EDITOR_CLI_PATH_FILE", "/opt/spine/Spine.sh.path"
        )).expanduser()
        try:
            configured_path = path_file.read_text(encoding="utf-8").strip()
            if configured_path:
                candidates.append(Path(configured_path).expanduser())
        except OSError:
            pass
        candidates += [
            Path.home() / "Spine/Spine.sh",
            Path("/opt/spine/Spine.sh"),
            Path("/opt/Spine/Spine.sh"),
        ]
    for name in ("Spine", "spine", "Spine.sh", "Spine.com"):
        exe = shutil.which(name)
        if exe:
            candidates.append(Path(exe))
    return next((str(c.resolve()) for c in candidates if c.is_file()), None)


def configured_editor_project():
    """Resolve an explicit project path supplied by a local user or CI agent."""
    configured = os.environ.get("SPINE_MASK_PROJECT_PATH", "").strip()
    if not configured:
        return None, None
    try:
        project = Path(configured).expanduser().resolve(strict=True)
        if project.is_file() and project.suffix.lower() in KINDS and project.stat().st_size <= MAX_PROJECT:
            return project, "environment"
    except (OSError, RuntimeError):
        pass
    return None, "configured_project_not_found"


def project_from_editor_args(arguments):
    """Return a unique existing Spine project passed to the running GUI process."""
    args = [str(value) for value in arguments]
    if not args or any(value in ("--input", "--output", "--export", "--import") for value in args):
        return None
    found = set()
    for value in args[1:]:
        if not value or value.startswith("-"):
            continue
        try:
            candidate = Path(value).expanduser()
            if candidate.suffix.lower() in KINDS and candidate.is_file() and candidate.stat().st_size <= MAX_PROJECT:
                found.add(candidate.resolve())
        except (OSError, RuntimeError):
            continue
    return next(iter(found)) if len(found) == 1 else None


def windows_command_line_args(command_line):
    """Parse a Windows process command line without shell execution."""
    try:
        return [value.strip('"') for value in shlex.split(str(command_line), posix=False)]
    except ValueError:
        return []


def editor_process_projects():
    """Read project arguments from running Spine GUI processes on Linux/Windows."""
    system = platform.system()
    projects = set()
    if system == "Linux":
        proc = Path("/proc")
        try:
            entries = list(proc.iterdir())
        except OSError:
            return projects
        for entry in entries:
            if not entry.name.isdigit():
                continue
            try:
                raw = (entry / "cmdline").read_bytes()
                args = [os.fsdecode(value) for value in raw.split(b"\0") if value]
                joined = " ".join(args).casefold()
                if "spine" not in joined or "spinemaskbridge" in joined:
                    continue
                if any(flag in args for flag in ("--input", "--export", "--import")):
                    continue
                candidate = project_from_editor_args(args)
                if candidate:
                    projects.add(candidate)
            except OSError:
                continue
    elif system == "Windows":
        powershell = shutil.which("powershell") or shutil.which("pwsh")
        if not powershell:
            return projects
        script = (
            "$items = @(Get-CimInstance Win32_Process | "
            "Where-Object { $_.Name -eq 'Spine.exe' -or $_.Name -eq 'Spine.com' } | "
            "ForEach-Object { $_.CommandLine }); "
            "ConvertTo-Json -InputObject $items -Compress"
        )
        try:
            result = subprocess.run([powershell, "-NoProfile", "-Command", script],
                                    capture_output=True, text=True, timeout=5)
            if result.returncode == 0 and result.stdout.strip():
                commands = json.loads(result.stdout)
                if isinstance(commands, str):
                    commands = [commands]
                for command in commands if isinstance(commands, list) else []:
                    candidate = project_from_editor_args(windows_command_line_args(command))
                    if candidate:
                        projects.add(candidate)
        except (OSError, subprocess.TimeoutExpired, ValueError, json.JSONDecodeError):
            pass
    return projects


def spine_open_path():
    configured, configured_reason = configured_editor_project()
    if configured_reason:
        return configured, configured_reason
    # macOS direct query is advisory; not all Spine editions expose documents.
    if platform.system() == "Darwin":
        command = ('tell application "Spine"\n'
                   ' if (count of documents) > 0 then\n'
                   '  try\n'
                   '   return path of front document\n'
                   '  end try\n'
                   ' end if\n'
                   'end tell')
        try:
            result = subprocess.run(["osascript", "-e", command], stdout=subprocess.PIPE,
                                    stderr=subprocess.DEVNULL, text=True, timeout=5)
            p = Path(result.stdout.strip()).expanduser()
            if result.returncode == 0 and p.is_file() and p.suffix.lower() in KINDS:
                return p.resolve(), "editor"
        except (OSError, subprocess.TimeoutExpired):
            pass
    # Unlike a general Downloads scanner, only a unique recently modified
    # Spine project while Spine is running qualifies. No unrelated file picked.
    try:
        if platform.system() == "Windows":
            running = subprocess.run(["tasklist", "/FI", "IMAGENAME eq Spine.exe"],
                                     capture_output=True, text=True, timeout=3).stdout.lower().count("spine.exe") > 0
        elif platform.system() == "Darwin":
            running = subprocess.run(["pgrep", "-f", "(Spine.app|Spine.sh|Spine.exe)"],
                                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                     timeout=3).returncode == 0
        else:
            running = False
            for process in Path("/proc").iterdir():
                if not process.name.isdigit():
                    continue
                try:
                    command = " ".join(os.fsdecode(value) for value in
                                       (process / "cmdline").read_bytes().split(bytes([0])) if value).casefold()
                    if "spine" in command and "spinemaskbridge" not in command and not any(
                        flag in command for flag in (" --input ", " --export ", " --import ")
                    ):
                        running = True
                        break
                except OSError:
                    continue
    except (OSError, subprocess.TimeoutExpired):
        running = False
    if not running:
        return None, "editor_not_detected"
    # Resolve the actual document passed to the running GUI process.
    if platform.system() in ("Linux", "Windows"):
        projects = editor_process_projects()
        if len(projects) == 1:
            return projects.pop(), "editor_process_argument"
        if len(projects) > 1:
            return None, "multiple_editor_projects_choose_file"
    # On macOS/Linux an editor may keep its project file descriptor open.
    # Prefer that explicit process handle over guessing by file modification.
    if platform.system() != "Windows" and shutil.which("lsof"):
        try:
            pids = subprocess.run(["pgrep", "-f", "(Spine.app|Spine.sh|Spine.exe)"],
                                  capture_output=True, text=True, timeout=3).stdout.split()
            active = set()
            for pid in pids[:8]:
                if not pid.isdigit():
                    continue
                handles = subprocess.run(["lsof", "-Fn", "-p", pid], capture_output=True,
                                         text=True, timeout=3)
                for row in handles.stdout.splitlines():
                    if not row.startswith("n/"):
                        continue
                    candidate = Path(row[1:])
                    if candidate.suffix.lower() in KINDS and candidate.is_file():
                        active.add(candidate.resolve())
            if len(active) == 1:
                return active.pop(), "editor_handle"
            if len(active) > 1:
                return None, "ambiguous_editor_handles"
        except (OSError, subprocess.TimeoutExpired):
            pass
    # macOS Spine can be launched with a specific .spine path even when its
    # AppleScript dictionary/Automation permission is unavailable. Only use a
    # unique live editor launch argument; never scan Documents/Downloads and
    # never claim this identifies a later manually switched document.
    if platform.system() == "Darwin":
        try:
            pids = subprocess.run(
                ["pgrep", "-f", r"/Spine\.app/Contents/MacOS/Spine( |$)"],
                capture_output=True, text=True, timeout=3
            ).stdout.split()
            launched = set()
            for pid in pids[:16]:
                if not pid.isdigit():
                    continue
                result = subprocess.run(["ps", "-p", pid, "-o", "command="],
                    capture_output=True, text=True, timeout=3)
                command = result.stdout.strip()
                match = re.match(r"^(.+/Spine\.app/Contents/MacOS/Spine)(?:\s+(.*))?$", command)
                if not match:
                    continue
                tail = (match.group(2) or "").strip()
                # Exclude CLI jobs; arguments after --update can contain spaces
                # in an OS path and are not shell-escaped by ps.
                if tail.startswith("--update "):
                    version, separator, tail = tail[len("--update "):].partition(" ")
                    if not separator or not re.fullmatch(r"4\.3\.\d+", version):
                        continue
                    tail = tail.strip()
                if not tail.startswith("/") or not tail.lower().endswith(".spine"):
                    continue
                if any(option in tail for option in
                       (" --input ", " --output ", " --export ", " --import ")):
                    continue
                candidate = Path(tail)
                if candidate.is_file() and candidate.stat().st_size <= MAX_PROJECT:
                    launched.add(candidate.resolve())
            if len(launched) == 1:
                candidate = launched.pop()
                # A live launcher argument may become stale when a user opens
                # another project inside an already running editor. Cross-check
                # Spine's recorded most recent project; disagreeing sources
                # must never silently import a different artist's project.
                recent = recent_editor_project()
                if recent is not None and recent != candidate:
                    return None, "editor_project_changed_choose_file"
                return candidate, "editor_launch_argument"
            if len(launched) > 1:
                return None, "multiple_editor_launch_projects"
        except (OSError, subprocess.TimeoutExpired, ValueError):
            pass
    # The most recently opened project is a safe fallback only while the
    # Spine Editor process is running. This covers projects opened from File > Open.
    recent = recent_editor_project()
    if recent is not None:
        return recent, "editor_recent_project"
    # Fail closed rather than guessing a project by mtime or another app.
    return None, "choose_project_required"


def export_json(project, folder):
    """Export a native Spine project using an actual .export.json profile."""
    if project.suffix.lower() == ".json":
        return project
    if project.suffix.lower() != ".spine":
        raise ValueError("BINARY_SKEL_REQUIRES_SPINE_PROJECT_OR_EXPORTED_JSON")
    cli = editor_cli()
    if not cli:
        raise ValueError("LICENSED_SPINE_CLI_UNAVAILABLE: no installed editor for native export")
    folder.mkdir(parents=True, exist_ok=True)
    # Keep the export profile outside the output folder so it cannot be
    # mistaken for a generated skeleton JSON.
    profile_dir = folder / "_config"
    profile_dir.mkdir(mode=0o700)
    profile = profile_dir / "spinemask.export.json"
    settings = {
        "class": "export-json",
        "extension": ".json",
        "format": "JSON",
        "prettyPrint": False,
        "nonessential": True,
        "cleanUp": False,
        "packAtlas": None,
        "packSource": "attachments",
        "packTarget": "single",
        "warnings": True,
        "version": None,
        "all": True,
        "output": str(folder),
        "id": -1,
        "input": "",
        "open": False,
    }
    profile.write_text(json.dumps(settings), encoding="utf-8")
    command = [cli, "--update", "4.3.26", "--input", str(project),
               "--output", str(folder), "--export", str(profile)]
    try:
        result = subprocess.run(command, input=spine_cli_license_input(),
                                capture_output=True, text=True, timeout=150)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise ValueError("LICENSED_SPINE_EXPORT_TIMEOUT_OR_LAUNCH_FAILED") from exc
    if result.returncode:
        # Do not disclose user's license data or absolute paths from CLI logs.
        raise ValueError("LICENSED_SPINE_EXPORT_FAILED")
    files = [item for item in folder.glob("*.json") if item != profile]
    if len(files) != 1:
        raise ValueError("LICENSED_SPINE_EXPORT_AMBIGUOUS")
    try:
        exported = json.loads(files[0].read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ValueError("LICENSED_SPINE_EXPORTED_JSON_INVALID") from exc
    if not exported.get("skins") or not isinstance(exported.get("slots"), list):
        raise ValueError("LICENSED_SPINE_EXPORTED_JSON_INVALID")
    if not str(exported.get("skeleton", {}).get("spine", "")).startswith("4.3."):
        raise ValueError("LICENSED_SPINE_EXPORTED_VERSION_MISMATCH")
    return files[0]


def pick_native_project():
    """Ask the OS for a local file; never accept arbitrary paths from web JS."""
    system = platform.system()
    if system == "Darwin":
        script = ('POSIX path of (choose file with prompt "Choose the Spine project to mask" '
                  'of type {"spine", "json", "skel"})')
        cmd = ["osascript", "-e", script]
    elif system == "Windows":
        script = (
            'Add-Type -AssemblyName System.Windows.Forms; '
            '$dialog=New-Object System.Windows.Forms.OpenFileDialog; '
            '$dialog.Filter="Spine Project (*.spine;*.json;*.skel)|*.spine;*.json;*.skel"; '
            'if($dialog.ShowDialog() -eq [System.Windows.Forms.DialogResult]::OK)'
            '{$dialog.FileName}'
        )
        cmd = ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", script]
    elif system == "Linux":
        # Linux desktops: choose with the OS-owned file dialog, not a path
        # supplied by a website. Headless CI uses the explicit upload API.
        if not (os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY")):
            raise ValueError("LINUX_PICKER_REQUIRES_DESKTOP_USE_API_IN_CI")
        if shutil.which("zenity"):
            cmd = ["zenity", "--file-selection",
                   "--title=Choose the Spine project to mask",
                   "--file-filter=Spine projects | *.spine *.json *.skel"]
        elif shutil.which("kdialog"):
            cmd = ["kdialog", "--getopenfilename", str(Path.home()),
                   "*.spine *.json *.skel|Spine projects"]
        else:
            raise ValueError("LINUX_PICKER_REQUIRES_ZENITY_OR_KDIALOG")
    else:
        raise ValueError("NATIVE_PICKER_UNSUPPORTED_ON_THIS_OS")
    try:
        chosen = subprocess.run(cmd, capture_output=True, text=True, timeout=180)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise ValueError("NATIVE_PROJECT_PICKER_FAILED") from exc
    if chosen.returncode or not chosen.stdout.strip():
        raise ValueError("NATIVE_PROJECT_PICKER_CANCELLED_OR_UNAVAILABLE")
    path = Path(chosen.stdout.strip()).expanduser()
    if path.suffix.lower() not in KINDS or not path.is_file():
        raise ValueError("SELECTED_FILE_IS_NOT_A_SPINE_PROJECT")
    return path.resolve()


def choose_project(_params):
    return _load_project(pick_native_project(), "user_picker")


def open_project(_params):
    path, method = spine_open_path()
    if not path:
        return {"connected": True, "open": False, "reason": method}
    return _load_project(path, method)




def _atlas_property(line):
    match = re.match(r"^\s*([^:]+):\s*(.*?)\s*$", line)
    return (match.group(1).strip().lower(), match.group(2)) if match else None


def _atlas_matches_region(region_name, wanted):
    normalized = str(region_name or "").replace("\\", "/").strip().casefold()
    stem = Path(normalized).stem
    for pattern in wanted:
        if normalized == pattern or stem == pattern:
            return True
        if ("*" in pattern or "?" in pattern) and (
            fnmatch.fnmatchcase(normalized, pattern) or fnmatch.fnmatchcase(stem, pattern)
        ):
            return True
    return False


def _relevant_atlas_pages(atlas_path, wanted):
    try:
        lines = atlas_path.read_text(encoding="utf-8-sig").splitlines()
    except (OSError, UnicodeError):
        return set()
    page_names = set()
    page_name = None
    page_properties = {"size", "format", "filter", "repeat", "pma", "scale"}
    for index, raw in enumerate(lines):
        stripped = raw.strip()
        if not stripped or stripped.startswith("#"):
            continue
        indent = len(raw) - len(raw.lstrip())
        if indent != 0 or _atlas_property(raw):
            continue
        following = ""
        for candidate in lines[index + 1:]:
            if candidate.strip():
                following = candidate
                break
        next_indent = len(following) - len(following.lstrip())
        next_prop = _atlas_property(following)
        starts_page = page_name is None or (
            next_indent == 0 and next_prop and next_prop[0] in page_properties
        )
        if starts_page:
            page_name = stripped
        elif page_name and _atlas_matches_region(stripped, wanted):
            page_names.add(page_name)
    return page_names


def _find_atlas_dependencies(base_dir, roots, wanted):
    base_real = base_dir.resolve()
    atlas_paths = []
    seen_atlases = set()
    for root in roots:
        if not root.is_dir():
            continue
        for current, subdirs, filenames in os.walk(root):
            depth = len(Path(current).relative_to(root).parts)
            if depth > 2:
                subdirs[:] = []
                continue
            subdirs[:] = [
                name for name in subdirs
                if not name.startswith(".") and name not in ("SpineMaskResults", "node_modules")
            ]
            for filename in sorted(filenames):
                candidate = Path(current) / filename
                if candidate.suffix.lower() != ".atlas":
                    continue
                try:
                    real = candidate.resolve()
                    if real in seen_atlases or not real.is_relative_to(base_real):
                        continue
                    if not candidate.is_file() or candidate.stat().st_size > MAX_PROJECT:
                        continue
                except OSError:
                    continue
                seen_atlases.add(real)
                pages = _relevant_atlas_pages(candidate, wanted)
                if pages:
                    atlas_paths.append((candidate, pages))

    dependencies = []
    for atlas_path, page_names in atlas_paths:
        resolved_pages = []
        for page_name in sorted(page_names):
            relative = Path(str(page_name).replace("\\", "/"))
            if relative.is_absolute() or any(part in ("..", ".") for part in relative.parts):
                raise ValueError("UNSAFE_ATLAS_PAGE_PATH")
            candidates = [
                atlas_path.parent / relative,
                base_dir / "images" / relative,
                base_dir / relative,
            ]
            page_path = None
            for candidate in candidates:
                try:
                    real = candidate.resolve()
                    if not real.is_relative_to(base_real):
                        continue
                    if candidate.is_file() and candidate.suffix.lower() in IMAGES:
                        if candidate.stat().st_size <= MAX_PROJECT:
                            page_path = candidate
                            break
                except OSError:
                    continue
            if page_path is None:
                raise ValueError("ATLAS_PAGE_TEXTURE_NOT_FOUND")
            resolved_pages.append(page_path)
        dependencies.append((atlas_path, resolved_pages))
    return dependencies

def _load_project(path, method):
    global session, stage
    if path.stat().st_size > MAX_PROJECT:
        raise ValueError("PROJECT_TOO_LARGE")
    staging = Path(tempfile.mkdtemp(prefix="spinemask-export-"))
    try:
        json_path = export_json(path, staging)
        base_dir = path.parent
        skeleton = json.loads(json_path.read_text(encoding="utf-8"))
        skins = skeleton.get("skins") or []
        if isinstance(skins, dict):
            skins = [{"attachments": v} for v in skins.values()]
        wanted = set()
        for skin in skins:
            for attachments in skin.get("attachments", {}).values():
                for name, attachment in attachments.items():
                    if not isinstance(attachment, dict):
                        continue
                    if attachment.get("type", "region") != "region":
                        continue
                    referenced = str(attachment.get("path") or name).replace("\\", "/")
                    wanted.add(Path(referenced).stem.casefold())
        if not wanted:
            raise ValueError("NO_REGION_ATTACHMENTS_IN_OPEN_PROJECT")
        # Read referenced textures plus only atlas pages that contain a
        # region used by this skeleton. Unrelated artwork remains local.
        candidates = []
        seen = set()
        roots = [base_dir / "images", base_dir]
        for root in roots:
            if not root.is_dir():
                continue
            for current, subdirs, filenames in os.walk(root):
                depth = len(Path(current).relative_to(root).parts)
                if depth > 2:
                    subdirs[:] = []
                    continue
                subdirs[:] = [x for x in subdirs if not x.startswith(".")
                             and x not in ("SpineMaskResults", "node_modules")]
                for filename in sorted(filenames):
                    candidate = Path(current) / filename
                    if candidate.suffix.lower() not in IMAGES:
                        continue
                    if candidate.stem.casefold() not in wanted:
                        continue
                    try:
                        if not candidate.is_file() or candidate.stat().st_size > MAX_PROJECT:
                            continue
                        real = candidate.resolve()
                        if real in seen or not real.is_relative_to(base_dir.resolve()):
                            continue
                    except OSError:
                        continue
                    seen.add(real)
                    relative = candidate.relative_to(root).as_posix()
                    if any(part in ("..", ".") for part in Path(relative).parts):
                        continue
                    candidates.append(("images/" + relative, candidate))
        files = {"skeleton.json": json_path}
        distinct = set()
        included_paths = set()
        for key, candidate in candidates:
            if candidate.name.casefold() in distinct:
                # Distinct attachments sharing the same basename cannot be
                # safely disambiguated by the current browser file picker.
                continue
            distinct.add(candidate.name.casefold())
            included_paths.add(candidate.resolve())
            files[key] = candidate

        # Atlas page textures are included only when the atlas contains a
        # region referenced by the active skeleton. No folder-wide image dump.
        atlas_dependencies = _find_atlas_dependencies(base_dir, roots, wanted)
        atlas_names = set()
        for atlas_path, page_paths in atlas_dependencies:
            atlas_name = atlas_path.name.casefold()
            if atlas_name in atlas_names:
                raise ValueError("ATLAS_FILE_NAME_AMBIGUOUS")
            atlas_names.add(atlas_name)
            atlas_relative = atlas_path.relative_to(base_dir).as_posix()
            files["atlas/" + atlas_relative] = atlas_path
            for page_path in page_paths:
                real = page_path.resolve()
                if real in included_paths:
                    continue
                if page_path.name.casefold() in distinct:
                    raise ValueError("ATLAS_PAGE_TEXTURE_AMBIGUOUS")
                try:
                    images_root = (base_dir / "images").resolve()
                    if real.is_relative_to(images_root):
                        relative = real.relative_to(images_root).as_posix()
                    else:
                        relative = page_path.name
                except (OSError, ValueError):
                    relative = page_path.name
                files["images/" + relative] = page_path
                distinct.add(page_path.name.casefold())
                included_paths.add(real)
        if len(files) <= 1:
            raise ValueError("NO_MATCHING_REGION_IMAGE_FOUND")
        if len(files) > MAX_FILES or sum(p.stat().st_size for p in files.values()) > 64 * 1024 * 1024:
            raise ValueError("SPINE_PROJECT_RESOURCE_LIMIT")
        if stage and stage.get("temp"):
            shutil.rmtree(stage["temp"], ignore_errors=True)
        if session and session.get("export"):
            shutil.rmtree(session["export"], ignore_errors=True)
        snap = hashlib.sha256(path.read_bytes()).hexdigest()
        source_stat = path.stat()
        file_snapshots = {
            key: {"size": candidate.stat().st_size, "mtime_ns": candidate.stat().st_mtime_ns}
            for key, candidate in files.items()
        }
        session = {"id": uuid.uuid4().hex, "source": path, "sha256": snap, "files": files,
                   "source_size": source_stat.st_size, "source_mtime_ns": source_stat.st_mtime_ns,
                   "file_snapshots": file_snapshots,
                   "export": staging, "method": method, "created": time.time()}
        stage = None
        return {"connected": True, "open": True, "session": session["id"],
                "source": path.name, "sourceType": path.suffix.lower(), "foundBy": method,
                "files": [{"key": key, "name": Path(key).name, "size": p.stat().st_size}
                          for key, p in files.items()]}
    except Exception:
        shutil.rmtree(staging, ignore_errors=True)
        raise


def checked_session(payload):
    if not session or payload.get("session") != session["id"]:
        raise ValueError("MISSING_OR_EXPIRED_PROJECT_SESSION")
    if time.time() - session["created"] > 600:
        raise ValueError("PROJECT_SESSION_EXPIRED")
    return session


def read_chunk(payload):
    active = checked_session(payload)
    key = payload.get("key")
    if key not in active["files"]:
        raise ValueError("FILE_NOT_IN_CURRENT_PROJECT")
    offset = payload.get("offset", 0)
    if not isinstance(offset, int) or offset < 0:
        raise ValueError("INVALID_OFFSET")
    path = active["files"][key]
    total = path.stat().st_size
    if total > MAX_PROJECT:
        raise ValueError("FILE_TOO_LARGE")
    with path.open("rb") as f:
        f.seek(offset)
        chunk = f.read(CHUNK)
    return {"key": key, "offset": offset, "total": total,
            "base64": base64.b64encode(chunk).decode("ascii"), "done": offset + len(chunk) >= total}


def begin_result(payload):
    global stage
    active = checked_session(payload)
    source_stat = active["source"].stat()
    if source_stat.st_size != active["source_size"] or source_stat.st_mtime_ns != active["source_mtime_ns"]:
        raise ValueError("SOURCE_CHANGED_RESTART_IMPORT")
    entries = payload.get("files")
    if not isinstance(entries, list) or len(entries) != 1:
        raise ValueError("EXPECTED_ONLY_MASK_JSON")
    expected_names = {"mask.json"}
    if {e.get("name") for e in entries} != expected_names:
        raise ValueError("INVALID_OUTPUT_ENTRY_NAMES")
    if any(not isinstance(e.get("size"), int) or e["size"] < 30 or e["size"] > MAX_OUTPUT for e in entries):
        raise ValueError("INVALID_OUTPUT_SIZES")
    if stage and stage.get("temp"):
        shutil.rmtree(stage["temp"], ignore_errors=True)
    directory = Path(tempfile.mkdtemp(prefix="spinemask-write-"))
    stage = {"id": uuid.uuid4().hex, "temp": directory,
             "lengths": {e["name"]: e["size"] for e in entries},
             "written": {e["name"]: 0 for e in entries}, "created": time.time()}
    for name in expected_names:
        (directory / name).touch(mode=0o600)
    return {"stage": stage["id"], "status": "receiving"}


def write_chunk(payload):
    if not stage or payload.get("stage") != stage["id"]:
        raise ValueError("INVALID_OUTPUT_STAGE")
    name, offset = payload.get("name"), payload.get("offset")
    if name not in stage["lengths"] or offset != stage["written"][name]:
        raise ValueError("OUTPUT_ORDER_MISMATCH")
    raw = base64.b64decode(payload.get("base64", ""), validate=True)
    if not raw or len(raw) > CHUNK or offset + len(raw) > stage["lengths"][name]:
        raise ValueError("INVALID_OUTPUT_CHUNK")
    with (stage["temp"] / name).open("ab") as f:
        f.write(raw)
    stage["written"][name] += len(raw)
    return {"name": name, "written": stage["written"][name]}


def copy_local_project_assets(project, dest):
    """Keep unreferenced animator images locally, not on the website."""
    source = project.parent / "images"
    if not source.exists():
        return 0
    if source.is_symlink() or not source.is_dir():
        raise ValueError("UNSAFE_PROJECT_IMAGE_DIRECTORY")
    root = source.resolve()
    total = 0
    count = 0
    for folder, dirs, files in os.walk(source, followlinks=False):
        directory = Path(folder)
        dirs[:] = sorted(d for d in dirs if not (directory / d).is_symlink()
                         and not d.startswith("."))
        for name in sorted(files):
            item = directory / name
            if item.suffix.lower() not in IMAGES or item.is_symlink() or not item.is_file():
                continue
            real = item.resolve()
            if not real.is_relative_to(root):
                raise ValueError("UNSAFE_PROJECT_IMAGE_PATH")
            relative = item.relative_to(source)
            length = item.stat().st_size
            count += 1
            total += length
            if count > 4000 or total > 2 * 1024 * 1024 * 1024:
                raise ValueError("PROJECT_IMAGE_RESOURCE_LIMIT")
            target = dest / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(item, target)
            if target.stat().st_size != length:
                raise ValueError("INCOMPLETE_PROJECT_ASSET_COPY")
    return count


def recent_editor_project():
    """Read Spine's last-opened project from JSON or YAML-style user settings."""
    configured = os.environ.get("SPINE_MASK_RECENT_FILE", "").strip()
    if configured:
        candidates = [Path(configured).expanduser()]
    elif platform.system() == "Darwin":
        candidates = [
            Path.home() / "Library/Application Support/Spine/settings/recent-1.json",
            Path.home() / "Library/Application Support/Spine/settings/recent.json",
        ]
    elif platform.system() == "Windows":
        appdata = Path(os.environ.get("APPDATA", Path.home() / "AppData/Roaming"))
        candidates = [
            Path.home() / "Spine/settings/recent-1.json",
            appdata / "Spine/settings/recent-1.json",
            appdata / "Spine/settings/recent.json",
        ]
    else:
        config = Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config"))
        candidates = [
            Path.home() / ".spine/settings/recent-1.json",
            config / "Spine/settings/recent-1.json",
            Path.home() / "Spine/settings/recent-1.json",
            config / "Spine/settings/recent.json",
        ]

    def valid_project(value):
        if not isinstance(value, str) or not value.strip():
            return None
        try:
            path = Path(value.strip().strip('"').strip("'")).expanduser()
            if path.is_file() and path.suffix.lower() in KINDS and path.stat().st_size <= MAX_PROJECT:
                return path.resolve()
        except (OSError, RuntimeError, ValueError):
            pass
        return None

    def json_project_paths(value, in_project_file=False):
        found = []
        if isinstance(value, dict):
            for key, item in value.items():
                normalized = str(key).replace("_", "").casefold()
                if normalized == "projectfile":
                    found.extend(json_project_paths(item, True))
                elif in_project_file and normalized == "paths" and isinstance(item, list):
                    for entry in item:
                        if isinstance(entry, dict):
                            path = valid_project(entry.get("path"))
                            if path:
                                found.append(path)
                elif isinstance(item, (dict, list)):
                    found.extend(json_project_paths(item, in_project_file))
        elif isinstance(value, list):
            for item in value:
                found.extend(json_project_paths(item, in_project_file))
        return found

    for settings in candidates:
        try:
            content = settings.read_text(encoding="utf-8-sig")
        except OSError:
            continue
        try:
            parsed = json.loads(content)
            for path in json_project_paths(parsed):
                return path
        except (ValueError, TypeError):
            pass

        # Spine releases have also written recent-1.json as a YAML-like
        # settings document. Accept quoted, single-quoted and unquoted paths,
        # including paths with spaces, instead of requiring one exact layout.
        project_match = re.search(
            r'(?i)["' + '"' + r']?project[_-]?file["' + '"' + r']?\s*:',
            content
        )
        if not project_match:
            continue
        section = content[project_match.end():]
        pattern = re.compile(
            r'(?i)\bpath\s*:\s*(?:"((?:\\.|[^"\\])*)"|'
            r"'((?:\\.|[^'\\])*)'|([^,\]}\r\n]+))"
        )
        for match in pattern.finditer(section):
            raw = next((group for group in match.groups() if group is not None), "")
            if match.group(1) is not None:
                try:
                    raw = json.loads('"' + raw + '"')
                except ValueError:
                    continue
            elif match.group(2) is not None:
                raw = raw.replace("\\'", "'").replace("''", "'")
            path = valid_project(raw.strip())
            if path:
                return path
    return None

def wait_for_editor_open(project, seconds=12):
    project = Path(project).resolve()
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if recent_editor_project() == project:
            return True
        time.sleep(0.4)
    return False


def spine_editor_instance_pids():
    """Return GUI Spine Editor PIDs on desktop OSes, excluding batch CLI jobs."""
    system = platform.system()
    if system == "Darwin":
        result = subprocess.run(
            ["pgrep", "-f", r"/Spine\.app/Contents/MacOS/Spine( |$)"],
            capture_output=True, text=True, timeout=4
        )
        return sorted({line.strip() for line in result.stdout.splitlines()
                       if line.strip().isdigit()})

    if system == "Linux":
        pids = []
        try:
            entries = list(Path("/proc").iterdir())
        except OSError:
            return pids
        for entry in entries:
            if not entry.name.isdigit():
                continue
            try:
                raw = (entry / "cmdline").read_bytes()
                args = [os.fsdecode(value) for value in raw.split(b"\0") if value]
                if not args:
                    continue
                executable = Path(args[0]).name.casefold()
                joined = " ".join(args).casefold()
                is_editor = (
                    "com.esotericsoftware.spine" in joined
                    or ("spine" in executable and executable not in {"bash", "sh", "dash"})
                )
                if (not is_editor or "spinemaskbridge" in joined
                        or any(flag in args for flag in ("--input", "--output", "--export", "--import"))):
                    continue
                pids.append(entry.name)
            except OSError:
                continue
        return sorted(pids)

    if system == "Windows":
        powershell = shutil.which("powershell") or shutil.which("pwsh")
        if not powershell:
            return []
        script = (
            "$items = @(Get-CimInstance Win32_Process | "
            "Where-Object { $_.Name -eq 'Spine.exe' -or $_.Name -eq 'Spine.com' } | "
            "Select-Object ProcessId,CommandLine); "
            "ConvertTo-Json -InputObject $items -Compress"
        )
        try:
            result = subprocess.run([powershell, "-NoProfile", "-Command", script],
                                    capture_output=True, text=True, timeout=5)
            if result.returncode != 0 or not result.stdout.strip():
                return []
            items = json.loads(result.stdout)
            if isinstance(items, dict):
                items = [items]
            pids = []
            for item in items if isinstance(items, list) else []:
                command = str(item.get("CommandLine") or "")
                args = windows_command_line_args(command)
                if any(flag in args for flag in ("--input", "--output", "--export", "--import")):
                    continue
                pid = item.get("ProcessId")
                if pid is not None:
                    pids.append(str(pid))
            return sorted(set(pids))
        except (OSError, subprocess.TimeoutExpired, ValueError, json.JSONDecodeError):
            return []
    return []


def verified_open_in_spine(project, editor_cli_path=None):
    """Open a generated project in Spine, launching the editor only when absent.

    Keep an already-running single editor instance stable. If no GUI editor is
    running, use the desktop file handler to launch the registered Spine app,
    then require both a recent-project update and exactly one detected GUI PID.
    """
    project = Path(project).resolve()
    system = platform.system()
    if system not in ("Darwin", "Windows", "Linux"):
        return False, "same_editor_open_not_supported_on_platform"

    try:
        before = spine_editor_instance_pids()
    except (OSError, subprocess.TimeoutExpired):
        return False, "originating_editor_process_unavailable"
    if len(before) > 1:
        return False, "multiple_editors_manual_selection_required"
    launching = not before
    if not launching and recent_editor_project() == project:
        return True, "already_open_in_originating_instance"

    try:
        if system == "Darwin":
            request = subprocess.run(
                ["open", "-a", "/Applications/Spine.app", str(project)],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=10)
            if request.returncode != 0:
                return False, "editor_launch_request_failed" if launching else "existing_instance_open_request_failed"
        elif system == "Windows":
            os.startfile(str(project))
        else:
            opener = shutil.which("xdg-open")
            if opener:
                command = [opener, str(project)]
            else:
                gio = shutil.which("gio")
                if not gio:
                    return False, "desktop_file_opener_unavailable"
                command = [gio, "open", str(project)]
            request = subprocess.run(
                command, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=10)
            if request.returncode != 0:
                return False, "editor_launch_request_failed" if launching else "existing_instance_open_request_failed"

        if not wait_for_editor_open(project, seconds=20):
            return False, "editor_launch_not_confirmed" if launching else "existing_instance_open_not_confirmed"
        after = spine_editor_instance_pids()
        if launching:
            if len(after) != 1:
                return False, "editor_launch_not_confirmed"
            return True, "launched_editor"
        if after != before:
            return False, "different_editor_instance_detected"
        return True, "originating_instance"
    except (OSError, subprocess.TimeoutExpired):
        return False, "editor_launch_request_failed" if launching else "existing_instance_open_request_failed"


def validate_clipping_vertices(project, clip):
    count = clip.get("vertexCount", 0)
    vertices = clip.get("vertices", [])
    bones = project.get("bones", [])
    if (isinstance(count, bool) or not isinstance(count, int) or not 3 <= count <= 2500
            or not isinstance(vertices, list)):
        raise ValueError("INVALID_CLIPPING_VERTICES")
    if len(vertices) == count * 2:
        if any(isinstance(value, bool) or not isinstance(value, (int, float))
               or not math.isfinite(value) for value in vertices):
            raise ValueError("INVALID_CLIPPING_VERTICES")
        return {"weighted": False, "boneIndices": []}
    if len(vertices) <= count * 2 or not isinstance(bones, list):
        raise ValueError("INVALID_CLIPPING_VERTICES")
    offset = 0
    used_bones = set()
    for _ in range(count):
        if offset >= len(vertices):
            raise ValueError("WEIGHTED_CLIPPING_VERTEX_TRUNCATED")
        influence_count = vertices[offset]
        offset += 1
        if (isinstance(influence_count, bool) or not isinstance(influence_count, int)
                or not 1 <= influence_count <= 4):
            raise ValueError("WEIGHTED_CLIPPING_INFLUENCE_COUNT_INVALID")
        total_weight = 0.0
        for _ in range(influence_count):
            if offset + 4 > len(vertices):
                raise ValueError("WEIGHTED_CLIPPING_VERTEX_TRUNCATED")
            bone_index, x, y, weight = vertices[offset:offset + 4]
            offset += 4
            if (isinstance(bone_index, bool) or not isinstance(bone_index, int)
                    or not 0 <= bone_index < len(bones)):
                raise ValueError("WEIGHTED_CLIPPING_BONE_INDEX_INVALID")
            if any(isinstance(value, bool) or not isinstance(value, (int, float))
                   or not math.isfinite(value) for value in (x, y, weight)):
                raise ValueError("WEIGHTED_CLIPPING_COORDINATE_INVALID")
            if weight <= 0 or weight > 1:
                raise ValueError("WEIGHTED_CLIPPING_WEIGHT_INVALID")
            total_weight += weight
            used_bones.add(bone_index)
        if abs(total_weight - 1.0) > 0.001:
            raise ValueError("WEIGHTED_CLIPPING_WEIGHTS_NOT_NORMALIZED")
    if offset != len(vertices):
        raise ValueError("WEIGHTED_CLIPPING_VERTEX_TRAILING_DATA")
    return {"weighted": True, "boneIndices": sorted(used_bones)}


def validate_weighted_clip_bone_ancestry(project, clip_slot, info):
    if not info.get("weighted"):
        return
    bones = project.get("bones", [])
    clip_bone_name = clip_slot.get("bone")
    by_name = {bone.get("name"): bone for bone in bones if bone.get("name")}
    if not clip_bone_name or clip_bone_name not in by_name:
        raise ValueError("CLIPPING_SLOT_BONE_INVALID")
    for bone_index in info.get("boneIndices", []):
        bone = bones[bone_index]
        visited = set()
        found = False
        while bone:
            name = bone.get("name")
            if name == clip_bone_name:
                found = True
                break
            parent = bone.get("parent")
            if not parent or parent in visited:
                break
            visited.add(parent)
            bone = by_name.get(parent)
        if not found:
            raise ValueError("WEIGHTED_CLIPPING_BONE_OUTSIDE_CLIP_HIERARCHY")


def commit_result(payload):
    global stage
    active = checked_session(payload)
    if not stage or stage["id"] != payload.get("stage"):
        raise ValueError("INVALID_OUTPUT_STAGE")
    if any(stage["written"][name] != length for name, length in stage["lengths"].items()):
        raise ValueError("INCOMPLETE_OUTPUT")
    updated = json.loads((stage["temp"] / "mask.json").read_text(encoding="utf-8"))
    if isinstance(updated.get("skeleton"), dict):
        # The result folder contains a complete local images/ tree. Never keep
        # the source machine's absolute images path in a portable Spine project.
        updated["skeleton"]["images"] = "./images/"
    if not isinstance(updated.get("slots"), list) or not updated.get("skins"):
        raise ValueError("INVALID_SPINE_JSON")
    clips = []
    skins = updated["skins"] if isinstance(updated["skins"], list) else [{"attachments": a} for a in updated["skins"].values()]
    for skin in skins:
        for names in skin.get("attachments", {}).values():
            clips += [a for a in names.values() if a.get("type") == "clipping"]
    if len(clips) != 1:
        raise ValueError("EXPECTED_EXACTLY_ONE_CLIPPING_ATTACHMENT")
    clip = clips[0]
    weighted_info = validate_clipping_vertices(updated, clip)
    names = [slot.get("name") for slot in updated["slots"]]
    if (clip.get("end") not in names or
            any(name.startswith("auto_mask_overlay") for name in names)):
        raise ValueError("CLIPPING_MUST_TARGET_ORIGINAL_IMAGE_NO_OVERLAY")
    mask_slots = [i for i, name in enumerate(names) if name.startswith("auto_mask_")]
    end_index = names.index(clip["end"])
    if len(mask_slots) != 1 or mask_slots[0] >= end_index:
        raise ValueError("INVALID_CLIPPING_SLOT_POSITION")
    validate_weighted_clip_bone_ancestry(updated, updated["slots"][mask_slots[0]], weighted_info)
    if any(a.get("path") == "mask-overlay" for skin in skins
           for values in skin.get("attachments", {}).values()
           for a in values.values()):
        raise ValueError("REPLACEMENT_TEXTURE_NOT_ALLOWED")
    if hashlib.sha256(active["source"].read_bytes()).hexdigest() != active["sha256"]:
        raise ValueError("SOURCE_CHANGED_RESTART_IMPORT")
    base = active["source"].parent / "SpineMaskResults"
    base.mkdir(mode=0o700, exist_ok=True)
    folder = base / (active["source"].stem[:48] + "-" + str(int(time.time())) + "-" + uuid.uuid4().hex[:6])
    folder.mkdir(mode=0o700)
    dest = folder / "images"
    dest.mkdir(mode=0o700)
    try:
        # Copy the entire original LOCAL images tree. The browser receives
        # only skeleton-referenced images, but result assets must include
        # future animation effects such as hotspot.png.
        retained = copy_local_project_assets(active["source"], dest)
        for key, source in active["files"].items():
            if key.startswith("images/"):
                relative = Path(key).relative_to("images")
                target = dest / relative
                target.parent.mkdir(parents=True, exist_ok=True)
                if not target.exists():
                    shutil.copy2(source, target)
        json_out = folder / (active["source"].stem + "-mask.json")
        json_out.write_text(json.dumps(updated, separators=(",", ":")), encoding="utf-8")
        cli = editor_cli()
        output = folder / (active["source"].stem + "-mask.spine")
        imported = False
        editor_error = None
        if cli:
            command = [cli, "--update", "4.3.26", "--input", str(json_out),
                       "--output", str(output), "--import"]
            try:
                proc = subprocess.run(command, input=spine_cli_license_input() or "\n",
                                      capture_output=True, text=True, timeout=180)
                imported = proc.returncode == 0 and output.is_file() and output.stat().st_size > 0
                if not imported:
                    editor_error = editor_import_error(proc)
            except subprocess.TimeoutExpired:
                editor_error = "Spine Editor import timed out after 180 seconds."
            except OSError as exc:
                editor_error = "Spine Editor could not be started: " + str(exc)[:500]
        else:
            editor_error = "Licensed Spine Editor CLI was not found on this computer."
        opened = False
        open_route = "not_requested"
        if imported and payload.get("openEditor", True):
            opened, open_route = verified_open_in_spine(output, cli)
        return {"saved": True, "imported": imported, "opened": opened,
                "openVerification": open_route,
                "project": output.name if imported else None,
                "json": json_out.name, "location": str(folder),
                "editorError": None if imported else editor_error,
                "note": "Original project remains untouched"}
    finally:
        shutil.rmtree(stage["temp"], ignore_errors=True)
        stage = None


def begin_import(payload):
    """Only a user-provided .spine File: no arbitrary paths or executable input."""
    global binary_import
    name, size, digest = payload.get("name"), payload.get("size"), payload.get("sha256")
    if (not isinstance(name, str) or Path(name).name != name
            or Path(name).suffix.lower() != ".spine"
            or not isinstance(size, int) or not 0 < size <= MAX_PROJECT
            or not isinstance(digest, str) or len(digest) != 64
            or any(ch not in "0123456789abcdef" for ch in digest.lower())):
        raise ValueError("INVALID_EXPLICIT_SPINE_IMPORT")
    if binary_import:
        shutil.rmtree(binary_import["temp"], ignore_errors=True)
    directory = Path(tempfile.mkdtemp(prefix="spinemask-import-"))
    source = directory / "source.spine"
    source.touch(mode=0o600)
    binary_import = {
        "id": uuid.uuid4().hex, "temp": directory, "file": source,
        "size": size, "sha256": digest.lower(), "written": 0,
        "created": time.time(), "exported": None
    }
    return {"session": binary_import["id"], "maxChunk": CHUNK}


def checked_import(payload):
    active = binary_import
    if not active or active["id"] != payload.get("session"):
        raise ValueError("UNKNOWN_SPINE_IMPORT_SESSION")
    if time.time() - active["created"] > 600:
        raise ValueError("SPINE_IMPORT_SESSION_EXPIRED")
    return active


def import_chunk(payload):
    active = checked_import(payload)
    offset = payload.get("offset")
    if active["exported"] or not isinstance(offset, int) or offset != active["written"]:
        raise ValueError("INVALID_SPINE_IMPORT_OFFSET")
    raw = base64.b64decode(payload.get("base64", ""), validate=True)
    if not raw or len(raw) > CHUNK or offset + len(raw) > active["size"]:
        raise ValueError("INVALID_SPINE_IMPORT_CHUNK")
    with active["file"].open("ab") as dest:
        dest.write(raw)
    active["written"] += len(raw)
    return {"written": active["written"]}


def finish_import(payload):
    active = checked_import(payload)
    if active["written"] != active["size"]:
        raise ValueError("SPINE_IMPORT_BYTES_INCOMPLETE")
    if hashlib.sha256(active["file"].read_bytes()).hexdigest() != active["sha256"]:
        raise ValueError("SPINE_IMPORT_SHA256_MISMATCH")
    exported = export_json(active["file"], active["temp"] / "export")
    if exported.stat().st_size > MAX_PROJECT:
        raise ValueError("SPINE_EXPORTED_JSON_TOO_LARGE")
    active["exported"] = exported
    return {"session": active["id"], "name": exported.name, "size": exported.stat().st_size}


def read_import_chunk(payload):
    global binary_import
    active = checked_import(payload)
    source = active.get("exported")
    if not source or not source.is_file():
        raise ValueError("SPINE_IMPORT_NOT_YET_EXPORTED")
    offset = payload.get("offset")
    if not isinstance(offset, int) or offset < 0 or offset >= source.stat().st_size:
        raise ValueError("INVALID_EXPORTED_SPINE_OFFSET")
    with source.open("rb") as handle:
        handle.seek(offset)
        raw = handle.read(CHUNK)
    done = offset + len(raw) >= source.stat().st_size
    packet = {"session": active["id"], "offset": offset,
              "total": source.stat().st_size,
              "base64": base64.b64encode(raw).decode("ascii"), "done": done}
    if done:
        shutil.rmtree(active["temp"], ignore_errors=True)
        binary_import = None
    return packet


def get_open_file_path(_):
    path, method = spine_open_path()
    if not path:
        return None
    return {"path": str(path), "foundBy": method}


def get_open_spine_file(_):
    result = open_project({})
    if not result.get("open"):
        return None
    active = checked_session({"session": result["session"]})
    source = active["source"]
    source_stat = source.stat()
    size = source_stat.st_size
    if size <= 0 or size > MAX_PROJECT:
        raise ValueError("SPINE_PROJECT_SIZE_LIMIT")
    return {"path": str(source), "name": source.name,
            "session": active["id"], "size": size}


def read_project_chunk(payload):
    active = checked_session(payload)
    source = active["source"]
    source_stat = source.stat()
    if source_stat.st_size != active["source_size"] or source_stat.st_mtime_ns != active["source_mtime_ns"]:
        raise ValueError("SOURCE_CHANGED_RESTART_IMPORT")
    offset = payload.get("offset")
    total = active["source_size"]
    if not isinstance(offset, int) or offset < 0 or offset >= total:
        raise ValueError("INVALID_PROJECT_OFFSET")
    with source.open("rb") as handle:
        handle.seek(offset)
        raw = handle.read(CHUNK)
    return {"offset": offset, "total": total,
            "base64": base64.b64encode(raw).decode("ascii"),
            "done": offset + len(raw) >= total}


def get_sibling_images(payload):
    active = checked_session(payload)
    project_path = Path(payload.get("projectPath") or "").expanduser().resolve(strict=True)
    if project_path != active["source"].resolve():
        raise ValueError("PROJECT_PATH_DOES_NOT_MATCH_ACTIVE_SESSION")
    root = active["source"].parent.resolve()
    images = []
    for key, candidate in active["files"].items():
        if key == "skeleton.json":
            continue
        try:
            resolved = candidate.resolve(strict=True)
            if not resolved.is_relative_to(root) or resolved.suffix.lower() not in IMAGES:
                continue
            snapshot = active["file_snapshots"].get(key, {})
            size = snapshot.get("size", resolved.stat().st_size)
            if size <= 0 or size > MAX_PROJECT:
                continue
            images.append({"path": str(resolved), "name": resolved.name, "size": size})
        except (OSError, RuntimeError):
            continue
    return {"session": active["id"], "images": images}


def read_file_chunk(payload):
    active = checked_session(payload)
    requested = Path(payload.get("path") or "").expanduser().resolve(strict=True)
    root = active["source"].parent.resolve()
    if not requested.is_relative_to(root):
        raise ValueError("FILE_OUTSIDE_ACTIVE_PROJECT")
    matched_key = None
    for key, candidate in active["files"].items():
        if key == "skeleton.json":
            continue
        try:
            if candidate.resolve(strict=True) == requested and requested.suffix.lower() in IMAGES:
                matched_key = key
                break
        except (OSError, RuntimeError):
            continue
    if matched_key is None:
        raise ValueError("FILE_NOT_REFERENCED_BY_ACTIVE_PROJECT")
    snapshot = active["file_snapshots"].get(matched_key)
    stat = requested.stat()
    if not snapshot or stat.st_size != snapshot["size"] or stat.st_mtime_ns != snapshot["mtime_ns"]:
        raise ValueError("SOURCE_IMAGE_CHANGED_RESTART_IMPORT")
    total = snapshot["size"]
    if total <= 0 or total > MAX_PROJECT:
        raise ValueError("IMAGE_SIZE_LIMIT")
    offset = payload.get("offset")
    if not isinstance(offset, int) or offset < 0 or offset >= total:
        raise ValueError("INVALID_IMAGE_OFFSET")
    with requested.open("rb") as handle:
        handle.seek(offset)
        raw = handle.read(CHUNK)
    return {"path": str(requested), "offset": offset, "total": total,
            "base64": base64.b64encode(raw).decode("ascii"),
            "done": offset + len(raw) >= total}


def begin_resize_save(payload):
    global resize_save_stage
    active = checked_session(payload)
    requested = Path(payload.get("path") or "").expanduser().resolve(strict=True)
    if requested != active["source"].resolve():
        raise ValueError("ONLY_THE_ACTIVE_PROJECT_CAN_BE_SAVED")
    if hashlib.sha256(active["source"].read_bytes()).hexdigest() != active["sha256"]:
        raise ValueError("SOURCE_CHANGED_RESTART_IMPORT")
    size = payload.get("size")
    if not isinstance(size, int) or size < 1 or size > MAX_OUTPUT:
        raise ValueError("RESIZE_OUTPUT_SIZE_LIMIT")
    project_root = active["source"].parent.resolve()
    output_dir = project_root / "SpineResizeResults"
    if output_dir.exists():
        if output_dir.is_symlink() or not output_dir.resolve().is_relative_to(project_root):
            raise ValueError("UNSAFE_RESIZE_OUTPUT_DIRECTORY")
    else:
        output_dir.mkdir(mode=0o700, parents=True, exist_ok=False)
    filename = payload.get("filename")
    if (not isinstance(filename, str) or not filename or Path(filename).name != filename
            or "/" in filename or "\\" in filename):
        raise ValueError("INVALID_RESIZE_OUTPUT_FILENAME")
    if not filename.lower().endswith(".zip") or filename in (".", ".."):
        raise ValueError("RESIZE_OUTPUT_MUST_BE_A_ZIP_BUNDLE")
    target = output_dir / filename
    stem, suffix = target.stem, target.suffix
    counter = 2
    while target.exists():
        target = output_dir / f"{stem}-{counter}{suffix}"
        counter += 1
    fd, temporary = tempfile.mkstemp(prefix=".spine-resize-", suffix=".tmp", dir=str(output_dir))
    os.close(fd)
    if resize_save_stage and resize_save_stage.get("temp"):
        try:
            resize_save_stage["temp"].unlink(missing_ok=True)
        except OSError:
            pass
    resize_save_stage = {
        "id": uuid.uuid4().hex, "session": active["id"], "source": active["source"],
        "source_sha256": active["sha256"], "temp": Path(temporary), "target": target,
        "expected": size, "written": 0, "created": time.time(),
    }
    return {"stage": resize_save_stage["id"], "path": str(target), "size": size}


def write_resize_save_chunk(payload):
    active = resize_save_stage
    if not active or payload.get("stage") != active["id"]:
        raise ValueError("INVALID_RESIZE_SAVE_STAGE")
    if time.time() - active["created"] > 600:
        active["temp"].unlink(missing_ok=True)
        raise ValueError("RESIZE_SAVE_STAGE_EXPIRED")
    offset = payload.get("offset")
    if not isinstance(offset, int) or offset != active["written"]:
        raise ValueError("INVALID_RESIZE_SAVE_OFFSET")
    encoded = payload.get("base64")
    if not isinstance(encoded, str):
        raise ValueError("INVALID_RESIZE_SAVE_CHUNK")
    raw = base64.b64decode(encoded, validate=True)
    if not raw or len(raw) > CHUNK or active["written"] + len(raw) > active["expected"]:
        raise ValueError("INVALID_RESIZE_SAVE_CHUNK_SIZE")
    with active["temp"].open("ab") as handle:
        handle.write(raw)
    active["written"] += len(raw)
    return {"written": active["written"], "expected": active["expected"]}


def finish_resize_save(payload):
    global resize_save_stage
    active = resize_save_stage
    if not active or payload.get("stage") != active["id"]:
        raise ValueError("INVALID_RESIZE_SAVE_STAGE")
    if active["written"] != active["expected"]:
        raise ValueError("INCOMPLETE_RESIZE_SAVE")
    project_session = checked_session({"session": active["session"]})
    source_stat = project_session["source"].stat()
    if source_stat.st_size != project_session["source_size"] or source_stat.st_mtime_ns != project_session["source_mtime_ns"]:
        active["temp"].unlink(missing_ok=True)
        resize_save_stage = None
        raise ValueError("SOURCE_CHANGED_RESTART_IMPORT")
    project_root = project_session["source"].parent.resolve()
    output_dir = active["target"].parent
    if output_dir.is_symlink() or not output_dir.resolve().is_relative_to(project_root):
        active["temp"].unlink(missing_ok=True)
        resize_save_stage = None
        raise ValueError("UNSAFE_RESIZE_OUTPUT_DIRECTORY")
    if active["target"].exists():
        active["temp"].unlink(missing_ok=True)
        resize_save_stage = None
        raise ValueError("RESIZE_OUTPUT_ALREADY_EXISTS")
    os.replace(active["temp"], active["target"])
    result = {"ok": True, "path": str(active["target"])}
    resize_save_stage = None
    return result


def ping(_):
    system = platform.system()
    capabilities = ["multi-slot-clipping", "weighted-clipping", "atlas-region-page-textures"]
    if system == "Darwin":
        capabilities.extend(["verified-editor-open", "originating-editor-open"])
    return {
        "connected": True,
        "protocol": "spinemask/1",
        "platform": system,
        "capabilities": capabilities,
    }


HANDLERS = {
    "ping": ping,
    "get_open_file_path": get_open_file_path,
    "get_open_spine_file": get_open_spine_file,
    "read_project_chunk": read_project_chunk,
    "get_sibling_images": get_sibling_images,
    "read_file_chunk": read_file_chunk,
    "begin_resize_save": begin_resize_save,
    "write_resize_save_chunk": write_resize_save_chunk,
    "finish_resize_save": finish_resize_save,
    "open_project": open_project,
    "choose_project": choose_project,
    "begin_import": begin_import,
    "import_chunk": import_chunk,
    "finish_import": finish_import,
    "read_import_chunk": read_import_chunk,
    "read_chunk": read_chunk,
    "begin_result": begin_result,
    "write_chunk": write_chunk,
    "commit_result": commit_result,
}


def main():
    while True:
        try:
            item = recv()
            if item is None:
                break
            fn = HANDLERS.get(item.get("method"))
            if not fn:
                raise ValueError("UNSUPPORTED_NATIVE_METHOD")
            result = fn(item.get("params") or {})
            reply({"id": item.get("id"), "result": result})
        except (ValueError, KeyError, TypeError, OSError, json.JSONDecodeError) as exc:
            reply({"id": (item or {}).get("id") if "item" in locals() and isinstance(item, dict) else None,
                   "error": str(exc)[:180]})
        except Exception:
            reply({"id": (item or {}).get("id") if "item" in locals() and isinstance(item, dict) else None,
                   "error": "NATIVE_HOST_INTERNAL_ERROR"})


if __name__ == "__main__":
    main()
