import asyncio
import collections
import multiprocessing
import os
import random
import uuid
from concurrent.futures import ProcessPoolExecutor

from accounts import clone, drop

RUNS, FIRST = int(os.environ.get("SIMULATOR_RUNS") or 400), int(os.environ.get("SIMULATOR_FIRST") or 0)
STEPS, WORKERS = 120, 4


def work(job):
    from simulator import run_seeds

    template, seeds, trace = job
    name = f"simulator_{uuid.uuid4().hex}"
    url = asyncio.run(clone(name, template))
    try:
        return asyncio.run(run_seeds(url, seeds, STEPS, trace))
    finally:
        asyncio.run(drop(name))


def test_a_phone_and_the_server_stay_equal(template):
    seeds = list(range(FIRST, FIRST + RUNS))
    random.Random(0).shuffle(seeds)  # the long runs are shared out between the workers
    jobs = [(template, seeds[n::WORKERS], bool(os.environ.get("SIMULATOR_TRACE"))) for n in range(min(WORKERS, RUNS))]
    if len(jobs) == 1:
        results = [work(jobs[0])]
    else:
        with ProcessPoolExecutor(WORKERS, multiprocessing.get_context("spawn")) as pool:
            results = list(pool.map(work, jobs))
    counts = sum((count for _, count in results), collections.Counter())
    print("\n" + "\n".join(f"{count:9}  {name}" for name, count in sorted(counts.items())))
    assert sorted(failure for found, _ in results for failure in found) == []
    if RUNS >= 400:     # a run in which nothing of it happens proves nothing
        for name in ("answers lost", "requests lost", "requests duplicated", "kills inside a step", "restores", "copies given back", "links",
                     "accounts deleted", "links repeated by hand", "deletions repeated by hand", "phones that kept a copy nobody knows",
                     "recipes received", "recipes shared on", "receivers who got a change", "recipes that became the receiver's own",
                     "action measure", "action recalculate", "apps updated", "measurements that a copy of an older app left alone",
                     "profiles of which an older app left the newer field alone", "action emoji",
                     "emoji of an older app that were ignored"):
            assert counts[name], name
