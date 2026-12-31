"""One serial maintenance worker per exclusively locked v2 database."""

import logging
import threading

from . import cleanup, refill, watches
from .common import now


def start(store, hub):
    stop = threading.Event()
    with store.transaction(True) as db:
        db.execute(
            "UPDATE maintenance_runs SET status='unknown',ended=?,summary='上次执行中断，请核对原任务' WHERE status='running'",
            (now(),),
        )
        db.execute("UPDATE refill SET observed='{}'")
        db.execute("UPDATE cleanup_rules SET due=? WHERE days>0", (now(),))

    def loop():
        while not stop.is_set():
            for tick in (cleanup.tick, refill.tick, watches.tick):
                if stop.is_set():
                    return
                try:
                    tick(store, hub)
                except Exception as exc:
                    logging.getLogger(__name__).warning(
                        "%s: %s", tick.__module__, type(exc).__name__
                    )
                    with store.transaction(True) as db:
                        db.execute(
                            "UPDATE maintenance_runs SET status='unknown',ended=?,summary='检查中断，请核对原任务' WHERE status='running' AND kind IN ('watch','rss','cleanup','refill')",
                            (now(),),
                        )
                        if tick == refill.tick:
                            db.execute("UPDATE refill SET observed='{}'")
            stop.wait(10)

    worker = threading.Thread(target=loop, name="cola2-maintenance", daemon=True)
    worker.start()

    def end():
        stop.set()
        worker.join()

    return end
