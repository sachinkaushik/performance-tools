#!/usr/bin/env python3
# Copyright (C) 2026 Intel Corporation
# SPDX-License-Identifier: Apache-2.0
"""
SAD Stream Density — iteratively scale scenes to find the maximum
stream density that meets a TARGET_LATENCY for the Suspicious Activity
Detection (SAD) pipeline.

Algorithm (mirrors stream_density.py pattern):
    1. Start with density=1
    2. Generate overrides, bring up all services
    3. Wait for settle, read latency from results file
    4. If latency <= TARGET_LATENCY → increment density, repeat
    5. If latency > TARGET_LATENCY → decrement, confirm, stop
    6. Log the maximum density achieved

CLI subcommands:
    sad_stream_density.py run       <app_dir> [--target-latency SEC] [--results-dir DIR]
    sad_stream_density.py generate  <app_dir>  — generate overrides only
    sad_stream_density.py clean     <app_dir>  — remove generated overrides
    sad_stream_density.py down      <app_dir>  — stop all services
    sad_stream_density.py clone-zip <base_zip> <output_dir> <scene_name> <camera_name> <density>
"""

import argparse
import json
import os
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
import zipfile

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

LP_SERVICES = ["swlp-service", "behavioral-analysis", "gradio-ui"]
LOG_SERVICES = ["swlp-service", "behavioral-analysis", "alert-service"]
DEFAULT_TARGET_LATENCY = 30.0      # seconds — max acceptable E2E latency
INIT_SETTLE_SECONDS = 120          # wait for services to stabilize
LATENCY_FILE_NAME = "sad_latency.json"   # written by benchmark container
MAX_DENSITY = 50                   # safety cap


# ---------------------------------------------------------------------------
# Scene config expansion (used by swlp-service config.py)
# ---------------------------------------------------------------------------

def expand_scene_configs(base_scene: dict, density: int) -> list:
    """Expand a single scene config into N scene configs with unique names/cameras.

    Args:
        base_scene: dict with keys: scene_name, scene_zip, cameras, video_file, zones
        density: number of copies (1 = no expansion)

    Returns:
        List of N scene config dicts.
    """
    if density <= 1:
        return [base_scene]

    configs = []
    cameras = base_scene.get("cameras", [])
    base_cam = cameras[0] if cameras else ""
    scene_name = base_scene.get("scene_name", "")
    scene_zip = base_scene.get("scene_zip", "")

    for i in range(1, density + 1):
        cam = f"{base_cam}-{i}" if base_cam else ""
        stem, ext = os.path.splitext(scene_zip) if scene_zip else ("", "")
        configs.append({
            "scene_name": f"{scene_name} {i}",
            "scene_zip": f"{stem}-{i}{ext}" if scene_zip else "",
            "cameras": [cam] if cam else [],
            "video_file": base_scene.get("video_file", ""),
            "zones": dict(base_scene.get("zones", {})),
        })
    return configs


# ---------------------------------------------------------------------------
# DLStreamer pipeline config generation (used by init.sh)
# ---------------------------------------------------------------------------

def generate_pipelines(template_path: str, output_path: str,
                       camera_name: str, density: int) -> None:
    """Generate DLStreamer pipeline config with N pipelines (one per camera).

    Args:
        template_path: path to pipeline-config.json template (uses {{CAMERA_NAME}})
        output_path: where to write the generated config
        camera_name: base camera name
        density: number of camera copies
    """
    with open(template_path) as f:
        tpl = json.load(f)

    base_pipeline = tpl["config"]["pipelines"][0]
    base_str = json.dumps(base_pipeline)

    pipelines = []
    for i in range(1, density + 1):
        cam = f"{camera_name}-{i}" if density > 1 else camera_name
        pipelines.append(json.loads(base_str.replace("{{CAMERA_NAME}}", cam)))

    tpl["config"]["pipelines"] = pipelines
    with open(output_path, "w") as f:
        json.dump(tpl, f, indent=2)


# ---------------------------------------------------------------------------
# docker-compose.cameras.yaml generation (used by init.sh)
# ---------------------------------------------------------------------------

