#!/usr/bin/env python3
"""Start the BIC satellites in tmux and control them interactively."""

import argparse
import os
import shlex
import shutil
import subprocess
import sys
import time
from pathlib import Path


GROUP = "kobic"
SUPPORTED_SATELLITES = (
    ("EudaqNativeWriter", "Raw"),
    ("NKFADC500", "NOTICE"),
    ("AstroPixV3Astep", "Layer1"),
)
TARGET_STATES = {
    "initialize": "INIT",
    "launch": "ORBIT",
    "start": "RUN",
    "stop": "ORBIT",
    "land": "INIT",
    "shutdown": None,
}


def tmux(*args, check=True):
    return subprocess.run(
        ["tmux", *args], check=check, capture_output=True, text=True
    )


def configured_satellites(config):
    satellites = [
        (kind, name)
        for kind, name in SUPPORTED_SATELLITES
        if config.has_satellite_configuration(f"{kind}.{name}")
    ]
    if not satellites:
        raise ValueError("No supported BIC satellite instances are defined in the configuration.")
    return satellites


def start_session(session, workdir, config_path, timeout, satellites):
    executables = [shutil.which(f"Satellite{kind}") for kind, _ in satellites]
    missing = [
        f"Satellite{kind}"
        for (kind, _), executable in zip(satellites, executables)
        if executable is None
    ]
    if missing:
        raise RuntimeError(f"Executables missing from PATH: {', '.join(missing)}")

    session_id = None
    try:
        console = (
            sys.executable, str(Path(__file__).resolve()), str(config_path),
            "--connect", "--session", session, "--timeout", str(timeout),
        )
        result = tmux(
            "new-session", "-d", "-s", session, "-n", "Controller",
            "-P", "-F", "#{session_id} #{window_index} #{window_id}",
            "-c", str(workdir), *console,
        )
        session_id, first_index, first_window = result.stdout.split()
        tmux("set-option", "-t", session_id, "renumber-windows", "off")
        if first_index != "0":
            tmux("move-window", "-s", first_window, "-t", f"{session_id}:0")

        for index, ((kind, name), executable) in enumerate(zip(satellites, executables), 1):
            window = ("-n", f"{kind}.{name}", "-c", str(workdir))
            command = (executable, "-n", name, "-g", GROUP)
            tmux("new-window", "-d", "-t", f"{session_id}:{index}", *window, *command)
        tmux("select-window", "-t", f"{session_id}:0")
    except subprocess.CalledProcessError:
        if session_id:
            tmux("kill-session", "-t", session_id, check=False)
        raise


def send(ctrl, satellites, command, payload=None):
    responses = {}
    errors = []
    for kind, name in satellites:
        satellite = f"{kind}.{name}"
        try:
            response = ctrl.command(command, payload, kind, name)
        except (KeyError, RuntimeError) as exc:
            errors.append(f"{satellite}: {exc}")
            continue
        if response.success:
            responses[satellite] = response.msg
        else:
            errors.append(f"{satellite}: {response.errmsg}")
    if errors:
        raise RuntimeError("\n".join(errors))
    return responses


def wait_for_state(ctrl, satellites, target, timeout):
    deadline = time.monotonic() + timeout
    while True:
        states = send(ctrl, satellites, "get_state")
        if all(state == target for state in states.values()):
            return
        if {"ERROR", "SAFE"}.intersection(states.values()) or time.monotonic() >= deadline:
            summary = ", ".join(f"{name}={state}" for name, state in states.items())
            raise RuntimeError(f"Could not reach {target}. Latest states: {summary}")
        time.sleep(0.2)


def control(ctrl, config, timeout, satellites):
    print("Commands: initialize, launch, start RUN_ID, stop, land, shutdown, status, exit")
    while True:
        try:
            line = input("BIC> ")
        except (EOFError, KeyboardInterrupt):
            print()
            return
        try:
            parts = shlex.split(line)
            if not parts:
                continue
            command, *args = parts
            if command == "start":
                if len(args) != 1 or not args[0].strip():
                    raise ValueError("Usage: start RUN_ID")
            elif args:
                raise ValueError(f"{command} takes no arguments")

            if command == "exit":
                return
            if command == "status":
                for name, state in send(ctrl, satellites, "get_state").items():
                    print(f"{name}: {state}")
                continue
            if command not in TARGET_STATES:
                raise ValueError(f"Unknown command: {command}")

            payload = config if command == "initialize" else None
            if command == "start":
                payload = args[0]
            send(ctrl, satellites, command, payload)
            target = TARGET_STATES[command]
            if target is None:
                print("All configured satellites accepted shutdown.")
                return
            wait_for_state(ctrl, satellites, target, timeout)
            print(f"All configured satellites reached {target}.")
        except (RuntimeError, ValueError) as exc:
            print(exc, file=sys.stderr)
        except KeyboardInterrupt:
            print("\nWait interrupted. Use status to check the satellites.")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("config", type=Path, help="Constellation configuration file")
    parser.add_argument("--session", default="BIC", help="tmux session name (default: BIC)")
    parser.add_argument("--connect", action="store_true", help="Use an existing BIC session")
    parser.add_argument(
        "--timeout", type=int, default=60, help="Discovery and state wait timeout in seconds"
    )
    parser.add_argument(
        "--workdir", type=Path, default=Path(__file__).resolve().parent.parent,
        help="Satellite working directory (default: Constellation repository root)",
    )
    args = parser.parse_args()
    if args.timeout <= 0:
        parser.error("--timeout must be positive")
    if not args.session or any(char in args.session for char in ".:"):
        parser.error("--session must be nonempty and contain neither '.' nor ':'")
    if not args.connect and not args.workdir.is_dir():
        parser.error("--workdir must be an existing directory")

    ctrl = None
    try:
        from constellation.core.controller import ScriptableController
        from constellation.core.controller_configuration import load_config

        config_path = args.config.resolve()
        config = load_config(config_path)
        satellites = configured_satellites(config)
        session_target = f"={args.session}"
        if args.connect:
            tmux("has-session", "-t", session_target)
        else:
            start_session(args.session, args.workdir.resolve(), config_path, args.timeout, satellites)
            if os.environ.get("TMUX"):
                tmux("switch-client", "-t", session_target)
                return 0
            return subprocess.run(["tmux", "attach-session", "-t", session_target]).returncode

        windows = ["0 Controller"]
        windows.extend(f"{index} {kind}.{name}" for index, (kind, name) in enumerate(satellites, 1))
        print("Windows: " + ", ".join(windows), flush=True)
        ctrl = ScriptableController(GROUP, log_level="WARNING")
        ctrl.await_satellites(
            [f"{kind}.{name}" for kind, name in satellites], timeout=args.timeout
        )
        control(ctrl, config, args.timeout, satellites)
    except subprocess.CalledProcessError as exc:
        print(exc.stderr.strip() or str(exc), file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130
    except Exception as exc:
        print(exc, file=sys.stderr)
        return 1
    finally:
        if ctrl is not None:
            ctrl.terminate()
    return 0


if __name__ == "__main__":
    sys.exit(main())
