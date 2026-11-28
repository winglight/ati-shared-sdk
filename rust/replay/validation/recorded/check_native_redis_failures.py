"""Prove that invalid frozen Redis sources cannot produce a Studio report."""

import argparse
import asyncio
from copy import deepcopy
import hashlib
import json
from pathlib import Path
from uuid import uuid4

from redis.asyncio import Redis


PREFIX = "cloud:studio-md:query:payload:"


def different_reference(job, checksum):
    changed = deepcopy(job)
    changed["sources"][0]["chunks"][0].update(key=PREFIX + checksum, checksum=checksum)
    return changed


async def compare(args):
    task = json.loads(args.native_job.read_text())
    args.output.mkdir()
    expired = hashlib.sha256(uuid4().bytes).hexdigest()
    corrupt = hashlib.sha256(uuid4().bytes).hexdigest()
    bad_count = deepcopy(task)
    bad_count["sources"][0]["chunks"][0]["rows"] += 1
    alternatives = {
        "expired": (different_reference(task, expired), "payload expired"),
        "corrupted": (different_reference(task, corrupt), "checksum mismatch"),
        "row_count": (bad_count, "does not match frozen row count"),
    }
    if len(task["sources"]) > 1:
        wrong_order = deepcopy(task)
        wrong_order["sources"].reverse()
        alternatives["swapped_sources"] = (wrong_order, "source order does not match")
    async with Redis(unix_socket_path=str(args.redis_socket)) as redis:
        await redis.set(PREFIX + corrupt, b"fixture for bad checksum", ex=60, nx=True)
        try:
            for name, (frozen, expected) in alternatives.items():
                packet, output = args.output / f"{name}.json", args.output / name
                packet.write_text(json.dumps(frozen))
                run = await asyncio.create_subprocess_exec(str(args.binary.resolve()), "historical-studio-local-redis",
                    str(packet), str(args.redis_socket), str(output), stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE)
                _, failure = await run.communicate()
                if run.returncode == 0 or expected not in failure.decode(errors="replace") or (output / "studio-report.json").exists():
                    raise ValueError(f"{name}: incorrect admission result {failure.decode(errors='replace')}")
        finally:
            await redis.delete(PREFIX + corrupt)
    print(json.dumps({name: "rejected_without_report" for name in alternatives}, indent=2))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    for item in ("native_job", "binary", "redis_socket", "output"):
        parser.add_argument(item, type=Path)
    asyncio.run(compare(parser.parse_args()))