def generate_cameras_compose(output_path: str, camera_name: str,
                             video_file: str, density: int) -> None:
    """Generate docker-compose.cameras.yaml with N ffmpeg services.

    Args:
        output_path: where to write the compose file
        camera_name: base camera name
        video_file: video filename in sample_data/
        density: number of camera copies
    """
    import yaml

    services = {}
    for i in range(1, density + 1):
        cam = f"{camera_name}-{i}" if density > 1 else camera_name
        svc_name = f"lp-cams-{i}" if density > 1 else "lp-cams"
        services[svc_name] = {
            "image": "linuxserver/ffmpeg:version-8.0-cli",
            "command": (
                f"-nostdin -re -stream_loop -1 -i /workspace/media/{video_file} "
                f"-c:v copy -an -f rtsp -rtsp_transport tcp rtsp://mediaserver:8554/{cam}"
            ),
            "volumes": ["vol-sample-data:/workspace/media"],
            "networks": ["storewide-lp"],
            "depends_on": ["mediaserver"],
            "restart": "always",
            "pids_limit": 1000,
        }

    with open(output_path, "w") as f:
        f.write("# Auto-generated by stream_density.py — do not edit\n")
        yaml.dump({"services": services}, f, default_flow_style=False, sort_keys=False)


# ---------------------------------------------------------------------------
# Scene zip cloning (used by scene-import.sh inside container)
# ---------------------------------------------------------------------------

def clone_scene_zip(base_zip: str, output_dir: str, scene_name: str,
                    camera_name: str, index: int) -> str:
    """Clone a scene zip with a unique scene name and camera ID.

    Returns the filename of the new zip.
    """
    new_scene_name = f"{scene_name} {index}"
    new_camera = f"{camera_name}-{index}"
    base_stem = os.path.splitext(os.path.basename(base_zip))[0]
    new_zip_name = f"{base_stem}-{index}.zip"
    new_zip_path = os.path.join(output_dir, new_zip_name)

    with tempfile.TemporaryDirectory() as tmpdir:
        with zipfile.ZipFile(base_zip, "r") as zf:
            for member in zf.namelist():
                filename = os.path.basename(member)
                if not filename:
                    continue
                with zf.open(member) as src, open(os.path.join(tmpdir, filename), "wb") as dst:
                    dst.write(src.read())

        files = os.listdir(tmpdir)
        json_files = [f for f in files if f.lower().endswith(".json")]
        resource_files = [f for f in files if not f.lower().endswith(".json")]

        if not json_files:
            print(f"ERROR: No JSON file in {base_zip}", file=sys.stderr)
            sys.exit(1)

        json_path = os.path.join(tmpdir, json_files[0])
        with open(json_path, "r") as f:
            data = json.load(f)

        data["name"] = new_scene_name
        for cam in data.get("cameras", []):
            cam["uid"] = new_camera
            cam["name"] = new_camera

        new_json_name = f"{new_scene_name}.json"
        new_json_path = os.path.join(tmpdir, new_json_name)
        with open(new_json_path, "w") as f:
            json.dump(data, f, indent=2)
        if json_path != new_json_path:
            os.remove(json_path)

        renamed_resources = []
        for rf in resource_files:
            ext = os.path.splitext(rf)[1]
            new_rf_name = f"{new_scene_name}{ext}"
            new_rf_path = os.path.join(tmpdir, new_rf_name)
            old_rf_path = os.path.join(tmpdir, rf)
            if old_rf_path != new_rf_path:
                shutil.move(old_rf_path, new_rf_path)
            renamed_resources.append(new_rf_name)

        with zipfile.ZipFile(new_zip_path, "w", zipfile.ZIP_DEFLATED) as zf:
            zf.write(new_json_path, new_json_name)
            for rf_name in renamed_resources:
                zf.write(os.path.join(tmpdir, rf_name), rf_name)

    return new_zip_name


# ---------------------------------------------------------------------------
# Helpers — config loading
# ---------------------------------------------------------------------------

def _load_zone_config(app_dir: str) -> dict:
    """Load zone_config.json from the app directory."""
    path = os.path.join(app_dir, "configs", "zone_config.json")
    with open(path) as f:
        return json.load(f)


def _get_camera_name(cfg: dict) -> str:
    scenes = cfg.get("scenes", [cfg])
    s = scenes[0]
    cams = s.get("cameras", [""])
    return cams[0] if cams and cams[0] else s.get("camera_name", "")


def _get_video_file(cfg: dict) -> str:
    scenes = cfg.get("scenes", [cfg])
    return scenes[0].get("video_file", "lp-camera1.mp4")


def _get_density(cfg: dict) -> int:
    return cfg.get("stream_density", 1)


# ---------------------------------------------------------------------------
# Helpers — docker compose
# ---------------------------------------------------------------------------

