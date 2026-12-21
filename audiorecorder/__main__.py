import sys

from audiorecorder.roombuffer.protocol import WORKER_FLAG
from audiorecorder.shared.desktop.autoupdate.helper import UpdateHelper

if __name__ == "__main__":
    # Before audiorecorder.app, which imports PyQt6: helper modes must not load Qt.
    if UpdateHelper.requested(sys.argv):
        raise SystemExit(UpdateHelper.main(sys.argv[1:]))
    if WORKER_FLAG in sys.argv:
        from audiorecorder.roombuffer.worker import main as worker_main

        raise SystemExit(worker_main(sys.argv[sys.argv.index(WORKER_FLAG) + 1 :]))
    from audiorecorder.app import main

    main()
