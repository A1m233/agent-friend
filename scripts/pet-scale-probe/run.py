"""Local pet-size snapshots and explicitly selected dev calibration experiments."""

import argparse
import importlib.util
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--log-dir", type=Path)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--replay", action="store_true")
    mode.add_argument("--inspect-dev", action="store_true")
    mode.add_argument("--calibration-replay", action="store_true")
    mode.add_argument("--menu-replay", action="store_true")
    parser.add_argument("--settings", type=Path)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--desktop", action="store_true")
    args = parser.parse_args()
    if args.inspect_dev or args.calibration_replay or args.menu_replay:
        scenario = "inspect"
        if args.calibration_replay:
            scenario = "calibration"
        elif args.menu_replay:
            scenario = "menu"
        return subprocess.run(
            [
                "node",
                str(Path(__file__).with_name("desktop.mjs")),
                str(args.output.resolve()),
                scenario,
            ],
            cwd=Path(__file__).resolve().parents[2],
            check=True,
        ).returncode
    if not args.replay and not args.log_dir:
        parser.error("--log-dir is required unless --replay is selected")
    args.output.mkdir(parents=True, exist_ok=False)
    if args.replay:
        result = subprocess.run(
            ["node", str(Path(__file__).with_name("replay.mjs"))],
            cwd=Path(__file__).resolve().parents[2],
            capture_output=True,
            text=True,
            check=True,
        )
        report = json.loads(result.stdout)
        (args.output / "replay.json").write_text(json.dumps(report, indent=2), encoding="utf-8")
        print(result.stdout)
        return 0
    report = {
        "limitations": [
            "Live logs are not an atomic snapshot; missing samples do not prove unchanged size."
        ],
        "errors": [],
    }
    records = []
    for name in ("pet-input-evidence", "pet-render-evidence", "webview-render-evidence"):
        source = args.log_dir / name
        if source.exists():
            shutil.copytree(source, args.output / name)
            for path in (args.output / name).glob("*.jsonl"):
                for line in path.read_text(encoding="utf-8").splitlines():
                    try:
                        records.append(json.loads(line))
                    except ValueError:
                        report["errors"].append(f"Incomplete/invalid record: {name}/{path.name}")
    render = sorted(
        [r for r in records if isinstance(r.get("recordedAt"), int)],
        key=lambda r: (r["recordedAt"], r.get("recordSeq", 0)),
    )
    changes = []
    previous = None
    for record in render:
        event = record.get("event", {})
        sample = event.get("sample", {})
        key = tuple(sample.get(k) for k in ("rendererId", "dpr", "width", "height"))
        if event.get("kind") == "render-sample" and key != previous:
            changes.append(record)
            previous = key
    report["rendererChanges"] = changes
    report["displayEvents"] = [
        r for r in render if r.get("event", {}).get("kind") == "display-state"
    ]
    report["spriteSamples"] = sorted(
        [r for r in records if "spriteBounds" in r], key=lambda r: r.get("recordedAt", "")
    )
    for name in ("tauri.log", "tauri.log.runtime", "tauri.log.dev"):
        source = args.log_dir / name
        if source.exists():
            lines = source.read_text(encoding="utf-8", errors="replace").splitlines()
            selected = [
                line
                for line in lines
                if any(
                    term in line
                    for term in (
                        "pet overlay",
                        "pet render recovery",
                        "session lock",
                        "display-recovery",
                    )
                )
            ]
            (args.output / name).write_text("\n".join(selected[-1000:]), encoding="utf-8")
    if args.settings:
        settings = json.loads(args.settings.read_text(encoding="utf-8-sig")).get("settings", {})
        model = settings.get("avatarModelId")
        report["settings"] = {
            "avatarModelId": model,
            "modelScalePercent": settings.get("avatarModelScalePercents", {}).get(model),
            "petAvatarSize": settings.get("petAvatarSize"),
            "petMiniScalePercent": settings.get("petMiniScalePercent"),
        }
    if args.desktop:
        if os.name != "nt":
            report["errors"].append("Desktop capture is Windows-only; logs remain available.")
        else:
            spec = importlib.util.spec_from_file_location(
                "desktop_visual_probe", Path(__file__).parents[1] / "desktop-visual" / "run.py"
            )
            module = importlib.util.module_from_spec(spec)
            sys.modules[spec.name] = module
            spec.loader.exec_module(module)
            try:
                report["desktop"] = module.capture_windows_desktop(args.output / "desktop.png")
            except Exception as error:
                report["errors"].append(f"Desktop capture failed: {error}")
    destination = args.output / "summary.json"
    destination.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(destination)
    print(
        json.dumps(
            {
                "settings": report.get("settings"),
                "spriteSamples": len(report["spriteSamples"]),
                "rendererChanges": len(changes),
                "errors": report["errors"],
            },
            ensure_ascii=False,
        )
    )
    return 1 if report["errors"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