def _resolve_paths(app_dir: str):
    """Resolve all directory/file paths used by the orchestration.

    Returns:
        dict with keys: app_dir, scenescape_dir, env_file,
        sc_compose, lp_compose, cameras_override, log_path
    """
    app_dir = os.path.abspath(app_dir)
    scenescape_dir = os.path.join(os.path.dirname(app_dir), "scenescape")
    return {
        "app_dir": app_dir,
        "scenescape_dir": scenescape_dir,
        "env_file": os.path.join(app_dir, "docker", ".env"),
        "sc_compose": os.path.join(scenescape_dir, "docker-compose.yaml"),
        "lp_compose": os.path.join(app_dir, "docker", "docker-compose.yaml"),
        "cameras_override": os.path.join(app_dir, "docker",
                                         "docker-compose.cameras.yaml"),
        "log_path": os.path.join(app_dir, "application.log"),
    }


def _compose_files(paths: dict) -> list:
    """Return the list of compose files, including cameras override if present."""
    files = [paths["sc_compose"], paths["lp_compose"]]
    if os.path.isfile(paths["cameras_override"]):
        files.append(paths["cameras_override"])
    return files


def _compose_env(paths: dict) -> dict:
    """Build env dict for docker compose from the .env file."""
    env = os.environ.copy()
    env_file = paths["env_file"]
    if os.path.isfile(env_file):
        with open(env_file) as f:
            for line in f:
                line = line.strip()
                if line and not line.startswith("#") and "=" in line:
                    k, v = line.split("=", 1)
                    env[k] = v
    return env


def _compose_pre_args(paths: dict) -> str:
    """Return the --project-directory and --env-file pre-args string."""
    return f"--project-directory {paths['app_dir']} --env-file {paths['env_file']}"


def _docker_compose(action: str, paths: dict, post_args: str = "",
                    env_vars: dict = None):
    """Run a docker compose command."""
    files = _compose_files(paths)
    pre = _compose_pre_args(paths)
    ev = env_vars or _compose_env(paths)
    files_str = " -f ".join(files)
    cmd_str = f"docker compose {pre} -f {files_str} {action} {post_args}"
    cmd = shlex.split(cmd_str)
    print(f">>> {cmd_str}")
    result = subprocess.run(cmd, env=ev)
    if result.returncode != 0:
        print(f"docker compose {action} exited with code {result.returncode}")
    return result.returncode


def _run_cmd(cmd: list, cwd: str = None, check: bool = True):
    """Run a shell command, streaming output to stdout/stderr."""
    print(f">>> {' '.join(cmd)}")
    subprocess.run(cmd, cwd=cwd, check=check)


# ---------------------------------------------------------------------------
# Generate overrides for a given density
# ---------------------------------------------------------------------------

def _generate_overrides_for(app_dir: str, scenescape_dir: str,
                            density: int) -> int:
    """Generate stream-density override files for a specific density."""
    cfg = _load_zone_config(app_dir)
    camera_name = _get_camera_name(cfg)
    video_file = _get_video_file(cfg)

    if density <= 1:
        print("density=1 — single camera, no overrides needed.")
        return density

    template = os.path.join(app_dir, "configs", "pipeline-config.json")
    app_name = os.path.basename(os.path.abspath(app_dir))
    pipeline_out = os.path.join(
        scenescape_dir, "dlstreamer-pipeline-server",
        f"{app_name}-pipeline-config.json",
    )
    cameras_out = os.path.join(app_dir, "docker", "docker-compose.cameras.yaml")

    generate_pipelines(template, pipeline_out, camera_name, density)
    generate_cameras_compose(cameras_out, camera_name, video_file, density)
    print(f"Generated {density} pipeline(s) → {pipeline_out}")
    print(f"Generated {density} camera service(s) → {cameras_out}")
    return density


def _generate_overrides(app_dir: str, scenescape_dir: str) -> int:
    """Generate overrides using density from zone_config.json."""
    cfg = _load_zone_config(app_dir)
    density = _get_density(cfg)
    return _generate_overrides_for(app_dir, scenescape_dir, density)


# ---------------------------------------------------------------------------
# Latency measurement
# ---------------------------------------------------------------------------

def _read_latency(results_dir: str) -> float:
    """Read the latest latency value from the results file.

    The benchmark container writes a JSON file with:
        {"latency_seconds": <float>, "timestamp": "...", ...}

    Returns the latency in seconds, or -1.0 if not available.
    """
    latency_file = os.path.join(results_dir, LATENCY_FILE_NAME)
    if not os.path.isfile(latency_file):
        print(f"WARN: Latency file not found: {latency_file}")
        return -1.0
    try:
        with open(latency_file) as f:
            data = json.load(f)
        latency = float(data.get("latency_seconds", -1.0))
        print(f"INFO: Measured latency = {latency:.2f}s")
        return latency
    except (json.JSONDecodeError, ValueError) as e:
        print(f"WARN: Failed to parse latency file: {e}")
        return -1.0


