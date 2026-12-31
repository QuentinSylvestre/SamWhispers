"""Start of the installed app: one program that plays every role.

``SamWhispers`` runs the supervisor (tray, settings page), ``SamWhispers worker``
the dictation and ``SamWhispers overlay`` the overlay window. Keep what runs
before the supervisor is loaded to a minimum: it must work even in a version
whose other code doesn't.
"""

from __future__ import annotations

import logging
import os
import sys


def _log_early() -> logging.Handler | None:
    """Write to the usual log file until the supervisor sets up its own logging."""
    from samwhispers.history import resolve_data_dir

    try:
        path = resolve_data_dir() / "samwhispers.log"
        path.parent.mkdir(parents=True, exist_ok=True)
        handler = logging.FileHandler(path, encoding="utf-8")
    except OSError:
        return None
    handler.setFormatter(
        logging.Formatter("%(asctime)s %(levelname)-8s %(name)s: %(message)s", "%m-%d %H:%M:%S")
    )
    root = logging.getLogger()
    root.addHandler(handler)
    root.setLevel(logging.INFO)
    return handler


def _remove_login_entry(_version: str) -> None:
    from samwhispers import autostart

    try:
        autostart.disable()
    except Exception:
        pass  # never block the uninstall


def _run_app() -> None:
    import velopack  # type: ignore[import-not-found,unused-ignore]

    from samwhispers import updates
    from samwhispers.singleinstance import is_running

    first = not is_running()
    # Handles install and uninstall, then installs an update downloaded earlier,
    # unless SamWhispers is running: that would close it, maybe mid-dictation.
    app = velopack.App().on_before_uninstall_fast_callback(_remove_login_entry)
    app.set_auto_apply_on_startup(first and updates.packages_are_safe()).run()

    if first:
        handler = _log_early()
        try:
            updates.update_before_start(sys.argv[1:])
            updates.mark_starting()
        except Exception:
            logging.getLogger("samwhispers").exception("Early update check failed")
        finally:
            if handler is not None:
                logging.getLogger().removeHandler(handler)
                handler.close()

    try:
        from samwhispers.supervisor import main as supervisor_main

        supervisor_main()
    except Exception:
        # There is no terminal to show it
        logging.getLogger("samwhispers").exception("SamWhispers stopped unexpectedly")
        raise


def main() -> None:
    from samwhispers.launch import (
        bundle_dir,
        find_bundled_libraries,
        leave_old_version_folder,
        use_system_libraries,
    )

    use_system_libraries()
    leave_old_version_folder()
    if sys.platform == "linux":
        find_bundled_libraries()
        # xclip is bundled; one that is installed comes first
        os.environ["PATH"] = f"{os.environ.get('PATH', '')}:{bundle_dir() / 'bin'}"
    role = sys.argv[1] if len(sys.argv) > 1 else ""
    if role == "worker":
        from samwhispers.__main__ import main as worker_main

        worker_main()
    elif role == "overlay":
        from samwhispers.overlay import main as overlay_main

        overlay_main()
    else:
        _run_app()


if __name__ == "__main__":
    main()
