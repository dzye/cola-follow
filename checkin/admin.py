"""Local NAS operator entry. No session values, site pages or credentials are printed."""
import argparse
import os
from pathlib import Path
from .bridge import Ledger
from .nas import Scheduler, SITES, clock


def run(root, command):
    backend=Scheduler(root,Ledger(root))
    day=clock().date().isoformat()
    if command=='audit':
        for site in SITES:
            backend.execute(site,day,audit=True)
    elif command=='continue-luna':
        if backend.may_act("lunacd",day) and backend.reserve("lunacd",day,continuation=True):
            backend.execute("lunacd",day,continuation=True)


if __name__=='__main__':
    os.umask(0o077)
    parser=argparse.ArgumentParser()
    parser.add_argument("command",choices=['audit','continue-luna'])
    run(Path(os.environ.get("CHECKIN_DATA","/report")),parser.parse_args().command)