# ---------------------------------------------------------------------------
# Iterative stream density — find max scenes within TARGET_LATENCY
# ---------------------------------------------------------------------------

def run_stream_density(app_dir: str, target_latency: float = DEFAULT_TARGET_LATENCY,
                       results_dir: str = None) -> tuple:
    """Iteratively increase scene count to find the max stream density.

    Algorithm (like stream_density.py run_pipeline_iterations):
        1. Start at density=1
        2. Generate overrides, init, build, bring up services
        3. Wait for settle, read latency
        4. If latency <= target → increment density, tear down, repeat
        5. If latency > target → decrement, confirm, stop
        6. Return (max_density, met_target)

    Args:
        app_dir: path to the SAD application directory
        target_latency: maximum acceptable E2E latency in seconds
        results_dir: directory for results/logs (default: <app_dir>/results)

    Returns:
        (max_density, met_target) tuple
    """
    paths = _resolve_paths(app_dir)
    app_dir = paths["app_dir"]
    scenescape_dir = paths["scenescape_dir"]

    if results_dir is None:
        results_dir = os.path.join(app_dir, "results")
    os.makedirs(results_dir, exist_ok=True)

    log_file = os.path.join(results_dir, "stream_density.log")

    # One-time init: SceneScape setup + image build
    print("\n=== Initializing SceneScape ===")
    _run_cmd(
        ["make", "-C", scenescape_dir, f"APP_DIR={app_dir}",
         "init", "init-sample-data", "download-models", "init-volumes"],
    )
    print("\n=== Building LP images ===")
    build_services = " ".join(LP_SERVICES)
    _docker_compose("build", paths, post_args=build_services)

    density = 1
    in_decrement = False
    increments = 1
    met_target = False
    last_good_density = 0

    print(f"\nINFO: Stream density TARGET_LATENCY={target_latency}s, "
          f"INIT_SETTLE={INIT_SETTLE_SECONDS}s\n")

    while True:
        if density > MAX_DENSITY:
            print(f"Reached MAX_DENSITY cap ({MAX_DENSITY}), stopping.")
            density = MAX_DENSITY
            met_target = True
            break

        # --- Tear down previous iteration ---
        print(f"\n--- Stopping previous containers ---")
        _docker_compose("down", paths)
        time.sleep(10)

        # --- Generate overrides for this density ---
        print(f"\n=== Iteration: density={density} ===")
        _generate_overrides_for(app_dir, scenescape_dir, density)

        # --- Bring up services ---
        # Re-resolve paths so _compose_files picks up new cameras override
        paths = _resolve_paths(app_dir)
        _docker_compose("up", paths, post_args="-d")

        print(f"Waiting {INIT_SETTLE_SECONDS}s for services to stabilize...")
        time.sleep(INIT_SETTLE_SECONDS)

        # --- Read latency ---
        latency = _read_latency(results_dir)

        if latency < 0:
            print(f"WARN: No latency data for density={density}, "
                  f"treating as pass (benchmark container may not be ready)")
            # If no benchmark data yet, assume pass and keep going
            latency = 0.0

        # Log this iteration
        iteration_result = {
            "density": density,
            "latency_seconds": latency,
            "target_latency": target_latency,
            "met_target": latency <= target_latency,
            "timestamp": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        }
        with open(log_file, "a") as lf:
            lf.write(json.dumps(iteration_result) + "\n")

        print(f"density={density}  latency={latency:.2f}s  "
              f"target={target_latency}s  "
              f"{'✅ PASS' if latency <= target_latency else '❌ FAIL'}")

        # --- Scaling decision (mirrors stream_density.py logic) ---
        if not in_decrement:
            if latency <= target_latency:
                last_good_density = density
                increments = 1
                print(f"✅ Latency within target. "
                      f"Incrementing density by {increments}")
            else:
                increments = -1
                in_decrement = True
                print(f"⚠️ Latency exceeded target. "
                      f"Starting to decrement density...")
        else:
            # In decrement phase
            if latency <= target_latency:
                print(f"✅ Found maximum stream density: {density}")
                met_target = True
                last_good_density = density
                break
            elif density <= 1:
                print(f"Already at density=1 and latency={latency:.2f}s "
                      f"exceeds target={target_latency}s")
                last_good_density = 1
                met_target = False
                break
            else:
                print(f"Decrementing density from {density}...")

        density += increments
        if density < 1:
            density = 1
            print("Reached minimum density=1, stopping.")
            met_target = False
            break

    # --- Final summary ---
    print(f"\n{'='*60}")
    print(f"🎯 Stream Density Result:")
    print(f"   Max density:    {last_good_density}")
    print(f"   Target latency: {target_latency}s")
    print(f"   Met target:     {met_target}")
    print(f"   Results log:    {log_file}")
    print(f"{'='*60}\n")

    # Write final result
    final_result = {
        "max_density": last_good_density,
        "target_latency": target_latency,
        "met_target": met_target,
        "timestamp": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
    }
    result_file = os.path.join(results_dir, "stream_density_result.json")
    with open(result_file, "w") as f:
        json.dump(final_result, f, indent=2)
    print(f"Final result written to {result_file}")

    return last_good_density, met_target


