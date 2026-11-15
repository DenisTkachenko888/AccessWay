"""Manual, bounded live diagnostic; never collected by pytest. No private output."""
import asyncio
import json
import os
import time

import aiohttp

from app.collector import OVERPASS_URL, _build_overpass_query


async def main():
    print(json.dumps({"proxy_env_present": any(os.getenv(k) for k in
          ("HTTPS_PROXY", "HTTP_PROXY", "https_proxy", "http_proxy"))}), flush=True)
    mode = os.getenv("ACCESSWAY_PROBE_MODE", "minimal")
    query = "[out:json][timeout:15];relation(2421978);out meta;"
    if mode == "center":
        query = query.replace("out meta;", "out meta center;")
    elif mode == "area":
        query = _build_overpass_query(55.75, 37.61, 3000, "all")
    method = os.getenv("ACCESSWAY_PROBE_METHOD", "POST")
    trust = os.getenv("ACCESSWAY_PROBE_TRUST_ENV", "0") == "1"
    started = time.monotonic()
    async with aiohttp.ClientSession(
        timeout=aiohttp.ClientTimeout(total=30), trust_env=trust,
        headers={"User-Agent": "AccessWay/0.3 limited diagnostic"},
    ) as session:
        try:
            kwargs = {"data" if method == "POST" else "params": {"data": query}}
            async with session.request(method, os.getenv("ACCESSWAY_OVERPASS_URL", OVERPASS_URL), **kwargs) as response:
                body = await response.text()
                try:
                    data = json.loads(body)
                except ValueError:
                    data = {}
                elements = data.get("elements", [])
                print(json.dumps({"mode": mode, "method": method, "trust_env": trust,
                    "status": response.status, "seconds": round(time.monotonic()-started, 2),
                    "elements": len(elements), "remark": bool(data.get("remark")),
                    "has_tags": bool(elements and elements[0].get("tags")),
                    "has_timestamp": bool(elements and elements[0].get("timestamp")),
                    "has_center": bool(elements and elements[0].get("center")),
                    "retry_after_present": "Retry-After" in response.headers}), flush=True)
        except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
            print(json.dumps({"mode": mode, "method": method, "trust_env": trust,
                "error_type": type(exc).__name__, "seconds": round(time.monotonic()-started, 2)}), flush=True)


if __name__ == "__main__":
    asyncio.run(main())
