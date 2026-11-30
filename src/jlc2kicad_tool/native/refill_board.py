"""Refill and serialize one board using the Python shipped with the verified KiCad CLI."""
import json
import os
from pathlib import Path
import sys
from time import perf_counter


def main(source, target, version, commit):
    try:
        import wx
        import pcbnew
    except ImportError as error:
        print(f"KiCad Python bindings unavailable: {error}", file=sys.stderr, flush=True)
        return 78

    app = wx.App(False)
    app.SetAssertMode(wx.APP_ASSERT_SUPPRESS)
    wx.Log.SetActiveTarget(wx.LogStderr())
    identity = {"version": pcbnew.Version(), "commit": pcbnew.GetCommitHash()}
    if identity != {"version": version, "commit": commit}:
        print(f"KiCad Python identity mismatch: {identity}", file=sys.stderr, flush=True)
        return 78

    started = perf_counter()
    board = pcbnew.LoadBoard(source)
    if not board:
        raise RuntimeError("KiCad failed to load the PCB")
    loaded = perf_counter()
    zones = board.Zones()
    if len(zones) and not pcbnew.ZONE_FILLER(board).Fill(zones):
        raise RuntimeError("KiCad zone refill failed")
    filled = perf_counter()
    if not pcbnew.SaveBoard(target, board) or not Path(target).is_file():
        raise RuntimeError("KiCad failed to save the refilled PCB")
    print(json.dumps({**identity, "zones": len(zones), "load_seconds": loaded - started,
                      "refill_seconds": filled - loaded, "save_seconds": perf_counter() - filled}), flush=True)
    return 0


if __name__ == "__main__":
    # wx and SWIG share process-global state. All data is flushed before native teardown.
    os._exit(main(*sys.argv[1:]))