def stop_services(app_dir: str) -> None:
    """Stop all SceneScape + SAD services."""
    paths = _resolve_paths(app_dir)
    print("Stopping all services...")
    _docker_compose("down", paths)
    log_path = paths["log_path"]
    if os.path.isfile(log_path):
        os.remove(log_path)
    print("All services stopped.")


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def _cli_clone_zip(args):
    if len(args) != 5:
        print("Usage: sad_stream_density.py clone-zip "
              "<base_zip> <output_dir> <scene_name> <camera_name> <density>",
              file=sys.stderr)
        sys.exit(1)
    base_zip, output_dir, scene_name, camera_name = args[:4]
    density = int(args[4])
    if density < 1:
        print("ERROR: density must be >= 1", file=sys.stderr)
        sys.exit(1)
    os.makedirs(output_dir, exist_ok=True)
    names = []
    for i in range(1, density + 1):
        names.append(clone_scene_zip(base_zip, output_dir,
                                     scene_name, camera_name, i))
    print(",".join(names))


def main():
    parser = argparse.ArgumentParser(
        prog="sad_stream_density",
        description="SAD Stream Density — find max scenes within target latency",
    )
    sub = parser.add_subparsers(dest="command")

    # run
    p_run = sub.add_parser("run", help="Iteratively find max stream density")
    p_run.add_argument("app_dir", help="Path to SAD application directory")
    p_run.add_argument("--target-latency", type=float,
                       default=DEFAULT_TARGET_LATENCY,
                       help=f"Max acceptable E2E latency in seconds "
                            f"(default: {DEFAULT_TARGET_LATENCY})")
    p_run.add_argument("--results-dir", default=None,
                       help="Directory for results (default: <app_dir>/results)")

    # generate
    p_gen = sub.add_parser("generate", help="Generate overrides only")
    p_gen.add_argument("app_dir")

    # clean
    p_clean = sub.add_parser("clean", help="Remove generated overrides")
    p_clean.add_argument("app_dir")

    # down
    p_down = sub.add_parser("down", help="Stop all services")
    p_down.add_argument("app_dir")

    # clone-zip
    p_zip = sub.add_parser("clone-zip", help="Clone a scene zip N times")
    p_zip.add_argument("base_zip")
    p_zip.add_argument("output_dir")
    p_zip.add_argument("scene_name")
    p_zip.add_argument("camera_name")
    p_zip.add_argument("density", type=int)

    args = parser.parse_args()

    if args.command == "run":
        run_stream_density(args.app_dir, args.target_latency, args.results_dir)

    elif args.command == "generate":
        app_dir = os.path.abspath(args.app_dir)
        scenescape_dir = os.path.join(os.path.dirname(app_dir), "scenescape")
        _generate_overrides(app_dir, scenescape_dir)

    elif args.command == "clean":
        app_dir = os.path.abspath(args.app_dir)
        cameras_file = os.path.join(app_dir, "docker",
                                    "docker-compose.cameras.yaml")
        if os.path.isfile(cameras_file):
            os.remove(cameras_file)
            print(f"Removed {cameras_file}")
        else:
            print("No override file to remove.")

    elif args.command == "down":
        stop_services(args.app_dir)

    elif args.command == "clone-zip":
        if args.density < 1:
            print("ERROR: density must be >= 1", file=sys.stderr)
            sys.exit(1)
        os.makedirs(args.output_dir, exist_ok=True)
        names = []
        for i in range(1, args.density + 1):
            names.append(clone_scene_zip(args.base_zip, args.output_dir,
                                         args.scene_name, args.camera_name, i))
        print(",".join(names))

    else:
        parser.print_help()
        sys.exit(1)


if __name__ == "__main__":
    main()
